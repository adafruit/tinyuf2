#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# The HIL workflow's sticky PR comment: the body hil_comment.py renders from summary.json and the selection, and the
# workflow's fresh and post steps run as the runner runs them over a stand-in for agentrc's gh_pr_comment.py, whose own
# tests cover what it decides.
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / '.claude' / 'skills' / 'hil-contract' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import hil_comment as hc  # noqa: E402
import hil_test as ht  # noqa: E402

META = {'roster': 'ci.json', 'head': '4f1c2e9aaaaaaaaa', 'tested': '8a7d3b0bbbbbbbbb',
        'runUrl': 'https://github.com/o/r/actions/runs/39512345678/attempts/1', 'runId': '39512345678', 'attempt': '1'}
OK = {s: True for s in ('install', 'dfu', 'copy', 'app-ran', 'reenter')}
RUN_NAME = 'HIL PR #{}'   # hil.yml's run-name for a PR
FORK = dict(META, roster='test/hil/ci.json', forkBuildUrl='https://x/runs/9', changed=['src/a.c'])


def row(board, verdict='pass', shared='pass', **kw):
  r = {'board': board, 'phase': 'battery', 'verdict': verdict, 'detail': '', 'sharedVerdict': shared,
       'sharedDetail': '', 'steps': dict(OK), 'cleanupPass': True, 'buildS': 40, 'runS': 15}
  return {k: v for k, v in dict(r, **kw).items() if v is not None}


def selection(n=1, full=False, uncovered=()):
  return {'boards': [f'b{i}' for i in range(n)], 'full': full, 'uncovered': list(uncovered)}


def lines(text):
  return text.splitlines()


class Render(unittest.TestCase):
  def test_the_approved_shape(self):
    rows = [row('imxrt1064_evk', buildS=49, runS=22),
            row('espressif_p4_function_ev', steps=dict(OK, recopy=True), espressif=True, buildS=270, runS=160),
            row('stm32h743nucleo', 'fail', 'fail', detail='copy: CURRENT.UF2 read-back differs at block 12',
                steps={'install': True, 'dfu': True, 'copy': False})]
    sel = selection(3, full=True, uncovered=[{'target': 'ports/ch32v20x', 'reason': 'no roster board on this host'}])
    self.assertEqual(hc.render({'boards': rows, 'elapsedS': 1200}, sel, META), textwrap.dedent('''\
      ## Hardware-in-the-loop (HIL) Test Report

      ### ci.json (ci.lan)

      _PR head `4f1c2e9` · tested `8a7d3b0` · [run 39512345678, attempt 1](https://github.com/o/r/actions/runs/39512345678/attempts/1)_

      _Every roster board: the HIL runner or a roster changed (3 boards)._

      **✅ 2 passed · ❌ 1 failed** · HIL driver elapsed 20m

      | Board | install | dfu | copy | app-ran | reenter | recopy | blinky | admit | run |
      | --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | --: | --: |
      | `imxrt1064_evk` | ✅ | ✅ | ✅ | ✅ | ✅ | — | ✅ | 49s | 22s |
      | `espressif_p4_function_ev` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 4m30s | 2m40s |
      | `stm32h743nucleo` | ✅ | ✅ | ❌ |  |  | — | ✅ | 40s | 15s |

      ✅ passed · ❌ failed · blank not run · — not in this board's run · run time includes lock wait and blinky

      - `stm32h743nucleo` copy: `CURRENT.UF2 read-back differs at block 12`

      Not covered on this rig:
      - `ports/ch32v20x`: `no roster board on this host`

      _[Records, reports and logs](https://github.com/o/r/actions/runs/39512345678/attempts/1)_
      '''))

  def test_mixed_outcomes_are_counted_by_both_verdicts_and_noted(self):
    rows = [row('a'),
            row('b', 'fail', 'fail', detail='dfu: not seen', steps={'install': True, 'dfu': False}),
            row('c', 'blocker', 'blocker', cleanupPass=False,
                detail='cleanup failed or no report; board released, failure logged'),
            row('d', 'not-run', 'not-run', steps={}, cleanupPass=None, detail='locked: held by pid 7'),
            row('e', 'pass', 'blocker', sharedDetail='run caveat denies a pass')]
    body = hc.render({'boards': rows}, selection(5), META)
    self.assertIn('\n**✅ 1 passed · ❌ 1 failed · ⛔ 2 blocked · ⚪ 1 not run**\n', body)   # no elapsed: none given
    self.assertIn('_Boards the change reaches: 5._', body)
    notes = [ln for ln in lines(body) if ln.startswith('- `')]
    self.assertEqual(notes, ['- `b` dfu: `not seen`',
                             '- `c` blinky: `cleanup failed or no report; board released, failure logged`',
                             '- `d` battery: `locked: held by pid 7`',
                             '- `e` battery: `run caveat denies a pass` (native pass, shared run rules blocker)'])
    self.assertNotIn('verdict', body)
    self.assertIn('| `d` |  |  |  |  |  |  |  | 40s | 15s |', body)   # no steps: every step cell blank

  def test_the_cleanup_failures_a_battery_found_and_its_notes_are_shown_whatever_its_verdict(self):
    found = {'how': 'found-left', 'reason': 'hil_test.py', 'pid': 7, 'id': 'f1', 'at': 'T', 'detail': 'left'}
    rows = [row('a', previousCleanupFailure=found, notes=['legacyNote: cleanup log not written: x']),
            row('b', 'fail', 'fail', detail='dfu: not seen', steps={'install': True, 'dfu': False},
                previousCleanupFailure={'unavailable': 'cleanup log unreadable: x'}, openCleanupFailures=3)]
    notes = [ln for ln in lines(hc.render({'boards': rows}, selection(2), META)) if ln.startswith('- `')]
    self.assertEqual(notes, ['- `a` `Previous cleanup failure: T (found-left, hil_test.py pid 7, '
                             'id f1): left`',
                             '- `a` `Notes: legacyNote: cleanup log not written: x`',
                             '- `b` dfu: `not seen`',
                             '- `b` `Previous cleanup failure: cleanup log unreadable: x (2 earlier '
                             'still open)`'])

  def test_an_untouched_board_has_a_blank_blinky_cell(self):
    r = row('u', 'not-run', 'not-run', steps={'install': False}, cleanupPass=None,
            detail='install: no probe (nothing written)')
    body = hc.render({'boards': [r]}, selection(), META)
    self.assertIn('| `u` | ❌ |  |  |  |  | — |  | 40s | 15s |', body)
    self.assertIn('- `u` install: `no probe (nothing written)`', body)

  def test_recopy_is_absent_on_a_non_espressif_battery_and_blank_with_no_steps(self):
    rows = [row('esp', steps=dict(OK, recopy=False), espressif=True), row('arm'),
            row('esp2', 'fail', 'fail', steps={'install': True, 'dfu': False}, espressif=True),
            {'board': 'pre', 'phase': 'preflight', 'verdict': 'blocker', 'detail': 'run r1 never finished'}]
    table = [ln for ln in lines(hc.render({'boards': rows}, selection(3), META)) if ln.startswith('| ')]
    self.assertEqual(table[2:], ['| `esp` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | 40s | 15s |',
                                 '| `arm` | ✅ | ✅ | ✅ | ✅ | ✅ | — | ✅ | 40s | 15s |',
                                 '| `esp2` | ✅ | ❌ |  |  |  |  | ✅ | 40s | 15s |',
                                 '| `pre` |  |  |  |  |  |  |  | — | — |'])

  def test_a_withheld_report_shows_no_steps_and_says_why(self):
    for what, extra in (('unprepared', {}), ('unsafe', {'unsafeArtifacts': ['/x/hil_report.md']})):
      with self.subTest(what):
        r = row('w', 'pass', 'blocker', sharedDetail='report not prepared: OSError: x', **extra)
        body = hc.render({'boards': [r]}, selection(), META)
        self.assertIn('| `w` |  |  |  |  |  |  |  | 40s | 15s |', body)
        self.assertIn('- `w` battery: `report not prepared: OSError: x` (native pass, shared run rules blocker; '
                      'report withheld)', body)
        self.assertNotIn('✅ 1', body)
    r = row('u', 'pass', 'blocker', sharedDetail='run aborted', unsafeArtifacts=['/x'])
    self.assertIn('| `u` |  |', hc.render({'boards': [r]}, selection(), META))   # unsafe alone withholds

  def test_a_corrupt_or_missing_report_shows_no_steps_and_keeps_the_native_detail(self):
    for detail in ('report corrupt: Expecting value', 'report missing: no run directory'):
      with self.subTest(detail):
        r = row('c', 'fail', 'blocker', detail='copy: drive vanished', sharedDetail=detail,
                steps={'install': True, 'copy': False})
        body = hc.render({'boards': [r]}, selection(), META)
        self.assertIn('| `c` |  |  |  |  |  |  |  | 40s | 15s |', body)
        self.assertIn(f'- `c` battery: `copy: drive vanished` (native fail, shared run rules blocker: `{detail}`; '
                      'report withheld)', body)

  def test_views_the_upload_withholds_hide_every_boards_steps(self):
    for views in ('withhold', None):
      with self.subTest(views):
        body = hc.render({'boards': [row('a'), row('b')]}, selection(2), META, views)
        self.assertIn('| `a` |  |  |  |  |  |  |  | 40s | 15s |', body)
        shown = f'`{views}`' if views else 'missing'
        self.assertIn(f'- report views withheld by the upload (upload-views: {shown}): no steps shown',
                      body)
        self.assertIn('**✅ 2 passed**', body)   # the verdicts are summary.json's, not the views'

  def test_a_missing_summary_is_an_incomplete_run_never_a_pass(self):
    sel = selection(2, uncovered=[{'target': 'ports/ch32v20x', 'reason': 'none here'}])
    body = hc.render(None, sel, META)
    self.assertIn('**HIL report unavailable: the run ended without a summary (run incomplete).**', body)
    self.assertIn('- `ports/ch32v20x`: `none here`', body)
    self.assertTrue(body.endswith(f'_[Records, reports and logs]({META["runUrl"]})_\n'))
    self.assertNotIn('| Board', body)
    self.assertNotIn('blank not run', body)   # the legend only with the table

  def test_a_missing_selection_is_never_no_affected_boards(self):
    body = hc.render({'boards': [row('a')]}, None, META)
    self.assertIn('_Selection unavailable._', body)
    self.assertNotIn('No affected boards', body)
    self.assertIn('| `a` |', body)
    self.assertIn('**HIL report unavailable', hc.render(None, None, META))

  def test_no_selected_board_says_so_with_what_is_uncovered(self):
    sel = selection(0, uncovered=[{'target': 'ports/ch32v20x', 'reason': 'none here'}])
    body = hc.render(None, sel, META)
    self.assertEqual(lines(body)[6:], ['_No affected boards on this rig; no HIL run for this push._', '',
                                       'Not covered on this rig:', '- `ports/ch32v20x`: `none here`'])

  def test_mentions_are_neutralised_everywhere(self):
    r = row('m', 'fail', 'fail', detail='copy: @hathach and @org/team, mail a@b', steps={'copy': False})
    sel = selection(uncovered=[{'target': 'x', 'reason': 'ask @someone'}])
    body = hc.render({'boards': [r]}, sel, META)
    self.assertIsNone(re.search(r'@\w', body), body)
    self.assertIn('@​hathach and @​org/team, mail a@​b', body)
    self.assertIn('ask @​someone', body)

  def test_a_body_past_a_comments_size_is_cut_at_a_line_end(self):
    rows = [row(f'b{i}', 'fail', 'fail', detail='copy: ' + 'x' * 250, steps={'copy': False}) for i in range(400)]
    body = hc.render({'boards': rows}, selection(400), META)
    self.assertLessEqual(len(body), hc.gpc().MAX_COMMENT)
    self.assertTrue(body.endswith("…truncated: see the run's artifacts.\n"), body[-200:])

  def test_report_text_cannot_break_the_table_or_a_bullet(self):
    r = row('p|q', 'fail', 'fail', detail='copy: a | b\nc\r\nd', steps={'copy': False})
    body = hc.render({'boards': [r]}, selection(), META)
    # one line; a pipe escaped only in a table cell, where GFM unescapes it inside the code span
    self.assertIn('| `p\\|q` | ', body)
    self.assertIn('- `p|q` copy: `a | b c d`\n', body)

  def test_report_text_renders_literally(self):
    # a build's compiler or CMake output reaches the detail: no image, HTML, link or code span of its own renders
    r = row('x|![b](https://e.invalid/b.svg)', 'fail', 'blocker', steps={'install': False},
            detail='install: ![ok](https://e.invalid/p.svg) <details> [l](https://e.invalid) `a` ``b``',
            sharedDetail='report corrupt: <img src=x> **y**')
    sel = selection(uncovered=[{'target': 'ports/`x`', 'reason': '<b>none</b>'}])
    body = hc.render({'boards': [r]}, sel, META, '<script>')
    self.assertIn('| `x\\|![b](https://e.invalid/b.svg)` |', body)
    self.assertIn('- `x|![b](https://e.invalid/b.svg)` battery: '
                  '``` install: ![ok](https://e.invalid/p.svg) <details> [l](https://e.invalid) `a` ``b`` ``` '
                  '(native fail, shared run rules blocker: `report corrupt: <img src=x> **y**`; report withheld)\n', body)
    self.assertIn('(upload-views: `<script>`)', body)
    self.assertIn('- `` ports/`x` ``: `<b>none</b>`\n', body)

  def test_a_forks_report_names_the_harness_and_what_of_it_did_not_run(self):
    meta = FORK
    text = hc.render({'boards': [row('b')]}, selection(), meta)
    self.assertIn('· [build](https://x/runs/9) · [run ', text)
    note = f'From a fork: the rig takes only its firmware, with the default branch\'s harness (`{META["tested"][:7]}`).'
    self.assertIn(f'\n{note}\n', text)
    self.assertIn(f'\n{note}\n', hc.render(None, selection(0), meta))   # true with no board run too
    harness = ['test/hil/ci.json', '.github/workflows/hil.yml', '.github/workflows/build.yml', 'lib/uf2',
               '.github/actions/setup_toolchain/toolchain.json']
    esp = ['ports/espressif/partitions-4MB.csv', 'ports/espressif/boards/b/sdkconfig']
    own = ['src/a.c', 'lib/tinyusb', '.github/workflows/label.yml', 'ports/espressif/boards/b/README.md',
           'ports/stm32f4/boards/b/board.h']
    text = hc.render(None, selection(), dict(meta, changed=[*own, *harness, *esp]))
    self.assertIn(f'{note} ⚠️ The rig takes the default branch\'s copy of these, not this pull request\'s: '
                  f'{", ".join(f"`{f}`" for f in harness)}. ⚠️ An Espressif board\'s firmware is built from this pull '
                  'request\'s copy of these, but the rig checks it against the default branch\'s: '
                  f'{", ".join(f"`{f}`" for f in esp)}.\n', text)
    self.assertIn('could not be read', hc.render(None, selection(), dict(meta, changed=None)))
    self.assertNotIn('no board ran', text := hc.render(None, selection(0, full=True), meta))
    self.assertIn("_The fork's run selected 0 boards._", text)
    self.assertIn("_The fork's run selected 2 boards._", hc.render(None, selection(2, full=True), meta))

  def test_every_source_of_an_espressif_boards_facts_is_one_the_report_names(self):
    board, read, real = 'espressif_esp32s3_devkitc_1', set(), Path.read_text

    def read_text(path, *a, **kw):
      read.add(path.relative_to(ROOT).as_posix())
      return real(path, *a, **kw)
    with mock.patch.object(Path, 'read_text', read_text):
      ht.esp_source_facts({'name': board, 'port': 'espressif', 'device': 'esp32s3'})
    self.assertIn(f'ports/espressif/boards/{board}/board.h', read)
    self.assertEqual([f for f in sorted(read) if not hc.ESP_FACTS.fullmatch(f)], [])

  def test_a_forks_boards_the_rig_does_not_take_are_reported_as_not_run(self):
    sel = {'boards': ['stm32f407disco', 'max32666fthr', 'metro_m4_express', '[x](y)'],
           'uncovered': [{'target': 'ports/ch32v20x', 'reason': 'none here'}]}
    missing = "not commissioned in the default branch's roster: not run"
    dropped = [f'- `max32666fthr`: `{missing}`',
               "- `metro_m4_express`: `its other users keep its bootloader, never a fork's: not run`",
               f'- `[x](y)`: `{missing}`']
    text = hc.render({'boards': [row('stm32f407disco')]}, sel, FORK)
    self.assertIn('### ci.json (ci.lan)\n', text)
    self.assertIn('**✅ 1 passed**', text)
    self.assertIn('\n'.join(['Not covered on this rig:', '- `ports/ch32v20x`: `none here`', *dropped]) + '\n', text)
    self.assertIn('(run incomplete)', hc.render(None, sel, FORK))   # a board was to run
    text = hc.render(None, dict(sel, boards=sel['boards'][1:]), FORK)
    self.assertIn('**The rig takes none of them from a fork: no board ran.**', text)
    self.assertNotIn('run incomplete', text)
    self.assertTrue(text.endswith('\n'.join(dropped) + '\n'), text)

  def test_a_selection_not_of_its_shape_is_unavailable(self):
    with tempfile.TemporaryDirectory() as d:
      path = Path(d) / 's.json'
      for over, ok in (({}, True), ({'uncovered': 3}, False), ({'uncovered': ['x']}, False),
                       ({'uncovered': [{'target': 'x'}]}, False), ({'boards': [['x']]}, False)):
        with self.subTest(over=over):
          path.write_text(json.dumps({**selection(), **over}))
          self.assertEqual(hc.read_selection(path) is not None, ok)

  def test_only_commissioned_boards_of_this_roster_reach_a_forks_rig_job(self):
    with tempfile.TemporaryDirectory() as d:
      sel, out = Path(d) / 's.json', Path(d) / 'out'
      for boards, want in ((['stm32f407disco', 'mine; id', '$(id)', 'x\nboards=y', 'max32666fthr', 'metro_m4_express'],
                            'stm32f407disco'), (['stm32f407disco', 3], ''), ('stm32f407disco', ''), (None, '')):
        with self.subTest(boards=boards), mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}), \
             contextlib.redirect_stdout(io.StringIO()):
          out.unlink(missing_ok=True)
          sel.write_text(json.dumps({'boards': boards}))
          self.assertEqual(hc.main(['fork-plan', '--selection', str(sel), '--roster', 'test/hil/ci.json']), 0)
          self.assertEqual(out.read_text(), f'boards={want}\n')

  def test_durations(self):
    for s, want in ((None, '—'), (0, '0s'), (49, '49s'), (60, '1m'), (270, '4m30s'), (1200, '20m'), (3600, '1h'),
                    (3720, '1h2m'), (3725, '1h2m')):
      self.assertEqual(hc.duration(s), want, s)


# agentrc's gh_pr_comment.py as the fresh and post steps run it: its argv kept, G_SAYS printed, exiting G_EXIT
G = '''#!/usr/bin/env python3
import json, os, sys
json.dump(sys.argv[1:], open(os.environ["G_ARGV"], "w"))
print(os.environ["G_SAYS"])
sys.exit(int(os.environ["G_EXIT"]))
'''

# the runner's command by a step's `shell:` key: pipefail only where the step names bash
SHELLS = {None: ['bash', '-e'], 'bash': ['bash', '--noprofile', '--norc', '-eo', 'pipefail']}

# a gh whose pulls lookup answers PRS and exits PRS_EXIT, and how the workflow asks it for a fork's head
GH_PULLS = '#!/bin/sh\necho "$*" >> "$ASKED"\nprintf "%s" "$PRS"\nexit "$PRS_EXIT"\n'
PULLS_ASKED = 'api --paginate -X GET repos/o/r/pulls -f state=all -f per_page=100 -f head=f:b\n'


class Cli(unittest.TestCase):
  def setUp(self):
    t = tempfile.TemporaryDirectory()
    self.addCleanup(t.cleanup)
    self.tmp = Path(t.name)
    self.env = dict(os.environ, GITHUB_REPOSITORY='o/r', PR='5', HEAD_SHA='a' * 40, GITHUB_RUN_ID='7',
                    GITHUB_RUN_ATTEMPT='1')

  def test_render_reads_missing_or_unreadable_files_as_unavailable(self):
    (self.tmp / 'bad.json').write_text('{"boards": [')
    out = self.tmp / 'comment.md'
    with mock.patch.object(sys, 'stdout', io.StringIO()):
      self.assertEqual(hc.main(['render', '--summary', str(self.tmp / 'none.json'), '--selection',
                                str(self.tmp / 'bad.json'), '--views', str(self.tmp / 'none'), '--roster', 'ci.json', '--head', 'h' * 40, '--tested',
                                't' * 40, '--run-url', 'https://x', '--run-id', '7', '--attempt', '1', '--out',
                                str(out)]), 0)
    body = out.read_text(encoding='utf-8')
    self.assertIn('_Selection unavailable._', body)
    (self.tmp / 'views').write_bytes(b'\xff')
    (self.tmp / 'summary.json').write_text(json.dumps({'boards': [{'board': 'a', 'verdict': 'pass', 'steps': {'install': True}}]}))
    with mock.patch.object(sys, 'stdout', io.StringIO()):
      self.assertEqual(hc.main(['render', '--summary', str(self.tmp / 'summary.json'), '--selection',
                                str(self.tmp / 'bad.json'), '--views', str(self.tmp / 'views'), '--roster', 'ci.json',
                                '--head', 'h' * 40, '--tested', 't' * 40, '--run-url', 'https://x', '--run-id', '7',
                                '--attempt', '1', '--out', str(out)]), 0)
    self.assertIn('upload-views: missing', out.read_text(encoding='utf-8'))
    self.assertIn('**HIL report unavailable', body)
    (self.tmp / 'link.json').symlink_to(self.tmp / 'summary.json')   # an artifact's link is never followed
    with mock.patch.object(sys, 'stdout', io.StringIO()):
      self.assertEqual(hc.main(['render', '--summary', str(self.tmp / 'link.json'), '--selection',
                                str(self.tmp / 'bad.json'), '--views', str(self.tmp / 'views'), '--roster', 'ci.json',
                                '--head', 'h' * 40, '--tested', 't' * 40, '--run-url', 'https://x', '--run-id', '7',
                                '--attempt', '1', '--out', str(out)]), 0)
    self.assertIn('**HIL report unavailable', out.read_text(encoding='utf-8'))

  def step(self, name, flow='hil.yml', **env):
    """Step `name` of the workflow `flow` run as the runner runs it: (exit, its GITHUB_OUTPUT, its stdout)."""
    text = (ROOT / '.github' / 'workflows' / flow).read_text()
    step = re.search(rf'\n      - name: {re.escape(name)}\n((?:        .*\n)+)', text).group(1)
    body = re.search(r'^        run: \|\n((?:          .*\n)+)', step, re.M).group(1)
    shell = re.search(r'^        shell: (\S+)', step, re.M)
    output = self.tmp / 'github-output'
    output.write_text('')
    p = subprocess.run([*SHELLS[shell and shell.group(1)], '-c', textwrap.dedent(body)], cwd=ROOT,
                       env=dict(self.env, GITHUB_OUTPUT=str(output), **env), capture_output=True, text=True)
    return p.returncode, output.read_text(), p.stdout

  def g_step(self, name, code, says, **env):
    """Step `name` over a stand-in gh_pr_comment.py exiting `code` after printing `says`: (exit, its GITHUB_OUTPUT,
    its stdout, the stand-in's argv)."""
    g, argv = self.tmp / 'gh_pr_comment.py', self.tmp / 'argv.json'
    g.write_text(G)
    code, output, stdout = self.step(name, G=str(g), G_ARGV=str(argv), G_SAYS=says, G_EXIT=str(code), **env)
    return code, output, stdout, json.loads(argv.read_text())

  def fresh_step(self, code, says):
    return self.g_step('Check this run is the newest for the PR head', code, says)

  def post_step(self, code, says):
    return self.g_step('Post the report', code, says)

  def test_the_workflow_names_a_pull_request_run_as_fresh_and_the_post_match_it(self):
    text = (ROOT / '.github' / 'workflows' / 'hil.yml').read_text()
    name = re.search(r"^run-name: .*format\('([^']*)', github\.event\.pull_request\.number\)", text, re.M)
    self.assertIsNotNone(name, 'hil.yml has no run-name naming the PR')
    self.assertEqual(name.group(1).replace('{0}', '{}'), RUN_NAME)

  def test_fresh_is_agentrcs_check_of_this_attempt_of_this_prs_hil_runs(self):
    code, output, _, argv = self.fresh_step(0, 'current')
    self.assertEqual((code, output), (0, 'post=true\n'))
    self.assertEqual(argv[0], 'fresh')
    self.assertEqual(dict(zip(argv[1::2], argv[2::2])), {
      '--repo': 'o/r', '--pr': '5', '--run-id': '7', '--attempt': '1', '--head-sha': 'a' * 40,
      '--workflow': 'hil.yml', '--run-name': RUN_NAME.format(5)})

  def test_fresh_skips_when_stale_and_fails_when_the_api_cannot_tell(self):
    code, output, stdout, _ = self.fresh_step(1, 'stale: run 7 attempt 2 is newer than attempt 1')
    self.assertEqual((code, output), (0, ''))
    self.assertIn('::notice title=HIL report not posted::stale: run 7 attempt 2 is newer than attempt 1', stdout)
    self.assertEqual(self.fresh_step(2, '')[:2], (2, ''))

  def test_the_post_is_agentrcs_sticky_post_of_the_rendered_body_under_the_existing_marker_for_this_prs_runs(self):
    code, _, stdout, argv = self.post_step(0, 'updated https://c/11')
    self.assertEqual((code, stdout), (0, 'updated https://c/11\n'))
    self.assertEqual(argv[0], 'post')
    self.assertEqual(dict(zip(argv[1::2], argv[2::2])), {
      '--repo': 'o/r', '--pr': '5', '--header': 'hil-report', '--body-file': 'comment.md', '--run-id': '7',
      '--attempt': '1', '--head-sha': 'a' * 40, '--workflow': 'hil.yml', '--run-name': RUN_NAME.format(5)})

  def test_the_post_notes_a_stale_run_and_fails_on_anything_else(self):
    self.assertEqual(self.post_step(1, 'stale: run 8 is newer than run 7')[::2],
                     (0, '::notice title=HIL report not posted::stale: run 8 is newer than run 7\n'))
    self.assertEqual(self.post_step(2, 'unknown: gh api graphql: HTTP 502')[::2],
                     (2, '::error title=HIL report not posted::unknown: gh api graphql: HTTP 502\n'))

  def pulls_env(self, pages, title, fails=False):
    """The env of a hil_comment.yml step that looks up the PRs of the fork's head: `pages` of them, by GH_PULLS."""
    gh, asked = self.tmp / 'gh', self.tmp / 'asked'
    gh.write_text(GH_PULLS)
    gh.chmod(0o755)
    asked.write_text('')
    return {'HEAD_BRANCH': 'b', 'HEAD_REPO': 'f/r', 'TITLE': title, 'ASKED': str(asked), 'PRS_EXIT': str(int(fails)),
            'PRS': ''.join(map(json.dumps, pages)), 'PATH': f'{self.tmp}:{os.environ["PATH"]}'}

  def test_a_forks_post_is_for_its_heads_runs_by_name_only_where_prs_share_the_head_by_then(self):
    """The fork chooses its runs' names: one it renames must not leave an earlier report showing, nor a sibling's newer
    run make this one stale."""
    head = {'ref': 'b', 'sha': 'a' * 40, 'repo': {'full_name': 'f/r'}}
    pr = {'number': 5, 'state': 'open', 'head': head}
    sibling, closed = dict(pr, number=8), dict(pr, number=8, state='closed')
    other, mine = dict(sibling, head=dict(head, sha='c' * 40)), RUN_NAME.format(5)
    post = {'flow': 'hil_comment.yml', 'RUN_ID': '9', 'RUN_ATTEMPT': '2', 'RUNNER_TEMP': '/t'}
    # plan found the PR alone on its head
    self.assertEqual(self.step("Resolve the PR from the run's metadata", 'hil_comment.yml',
                               **self.pulls_env([[pr]], mine))[:2], (0, 'number=5\n'))
    for what, pages, title, name in (
        ('still alone', [[pr]], mine, {}),
        ('alone, renamed', [[pr]], 'x', {}),
        ('alone on two pages', [[pr], [pr]], mine, {}),
        ('a sibling of another head', [[pr, other]], mine, {}),
        ('a sibling since plan', [[pr, sibling]], mine, {'--run-name': mine}),
        ('a closed sibling, over pages', [[pr], [closed]], mine, {'--run-name': mine}),
        ('a sibling since plan, renamed', [[pr, sibling]], 'x', {}),
        ("a sibling since plan, the sibling's name", [[pr, sibling]], RUN_NAME.format(8), {})):
      with self.subTest(what):
        code, _, _, argv = self.g_step('Post the report', 0, 'created https://c/1', **post,
                                       **self.pulls_env(pages, title))
        self.assertEqual((self.tmp / 'asked').read_text(), PULLS_ASKED)
        self.assertEqual((code, argv[0]), (0, 'post'))
        self.assertEqual(dict(zip(argv[1::2], argv[2::2])), {
          '--repo': 'o/r', '--pr': '5', '--header': 'hil-report', '--body-file': '/t/comment.md', '--run-id': '9',
          '--attempt': '2', '--head-sha': 'a' * 40, '--workflow': 'hil.yml', **name})
    for what, pages, fails in (('a failed lookup', [[pr]], True), ('no list', ['x'], False)):
      with self.subTest(what):   # never read as unshared: nothing is posted
        (self.tmp / 'argv.json').unlink(missing_ok=True)
        code = self.step('Post the report', G=str(self.tmp / 'gh_pr_comment.py'), G_SAYS='', G_EXIT='0',
                         G_ARGV=str(self.tmp / 'argv.json'), **post, **self.pulls_env(pages, mine, fails))[0]
        self.assertNotEqual(code, 0)
        self.assertFalse((self.tmp / 'argv.json').exists())

  def test_a_forks_run_name_picks_its_pr_only_where_prs_open_or_closed_share_the_head(self):
    head = {'ref': 'b', 'sha': 'a' * 40, 'repo': {'full_name': 'f/r'}}
    pr = {'number': 8, 'state': 'open', 'head': head}
    closed = dict(pr, number=5, state='closed')
    both = [[pr], [closed]]   # over pages
    foreign = [dict(pr, number=5, head=dict(head, **o)) for o in ({'sha': 'c' * 40}, {'ref': 'c'}, {'repo': None},
                                                                  {'repo': {'full_name': 'f/r2'}})]
    for what, prs, title, number in (
        ('one PR, a foreign name', [[pr]], 'HIL PR #5', '8'),
        ('one closed PR', [[closed]], 'HIL PR #5', ''),
        ('others of another head', [[pr, *foreign]], 'HIL PR #5', '8'),
        ('only others', [foreign], 'HIL PR #5', ''),
        ('one PR on two pages', [[pr], [pr]], 'HIL PR #5', '8'),
        ('no PR', [[]], 'HIL PR #8', ''),
        ('several open', [[pr, dict(pr, number=9)]], 'HIL PR #9', '9'),
        ("a closed sibling, the open one's name", both, 'HIL PR #8', '8'),
        ("a closed sibling's name", both, 'HIL PR #5', ''),
        ("another head's name", [[pr, closed, dict(foreign[0], number=7)]], 'HIL PR #7', ''),
        ("no PR's name", both, 'HIL PR #99', ''),
        ('no run-name', both, 'HIL', ''),
        ('another form', both, 'HIL PR #8/files', ''),
        ('a second line', both, 'HIL PR #8\nboards=x', ''),
        ('a script', both, 'HIL PR #$(id)', ''),
        ('a failed lookup', [[pr]], 'HIL PR #8', None),
        ('no list', ['x'], 'HIL PR #8', None)):
      with self.subTest(what):
        code, output, _ = self.step("Resolve the PR from the run's metadata", 'hil_comment.yml',
                                    **self.pulls_env(prs, title, what == 'a failed lookup'))
        if number is None:
          self.assertNotEqual(code, 0)
          self.assertEqual(output, '')
        else:
          self.assertEqual((code, output), (0, f'number={number}\n'))
        self.assertEqual((self.tmp / 'asked').read_text(), PULLS_ASKED)

  def test_only_the_newest_selection_and_build_of_each_planned_board_are_downloaded_by_id(self):
    """download-artifact logs the name and digest of each it takes, and the runner takes a `##[command]` in them."""
    gh = self.tmp / 'gh'
    gh.write_text('#!/bin/sh\n[ "$*" = "api --paginate repos/o/r/actions/runs/9/artifacts?per_page=100" ] || exit 1\n'
                  '[ -n "$PAGES" ] || exit 1\nprintf "%s" "$PAGES"\n')
    gh.chmod(0o755)
    hostile = [(7, 'hil-build-##[add-mask]1%0A'), (8, 'hil-build-a##[add-mask]1'), (9, 'hil-build-'), (10, 'a'),
               (11, 'hil-build-a b'), (12, 'hil-build-c'), (13, 'x-hil-build-a'), (14, 'hil-build-a\nbuilds=1'),
               (15, 'hil-selection\nselection=1'), (16, 'hil-selection##[add-mask]1')]
    good, old, sel = 'sha256:' + '0a' * 32, (1, 'hil-build-a'), 'hil-selection'
    bad = ('##[add-mask]1', f'{good}##[add-mask]1', f'##[add-mask]1{good}', f'{good}\n', f'x\n{good}', good[:-1],
           good.upper(), '', None, 3)
    for what, boards, pages, selection, builds in (
        *((f'newest digest {d!r}', 'a b', [[old, (3, 'hil-build-a', d), (2, 'hil-build-b'), (4, sel), (5, sel, d)]],
           '', '2') for d in bad),
        ('an older malformed digest', 'a', [[(1, 'hil-build-a', bad[0]), (2, 'hil-build-a'), (3, sel, bad[0]),
                                             (4, sel)]], '4', '2'),
        ('hostile names', 'a b', [[*hostile, (1, 'hil-build-a')], [(2, 'hil-build-b'), (3, sel)]], '3', '1,2'),
        ('duplicates, over pages', 'a b', [[(3, 'hil-build-a'), (5, 'hil-build-a'), (6, sel)],
                                           [(4, 'hil-build-a'), (2, sel)]], '6', '5'),
        ('no match', 'a b', [hostile], '', ''),
        ('no artifact', 'a b', [[]], '', ''),
        ('no answer', 'a b', [], None, None)):
      with self.subTest(what):
        doc = ''.join(json.dumps({'total_count': 9, 'artifacts': [
          {'id': i, 'name': n, 'digest': d[0] if d else good} for i, n, *d in page]})
                      for page in pages)
        env = {'RUNNER_TEMP': str(self.tmp), 'PATH': f'{self.tmp}:{os.environ["PATH"]}'}
        listed = self.step("The artifacts of the fork's run", 'hil_comment.yml', RUN_ID='9', PAGES=doc, **env)
        if selection is None:
          self.assertEqual(listed, (1, '', ''))
          continue
        self.assertEqual(listed, (0, f'selection={selection}\n', ''))
        self.assertEqual(self.step('The builds of those boards', 'hil_comment.yml', BOARDS=boards, **env),
                         (0, f'builds={builds}\n', ''))

  def test_a_failed_artifact_lookup_fails_a_forks_plan_and_never_its_report(self):
    text = (ROOT / '.github' / 'workflows' / 'hil_comment.yml').read_text()
    plan, rig, comment = (text[text.index(f'\n  {a}:\n'):text.index(f'\n  {b}:\n') if b else None] for a, b in
                          (('plan', 'hil-run-fork'), ('hil-run-fork', 'hil-comment'), ('hil-comment', None)))

    def step(job, name):
      return re.search(rf'\n      - name: {re.escape(name)}\n((?:        .*\n)+)', job).group(1)
    self.assertNotIn('continue-on-error', plan)   # a re-run of failed jobs repeats what failed
    self.assertIn("        if: steps.resolve.outputs.number != ''\n", step(plan, "The artifacts of the fork's run"))
    self.assertIn("        if: steps.boards.outputs.boards != ''\n", step(plan, 'The builds of those boards'))
    self.assertIn("    if: ${{ !cancelled() && needs.plan.outputs.number != '' }}\n", comment)
    self.assertIn('        continue-on-error: true\n', step(comment, 'Download the selection'))
    for output, source in (('selection', 'artifacts'), ('builds', 'builds')):
      self.assertIn(f'      {output}: ${{{{ steps.{source}.outputs.{output} }}}}\n', plan)
    for job, name, ids in ((plan, 'Download the selection', 'steps.artifacts.outputs.selection'),
                           (rig, "Fetch the fork's builds", 'needs.plan.outputs.builds'),
                           (comment, 'Download the selection', 'needs.plan.outputs.selection')):
      with self.subTest(ids):
        fetch = step(job, name)
        self.assertIn(f"        if: {ids} != ''\n", fetch)   # no id is every artifact to the action
        self.assertIn(f'          artifact-ids: ${{{{ {ids} }}}}\n', fetch)
        self.assertNotRegex(fetch, r'\n          (name|pattern):')

  def test_the_rig_artifact_is_the_rig_jobs_attempts_and_fresh_checks_this_one(self):
    # re-running failed jobs keeps a passed rig job's outputs and artifact, so the pr-comment job's own attempt has none
    text = (ROOT / '.github' / 'workflows' / 'hil.yml').read_text()
    jobs = dict(re.findall(r'^  ([\w-]+):\n((?:(?:    .*)?\n)+)', text[text.index('\njobs:\n'):], re.M))
    self.assertIn('    outputs:\n      attempt: ${{ github.run_attempt }}\n', jobs['hil-run'])
    self.assertIn('          name: hil-run-${{ github.run_attempt }}\n', jobs['hil-run'])
    comment = jobs['pr-comment']
    self.assertIn('      RIG_ATTEMPT: ${{ needs.hil-run.outputs.attempt || github.run_attempt }}\n', comment)
    self.assertIn('          name: hil-run-${{ env.RIG_ATTEMPT }}\n', comment)
    self.assertIn('/attempts/$RIG_ATTEMPT" \\\n', comment)
    self.assertIn('--attempt "$RIG_ATTEMPT" --out comment.md', comment)
    self.assertEqual(comment.count('github.run_attempt') + comment.count('GITHUB_RUN_ATTEMPT'), 3)

  def test_the_rig_artifact_is_downloaded_only_once_the_run_may_post(self):
    text = (ROOT / '.github' / 'workflows' / 'hil.yml').read_text()
    step = re.search(r'\n      - name: Download the records, reports and logs\n((?:        .*\n)+)', text)
    self.assertLess(text.index('        id: fresh\n'), step.start())
    self.assertIn("        if: steps.fresh.outputs.post == 'true'\n", step.group(1))


if __name__ == '__main__':
  unittest.main()
