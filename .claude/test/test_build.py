"""The build contract: check_build.py's tables agree with CI, each selection rule picks the boards
that compile a change, and the JSON and exit code follow SKILL.md. Builds are stubbed here; a real
build is evidence only from a run of the script itself."""
import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / '.claude' / 'skills' / 'build' / 'scripts' / 'check_build.py'


FAKE_TOOL = '''#!{python}
import os, subprocess, sys, time
from pathlib import Path
log = Path(os.environ['TOOLS_LOG'])
container = log.with_name('container')   # the one container the fake daemon holds
with open(log, 'a') as f:
  f.write(' '.join([Path(sys.argv[0]).name] + sys.argv[1:]) + '\\n')
if sys.argv[1] == 'rm':
  if os.environ.get('RM_HANG'):
    Path(os.environ['RM_HANG']).touch()
    time.sleep(60)
  if os.environ.get('RM_EXIT'):
    sys.exit(int(os.environ['RM_EXIT']))
  container.unlink(missing_ok=True)
  sys.exit(0)
if sys.argv[1] == 'ps':
  if os.environ.get('PS_EXIT'):
    print('Cannot connect to the Docker daemon', file=sys.stderr)
    sys.exit(int(os.environ['PS_EXIT']))
  print('c0ffee' if container.exists() else '')
  sys.exit(0)
if sys.argv[1] == 'run' and os.environ.get('CREATE_AFTER'):   # the daemon's create, landing after its client is gone
  subprocess.Popen([sys.executable, '-c', 'import pathlib, sys, time; time.sleep(float(sys.argv[1])); pathlib.Path(sys.argv[2]).touch(); '
                    'open(sys.argv[3], "a").write("daemon created")', os.environ['CREATE_AFTER'], str(container), str(log)],
                   start_new_session=True)
elif sys.argv[1] == 'run':
  container.touch()
if os.environ.get('HANG'):
  with open(os.environ['PIDS'], 'a') as f:
    f.write(f'{{os.getpid()}} {{subprocess.Popen(["sleep", "60"]).pid}}\\n')
  time.sleep(60)
if os.environ.get('UNKNOWN_TARGET'):   # as ninja 1.13 reports it: stderr only, nothing on stdout
  print(f"ninja: error: unknown target '{{sys.argv[-1]}}'", file=sys.stderr)
  sys.exit(1)
print(os.environ.get('STDOUT', "ninja: Entering directory `x'"))
print('ninja: warning: on stderr', file=sys.stderr)
'''


def alive(pid, wait=2):
  """Whether `pid` is still a live process (not gone or a zombie) after up to `wait` s."""
  end = time.monotonic() + wait
  while True:
    try:
      if Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'Z':
        return False
    except OSError:
      return False
    if time.monotonic() >= end:
      return True
    time.sleep(0.05)


def build_tmpdir():
  """A scratch build root inside the checkout's ignored cmake-build/, where the script reports from."""
  (ROOT / 'cmake-build').mkdir(exist_ok=True)
  return tempfile.TemporaryDirectory(dir=ROOT / 'cmake-build', prefix='test-')


spec = importlib.util.spec_from_file_location('check_build', SCRIPT)
cb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cb)
# `python3 -c` code, SCRIPT its first argument, that loads it as `cb` in a process of its own
LOAD_CB = ('import importlib.util, sys; from pathlib import Path; '
           'spec = importlib.util.spec_from_file_location("check_build", sys.argv[1]); '
           'cb = importlib.util.module_from_spec(spec); spec.loader.exec_module(cb); ')


def build_jobs():
  """{name: text} of build.yml's jobs."""
  text = (ROOT / '.github' / 'workflows' / 'build.yml').read_text()
  jobs = re.split(r'^  (?=[\w-]+:\s*$)', text.split('\njobs:\n', 1)[1], flags=re.M)
  return {job.split(':', 1)[0]: job for job in jobs if re.match(r'[\w-]+:', job)}


def ci_jobs():
  """{port: backend} of build.yml's enabled jobs, and the ports of its disabled ones."""
  enabled, disabled = {}, set()
  for job in build_jobs().values():
    code = '\n'.join(l for l in job.splitlines() if not l.lstrip().startswith('#'))
    toolchain = re.search(r"toolchain:\s*'([^']+)'", code)
    if not toolchain or 'build_util.yml' not in code:
      continue
    ports = re.findall(r"^\s*-\s*'(\w+)'", code, re.M) or re.findall(r"^\s*port:\s*'(\w+)'", code, re.M)
    backend = 'idf' if toolchain.group(1) == 'esp-idf' else 'cmake'   # build_util.yml builds every other port with cmake
    for port in ports:
      if re.search(r'^\s*if:\s*false', code, re.M):
        disabled.add(port)
      else:
        enabled[port] = backend
  return enabled, disabled


def classify(path):
  r = cb.classify(path)
  return r['rule'], r['effect'], sorted(r['boards']), r['ghostfat'], r['tests']


class TablesMatchTheTree(unittest.TestCase):
  def test_the_ports_and_their_backends_are_build_yml_jobs(self):
    enabled, disabled = ci_jobs()
    self.assertEqual({p: cb.backend_of(p) for p in cb.REPRESENTATIVES}, enabled)
    self.assertLessEqual(disabled, set(cb.UNBUILT))

  def test_every_port_dir_has_a_backend_or_a_reason(self):
    ports = {p.name for p in (ROOT / 'ports').iterdir() if p.is_dir()} - {cb.GHOSTFAT}
    self.assertEqual(ports, set(cb.REPRESENTATIVES) | set(cb.UNBUILT))

  def test_representatives_exist(self):
    for port, boards in cb.REPRESENTATIVES.items():
      for b in boards:
        self.assertTrue((ROOT / 'ports' / port / 'boards' / b).is_dir(), f'{port}/{b}')
    for backend, board in cb.SMOKE.items():
      self.assertEqual(cb.backend_of(cb.port_of(board)), backend)

  def test_espressif_representatives_cover_every_idf_target(self):
    target = lambda b: re.search(r'IDF_TARGET "(\w+)"', (ROOT / 'ports/espressif/boards' / b / 'board.cmake').read_text())[1]
    every = {target(b.name) for b in (ROOT / 'ports/espressif/boards').iterdir() if (b / 'board.cmake').is_file()}
    self.assertEqual({target(b) for b in cb.REPRESENTATIVES['espressif']}, every)

  def test_every_built_port_has_a_cmake_build(self):
    for port in [*cb.REPRESENTATIVES, *(set(cb.UNBUILT) - {'template_port'})]:
      self.assertTrue((ROOT / 'ports' / port / 'CMakeLists.txt').is_file(), port)

  def test_ci_idf_version_is_read_from_build_yml(self):
    self.assertRegex(cb.ci_idf_version(), r'^v\d+\.\d+')


ACTIONS = ROOT / '.github' / 'actions' / 'setup_toolchain'
ARM_URL = ('https://gitlab.arm.com/api/v4/projects/tooling%2Fgnu-toolchains-for-arm/packages/generic/gnu-toolchain/'
           '{dir}/arm-gnu-toolchain-{rel}-{host}-arm-none-eabi.tar.xz')
RISCV_URL = ('https://github.com/xpack-dev-tools/riscv-none-elf-gcc-xpack/releases/download/v{rel}/'
             'xpack-riscv-none-elf-gcc-{rel}-{host}.tar.gz')
CURL = """#!/bin/sh
# curl stand-in: logs its argv, writes $FAKE_BODY to the -o file
printf '%s\\n' "$@" > "$FAKE_CURL_LOG"
while [ $# -gt 0 ]; do [ "$1" = -o ] && printf '%s' "$FAKE_BODY" > "$2"; shift; done
"""


class SetupToolchain(unittest.TestCase):
  """setup_toolchain's manifest, the https and sha256 fetch over it, and the arm-gcc release read from it."""
  def setUp(self):
    t = tempfile.TemporaryDirectory()
    self.addCleanup(t.cleanup)
    self.tmp = Path(t.name)

  def release(self, manifest):
    path = self.tmp / 'toolchain.json'
    path.write_text(manifest if isinstance(manifest, str) else json.dumps(manifest))
    with mock.patch.object(cb, 'SETUP_TOOLCHAIN', path):
      return cb.ci_arm_gcc_release()

  def test_every_entry_is_an_https_url_and_its_sha256(self):
    manifest = json.loads((ACTIONS / 'toolchain.json').read_text())
    self.assertIn('arm-gcc', manifest)
    for name, entry in manifest.items():
      with self.subTest(name):
        self.assertEqual(set(entry), {'url', 'sha256'})
        self.assertTrue(entry['url'].startswith('https://'), entry['url'])
        self.assertRegex(entry['sha256'], r'^[0-9a-f]{64}$')

  def test_the_release_is_read_from_the_arm_gcc_url(self):
    self.assertRegex(cb.ci_arm_gcc_release(), r'^\d+\.\d+\.rel\d+$')
    url = ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64')
    self.assertEqual(self.release({'arm-gcc': {'url': url, 'sha256': '0' * 64}}), '14.2.rel1')
    mirror = 'https://example.org/arm/arm-gnu-toolchain-13.3.Rel1-x86_64-arm-none-eabi.tar.xz'   # any layout
    self.assertEqual(self.release({'arm-gcc': {'url': mirror, 'sha256': '0' * 64}}), '13.3.Rel1')

  def test_a_missing_or_invalid_arm_gcc_entry_fails(self):
    for what, manifest, error in (
        ('no manifest', None, 'no arm-gcc url'),
        ('not json', '{', 'no arm-gcc url'),
        ('no arm-gcc', {'riscv-gcc': {'url': 'https://x/y.tar.gz'}}, 'no arm-gcc url'),
        ('a flat url', {'arm-gcc': ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64')}, 'no arm-gcc url'),
        ('no url', {'arm-gcc': {'sha256': '0' * 64}}, 'no arm-gcc url'),
        ('a url not a string', {'arm-gcc': {'url': 14.2}}, 'is no Arm GNU Toolchain'),
        ('xPack', {'arm-gcc': {'url': 'https://github.com/xpack-dev-tools/arm-none-eabi-gcc-xpack/releases/download/'
                                      'v14.2.1-1.1/xpack-arm-none-eabi-gcc-14.2.1-1.1-linux-x64.tar.gz'}},
         'is no Arm GNU Toolchain'),
        ('plain http', {'arm-gcc': {'url': ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64')
                                    .replace('https:', 'http:')}}, 'is no Arm GNU Toolchain'),
        ('another host', {'arm-gcc': {'url': ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='darwin-arm64')}},
         'is no Arm GNU Toolchain'),
        ('another target', {'arm-gcc': {'url': ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64')
                                        .replace('-arm-none-eabi', '-aarch64-none-elf')}}, 'is no Arm GNU Toolchain'),
        ('a suffixed package', {'arm-gcc': {'url': ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64')
                                            .replace('.tar.xz', '-debug.tar.xz')}}, 'is no Arm GNU Toolchain')):
      with self.subTest(what):
        if manifest is None:
          with mock.patch.object(cb, 'SETUP_TOOLCHAIN', self.tmp / 'none.json'), self.assertRaisesRegex(cb.Fail, error):
            cb.ci_arm_gcc_release()
          continue
        with self.assertRaisesRegex(cb.Fail, error):
          self.release(manifest)

  def test_the_riscv_release_is_read_from_the_riscv_gcc_url(self):
    self.assertRegex(cb.ci_riscv_gcc_release(), r'^\d+\.\d+\.\d+-\d+$')
    path = self.tmp / 'toolchain.json'
    for what, url, expect in (
        ('the release', RISCV_URL.format(rel='13.2.0-2', host='linux-x64'), '13.2.0-2'),
        ('another host', RISCV_URL.format(rel='13.2.0-2', host='darwin-arm64'), None),
        ('no build number', RISCV_URL.format(rel='13.2.0', host='linux-x64'), None),
        ('plain http', RISCV_URL.format(rel='13.2.0-2', host='linux-x64').replace('https:', 'http:'), None),
        ('not a string', 13.2, None)):
      with self.subTest(what):
        path.write_text(json.dumps({'riscv-gcc': {'url': url, 'sha256': '0' * 64}}))
        with mock.patch.object(cb, 'SETUP_TOOLCHAIN', path):
          if expect:
            self.assertEqual(cb.ci_riscv_gcc_release(), expect)
          else:
            with self.assertRaisesRegex(cb.Fail, 'is no xPack riscv-none-elf-gcc'):
              cb.ci_riscv_gcc_release()
    path.write_text(json.dumps({'arm-gcc': {}}))
    with mock.patch.object(cb, 'SETUP_TOOLCHAIN', path), self.assertRaisesRegex(cb.Fail, 'no riscv-gcc url'):
      cb.ci_riscv_gcc_release()

  def fetch(self, manifest, name, body):
    """The action's fetch.sh run from a copy beside `manifest`, with curl a stand-in that serves `body`."""
    (self.tmp / 'download').mkdir(exist_ok=True)
    script = self.tmp / 'download' / 'fetch.sh'
    script.write_bytes((ACTIONS / 'download' / 'fetch.sh').read_bytes())
    script.chmod(0o755)
    (self.tmp / 'toolchain.json').write_text(json.dumps(manifest))
    bin_dir = self.tmp / 'bin'
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / 'curl').write_text(CURL)
    (bin_dir / 'curl').chmod(0o755)
    log = self.tmp / 'curl.log'
    log.unlink(missing_ok=True)
    out = self.tmp / 'out.bin'
    out.unlink(missing_ok=True)
    env = dict(os.environ, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', FAKE_CURL_LOG=str(log), FAKE_BODY=body)
    r = subprocess.run(['bash', str(script), name, str(out)], env=env, capture_output=True, text=True)
    return r, (log.read_text().splitlines() if log.exists() else None), out

  @unittest.skipUnless(shutil.which('jq') and shutil.which('bash'), 'fetch.sh needs jq and bash')
  def test_fetch_takes_https_only_and_keeps_a_download_only_with_its_sha256(self):
    body = 'toolchain bytes'
    sha = hashlib.sha256(body.encode()).hexdigest()
    url = 'https://example.invalid/t.tar.xz'
    r, argv, out = self.fetch({'t': {'url': url, 'sha256': sha}}, 't', body)
    self.assertEqual(r.returncode, 0, r.stderr)
    self.assertEqual(out.read_text(), body)
    self.assertEqual(argv[argv.index('--proto') + 1], '=https')
    self.assertEqual(argv[argv.index('--proto-redir') + 1], '=https')
    self.assertIn(url, argv)
    r, argv, _ = self.fetch({'t': {'url': url, 'sha256': '0' * 64}}, 't', body)
    self.assertNotEqual(r.returncode, 0, 'a checksum mismatch is refused')
    self.assertIn('FAILED', r.stdout + r.stderr)
    for what, manifest in (('no entry', {'u': {'url': url, 'sha256': sha}}), ('no sha256', {'t': {'url': url}})):
      with self.subTest(what):
        r, argv, _ = self.fetch(manifest, 't', body)
        self.assertNotEqual(r.returncode, 0)
        self.assertIsNone(argv, 'nothing is downloaded')

  def step(self, action, name):
    """The `run` of `action`'s step `name`, dedented."""
    text = action.read_text().split(f'    - name: {name}\n', 1)[1]
    run = re.search(r"      run: (?:\|\n((?:        .*\n|\n)+)|'(.*)'\n)", text)
    return textwrap.dedent(run[1]) if run[1] else run[2]

  def test_the_cache_is_keyed_on_the_entrys_sha256_which_must_be_given(self):
    manifest = json.loads((ACTIONS / 'toolchain.json').read_text())
    out = self.tmp / 'github-output'
    r = subprocess.run(['bash', '-e', '-c', self.step(ACTIONS / 'action.yml', 'Get Toolchain URL')], cwd=ROOT,
                       capture_output=True, text=True, env=dict(os.environ, TOOLCHAIN='arm-gcc', GITHUB_OUTPUT=str(out)))
    self.assertEqual(r.returncode, 0, r.stderr)
    self.assertEqual(dict(ln.split('=', 1) for ln in out.read_text().splitlines()),
                     {'toolchain_url': manifest['arm-gcc']['url'], 'toolchain_sha256': manifest['arm-gcc']['sha256']})
    download = ACTIONS / 'download' / 'action.yml'
    self.assertIn('key: ${{ runner.os }}-${{ inputs.toolchain }}-${{ inputs.toolchain_sha256 }}\n', download.read_text())
    check = self.step(download, "Check the toolchain's sha256")
    for sha, code in (('', 1), ('0' * 64, 0)):
      with self.subTest(sha=sha):
        r = subprocess.run(['bash', '-e', '-c', check], capture_output=True, text=True, env=dict(os.environ, SHA256=sha))
        self.assertEqual(r.returncode, code, r.stdout)

  def install(self, action, toolchain, url, payload):
    """`action`'s Install Toolchain script run in a fresh git checkout, as a composite step runs it, with fetch.sh a
    stand-in that writes `payload`: its exit, the checkout's `git status --porcelain` and the fake HOME. Every GIT_*
    variable is dropped: a pre-commit hook's GIT_DIR and GIT_INDEX_FILE would aim this git at the checkout under test."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    text = action.read_text()
    body = text.split('    - name: Install Toolchain\n', 1)[1].split('      run: |\n', 1)[1].split('      shell: bash\n')[0]
    root = Path(tempfile.mkdtemp(dir=self.tmp))
    repo, home, temp = root / 'repo', root / 'home', root / 'runner-temp'
    for d in (repo, home, temp):
      d.mkdir()
    git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false']
    (repo / 'README').write_text('x')
    for cmd in (['init', '-q'], ['add', 'README'], ['commit', '-qm', 'x']):
      subprocess.run([*git, *cmd], env=clean, check=True)
    self.assertEqual(Path(subprocess.run([*git, 'rev-parse', '--absolute-git-dir'], env=clean, capture_output=True,
                                         text=True, check=True).stdout.strip()).resolve(), (repo / '.git').resolve())
    (root / 'payload').write_bytes(payload)
    fetch = root / 'fetch.sh'
    fetch.write_text(f'#!/bin/sh\ncp {root / "payload"} "$2"\n')
    fetch.chmod(0o755)
    env = dict(clean, HOME=str(home), RUNNER_TEMP=str(temp), TOOLCHAIN=toolchain, TOOLCHAIN_URL=url,
               FETCH=str(fetch))
    r = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', textwrap.dedent(body)], cwd=repo,
                       env=env, capture_output=True, text=True)
    status = subprocess.run([*git, 'status', '--porcelain'], env=clean, capture_output=True, text=True, check=True).stdout
    return r, status, home

  def test_installing_leaves_the_checkout_clean(self):
    """An untracked download in the checkout would make check_build's identity dirty, which admission refuses."""
    def archive(mode):
      buf = io.BytesIO()
      with tarfile.open(fileobj=buf, mode=f'w:{mode}') as t:
        info = tarfile.TarInfo('tc/bin/gcc')
        info.size = 2
        t.addfile(info, io.BytesIO(b'cc'))
      return buf.getvalue()
    action = ACTIONS / 'download' / 'action.yml'
    installer = b'#!/bin/sh\nmkdir -p "$2/bin"\n'   # rx-gcc's .run: -p <dir> -y
    for toolchain, url, payload, installed in (
        ('arm-gcc', ARM_URL.format(dir='14.2.rel1', rel='14.2.rel1', host='x86_64'), archive('xz'), 'tc/bin/gcc'),
        ('riscv-gcc', 'https://x/t.tar.gz', archive('gz'), 'tc/bin/gcc'),
        ('msp430-gcc', 'https://x/t.tar.bz2', archive('bz2'), 'tc/bin/gcc'),
        ('rx-gcc', 'https://x/t.run', installer, 'gnurx/bin'),
        ('arm-iar', 'https://x/cxarm.deb', b'deb', 'cxarm.deb')):
      with self.subTest(toolchain):
        r, status, home = self.install(action, toolchain, url, payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(status, '', 'the install left files in the checkout')
        self.assertTrue((home / 'cache' / toolchain / installed).exists())

  def test_setup_takes_exactly_one_bin_dir(self):
    """An unmatched glob stays one literal word in bash: an empty cache must fail, not put the pattern on PATH."""
    setup = self.step(ACTIONS / 'download' / 'action.yml', 'Setup Toolchain')
    for dirs, code in (((), 1), (('a',), 0), (('a', 'b'), 1)):
      with self.subTest(dirs=dirs):
        home = Path(tempfile.mkdtemp(dir=self.tmp))
        (home / 'cache' / 'arm-gcc').mkdir(parents=True)
        for d in dirs:
          (home / 'cache' / 'arm-gcc' / d / 'bin').mkdir(parents=True)
        path = home / 'github-path'
        r = subprocess.run(['bash', '--noprofile', '--norc', '-e', '-c', setup], capture_output=True, text=True,
                           env=dict(os.environ, HOME=str(home), TOOLCHAIN='arm-gcc', GITHUB_PATH=str(path)))
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertEqual(path.read_text() if path.exists() else '',
                         f'{home}/cache/arm-gcc/a/bin\n' if code == 0 else '')


class Selection(unittest.TestCase):
  def test_board_file_selects_that_board(self):
    self.assertEqual(classify('ports/stm32f4/boards/stm32f411ce_blackpill/board.h'),
                     ('board', 'select', [('stm32f411ce_blackpill', 'cmake')], False, False))

  def test_codeql_builds_its_board_with_cmake_from_an_empty_dir(self):
    _, board = cb.codeql_build()
    self.assertEqual(cb.classify(cb.CODEQL)['boards'], {(board, 'cmake'): 'codeql build'})
    cmds = [l.split() for l in (ROOT / cb.CODEQL).read_text().splitlines() if l.strip() and not l.lstrip().startswith('#')]
    self.assertNotIn('make', [c[0] for c in cmds])
    # CodeQL sees only the compiles it traces: stale output in the build dir would hide sources from it
    clear = next(i for i, c in enumerate(cmds) if c[:2] == ['rm', '-rf'] and c[2].strip('"') == '$BUILD')
    self.assertLess(clear, next(i for i, c in enumerate(cmds) if c[0] == 'cmake'))

  def test_port_file_selects_its_representatives(self):
    rule, effect, boards, _, _ = classify('ports/mimxrt10xx/board_flash.c')
    self.assertEqual((rule, effect), ('port', 'select'))
    self.assertEqual(boards, [('imxrt1064_evk', 'cmake'), ('imxrt1170_evk', 'cmake')])

  def test_app_selects_the_boards_that_build_it(self):
    self.assertEqual(classify('ports/mimxrt10xx/apps/factory_test/main.c')[2], [('metro_m7_1011', 'cmake')])
    self.assertEqual(classify('ports/mimxrt10xx/apps/dfu_runtime/board_dfu_runtime.c')[2],
                     [('imxrt1064_evk', 'cmake'), ('imxrt1170_evk', 'cmake')])

  def test_app_nothing_builds_is_uncovered(self):
    self.assertEqual(classify('ports/stm32l4/apps/erase_firmware/main.c')[:2], ('port-app', 'gap'))
    self.assertEqual(classify('ports/espressif/apps/erase_firmware/main/CMakeLists.txt')[:2], ('port-app', 'gap'))
    self.assertEqual(classify('ports/espressif/apps/blinky/main/CMakeLists.txt')[:2], ('port-app', 'select'))

  def test_top_level_app_selects_ports_whose_backend_compiles_it(self):
    ports = {cb.port_of(b) for b, _ in classify('apps/blinky/src/blinky.c')[2]}
    self.assertEqual(ports, {'ch32v4x7', 'espressif', 'lpc55', 'maxim', 'mimxrt10xx', 'samd51', 'stm32f3', 'stm32f4',
                             'stm32h5', 'stm32h7'})

  def test_a_ports_cmake_files_select_its_cmake_build(self):
    for port in ('kinetis_k32l2', 'stm32h7', 'stm32l4'):
      reps = sorted((b, 'cmake') for b in cb.REPRESENTATIVES[port])
      for path in (f'ports/{port}/CMakeLists.txt', f'ports/{port}/family.cmake'):
        self.assertEqual(classify(path)[:3], ('port', 'select', reps), path)
    self.assertEqual(classify('ports/stm32h7/boards/daisy_seed/board.cmake')[:3],
                     ('board', 'select', [('daisy_seed', 'cmake')]))

  def test_dependency_selects_the_ports_get_deps_names(self):
    self.assertEqual(classify('lib/mcu/st/cmsis_device_f4/x.h')[2],
                     [('feather_stm32f405_express', 'cmake'), ('stm32f411ve_discovery', 'cmake')])
    self.assertEqual(classify('lib/sct_neopixel/x.c')[2], [('lpcxpresso55s69', 'cmake')])

  def test_unbuilt_ports_are_uncovered(self):
    for path in ('ports/template_port/boards.c', 'ports/ch32v20x/boards.c'):
      self.assertEqual(classify(path)[:2], ('unbuilt-port', 'gap'), path)

  def test_ghostfat_inputs(self):
    self.assertEqual(classify('ports/test_ghostfat/main.c'), ('ghostfat', 'select', [], True, False))
    self.assertEqual(classify('src/ghostfat.c')[:2] + classify('src/ghostfat.c')[3:4], ('core', 'core', True))
    for path in ('src/msc.c', 'lib/tinyusb', 'ports/ch32v4x7/board_flash.c'):
      self.assertTrue(classify(path)[3], path)
    self.assertFalse(classify('src/main.c')[3])

  def test_build_control_runs_tests_and_one_smoke_build_per_backend(self):
    rule, effect, boards, _, tests = classify('.claude/skills/build/scripts/check_build.py')
    self.assertEqual((rule, effect, tests), ('build-control', 'select', True))
    self.assertEqual(sorted(b for _, b in boards), ['cmake', 'idf'])
    self.assertTrue(cb.classify('.claude/skills/build/scripts/check_build.py')['hil'])   # hil_test.py imports it
    self.assertFalse(cb.classify('.github/workflows/build.yml')['hil'])

  def test_the_code_size_scripts_run_the_tests_only(self):
    for path in ('.claude/skills/build/scripts/code_size.py', '.claude/skills/build/scripts/code_size_profile.py'):
      r = cb.classify(path)
      self.assertEqual((r['rule'], r['tests'], r['hil'], r['boards'], r['ci']), ('code-size', True, False, {}, {}), path)
    self.assertEqual(classify('.claude/test/test_code_size.py'), ('contract-tests', 'select', [], False, True))

  def test_unknown_port_fails_explicitly(self):
    for fail in (lambda: cb.backend_of('no_such_port'), lambda: cb.classify('ports/no_such_port/x.c')):
      with mock.patch.object(Path, 'is_dir', lambda self: True), \
           self.assertRaisesRegex(cb.Fail, 'add it to REPRESENTATIVES or UNBUILT'):
        fail()

  def test_contract_test_edit_runs_the_tests_only(self):
    self.assertEqual(classify('.claude/test/test_build.py'), ('contract-tests', 'select', [], False, True))

  def test_unreadable_codeql_script_fails_explicitly(self):
    cb.codeql_build.cache_clear()
    self.addCleanup(cb.codeql_build.cache_clear)
    for text in ('cmake -B build\n', 'PORT=stm32f4\nBOARD=a\nBOARD=b\n', 'PORT=stm32f4\nBOARD="$X"\n'):
      cb.codeql_build.cache_clear()
      with self.subTest(text), mock.patch.object(Path, 'read_text', lambda self, *a, **k: text):
        with self.assertRaises(cb.Fail):
          cb.codeql_build()

  def test_nothing_to_build(self):
    for path in ('README.md', '.claude/skills/build/SKILL.md', 'tools/gen_boards.py', '.github/workflows/codeql.yml'):
      self.assertEqual(classify(path)[1], 'none', path)

  def test_agentrc_is_no_submodule_and_no_firmware_input(self):
    paths = subprocess.run(['git', 'config', '-f', str(ROOT / '.gitmodules'), '--get-regexp', 'path'],
                           capture_output=True, text=True).stdout.split()
    self.assertNotIn('lib/agentrc', paths)
    self.assertNotIn('lib/agentrc', cb.SUBMODULES)
    self.assertFalse([p for p in cb.HIL_CONTROL if 'lib/agentrc'.startswith(p) or p.startswith('lib/')])

  def test_hil_runner_and_roster_select_tests_and_every_roster_board(self):
    for path in ('.claude/skills/hil-contract/scripts/hil_test.py', 'test/hil/local.json', 'test/hil/ci.json',
                 '.claude/skills/hil-contract/scripts/agentrc.py', 'test/hil/agentrc.json', '.github/workflows/hil.yml'):
      r = cb.classify(path)
      self.assertEqual((r['rule'], r['tests'], r['hil'], r['boards']), ('hil-control', True, True, {}), path)
    self.assertEqual(cb.classify('.claude/skills/hil-contract/SKILL.md')['effect'], 'none')   # wording costs no hardware
    self.assertEqual(classify('.claude/test/test_hil.py'), ('contract-tests', 'select', [], False, True))

  def test_core_and_unclassified_select_every_representative(self):
    for path in ('src/main.c', 'lib/tinyusb', 'ports/family_support.cmake', 'some/new/file.c'):
      self.assertEqual(classify(path)[1], 'core', path)
    sel = cb.select(['src/main.c', 'README.md'])
    self.assertTrue(sel['full'])
    self.assertEqual({b for b, _ in sel['boards']}, {b for v in cb.REPRESENTATIVES.values() for b in v})

  def test_paths_are_normalised(self):
    self.assertEqual(cb.repo_path('./ports/test_ghostfat/main.c'), 'ports/test_ghostfat/main.c')
    self.assertEqual(cb.repo_path(str(ROOT / 'src' / 'main.c')), 'src/main.c')
    with self.assertRaises(cb.Fail):
      cb.repo_path('/')

  def test_scope_refuses_a_path_neither_present_nor_tracked(self):
    with self.assertRaises(cb.Fail):
      cb.changed_paths(scope=['no/such/file.c'])


def ci(*paths):
  return cb.ci_selection(cb.select(paths))


class CiSelection(unittest.TestCase):
  """build.ci: what CI builds, every board a change reaches rather than the representatives."""
  def test_board_file_selects_that_board_even_off_the_representatives(self):
    self.assertEqual(ci('ports/lpc55/boards/lpcxpresso55s28/board.h'),
                     {'full': False, 'ports': {'lpc55': ['lpcxpresso55s28']}, 'ghostfat': False})

  def test_port_wide_changes_select_every_board_of_the_port(self):
    for path, ports in (('ports/mimxrt10xx/board_flash.c', ['mimxrt10xx']),
                        ('ports/lpc55/boards/no_such_board/board.h', ['lpc55']),   # a deleted board
                        ('lib/mcu/st/cmsis_device_f4/x.h', ['stm32f4']),
                        ('apps/blinky/src/blinky.c', cb.ports_using_app('blinky'))):
      self.assertEqual(ci(path), {'full': False, 'ports': {p: cb.boards_of(p) for p in sorted(ports)},
                                  'ghostfat': False}, path)

  def test_port_app_selects_the_boards_that_build_it(self):
    self.assertEqual(ci('ports/mimxrt10xx/apps/factory_test/main.c')['ports'], {'mimxrt10xx': ['metro_m7_1011']})
    self.assertEqual(ci('ports/mimxrt10xx/apps/dfu_runtime/board_dfu_runtime.c')['ports'],
                     {'mimxrt10xx': cb.boards_of('mimxrt10xx')})
    self.assertEqual(ci('ports/espressif/apps/blinky/main/CMakeLists.txt')['ports'],
                     {'espressif': cb.boards_of('espressif')})

  def test_shared_code_and_how_ci_builds_select_everything(self):
    for path in ('lib/tinyusb', 'src/main.c', 'ports/family_support.cmake', 'tools/get_deps.py', 'some/new/file.c',
                 '.github/workflows/build.yml', '.github/workflows/build_util.yml', '.github/actions/x/action.yml',
                 '.github/workflows/ci_set_matrix.py', '.claude/skills/build/scripts/check_build.py'):
      self.assertEqual(ci(path), {'full': True, 'ports': {}, 'ghostfat': True}, path)
    self.assertTrue(ci('ports/lpc55/boards/lpcxpresso55s28/board.h', 'lib/tinyusb')['full'])

  def test_ghostfat_input_selects_ghostfat_only(self):
    self.assertEqual(ci('ports/test_ghostfat/main.c'), {'full': False, 'ports': {}, 'ghostfat': True})

  def test_ch32_flash_change_runs_its_native_regressions(self):
    self.assertEqual(ci('ports/ch32v4x7/board_flash.c'),
                     {'full': False, 'ports': {'ch32v4x7': cb.boards_of('ch32v4x7')}, 'ghostfat': True})

  def test_paths_no_build_job_compiles_select_nothing(self):
    for path in ('README.md', '.claude/test/test_build.py', 'test/hil/local.json', '.github/workflows/codeql.yml',
                 '.github/workflows/codeql-buildscript.sh', 'ports/ch32v20x/boards.c', 'test/hil/agentrc.json'):
      self.assertEqual(ci(path), {'full': False, 'ports': {}, 'ghostfat': False}, path)

  def test_selections_union_and_a_whole_port_absorbs_its_boards(self):
    self.assertEqual(ci('ports/lpc55/boards/lpcxpresso55s28/board.h', 'ports/lpc55/boards/lpcxpresso55s69/board.h',
                        'ports/stm32h5/boards/stm32h503_nucleo/board.h')['ports'],
                     {'lpc55': ['lpcxpresso55s28', 'lpcxpresso55s69'], 'stm32h5': ['stm32h503_nucleo']})
    self.assertEqual(ci('ports/lpc55/boards/lpcxpresso55s28/board.h', 'ports/lpc55/boards.c')['ports'],
                     {'lpc55': cb.boards_of('lpc55')})

  def test_ci_covers_every_board_a_tracked_path_selects_locally(self):
    _, codeql_board = cb.codeql_build()
    for path in cb.git('ls-files').split():
      r = cb.classify(path)
      if r['ci'] == cb.FULL:
        continue
      local = {b for b, _ in r['boards']} - ({codeql_board} if r['rule'] == 'codeql' else set())
      covered = {b for p, boards in r['ci'].items() for b in (cb.boards_of(p) if boards is None else boards)}
      self.assertLessEqual(local, covered, path)


class MakeFiles(unittest.TestCase):
  """No build reads a Makefile or .mk: a deleted one builds nothing, and one in the tree is refused rather than
  counted uncovered. ROOT is an empty tree the test fills."""
  DELETED = ('ports/make.mk', 'ports/stm32f4/Makefile', 'ports/stm32f4/boards/feather_stm32f405_express/board.mk',
             'ports/mimxrt10xx/apps/app.mk', 'ports/template_port/Makefile', 'ports/test_ghostfat/Makefile', 'src/x.mk')

  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    patch = mock.patch.object(cb, 'ROOT', self.root)
    patch.start()
    self.addCleanup(patch.stop)

  def test_a_deleted_make_file_builds_nothing_and_is_never_uncovered(self):
    for path in self.DELETED:
      self.assertEqual(classify(path), ('make-removed', 'none', [], False, False), path)
    sel = cb.select(list(self.DELETED))
    self.assertEqual((sel['full'], sel['boards'], path_effects(sel)), (False, {}, {'none'}))
    self.assertEqual(cb.ci_selection(sel), {'full': False, 'ports': {}, 'ghostfat': False})
    (self.root / 'roster.json').write_text(json.dumps({'boards': []}))
    self.assertEqual(cb.hil_selection(sel, 'roster.json')['uncovered'], [])

  def test_a_make_file_in_the_tree_is_refused(self):
    (self.root / 'ports/stm32f4/boards/new_board').mkdir(parents=True)
    (self.root / 'ports/stm32f4/boards/new_board/board.mk').write_text('all:\n')
    (self.root / 'ports/stm32f4/Makefile').symlink_to(self.root / 'gone')   # dangling: present, not deleted
    for path in ('ports/stm32f4/boards/new_board/board.mk', 'ports/stm32f4/Makefile'):
      with self.assertRaisesRegex(cb.Fail, f'^{re.escape(path)}: a Makefile or .mk'):
        cb.classify(path)
    code, r = run_main(['--select-only', '--scope', 'ports/stm32f4/boards/new_board/board.mk'])
    self.assertEqual(code, 2)
    self.assertIn('build it with CMake or delete it', r['error'])

  def test_a_dependencys_own_make_files_follow_the_dependency_rule(self):
    with mock.patch.object(cb, 'get_deps_table', lambda: {'lib/mcu/st/dep': ('x', ['stm32f4'])}):
      self.assertEqual(cb.classify('lib/mcu/st/dep/Makefile')['rule'], 'dep')


def path_effects(sel):
  return {r['effect'] for r in sel['records']}


class ScratchRepo(unittest.TestCase):
  """A test in a scratch directory, self.repo. Every GIT_* variable is dropped first:
  under pre-commit they point at the real checkout, and git would act on it."""

  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.repo = Path(tmp.name)
    env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, clear=True)
    env.start()
    self.addCleanup(env.stop)

  def git(self, *args, cwd=None):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false', *args],
                          cwd=cwd or self.repo, check=True, capture_output=True, text=True).stdout.strip()


class ChangedPaths(ScratchRepo):
  """--base and --worktree in a scratch repository."""

  def setUp(self):
    super().setUp()
    root = mock.patch.object(cb, 'ROOT', self.repo)
    root.start()
    self.addCleanup(root.stop)
    self.git('init', '-q', '-b', 'master')
    for name in ('a.c', 'b.c', 'c.c', 'e.c'):
      (self.repo / name).write_text(name * 20)
    self.git('add', '.')
    self.git('commit', '-q', '-m', 'base')
    self.git('checkout', '-q', '-b', 'topic')
    (self.repo / 'a.c').write_text('changed')
    self.git('rm', '-q', 'b.c')
    self.git('mv', 'c.c', 'd.c')
    self.git('commit', '-q', '-am', 'topic')
    (self.repo / 'e.c').write_text('unstaged')
    (self.repo / 'g.c').write_text('staged')
    self.git('add', 'g.c')
    (self.repo / 'f.c').write_text('untracked')

  def test_base_reports_committed_changes_deletions_and_both_sides_of_a_rename(self):
    paths, info = cb.changed_paths(base='master')
    self.assertEqual(paths, ['a.c', 'b.c', 'c.c', 'd.c'])
    self.assertEqual(info['mode'], 'base')
    # --select-only returns before identity(), so its input names the commit it selected from
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=self.repo, capture_output=True, text=True).stdout.strip()
    self.assertEqual(info['head'], head)

  def test_worktree_adds_staged_unstaged_and_untracked(self):
    paths, info = cb.changed_paths(base='master', worktree=True)
    self.assertEqual(paths, ['a.c', 'b.c', 'c.c', 'd.c', 'e.c', 'f.c', 'g.c'])
    self.assertEqual(info['mode'], 'worktree')

  def test_scope_accepts_a_tracked_path_deleted_from_the_tree(self):
    (self.repo / 'a.c').unlink()
    self.assertEqual(cb.changed_paths(scope=['a.c'])[0], ['a.c'])
    with self.assertRaises(cb.Fail):   # deleted by a commit: --base reports it, --scope cannot see it
      cb.changed_paths(scope=['b.c'])


CLEAN = {'head': 'h', 'dirty': False, 'submodules': {}, 'deps': {}, 'dirtyInputs': [], 'missingInputs': [], 'depsOffPin': []}


def run_main(argv, boards=None, ghostfat=None, tests=None, identities=None):
  """main() with builds stubbed: `boards` maps board -> status; `identities`, the successive identity() results."""
  boards = boards or {}
  identities = iter(identities or [])

  def build_board(board, backend, args, idf, flasher=None):
    status = boards.get(board, 'ok')
    return {'board': board, 'port': cb.port_of(board), 'backend': backend, 'buildDir': f'cmake-build/x-{board}',
            'status': status, 'firstError': '' if status == 'ok' else f'{board} {status}', 'artifacts': ['a.bin']}

  out = io.StringIO()
  with mock.patch.object(cb, 'build_board', build_board), \
       mock.patch.object(cb, 'run_ghostfat', lambda v: ghostfat or []), \
       mock.patch.object(cb, 'run_tests', lambda: tests or {'status': 'ok', 'summary': 'OK', 'firstError': ''}), \
       mock.patch.object(cb, 'identity', lambda ports=(): dict(next(identities, CLEAN))), \
       contextlib.redirect_stdout(out):
    code = cb.main(argv)
  return code, json.loads(out.getvalue().splitlines()[-1])


class HilSelection(unittest.TestCase):
  def setUp(self):
    tmp = build_tmpdir()
    self.addCleanup(tmp.cleanup)
    self.roster = Path(tmp.name) / 'local.json'
    self.roster.write_text(json.dumps({'boards': [{'name': 'lpcxpresso55s69'}]}))
    self.config = str(self.roster.relative_to(ROOT))

  def hil(self, *paths):
    return cb.hil_selection(cb.select(list(paths)), self.config)

  def test_a_port_change_selects_its_roster_board(self):
    self.assertEqual(self.hil('ports/lpc55/boards.c')['boards'], ['lpcxpresso55s69'])

  def test_docs_select_no_board(self):
    h = self.hil('README.md')
    self.assertEqual((h['boards'], h['uncovered']), ([], []))

  def test_a_runner_change_selects_every_roster_board(self):
    h = self.hil('.claude/skills/hil-contract/scripts/hil_test.py')
    self.assertEqual((h['full'], h['boards'], h['uncovered']), (True, ['lpcxpresso55s69'], []))

  def test_a_change_to_the_build_script_the_runner_imports_selects_every_roster_board(self):
    h = self.hil('.claude/skills/build/scripts/check_build.py')
    self.assertEqual((h['full'], h['boards'], h['uncovered']), (True, ['lpcxpresso55s69'], []))

  def test_a_core_change_selects_every_roster_board_and_names_ports_without_one(self):
    h = self.hil('src/main.c')
    self.assertEqual((h['full'], h['boards']), (True, ['lpcxpresso55s69']))
    self.assertIn('stm32f4', [u['target'] for u in h['uncovered']])
    self.assertNotIn('lpc55', [u['target'] for u in h['uncovered']])

  def test_a_port_without_a_roster_board_is_uncovered_even_beside_a_runner_change(self):
    h = self.hil('ports/stm32f4/board_flash.c', 'ports/lpc55/boards.c', '.claude/skills/hil-contract/scripts/hil_test.py')
    self.assertEqual(h['boards'], ['lpcxpresso55s69'])
    self.assertEqual([u['target'] for u in h['uncovered']], ['stm32f4'])

  def test_a_build_gap_stays_uncovered_beside_a_runner_change(self):
    h = self.hil('ports/ch32v20x/board_flash.c', '.claude/skills/hil-contract/scripts/hil_test.py')
    self.assertEqual(h['boards'], ['lpcxpresso55s69'])
    self.assertEqual([u['target'] for u in h['uncovered']], ['ports/ch32v20x/board_flash.c'])

  def test_a_port_change_reaches_roster_boards_that_are_not_its_representative(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'stm32f401_blackpill'}]}))
    self.assertEqual(self.hil('ports/stm32f4/board_flash.c')['boards'], ['stm32f401_blackpill'])

  def test_another_boards_own_change_is_uncovered(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'feather_stm32f405_express'}]}))
    h = self.hil('ports/stm32f4/boards/stm32f401_blackpill/board.h')
    self.assertEqual((h['boards'], [u['target'] for u in h['uncovered']]), ([], ['stm32f401_blackpill']))

  def test_a_roster_entry_is_named_by_its_tinyuf2_board(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk'}]}))
    self.assertEqual(self.hil('ports/mimxrt10xx/boards/imxrt1060_evk/board.h')['boards'], ['imxrt1060_evk'])
    self.assertEqual(self.hil('ports/mimxrt10xx/board_flash.c')['boards'], ['imxrt1060_evk'])
    self.assertNotIn('mimxrt10xx', [u['target'] for u in self.hil('src/main.c')['uncovered']])

  def test_the_battery_app_selects_the_esptool_roster_boards_and_other_apps_none(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk', 'flasher': {'name': 'jlink'}},
                                                  {'name': 'espressif_esp32s3_devkitc_1', 'flasher': {'name': 'esptool'}}]}))
    rt_gap = {'target': 'apps/dfu_runtime/src/nonce.c on mimxrt10xx',
              'reason': f'no {self.config} Espressif board of mimxrt10xx runs dfu_runtime'}
    h = self.hil('apps/dfu_runtime/src/nonce.c')   # espressif and mimxrt10xx build it; only the S3 runs it
    self.assertEqual((h['boards'], h['uncovered']), (['espressif_esp32s3_devkitc_1'], [rt_gap]))
    h = self.hil('apps/dfu_runtime/src/nonce.c', 'src/main.c')   # the whole roster's battery still never runs it on RT
    self.assertEqual(h['boards'], ['espressif_esp32s3_devkitc_1', 'imxrt1060_evk'])
    self.assertIn(rt_gap, h['uncovered'])
    h = self.hil('ports/espressif/apps/dfu_runtime/main/board_dfu_runtime.c')
    self.assertEqual((h['boards'], h['uncovered']), (['espressif_esp32s3_devkitc_1'], []))
    h = self.hil('ports/mimxrt10xx/apps/dfu_runtime/board_dfu_runtime.c')
    self.assertEqual((h['boards'], [u['reason'] for u in h['uncovered']]),
                     ([], [f'no {self.config} Espressif board of mimxrt10xx runs dfu_runtime']))
    h = self.hil('apps/blinky/src/blinky.c', 'ports/espressif/apps/blinky/main/CMakeLists.txt')
    self.assertEqual((h['boards'], len(h['uncovered'])), ([], 2))
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk', 'flasher': {'name': 'jlink'}}]}))
    h = self.hil('apps/dfu_runtime/src/nonce.c')
    self.assertEqual((h['boards'], sorted(u['target'] for u in h['uncovered'])),
                     ([], ['apps/dfu_runtime/src/nonce.c on espressif', 'apps/dfu_runtime/src/nonce.c on mimxrt10xx']))

  def test_a_cmake_file_is_named_by_its_path_when_no_roster_board_builds_it(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk'}]}))
    h = self.hil('ports/mimxrt10xx/family.cmake', 'ports/mimxrt10xx/boards/imxrt1060_evk/board.cmake')
    self.assertEqual((h['boards'], h['uncovered']), (['imxrt1060_evk'], []))
    h = self.hil('ports/mimxrt10xx/boards/imxrt1064_evk/board.cmake')
    self.assertEqual(h['boards'], [])
    self.assertEqual({u['target']: u['reason'] for u in h['uncovered']},
                     {'ports/mimxrt10xx/boards/imxrt1064_evk/board.cmake':
                        f'no {self.config} board builds ports/mimxrt10xx/boards/imxrt1064_evk/board.cmake'})

  def test_each_cmake_file_of_a_port_without_a_roster_board_is_uncovered(self):
    paths = ['ports/stm32f4/CMakeLists.txt', 'ports/stm32f4/family.cmake']
    h = self.hil(*paths)
    self.assertEqual((h['boards'], [u['target'] for u in h['uncovered']]), ([], paths))

  def test_port_apps_are_outside_the_hil_build(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk'}]}))
    h = self.hil('ports/mimxrt10xx/apps/factory_test/CMakeLists.txt')
    self.assertEqual((h['full'], h['boards']), (False, []))
    self.assertEqual([u['target'] for u in h['uncovered']], ['ports/mimxrt10xx/apps/factory_test/CMakeLists.txt'])
    self.assertEqual(self.hil('ports/family_support.cmake')['boards'], ['imxrt1060_evk'])

  def test_an_app_source_is_uncovered_since_the_battery_runs_no_app(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'imxrt1060_evk'}]}))
    app, shared = 'ports/mimxrt10xx/apps/factory_test/main.c', 'apps/blinky/src/blinky.c'
    self.assertEqual(sorted(cb.select([app])['boards']), [('metro_m7_1011', 'cmake')])   # its build is unchanged
    h = self.hil(app, shared)
    self.assertEqual((h['full'], h['boards']), (False, []))
    self.assertEqual([u['target'] for u in h['uncovered']], [shared, app])
    h = self.hil(app, 'ports/mimxrt10xx/board_flash.c')   # a bootloader change beside it still runs the battery
    self.assertEqual((h['boards'], [u['target'] for u in h['uncovered']]), (['imxrt1060_evk'], [app]))

  def test_a_former_make_ports_board_builds_with_cmake_for_ci_and_the_hil(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'swan_r5'}]}))
    board = 'ports/stm32l4/boards/swan_r5'
    self.assertEqual(sorted(cb.select([f'{board}/board.cmake'])['boards']), [('swan_r5', 'cmake')])
    for path in (f'{board}/board.h', f'{board}/board.cmake', board):
      h = self.hil(path)
      self.assertEqual((h['boards'], h['uncovered']), (['swan_r5'], []), path)

  def test_a_ports_cmake_file_selects_its_roster_boards(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'swan_r5'}]}))
    self.assertEqual(classify('ports/stm32l4/CMakeLists.txt')[:3], ('port', 'select', [('swan_r5', 'cmake')]))
    h = self.hil('ports/stm32l4/CMakeLists.txt')
    self.assertEqual((h['full'], h['boards'], h['uncovered']), (False, ['swan_r5'], []))
    h = self.hil('ports/stm32h7/CMakeLists.txt')
    self.assertEqual((h['boards'], h['uncovered']),
                     ([], [{'target': 'ports/stm32h7/CMakeLists.txt',
                            'reason': f'no {self.config} board builds ports/stm32h7/CMakeLists.txt'}]))

  def test_a_port_without_a_roster_board_is_uncovered_under_the_hils_backend(self):
    h = self.hil('ports/stm32h7/board_flash.c', 'ports/kinetis_k32l2/boards/frdm_k32l2b/board.h')
    self.assertEqual(h['boards'], [])
    self.assertEqual({u['target']: u['reason'] for u in h['uncovered']},
                     {'stm32h7': f'ports/stm32h7/board_flash.c: no {self.config} board for stm32h7',
                      'frdm_k32l2b': f'ports/kinetis_k32l2/boards/frdm_k32l2b/board.h: frdm_k32l2b is not in {self.config}'})

  def test_an_app_the_hils_build_compiles_stays_outside_the_battery(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'daisy_seed'}]}))
    self.assertIn(('daisy_seed', 'cmake'), cb.select(['apps/erase_firmware/src/main.c'])['boards'])
    h = self.hil('apps/erase_firmware/src/main.c')
    self.assertEqual((h['boards'], [u['target'] for u in h['uncovered']]), ([], ['apps/erase_firmware/src/main.c']))

  def test_a_dependency_pin_selects_the_roster_boards_of_its_ports(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'daisy_seed'}, {'name': 'swan_r5'}]}))
    h = self.hil('lib/mcu/st/stm32h7xx_hal_driver')
    self.assertEqual((h['full'], h['boards'], h['uncovered']), (False, ['daisy_seed'], []))
    h = self.hil('lib/mcu/nxp/mcux-sdk')   # kinetis_k32l2, lpc55 and mimxrt10xx
    self.assertEqual((h['boards'], [u['target'] for u in h['uncovered']]),
                     ([], ['kinetis_k32l2', 'lpc55', 'mimxrt10xx']))

  def test_an_espressif_board_keeps_its_idf_build(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'espressif_esp32s3_devkitc_1', 'flasher': {'name': 'esptool'}}]}))
    board = 'ports/espressif/boards/espressif_esp32s3_devkitc_1'
    self.assertEqual(sorted(cb.select([f'{board}/sdkconfig'])['boards']),
                     [('espressif_esp32s3_devkitc_1', 'idf')])
    for path in (f'{board}/sdkconfig', f'{board}/board.cmake', 'ports/espressif/CMakeLists.txt'):
      h = self.hil(path)
      self.assertEqual((h['boards'], h['uncovered']), (['espressif_esp32s3_devkitc_1'], []), path)

  def test_codeqls_build_is_cis_not_the_hils(self):
    self.roster.write_text(json.dumps({'boards': [{'name': 'feather_stm32f405_express'}]}))
    self.assertEqual(classify(cb.CODEQL)[2], [('feather_stm32f405_express', 'cmake')])
    h = self.hil('.github/workflows/codeql-buildscript.sh')
    self.assertEqual((h['full'], h['boards'], h['uncovered']), (False, [], []))

  def test_unreadable_roster_fails(self):
    self.roster.write_text('{}')
    with self.assertRaises(cb.Fail):
      self.hil('ports/lpc55/boards.c')

  def test_select_only_adds_hil_only_when_asked(self):
    for argv, has in ((['--select-only', '--scope', 'README.md'], False),
                      (['--select-only', '--scope', 'README.md', '--hil-config', self.config], True)):
      with contextlib.redirect_stdout(io.StringIO()) as out:
        self.assertEqual(cb.main(argv), 0)
      self.assertEqual('hil' in json.loads(out.getvalue()), has)


class Identity(ScratchRepo):
  """A build record names each input it used and whether it has local changes; a dependency is a
  separate git checkout (a symlink in a worktree), so the parent's status cannot see its changes."""

  def setUp(self):
    super().setUp()
    self.pin = None
    for patch in (mock.patch.object(cb, 'ROOT', self.repo),
                  mock.patch.object(cb, 'get_deps_table', lambda: {'lib/mcu/dep': (self.pin, ['lpc55']),
                                                                   'lib/mcu/other': ('x', ['maxim'])})):
      patch.start()
      self.addCleanup(patch.stop)
    self.dep = self.repo / 'lib' / 'mcu' / 'dep'
    for repo in (self.repo, self.dep):
      repo.mkdir(parents=True, exist_ok=True)
      self.git('init', '-q', '-b', 'master', cwd=repo)
      (repo / 'x.c').write_text('x')
      self.git('add', 'x.c', cwd=repo)
      self.git('commit', '-q', '-m', 'init', cwd=repo)
    self.pin = self.git('rev-parse', 'HEAD', cwd=self.dep)

  def test_records_the_used_dependency_commit(self):
    ident = cb.identity({'lpc55'})
    self.assertEqual(ident['deps'], {'lib/mcu/dep': self.pin})
    self.assertEqual((ident['dirtyInputs'], ident['missingInputs'], ident['depsOffPin']), ([], [], []))

  def test_a_dependency_off_its_pin_is_flagged(self):
    self.pin = '0' * 40
    self.assertEqual(cb.identity({'lpc55'})['depsOffPin'], ['lib/mcu/dep'])

  def test_a_dependency_that_is_not_its_own_checkout_is_missing_not_the_parent(self):
    import shutil
    shutil.rmtree(self.dep / '.git')   # a plain directory: git -C would answer for the parent
    ident = cb.identity({'lpc55'})
    self.assertEqual((ident['missingInputs'], ident['deps']), (['lib/mcu/dep'], {}))

  def test_a_modified_or_untracked_dependency_file_at_the_same_commit_is_dirty(self):
    sha = cb.identity({'lpc55'})['deps']['lib/mcu/dep']
    (self.dep / 'x.c').write_text('changed')
    ident = cb.identity({'lpc55'})
    self.assertEqual((ident['deps']['lib/mcu/dep'], ident['dirtyInputs']), (sha, ['lib/mcu/dep']))
    self.git('checkout', '-q', '--', 'x.c', cwd=self.dep)
    (self.dep / 'new.h').write_text('untracked')
    self.assertEqual(cb.identity({'lpc55'})['dirtyInputs'], ['lib/mcu/dep'])

  def test_an_ignored_host_roster_leaves_the_tree_clean(self):
    (self.repo / '.gitignore').write_text((ROOT / '.gitignore').read_text())
    self.git('add', '.gitignore', cwd=self.repo)
    self.git('commit', '-q', '-m', 'ignore', cwd=self.repo)
    (self.repo / 'test' / 'hil').mkdir(parents=True)
    (self.repo / 'test' / 'hil' / 'local.json').write_text('{"boards": []}')
    self.assertFalse(cb.identity({'lpc55'})['dirty'])
    (self.repo / 'x.c').write_text('changed')
    self.assertTrue(cb.identity({'lpc55'})['dirty'])


class Verdict(unittest.TestCase):
  def test_pass(self):
    code, r = run_main(['--board', 'lpcxpresso55s69'])
    self.assertEqual((code, r['pass']), (0, True))
    self.assertEqual(r['built'], ['cmake-build/x-lpcxpresso55s69/a.bin'])

  def test_docs_only_builds_nothing_and_passes_with_its_reason(self):
    with mock.patch.object(cb, 'build_board', side_effect=AssertionError('built')):
      code, r = run_main(['--scope', 'README.md'])
    self.assertEqual((code, r['boards'], r['nothingToBuild'][0]['path']), (0, [], 'README.md'))

  def test_failed_board_is_exit_1(self):
    code, r = run_main(['--board', 'lpcxpresso55s69', '--board', 'swan_r5'], boards={'swan_r5': 'failed'})
    self.assertEqual((code, r['pass'], r['firstError']), (1, False, 'swan_r5 failed'))

  def test_error_outranks_failure_and_failure_outranks_uncovered(self):
    code, _ = run_main(['--board', 'lpcxpresso55s69', '--board', 'swan_r5'],
                       boards={'swan_r5': 'failed', 'lpcxpresso55s69': 'error'})
    self.assertEqual(code, 2)
    code, _ = run_main(['--scope', 'ports/stm32f4/board_flash.c', 'ports/template_port/boards.c'],
                       boards={'feather_stm32f405_express': 'failed'})
    self.assertEqual(code, 1)

  def test_uncovered_path_fails_a_green_build(self):
    code, r = run_main(['--scope', 'ports/stm32f4/board_flash.c', 'ports/template_port/boards.c'])
    self.assertEqual((code, r['pass']), (3, False))
    self.assertEqual(r['uncovered'][0]['path'], 'ports/template_port/boards.c')

  def test_failed_ghostfat_or_tests_fail_the_run(self):
    code, _ = run_main(['--scope', 'ports/test_ghostfat/main.c'],
                       ghostfat=[{'config': '4k', 'status': 'failed', 'firstError': 'FAIL: (-10)'}])
    self.assertEqual(code, 1)
    code, r = run_main(['--scope', '.claude/test/test_build.py'],
                       tests={'status': 'failed', 'summary': 'FAILED (failures=1)', 'firstError': 'x'})
    self.assertEqual((code, r['tests']['status']), (1, 'failed'))

  def test_select_only_never_builds(self):
    out = io.StringIO()
    with mock.patch.object(cb, 'build_board', side_effect=AssertionError('built')), contextlib.redirect_stdout(out):
      self.assertEqual(cb.main(['--select-only', '--scope', 'src/main.c']), 0)
    m = json.loads(out.getvalue())
    self.assertEqual((m['version'], m['build']['full'], m['build']['needed']), (1, True, True))

  def test_usage_error_is_json_exit_2(self):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
      cb.main(['--scope', 'README.md', '--worktree'])
    self.assertEqual(e.exception.code, 2)
    self.assertIn('--worktree needs --base', json.loads(out.getvalue())['error'])

  def test_a_variant_needs_board_shared_and_a_plain_name(self):
    for argv in (['--board', 'metro_m7_1011', '--variant', 'v'], ['--scope', 'src', '--shared', '--variant', 'v'],
                 ['--board', 'metro_m7_1011', '--shared', '--variant', '../v']):
      with self.subTest(argv), contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as e, \
           mock.patch.object(cb, 'build_board', side_effect=AssertionError('built')):
        cb.main(argv)
      self.assertEqual(e.exception.code, 2)
      self.assertIn('--variant needs --board and --shared', json.loads(out.getvalue().splitlines()[-1])['error'])

  def test_a_build_dir_needs_one_board_without_shared_and_a_fresh_dir(self):
    with tempfile.TemporaryDirectory() as tmp:
      used, link = Path(tmp) / 'used', Path(tmp) / 'link'
      used.mkdir()
      (used / 'keep.c').write_text('source')
      link.symlink_to(Path(tmp) / 'absent')
      for argv, error in ((['--scope', 'src', '--build-dir', f'{tmp}/x'], '--build-dir needs one --board'),
                          (['--board', 'a', '--board', 'b', '--build-dir', f'{tmp}/x'], '--build-dir needs one --board'),
                          (['--board', 'a', '--shared', '--build-dir', f'{tmp}/x'], '--build-dir needs one --board'),
                          (['--board', 'a', '--build-dir', str(used)], 'must be absent or an empty directory'),
                          (['--board', 'a', '--build-dir', str(link)], 'must be absent or an empty directory')):
        with self.subTest(argv), contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as e, \
             mock.patch.object(cb, 'build_board', side_effect=AssertionError('built')):
          cb.main(argv)
        self.assertEqual(e.exception.code, 2)
        self.assertIn(error, json.loads(out.getvalue().splitlines()[-1])['error'])
      self.assertEqual((used / 'keep.c').read_text(), 'source')

  def test_a_build_dir_is_checked_where_it_resolves(self):
    with tempfile.TemporaryDirectory() as tmp:
      used, fresh = Path(tmp) / 'used', Path(tmp) / 'fresh'
      used.mkdir()
      (used / 'keep.c').write_text('source')
      fresh.mkdir()
      with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as e, \
           mock.patch.object(cb, 'build_board', side_effect=AssertionError('built')):
        cb.main(['--board', 'a', '--build-dir', f'{tmp}/missing/../used'])
      self.assertEqual(e.exception.code, 2)
      self.assertIn(f'({used.resolve()}) must be absent or an empty directory', json.loads(out.getvalue().splitlines()[-1])['error'])
      self.assertEqual((used / 'keep.c').read_text(), 'source')
      seen = []

      def build_board(board, backend, args, idf, flasher=None):
        seen.append(args.build_dir)
        raise cb.Fail('stop')
      with mock.patch.object(cb, 'build_board', build_board), \
           mock.patch.object(cb, 'identity', lambda ports=(): dict(CLEAN)), contextlib.redirect_stdout(io.StringIO()):
        cb.main(['--board', 'lpcxpresso55s69', '--build-dir', f'{tmp}/missing/../fresh'])
      self.assertEqual(seen, [fresh.resolve()])

  def test_a_named_board_builds_with_its_ports_one_backend(self):
    _, r = run_main(['--board', 'swan_r5', '--board', 'frdm_k32l2b', '--board', 'ch32v203_r0_1v0',
                     '--board', 'espressif_esp32s3_devkitm_1'])
    self.assertEqual({b['board']: b['backend'] for b in r['boards']},
                     {'swan_r5': 'cmake', 'frdm_k32l2b': 'cmake', 'ch32v203_r0_1v0': 'cmake',
                      'espressif_esp32s3_devkitm_1': 'idf'})
    code, r = run_main(['--board', 'dummy'])   # template_port has no build
    self.assertEqual((code, r['error']), (2, 'ports/template_port: a template no build compiles'))

  def test_passing_private_roots_leave_nothing_in_built(self):
    def build_board(board, backend, args, idf, flasher=None):
      return {'board': board, 'port': 'lpc55', 'backend': backend, 'buildDir': 'cmake-build/x', 'status': 'ok',
              'firstError': '', 'artifacts': ['a.bin'], 'removed': True}
    with mock.patch.object(cb, 'build_board', build_board), \
         mock.patch.object(cb, 'identity', lambda ports=(): {'head': 'h', 'dirty': False, 'submodules': {}, 'deps': {}, 'dirtyInputs': [], 'missingInputs': [], 'depsOffPin': []}), contextlib.redirect_stdout(io.StringIO()) as out:
      self.assertEqual(cb.main(['--board', 'lpcxpresso55s69']), 0)
    self.assertEqual(json.loads(out.getvalue().splitlines()[-1])['built'], [])

  def test_unreadable_get_deps_is_json_exit_2(self):
    cb.get_deps_table.cache_clear()
    self.addCleanup(cb.get_deps_table.cache_clear)
    with mock.patch.object(cb.runpy, 'run_path', side_effect=SyntaxError('invalid syntax')), \
         mock.patch.object(cb, 'changed_paths', lambda *a: (['lib/mcu/nxp/mcux-sdk/x.h'], {'mode': 'paths'})):
      code, r = run_main(['--scope', 'lib/mcu/nxp/mcux-sdk/x.h'])
    self.assertEqual((code, r['pass']), (2, False))
    self.assertIn('tools/get_deps.py', r['error'])

  def test_an_input_the_build_dirtied_is_recorded(self):
    _, r = run_main(['--board', 'lpcxpresso55s69'], identities=[CLEAN, dict(CLEAN, dirtyInputs=['lib/uf2'])])
    self.assertEqual(r['input']['inputsDirtiedByBuild'], ['lib/uf2'])

  def test_an_input_that_moved_during_the_build_is_recorded(self):
    sdk = 'lib/mcu/nxp/mcux-sdk'
    before = dict(CLEAN, submodules={'lib/uf2': 'a'}, deps={sdk: 'a'})
    for what, changed, moved in (('nothing', {}, []), ('head', {'head': 'h2'}, ['.']), ('tree', {'dirty': True}, ['.']),
                                 ('submodule commit', {'submodules': {'lib/uf2': 'b'}}, ['lib/uf2']),
                                 ('dependency commit', {'deps': {sdk: 'b'}}, [sdk]),
                                 ('dependency unlinked', {'deps': {}, 'missingInputs': [sdk]}, [sdk])):
      with self.subTest(what):
        _, r = run_main(['--board', 'lpcxpresso55s69'], identities=[before, dict(before, **changed)])
        self.assertEqual(r['input']['inputsDirtiedByBuild'], moved)

  def test_resolution_error_is_json_exit_2(self):
    code, r = run_main(['--board', 'no_such_board'])
    self.assertEqual((code, r['pass']), (2, False))
    self.assertIn('no_such_board', r['error'])


class BuildBoard(unittest.TestCase):
  def setUp(self):
    tmp = build_tmpdir()
    self.addCleanup(tmp.cleanup)
    self.build_dir = Path(tmp.name)
    patches = [mock.patch.object(cb, 'BUILD_DIR', self.build_dir), mock.patch.object(cb, 'check_deps', lambda p: None),
               mock.patch.object(cb, 'check_tools', lambda *a: None)]
    for p in patches:
      p.start()
      self.addCleanup(p.stop)
    self.args = mock.Mock(shared=False, define=['LOG=2'], verbose=False, idf='docker', variant=None, build_dir=None)

  def fake_cmake(self, write):
    """cb.run with a cmake build that writes `write(root)`, root-relative, into the root it builds."""
    calls = []

    def run(cmd, log, verbose, cwd=cb.ROOT):
      cmd = [str(c) for c in cmd]
      calls.append(cmd)
      if cmd[:2] == ['cmake', '--build']:
        for rel in write(Path(cmd[2])):
          (Path(cmd[2]) / rel).parent.mkdir(parents=True, exist_ok=True)
          (Path(cmd[2]) / rel).write_text('x')
      return 0
    return run, calls

  @staticmethod
  def lpc55_artifacts(root):
    return [str(p.relative_to(root)) for p in cb.expected_artifacts('lpc55', 'lpcxpresso55s69', 'cmake', root)]

  def test_cmake_builds_like_ci_and_removes_a_passing_private_root(self):
    run, calls = self.fake_cmake(self.lpc55_artifacts)
    with mock.patch.object(cb, 'run', run):
      rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
    self.assertEqual(rec['status'], 'ok', rec)
    self.assertTrue(rec['removed'])
    self.assertIn('_bin/tinyuf2.hex', rec['artifacts'])
    self.assertEqual(rec['notImplemented'], ['self-update'])   # lpc55's cmake build has no updater
    configure, build = calls
    self.assertLessEqual({'-G', 'Ninja', '-DCMAKE_BUILD_TYPE=MinSizeRel', '-DBOARD=lpcxpresso55s69', '-DLOG=2'},
                         set(configure))
    self.assertEqual(build[:2], ['cmake', '--build'])
    self.assertFalse(list(self.build_dir.iterdir()))

  def test_missing_expected_artifact_fails_and_keeps_the_root(self):
    run, _ = self.fake_cmake(lambda root: ['_bin/tinyuf2.bin'])
    with mock.patch.object(cb, 'run', run):
      rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
    self.assertEqual(rec['status'], 'failed')
    self.assertIn('_bin/tinyuf2.hex', rec['firstError'])
    self.assertTrue((self.build_dir / f'cmake-build-agent-{cb.os.getpid()}-lpcxpresso55s69').is_dir())

  def test_shared_root_is_rebuilt_from_clean_and_kept(self):
    self.args.shared = True
    root = self.build_dir / 'cmake-build-lpcxpresso55s69'
    root.mkdir()
    (root / 'stale.o').write_text('old configuration')
    run, _ = self.fake_cmake(self.lpc55_artifacts)
    with mock.patch.object(cb, 'run', run):
      rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
    self.assertEqual(rec['status'], 'ok', rec)
    self.assertNotIn('removed', rec)
    self.assertFalse((root / 'stale.o').exists())
    self.assertEqual(set(rec['sha256']), set(rec['artifacts']))
    self.assertTrue((root / '_bin' / 'tinyuf2.bin').is_file())

  def test_a_build_dir_is_built_into_and_kept_wherever_it_is(self):
    with tempfile.TemporaryDirectory() as out:
      self.args.build_dir = Path(out) / 'code-size' / 'build'
      run, _ = self.fake_cmake(self.lpc55_artifacts)
      with mock.patch.object(cb, 'run', run):
        rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
      self.assertEqual((rec['status'], rec['buildDir']), ('ok', str(self.args.build_dir)), rec)
      self.assertNotIn('removed', rec)
      self.assertTrue((self.args.build_dir / '_bin' / 'tinyuf2.bin').is_file())
    self.assertFalse(list(self.build_dir.iterdir()))

  def test_a_variant_is_a_shared_root_of_its_own_beside_the_plain_one(self):
    self.args.shared, self.args.variant = True, 'update'
    run, _ = self.fake_cmake(self.lpc55_artifacts)
    with mock.patch.object(cb, 'run', run):
      rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
    root = self.build_dir / 'cmake-build-lpcxpresso55s69-variant-update'
    self.assertEqual((rec['status'], rec['variant'], rec['buildDir']), ('ok', 'update', str(root.relative_to(cb.ROOT))))
    self.assertTrue((root / '_bin').is_dir())
    self.assertFalse((self.build_dir / 'cmake-build-lpcxpresso55s69').exists())

  def test_an_idf_build_hashes_its_flash_config_and_needs_it(self):
    self.args.shared = True
    root = self.build_dir / 'cmake-build-espressif_esp32s3_devkitc_1'
    made = [str(p.relative_to(root)) for p in cb.expected_artifacts('espressif', 'x', 'idf', root)] + list(cb.IDF_CONFIG)

    def run(cmd, log, verbose, cwd=cb.ROOT):
      for rel in made:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
      return 0
    inspect = mock.Mock(return_value=mock.Mock(returncode=0))
    with mock.patch.object(cb, 'run', run), mock.patch.object(cb.subprocess, 'run', inspect), \
         mock.patch.object(cb, 'git', lambda *a: str(self.build_dir)):
      rec = cb.build_board('espressif_esp32s3_devkitc_1', 'idf', self.args, {'image': 'espressif/idf:v6.1'})
      self.assertEqual(rec['status'], 'ok', rec)
      self.assertLessEqual({'sdkconfig', '_bin/flash_args', '_bin/ota_data_initial.bin', '_bin/apps/dfu_runtime.uf2'},
                           set(rec['sha256']))
      made.remove('sdkconfig')
      rec = cb.build_board('espressif_esp32s3_devkitc_1', 'idf', self.args, {'image': 'espressif/idf:v6.1'})
    self.assertEqual(rec['status'], 'failed')
    self.assertIn('sdkconfig', rec['firstError'])

  def test_cmake_missing_app_image_fails(self):
    def run(cmd, log, verbose, cwd=cb.ROOT):
      log.write_text('ok')
      if cmd[:2] == ['cmake', '--build']:
        for f in ('tinyuf2.bin', 'tinyuf2.hex'):
          (Path(cmd[2]) / '_bin' / f).parent.mkdir(parents=True, exist_ok=True)
          (Path(cmd[2]) / '_bin' / f).write_text('x')
      return 0
    with mock.patch.object(cb, 'run', run):
      rec = cb.build_board('feather_stm32f405_express', 'cmake', self.args, {})
    self.assertEqual(rec['status'], 'failed')
    self.assertIn('update-tinyuf2.uf2', rec['firstError'])

  def test_a_root_is_named_for_its_board_alone(self):
    fail = lambda cmd, log, verbose, **k: log.write_text('ninja: build stopped') and 1
    for shared, name in ((False, f'cmake-build-agent-{cb.os.getpid()}-swan_r5'), (True, 'cmake-build-swan_r5')):
      self.args.shared = shared
      with mock.patch.object(cb, 'run', fail):
        rec = cb.build_board('swan_r5', 'cmake', self.args, {})
      self.assertEqual((rec['status'], Path(rec['buildDir']).name), ('failed', name), shared)

  def test_missing_prerequisite_is_an_error_not_a_failure(self):
    with mock.patch.object(cb, 'check_deps', lambda p: 'lib/mcu/nxp/mcux-sdk missing'):
      rec = cb.build_board('lpcxpresso55s69', 'cmake', self.args, {})
    self.assertEqual((rec['status'], rec['firstError']), ('error', 'lib/mcu/nxp/mcux-sdk missing'))


class CompileFacts(unittest.TestCase):
  """board_facts.o replays the tinyuf2 target's src/main.c compile, its flags and defines exactly."""

  def setUp(self):
    tmp = build_tmpdir()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    self.log = self.root / 'log'
    self.log.write_text('')

  def facts(self):
    """compile_facts over the main_command entry, as a HIL record's build composes them."""
    main = cb.main_command(self.root)
    return main if isinstance(main, str) else cb.compile_facts(main, self.root, self.log, False)

  def commands(self, *entries):
    (self.root / 'compile_commands.json').write_text(json.dumps([
      {'directory': str(self.root), 'file': str(ROOT / f), 'output': out, 'command': cmd} for f, out, cmd in entries]))

  def test_the_compile_drops_lto_and_dependency_output_and_swaps_source_and_object(self):
    obj = 'CMakeFiles/tinyuf2.dir/src/main.c.obj'
    self.commands(('src/main.c', obj, f'gcc -DB="x y" -I/inc -flto -MD -MT {obj} -MF{obj}.d -o {obj} -c {ROOT}/src/main.c'),
                  ('src/main.c', 'apps/blinky.dir/main.c.obj', 'gcc -DAPP -c src/main.c'))
    ran = []
    with mock.patch.object(cb, 'run', lambda cmd, log, verbose, cwd: ran.append((cmd, cwd)) or 0):
      self.assertEqual(self.facts(), '')
    self.assertEqual(ran, [(['gcc', '-DB=x y', '-I/inc', '-flto', '-o', str(self.root / 'board_facts.o'), '-c',
                             str(cb.FACTS_SOURCE), '-fno-lto'], str(self.root))])

  def test_no_single_tinyuf2_main_c_command_or_a_failed_compile_fails(self):
    self.assertIn('compile_commands.json', self.facts())
    self.commands(('src/ghostfat.c', 'CMakeFiles/tinyuf2.dir/g.obj', 'gcc -c g.c'))
    self.assertIn('found 0', self.facts())
    self.commands(('src/main.c', 'CMakeFiles/tinyuf2.dir/m.obj', f'gcc -o m.obj -c {ROOT}/src/main.c'))
    self.log.write_text('board_facts.c:9:1: error: initializer element is not constant\n')
    with mock.patch.object(cb, 'run', lambda *a, **k: 1):
      self.assertIn('initializer element is not constant', self.facts())

  def test_the_compiler_is_the_main_c_commands_with_the_first_line_of_its_version(self):
    self.commands(('src/main.c', 'CMakeFiles/tinyuf2.dir/m.obj', f'{sys.executable} -o m.obj -c {ROOT}/src/main.c'))
    version = subprocess.run([sys.executable, '--version'], capture_output=True, text=True).stdout.splitlines()[0]
    self.assertEqual(cb.compiler_of(cb.main_command(self.root)), {'path': sys.executable, 'version': version})
    self.commands(('src/main.c', 'CMakeFiles/tinyuf2.dir/m.obj', f'/nonexistent/gcc -o m.obj -c {ROOT}/src/main.c'))
    self.assertEqual(cb.compiler_of(cb.main_command(self.root)), {'path': '/nonexistent/gcc', 'version': None})

  def test_a_preprocessor_dependency_option_is_refused_rather_than_split(self):
    self.commands(('src/main.c', 'CMakeFiles/tinyuf2.dir/m.obj',
                   f'gcc -Wp,-MD,m.d,-DHIL_VALUE=7 -o m.obj -c {ROOT}/src/main.c'))
    with mock.patch.object(cb, 'run', lambda *a, **k: self.fail('compiled')):
      self.assertIn("would write the build's own dependency file", self.facts())


class FakeTools:
  """Fake `ninja` and `docker` for a test case whose setUp sets `self.tmp`."""

  def fake_tools(self, **env):
    """`ninja` and `docker` on PATH that log their argv; as the query, each prints ninja's dry run with a warning on
    stderr, or with HANG starts a grandchild, adds both pids to `self.pids` and hangs. `docker run` creates the
    container, CREATE_AFTER s later if set; `docker rm` removes it, or exits RM_EXIT, or touches RM_HANG and hangs; `docker ps` lists it, or exits PS_EXIT."""
    tools = self.tmp / 'bin'
    tools.mkdir(exist_ok=True)
    for name in ('ninja', 'docker'):
      (tools / name).write_text(FAKE_TOOL.format(python=sys.executable))
      (tools / name).chmod(0o755)
    self.tools_log, self.pids = self.tmp / 'tools.log', self.tmp / 'pids'
    self.tools_log.unlink(missing_ok=True)
    (self.tmp / 'container').unlink(missing_ok=True)
    self.addCleanup(self.kill_hung)
    return mock.patch.dict(os.environ, {'PATH': f'{tools}:{os.environ["PATH"]}', 'TOOLS_LOG': str(self.tools_log),
                                        'PIDS': str(self.pids), **env})

  def hung(self):
    return [int(pid) for pid in self.pids.read_text().split()] if self.pids.exists() else []

  def wait_hung(self):
    """The hung tool's and its grandchild's pids, once both are up (up to 10 s)."""
    end = time.monotonic() + 10
    while len(self.hung()) < 2 and time.monotonic() < end:
      time.sleep(0.05)
    return self.hung()

  def kill_hung(self):
    for pid in self.hung():
      if alive(pid, wait=0):
        with contextlib.suppress(ProcessLookupError):   # it may exit between the check and the kill
          os.kill(pid, signal.SIGKILL)

  def tool_calls(self, tool):
    return [l.split()[1:] for l in self.tools_log.read_text().splitlines() if l.split()[0] == tool]


class HilRecord(FakeTools, unittest.TestCase):
  """A HIL record binds the build's own flash target to the roster's probe or bridge."""

  def setUp(self):
    tmp = build_tmpdir()
    self.addCleanup(tmp.cleanup)
    self.tmp = Path(tmp.name)
    self.roster = self.tmp / 'local.json'
    # bench boards keep their own flasher; max32666fthr's comes from agentrc's board registry
    self.roster.write_text(json.dumps({'boards': [
      {'name': 'metro_m7_1011', 'uid': 'U', 'flasher': {'name': 'jlink', 'uid': '000801012283', 'args': '-device MIMXRT1011DAE5A'}},
      {'name': 'espressif_esp32s3_devkitc_1', 'uid': 'M', 'flasher': {'name': 'esptool', 'uid': 'b1'},
       'tinyuf2': {'device': 'esp32s3'}},
      {'name': 'stm32h563_nucleo', 'uid': 'S', 'flasher': {'name': 'stlink', 'uid': '0023ab'},
       'tinyuf2': {'device': 'stm32h563zi'}},
      {'name': 'lpcxpresso55s69', 'uid': 'L', 'flasher': {'name': 'openocd', 'uid': 'x', 'args': '-f a.cfg'}},
      {'name': 'max32666fthr', 'uid': '0C81464124010B20FF0A08CC2C000000', 'probe': '000063728732'},
      {'name': 'frdm_k32l2b', 'uid': 'K', 'flasher': {'name': 'pyocd', 'uid': 'p', 'args': '-t k32l2b3'}}]}))
    self.config = str(self.roster.relative_to(ROOT))

  def jlink_tree(self, root, script=None, options='-USB 000801012283 -ExitOnError 1 -NoGui 1', interface='swd',
                 device='MIMXRT1011DAE5A'):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'tinyuf2.jlink').write_text(script or f'halt\nloadfile {root / "tinyuf2.hex"}\nr\ngo\nexit')
    line = (f'cd {root} && JLinkExe -device {device} {options} -if {interface} -JTAGConf -1,-1 -speed auto '
            f'-CommandFile {root / "tinyuf2.jlink"}')
    return lambda d, args: subprocess.CompletedProcess(args, 0, f'arm-none-eabi-gcc ...\n{line}\n', '')

  def stlink_tree(self, root, connect='port=swd sn=0023ab', image=None, go='--go'):
    root.mkdir(parents=True, exist_ok=True)
    line = f'cd {root} && /home/u/bin/STM32_Programmer_CLI --connect {connect} --write {image or root / "tinyuf2.hex"} {go}'
    return lambda d, args: subprocess.CompletedProcess(args, 0, f'arm-none-eabi-gcc ...\n{line}\n', '')

  def openocd_tree(self, root, options='-c "adapter serial E6614C311B597D32" -c "adapter usb vid_pid 0x2e8a 0x000c"',
                   cfgs='-f interface/cmsis-dap.cfg -f target/max32665.cfg', image=None, tool='openocd', extra=''):
    root.mkdir(parents=True, exist_ok=True)
    line = (f'cd {root} && {tool} -c "tcl_port disabled; gdb_port disabled" {options} {cfgs} '
            f'-c "init; halt; program {image or root / "tinyuf2.hex"}" -c reset {extra}-c exit')
    return lambda d, args: subprocess.CompletedProcess(args, 0, f'arm-none-eabi-gcc ...\n{line}\n', '')

  def idf_tree(self, root, chip='esp32s3', extra='', args_file='flash_args', no_stub=False, stub_config=None):
    root.mkdir(parents=True, exist_ok=True)
    if stub_config is not None:
      (root / 'sdkconfig').write_text(f'CONFIG_IDF_TARGET="{chip}"\n{stub_config}\n')
    (root / 'flash_args').write_text('--flash-mode dio --flash-freq 80m --flash-size 8MB\n0x0 bootloader/bootloader.bin\n'
                                     '0x410000 tinyuf2.bin\n0x8000 partition_table/partition-table.bin\n'
                                     f'0xe000 ota_data_initial.bin\n{extra}')
    line = (f'cd /opt/esp/idf/components/esptool_py && cmake -D IDF_PATH=/opt/esp/idf '
            f'-D "SERIAL_TOOL=/opt/esp/python_env/idf6.1_py3.12_env/bin/python;-m;esptool;--chip;{chip}" '
            f'-D "SERIAL_TOOL_ARGS=--before=default-reset;--after=hard-reset;{"--no-stub;" if no_stub else ""}'
            f'write-flash;@{args_file}" '
            f'-D SERIAL_TOOL_IS_WRITE_FLASH=1 -D SERIAL_TOOL_FLASH_ARGS_FILE={args_file} '
            f'-D WORKING_DIRECTORY={root} -P /opt/esp/idf/components/esptool_py/run_serial_tool.cmake')
    return lambda d, args: subprocess.CompletedProcess(args, 0, line + '\n', '')

  def test_the_roster_flasher_selects_the_probe_through_configure_defines(self):
    self.assertEqual(cb.roster_flasher(self.config, 'metro_m7_1011'),
                     ({'name': 'jlink', 'uid': '000801012283', 'device': 'MIMXRT1011DAE5A'},
                      ['JLINK_OPTION=-USB 000801012283 -ExitOnError 1 -NoGui 1']))
    self.assertEqual(cb.roster_flasher(self.config, 'stm32h563_nucleo'),
                     ({'name': 'stlink', 'uid': '0023ab', 'device': 'stm32h563zi'}, ['STLINK_SERIAL=0023ab']))
    self.assertEqual(cb.roster_flasher(self.config, 'espressif_esp32s3_devkitc_1'),
                     ({'name': 'esptool', 'uid': 'b1', 'device': 'esp32s3'}, []))   # the tty is chosen at flash time
    self.assertEqual(cb.roster_flasher(self.config, 'max32666fthr'),   # the registry's J-Link, by probe
                     ({'name': 'jlink', 'uid': '000063728732', 'device': 'MAX32665'},
                      ['JLINK_OPTION=-USB 000063728732 -ExitOnError 1 -NoGui 1']))
    for board, err in (('lpcxpresso55s69', 'not the roster form'), ('frdm_k32l2b', 'no HIL flash target'),
                       ('imxrt1060_evk', 'not on')):
      with self.subTest(board), self.assertRaisesRegex(cb.Fail, err):
        cb.roster_flasher(self.config, board)
    # a bench CMSIS-DAP probe the registry does not hold: the openocd on PATH, the provider's, and the probe by serial
    # and USB ID
    fl = {'name': 'openocd', 'uid': 'E6614C311B597D32', 'args': '-f interface/cmsis-dap.cfg -f target/max32665.cfg'}
    self.roster.write_text(json.dumps({'boards': [{'name': 'max32666fthr', 'uid': 'X',
                                                   'flasher': dict(fl, vid_pid='0x2e8a 0x000c')}]}))
    self.assertEqual(cb.roster_flasher(self.config, 'max32666fthr'),
                     ({'name': 'openocd', 'uid': 'E6614C311B597D32', 'device': 'max32665', 'vid_pid': '0x2e8a 0x000c'},
                      ['OPENOCD=openocd', 'OPENOCD_SERIAL=E6614C311B597D32', 'OPENOCD_VID_PID=0x2e8a 0x000c']))
    for vid_pid in (None, '0x2e8a', '0x2e8a 0x000c 0x1366 0x0101', '2e8a 000c', '0x2e8a\t0x000c', '0x2e8a 0x000c;x'):
      self.roster.write_text(json.dumps({'boards': [{'name': 'max32666fthr', 'uid': 'X',
                                                     'flasher': dict(fl, **({'vid_pid': vid_pid} if vid_pid else {}))}]}))
      # the registry refuses a pin outside its own grammar first
      with self.subTest(vid_pid=vid_pid), self.assertRaisesRegex(cb.Fail, 'needs its probe|vid_pid must be'):
        cb.roster_flasher(self.config, 'max32666fthr')

  def test_a_wch_openocd_flasher_names_its_chip_family_by_tinyuf2_device(self):
    entry = {'name': 'ch32v407_r0', 'uid': 'W', 'probe': 'E9B38F066FBB', 'tinyuf2': {'device': 'ch32v4x7'}}
    self.roster.write_text(json.dumps({'boards': [entry]}))
    self.assertEqual(cb.roster_flasher(self.config, 'ch32v407_r0'),
                     ({'name': 'openocd', 'uid': 'E9B38F066FBB', 'device': 'ch32v4x7', 'vid_pid': '0x1a86 0x8010'},
                      ['OPENOCD=openocd', 'OPENOCD_SERIAL=E9B38F066FBB', 'OPENOCD_VID_PID=0x1a86 0x8010']))
    # an unregistered bench WCH-LinkE names its own flasher
    bench = {'name': 'openocd', 'uid': '0123456789AB', 'vid_pid': '0x1234 0x5678', 'args': '-f target/wch-riscv.cfg'}
    self.roster.write_text(json.dumps({'boards': [{'name': 'ch32v407_r0', 'uid': 'W', 'flasher': bench,
                                                   'tinyuf2': {'device': 'ch32v4x7'}}]}))
    with self.assertRaisesRegex(cb.Fail, 'a WCH-LinkE flasher needs "vid_pid": "0x1a86 0x8010"'):
      cb.roster_flasher(self.config, 'ch32v407_r0')
    for what, board in (('no device', dict(entry, tinyuf2={})),
                        ('another family', dict(entry, tinyuf2={'device': 'ch32v20x'})),
                        ('another port', dict(entry, name='max32666fthr'))):
      self.roster.write_text(json.dumps({'boards': [board]}))
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'needs tinyuf2.device naming its chip family'):
        cb.roster_flasher(self.config, board['name'])

  def test_the_generated_wch_openocd_target_names_the_wch_target_cfg_alone(self):
    flasher = {'name': 'openocd', 'uid': 'E9B38F066FBB', 'device': 'ch32v4x7', 'vid_pid': '0x1a86 0x8010'}
    root = self.tmp / 'w'
    options = '-c "adapter serial E9B38F066FBB" -c "adapter usb vid_pid 0x1a86 0x8010"'
    self.assertEqual(cb.flash_binding(flasher, root, self.openocd_tree(root, options=options,
                                                                       cfgs='-f target/wch-riscv.cfg'))['target'],
                     'tinyuf2-openocd')
    with self.assertRaisesRegex(cb.Fail, 'does not flash'):
      cb.flash_binding(flasher, root, self.openocd_tree(root, options=options,
                                                        cfgs='-f interface/cmsis-dap.cfg -f target/wch-riscv.cfg'))

  def test_an_stlink_openocd_flasher_names_its_device_by_tinyuf2_device_and_no_usb_id(self):
    entry = {'name': 'stm32h743nucleo', 'uid': 'S', 'probe': '004C00343137510F39383538',
             'tinyuf2': {'device': 'stm32h743zi'}}
    self.roster.write_text(json.dumps({'boards': [entry]}))
    self.assertEqual(cb.roster_flasher(self.config, 'stm32h743nucleo'),
                     ({'name': 'openocd', 'uid': '004C00343137510F39383538', 'device': 'stm32h743zi'},
                      ['OPENOCD=openocd', 'OPENOCD_SERIAL=004C00343137510F39383538']))
    bench = {'name': 'openocd', 'uid': '0023ab', 'args': '-f interface/stlink.cfg -f target/stm32h7x.cfg'}
    for what, board, err in (
        ('no device', dict(entry, tinyuf2={}), 'needs tinyuf2.device naming the device its target cfg is for'),
        ('a device of no ST-LINK target', dict(entry, tinyuf2={'device': 'stm32h563zi'}), 'needs tinyuf2.device'),
        ('another family cfg', {'name': 'stm32h743nucleo', 'uid': 'S', 'tinyuf2': {'device': 'stm32h743zi'},
                                'flasher': dict(bench, args='-f interface/stlink.cfg -f target/stm32h5x.cfg')},
         'needs tinyuf2.device'),
        ('a USB ID', {'name': 'stm32h743nucleo', 'uid': 'S', 'tinyuf2': {'device': 'stm32h743zi'},
                      'flasher': dict(bench, vid_pid='0x0483 0x374e')}, 'takes no vid_pid'),
        # its build binds the ST-LINK cfgs, which the CMSIS-DAP flasher would not run
        ('CMSIS-DAP args naming it', {'name': 'stm32h743nucleo', 'uid': 'S', 'flasher': dict(
          bench, vid_pid='0x0d28 0x0204', args='-f interface/cmsis-dap.cfg -f target/stm32h743zi.cfg')},
         'stm32h743zi is an ST-LINK device, flashed through -f interface/stlink.cfg -f target/stm32h7x.cfg')):
      self.roster.write_text(json.dumps({'boards': [board]}))
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, err):
        cb.roster_flasher(self.config, 'stm32h743nucleo')

  def test_the_generated_stlink_openocd_target_names_stlink_cfg_and_the_family_cfg(self):
    flasher = {'name': 'openocd', 'uid': '004C00343137510F39383538', 'device': 'stm32h743zi'}
    root, serial = self.tmp / 's', '-c "adapter serial 004C00343137510F39383538"'
    cfgs = '-f interface/stlink.cfg -f target/stm32h7x.cfg'
    self.assertEqual(cb.flash_binding(flasher, root, self.openocd_tree(root, options=serial, cfgs=cfgs))['target'],
                     'tinyuf2-openocd')
    for what, tree in (('a USB ID', dict(options=serial + ' -c "adapter usb vid_pid 0x0483 0x374e"', cfgs=cfgs)),
                       ('CMSIS-DAP', dict(options=serial, cfgs='-f interface/cmsis-dap.cfg -f target/stm32h7x.cfg')),
                       ('another family', dict(options=serial, cfgs='-f interface/stlink.cfg -f target/stm32h5x.cfg'))):
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'does not flash'):
        cb.flash_binding(flasher, root, self.openocd_tree(root, **tree))

  def test_an_esptool_flasher_may_name_the_chips_usj_by_its_mac_form_serial(self):
    usj = '30:ED:A0:00:00:01'   # no registered probe's
    self.roster.write_text(json.dumps({'boards': [{'name': 'espressif_esp32s31_func_core', 'uid': '30EDA0F40A94',
                                                   'flasher': {'name': 'esptool', 'uid': usj},
                                                   'tinyuf2': {'device': 'esp32s31'}}]}))
    self.assertEqual(cb.roster_flasher(self.config, 'espressif_esp32s31_func_core'),
                     ({'name': 'esptool', 'uid': usj, 'device': 'esp32s31'}, []))
    with tempfile.TemporaryDirectory() as d:
      cfg = Path(d) / 'r.json'
      for flasher, t in (({'name': 'esptool', 'uid': usj.lower()}, {'device': 'esp32s3'}),
                         ({'name': 'esptool', 'uid': usj + ':00'}, {'device': 'esp32s3'}),
                         ({'name': 'jlink', 'uid': usj, 'args': '-device MIMXRT1011DAE5A'}, {})):
        cfg.write_text(json.dumps({'boards': [{'name': 'b', 'uid': 'B', 'flasher': flasher, 'tinyuf2': t}]}))
        with self.subTest(flasher), self.assertRaisesRegex(cb.Fail, 'not the roster form'):
          cb.roster_flasher(str(cfg), 'b')

  def test_a_route_binds_the_esptool_bindings_segments(self):
    p4 = 'espressif_p4_function_ev'
    route = {'name': 'openocd_esp', 'uid': '30:ED:A0:E0:C9:02', 'device': 'esp32p4'}
    self.roster.write_text(json.dumps({'boards': [
      {'name': p4, 'uid': 'M', 'flasher': {'name': 'esptool', 'uid': 'b', 'args': '--chip esp32p4'},
       'tinyuf2': {'routes': [{'flasher': {'name': 'openocd_esp', 'uid': '30:ED:A0:E0:C9:02',
                                           'args': '-f board/esp32p4-builtin.cfg'}}]}},
      {'name': 'metro_m7_1011', 'uid': 'U', 'flasher': {'name': 'jlink', 'uid': '1', 'args': '-device MIMXRT1011DAE5A'}}]}))
    self.assertEqual(cb.roster_routes(self.config, p4), [route])
    self.assertEqual(cb.roster_routes(self.config, 'metro_m7_1011'), [])
    inputs = list(cb.FLASH['esptool'][1])
    rec = {'board': p4, 'flash': {'flasher': {'name': 'esptool', 'uid': 'b', 'device': 'esp32p4'}, 'inputs': inputs}}
    self.assertEqual(cb.flash_routes(rec, [route]), {'openocd_esp': {'flasher': route, 'inputs': inputs}})
    with self.assertRaisesRegex(cb.Fail, 'needs the esptool binding of that chip'):
      cb.flash_routes(rec, [dict(route, device='esp32s3')])
    with tempfile.TemporaryDirectory() as d:
      for args in ('-f board/esp32p4-builtin.cfg -c init', '-f interface/esp_usb_jtag.cfg -f target/esp32p4.cfg'):
        cfg = Path(d) / 'r.json'
        cfg.write_text(json.dumps({'boards': [{'name': p4, 'tinyuf2': {'routes': [{'flasher': dict(route, args=args)}]}}]}))
        with self.subTest(args), self.assertRaisesRegex(cb.Fail, 'not the roster form'):
          cb.roster_routes(str(cfg), p4)

  def test_a_roster_naming_a_board_twice_is_refused_as_the_runner_refuses_it(self):
    entry = {'name': 'metro_m7_1011', 'uid': 'U', 'flasher': {'name': 'jlink', 'uid': '1', 'args': '-device MIMXRT1011DAE5A'}}
    self.roster.write_text(json.dumps({'boards': [entry, dict(entry, uid='V')]}))
    for resolve in (cb.roster_flasher, cb.roster_routes):
      with self.subTest(resolve.__name__), self.assertRaisesRegex(cb.Fail, "has 2 entries named 'metro_m7_1011'"):
        resolve(self.config, 'metro_m7_1011')
    with self.assertRaisesRegex(cb.Fail, 'not on'):
      cb.roster_routes(self.config, 'imxrt1060_evk')

  def test_an_unbound_query_returns_ninja_stdout_alone_and_a_timeout_kills_it(self):
    root = self.tmp / 'b'
    with self.fake_tools():
      r = cb.ninja_in('cmake', None, None, root, ['-n', '-v'])
    self.assertEqual(r.stdout, "ninja: Entering directory `x'\n")   # the stderr warning is not in it
    self.assertEqual((r.returncode, r.stderr), (0, 'ninja: warning: on stderr\n'))
    with self.fake_tools(HANG='1'), mock.patch.object(cb, 'NINJA_QUERY_TIMEOUT', 0.5), \
         self.assertRaisesRegex(cb.Fail, '^' + re.escape(f'b: ninja -n -v timed out after {cb.NINJA_QUERY_TIMEOUT}s') + '$'):
      cb.ninja_in('cmake', None, None, root, ['-n', '-v'])
    self.assertFalse(alive(self.hung()[0]))
    self.assertEqual(self.tool_calls('docker'), [])

  def test_a_kill_of_check_builds_process_group_also_ends_its_query(self):
    # as `timeout` ends what it runs: the whole process group, which the query and what it starts never leave
    code = LOAD_CB + 'cb.ninja_in("cmake", None, None, Path(sys.argv[2]), ["-n", "-v"])'
    with self.fake_tools(HANG='1'):
      outer = subprocess.Popen([sys.executable, '-c', code, str(SCRIPT), str(self.tmp / 'b')], cwd=ROOT,
                               start_new_session=True)
    self.wait_hung()
    os.killpg(outer.pid, signal.SIGKILL)
    outer.wait()
    self.assertEqual(len(self.hung()), 2)
    self.assertEqual([pid for pid in self.hung() if alive(pid)], [])

  def test_a_timed_out_idf_query_removes_its_named_container_or_names_the_one_left(self):
    root, name, bound = self.tmp / 'b', f'tinyuf2-query-{os.getpid()}-deadbeef', 0.5
    timed_out = re.escape(f'b: ninja -n -v timed out after {bound}s')
    cases = (('removed', {}, '$'), ('created after the kill', {'CREATE_AFTER': str(bound + 0.1)}, '$'),
             ('still listed', {'RM_EXIT': '1'}, re.escape(f'; container {name} still exists: docker rm -f {name}') + '$'))
    for what, env, tail in cases:
      with self.subTest(what), self.fake_tools(HANG='1', **env), mock.patch.object(cb, 'git', return_value=str(self.tmp)), \
           mock.patch.object(cb.uuid, 'uuid4', return_value=mock.Mock(hex='deadbeef')), \
           mock.patch.object(cb, 'NINJA_QUERY_TIMEOUT', bound), mock.patch.object(cb, 'CONTAINER_SETTLE', 1), \
           mock.patch.object(cb, 'CONTAINER_GONE_WAIT', 3), self.assertRaisesRegex(cb.Fail, '^' + timed_out + tail):
        try:
          cb.ninja_in('idf', 'docker', 'idf:image', root, ['-n', '-v'])
        finally:
          query = next(c for c in self.tool_calls('docker') if c[0] == 'run')
          self.assertEqual((query[query.index('--name') + 1], query[-6:]), (name, ['idf:image', 'ninja', '-C', str(root), '-n', '-v']))
          self.assertEqual([c for c in self.tool_calls('docker') if c[0] == 'rm'][0], ['rm', '-f', name])
          # absent once is not gone: a create pending at the kill lands later and is removed too
          end = time.monotonic() + 5
          while 'CREATE_AFTER' in env and 'daemon created' not in self.tools_log.read_text() and time.monotonic() < end:
            time.sleep(0.05)
          self.assertEqual((self.tmp / 'container').exists(), bool(env.get('RM_EXIT')))
    calls = []

    def no_docker(cmd, **k):   # the query times out, then docker is gone
      calls.append(cmd)
      raise subprocess.TimeoutExpired(cmd, bound) if len(calls) == 1 else FileNotFoundError('docker')
    with mock.patch.object(cb, 'git', return_value=str(self.tmp)), mock.patch.object(cb, 'NINJA_QUERY_TIMEOUT', bound), \
         mock.patch.object(cb.uuid, 'uuid4', return_value=mock.Mock(hex='deadbeef')), \
         mock.patch.object(cb.subprocess, 'run', no_docker), \
         self.assertRaisesRegex(cb.Fail, '^' + timed_out + re.escape(f'; docker failed (docker), so container {name} may be left')):
      cb.ninja_in('idf', 'docker', 'idf:image', root, ['-n', '-v'])

  def test_an_interrupted_idf_query_is_killed_and_its_container_removed_and_the_interruption_kept(self):
    root, name, communicate = self.tmp / 'b', f'tinyuf2-query-{os.getpid()}-deadbeef', subprocess.Popen.communicate
    for what, env, err in (('removed', {}, ''), ('still listed', {'RM_EXIT': '1'},
                                                 f'b: interrupted ninja -n -v; container {name} still exists: docker rm -f {name}\n')):
      interrupted = []

      def ctrl_c(p, *a, **k):   # the query's own communicate only: container_left's docker calls run as usual
        if not interrupted:
          interrupted.append(p.pid)
          raise KeyboardInterrupt
        return communicate(p, *a, **k)
      stderr = io.StringIO()
      with self.subTest(what), self.fake_tools(HANG='1', **env), mock.patch.object(cb, 'git', return_value=str(self.tmp)), \
           mock.patch.object(cb.uuid, 'uuid4', return_value=mock.Mock(hex='deadbeef')), \
           mock.patch.object(subprocess.Popen, 'communicate', ctrl_c), mock.patch.object(cb, 'CONTAINER_SETTLE', 0.2), \
           mock.patch.object(cb, 'CONTAINER_GONE_WAIT', 0.5), contextlib.redirect_stderr(stderr), \
           self.assertRaises(KeyboardInterrupt):
        (self.tmp / 'container').touch()   # created before the interruption
        cb.ninja_in('idf', 'docker', 'idf:image', root, ['-n', '-v'])
      self.assertEqual((stderr.getvalue(), (self.tmp / 'container').exists()), (err, bool(env)))
      self.assertIn(['rm', '-f', name], self.tool_calls('docker'))
      self.assertFalse(alive(interrupted[0]))

  def test_each_unbound_idf_query_gets_a_distinct_container_name(self):
    root = self.tmp / 'b'
    ids = [mock.Mock(hex='first'), mock.Mock(hex='second')]
    with self.fake_tools(), mock.patch.object(cb, 'git', return_value=str(self.tmp)), \
         mock.patch.object(cb.uuid, 'uuid4', side_effect=ids):
      cb.ninja_in('idf', 'docker', 'idf:image', root, ['-n', '-v'])
      cb.ninja_in('idf', 'docker', 'idf:image', root, ['-t', 'commands'])
    names = [c[c.index('--name') + 1] for c in self.tool_calls('docker') if c[0] == 'run']
    self.assertEqual(names, [f'tinyuf2-query-{os.getpid()}-first', f'tinyuf2-query-{os.getpid()}-second'])

  def test_an_unbound_idf_querys_container_is_named_for_the_pid_and_a_uuid4(self):   # as hil-contract documents it
    with self.fake_tools(), mock.patch.object(cb, 'git', return_value=str(self.tmp)):
      cb.ninja_in('idf', 'docker', 'idf:image', self.tmp / 'b', ['-n', '-v'])
    [name] = [c[c.index('--name') + 1] for c in self.tool_calls('docker') if c[0] == 'run']
    self.assertRegex(name, '^' + re.escape(f'tinyuf2-query-{os.getpid()}-') + '[0-9a-f]{32}$')

  def test_the_build_time_commands_query_reads_ninjas_stdout_and_reports_its_stderr(self):
    # a real query through the unbound ninja_in: a failure's diagnostic is on stderr only, a warning there is never
    # parsed as a command (#572 B1)
    flasher = {'name': 'jlink', 'uid': '000801012283', 'device': 'MIMXRT1011DAE5A'}
    root, query = self.tmp / 'b', functools.partial(cb.ninja_in, 'cmake', None, None)
    with self.fake_tools(UNKNOWN_TARGET='1'), \
         self.assertRaisesRegex(cb.Fail, re.escape("ninja: error: unknown target 'tinyuf2-jlink'")):
      cb.flash_binding(flasher, root, query)
    line = self.jlink_tree(root)(root, [])
    with self.fake_tools(STDOUT=line.stdout.strip()):
      self.assertEqual(cb.flash_binding(flasher, root, query)['command'], line.stdout.splitlines()[1])
    self.assertEqual(self.tool_calls('ninja'), [['-C', str(root), '-t', 'commands', 'tinyuf2-jlink']])

  def test_the_generated_jlink_target_must_name_the_roster_probe_and_the_build_image(self):
    flasher = {'name': 'jlink', 'uid': '000801012283', 'device': 'MIMXRT1011DAE5A'}
    root = self.tmp / 'b'
    out = cb.flash_binding(flasher, root, self.jlink_tree(root))
    self.assertEqual((out['target'], out['inputs']), ('tinyuf2-jlink', ['tinyuf2.jlink', 'tinyuf2.hex']))
    for what, tree in (('another probe', dict(options='-USB 1 -ExitOnError 1 -NoGui 1')),
                       ('no exit on error', dict(options='-USB 000801012283')),
                       ('two probes', dict(options='-USB 000801012283 -USB 2 -ExitOnError 1 -NoGui 1')),
                       ('jtag', dict(interface='jtag')),
                       ('the device in another spelling', dict(device='mimxrt1011dae5a')),
                       ('another image', dict(script=f'halt\nloadfile {self.tmp / "other.hex"}\nr\ngo\nexit')),
                       ('a second image', dict(script=f'halt\nloadfile {root / "tinyuf2.hex"}\nloadfile /tmp/o.hex\nr\ngo\nexit'))):
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'does not flash'):
        cb.flash_binding(flasher, root, self.jlink_tree(root, **tree))

  def test_the_generated_stlink_target_must_name_the_roster_probe_and_the_build_hex(self):
    flasher = {'name': 'stlink', 'uid': '0023ab', 'device': 'stm32h563zi'}
    root = self.tmp / 's'
    out = cb.flash_binding(flasher, root, self.stlink_tree(root))
    self.assertEqual((out['target'], out['inputs']), ('tinyuf2-stlink', ['tinyuf2.hex']))
    for what, tree in (('no probe serial', dict(connect='port=swd')),
                       ('another probe', dict(connect='port=swd sn=1')),
                       ('another connect mode', dict(connect='port=swd sn=0023ab mode=UR')),
                       ('the ELF', dict(image=root / 'tinyuf2.elf')),
                       ('another image', dict(image=self.tmp / 'other.hex')),
                       ('no start', dict(go='')),
                       ('a second write', dict(go=f'--go --write {self.tmp / "o.hex"}'))):
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'does not flash'):
        cb.flash_binding(flasher, root, self.stlink_tree(root, **tree))

  def test_the_generated_openocd_target_must_name_the_roster_probe_cfgs_and_the_build_hex(self):
    flasher = {'name': 'openocd', 'uid': 'E6614C311B597D32', 'device': 'max32665', 'vid_pid': '0x2e8a 0x000c'}
    root = self.tmp / 'o'
    out = cb.flash_binding(flasher, root, self.openocd_tree(root))
    self.assertEqual((out['target'], out['inputs']), ('tinyuf2-openocd', ['tinyuf2.hex']))
    serial, pin = '-c "adapter serial E6614C311B597D32"', '-c "adapter usb vid_pid 0x2e8a 0x000c"'
    for what, tree in (('no probe serial', dict(options=pin)),
                       ('another probe', dict(options='-c "adapter serial 1" ' + pin)),
                       ('no USB ID', dict(options=serial)),
                       ('another USB ID', dict(options=serial + ' -c "adapter usb vid_pid 0x1366 0x0101"')),
                       ('another target', dict(cfgs='-f interface/cmsis-dap.cfg -f target/max32690.cfg')),
                       ('another interface', dict(cfgs='-f interface/jlink.cfg -f target/max32665.cfg')),
                       ('the ELF', dict(image=root / 'tinyuf2.elf')),
                       ('another image', dict(image=self.tmp / 'other.hex')),
                       ('the ADI fork', dict(tool='/home/u/app/openocd_adi/src/openocd')),
                       ('a script dir', dict(extra='-s /home/u/app/openocd_adi/tcl ')),
                       ('a second program', dict(extra=f'-c "program {self.tmp / "o.hex"}" '))):
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'does not flash'):
        cb.flash_binding(flasher, root, self.openocd_tree(root, **tree))
    # a checkout whose path names openocd: only the command that runs it is the target's
    noisy = self.openocd_tree(root)
    query = lambda d, args: subprocess.CompletedProcess(   # noqa: E731
      args, 0, f'cd /w/hil--openocd-session/b && /usr/bin/cc -c /w/hil--openocd-session/x.c\n{noisy(d, args).stdout}', '')
    self.assertEqual(cb.flash_binding(flasher, root, query)['command'], noisy(root, []).stdout.splitlines()[1])

  def test_the_idf_flash_target_must_write_flash_args_for_the_roster_chip(self):
    flasher = {'name': 'esptool', 'uid': 'b1', 'device': 'esp32s3'}
    root = self.tmp / 'e'
    out = cb.flash_binding(flasher, root, self.idf_tree(root))
    self.assertEqual(out['inputs'][0], 'flash_args')
    for what, tree in (('another chip', dict(chip='esp32s2')),
                       ('a chip prefix', dict(chip='esp32s3WRONG')),
                       ('another argument file', dict(args_file='flash_args.extra')),
                       ('another segment', dict(extra='0x10000 app.bin\n'))):
      with self.subTest(what), self.assertRaisesRegex(cb.Fail, 'does not flash'):
        cb.flash_binding(flasher, root, self.idf_tree(root, **tree))

  def test_the_idf_flash_target_runs_no_stub_only_where_the_build_disables_it(self):
    flasher = {'name': 'esptool', 'uid': '30:ED:A0:F4:0A:94', 'device': 'esp32s31'}
    for i, (config, no_stub, ok) in enumerate((('CONFIG_ESPTOOLPY_NO_STUB=y', True, True),
                                               ('# CONFIG_ESPTOOLPY_NO_STUB is not set', False, True),
                                               ('CONFIG_ESPTOOLPY_NO_STUB=y', False, False),
                                               ('# CONFIG_ESPTOOLPY_NO_STUB is not set', True, False))):
      root = self.tmp / f's31-{i}'
      tree = self.idf_tree(root, chip='esp32s31', no_stub=no_stub, stub_config=config)
      with self.subTest(config=config, no_stub=no_stub):
        if ok:
          self.assertEqual(cb.flash_binding(flasher, root, tree)['flasher'], flasher)
        else:
          with self.assertRaisesRegex(cb.Fail, 'does not flash'):
            cb.flash_binding(flasher, root, tree)

  def test_a_hil_record_pins_the_target_inputs_and_holds_the_build_lock(self):
    args = mock.Mock(shared=True, define=[], verbose=False, idf='docker', variant=None, build_dir=None)
    built = []

    def fake_cmake(port, board, root, defines, log, verbose):
      built.append(defines)
      lock = root.with_name(root.name + '.lock')
      with open(lock) as f, self.assertRaises(BlockingIOError):   # held while the build runs
        cb.fcntl.flock(f, cb.fcntl.LOCK_EX | cb.fcntl.LOCK_NB)
      for rel in ('_bin/tinyuf2.bin', '_bin/tinyuf2.hex', '_bin/apps/blinky.uf2', 'tinyuf2.hex',
                  *(f for f in cb.FACTS_FILES if f != 'board_facts.o')):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
      return True

    def fake_facts(main, root, log, verbose):
      (root / 'board_facts.o').write_text('o')
      return ''
    build_dir = self.tmp / 'cmake-build'   # absent: the first shared build creates it before its lock
    with mock.patch.object(cb, 'BUILD_DIR', build_dir), mock.patch.object(cb, 'check_deps', lambda p: None), \
         mock.patch.object(cb, 'check_tools', lambda *a: None), mock.patch.object(cb, 'build_cmake', fake_cmake), \
         mock.patch.object(cb, 'expected_artifacts', lambda *a: []), mock.patch.object(cb, 'compile_facts', fake_facts), \
         mock.patch.object(cb, 'main_command', lambda root: {'command': f'{sys.executable} -c 1'}), \
         mock.patch.object(cb, 'ninja_in', lambda backend, mode, image, root, args: self.jlink_tree(root)(root, args)):
      rec = cb.build_board('metro_m7_1011', 'cmake', args, {}, cb.roster_flasher(self.config, 'metro_m7_1011'))
    self.assertEqual(rec['status'], 'ok', rec)
    self.assertEqual(built, [['JLINK_OPTION=-USB 000801012283 -ExitOnError 1 -NoGui 1']])
    self.assertIn('tinyuf2.hex', rec['sha256'])
    self.assertIn('tinyuf2.jlink', rec['sha256'])
    self.assertLessEqual(set(cb.FACTS_FILES), set(rec['sha256']))   # what the runner reads the board facts from
    self.assertEqual(rec['flash']['defines'], ['JLINK_OPTION=-USB 000801012283 -ExitOnError 1 -NoGui 1'])
    self.assertEqual(set(rec['compiler']), {'path', 'version'})   # what a hosted record is pinned by

  def test_a_hil_record_binds_the_agentrc_it_loaded_beside_its_input(self):
    argv = ['--board', 'metro_m7_1011', '--shared', '--hil-config', self.config]
    boot = cb.agentrc()
    code, r = run_main(argv)
    self.assertEqual((code, r['agentrc']), (0, boot.helper().portable(boot.identity())))
    self.assertNotIn('agentrc', r['input'])
    self.assertNotIn('agentrc', run_main(['--board', 'metro_m7_1011'])[1])   # no HIL record, no binding
    changed = 'skills/hil/scripts/hil_boards.py'
    with mock.patch.object(boot.helper(), 'drift', return_value=[changed]):
      code, r = run_main(argv)
    self.assertEqual((code, r['pass'], 'agentrc' in r), (2, False, False))
    self.assertIn(f'agentrc {changed} changed since this process loaded it: rebuild', r['error'])

  def test_a_hil_record_takes_probe_selection_only_from_the_roster(self):
    for argv in (['--board', 'metro_m7_1011', '--shared', '--hil-config', self.config, '-D', 'JLINK_OPTION=-USB 1'],
                 ['--board', 'metro_m7_1011', '--shared', '--hil-config', self.config, '-D', 'ESPPORT:STRING=/dev/x'],
                 ['--board', 'max32666fthr', '--shared', '--hil-config', self.config, '-D', 'OPENOCD=/opt/openocd'],
                 ['--board', 'max32666fthr', '--shared', '--hil-config', self.config, '-D', 'OPENOCD_VID_PID=0x1 0x2'],
                 ['--board', 'metro_m7_1011', '--hil-config', self.config]):
      with self.subTest(argv), contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as e:
        cb.main(argv)
      self.assertEqual(e.exception.code, 2)
      self.assertIn('usage', json.loads(out.getvalue())['error'])


class IdfBuildContainer(FakeTools, unittest.TestCase):
  """The ESP-IDF docker build runs in a container named for it, removed when its client is stopped or killed."""

  def setUp(self):
    tmp = build_tmpdir()
    self.addCleanup(tmp.cleanup)
    self.tmp = Path(tmp.name)
    self.root = self.tmp / 'b'
    self.root.mkdir()
    self.log = self.root / 'check_build.log'
    for p in (mock.patch.object(cb, 'git', return_value=str(self.tmp)), mock.patch.object(cb, 'CONTAINER_SETTLE', 0.2),
              mock.patch.object(cb, 'CONTAINER_GONE_WAIT', 0.5)):
      p.start()
      self.addCleanup(p.stop)

  def build(self, idf_mode='docker'):
    return cb.build_idf('espressif_esp32s3_devkitc_1', self.root, ['LOG=2'], self.log, False, idf_mode, 'idf:image')

  def fresh(self):
    """Before each subtest's hang: the last one's processes gone, and its pids and log with them."""
    self.kill_hung()
    self.pids.unlink(missing_ok=True)
    self.log.unlink(missing_ok=True)

  def names(self):
    return [c[c.index('--name') + 1] for c in self.tool_calls('docker') if c[0] == 'run']

  def after_hang(self, act):
    """`act(pids)` once the hung client and its grandchild are up, from another thread."""
    t = threading.Thread(target=lambda: act(self.wait_hung()))
    t.start()
    self.addCleanup(t.join)

  def check_build(self, code, **env):
    """A process running check_build's docker build of `self.root` (LOAD_CB + `code` + the build), as a script:
    with its SIGTERM handler."""
    code = (LOAD_CB + 'cb.exit_on_sigterm(); cb.CONTAINER_SETTLE = 0.2; cb.CONTAINER_GONE_WAIT = 0.5; '
            'root = Path(sys.argv[2]); cb.git = lambda *a: sys.argv[3]; ' + code +
            'cb.build_idf("espressif_esp32s3_devkitc_1", root, [], root / "check_build.log", False, "docker", "idf:image")')
    return subprocess.Popen([sys.executable, '-c', code, str(SCRIPT), str(self.root), str(self.tmp)], cwd=ROOT,
                            stderr=subprocess.PIPE, text=True)

  def test_each_build_runs_in_a_container_of_its_own_name_and_a_pass_removes_nothing(self):
    with self.fake_tools():
      self.assertTrue(self.build())
      self.assertTrue(self.build())
    names = self.names()
    self.assertEqual(len(set(names)), 2)
    for name in names:
      self.assertRegex(name, '^' + re.escape(f'tinyuf2-build-{os.getpid()}-') + '[0-9a-f]{32}$')
    line = [l for l in self.tools_log.read_text().splitlines() if l.startswith('docker run')][-1]
    self.assertTrue(line.startswith(' '.join(cb.idf_docker(self.root, name=names[-1]) + ['idf:image', 'bash', '-c', ''])),
                    line)
    self.assertLessEqual({'-DBOARD=espressif_esp32s3_devkitc_1', '-DLOG=2', f'-DARTIFACT_PATH={self.root}/_bin', 'build'},
                         set(line.split()))
    self.assertEqual([c[0] for c in self.tool_calls('docker')], ['run', 'run'])
    log = self.log.read_text().splitlines()[-3:]
    self.assertEqual((log[0], sorted(log[1:])), ('$ ' + line, ["ninja: Entering directory `x'", 'ninja: warning: on stderr']))

  def test_a_failed_build_stays_failed_and_removes_only_its_own_container(self):
    with self.fake_tools(UNKNOWN_TARGET='1'):   # the fake daemon keeps the failed run's container
      self.assertFalse(self.build())
    name = self.names()[0]
    self.assertEqual({tuple(c) for c in self.tool_calls('docker') if c[0] != 'run'},
                     {('rm', '-f', name), ('ps', '-aq', '-f', f'name=^{name}$')})
    self.assertFalse((self.tmp / 'container').exists())
    self.assertIn('ninja: error: unknown target', self.log.read_text())
    self.assertNotIn('docker rm', self.log.read_text())

  def test_ctrl_c_reaps_the_client_and_removes_its_container_or_names_it(self):
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    self.addCleanup(signal.signal, signal.SIGINT, old)
    main = threading.get_ident()
    for what, env in (('removed', {}), ('still listed', {'RM_EXIT': '1'})):
      stderr = io.StringIO()
      with self.subTest(what), self.fake_tools(HANG='1', **env), contextlib.redirect_stderr(stderr):
        self.fresh()
        self.after_hang(lambda pids: signal.pthread_kill(main, signal.SIGINT))   # during run()'s streaming read
        with self.assertRaises(KeyboardInterrupt):
          self.build()
        client, name = self.hung()[0], self.names()[0]
        self.assertFalse(Path(f'/proc/{client}').exists())   # gone, not a zombie: reaped before the cleanup
        self.assertIn(['rm', '-f', name], self.tool_calls('docker'))
        left = f'b: interrupted docker build; container {name} still exists: docker rm -f {name}' if env else ''
        self.assertEqual(((self.tmp / 'container').exists(), stderr.getvalue().strip()), (bool(env), left))
        self.assertEqual(self.log.read_text().splitlines()[-1] == left, bool(env))

  def test_a_killed_client_fails_the_build_and_its_container_is_removed_or_named(self):
    kill = lambda pids: [os.kill(pid, signal.SIGKILL) for pid in pids]   # check_build lives on, no exception
    for what, env, tail in (('removed', {}, ''),
                            ('still listed', {'RM_EXIT': '1'}, 'container {n} still exists: docker rm -f {n}'),
                            ('docker ps failing', {'PS_EXIT': '1'}, 'docker ps failed (Cannot connect to the Docker daemon), '
                                                                     'so container {n} may be left: docker rm -f {n}')):
      with self.subTest(what), self.fake_tools(HANG='1', **env):
        self.fresh()
        self.after_hang(kill)
        start = time.monotonic()
        self.assertFalse(self.build())
        self.assertLess(time.monotonic() - start, 10)
        name, last = self.names()[0], self.log.read_text().splitlines()[-1]
        self.assertIn(['rm', '-f', name], self.tool_calls('docker'))
        self.assertEqual((self.tmp / 'container').exists(), 'RM_EXIT' in env)
        if tail:
          self.assertEqual(last, 'b: docker run exited -9; ' + tail.format(n=name))
        else:
          self.assertNotIn('docker rm', self.log.read_text())

  def test_an_interrupt_of_a_killed_clients_cleanup_names_the_container_and_is_kept(self):
    stderr = io.StringIO()
    with self.fake_tools(HANG='1'), contextlib.redirect_stderr(stderr), \
         mock.patch.object(cb, 'container_left', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
      self.after_hang(lambda pids: [os.kill(pid, signal.SIGKILL) for pid in pids])
      self.build()
    name = self.names()[0]
    left = f'b: docker run exited -9; cleanup interrupted, so container {name} may be left: docker rm -f {name}'
    self.assertEqual((self.log.read_text().splitlines()[-1], stderr.getvalue().strip()), (left, left))

  def test_a_sigterm_to_check_build_ends_it_through_the_cleanup(self):
    # a real SIGTERM to a process running check_build's build with its handler: no mocked exception
    with self.fake_tools(HANG='1'):
      outer = self.check_build('')
      self.wait_hung()
      outer.send_signal(signal.SIGTERM)
      _, err = outer.communicate(timeout=30)
    self.assertEqual((outer.returncode, err), (128 + signal.SIGTERM, ''))
    self.assertFalse(alive(self.hung()[0]))
    self.assertIn(['rm', '-f', self.names()[0]], self.tool_calls('docker'))
    self.assertFalse((self.tmp / 'container').exists())

  def test_a_second_interrupt_during_the_cleanup_keeps_the_first_and_names_the_container(self):
    removing = self.tmp / 'removing'
    with self.fake_tools(HANG='1', RM_HANG=str(removing)):
      outer = self.check_build('')
      self.wait_hung()
      outer.send_signal(signal.SIGTERM)
      end = time.monotonic() + 10
      while not removing.exists() and time.monotonic() < end:
        time.sleep(0.05)
      outer.send_signal(signal.SIGINT)   # during the blocked `docker rm`
      _, err = outer.communicate(timeout=30)
    name = self.names()[0]
    left = f'b: interrupted docker build; cleanup interrupted, so container {name} may be left: docker rm -f {name}'
    self.assertEqual((outer.returncode, err.strip(), self.log.read_text().splitlines()[-1]),
                     (128 + signal.SIGTERM, left, left))

  def test_the_diagnostic_cannot_mask_the_interruption(self):
    stderr = mock.Mock(write=mock.Mock(side_effect=OSError('stderr closed')))
    with mock.patch.object(cb, 'run', side_effect=SystemExit(128 + signal.SIGTERM)), \
         mock.patch.object(cb, 'container_left', return_value='; container x still exists: docker rm -f x'), \
         mock.patch('builtins.open', side_effect=OSError('log unwritable')), contextlib.redirect_stderr(stderr), \
         self.assertRaises(SystemExit) as stopped:
      self.build()
    self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
    stderr.write.assert_called()

  def test_a_local_idf_build_runs_no_docker_cleanup(self):
    with mock.patch.object(cb, 'run', return_value=1) as run, mock.patch.object(cb, 'container_left') as left:
      self.assertFalse(self.build('local'))
    self.assertEqual(run.call_args[0][0][0], 'idf.py')
    left.assert_not_called()
    with mock.patch.object(cb, 'run', side_effect=KeyboardInterrupt), mock.patch.object(cb, 'container_left') as left, \
         self.assertRaises(KeyboardInterrupt):
      self.build('local')
    left.assert_not_called()


class Ghostfat(unittest.TestCase):
  @staticmethod
  def fake_selftest(cmd, log, verbose, cwd=None):
    """Configure passes; the selftest target leaves build files and fails its comparison."""
    root = Path(cmd[cmd.index('-B') + 1] if '-B' in cmd else cmd[cmd.index('--build') + 1])
    (root / 'CMakeFiles').mkdir(exist_ok=True)
    (root / 'tinyuf2').write_text('x')
    if 'selftest' in cmd:
      log.write_text('comparing against known good disk image\nFAIL: (-10) FILES_NOT_IDENTICAL\n')
      return 1
    return 0

  def test_a_failed_comparison_fails_and_keeps_only_the_log(self):
    with build_tmpdir() as tmp, mock.patch.object(cb, 'BUILD_DIR', Path(tmp)), \
         mock.patch.object(cb, 'boards_of', lambda port: ['4k']), \
         mock.patch.object(cb, 'run', self.fake_selftest):
      [rec] = cb.run_ghostfat(False)
      root = Path(tmp) / f'cmake-build-agent-{cb.os.getpid()}-ghostfat-4k'
      self.assertEqual((rec['status'], rec['firstError']), ('failed', 'FAIL: (-10) FILES_NOT_IDENTICAL'))
      self.assertEqual([p.name for p in root.iterdir()], ['check_build.log'])


class BackendCommands(unittest.TestCase):
  """Each backend builds into the root it is given and nowhere in the source tree."""

  def setUp(self):
    self.root = cb.BUILD_DIR / 'cmake-build-agent-0-x'
    self.calls = []

  def capture(self, results=()):
    results = list(results)

    def run(cmd, log, verbose, cwd=cb.ROOT):
      self.calls.append([str(c) for c in cmd])
      return results.pop(0) if results else 0
    return mock.patch.object(cb, 'run', run)

  def test_cmake_configures_into_the_root_with_artifacts_there(self):
    with self.capture():
      ok = cb.build_cmake('stm32f4', 'feather_stm32f405_express', self.root, ['LOG=2'], Path('log'), False)
    self.assertTrue(ok)
    cfg, build = self.calls
    self.assertEqual(cfg[cfg.index('-B') + 1], str(self.root))
    self.assertIn(f'-DARTIFACT_PATH={self.root / "_bin"}', cfg)
    self.assertIn('-DLOG=2', cfg)
    self.assertEqual(build, ['cmake', '--build', str(self.root)])

  def test_cmake_configure_failure_skips_the_build(self):
    with self.capture([1]):
      ok = cb.build_cmake('stm32f4', 'feather_stm32f405_express', self.root, [], Path('log'), False)
    self.assertFalse(ok)
    self.assertEqual(len(self.calls), 1)

  def test_idf_runs_ci_image_with_the_git_common_dir_mounted(self):
    with self.capture([1]), mock.patch.object(cb, 'git', lambda *a: '/srv/repo/.git\n'):
      ok = cb.build_idf('espressif_esp32s3_devkitm_1', self.root, ['LOG=2'], Path('log'), False, 'docker',
                           'espressif/idf:v6.1')
    self.assertFalse(ok)
    [cmd] = self.calls
    self.assertEqual(cmd[:2], ['docker', 'run'])
    self.assertIn('espressif/idf:v6.1', cmd)
    mounts = {cmd[i + 1] for i, c in enumerate(cmd) if c == '-v'}
    self.assertLessEqual({f'{cb.ROOT}:{cb.ROOT}', '/srv/repo/.git:/srv/repo/.git'}, mounts)
    inner = cmd[-1]
    self.assertIn(f'-B {self.root}', inner)
    self.assertIn(f'-DARTIFACT_PATH={self.root / "_bin"}', inner)
    self.assertIn('-DLOG=2', inner)

  def test_expected_artifacts_per_backend(self):
    names = lambda port, board, backend: {str(p.relative_to(self.root))
                                          for p in cb.expected_artifacts(port, board, backend, self.root)}
    self.assertEqual(names('stm32f4', 'feather_stm32f405_express', 'cmake'),
                     {'_bin/tinyuf2.bin', '_bin/tinyuf2.hex', '_bin/apps/update-tinyuf2.uf2', '_bin/apps/blinky.uf2',
                      '_bin/apps/erase_firmware.uf2'})
    self.assertLessEqual({'_bin/combined.bin', '_bin/apps/update-tinyuf2.uf2'},
                         names('espressif', 'espressif_esp32s3_devkitm_1', 'idf'))
    for port, board in (('stm32l4', 'swan_r5'), ('kinetis_k32l2', 'frdm_k32l2b'), ('ch32v20x', 'ch32v203_r0_1v0')):
      self.assertEqual(names(port, board, 'cmake'), {'_bin/tinyuf2.bin', '_bin/tinyuf2.hex'}, board)   # no apps
    # mimxrt10xx copies its self-update image to ARTIFACT_PATH instead of building apps/self_update;
    # its board-conditional apps are expected on their boards only
    rt = {'_bin/tinyuf2.bin', '_bin/tinyuf2.hex', '_bin/apps/update-tinyuf2.uf2', '_bin/apps/blinky.uf2',
          '_bin/apps/erase_firmware.uf2', '_bin/apps/dfu_runtime.uf2'}
    self.assertEqual(names('mimxrt10xx', 'metro_m7_1011', 'cmake'),
                     rt | {'_bin/apps/esp32programmer.uf2', '_bin/apps/factory_test.uf2'})
    self.assertEqual(names('mimxrt10xx', 'metro_m7_1011_sd', 'cmake'), rt | {'_bin/apps/factory_test_metro_sd.uf2'})
    self.assertEqual(names('mimxrt10xx', 'imxrt1060_evk', 'cmake'), rt)
    self.assertEqual(names('stm32f3', 'stm32f303disco', 'cmake'),
                     {'_bin/tinyuf2.bin', '_bin/tinyuf2.hex', '_bin/apps/update-tinyuf2.uf2', '_bin/apps/blinky.uf2'})
    for board in ('daisy_seed', 'mini_stm32h750_v11', 'stm32h743nucleo'):   # its cmake build has no self-update
      self.assertEqual(names('stm32h7', board, 'cmake'),
                       {'_bin/tinyuf2.bin', '_bin/tinyuf2.hex', '_bin/apps/blinky.uf2', '_bin/apps/erase_firmware.uf2'},
                       board)


class FirstError(unittest.TestCase):
  def test_compiler_diagnostic_beats_ninjas_failed_line(self):
    log = 'FAILED: CMakeFiles/tinyuf2.dir/src/main.c.obj\n/x/src/main.c:12:3: error: unknown type name\n'
    self.assertEqual(cb.first_error(log), '/x/src/main.c:12:3: error: unknown type name')

  def test_cmake_error_is_reported_with_its_message(self):
    log = ('[736/1124] Building C object esp-idf/mbedtls/mbedtls/library/CMakeFiles/mbedx509.dir/error.c.obj\n'
           'FAILED: bootloader-prefix/src/bootloader-stamp/bootloader-configure\n'
           'CMake Error at /opt/esp/idf/tools/cmake/build.cmake:380 (message):\n'
           '\n'
           "  Failed to resolve component 'usb' required by component 'main'\n"
           'Call Stack (most recent call first):\n')
    self.assertEqual(cb.first_error(log), 'CMake Error at /opt/esp/idf/tools/cmake/build.cmake:380 (message): '
                                          "Failed to resolve component 'usb' required by component 'main'")

  def test_cmake_error_with_its_message_on_the_line(self):
    log = 'CMake Error: The source directory "/x" does not exist.\n  next\n'
    self.assertEqual(cb.first_error(log), 'CMake Error: The source directory "/x" does not exist.')

  def test_cmake_error_in_form_takes_its_message(self):
    log = 'CMake Error in main/CMakeLists.txt:\n  Target "x" links to itself.\n'
    self.assertEqual(cb.first_error(log), 'CMake Error in main/CMakeLists.txt: Target "x" links to itself.')

  def test_cmake_error_header_takes_no_indented_line_after_a_progress_line(self):
    log = 'CMake Error at CMakeLists.txt:3 (message):\n[2/3] Running another command\n  unrelated output\n'
    self.assertEqual(cb.first_error(log), 'CMake Error at CMakeLists.txt:3 (message):')

  def test_cmake_error_header_takes_no_unindented_line(self):
    log = 'CMake Error at CMakeLists.txt:3 (message):\nninja: build stopped: subcommand failed.\n'
    self.assertEqual(cb.first_error(log), 'CMake Error at CMakeLists.txt:3 (message):')

  def test_cmake_error_with_continuation_is_capped(self):
    log = 'CMake Error at CMakeLists.txt:3 (message):\n  ' + 'x' * 500 + '\n'
    self.assertEqual(len(cb.first_error(log)), 400)

  def test_fallback_skips_progress_lines(self):
    log = '[5/9] Building C object x/error.c.obj\nninja: error: loading build.ninja\n'
    self.assertEqual(cb.first_error(log), 'ninja: error: loading build.ninja')

  def test_a_failed_script_test_is_named_with_its_exception_line(self):
    """From unittest's own report: a multi-line assertion message, a chained exception, and a docstring that unittest
    prints under the test's id."""
    with tempfile.TemporaryDirectory() as tmp:
      Path(tmp, 'test_contract.py').write_text(
        'import unittest\n'
        'class Contract(unittest.TestCase):\n'
        '  def test_diff(self):\n'
        '    self.assertEqual({"a": 1, "b": [1, 2]}, {"a": 2, "b": [1, 3]})\n'
        '  def test_chained(self):\n'
        '    try:\n'
        '      {}["k"]\n'
        '    except KeyError as e:\n'
        '      raise RuntimeError("wrapped") from e\n'
        '  def test_documented(self):\n'
        '    """A docstring line."""\n'
        '    self.fail("documented")\n')
      for test, verdict, exc in (
          ('test_diff', 'FAIL', "AssertionError: {'a': 1, 'b': [1, 2]} != {'a': 2, 'b': [1, 3]}"),
          ('test_chained', 'ERROR', 'RuntimeError: wrapped'),
          ('test_documented', 'FAIL', 'AssertionError: documented')):
        with self.subTest(test):
          real = subprocess.run([sys.executable, '-m', 'unittest', f'test_contract.Contract.{test}'],
                                capture_output=True, text=True, cwd=tmp)
          with mock.patch.object(cb.subprocess, 'run', return_value=real):
            rec = cb.run_tests()
          self.assertEqual(rec['status'], 'failed')
          pattern = rf'^{verdict}: {test} \(test_contract\.Contract[^)]*\): {re.escape(exc)}$'
          self.assertRegex(rec['firstError'], pattern)


if __name__ == '__main__':
  unittest.main()
