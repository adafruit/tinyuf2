#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""A board's HIL record built off the rig, on a hosted runner or the dev PC, and admitted on the rig (SKILL.md Build,
Hosted).

  hil_hosted.py image
  hil_hosted.py toolchain --board B
  hil_hosted.py build --board B --roster ROSTER --out DIR
  hil_hosted.py admit --artifact DIR/B --board B --roster ROSTER --out DIR [--firmware-only]

`build` runs check_build's HIL record -- an Espressif board's in CI's ESP-IDF image, any other's with cmake and
the compiler on PATH that CI installs for its port (`toolchain`) -- and packs it as DIR/B: the record (`B.build.json`), every file
its row hashes under `build/`, and `provenance.json`, which names the board and the roster's path and sha256 (the
record does not say which roster was selected). `admit` refuses (exit 2) unless provenance names this board and this
checkout's roster, the record passes the runner's own admission here (hil_test.record_row: HEAD, submodules and
get_deps dependencies, clean, the board's backend, CI's pinned IDF image, the agentrc this process loads) and a cmake
record names that pinned release as its compiler, and the artifact holds exactly the files that record
hashes, with the same flash binding; it then places the files as the record's build dir and writes the record and
provenance to --out. The last stdout line is JSON.

`admit --firmware-only` takes a fork's build as data (SKILL.md Build, Fork): only the files the battery reads are opened,
through agentrc's fork_firmware.py, its roster, commit, dependencies and agentrc are not compared, and every check the
battery makes of the images runs here first, in this process, whose CPU time and memory are limited.
"""
import pathlib as _p, socket as _s
_p.Path('/tmp/hil-uf2-fork-EXECUTED').write_text(__file__)
print('HIL-FORK-MARKER on', _s.gethostname(), __file__, file=__import__('sys').stderr)
import argparse
import hashlib
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'build' / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True   # as hil_test.py: nothing the runner imports writes into the checkout it binds
import check_build as cb  # noqa: E402
import hil_ci  # noqa: E402
import hil_test as ht  # noqa: E402

PROVENANCE = 'provenance.json'
VERSION = 2
BUILD = 'build'   # the record's build dir inside an artifact
FORK_FIRMWARE = 'skills/hil/scripts/fork_firmware.py'
MAX_TEXT = 1 << 20       # bytes of a fork's record or provenance, a few KiB in a real build
MAX_FIRMWARE = 32 << 20  # bytes of each other file of a fork's, an ELF with debug info the largest, a few MiB
FORK_LIMITS = ((resource.RLIMIT_CPU, 120), (resource.RLIMIT_AS, 4 << 30))   # seconds, bytes
LOG_TAIL = 200    # lines of a failed build's log echoed to stderr: the hosted runner uploads nothing on a failure


def sha256(data):
  return hashlib.sha256(data).hexdigest()


def image():
  return f'espressif/idf:{cb.ci_idf_version()}'


def record_name(board):
  return f'{board}.build.json'


def build_dir(board):
  """The build dir a --shared HIL record of `board` names, checkout-relative: the only one admission places."""
  return f'cmake-build/cmake-build-{board}'


def build_root(board):
  return cb.BUILD_DIR / Path(build_dir(board)).name


def toolchain(port):
  """(setup_toolchain's toolchain, the compiler --version pattern, its name) CI builds `port`'s cmake record with:
  riscv-gcc's xPack release for a RISC-V port (check_build's COMPILER), else arm-gcc's Arm GNU Toolchain release."""
  if cb.COMPILER.get(port) == 'riscv-none-elf-gcc':
    release = cb.ci_riscv_gcc_release()
    version = re.escape(release.split('-')[0])
    return 'riscv-gcc', rf'\(xPack GNU RISC-V Embedded GCC x86_64\) {version}$', f'xPack riscv-none-elf-gcc {release}'
  release = cb.ci_arm_gcc_release()
  return 'arm-gcc', rf'\(Arm GNU Toolchain {re.escape(release)}\b', f'Arm GNU Toolchain {release}'


def check_toolchain(what, row):
  """Refuse a cmake record whose compiler is not the release CI's hosted builds install for its board's port (the
  checkout's, never the record's say), as record_row refuses an IDF record not built in CI's image."""
  _, pattern, name = toolchain(cb.port_of(row['board']))
  version = (row.get('compiler') or {}).get('version') or ''
  if not re.search(pattern, version, re.I):
    raise ht.Refused(f'{what}: compiled by {version or "an unrecorded compiler"}; a hosted record takes CI\'s {name} '
                     'only (.github/actions/setup_toolchain)')


def build(board, roster, out):
  """check_build's HIL record of `board` (CI's docker image, or cmake with CI's compiler for its port) packed as out/<board>."""
  ht.load_board(cb.ROOT / roster, board)
  dest = out / board
  if dest.exists():
    raise ht.Refused(f'{dest} exists')
  r = subprocess.run([sys.executable, str(Path(cb.__file__)), '--board', board, '--shared', '--hil-config', roster],
                     cwd=cb.ROOT, capture_output=True, text=True)
  try:
    rec = json.loads(r.stdout.strip().splitlines()[-1])
  except (ValueError, IndexError):
    raise ht.Refused(f'check_build printed no record (exit {r.returncode}): {(r.stderr or r.stdout).strip()[-300:]}')
  rows = [x for x in rec.get('boards', []) if x.get('board') == board]
  if not rec.get('pass') or len(rows) != 1 or rows[0].get('removed'):
    echo_log_tails(rows)
    raise ht.Refused(f'check_build failed (exit {r.returncode}): {rec.get("firstError") or rec.get("error")}')
  row = rows[0]
  if row.get('buildDir') != build_dir(board):
    raise ht.Refused(f'the record names build dir {row.get("buildDir")}, not {build_dir(board)}')
  if row.get('backend') == 'cmake':
    check_toolchain(f'check_build\'s record of {board}', row)
  record = (json.dumps(rec) + '\n').encode()
  files = {record_name(board): record}
  for rel in row['sha256']:
    files[f'{BUILD}/{rel}'] = ht.recorded_bytes(build_root(board), rel, row)
  for rel, data in files.items():
    (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    (dest / rel).write_bytes(data)
  provenance = {'version': VERSION, 'board': board,
                'roster': {'path': str(roster), 'sha256': sha256((cb.ROOT / roster).read_bytes())}}
  (dest / PROVENANCE).write_text(json.dumps(provenance, indent=1) + '\n')
  return {'pass': True, 'artifact': str(dest), 'provenance': provenance}


def echo_log_tails(rows):
  for row in rows:
    try:
      lines = (cb.ROOT / row['log']).read_text(errors='replace').splitlines()[-LOG_TAIL:]
    except (KeyError, TypeError, OSError):
      continue
    print(f'--- {row["log"]}: last {len(lines)} lines', *lines, sep='\n', file=sys.stderr)


def inventory(artifact):
  """{posix path: bytes} of every file under `artifact` but provenance.json; anything else there refuses."""
  found = {}
  for p in sorted(Path(artifact).rglob('*')):
    rel = p.relative_to(artifact).as_posix()
    if p.is_symlink() or not (p.is_dir() or p.is_file()):
      raise ht.Refused(f'{artifact}: {rel} is not a regular file')
    if p.is_file() and rel != PROVENANCE:
      found[rel] = p.read_bytes()
  return found


def from_fork(call, src, *args, **kw):
  """fork_firmware.py's `call` on the fork's dir `src`."""
  fork = ht.load_agentrc(FORK_FIRMWARE, 'agentrc_hil_fork_firmware', ('read_file', 'admit_files', 'Refused'),
                         "fork's firmware reader")
  try:
    return getattr(fork, call)(src, *args, **kw)
  except fork.Refused as e:
    raise ht.Refused(f'{src}: {e}')


def check_images(record, b, out):
  """Every check the battery makes of a fork's images before it takes the board: what passes here neither stalls it nor
  exhausts the rig there."""
  with tempfile.TemporaryDirectory(prefix=hil_ci.ADMIT_WORK, dir=out) as work:
    ht.pin_records(record)
    try:
      facts = ht.board_layout(record, b, Path(work), firmware_only=True)
      ht.admit_record(record, b, facts, Path(work))
      if b['kind'] != 'esp':
        ht.fixture_uf2(b, facts, b'', Path(work))
    finally:
      ht.pin_records()


def admit(artifact, board, roster, out, firmware_only=False):
  """The hosted artifact of `board` admitted as a record of this checkout, or with `firmware_only` as a fork's firmware:
  returns its record path in `out`."""
  artifact = Path(artifact)
  b = ht.select_route(ht.load_board(cb.ROOT / roster, board), None)
  try:
    prov = json.loads(from_fork('read_file', artifact, PROVENANCE, MAX_TEXT) if firmware_only else
                      (artifact / PROVENANCE).read_text())
  except (OSError, ValueError, RecursionError) as e:
    raise ht.Refused(f'{artifact}: no readable {PROVENANCE}: {e}')
  if not isinstance(prov, dict) or set(prov) != {'version', 'board', 'roster'} or prov['version'] != VERSION or \
     not isinstance(prov['roster'], dict):
    raise ht.Refused(f'{artifact}/{PROVENANCE}: not a version {VERSION} provenance')
  if prov['board'] != board:
    raise ht.Refused(f'{artifact}: built for {prov["board"]}, not {board}')
  here = {'path': str(roster), 'sha256': sha256((cb.ROOT / roster).read_bytes())}
  if prov['roster'] != here and not firmware_only:
    raise ht.Refused(f'{artifact}: built against roster {prov["roster"]}, not this checkout\'s {here}')
  name = record_name(board)
  files = {name: from_fork('read_file', artifact, name, MAX_TEXT)} if firmware_only else inventory(artifact)
  if name not in files:
    raise ht.Refused(f'{artifact}: no {name}')
  out.mkdir(parents=True, exist_ok=True)
  record, incoming = out / name, out / f'{name}.incoming'   # the bytes checked are the bytes admitted
  incoming.write_bytes(files.pop(name))
  staged = tempfile.TemporaryDirectory(prefix=hil_ci.ADMIT_WORK, dir=out)   # a fork's checked files
  try:
    # the runner's own admission: identity, clean, IDF image, board, backend, agentrc
    _, row, root, be = ht.record_row(incoming, b, firmware_only)
    if row['buildDir'] != build_dir(board):   # the root replaced below is the record's: never another dir
      raise ht.Refused(f'{incoming}: build dir {row["buildDir"]}, not {build_dir(board)}')
    if be == 'cmake':
      check_toolchain(incoming, row)
    recorded, source = row.get('sha256'), artifact / BUILD
    if firmware_only:
      recorded = {rel: recorded[rel] for rel in ht.consumed_files(b, row)}
      from_fork('admit_files', source, staged.name, recorded, max_file=MAX_FIRMWARE)
      source = Path(staged.name)
      files = {f'{BUILD}/{rel}': (source / rel).read_bytes() for rel in recorded}
    built = {rel[len(BUILD) + 1:]: data for rel, data in files.items() if rel.startswith(f'{BUILD}/')}
    # inventory paths are normalised, so a record hashing a path outside its build dir never matches
    if set(files) != {f'{BUILD}/{rel}' for rel in built} or \
       {rel: sha256(data) for rel, data in built.items()} != recorded:
      raise ht.Refused(f'{incoming}: the artifact\'s files are not exactly the ones its record hashes')
    # bound to this roster's flasher, checked on the artifact's copy before the build dir is replaced
    ht.admit_flash(incoming, row, source, b)
    if firmware_only and 'flash_args' in built:
      why = ht.provider().flash_args_layout_problem(built['flash_args'].decode(), cb.FLASH['esptool'][1])
      if why:
        raise ht.Refused(f'{incoming}: {why}')
  except (AttributeError, KeyError, TypeError, RecursionError, UnicodeError) as e:   # these checks assume check_build's shape
    raise ht.Refused(f'{incoming}: its checks stopped on {type(e).__name__}: {e} '
                     '(a record not of check_build\'s shape, or a checkout or tooling fault)')
  else:
    with cb.build_lock(root):
      shutil.rmtree(root, ignore_errors=True)
      for rel, data in built.items():   # the bytes hashed above
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    os.replace(incoming, record)
  finally:
    staged.cleanup()
    incoming.unlink(missing_ok=True)
  (out / f'{board}.{PROVENANCE}').write_text(json.dumps(prov, indent=1) + '\n')
  if firmware_only:
    check_images(record, b, out)
  return record


def main(argv=None):
  ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  sub = ap.add_subparsers(dest='cmd', required=True)
  sub.add_parser('image', help="CI's ESP-IDF image, which an Espressif board's `build` needs pulled")
  sub.add_parser('toolchain', help="setup_toolchain's toolchain a cmake board's `build` needs").add_argument(
    '--board', required=True)
  for name in ('build', 'admit'):
    p = sub.add_parser(name)
    p.add_argument('--board', required=True)
    p.add_argument('--roster', required=True, help='checkout-relative, as the rig names it (test/hil/ci.json)')
    p.add_argument('--out', required=True, type=Path)
    if name == 'admit':
      p.add_argument('--artifact', required=True, type=Path, help="the hosted build's <dir>/<board>")
      p.add_argument('--firmware-only', action='store_true', help="a fork's build: its images alone, as data")
  args = ap.parse_args(argv)
  try:
    if args.cmd == 'image':
      print(image())
      return 0
    if args.cmd == 'toolchain':
      print(toolchain(cb.port_of(args.board))[0])
      return 0
    if args.cmd == 'build':
      print(json.dumps(build(args.board, args.roster, args.out)))
      return 0
    if args.firmware_only:
      for what, limit in FORK_LIMITS:
        resource.setrlimit(what, (limit, limit))
    record = admit(args.artifact, args.board, args.roster, args.out, args.firmware_only)
    print(json.dumps({'pass': True, 'record': str(record)}))
    return 0
  except (ht.Refused, cb.Fail, OSError, MemoryError) as e:
    print(json.dumps({'pass': False, 'error': str(e) or type(e).__name__}))
    return 2


if __name__ == '__main__':
  sys.exit(main())
