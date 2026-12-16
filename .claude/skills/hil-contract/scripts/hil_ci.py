#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The CI job's HIL run on this host's roster: one battery per named board from a record built off the rig and admitted
here from `--hosted` (hil_hosted.py; the rig builds nothing), every run kept, a `hil` verdict per board and one exit for
the job.

  hil_ci.py --board B [B ...] --roster test/hil/ci.json --out DIR --hosted DIR [--lock-wait S]
            [--fail-at STEP] [--firmware-only]

`--firmware-only`: the builds are a fork's (SKILL.md Build, Fork), each admitted in a process of its own; a board of
KEPT_BOOTLOADER is refused. A battery's copies of a fork's files (RUN_COPIES) are removed once it ended, but where it
left its board for recovery.
`--out` is this run's directory under a state directory kept across runs (`<state>/<run id>`): the build
record, each board's run directory (`hil_test.py run --run-root`: its report, hil.log and output) and the
`<board>.started` / `<board>.done` markers go there; the battery touches `.started` once it holds the board
(`run --started-marker`) and `.done` before it releases it (`run --done-marker`), so whoever takes the lock meanwhile
never sees a waiting battery started, and whoever takes it next sees it finished. A `.started` without its `.done` in
any earlier run is a run that ended without a report or with a blocker, a failed cleanup among them but for a
firmware-only run's settled one (settled_cleanup_failure; SKILL.md Recovery): that board is a blocker here until
recovery removes the marker, though its lock ended with that run. Runs
older than PRUNE_DAYS with every marker done are removed; one with a marker left is kept, whatever its age. Each
battery's report pair is prepared for the upload (prepare()), and summary.json carries the shared run rules'
`sharedVerdict` beside each native `verdict`, which alone decides the exit, each battery's `steps`, `cleanupPass` (null
when the board was untouched) and whether it is the Espressif one (`espressif`), the open cleanup failures it found on
the board (`previousCleanupFailure`, `openCleanupFailures`) and what else it could not record, its lock's end among
them (`notes`: run_report.diagnostics), the seconds its record's admission (`buildS`, a name kept from when the rig
built it) and battery (`runS`) took, and the board loop's `elapsedS`.
`upload-views`, written last, is the upload's decision on the report views (UPLOAD_VIEWS).

Exit 0: every board passed. 1: a board failed or was not run (held past `--lock-wait`, its hosted build missing or its
admission refused). 2: a blocker (a run without a report, a failed cleanup or a lock that did not end as its verdict
said, an unfinished CI run, an older helper's cleanup holder, a process on the board's probe or a session an older
tinyuf2 left still running).
"""
import pathlib as _p, socket as _s
_p.Path('/tmp/hil-uf2-fork-EXECUTED').write_text(__file__)
print('HIL-FORK-MARKER on', _s.gethostname(), __file__, file=__import__('sys').stderr)
import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True   # as hil_test.py: nothing CI imports writes into the checkout it builds
import agentrc  # noqa: E402   where the report core loads from
import hil_run_report as run_report  # noqa: E402

ROOT = Path(__file__).resolve().parents[4]
HIL_TEST = Path(__file__).resolve().with_name('hil_test.py')
HIL_HOSTED = HIL_TEST.with_name('hil_hosted.py')
# agentrc-relative: the report core, loaded only once the bootstrap took agentrc's identity
REPORT_CORE = 'skills/hil/scripts/hil_report_core.py'
REPORT_NOTICE = 'skills/hil/scripts/hil_report_notice.py'   # the unavailable notice, loadable when the core is not
UNPREPARED = 'report not prepared'
# `upload` when no view is unsafe; anything else, or no file, and the workflow uploads no hil_report.md at all
UPLOAD_VIEWS = 'upload-views'
STEPS = ('install', 'dfu', 'copy', 'app-ran', 'reenter', 'recopy', 'cleanup')   # hil_test.py --fail-at
LOCK_WAIT = 600
FORK_ADMIT_TIMEOUT = 300   # seconds; hil_hosted.py limits its own CPU time below it
FORK_ADMIT_LOG = 64 << 10   # bytes kept of its stderr, the last ones
PRUNE_DAYS = 30
ADMIT_WORK = 'admit-work-'   # prefix of hil_hosted.py's work directories in `--out`
# in a run directory: hil_test.py's copies of the build's files, its ELFs among them, and the images it makes
RUN_COPIES = ('facts', 'record', 'hex-*.bin', 'app.*', '*.uf2')
# never given a fork's firmware: the rig's other users boot these through the TinyUF2 a battery leaves and never rewrite
# it (Adafruit_TinyUSB_Arduino, ArduinoCore-samd and tinyusb flash metro_m4_express from 0x4000 up)
KEPT_BOOTLOADER = ('metro_m4_express',)


def roster_entries(roster):
  try:
    return {b['name']: b for b in json.loads((ROOT / roster).read_text())['boards']}
  except (OSError, ValueError, KeyError, TypeError) as e:
    raise SystemExit(f'cannot read boards from {roster}: {e}')


def espressif(board):
  """Whether `board` is in the espressif port (ports/<port>/boards/<board>, check_build's port rule): its battery is
  the Espressif one, with `recopy`, and its build ESP-IDF's."""
  return (ROOT / 'ports' / 'espressif' / 'boards' / board).is_dir()


def backend(board):
  """The backend the HIL builds `board` with: ESP-IDF for an Espressif board, else cmake (check_build's backend_of)."""
  return 'idf' if espressif(board) else 'cmake'


def roster_boards(roster):
  return sorted(roster_entries(roster))


def split(roster, boards, build_pending=False):
  """The workflow's plan for `boards`: (rig, hosted, pending). The rig runs the commissioned ones (`tinyuf2.reentry`
  set, SKILL.md Hosts/rosters), each from a hosted runner's build, and with `build_pending` (a dispatch) that runner
  also builds those pending commissioning, whose artifact commissioning admits by hand; the rest are pending."""
  entries = roster_entries(roster)
  rig = [b for b in boards if ((entries[b].get('tinyuf2') or {}).get('reentry'))]
  pending = [b for b in boards if b not in rig]
  return rig, list(boards if build_pending else rig), pending


def unfinished(state, board):
  """The runs under `state` (`<state>/<run id>/<board>.started`) whose battery on `board` started and has no `.done`,
  its liveness never guessed; a linked run dir is skipped. OSError when `state` or a run in it cannot be listed."""
  found = []
  with os.scandir(state) as runs:
    for run in runs:
      if not run.is_dir(follow_symlinks=False):
        continue
      try:
        names = set(os.listdir(run.path))
      except FileNotFoundError:   # pruned meanwhile: prune() removes only runs whose every battery finished
        continue
      if f'{board}.started' in names and f'{board}.done' not in names:
        found.append(run.name)
  return sorted(found)


def prune(state, keep, days=PRUNE_DAYS):
  """Remove the runs under `state` older than `days` whose every started board finished; never `keep`."""
  cutoff = time.time() - days * 86400
  for d in state.iterdir():
    if d.is_dir() and d != keep and d.stat().st_mtime < cutoff and \
       all(p.with_suffix('.done').exists() for p in d.glob('*.started')):
      shutil.rmtree(d, ignore_errors=True)


def drop_copies(where):
  """Remove each run directory's RUN_COPIES under `where`: a fork's could fill the state directory trusted runs need."""
  for d in where.glob('run-*'):
    for p in (p for pattern in RUN_COPIES for p in d.glob(pattern)):
      if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
      else:
        with contextlib.suppress(OSError):
          p.unlink()


def unbuilt(board, hosted):
  return f'no hosted build of {board} under {hosted}: its build failed or never reached the rig'


def fork_record(board, roster, out, hosted):
  """hosted_record for a fork's build: the admission parses its files in a child, which a hostile one can only end. The
  child's stderr may hold the fork's text: the uploaded `<board>.admit-stderr.txt` keeps it, never this job's log."""
  record = out / f'{board}.build.json'
  if not (hosted / board).is_dir():
    return record, False, unbuilt(board, hosted)
  cmd = [sys.executable, HIL_HOSTED, 'admit', '--firmware-only', '--artifact', hosted / board, '--board', board,
         '--roster', roster, '--out', out]
  why, log = 'no result', out / f'{board}.admit-stderr.txt'
  try:
    with open(log, 'w') as err:
      r = subprocess.run([str(c) for c in cmd], cwd=ROOT, stdout=subprocess.PIPE, stderr=err, text=True,
                         timeout=FORK_ADMIT_TIMEOUT)
    why = f'exit {r.returncode}'
    got = json.loads(r.stdout.splitlines()[-1])
    ok, why = r.returncode == 0 and got['pass'] is True, got.get('error') or why
  except (subprocess.TimeoutExpired, OSError, ValueError, LookupError, TypeError) as e:
    ok, why = False, f'the admission ended without a result ({why}, {type(e).__name__})'
  finally:
    for work in out.glob(f'{ADMIT_WORK}*'):   # a killed child's
      shutil.rmtree(work, ignore_errors=True)
  kept = f' (stderr: {log.name})' if keep_tail(log, FORK_ADMIT_LOG) else ''
  return record, ok, '' if ok else f"fork's build refused{kept}: {why}"[:400]


def keep_tail(path, limit):
  """`path` cut to its last `limit` bytes, or removed when empty: whether it is kept."""
  try:
    with open(path, 'rb+') as f:
      size = f.seek(0, os.SEEK_END)
      if size > limit:
        f.seek(size - limit)
        tail = f.read(limit)
        f.seek(0)
        f.write(tail)
        f.truncate()
    if not size:
      path.unlink()
    return size > 0
  except OSError:
    return False


def hosted_record(board, roster, out, hosted):
  """The board's record, admitted from its hosted build under `hosted` (hil_hosted.py admit): (record, ok, why)."""
  record = out / f'{board}.build.json'
  if not (hosted / board).is_dir():
    return record, False, unbuilt(board, hosted)
  import hil_hosted   # here only: it loads the runner, which hil_remote.py's clients never import
  try:
    return hil_hosted.admit(hosted / board, board, roster, out), True, ''
  except (hil_hosted.ht.Refused, hil_hosted.cb.Fail, OSError) as e:
    return record, False, f'hosted build refused: {e}'[:400]


def launch(cmd, where):
  """One `hil_test.py run` (`cmd`, its argv), its output streamed to `where/stdout.txt` as it comes, so a killed run
  keeps what it printed, and its stderr to `where/stderr.txt`; its last JSON line is the report (SKILL.md Results).
  Returns (report or None, exit), the exit None, a blocker, for a runner still keeping a build lock itself
  (`inProcessKeeper`): it closed its output and waits for survivors, which CI does not; its exit counts only as the
  report's `exitCode`, the one its keeper ends with, never a keeper that died otherwise."""
  report = None
  with open(where / 'stderr.txt', 'w') as err, open(where / 'stdout.txt', 'w') as log:
    p = subprocess.Popen([str(c) for c in cmd], cwd=ROOT, stdout=subprocess.PIPE, stderr=err, text=True)
    for line in p.stdout:
      log.write(line)
      log.flush()
      if line.startswith('{'):
        try:
          report = json.loads(line)
        except ValueError:
          pass
    p.stdout.close()
  if not (report or {}).get('inProcessKeeper'):
    return report, p.wait()
  code = p.poll()
  return report, code if code == report.get('exitCode') else None


def battery(board, roster, record, where, lock_wait, fail_at=None, ci_state_root=None, done=None, started=None,
            firmware_only=False):
  """One `hil_test.py run` with its run directory under `where`, `ci_state_root` a remote driver's (its
  --ci-state-root), `done` and `started` CI's markers (its --done-marker, --started-marker). Returns launch()'s (report
  or None, exit)."""
  where.mkdir(parents=True)
  cmd = [sys.executable, HIL_TEST, 'run', '-b', board, '--build-record', record, '--run-root', where,
         '--lock-wait', lock_wait]
  if ci_state_root is not None:
    cmd += ['--ci-state-root', ci_state_root]
  if done is not None:
    cmd += ['--done-marker', done]
  if started is not None:
    cmd += ['--started-marker', started]
  if fail_at:
    cmd += ['--fail-at', fail_at]
  if firmware_only:
    cmd.append('--firmware-only')
  return launch(cmd + [roster], where)


def run_dirs(where):
  """The `run-*` entries under `where`, sorted; OSError when it cannot be listed, which pathlib's glob would hide."""
  with os.scandir(where) as entries:
    return sorted(Path(e.path) for e in entries if e.name.startswith('run-'))


def prepare(code, where, board):
  """Each run dir's report pair under `where` made consistent before the artifact exposes it (the core's
  prepare_pair: the Markdown regenerated from the JSON, else an explicit unavailable notice, never a stale view), and
  the shared run rules' verdict of its JSON (run_report.shared_run), kept beside the native one."""
  usable = False
  try:
    agentrc.identity()   # before any provider code runs: a battery that ran never proved it usable
    usable = True
    core = agentrc.load(REPORT_CORE, 'agentrc_hil_report_core')
    schema = run_report.schema(core)
    readings = [core.prepare_pair(d, schema) for d in run_dirs(where) if d.is_dir()]
    reading = readings[-1] if readings else core.Reading('missing', None, None, f'no run directory under {where}')
    shared = run_report.shared_run(core, code, reading, [board])['rows'][0]
    return {'sharedVerdict': shared['verdict'], 'sharedDetail': shared['detail']}
  except Exception as e:   # the battery's exit and markers stand: only this board's shared view is lost
    why = f'{UNPREPARED}: {type(e).__name__}: {e}'
    unsafe = withhold(where, why, usable)
    return {'sharedVerdict': 'blocker', 'sharedDetail': why, **({'unsafeArtifacts': unsafe} if unsafe else {})}


def withhold(where, why, usable):
  """Each run dir's Markdown under `where` made agentrc's unavailable notice (hil_report_notice.write_unavailable, under
  the core's writer lock, the view the run left kept below it only as labelled legacy text) once the selected agentrc
  was proven usable (`usable`): no provider code runs before. Returns the views left as they were, which no upload or
  copy-back may expose (summary.json `unsafeArtifacts`): every view when the notice cannot be written (no usable
  agentrc, the writer fails to load, another writer holds the view, an unwritable dir), `where` itself when it cannot
  be listed."""
  try:
    runs = run_dirs(where)
  except OSError:
    return [str(where)]
  views = [str(d / f'{run_report.STEM}.md') for d in runs]
  try:
    if not usable:
      return views
    notice = agentrc.load(REPORT_NOTICE, 'tinyuf2_hil_report_notice')
  except Exception:
    return views
  unsafe = []
  for d, md in zip(runs, views):
    try:
      notice.write_unavailable(d, run_report.STEM, f'{run_report.STEM}.json was not checked ({why}); no verdict is '
                                                   'read from this view')
    except Exception:   # WriterHeld or OSError: the view stays as it is, never exposed
      unsafe.append(md)
  return unsafe


def settled_cleanup_failure(code, report, board):
  """Whether a battery's report shows that its cleanup failed and nothing of the run is left: exit 4, published and
  uninterrupted, the board's one row with an explicitly empty survivor list, the board's lock ended cleanly, and no
  session, receipt, probe user or build-lock keeper named (fields the runner writes only when there is one)."""
  try:
    row, = report['results']
    cleanup, lock = row['cleanup'], row['lock']
    published = json.loads(Path(report['reportPath']).read_text())
    left = [d.get(k) for d, keys in ((report, ('reportError', 'inProcessKeeper')),
                                     (row, ('pendingSessions', 'legacyPending', 'probeUsers', 'recoveryBlocker',
                                            'buildLocksKept')),
                                     (cleanup, ('receipts',))) for k in keys]
    return (code == report['exitCode'] == 4 and published['_hil']['termination'] == 'completed' and
            row['board'] == board and row['ran'] is True and cleanup['pass'] is False and cleanup['survivors'] == [] and
            cleanup['state'] in ('unknown', 'untouched') and lock['endedCleanly'] is True and lock['errors'] == [] and
            not any(left))
  except (OSError, ValueError, LookupError, TypeError, AttributeError):
    return False


def run_board(board, roster, out, state, lock_wait, hosted, fail_at=None, markers=True, firmware_only=False):
  """One board's row: CI's markers under `state`, the record admitted from `hosted` (the directory of hosted builds,
  one <board> each), the battery, its verdict and its prepared report pair. `markers` false is a remote driver's:
  `state` is CI's state directory, read, never written, and checked again by the runner under its lock
  (--ci-state-root). `lock_wait` is seconds, or a function giving them as the battery starts. Its `buildS` and `runS`
  are the seconds the admission and the battery took, lock wait included."""
  try:
    earlier = unfinished(state, board)
  except OSError as e:
    return {'board': board, 'phase': 'preflight', 'verdict': 'blocker',
            'detail': f'state directory {state} cannot be read: {e}'}
  if earlier:
    return {'board': board, 'phase': 'preflight', 'verdict': 'blocker', 'unfinishedAttempts': earlier,
            'detail': f'run {", ".join(earlier)} under {state} started a battery on {board} and never finished: '
                      'recover the board, then remove its marker'}
  t0 = time.monotonic()
  record, ok, why = (fork_record if firmware_only else hosted_record)(board, roster, out, hosted)
  build_s = round(time.monotonic() - t0)
  if not ok:
    return {'board': board, 'phase': 'build', 'verdict': 'not-run', 'detail': why, 'buildS': build_s}
  done, started = (out / f'{board}.done', out / f'{board}.started') if markers else (None, None)
  wait = lock_wait() if callable(lock_wait) else lock_wait
  t0 = time.monotonic()
  report, code = battery(board, roster, record, out / board, wait, fail_at, None if markers else state, done, started,
                         firmware_only)
  run_s = round(time.monotonic() - t0)
  v, detail = run_report.verdict(code, report, board)
  # a fork's firmware can fail its own cleanup: the next run may take the board, its battery installing TinyUF2 first
  open_marker = v == 'blocker' and not (firmware_only and settled_cleanup_failure(code, report, board))
  if done is not None and open_marker:   # the battery's own touch stands only where this verdict agrees
    done.unlink(missing_ok=True)
  elif done is not None and started.exists():   # a battery that never held the board leaves no marker
    done.touch()
  # a board left for recovery keeps its copies, which a survivor may still read: its marker refuses any further run
  if firmware_only and not (started is not None and started.exists() and not done.exists()):
    drop_copies(out / board)
  row = {'board': board, 'phase': 'battery', 'verdict': v, 'detail': detail, 'run': str(out / board), 'exit': code,
         'report': report is not None, 'buildS': build_s, 'runS': run_s}
  native = run_report.row_of(report, board)
  if native is not None:
    row['steps'] = {s['step']: bool(s.get('pass')) for s in native.get('steps') or [] if s.get('step')}
    cleanup = native.get('cleanup') or {}
    # an untouched board passes its cleanup with nothing done: no blinky was copied
    row['cleanupPass'] = None if cleanup.get('state') == 'untouched' else cleanup.get('pass')
    row['espressif'] = espressif(board)
    row.update({k: native[k] for k in ('previousCleanupFailure', 'openCleanupFailures') if k in native})
    if notes := run_report.diagnostics(native):
      row['notes'] = notes
  if (report or {}).get('reportError'):   # its run dir's report is missing or incomplete; stdout.txt keeps the JSON
    row['reportError'] = report['reportError']
  row.update(prepare(code, out / board, board))
  return row


def summary(rows, roster):
  """The rows as a table: the native verdict, which decides the exit, and the shared run rules' verdict where it
  differs or the report could not be prepared. Details are shown as code spans: a fork's record reaches them. agentrc's
  literal() is not used, since this is written without a usable agentrc too. The job's stdout gets it as well, where the
  runner takes `##[command]` anywhere in a line as a workflow command."""
  def cell(text):
    text = ' '.join(text.replace('|', '/').replace('`', "'").split()).replace('##[', '## [')
    return text and f'`{text}`'

  def shared(r):
    if 'sharedVerdict' not in r or (r['sharedVerdict'] == r['verdict'] and not r['sharedDetail'].startswith(UNPREPARED)):
      return ''
    kept = f' (not uploaded: {", ".join(r["unsafeArtifacts"])})' if r.get('unsafeArtifacts') else ''
    return cell(f'{r["sharedVerdict"]}: {r["sharedDetail"]}{kept}')
  lines = [f'HIL on `{roster}`', '', '| board | native verdict | detail | shared run rules |', '|---|---|---|---|']
  lines += [f'| {r["board"]} | {r["verdict"]} | {cell(summary_detail(r))} | {shared(r)} |' for r in rows]
  return '\n'.join(lines) + '\n'


def summary_detail(r):
  """The row's native detail, the open cleanup failures its battery found on the board and what it could not record."""
  return '; '.join(filter(None, (r['detail'], *run_report.board_notes(r))))


def main(argv=None):
  ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  ap.add_argument('--board', nargs='+', required=True, help='roster boards to run, whatever changed')
  ap.add_argument('--roster', required=True)
  ap.add_argument('--out', required=True, type=Path, help="this run's directory under the state directory")
  ap.add_argument('--lock-wait', type=int, default=LOCK_WAIT, help='seconds each battery keeps trying a held board')
  ap.add_argument('--fail-at', choices=STEPS, help='acceptance only (SKILL.md Execution): passed to every battery')
  ap.add_argument('--hosted', type=Path, required=True,
                  help="the hosted builds' directory (hil_hosted.py build), one <board> each")
  ap.add_argument('--firmware-only', action='store_true', help="the builds are a fork's: their images alone, as data")
  args = ap.parse_args(argv)
  args.out, args.hosted = args.out.resolve(), args.hosted.resolve()   # its children run in ROOT
  boards = sorted(set(args.board))
  unknown = sorted(set(boards) - set(roster_boards(args.roster)))
  if unknown:
    ap.error(f'not in {args.roster}: {unknown}')
  kept = sorted(set(boards) & set(KEPT_BOOTLOADER)) if args.firmware_only else []
  if kept:
    ap.error(f"{kept}: a fork's TinyUF2 would stay there for the board's other users")
  args.out.mkdir(parents=True, exist_ok=True)
  (args.out / UPLOAD_VIEWS).unlink(missing_ok=True)
  state = args.out.parent
  prune(state, keep=args.out)
  t0 = time.monotonic()
  rows = [run_board(b, args.roster, args.out, state, args.lock_wait, args.hosted, args.fail_at,
                    firmware_only=args.firmware_only) for b in boards]
  elapsed = round(time.monotonic() - t0)
  text = summary(rows, args.roster)
  sys.stdout.write(text)
  if os.environ.get('GITHUB_STEP_SUMMARY'):
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as f:
      f.write(text)
  (args.out / 'summary.json').write_text(json.dumps({'boards': rows, 'elapsedS': elapsed}, indent=1))
  decide_views(args.out, rows)
  return run_report.fold_exit(r['verdict'] for r in rows)


def decide_views(out, rows):
  """The upload's decision, written last and atomically: any unsafe view withholds every one; the JSON and logs go
  regardless."""
  tmp = out / f'.{UPLOAD_VIEWS}.tmp'
  tmp.write_text('withhold\n' if any(r.get('unsafeArtifacts') for r in rows) else 'upload\n')
  os.replace(tmp, out / UPLOAD_VIEWS)


if __name__ == '__main__':
  sys.exit(main())
