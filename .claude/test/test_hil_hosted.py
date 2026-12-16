#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# A record built off the rig (a hosted runner, or the dev PC of a remote run) and admitted on the rig (hil_hosted.py):
# the pack, and admission's refusal of a board, roster, record, compiler or file that differs. check_build is stubbed;
# the build is a synthetic IDF or cmake tree.
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.claude' / 'skills' / 'hil-contract' / 'scripts'))
import hil_ci  # noqa: E402
import hil_hosted as hh  # noqa: E402
import test_board_facts as tbf  # noqa: E402   its hand-built artifacts
from test_hil_ci import workflow_job  # noqa: E402

ht, cb = hh.ht, hh.cb
REAL_RELEASE = cb.ci_arm_gcc_release   # setUp stubs it
BOARD, OTHER = 'espressif_esp32s3_devkitm_1', 'espressif_esp32s3_devkitc_1'
BRIDGE = '0123456789abcdef0123456789abcdef'   # a made-up CP2102N serial, no registered probe's
NOW = {'head': 'h' * 40, 'submodules': {'lib/tinyusb': 't' * 40}, 'deps': {}, 'dirty': False}
IDF = {'mode': 'docker', 'ciVersion': 'v6.1', 'image': 'espressif/idf:v6.1'}
ARM_GCC = 'arm-none-eabi-gcc (Arm GNU Toolchain 14.2.Rel1 (Build arm-14.52)) 14.2.1 20241119'   # 14.2.rel1's, measured
RISCV_GCC = 'riscv-none-elf-gcc (xPack GNU RISC-V Embedded GCC x86_64) 13.2.0'   # 13.2.0-2's, measured
# cmake boards' uids and the flashers agentrc's board registry gives them: a J-Link board and an ST-LINK one, flashed
# by openocd (test/hil/ci.json)
CMAKE_BOARDS = {
  'imxrt1064_evk': ('BAE96FB95AFA6DBB8F00005002001200',
                    {'name': 'jlink', 'uid': '000725299165', 'device': 'MIMXRT1064xxx6A'}),
  'stm32h743nucleo': ('110018000951383432343236',
                      {'name': 'openocd', 'uid': '004C00343137510F39383538', 'device': 'stm32h743zi'}),
}
with contextlib.suppress(ht.Refused):   # before setUp moves cb.ROOT
  ht.board_registry()
AGENTRC = ht.agentrc.helper().portable(ht.agentrc.identity())   # what check_build's record binds


def entry(name, **tinyuf2):   # an esptool board on bridge BRIDGE
  return {'name': name, 'uid': '84F703C084E4', 'flasher': {'name': 'esptool', 'uid': BRIDGE},
          'tinyuf2': dict(tinyuf2, device='esp32s3')}


class Hosted(unittest.TestCase):
  def setUp(self):
    t = tempfile.TemporaryDirectory()
    self.addCleanup(t.cleanup)
    self.tmp = Path(t.name)
    self.roster = self.tmp / 'ci.json'
    self.write_roster()
    self.now, self.idf = json.loads(json.dumps(NOW)), 'v6.1'
    (self.tmp / 'ports').symlink_to(ROOT / 'ports')   # the checkout admission places build dirs in is this one
    mock.patch.object(cb, 'ROOT', self.tmp).start()
    mock.patch.object(cb, 'BUILD_DIR', self.tmp / 'cmake-build').start()
    mock.patch.object(cb, 'identity', lambda ports: self.now).start()
    mock.patch.object(cb, 'ci_idf_version', lambda: self.idf).start()
    mock.patch.object(cb, 'ci_arm_gcc_release', lambda: self.release).start()
    self.release = '14.2.rel1'   # as ci_arm_gcc_release reads it from the package url
    self.addCleanup(mock.patch.stopall)
    self.hosted = self.tmp / 'hosted'
    self.out = self.tmp / 'out'

  def write_roster(self):
    cmake = [{'name': b, 'uid': uid, 'probe': fl['uid'], 'tinyuf2': {'device': fl['device']} if fl['name'] != 'jlink' else {}}
             for b, (uid, fl) in CMAKE_BOARDS.items()]
    self.roster.write_text(json.dumps({'boards': [entry(BOARD), entry(OTHER), *cmake]}))

  def idf_tree(self, board=BOARD):
    """A --shared IDF build dir of `board` and its passing record."""
    root = cb.BUILD_DIR / f'cmake-build-{board}'
    files = {rel: rel.encode() * 3 for rel in cb.FLASH['esptool'][1]}
    files.update({'_bin/apps/dfu_runtime.uf2': b'app', '_bin/apps/blinky.uf2': b'blinky', 'sdkconfig': b'CONFIG=1\n'})
    for rel, data in files.items():
      (root / rel).parent.mkdir(parents=True, exist_ok=True)
      (root / rel).write_bytes(data)
    row = {'board': board, 'port': 'espressif', 'backend': 'idf', 'buildDir': f'cmake-build/cmake-build-{board}',
           'status': 'ok', 'firstError': '', 'artifacts': sorted(files), 'sha256': {r: hh.sha256(d) for r, d in files.items()},
           'flash': {'target': 'flash', 'flasher': {'name': 'esptool', 'uid': BRIDGE, 'device': 'esp32s3'},
                     'command': 'cd /home/runner/work/x && cmake ...', 'inputs': list(cb.FLASH['esptool'][1]), 'defines': []}}
    return {'pass': True, 'input': dict(NOW, missingInputs=[], depsOffPin=[], dirtyInputs=[], inputsDirtiedByBuild=[]),
            'agentrc': AGENTRC, 'boards': [row], 'idf': dict(IDF), 'built': []}

  def cmake_tree(self, board, compiler=ARM_GCC):
    """A --shared cmake build dir of `board` (CMAKE_BOARDS) and its passing record."""
    fl = CMAKE_BOARDS[board][1]
    root = cb.BUILD_DIR / f'cmake-build-{board}'
    target, inputs = cb.FLASH[fl['name']]
    files = {rel: rel.encode() * 3 for rel in (*inputs, *cb.FACTS_FILES, '_bin/tinyuf2.bin', '_bin/tinyuf2.hex',
                                               '_bin/apps/blinky.uf2')}
    for rel, data in files.items():
      (root / rel).parent.mkdir(parents=True, exist_ok=True)
      (root / rel).write_bytes(data)
    (root / 'CMakeCache.txt').write_text('not hashed, not packed\n')
    row = {'board': board, 'port': cb.port_of(board), 'backend': 'cmake', 'buildDir': f'cmake-build/cmake-build-{board}',
           'status': 'ok', 'firstError': '', 'artifacts': sorted(files), 'sha256': {r: hh.sha256(d) for r, d in files.items()},
           'flash': {'target': target, 'flasher': dict(fl),
                     'command': 'cd /home/runner/work/x && JLinkExe ...', 'inputs': list(inputs), 'defines': []},
           'compiler': {'path': '/opt/arm/bin/arm-none-eabi-gcc', 'version': compiler}}
    return {'pass': True, 'input': dict(NOW, missingInputs=[], depsOffPin=[], dirtyInputs=[], inputsDirtiedByBuild=[]),
            'agentrc': AGENTRC, 'boards': [row], 'built': []}

  def build(self, board=BOARD, rec=None):
    rec = rec or (self.idf_tree(board) if board in (BOARD, OTHER) else self.cmake_tree(board))
    with mock.patch.object(hh.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='log\n' + json.dumps(rec),
                                                                          stderr='')) as run:
      result = hh.build(board, str(self.roster), self.hosted)
    self.assertEqual(run.call_args.args[0][2:], ['--board', board, '--shared', '--hil-config', str(self.roster)])
    return Path(result['artifact'])

  def admit(self, artifact=None, board=BOARD):
    return hh.admit(artifact or self.hosted / BOARD, board, str(self.roster), self.out)

  def refused(self, pattern, artifact=None, board=BOARD):
    with self.assertRaisesRegex(ht.Refused, pattern):
      self.admit(artifact, board)

  def forge(self, artifact, record=None, files=None, name=BOARD):
    """The artifact changed by `record` (a function of the record) and `files` ({rel: bytes or None})."""
    name = hh.record_name(name)
    if record:
      rec = json.loads((artifact / name).read_text())
      record(rec)
      (artifact / name).write_text(json.dumps(rec))
    for rel, data in (files or {}).items():
      if data is None:
        (artifact / rel).unlink()
      else:
        (artifact / rel).parent.mkdir(parents=True, exist_ok=True)
        (artifact / rel).write_bytes(data)

  def test_a_matching_artifact_is_placed_as_the_records_build_dir_and_admitted(self):
    artifact = self.build()
    prov = json.loads((artifact / hh.PROVENANCE).read_text())
    self.assertEqual(prov, {'version': 2, 'board': BOARD,
                            'roster': {'path': str(self.roster), 'sha256': hh.sha256(self.roster.read_bytes())}})
    rec = json.loads((artifact / f'{BOARD}.build.json').read_text())
    self.assertEqual(set(hh.inventory(artifact)),
                     {f'{BOARD}.build.json', *(f'build/{r}' for r in rec['boards'][0]['sha256'])})
    root = cb.BUILD_DIR / f'cmake-build-{BOARD}'
    built = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    hh.shutil.rmtree(root)   # the rig has never built it
    record = self.admit()
    self.assertEqual(record, self.out / f'{BOARD}.build.json')
    self.assertEqual(json.loads(record.read_text()), rec)
    self.assertEqual({p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}, built)
    self.assertEqual((self.out / f'{BOARD}.provenance.json').read_text(), (artifact / hh.PROVENANCE).read_text())

  def test_an_admission_replaces_whatever_the_build_dir_held(self):
    self.build()
    stale = cb.BUILD_DIR / f'cmake-build-{BOARD}' / 'stale.bin'
    stale.write_bytes(b'x')
    self.admit()
    self.assertFalse(stale.exists())

  def test_a_record_the_runner_refuses_or_one_not_matching_the_artifact_refuses(self):
    def row(**over):
      return lambda rec: rec['boards'][0].update(over)
    cases = {
      'commit (record_row)': (lambda: self.now.update(head='0' * 40), None, 'head'),
      'another build dir': (None, row(buildDir='cmake-build/cmake-build-x'), 'build dir'),
      'a recorded hash': (None, lambda rec: rec['boards'][0]['sha256'].update({'sdkconfig': '0' * 64}), 'exactly'),
      'a file the record does not hash': (None, lambda rec: rec['boards'][0]['sha256'].pop('sdkconfig'), 'exactly'),
      'another flasher': (None, lambda rec: rec['boards'][0]['flash']['flasher'].update(uid='other'), 'not bound'),
      'no agentrc (record_row)': (None, lambda rec: rec.pop('agentrc'), 'binds no agentrc identity'),
      'another agentrc (record_row)': (None, lambda rec: rec['agentrc'].update(commit='0' * 40),
                                       'built with agentrc 000000000000'),
    }
    for what, (here, record, err) in cases.items():
      with self.subTest(what):
        hh.shutil.rmtree(self.hosted, ignore_errors=True)
        self.now, self.idf = json.loads(json.dumps(NOW)), 'v6.1'
        artifact = self.build()
        if record:
          self.forge(artifact, record)
        if here:
          here()
        self.refused(err)
        self.assertFalse((cb.BUILD_DIR / 'cmake-build-x').exists(), 'only the expected build dir is ever placed')

  def test_a_refused_admission_leaves_the_admitted_record_and_build_dir_as_they_were(self):
    artifact = self.build()
    self.admit()
    root = cb.BUILD_DIR / f'cmake-build-{BOARD}'
    kept = {p: p.read_bytes() for p in [*self.out.iterdir(), *root.rglob('*')] if p.is_file()}
    self.forge(artifact, lambda rec: rec['boards'][0]['flash']['flasher'].update(uid='other'))
    self.refused('not bound')
    self.assertEqual({p: p.read_bytes() for p in [*self.out.iterdir(), *root.rglob('*')] if p.is_file()}, kept)

  def test_a_malformed_record_or_provenance_refuses_that_board_in_the_ci_batch_and_the_cli(self):
    import hil_ci
    name = hh.record_name(BOARD)
    artifact = self.build()
    good = {p: (artifact / p).read_bytes() for p in (name, hh.PROVENANCE)}
    self.admit()
    root = cb.BUILD_DIR / f'cmake-build-{BOARD}'
    kept = {p: p.read_bytes() for p in [*self.out.iterdir(), *root.rglob('*')] if p.is_file()}
    rec = json.loads(good[name])
    stopped = 'its checks stopped on'
    # the RecursionError a nested record raises where the C stack is small, raised whatever the stack
    recursion = mock.patch.object(ht, 'record_row', side_effect=RecursionError('maximum recursion depth exceeded'))
    cases = {
      'a record that is an array': (name, b'[]\n', stopped),
      'boards not a list': (name, b'{"boards": 5}', stopped),
      'a board row not an object': (name, b'{"boards": [1]}', stopped),
      'idf not an object': (name, json.dumps(dict(rec, idf='docker')).encode(), stopped),
      'a row without its build dir': (name, json.dumps(dict(rec, boards=[{k: v for k, v in rec['boards'][0].items()
                                                                          if k != 'buildDir'}])).encode(), stopped),
      # RecursionError, or on Python 3.14 with a large C stack, JSONDecodeError
      'a record nested too deep': (name, b'[' * 100000, f'({stopped}|cannot read build record)'),
      'a provenance nested too deep': (hh.PROVENANCE, b'[' * 100000, 'no readable provenance.json'),
      'a check that recurses': (name, good[name], f'{stopped} RecursionError', recursion),
    }
    for what, (rel, data, err, *patch) in cases.items():
      with self.subTest(what), (patch[0] if patch else contextlib.nullcontext()):
        for p, d in good.items():
          (artifact / p).write_bytes(d)
        (artifact / rel).write_bytes(data)
        record, ok, why = hil_ci.hosted_record(BOARD, str(self.roster), self.out, self.hosted)
        self.assertEqual((record, ok), (self.out / name, False))
        self.assertRegex(why, f'^hosted build refused: .*{err}')
        with mock.patch.object(sys, 'stdout', new_callable=io.StringIO) as out:
          self.assertEqual(hh.main(['admit', '--artifact', str(artifact), '--board', BOARD, '--roster',
                                    str(self.roster), '--out', str(self.out)]), 2)
        self.assertFalse(json.loads(out.getvalue().splitlines()[-1])['pass'])
        self.assertEqual({p: p.read_bytes() for p in [*self.out.iterdir(), *root.rglob('*')] if p.is_file()}, kept)

  def test_a_roster_or_board_other_than_the_artifacts_refuses(self):
    artifact = self.build()
    self.write_roster()   # the roster changed after the build
    doc = json.loads(self.roster.read_text())
    doc['boards'][0]['tinyuf2']['reentry'] = 'changed'
    self.roster.write_text(json.dumps(doc))
    self.refused('roster')
    self.write_roster()
    self.refused('built for espressif_esp32s3_devkitm_1, not espressif_esp32s3_devkitc_1', board=OTHER)
    prov = json.loads((artifact / hh.PROVENANCE).read_text())
    prov['roster']['path'] = 'test/hil/local.json'
    (artifact / hh.PROVENANCE).write_text(json.dumps(prov))
    self.refused('roster')

  def test_a_missing_extra_or_changed_file_refuses(self):
    rel = 'build/tinyuf2.bin'
    for what, files in (('missing', {rel: None}), ('extra', {'extra.bin': b'x'}), ('changed', {rel: b'other'})):
      with self.subTest(what):
        hh.shutil.rmtree(self.hosted, ignore_errors=True)
        artifact = self.build()
        for r, data in files.items():
          (artifact / r).unlink() if data is None else (artifact / r).write_bytes(data)
        self.refused('not exactly the ones its record hashes')

  def test_a_file_the_record_does_not_hash_or_one_outside_its_build_dir_refuses(self):
    artifact = self.build()
    self.forge(artifact, files={'build/extra.bin': b'x'})
    self.refused('not exactly the ones its record hashes')
    hh.shutil.rmtree(self.hosted)
    artifact = self.build()
    self.forge(artifact, lambda rec: rec['boards'][0]['sha256'].update({'../escape': hh.sha256(b'x')}), {'escape': b'x'})
    self.refused('not exactly the ones its record hashes')
    self.assertFalse((cb.BUILD_DIR / 'escape').exists())

  def test_an_artifact_without_its_provenance_or_with_a_link_refuses(self):
    self.refused('no readable provenance.json')   # never downloaded
    artifact = self.build()
    (artifact / 'link').symlink_to(artifact / 'build' / 'tinyuf2.bin')
    self.refused('link is not a regular file')
    (artifact / 'link').unlink()
    prov = json.loads((artifact / hh.PROVENANCE).read_text())
    (artifact / hh.PROVENANCE).write_text(json.dumps(dict(prov, version=1, files={})))   # the earlier format
    self.refused('not a version 2 provenance')

  def test_a_cmake_board_is_built_with_cmake_and_admitted_as_its_records_build_dir(self):
    for board in CMAKE_BOARDS:
      with self.subTest(board):
        artifact = self.build(board)
        rec = json.loads((artifact / f'{board}.build.json').read_text())
        row = rec['boards'][0]
        self.assertEqual(row['buildDir'], f'cmake-build/cmake-build-{board}')
        # every file the battery reads from the build dir travels: the install's, the board facts', blinky's
        self.assertLessEqual({*cb.FLASH[row['flash']['flasher']['name']][1], *cb.FACTS_FILES, *ht.CMAKE_RECORD_FILES,
                              '_bin/tinyuf2.hex'}, set(row['sha256']))
        self.assertEqual(set(hh.inventory(artifact)), {f'{board}.build.json', *(f'build/{r}' for r in row['sha256'])})
        root = cb.BUILD_DIR / f'cmake-build-{board}'
        built = {r: (root / r).read_bytes() for r in row['sha256']}
        hh.shutil.rmtree(root)   # the rig has never built it
        record = self.admit(self.hosted / board, board)
        self.assertEqual(json.loads(record.read_text()), rec)
        self.assertEqual({p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}, built)

  def test_a_cmake_record_not_compiled_by_cis_arm_gcc_refuses(self):
    board = 'imxrt1064_evk'
    others = {'another release': 'arm-none-eabi-gcc (Arm GNU Toolchain 13.3.Rel1 (Build arm-13.24)) 13.3.1 20240614',
              'a later point release': 'arm-none-eabi-gcc (Arm GNU Toolchain 14.2.Rel10 (Build arm-14.99)) 14.2.1',
              'another vendor': 'arm-none-eabi-gcc (xPack GNU Arm Embedded GCC x86_64) 14.2.1 20241119',
              'no version': None}
    for what, version in others.items():
      with self.subTest(what):
        hh.shutil.rmtree(self.hosted, ignore_errors=True)
        with self.assertRaisesRegex(ht.Refused, 'compiled by .*a hosted record takes CI\'s Arm GNU Toolchain 14.2.rel1 only'):
          self.build(board, self.cmake_tree(board, version))
        self.assertFalse((self.hosted / board).exists(), 'nothing packed')
        artifact = self.build(board)
        self.forge(artifact, lambda rec: rec['boards'][0]['compiler'].update(version=version), name=board)
        with self.assertRaisesRegex(ht.Refused, 'compiled by'):
          self.admit(self.hosted / board, board)
    hh.shutil.rmtree(self.hosted)
    artifact = self.build(board)
    self.forge(artifact, lambda rec: rec['boards'][0].pop('compiler'), name=board)
    with self.assertRaisesRegex(ht.Refused, 'an unrecorded compiler'):
      self.admit(self.hosted / board, board)
    # the pin is setup_toolchain's release, matched whatever its case (13.2 prints rel1, 13.3 and 14.2 Rel1)
    self.release = '13.3.rel1'
    self.forge(artifact, lambda rec: rec['boards'][0].update(compiler={'version': others['another release'].lower()}),
               name=board)
    self.admit(self.hosted / board, board)

  def test_the_pin_is_the_release_the_hosted_build_installs(self):
    """hil.yml's hosted build sets up arm-gcc through setup_toolchain, whose release admission reads."""
    self.assertRegex(REAL_RELEASE(), r'^\d+\.\d+\.rel\d+$')
    self.assertRegex(workflow_job('hil-build'), r"hil_hosted\.py toolchain --board \"\$BOARD\"")
    self.assertRegex(workflow_job('hil-build'), r"uses: \./\.github/actions/setup_toolchain\n\s+with:\n"
                                                 r"\s+toolchain: \$\{\{ steps\.toolchain\.outputs\.name \}\}\n")

  def test_a_risc_v_port_takes_cis_xpack_release_and_an_arm_port_still_arm_gcc(self):
    mock.patch.object(cb, 'ci_riscv_gcc_release', lambda: '13.2.0-2').start()
    for port, name in (('ch32v4x7', 'riscv-gcc'), ('ch32v20x', 'riscv-gcc'), ('mimxrt10xx', 'arm-gcc')):
      with self.subTest(port):
        self.assertEqual(hh.toolchain(port)[0], name)
    for board, version, ok in (('ch32v407_r0', RISCV_GCC, True),
                               ('ch32v407_r0', RISCV_GCC.replace('13.2.0', '13.2.1'), False),
                               ('ch32v407_r0', RISCV_GCC + '.1', False),
                               ('ch32v407_r0', ARM_GCC, False),
                               ('imxrt1064_evk', RISCV_GCC, False),
                               ('imxrt1064_evk', ARM_GCC, True)):
      with self.subTest(board=board, version=version):
        row = {'board': board, 'port': 'not read', 'compiler': {'version': version}}
        if ok:
          hh.check_toolchain(board, row)
        else:
          with self.assertRaisesRegex(ht.Refused, 'compiled by .*a hosted record takes CI\'s '):
            hh.check_toolchain(board, row)

  def test_the_toolchain_command_names_the_setup_toolchain_entry(self):
    for board, name in (('ch32v407_r0', 'riscv-gcc'), ('imxrt1064_evk', 'arm-gcc')):
      with self.subTest(board), contextlib.redirect_stdout(io.StringIO()) as out:
        self.assertEqual(hh.main(['toolchain', '--board', board]), 0)
        self.assertEqual(out.getvalue().strip(), name)

  def test_an_espressif_record_needs_no_compiler(self):
    artifact = self.build()
    self.assertNotIn('compiler', json.loads((artifact / f'{BOARD}.build.json').read_text())['boards'][0])
    self.admit()

  def test_a_failed_hosted_build_packs_nothing(self):
    rec = dict(self.idf_tree(), **{'pass': False, 'firstError': 'boom'})
    with mock.patch.object(hh.subprocess, 'run', return_value=mock.Mock(returncode=1, stdout=json.dumps(rec), stderr='')), \
         self.assertRaisesRegex(ht.Refused, 'check_build failed .*boom'):
      hh.build(BOARD, str(self.roster), self.hosted)
    self.assertFalse(self.hosted.exists())

  def test_a_failed_hosted_build_echoes_its_log_tail_to_stderr(self):
    log = self.tmp / 'cmake-build' / f'cmake-build-agent-1-{BOARD}' / 'check_build.log'
    log.parent.mkdir(parents=True)
    log.write_text(''.join(f'line {i}\n' for i in range(hh.LOG_TAIL + 5)) + 'error: boom\n')
    rec = self.idf_tree()
    rec.update({'pass': False, 'firstError': 'boom'})
    rec['boards'][0].update(status='failed', log=os.path.relpath(log, cb.ROOT))   # checkout-relative, as check_build's
    with mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as err, \
         mock.patch.object(hh.subprocess, 'run', return_value=mock.Mock(returncode=1, stdout=json.dumps(rec), stderr='')), \
         self.assertRaisesRegex(ht.Refused, 'check_build failed .*boom'):
      hh.build(BOARD, str(self.roster), self.hosted)
    tail = err.getvalue().splitlines()
    self.assertEqual(tail[-1], 'error: boom')
    self.assertIn(f'line {hh.LOG_TAIL + 4}', tail)
    self.assertNotIn('line 0', tail)

  def fork(self, artifact, board=BOARD):
    """A fork's admission, its images' checks (real builds only) stood in for: (record, the checks' calls)."""
    with mock.patch.object(hh, 'check_images') as checks:
      return hh.admit(artifact, board, str(self.roster), self.out, firmware_only=True), checks

  def fork_refused(self, pattern, artifact, board=BOARD):
    with self.assertRaisesRegex(ht.Refused, pattern):
      self.fork(artifact, board)

  FLASH_ARGS = b'--flash-mode dio --flash-size 16MB\n0x0 bootloader/bootloader.bin\n'

  def fork_build(self, board=BOARD, rec=None):
    """A build of another commit, agentrc and roster, with a link and a script beside its files."""
    rec = rec or (self.idf_tree(board) if board == BOARD else self.cmake_tree(board))
    if board == BOARD:
      (cb.BUILD_DIR / f'cmake-build-{board}' / 'flash_args').write_bytes(self.FLASH_ARGS)
      rec['boards'][0]['sha256']['flash_args'] = hh.sha256(self.FLASH_ARGS)
    rec['input'].update(head='0' * 40, dirty=True, deps={'lib/x': '1' * 40})
    rec['agentrc'] = {'commit': '0' * 40}
    artifact = self.build(board, rec)
    prov = json.loads((artifact / hh.PROVENANCE).read_text())
    prov['roster']['sha256'] = '0' * 64
    (artifact / hh.PROVENANCE).write_text(json.dumps(prov))
    (artifact / 'build' / 'run.py').write_text('x')
    (artifact / 'link').symlink_to('/etc/passwd')
    hh.shutil.rmtree(cb.BUILD_DIR / f'cmake-build-{board}')
    return artifact

  def test_a_forks_build_is_admitted_by_the_files_the_battery_reads_alone(self):
    for board, names in ((BOARD, {*cb.FLASH['esptool'][1], *ht.esp.RECORD_FILES}),
                         ('imxrt1064_evk', {'tinyuf2.hex', *cb.FACTS_FILES, *ht.CMAKE_RECORD_FILES, '_bin/tinyuf2.hex'})):
      with self.subTest(board):
        artifact = self.fork_build(board)
        self.refused('', artifact, board)   # never as this repository's own
        record, checks = self.fork(artifact, board)
        checks.assert_called_once()
        self.assertEqual(record.read_bytes(), (artifact / hh.record_name(board)).read_bytes())
        root = cb.BUILD_DIR / f'cmake-build-{board}'
        self.assertEqual({p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}, names)

  def fork_images(self, board, files=None, **facts):
    """fork_build of cmake `board` with images the battery's checks read, `facts` and `files` ({rel: bytes}) over
    them, hashed as they are."""
    rec = self.cmake_tree(board)
    root, row = cb.BUILD_DIR / f'cmake-build-{board}', rec['boards'][0]
    build = tbf.Build(root)
    build.text = tbf.INFO + b'TinyUF2 Bootloader 1.0\r\n'
    build.facts.update(tbf.words(**facts))
    build.write()
    images = {'tinyuf2.hex': (root / '_bin/tinyuf2.hex').read_bytes(),
              '_bin/apps/blinky.uf2': ht.pack_uf2([(tbf.APP, b'b' * 256)], tbf.FACT_WORDS['family'])}
    for rel, data in {**images, **(files or {})}.items():
      (root / rel).write_bytes(data)
    row['sha256'] = {rel: hh.sha256((root / rel).read_bytes()) for rel in row['sha256']}
    return self.fork_build(board, rec)

  def test_a_forks_images_pass_every_check_of_the_battery_or_refuse(self):
    board = 'stm32h743nucleo'
    mock.patch.object(ht, 'check_flasher').start()   # the host's tools
    mock.patch.object(ht.shutil, 'which', return_value='/usr/bin/mcopy').start()
    mock.patch.object(ht, 'prove_confinement').start()
    fixture = mock.patch.object(ht, 'fixture', wraps=ht.fixture).start()

    def admit():
      return hh.admit(self.hosted / board, board, str(self.roster), self.out, firmware_only=True)
    self.fork_images(board)
    record = admit()
    fixture.assert_called_once()
    self.assertEqual(ht.RECORDS, {})
    with self.assertRaisesRegex(ht.Refused, f'head {"0" * 40} differs from the checkout'):
      ht.record_row(record, ht.load_board(self.roster, board))   # never as this repository's own
    family = tbf.FACT_WORDS['family']
    image = (self.hosted / board / 'build/_bin/tinyuf2.bin').read_bytes()
    holed = ''.join(tbf.ihex(image[i:i + 1], tbf.BOOT + i).replace(':00000001FF\n', '')
                    for i in (*range(0, len(image) - 1, 2), len(image) - 1)) + ':00000001FF\n'
    cases = {
      'a double-tap delay over the limit': (dict(dbl_tap_delay=tbf.bf.MAX_DBL_TAP_DELAY_MS + 1), 'TINYUF2_DBL_TAP_DELAY'),
      'a corrupt BIN': (dict(files={'_bin/tinyuf2.bin': b'other'}), 'tinyuf2.bin'),
      'an installed HEX that is not the BIN': (dict(files={'tinyuf2.hex': tbf.ihex(b'other', tbf.BOOT).encode()}),
                                               'do not hold the same bytes'),
      'an installed HEX with a hole in every second byte': (
        dict(files={'tinyuf2.hex': holed.encode()}), 'separate runs'),
      'a blinky outside the app': (dict(files={'_bin/apps/blinky.uf2': ht.pack_uf2([(tbf.BOOT, b'b' * 256)], family)}),
                                   'block 0 is not'),
      'an app region the fixture does not fit': (dict(flash_size=0x14000), 'fixture UF2: address .* is outside'),
    }
    for what, (over, err) in cases.items():
      with self.subTest(what):
        hh.shutil.rmtree(self.hosted)
        self.fork_images(board, **over)
        with self.assertRaisesRegex(ht.Refused, err):
          admit()
        self.assertEqual(ht.RECORDS, {})

  def test_a_killed_admission_leaves_its_stderr_and_no_work_directory(self):
    board = 'stm32h743nucleo'
    mock.patch.object(ht, 'check_flasher').start()
    mock.patch.object(ht.shutil, 'which', return_value='/usr/bin/mcopy').start()
    self.fork_images(board)
    self.out.mkdir()

    def killed_after(module, name, when, left):
      real = getattr(module, name)

      def stage(*args, **kw):
        result = real(*args, **kw)
        if when(args):
          os.write(2, b'late')
          os.kill(os.getpid(), signal.SIGKILL)
        return result

      def child(cmd, stderr, **kw):
        pid = os.fork()
        if not pid:
          try:
            os.dup2(stderr.fileno(), 2)
            setattr(module, name, stage)
            hh.admit(self.hosted / board, board, str(self.roster), self.out, firmware_only=True)
          finally:
            os._exit(1)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        left.extend(p for d in self.out.iterdir() if d.is_dir() for p in d.rglob('*') if p.is_file())
        return subprocess.CompletedProcess(cmd, code, '')
      return child
    for what, module, name, when in (('staging', hh, 'from_fork', lambda args: args[0] == 'admit_files'),
                                     ('the image checks', ht, 'admit_record', lambda args: True)):
      left = []
      with self.subTest(what), mock.patch.object(hil_ci.subprocess, 'run', killed_after(module, name, when, left)):
        _, ok, why = hil_ci.fork_record(board, str(self.roster), self.out, self.hosted)
        self.assertFalse(ok)
        self.assertIn('exit -9', why)
        self.assertTrue(left)   # what the child could not remove
        self.assertEqual([p for p in self.out.iterdir() if p.is_dir()], [])
        self.assertEqual((self.out / f'{board}.admit-stderr.txt').read_text(), 'late')

  def test_a_batterys_input_copies_are_removed_and_its_evidence_stays(self):
    board = 'stm32h743nucleo'
    mock.patch.object(ht, 'check_flasher').start()
    mock.patch.object(ht.shutil, 'which', return_value='/usr/bin/mcopy').start()
    self.fork_images(board)
    record = hh.admit(self.hosted / board, board, str(self.roster), self.out, firmware_only=True)
    run = self.out / board / 'run-1'
    run.mkdir(parents=True)
    b = ht.select_route(ht.load_board(self.roster, board), None)
    self.addCleanup(ht.pin_records)
    ht.pin_records(record)
    facts = ht.board_layout(record, b, run, firmware_only=True)
    ht.admit_record(record, b, facts, run)
    ht.fixture_uf2(b, facts, b'', run)
    self.assertEqual({p.name for p in run.iterdir()},
                     {'facts', 'record', f'hex-{tbf.BOOT:x}.bin', 'app.bin', 'app.uf2'})
    evidence = {'hil_report.json', 'hil_report.md', 'hil.log', 'readback-1.bin'}
    for name in evidence:
      (run / name).write_text('x')
    hil_ci.drop_copies(self.out / board)
    self.assertEqual({p.name for p in run.iterdir()}, evidence)

  def test_a_forks_build_that_is_not_its_records_or_not_this_boards_refuses(self):
    def row(**over):
      return lambda rec: rec['boards'][0].update(over)
    cases = {
      'changed': (None, {'build/tinyuf2.bin': b'other'}, 'does not hash as recorded'),
      'missing': (None, {'build/tinyuf2.bin': None}, 'tinyuf2.bin'),
      'not hashed': (lambda rec: rec['boards'][0]['sha256'].pop('sdkconfig'), None, 'stopped on'),
      'a hash of none': (lambda rec: rec['boards'][0]['sha256'].update(sdkconfig=None), None, 'not exactly'),
      'no hashes': (row(sha256=[]), None, 'stopped on'),
      'another build dir': (row(buildDir='../x'), None, 'build dir'),
      'another flasher': (lambda rec: rec['boards'][0]['flash']['flasher'].update(uid='other'), None, 'not bound'),
      'another board': (row(board=OTHER), None, 'not a passing'),
      'another IDF': (lambda rec: rec['idf'].update(image='mine'), None, 'takes CI\'s'),
      'an option of its own': (lambda rec: rec['boards'][0]['sha256'].update(flash_args=hh.sha256(b'--encrypt\n')),
                               {'build/flash_args': b'--encrypt\n'}, 'flash_args'),
    }
    for what, (record, files, err) in cases.items():
      with self.subTest(what):
        hh.shutil.rmtree(self.hosted, ignore_errors=True)
        artifact = self.fork_build()
        self.forge(artifact, record, files)
        self.fork_refused(err, artifact)
        self.assertFalse((cb.BUILD_DIR / f'cmake-build-{BOARD}').exists())
    artifact = self.hosted / BOARD
    self.fork_refused('built for', artifact, OTHER)
    target = artifact / 'build' / 'sdkconfig'
    target.unlink()
    target.symlink_to('/etc/passwd')
    self.fork_refused('link', artifact)
    with mock.patch.object(hh, 'MAX_TEXT', 10):
      self.fork_refused('over the 10 bytes', artifact)

  def test_a_forks_admission_is_limited_before_it_reads_anything(self):
    order = mock.Mock()
    order.admit.return_value = self.out / 'r.json'
    args = ['admit', '--artifact', 'a', '--board', BOARD, '--roster', 'r', '--out', str(self.out)]
    with mock.patch.object(hh.resource, 'setrlimit', order.limit), mock.patch.object(hh, 'admit', order.admit), \
         contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(hh.main([*args, '--firmware-only']), 0)
      self.assertEqual([c[0] for c in order.mock_calls], ['limit', 'limit', 'admit'])
      self.assertTrue(order.admit.call_args.args[-1])
      order.reset_mock()
      hh.main(args)
      self.assertEqual([c[0] for c in order.mock_calls], ['admit'])

  def test_the_cli_prints_json_and_exits_2_on_a_refusal(self):
    with mock.patch.object(sys, 'stdout') as out:
      self.assertEqual(hh.main(['admit', '--artifact', str(self.hosted / BOARD), '--board', BOARD, '--roster',
                                str(self.roster), '--out', str(self.out)]), 2)
    self.assertFalse(json.loads(out.write.call_args_list[0].args[0])['pass'])


if __name__ == '__main__':
  unittest.main()
