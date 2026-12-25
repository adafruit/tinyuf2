---
name: hil-contract
description: The TinyUF2 HIL contract: its roster, selection, build record, battery, locks, report and recovery under agentrc's `hil` rules. Use when a change needs hardware evidence on a rig board, when a debug or validation session must take, flash, clean up or release a TinyUF2 rig board, or when a workflow asks for "the project's HIL contract".
---

# HIL contract

`scripts/hil_test.py` holds the mechanics: roster and source checks, firmware binding, locking, the probe and USB steps, cleanup and the JSON report. Agents call it instead of composing J-Link, mtools or lock commands. This page is TinyUF2's contract under agentrc's `hil` skill, which is read first.

## Hosts/rosters

- One roster per host, `<roster>` in the commands below: `test/hil/ci.json` on the ci.lan rig (`hostname` `ci`, where the CI job below runs), the only tracked roster, and on htpc's bench an optional `test/hil/local.json`, untracked (`.gitignore`), listing only the boards attached there for the work at hand; `hostname` says which you are on. An entry in `local.json` for `imxrt1060_evk`, `stm32f411ve_discovery`, `stm32h563_nucleo` or `espressif_esp32s3_devkitc_1` without `probe` locks under its TinyUF2 name, not tinyusb's, so neither project's run excludes the other's. Before restoring an absent copy, or adding or using such an entry: commissioning.md, Bench roster. Elsewhere a J-Link, ST-LINK or openocd run fails at `install`, where no probe with the roster's serial is found, before anything is written: `cleanup.state` is `untouched` and nothing stays held. An Espressif board without exactly one tty with its route's serial (for a USJ serial, also on the one 303a:1001 with that serial) stops at the runner's probe check, after the lock: a `ran: false` row with `detail` `probe check: ...`, nothing written and nothing held. Both hosts are shared with tinyusb's rosters (its contract's Hosts/rosters: `test/hil/local.json` on htpc, `test/hil/tinyusb.json` on ci.lan): a rig-wide operation runs only as tinyusb's contract's Reservation gives it, with every roster its Hosts/rosters names for that host (`hil` Board locks).
- ci.lan has no build toolchain: every record it runs is built off the rig and admitted there (Build, Hosted). Its self-hosted runner runs as the dedicated user `ghrunner-tinyuf2`, without sudo, its work dir `/opt/actions-runner/tinyuf2/_work`.
- The launcher for `hil`'s Farm check is tinyusb's, whose ci.lan roster holds every board of `test/hil/ci.json`: `ssh ci.lan 'cd ~/code/tinyusb && python3 test/hil/helper/hil_farm_check.py -b <board> [-b <board> ...]'`, under tinyusb's names, which differ for `imxrt1064_evk` (`mimxrt1064_evk`) and `espressif_esp32s31_func_core` (`espressif_s31_function_core`).
- Remote attempts run as the ssh user, the CI job as `ghrunner-tinyuf2`; both share `/tmp/tinyusb-hil-locks`, which must be mode 1777 (the farm creates it so). Each remote run is an attempt directory on ci.lan, `~/hil-remote/tinyuf2/<run id>`.

A roster entry is named by its TinyUF2 board (`ports/<port>/boards/<name>`, which also gives the port) and keeps tinyusb's shape (`name`, `uid`, the serial TinyUF2 reports), its flasher (`flasher {name, uid, args}`) agentrc's board registry's (`skills/hil/boards.json` of the selected agentrc, agentrc `hil` Board registry), found by the entry's `probe`, the serial of the debug probe the board is wired to: an entry with `probe` names no `flasher` (one that does is refused), and only a bench board the registry does not hold names its own. The runner, the build's binding (`check_build.py`'s `board_flasher`) and agentrc's `rtt.py`, `pc_sample.py` and `probe_state.py` resolve it the same way, so those resolve a J-Link or openocd entry's probe with `--hil-config <roster> --board <name>`. An `stlink` (STM32CubeProgrammer) flasher names no openocd configuration, so none of them resolves it: `rtt.py` reaches it only with explicit openocd flags (agentrc's `rtt` skill, OpenOCD route), `pc_sample.py` and `probe_state.py` not at all. A J-Link entry has `args` exactly `-device <name>`; the runner uses SWD at 4000 kHz, so pass the same to those scripts, `--interface swd --speed 4000`. A board's lock (`<lock>` below) is agentrc's registry name for it when the entry has `probe` (agentrc `hil` Board locks), whatever this roster or another project's calls it, else the entry's `name`; the helper's `status`, holder records and the report rows' `lock` show it. The flasher forms and the entry's `tinyuf2` block (`device`, `reentry`, `routes`, `usbPower`): commissioning.md, Roster entry, before adding or changing an entry. An Espressif board may have a further install route (`routes`). It shares the board's one lock and entry: `run`, `install` and `restore` take `--route openocd_esp`, chosen before any board access and never switched after a failure, and `run` refuses a route pending commissioning, which installs and restores only.

The battery runs a board only after commissioning sets `reentry` and confirms `uid`; `install` and `restore` work without `reentry`, for commissioning. Only commissioned roster boards can be offered for a run: an entry without `reentry` is pending commissioning, which CI never runs (harness.md, CI). Adding a board is commissioning, the lead's (`commissioning.md`), never a review-time or dispatch-time action: the runner refuses a build record from a dirty tree, an uncommitted roster entry included.

## Selection

`python3 .claude/skills/build/scripts/check_build.py --select-only (--diff-file <file> | --base <ref> [--worktree]) --hil-config <roster>` adds `hil.{boards, full, uncovered}`. Run the battery when `full` is set or `boards` is non-empty. An empty diff file selects nothing; a caller without the changed-file list passes `--base`. `uncovered` names what no roster board on this host can run; report it, never treat it as covered. An app source (`apps/`, `ports/<port>/apps/`) selects no board and is uncovered, except `dfu_runtime`, which selects the Espressif boards of the ports that build it, and leaves uncovered each port that builds it without one (mimxrt10xx today): the battery runs the bootloader with its generated fixture on J-Link and ST-LINK boards and with `dfu_runtime` on Espressif boards. The runner, the build scripts it imports, its lock helper's pin and the roster (`.claude/skills/hil-contract/scripts/`, the agentrc bootstrap among them, `.claude/skills/build/scripts/`, `test/hil/*.json`, the agentrc pin among them) select every roster board; a wording change to this page selects none. `hil.boards` names roster boards whatever their commissioning; CI drops the pending ones (harness.md, CI).

There are no examples or test names to select: a run is the whole battery on one board, and the board is the only selection.

## Build

```bash
mkdir -p cmake-build/hil
python3 .claude/skills/build/scripts/check_build.py --board <board> --shared --hil-config <roster> > cmake-build/hil/<board>.build.json
```

`<board>` is the roster name, the TinyUF2 board name; it builds with its port's one backend, ESP-IDF on an espressif board and cmake on every other. A fresh worktree, a review worktree included, needs CLAUDE.md's worktree setup (submodules and dependency links) before `check_build.py` can build in it.

The build record is this contract's build receipt: build it on the clean, pinned HEAD with `--hil-config` and pass it with `--build-record`. The run refuses a build record that is not clean, does not match the checkout now (HEAD, submodules, `get_deps` dependencies at their pins), or whose artifacts changed since. Beside its `input`, never a firmware input, the record binds `agentrc`, the portable identity (commit and closure digests) of the agentrc the build loaded (harness.md, Bootstrap), refused at the build when a closure file changed since it loaded; every admission (the runner's, `hil_hosted.py admit`, a remote driver's) refuses a record binding none or another than the one it loads, whatever agentrc's own dirty flag: rebuild it. Commit first; ESP-IDF's records also go stale at the next commit (build contract). What a record binds, per backend: battery.md, Build record, when one is refused.

### Hosted

Every record ci.lan runs is built off the rig and admitted there (`scripts/hil_hosted.py`): the CI job's (Execution, CI) on a GitHub-hosted runner, a remote run's (Execution, Remote) on the dev PC that launches it, and a commissioning record from a dispatch (commissioning.md):

```bash
python3 .claude/skills/hil-contract/scripts/hil_hosted.py build --board <board> --roster test/hil/ci.json --out <dir>
python3 .claude/skills/hil-contract/scripts/hil_hosted.py admit --artifact <dir>/<board> --board <board> --roster test/hil/ci.json --out cmake-build/hil
```

What `build` needs on PATH and what `admit` checks (a refusal is exit 2): harness.md, Hosted, when one fails. `admit` then writes `<board>.build.json` and `<board>.provenance.json` to `--out`. That record is the `--build-record` of `run`, `install` and `restore`, which admit it again as any record; it goes stale at the next commit like any IDF record. On ci.lan a record for a manual `install`, `restore` or recovery is such an admitted one.

### Fork

`hil_hosted.py admit --firmware-only` takes the hosted build of a fork's pull request as data (agentrc's `hil` skill, Fork pull requests): every program on the rig is this checkout's. `hil_test.py run --firmware-only` then takes that record for the battery; `install` and `restore` never do: recover a board from a build of this repository. A battery leaves the fork's TinyUF2 and blinky on the board, so `hil_ci.py` refuses a fork's build for the boards its `KEPT_BOOTLOADER` names, those whose other users boot through the TinyUF2 they find and never rewrite it: metro_m4_express, which Adafruit_TinyUSB_Arduino, ArduinoCore-samd and tinyusb flash from 0x4000 up. Commissioning a board of that kind adds it there. The admission's checks and what stays on disk: harness.md, Fork, when a fork's build is refused.

## Execution

```bash
python3 .claude/skills/hil-contract/scripts/hil_test.py run -b <board> --build-record cmake-build/hil/<board>.build.json <roster>
```

Run it in the background; one board takes about 2 minutes, and the run is complete when it exits: its last stdout line is the report JSON (Results). With several boards, one battery per board, one after another.

The battery's steps on one board, all under one lock. The roster's probe serial selects the board (each probe is wired to one target), so no step identifies the chip:
1. **install:** agentrc's flash provider (`hil` Flashers, `flash_jlink`) runs JLinkExe on the record's HEX with the script the record's `tinyuf2-jlink` target runs, `halt`, `loadfile <hex>`, `r`, `go`, `exit` (a test keeps the two equal), from a command file in the run dir, under the build dir's lock once the files it reads hash as recorded. The install is never retried. The board is touched from JLinkExe's start; only attempts that all end before any target connect leave it untouched, either at "Connecting to J-Link ...FAILED" or in the `libjlinkarm` crash at the probe connect (battery.md, Limits), and a timed-out one never does.
2. **dfu:** the UF2 drive with this board's serial is found. On the RT boards the install has left the app start erased on the bench (battery.md, Limits), so DFU comes up; if it never enumerates, as when a valid app boots (an install on stm32f303disco, stm32f411ve_discovery or stm32h563_nucleo keeps the app; per-board evidence: bench-history.md), the commissioned `retained-register` re-entry brings DFU up (its claim says so); any other DFU failure fails the step. `INFO_UF2.TXT` must name this build's version and board, and `CURRENT.UF2` must have its size. The double-tap register is then cleared and read back, once the bootloader runs.
3. **copy:** a generated app is copied to the drive.
4. **app-ran:** the probe shows the app counting in thread mode with VTOR at the app start; on a WCH board, the app counting with `sp` and `mtvec` as it set them, never an Arm register (battery.md, WCH).
5. **reenter:** the bootloader is re-entered by the commissioned path, and the drive's `CURRENT.UF2` reads the app back.
6. **cleanup** (reported as `cleanup`, not a step, state `blinky copied`, or `untouched` with nothing to do when no session reached the board): the record's TinyUF2 is installed again as in install, DFU is found, the record's `apps/blinky.uf2` (admitted with the record: one family, every block in the app region) is copied to the drive, and the DFU device must leave and stay away for a quiet period. A failure ends the run's lock all the same: the board is released and the failure logged in its cleanup log (Reservation, Recovery, exit 4).

These steps are every board's but an Espressif one's (below), through its own probe sessions. When a step fails, read the board's section of battery.md before diagnosing it.

A board's evidence is scoped as the report says. "app-ran" is execution after the bootloader handoff; on a J-Link board a run triggered by the upload alone is unverified (an Espressif board's app-ran observes the copied app itself over USB). "reenter" by `retained-register` is the forced-entry path, not a physical double tap.

On an Espressif board, each esptool connection is a child of the runner, and so is each USB control request (pyusb): the `hil` provider's `esptool_session.py` and `usb_dfu.py` beside `hil_lock.py` in the selected agentrc (Reservation), which admission requires before any board access:
1. **install:** a first connection takes the MD5s of every partition the battery never writes (nvs, ota_1, ffat on the 8 MB layout) as the run's snapshot, kept in the row's `snapshot` however the run ends; that session is the first to touch the board, which only a missing tty with the route's serial leaves untouched. The flash and its read-back follow: battery.md, Espressif, when this step fails.
2. **dfu:** as above; `INFO_UF2.TXT` reports the app partition (ota_0) as its flash, and no register is written.
3. **copy:** `apps/dfu_runtime` from the record, plus a block carrying a fresh nonce in ota_0's last 256 bytes, where the app reads it, renumbered under one `numBlocks`; the image itself is never patched.
4. **app-ran:** the app enumerates with its own VID:PID and the board's serial on the DFU's USB path, its DFU runtime interface string read from the device is `HIL <nonce>`, and TinyUF2 stays away for a quiet period.
5. **reenter** (`dfu-detach`): DFU_DETACH to the app is acknowledged, the app leaves, TinyUF2 comes back on the same path, and `CURRENT.UF2` reads back the image and the nonce block.
6. **recopy:** a copy with a fresh nonce boots the app again.
7. **cleanup:** as on a J-Link board, with the install as in step 1: the preserved regions' MD5s after the writes, and again after the blinky copy, must equal the run's snapshot (a recovery takes it from the failed report's `snapshot`; a manual `restore` takes its own first). A mismatch fails the cleanup (Recovery, exit 4).

`run`, `install` and `restore` refuse, exit 2 and before any hardware access, on a host where `mcopy` does not start confined (no `setpriv` with landlock, not x86-64); it never runs otherwise. The confinement: battery.md, mcopy confinement, when a host is refused.

`--fail-at <step>` exists only for acceptance: it fails that step to exercise cleanup.

### Update

`run --update-record <variant record>` runs the update battery in place of the app battery, on a commissioned J-Link board of a port whose `update-tinyuf2.uf2` is the bootloader BIN itself, which the TinyUF2 running from RAM writes in place (`UPDATE_PORTS`: mimxrt10xx, `ports/mimxrt10xx/CMakeLists.txt`). Elsewhere it is refused (exit 2) and self-update stays uncovered (Limits). Its variant record and steps: update.md, before running it.

### CI

The `HIL` workflow (`.github/workflows/hil.yml`) runs the battery on the ci.lan rig for every pull request from this repository; a fork's is only built there, and tested by `hil_comment.yml` (harness.md, Fork pull requests). Each row maps onto the Verdicts: the job exits 0 only when every selected board passed, 1 on a fail or not-run, 2 on a blocker. A battery that ended without a report or with a blocker, a failed cleanup among them (its lock ended with it all the same), leaves its `<board>.started` marker without a `.done`: that board is a blocker on every later run until recovery has run and the lead has removed the marker (Recovery), but for one case, a firmware-only run's settled cleanup failure (`hil_ci.py` `settled_cleanup_failure`): still a blocker, its failure logged, but with its `.done`, so the next run takes the board and its battery installs TinyUF2 first. The workflow is never cancelled by a newer push for the same reason. The refusal of any other stays: the busy check is a snapshot of the probe's users only (Reservation), so the marker is the only guard against a killed battery's leftover child that touches the board's USB devices, and it guards only runs that read the same state directory (CI's, or a remote run's `--ci-state-root`), never a manual command or another project's run; an unfinished attempt is never only reported. The jobs, artifacts, dispatch inputs and PR comment: harness.md, CI, to change or dispatch the workflow or when a job fails.

### Remote

From htpc, for ci.lan's roster boards:

```bash
python3 .claude/skills/hil-contract/scripts/hil_remote.py run -b <board> [-b <board> ...] [--run-id <id>] [--lock-wait <s>]
python3 .claude/skills/hil-contract/scripts/hil_remote.py wait <id> [--timeout <s>]
python3 .claude/skills/hil-contract/scripts/hil_remote.py collect <id>
```

`--lock-wait` defaults to 0 and is one budget for all of the attempt's batteries, counted from the first one's start (at most 3600 s); a recovery blocker is never waited for. `--fail-at` is acceptance only. `install`, `restore`, `clear-pending`, `--under-hold`, `--report`, `--try-reentry`, `--route`, `--build-record`, `--run-root`, `--ci-state-root`, `--done-marker` and `--started-marker` are refused before staging. No `HIL_*` variable is forwarded, the driver drops the rig's own `HIL_*` and `GIT_*` before the rebuild, `HIL_NO_BOARD_LOCK` set here refuses the run, and a caller's `GIT_*` (a hook's `GIT_DIR`) never reaches the identity check or the bundles.

`run` waits for the attempt's completion record and collects it; `wait` reconnects and does the same within `--timeout` (at most 570 s); `collect` fetches the attempt whatever its state. Neither launches it again, and the end of `run` or `wait` (a timeout, a kill, a dropped connection) ends nothing on the rig: the attempt runs to its completion record. A launch whose acknowledgement was lost is found by its records and waited for, never launched twice. What `run` stages, refuses and rebuilds: harness.md, Remote, when a run is refused or its driver fails.

## Reservation

`hil_test.py`'s `run`, `install` and `restore` refuse before any hardware access when no usable agentrc is selected or a script they load lacks what they call; the manual `hold`, `release` and `status` below run the helper directly, with no such check, from `<agentrc>`, the `root` that `python3 .claude/skills/hil-contract/scripts/agentrc.py check` prints (the installed agentrc's checkout, or a remote attempt's `src/.agentrc`). The lock is the board's `<lock>` (Hosts/rosters): `hold` and `release` take it and `status` (no board argument) shows it, while `hil_test.py -b` and the probe scripts take the board name. How agentrc is selected: harness.md, Bootstrap, when it is refused.
- **The battery locks itself,** as `hil_test.py run`, through the helper's `board_task`, which the helper's `release`
  refuses to kill; agentrc's `hil` Board locks and the `BoardTask` docstring own the verdict semantics, the lock's end,
  the signal limit at `__exit__` and the one-board-per-process rule (`run` takes one board and exits). Its verdict at
  its end, by case: harness.md, Lock verdicts, to change the runner. A lock that did not end as its verdict said
  (`ended_cleanly` false) makes the exit 4 whatever the verdict; the row's `lock` records the end (battery.md,
  Report fields). A past failure alone refuses nothing: `hil_lock.py status` shows a board's open failures and each run
  reports those it found on taking the board (`previousCleanupFailure`). Only an older tinyuf2 runner's cleanup
  holder still holds a flock past its run (Recovery, Legacy).
- **The busy check.** Taking the lock is no permission to touch the probe. Under the lock, before any hardware access,
  `board_task` runs `probe_busy`: agentrc's `hil_flash.probe_users` over the board's roster flasher (`flasher_of`: its
  name and probe serial, and an `openocd` probe's roster `vid_pid`), whose docstring says what it sees and misses.
  Users refuse the run (exit 2, `probeUsers`: each `{pid, cmd}`), the lock released with no failure logged and no
  `.started` marker touched; a check that cannot decide is not run (`detail` `probe check: ...`, exit 1). It is a
  snapshot, never proof that nothing uses the board (a DUT-side tool such as `mcopy` or a serial monitor is not seen),
  so CI's `.started`/`.done` markers stay the backstop for a killed battery's leftovers (Execution, CI).
- **A remote run takes no lock of its own** (Execution, Remote): each of its batteries is `hil_test.py run` on the rig and locks its board as above, then, holding it and before any hardware access, checks CI's state root (`--ci-state-root`; battery.md, Report fields). Attempts on different boards run side by side, one on a held board waits for `--lock-wait` (its last take may land just past it) or is not run, and an attempt id is used once. CI's markers stay CI's: a remote run never writes them.
- **The lock fails closed.** An unusable lock dir refuses the run (exit 2); it never runs unlocked. `HIL_NO_BOARD_LOCK=1` is the bypass (`hil` Board locks); the row's `lock` then says `bypassed: true` and `taken` false, the busy check still runs, a failed cleanup is logged all the same (`log_cleanup_failure`), though with no lock record one the cleanup log cannot take is recorded nowhere, and a restore resolves nothing.
- **Manual sessions** (hw-debugger, hw-validator):
  1. Take your own hold: `python3 <agentrc>/skills/hil/scripts/hil_lock.py hold <lock> --reason "<unique session reason>"`.
  2. Install a build record's TinyUF2, and restore the board when done:

     ```bash
     python3 .claude/skills/hil-contract/scripts/hil_test.py install -b <board> --build-record <record> --under-hold "<reason>" <roster>
     python3 .claude/skills/hil-contract/scripts/hil_test.py restore -b <board> --build-record <record> --under-hold "<reason>" <roster>
     ```

     `install` is the battery's install step from the record through the flash provider (Execution: a J-Link, ST-LINK or openocd board gets the record's HEX, an Espressif board the four IDF segments, over `--route openocd_esp` through its route), then waits for DFU; it takes the record the battery takes, admitted the same way, so it needs a clean build of HEAD. `--try-reentry <method>`, while the roster's `reentry` is unset, gives DFU's fallback (Execution, dfu) for commissioning; `restore` takes it too. `restore` is the cleanup (Execution, step 6), from a clean build record of HEAD. Each first takes the board's session mutex (`hil_lock.session_mutex`, `<lock>.session.mutex` in the lock dir), before checking your hold, so two commands under one hold never overlap, whatever tree or OS user runs them: a second is refused (exit 2) while the first runs. Both refuse unless the hold is provably yours: the record's reason, a live pid, a FLOCK on the lock file in that pid's own fds, and a failing probe of the flock. Both run the busy check (above) before any hardware access: users refuse (exit 2, `probeUsers`) and an undecided check runs nothing (exit 1, `probe check: ...`), your hold kept either way; and both refuse while a provider pending record of the board's USJs lists an operation not proven ended (Recovery, Cleanup pending) or a legacy pending mark lists an `openocd_esp` session still running (Recovery, Legacy). What either touched and failed, an unexpected error included, and any child that survived SIGKILL or session it left not ended, is appended to the board's cleanup log through the helper's `log_cleanup_failure`, which never ends your hold; a `restore` that passed marks restored each open failure its evidence resolves.
  3. Release with `python3 <agentrc>/skills/hil/scripts/hil_lock.py release <lock>` after a `restore` that exited 0 with no `survivors`. Otherwise the board is not cleaned up: keep the hold while you end the `survivors` or restore again; when neither can be done, see that the failure is logged (`failureLogged`, else `hil` Board locks' `log-failure`), release the hold and report the board as a blocker.

  Manual exits: 0 the operation succeeded (for `install`, DFU came up; for `restore`, DFU left after the blinky copy and stayed away); 1 it failed before writing; 2 refused before any hardware access; 4 a child survived SIGKILL or an `openocd_esp` session is not ended (cleanup pending), each in `survivors`, or an `install` or `restore` failed after it began writing, logged in the board's cleanup log (`failureLogged`; `logError` when it could not be): step 3 says what becomes of the hold. `buildLocksKept` names a build dir whose lock a keeper holds until the listed survivors end.

  On a refused hold, `python3 <agentrc>/skills/hil/scripts/hil_lock.py status` (no board argument; it prints every
  holder and each board's latest open cleanup failure) gives the holder to report. A `role: cleanup-holder` holder is an
  older tinyuf2 runner's (Recovery, Legacy); any other live `hil_test.py` holder is a battery run (`hil` Board locks:
  wait within the budget). A `stale` record (a task that ended without its cleanup) or an older helper's
  `takeover journal` refuses nothing: the next task takes the board and logs it. An
  `acquisition in progress or interrupted` line is neither a holder nor a blocker: a taker is writing its first record,
  or died doing so, and the board is free once that taker is gone.
- **Cleanup state** for a hw-validator or hw-debugger dispatch: `restore --under-hold` leaves the board on the record's TinyUF2 with `apps/blinky` copied through it, and its `cleanup.evidence` (DFU left after the copy and stayed away) is the observation that Cleanup records. Blinky running is not checked. Whoever uses the board next flashes it first; tinyusb's HIL does, on metro_m4_express only above the bootloader.
- **Lock-wait budget:** 2 min on htpc, 20 min on ci.lan, unless the dispatch names another. `run --lock-wait <s>` keeps trying a held board that long, plus one last take once its final pause ends, never an older runner's cleanup holder (a recovery blocker), and a SIGINT or SIGTERM ends the wait at once as a `locked` row; the CI job passes its own (harness.md, CI).

## Results

The last stdout line is JSON. The published copy and the fields not listed here (a board's row, an install's `operation`): battery.md, Report fields, when you need one. Its fields:
- `pass`, `caveat` and `exitCode` (the runner's exit), from which the Verdicts below follow from the file alone (an older runner's report may carry `heldInProcess`: that runner stayed the cleanup holder, so its exit is unknown and its row a blocker);
- `cleanup.state` is `blinky copied`, `untouched`, `unknown` (touched, not restored), or `pending`: a provider pending record of the board's USJs lists an operation not proven ended (Recovery, Cleanup pending), its receipt in `receipts` and in `survivors` (`{cmd, receipt, serial, evidence}`, from the provider's `pending_entries`, which includes what the record could not take and the provider holds in process; `cmd` the provider's `describe`; `receipt` an openocd session's receipt path, or its record when the provider could not write it, a run_tracked receipt of the security read's esptool child, or the provider's unreceipted entry; an unreadable record is an entry without `receipt`), and in the logged failure as `evidence` says: an openocd session's as `retained`, an esptool child's in `receipts` (rechecked), an unreceipted one or an unreadable record as `unrecheckable`; the board released and, when the flash had taken its build dir's lock and handed survivors off, that lock kept by a keeper (`buildLocksKept`); one reached before the flash (the security read, or what admission or the cleanup found pending) holds no build lock;
- `error` on a refusal or an operation failure.

| Exit | Meaning |
|---|---|
| 0 | every board passed and was cleaned up |
| 1 | a board failed or did not run; it was cleaned up or never touched, unless no JSON was printed (a cleanup that raised, harness.md, Lock verdicts) |
| 2 | refused before any hardware access (usage, roster, source, build record, lock helper, lock dir) |
| 4 | cleanup failed or is pending, or the lock did not end as its verdict said (Reservation); the board released (`lock.released`, unless its flock did not close or under `HIL_NO_BOARD_LOCK`) and the failure logged in its cleanup log (`lock.failureLogged`), or `lock.describe` says why not. From `install` or `restore`: a child that survived SIGKILL or an `openocd_esp` session not ended, or the operation failed after it began writing, logged as a failure; your hold as in Reservation, Manual sessions |

A delegated run (`hil-operator`) returns `{pass, results, caveat, wedged}` and, beside them, `reportPaths`:
- `reportPaths` maps each board to its JSON's `reportPath` (`null` with `reportError` when it was not published), which a recovery dispatch needs.
- Across several boards (Execution: one battery per board), `results` holds every board's row, `pass` is true only when every run's is, and `caveat` joins the runs' non-empty caveats.
- A launched run that ended without printing its JSON (killed, crashed) may have programmed the board and left it running a candidate. The operator writes `pass: false`, `caveat: "run ended without a report; board state unknown"` and one row per board, exactly `{board, ran: null, pass: false, locked: false, detail}`, with `detail` naming the exit status, the output tail and `python3 <agentrc>/skills/hil/scripts/hil_lock.py status` at that moment.
- A cleanup that raised (harness.md, Lock verdicts) logs its failure `unrecheckable` or, when the cleanup log cannot be
  appended, keeps it in the board's lock record (`cleanupOwed`) for the next take to log as `found-left`. Its row is
  still the one above (`ran: null`, a blocker), and the board gets Recovery's `restore --under-hold` whatever `status`
  shows.
- The operator runs the battery once and returns. It never waits on a lock and never retries: a `locked` row comes back as is, and its caller retries under `hil`'s Caller rules, marking a flaky pass `flaky: true`.
- A recovery dispatch runs Recovery's `restore --under-hold` under its own hold, with `--report` when the failed run printed one, in the foreground and returns `{pass, results, caveat: "", wedged, exit, error, survivors}`: that JSON's `results`, `error` (`null` when absent) and `survivors` (`[]` when absent), and the exit status. Any exit but 0 is a blocker for the caller. A probe that cannot connect is `needs-user` (the board's recovery note, Recovery).

### Remote results

Evidence collected before the attempt is done is `incomplete`, never a pass, and never replaces a complete collection. `hil_remote.py` prints one JSON line; its fields and the attempt's files: harness.md, Remote results, before reporting a result, exit 0 included.

| Exit | Meaning |
|---|---|
| 0 | every board passed and came home whole |
| 1 | a board failed or was not run, a refused admission included |
| 2 | a blocker: failed cleanup, a run without a report, a recovery blocker (an older runner's cleanup holder), a process on the board's probe or a legacy session still running, an unfinished CI attempt |
| 3 | still running at `--timeout`; wait or collect again |
| 4 | the attempt ended without its completion record (`dead`), or was never launched |
| 5 | inconclusive: the rig unreachable or its evidence incomplete, a transport failure after the launch included |
| 6 | incomplete copy-back |
| 7 | refused: here before staging (a record that did not build here included), or on the rig before any admission (`refused`); `error:` on stderr says why |

### Verdicts

Each board's row maps onto the `hil` verdicts, except a commissioning run's (`commissioning: true`, from `--try-reentry`), which is never validation.
- `pass`: `ran`, `pass` and `cleanup.pass` all true;
- `fail`: `ran` and not `pass`, with a failing step, `cleanup.state` other than `untouched`, and that step's `detail`;
- `not-run`: `ran` false (`locked`, a refusal, or a probe check that could not decide: not exactly one tty with the route's serial, a process it could not read), or a failing step with `cleanup.state` `untouched`, with its `detail`. Nothing was written, so the failure is the rig's: no probe with that serial on this machine, or one unplugged or dead;
- a blocker, never a `fail` row: exit 4, `ran: null` (no report), a `recoveryBlocker` row, a `probeUsers` or `pendingSessions` row, and an abort, which is `ran` and not `pass` with no failing step (an interruption or an unexpected error, named in the board's `detail`).

An open cleanup failure a run found (`previousCleanupFailure`) is reported beside its verdict and never changes it.

`testedHead` is the build record's `input.head`. `regression` is `unknown` unless the battery also ran on the merge base.

## Recovery

A lock ends with its run (Reservation): recovery never releases or takes over a holder. It restores the board under a
hold of its own, and a restore that passes resolves the failures the board's cleanup log keeps open.

- A board whose run ended without a report gets a manual `restore --under-hold` (the recovery dispatch below, as for
  exit 4) before its next run, and only once no such process is left on the host. The dead battery's record stays on
  the free flock until the next taker, the dispatch's own hold included, logs it as a `found-left` failure. Killing the
  runner frees its lock but not its children: the next run's busy check sees only a process on the probe, and a child
  on the board's USB devices is tied to nothing, so the check is host-wide: any other battery, J-Link or openocd
  session also keeps the blocker. Run this as a command of its own, since a shell line
  carrying the plain name would match itself; none is left when it prints nothing:

  `pgrep -ax JLinkExe; pgrep -ax openocd; pgrep -ax mcopy; pgrep -ax esptool; pgrep -af '[S]TM32_Programmer_CLI'; pgrep -af '[h]il_test\.py'; pgrep -af '[e]sptool_session\.py'; pgrep -af '[u]sb_dfu\.py'; pgrep -af '[-]port[0-9]+/disable'`

  The `hil_test.py` check also covers the runner's `fat-read`, `flush` and `uf2-write` subcommands, and the last pattern a `usbPower` cycle's children. While a process is left, or this cannot be established, the blocker stays.

Exit 4, a failed cleanup:

- The run's lock ended with it (`end_failed`): the board is released, and its cleanup log holds a `failed` event with
  the run's record, `detail`, its children that survived SIGKILL as `unrecheckable` `receipts` (by command and pid:
  nothing can recheck them, so no later restore resolves that failure, which stays open for the lead or the human) and
  the `openocd_esp` sessions it `retained`; `lock.failureLogged` is false when the append failed, and `lock.describe`
  says why, or what other part of the lock's end failed.
  `hil_lock.py status` shows it, and the next run on the board, of any project, reports it (Results) without being
  refused by it alone. A CI battery's failed cleanup also leaves its marker, a firmware-only run's settled one excepted
  (Execution, CI).
- `cleanup.survivors` lists children that outlived SIGKILL (a J-Link, mtools or FAT read stuck on the device, or a
  write of a hub port's `disable`), each by pid and start time, and what the board's USJ pending records list not proven
  ended (cleanup pending), with its receipt. A recovery `restore` refuses no survivor by itself but a hub port's write
  child (next item): its busy check sees one on the probe, and the host-wide check above the rest. A session's receipt
  is reread on every check, never remembered.
- While DFU is awaited, a `usbPower` board's hub port found disabled is powered on, whoever disabled it: a cycle whose
  write child outlived SIGKILL may have left it so (commissioning.md, Roster entry). While a process of any run whose
  arguments name the port's `disable` is alive, the port is neither powered on nor cycled: the wait fails naming the
  pid, and the board stays a blocker until that process is gone.
- Cleanup pending: the runner never signals an openocd-esp32 server (a killed one can leave the chip in its Breakpoint boot loop), so a pending receipt is the lead's to resolve, never the recovery dispatch's. The dispatch reports the receipt and stops. To stop a manual `install` or `restore`, signal the `hil_test.py` process alone, SIGTERM or SIGINT, which unwinds once what it started is listed and keeps the hold; never a process group of its children: openocd and the security read's supervisor run in their own sessions. The lead runs `python3 <agentrc>/skills/hil/scripts/hil_openocd_esp.py end --receipt <receipt> [--timeout S]`; what it ends, refuses or leaves open is `hil` Flashers'. Never SIGTERM or SIGKILL the server. Exit 0 (`ended` or `alreadyEnded`) leaves the receipt closed with cleanup `done`, which discharges it from `survivors`, the keeper and the pending record; then the recovery `restore` below runs, with the route's `--route`, and resolves the logged failure, or, after a manual `install`, `restore --under-hold` and `hil_lock.py release` (Reservation, Manual sessions). Any exit but 0 leaves the receipt and the failure open, and the board a blocker. A receipt whose init failed or that `end` cannot prove, one closed without the reviewed end, one whose process is gone without closing it, a session whose receipt the provider could not write (listed by its record, with no path in `survivors`, in place of its path), a receipt path listed by a runner killed before it was written (`unreadable` for good), an unrecheckable state dir, an `unreceipted` entry and an unreadable record need a separately reviewed recovery, the lead's or the human's to decide; none is defined here. Use `clear-pending` rather than the provider's command, which proves no hold. Removing a record never marks a cleanup-log failure restored. The record, its entries' states and the `pending` and `clear-pending` commands: recovery.md, Cleanup pending, for the lead before ending a receipt or clearing a record.
- An open failure may stand for a stuck J-Link or mtools process; tinyusb's reflash does not make
  the board safe, so report the board until a restore resolves it.
- Recovery is a separate `hil-operator` dispatch under `hil`'s Board locks scope, carrying the board, the failed run's
  `reportPath` and a record. After process, probe and host readiness are established, it takes its own hold
  (Reservation, Manual sessions), runs

    `python3 .claude/skills/hil-contract/scripts/hil_test.py restore -b <board> --build-record <record> --under-hold "<recovery reason>" [--report <reportPath>] <roster>`

  and releases its hold as Reservation, Manual sessions says. `<record>` is the failed report's
  `firmware.buildRecord`, or a record rebuilt on the clean HEAD when it no longer verifies (on ci.lan, built off the rig
  and admitted there: Build, Hosted). `--report` is read through the report core before any probe: a report without
  `_hil` (an earlier runner's) is read as it is, one that is missing or corrupt or carries an unknown `_hil` or body
  version is refused (exit 2), and its rows of this board must hold exactly one whose cleanup failed or whose lock did
  not end cleanly (`lock.endedCleanly` false: exit 4 either way). On an Espressif
  board the restore checks the preserved regions against that row's snapshot, refused for a touched run without one or
  one whose regions differ from the checkout's; a row whose `flashStarted` is false (no flash write started: a security
  read or snapshot session that failed or was left pending) needs none, and the restore takes a fresh one once its
  admission finds nothing pending, the failed run having started no write; without `--report` (a run that printed
  none) it takes a fresh snapshot,
  so the preserved regions are proven unchanged only across the recovery itself, never across the failed run, and the
  dispatch reports that limit with the board. A restore that passed marks restored each open failure whose own evidence
  resolves; a refusal (exit 2) or a failed restore (exit 4, its failure logged) leaves them open: end the hold as
  Reservation, Manual sessions says and report the blocker, and missing recovery evidence stays a blocker for the lead or the human. A candidate whose drive
  cannot take the blinky copy fails the restore; the board stays a blocker until a record that can restore it is given.
  A second `install` or `restore` under the hold while one runs is refused (exit 2, its session mutex).
- A CI battery runs as `ghrunner-tinyuf2`: the ssh user's busy check reads its command lines but not its descriptors,
  so a probe tool of that user refuses or leaves the check undecided (Reservation); a recovery that must read them runs
  as that user (`sudo -u ghrunner-tinyuf2 ...`) or as root. A USJ pending record, or a security read's state dir,
  that one of the two users left refuses the other's runs on the board even once every entry has ended, until its
  owner clears it (Cleanup pending): `clear-pending -b <board> test/hil/ci.json` (or `--after-reviewed-recovery`) as
  the ssh user for the ssh user's, never as `ghrunner-tinyuf2`, and as `sudo -u ghrunner-tinyuf2 ...` or root for a
  CI job's.
- A CI battery's `.started` marker (Execution, CI) outlives the restore and still blocks the board. The lead removes it,
  never the operator, and only after a restore that exited 0 with no `survivors`, on ci.lan as its owner:
  `sudo -u ghrunner-tinyuf2 rm /opt/actions-runner/tinyuf2/_work/tinyuf2/hil-state/<run>/<board>.started`, `<run>` the
  battery's `<run id>-<attempt>`, which a later run's `unfinishedAttempts` names. Remove no other marker.
- A remote attempt's board (Execution, Remote) is recovered by the same dispatch, run on ci.lan from the attempt, never
  through `hil_remote.py`: in the outcome's `remote.checkout`, with `paths.buildRecord.remote` as `<record>`, a
  `paths.reports[].remote` as `<reportPath>` and `test/hil/ci.json` as `<roster>`. A later run never wipes an attempt;
  one is removed by hand only once its collection is complete and none of its boards is a blocker.
- If the probe cannot connect, recovery is the human's: recovery.md, Human fallback.

Legacy, from before task-scoped locks: an older tinyuf2 runner's holders, takeover journals, report fields and pending
marks: recovery.md, Legacy, before acting on one. The current helper's `hil_lock.py release --token` cannot release
them, since tinyuf2's old holder records carry no token; never run it, or kill the holder, by hand.

## Limits

Measurements and dated bench observations behind these limits, loader footprints included, live in `bench-history.md` beside this page.

- Covered: imxrt1064_evk, lpcxpresso55s69, stm32f407disco, stm32h743nucleo, max32666fthr, metro_m4_express and ch32v407_r0 on ci.lan, all but imxrt1064_evk, metro_m4_express and ch32v407_r0 commissioned on 2026-10-22, metro_m4_express on 2026-11-01 and ch32v407_r0 on 2026-11-12 (bench-history.md); max32666fthr was commissioned on its earlier openocd probe and is pending commissioning on its J-Link: `test/hil/ci.json` sets no `reentry` for it, so CI only builds it on a dispatch (harness.md, CI); espressif_esp32s31_func_core is pending commissioning on ci.lan the same way. Not covered: devices without flash limits in the runner (`FLASH_LIMITS`), non-Arm ports other than ch32v4x7 (the fixture is a Cortex-M image, or an RV32 one for ch32v4x7: ch32v20x is refused), stm32h7 boards other than an internal-flash app's (the H750 boards are refused: their app, in QSPI flash or AXI SRAM, starts outside internal flash), espressif chips other than the ESP32-S3, ESP32-P4 and ESP32-S31, self-update and an interrupted update outside the update battery (Execution, Update: J-Link boards of mimxrt10xx only; every other port's updater is a self_update app, ST-LINK and Espressif boards included, and ports kinetis_k32l2, stm32h7, stm32l4, ch32v20x and ch32v4x7 build none), malformed UF2 input, the physical double tap, and TinyUF2's write protection on the STM32 boards: a battery runs F303 unprotected after any option-byte reload until a power-on reset, leaves F411's and F407's protection set, and the H5 sets none today; on the H5 the runner never removes protection and an install that meets it fails.
- On ci.lan, imxrt1064_evk's probe (1-1.1) and its USB (1-1.2) share one hub, the farm's cabling, where commissioning.md asks for separate hubs: a device hung mid-write there could stall the probe connect too (bench-history.md, Shared hubs).
- On ci.lan, ch32v407_r0's probe (21-1.3) and its USB (21-1.1) share hub 21-1 with three other WCH-LinkEs, the farm's cabling, with the same exposure as imxrt1064_evk's above.
- The `usbPower` port cycle (commissioning.md, Roster entry) runs under the board's own lock, a limitation of `hil`'s rig-wide rule, not an exemption. On a ganged hub (5-1, 5-2) a port cycle removes no power while another port in the gang is powered, and can power the whole gang off when it is the last, so `usbPower` must not name a port there. Never cycle a rig hub port with `uhubctl` or a raw hub request: a cycle that met an enumeration in progress killed an xHCI controller. Another board's enumeration errors on the same hub can reset a neighbour mid-read, and `install`'s FAT read then times out (exit 4) (bench-history.md: stm32h563_nucleo). A device hung mid-write stalled a J-Link connect on the same hub.
- Espressif boards: the runner runs the `esptool` first on PATH, whatever its version: a console script whose absolute python shebang names the interpreter the runner also runs its esptool sessions under (the provider's `tool_python`), checked once per run, its version recorded in the install's evidence (`esptool`, `esptoolPath`) and the security reading's source. The batteries were benched with 5.3.1; the ESP32-S31 needs it, as 5.2.0 cannot reach its flash over the USJ. Install another version as a versioned venv, never over a host's own esptool, which other sessions and projects use: `python3 -m venv ~/tmp/esptool-5.3.1-venv && ~/tmp/esptool-5.3.1-venv/bin/pip install esptool==5.3.1 'bitstring<5'`, then run with `PATH=~/tmp/esptool-5.3.1-venv/bin:$PATH` (`bitstring<5`: 5.0.0 removed `BitStream`, which 5.3.1's espefuse imports). That puts the venv's `python3` first too, while the runner needs pyusb with libusb-1.0 for its own Python (`usb_dfu.py`): run it with the host's interpreter by path (`/usr/bin/python3 .claude/skills/hil-contract/scripts/hil_test.py ...`), or add pyusb to the venv.
- Remote runs (Execution, Remote): the dev PC builds every record, so it needs `cmake`, `ninja` and CI's compiler release for each board's port on PATH (another release's record is refused at the build, before staging), and docker with CI's ESP-IDF image for an Espressif board; the Windows client is pending; attempts are never pruned (each holds the bundles, the hosted builds, the rebuilt checkout and the admitted build dirs).
- Never use the erase targets on a rig board (`tinyuf2-erase-external-jlink` erases [FLASH_BASE, FLASH_BASE + 64 KiB), the bootloader with it), nor ESP-IDF's `combined-flash`, which has no port selection and writes nvs and both OTA slots blank.
- stm32f411ve and stm32f407vg: runner sessions connect as `Cortex-M4` because a `-device` connect as the chip resets it and drops DFU, and the install's verify session waits 1 s before its halt (`JLINK_CONNECT_UNLOCKS`).
- WCH boards: The probe attach does not reset a running core (bench: blinky's counter ran on across sessions). It does stop USB until the next reset, clearing HSEON and USBHS_PLLON (bench-history.md, ch32v407_r0), so no session opens while the battery needs the drive: the install clears the double-tap register before its read-back session, whose `reset run` brings DFU up on the app its chip erase left empty (no retained-register fallback), and `reenter` reads CURRENT.UF2 before the register.
- No reproducer for an instrumented build: the battery and `install` take only a clean build record. A claim that needs one is reported pending.
- A board's or family's own limits (J-Link crashes and flash reads, esptool, copy flush, double-tap retention): battery.md, Limits, before judging a run, a pass included, or reading a board's flash by hand.

Commissioning a board follows `commissioning.md` beside this page.
