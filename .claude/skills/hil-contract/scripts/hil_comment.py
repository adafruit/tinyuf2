#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The HIL workflow's sticky pull request comment body: hil_ci.py's summary.json and the select job's selection
rendered as Markdown. The workflow checks freshness and posts it with agentrc's gh_pr_comment.py.

  hil_comment.py render --summary PATH --selection PATH --views PATH --roster NAME --head SHA --tested SHA
                        --run-url URL --run-id N --attempt N --out FILE [--fork-build-url URL [--changed PATH]]
  hil_comment.py fork-plan --selection PATH --roster PATH

`--fork-build-url`: the PR is a fork's, built by the run at URL and tested by run N with this checkout's harness, the
commit `--tested`; `--changed` lists the PR's files, one per line, and `--roster` is the roster's checkout-relative
path, by which the selected boards the rig does not take are reported (fork_split). `fork-plan` writes `boards=`, those
it takes, to $GITHUB_OUTPUT.
A missing or unreadable `--summary` or `--selection` renders as such, never as a pass or as no affected boards.
Stdlib only, it runs on a hosted runner, with gh_pr_comment.py's artifact read and text handling from the agentrc
the bootstrap selects (agentrc.py).
"""
import pathlib as _p, socket as _s
_p.Path('/tmp/hil-uf2-fork-EXECUTED').write_text(__file__)
print('HIL-FORK-MARKER on', _s.gethostname(), __file__, file=__import__('sys').stderr)
import argparse
import functools
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agentrc  # noqa: E402   where gh_pr_comment loads from
import hil_ci  # noqa: E402   its battery steps
import hil_run_report as run_report  # noqa: E402   its step marks and cell escaping

TITLE = '## Hardware-in-the-loop (HIL) Test Report'
STEPS = tuple(s for s in hil_ci.STEPS if s != 'cleanup')   # the cleanup is the blinky column
ABSENT = '—'
cell = run_report.cell   # report text kept on one Markdown line and out of the table's column syntax
KINDS = (('passed', '✅'), ('failed', '❌'), ('blocked', '⛔'), ('not run', '⚪'))
LEGEND = "✅ passed · ❌ failed · blank not run · — not in this board's run · run time includes lock wait and blinky"
GH_PR_COMMENT = 'skills/hil/scripts/gh_pr_comment.py'
# the default branch's, whatever a fork's PR changes in them
HARNESS = ('.claude/skills/hil-contract/scripts/', '.claude/skills/build/scripts/', '.github/workflows/hil',
           '.github/workflows/build.yml', '.github/actions/setup_toolchain/', 'lib/uf2', 'test/hil/')
# what hil_test.py's esp_source_facts reads of the default branch, and the fork's build of the fork
ESP_FACTS = re.compile(r'ports/espressif/(partitions-[^/]+\.csv|family\.cmake|boards/board_flash\.c|'
                       r'boards/[^/]+/(board\.h|board\.cmake|sdkconfig)|bootloader_components/main/bootloader_start\.c)|'
                       r'apps/dfu_runtime/src/usb_descriptors\.c')


@functools.cache
def gpc():
  """agentrc's gh_pr_comment.py, through the bootstrap, once per process (a load checks the closure's bytes)."""
  return agentrc.load_file(GH_PR_COMMENT)


def literal(v, table=False):
  """Report text as gh_pr_comment's inline code span: one line, bounded, nothing in it rendering."""
  return gpc().literal(v, table)


def duration(s):
  """Seconds as `49s`, `4m30s` or `1h2m`; ABSENT when there are none."""
  if s is None:
    return ABSENT
  s = int(s)
  if s < 60:
    return f'{s}s'
  if s < 3600:
    return f'{s // 60}m{s % 60}s' if s % 60 else f'{s // 60}m'
  return f'{s // 3600}h{s % 3600 // 60}m' if s % 3600 // 60 else f'{s // 3600}h'


def kind(r):
  """The board's count: a blocker under either verdict, a pass only under both."""
  native = r.get('verdict')
  shared = r.get('sharedVerdict', native)
  if 'blocker' in (native, shared):
    return 'blocked'
  if native == shared == 'pass':
    return 'passed'
  return 'failed' if 'fail' in (native, shared) else 'not run'


def withheld(r):
  """A row whose report the upload withholds or the shared run rules could not read (`report <outcome>: ...`, as
  report not prepared, corrupt or missing): none of its report material is shown."""
  return not r.get('viewsUploaded', True) or bool(r.get('unsafeArtifacts')) or r.get('report') is False or \
      r.get('sharedVerdict') == 'blocker' and str(r.get('sharedDetail', '')).startswith('report ')


def step_cell(r, step):
  steps = r.get('steps') or {}
  if withheld(r) or not steps:
    return ''
  if step == 'recopy' and not r.get('espressif'):
    return ABSENT   # only the Espressif battery has recopy
  return run_report.STEP_MARK.get(steps.get(step), '')


def table_row(r):
  blinky = '' if withheld(r) else run_report.STEP_MARK.get(r.get('cleanupPass'), '')
  # buildS keeps its name across the move off the rig: it times the record's admission there
  cells = [literal(r['board'], table=True), *(step_cell(r, s) for s in STEPS), blinky, duration(r.get('buildS')),
           duration(r.get('runS'))]
  return '| ' + ' | '.join(cells) + ' |'


def note(r):
  """The board's native detail, both verdicts where they differ, and whether its report is withheld."""
  hidden = withheld(r)
  failed = None if hidden else next((s for s, ok in (r.get('steps') or {}).items() if not ok), None)
  where = failed or ('blinky' if not hidden and r.get('cleanupPass') is False else r.get('phase') or 'run')
  native, shared, shared_detail = r.get('verdict'), r.get('sharedVerdict', r.get('verdict')), r.get('sharedDetail')
  detail = str(r.get('detail') or shared_detail or native)
  if failed and detail.startswith(f'{failed}: '):
    detail = detail[len(failed) + 2:]
  extra = []
  if shared != native:
    extra.append(f'native {cell(native)}, shared run rules {cell(shared)}' +
                 (f': {literal(shared_detail)}' if shared_detail and shared_detail != detail else ''))
  if hidden:
    extra.append('report withheld')
  return f'- {literal(r["board"])} {cell(where)}: {literal(detail)}' + (f' ({"; ".join(extra)})' if extra else '')


def board_notes(r):
  """The open cleanup failures the board's battery found as it took the board, and what it could not record (`notes`),
  passed or not; neither changes a verdict."""
  return [f'- {literal(r["board"])} {literal(text)}' for text in run_report.board_notes(r)]


def report(summary, views):
  """`views` is the upload's decision (hil_ci.py's upload-views): anything but `upload` withholds every report."""
  rows = [dict(r, viewsUploaded=views == 'upload') for r in summary['boards']]
  counts = [f'{icon} {sum(kind(r) == k for r in rows)} {k}' for k, icon in KINDS if any(kind(r) == k for r in rows)]
  head = f'**{" · ".join(counts)}**' if counts else '**No board results.**'
  if summary.get('elapsedS') is not None:
    head += f' · HIL driver elapsed {duration(summary["elapsedS"])}'
  lines = [head, '']
  if rows:
    lines += ['| Board | ' + ' | '.join(STEPS) + ' | blinky | admit | run |',
              '| --- | ' + ' | '.join(':-:' for _ in STEPS) + ' | :-: | --: | --: |']
    lines += [table_row(r) for r in rows] + ['', LEGEND, '']
  notes = [n for r in rows for n in ([note(r)] if kind(r) != 'passed' else []) + board_notes(r)]
  if views != 'upload':
    shown = literal(views) if views else 'missing'
    notes.append(f'- report views withheld by the upload (upload-views: {shown}): no steps shown')
  return lines + (notes + [''] if notes else [])


def uncovered(selection):
  items = (selection or {}).get('uncovered') or []
  if not items:
    return []
  return ['Not covered on this rig:', *(f'- {literal(u["target"])}: {literal(u["reason"])}' for u in items), '']


def fork_note(harness, changed):
  """What a fork's report says of the harness, true whether or not a board ran: whose it is, and the PR's changes to it
  and to the sources of an Espressif board's facts, which the rig does not take (`changed` None: not known)."""
  text = f'From a fork: the rig takes only its firmware, with the default branch\'s harness (`{harness[:7]}`).'
  if changed is None:
    return [f'{text} ⚠️ Whether this pull request changes what the rig takes from the default branch could not be read.', '']
  for what, files in (
      ('The rig takes the default branch\'s copy of these, not this pull request\'s',
       [f for f in changed if f.startswith(HARNESS)]),
      ('An Espressif board\'s firmware is built from this pull request\'s copy of these, but the rig checks it against '
       'the default branch\'s', [f for f in changed if ESP_FACTS.fullmatch(f)])):
    if files:
      more = f' and {len(files) - 5} more' if len(files) > 5 else ''
      text += f' ⚠️ {what}: {", ".join(map(literal, files[:5]))}{more}.'
  return [text, '']


def render(summary, selection, meta, views='upload'):
  """The comment body. `summary` and `selection` are the parsed files or None; `meta` is {roster, head, tested,
  runUrl, runId, attempt}, for a fork's PR also {forkBuildUrl, changed} and `roster` a path."""
  fork = meta.get('forkBuildUrl')
  built = f'[build]({fork})' if fork else f'tested `{meta["tested"][:7]}`'
  lines = [TITLE, '', f'### {Path(meta["roster"]).name} (ci.lan)', '',
           f'_PR head `{meta["head"][:7]}` · {built} · '
           f'[run {meta["runId"]}, attempt {meta["attempt"]}]({meta["runUrl"]})_', '']
  if fork:
    lines += fork_note(meta['tested'], meta['changed'])
  boards = None if selection is None else selection.get('boards') or []
  if boards is None:
    lines += ['_Selection unavailable._', '']
  elif fork:   # the fork's own claim of what its change reaches
    lines += [f'_The fork\'s run selected {len(boards)} board{"s" if len(boards) != 1 else ""}._', '']
    rig, dropped = fork_split(boards, meta['roster'])
    selection = dict(selection, uncovered=(selection.get('uncovered') or []) + dropped)
    if not rig and summary is None:
      if boards:
        lines += ['**The rig takes none of them from a fork: no board ran.**', '']
      return finish(lines + uncovered(selection))
  elif not boards:
    lines += ['_No affected boards on this rig; no HIL run for this push._', ''] + uncovered(selection)
    return finish(lines)
  else:
    n = f'{len(boards)} board{"s" if len(boards) != 1 else ""}'
    lines += [f'_Every roster board: the HIL runner or a roster changed ({n})._' if selection.get('full')
              else f'_Boards the change reaches: {len(boards)}._', '']
  if summary is None:
    lines += ['**HIL report unavailable: the run ended without a summary (run incomplete).**', '']
  else:
    lines += report(summary, views)
  lines += uncovered(selection) + [f'_[Records, reports and logs]({meta["runUrl"]})_']
  return finish(lines)


def finish(lines):
  """The body with every @mention neutralised, so report text never pings anyone, cut within a comment's size."""
  while lines and not lines[-1]:
    lines.pop()
  return gpc().cap(gpc().neutralize_mentions('\n'.join(lines)) + '\n')


def read_json(path, key):
  """The artifact file as gh_pr_comment's read_artifact_json reads it (a regular file in its dir, no link, bounded),
  or None when it is missing, unreadable or not the expected object."""
  path = Path(path)
  doc = gpc().read_artifact_json(path.parent, path.name)
  return doc if isinstance(doc, dict) and isinstance(doc.get(key), list) else None


def read_selection(path):
  """The select job's selection, or None when it is missing or, a fork's being untrusted, not of its shape."""
  sel = read_json(path, 'boards')
  if sel is None:
    return None
  items = sel.get('uncovered', [])
  ok = all(isinstance(b, str) for b in sel['boards']) and isinstance(items, list) and \
      all(isinstance(u, dict) and isinstance(u.get('target'), str) and isinstance(u.get('reason'), str) for u in items)
  return sel if ok else None


def fork_split(named, roster):
  """The boards of a fork's selection as (those the rig job runs, the rest as `uncovered` items). `named` is untrusted:
  only names this roster has reach the rig job."""
  rig = [b for b in hil_ci.split(roster, hil_ci.roster_boards(roster))[0]
         if b in named and b not in hil_ci.KEPT_BOOTLOADER]
  return rig, [{'target': b, 'reason': "its other users keep its bootloader, never a fork's: not run"
                if b in hil_ci.KEPT_BOOTLOADER else "not commissioned in the default branch's roster: not run"}
               for b in dict.fromkeys(named) if b not in rig]


def fork_plan(selection, roster):
  boards = fork_split((read_selection(selection) or {}).get('boards') or [], roster)[0]
  with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
    f.write(f'boards={" ".join(boards)}\n')
  print('boards:', ' '.join(boards) or 'none')
  return 0


def main(argv=None):
  ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  sub = ap.add_subparsers(dest='cmd', required=True)
  r = sub.add_parser('render', help='write the comment body')
  r.add_argument('--summary', required=True, help="hil_ci.py's summary.json, which may be missing")
  r.add_argument('--selection', required=True, help="the select job's hil-selection.json, which may be missing")
  r.add_argument('--views', required=True, help="hil_ci.py's upload-views decision file, which may be missing")
  r.add_argument('--roster', required=True, help="roster file name, e.g. ci.json; a fork's PR: checkout-relative")
  r.add_argument('--head', required=True, help="the PR's head SHA")
  r.add_argument('--tested', required=True, help='the merge commit the rig tested')
  r.add_argument('--run-url', required=True)
  r.add_argument('--run-id', required=True)
  r.add_argument('--attempt', required=True)
  r.add_argument('--out', required=True)
  r.add_argument('--fork-build-url', help="a fork's PR: the run that built it")
  r.add_argument('--changed', type=Path, help="the fork PR's files, one per line")
  p = sub.add_parser('fork-plan', help="the rig job's boards for a fork's PR")
  p.add_argument('--selection', required=True)
  p.add_argument('--roster', required=True, help='checkout-relative')
  args = ap.parse_args(argv)
  if args.cmd == 'fork-plan':
    return fork_plan(args.selection, args.roster)
  meta = {'roster': args.roster, 'head': args.head, 'tested': args.tested,
          'runUrl': args.run_url, 'runId': args.run_id, 'attempt': args.attempt}
  if args.fork_build_url:
    meta.update(forkBuildUrl=args.fork_build_url,
                changed=args.changed.read_text(encoding='utf-8').splitlines() if args.changed else None)
  try:
    with open(args.views, encoding='utf-8') as f:
      views = f.read().strip()
  except (OSError, UnicodeError):
    views = None
  body = render(read_json(args.summary, 'boards'), read_selection(args.selection), meta, views)
  with open(args.out, 'w', encoding='utf-8') as out:
    out.write(body)
  return 0


if __name__ == '__main__':
  sys.exit(main())
