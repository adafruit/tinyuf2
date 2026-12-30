#!/usr/bin/env python3
"""Tests of the HIL contract's runner. Stubs prove the plumbing only: every probe and USB path here is
unverified until a real run on the rig (commissioning.md)."""
import argparse
import contextlib
import ctypes
import errno
import fcntl
import importlib.util
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / '.claude' / 'skills' / 'hil-contract' / 'scripts' / 'hil_test.py'
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('hil_test', SCRIPT)
ht = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ht)
import test_board_facts  # noqa: E402   its hand-built artifacts
# the selected agentrc's report core and flash provider, loaded once as main() loads them (agentrc.py: the installed
# agentrc here, the pin in CI)
with contextlib.suppress(ht.Refused):
  ht.report_core()
  ht.provider()
  ht.openocd_esp()
  ht.usb_observe()
  ht.board_registry()
AGENTRC = ht.agentrc.helper().portable(ht.agentrc.identity())   # what a record of this checkout binds
BOARD = 'lpcxpresso55s69'
REAL_USB_ABSENT = ht.usb_absent
# a closed openocd_esp receipt's identity, which the provider's session_state requires well-formed (pid 1 never ends)
CLOSED = {'pid': 1, 'startTime': '1', 'closed': True}
RT = {'port': 'mimxrt10xx', 'name': 'imxrt1060_evk', 'lock': 'mimxrt1060_evk'}

HOLDER = '''
import fcntl, json, os, sys, time
fh = os.fdopen(os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o666), 'r+')
if sys.argv[3] == 'lock':
  fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
fh.truncate(0); fh.seek(0); json.dump({'pid': os.getpid(), 'reason': sys.argv[2]}, fh); fh.flush()
print('ready', flush=True)
time.sleep(60)
'''


def pinned_helper(test, lockdir):
  """agentrc's hil_lock.py, the helper the runner takes its locks through, with its locks under `lockdir`."""
  helper = ht.load_helper()
  helper.BOARD_LOCK_DIR = str(lockdir)
  return helper


MARK_HELPER = []


def stat_mode(path):
  return os.stat(path).st_mode & 0o777


def mark_helper(test, lockdir):
  """One agentrc hil_lock for every test's pending marks, its dir `lockdir` for this test."""
  if not MARK_HELPER:
    MARK_HELPER.append(pinned_helper(test, lockdir))
  p = mock.patch.object(MARK_HELPER[0], 'BOARD_LOCK_DIR', str(lockdir))
  p.start()
  test.addCleanup(p.stop)
  return MARK_HELPER[0]


def end_child(pid):
  """SIGKILL and reap `pid` only while it is still this process's unreaped child, so its number cannot have been
  reused; one already reaped, or not a child, is skipped. True when it was still running."""
  try:
    if os.waitpid(pid, os.WNOHANG)[0]:   # it had exited: now reaped
      return False
  except ChildProcessError:
    return False
  os.kill(pid, signal.SIGKILL)
  os.waitpid(pid, 0)
  return True


def reap_detached(test):
  """End every build-lock keeper the test forks, before its temp dirs go: a keeper over a pending session's receipt
  waits for ever once that receipt is deleted (unreadable keeps the lock, by design)."""
  forked, keep = [], ht.keep_build_lock

  def recorded(fn):
    def call(*a, **k):
      r = fn(*a, **k)
      if isinstance(r, dict) and not r.get('inProcess'):
        forked.append(r['pid'])
      return r
    return call
  test.addCleanup(lambda: [end_child(pid) for pid in forked])   # after the patches stop, before the temp dirs go
  p = mock.patch.object(ht, 'keep_build_lock', recorded(keep))
  p.start()
  test.addCleanup(p.stop)


def flock_free(lock_file):
  """No FLOCK on the lock file's inode in /proc/locks: a holder's fd goes before the kernel's deferred release."""
  st = os.stat(lock_file)
  dev = f'{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}'
  return not any(' FLOCK ' in l and l.split()[5] == dev for l in Path('/proc/locks').read_text().splitlines())


def own_runs():
  """This process's run dirs at the runner's default run root, named as main() names them."""
  return set((ht.cb.BUILD_DIR / 'hil').glob(f'run-*-{os.getpid()}'))


def setUpModule():
  """The module's default run root is a tmp dir, removed after tearDownModule has checked it: a test that omits
  --run-root never writes into the checkout's cmake-build/hil."""
  t = tempfile.TemporaryDirectory()
  unittest.addModuleCleanup(t.cleanup)
  p = mock.patch.object(ht.cb, 'BUILD_DIR', Path(t.name) / 'cmake-build')
  p.start()
  unittest.addModuleCleanup(p.stop)


def tearDownModule():
  """No `hil_test.py keep-build` child of this process outlives the suite, and no test wrote a run dir to the default
  run root."""
  leaked = sorted(str(d) for d in own_runs())
  mine = []
  for d in Path('/proc').iterdir():
    try:
      ppid = re.search(r'^PPid:\s*(\d+)', (d / 'status').read_text(), re.M)
      cmd = (d / 'cmdline').read_bytes().split(b'\0')
    except (OSError, ValueError):
      continue
    if ppid and int(ppid.group(1)) == os.getpid() and any(c.endswith(b'hil_test.py') for c in cmd) and \
       b'keep-build' in cmd:
      mine.append(int(d.name))
  left = [pid for pid in mine if end_child(pid)]
  if left:
    raise AssertionError(f'keep-build children {left} outlived the suite')
  if leaked:
    raise AssertionError(f'run dirs {leaked} were written to the default run root: give the test a --run-root under '
                         'its tmp dir or redirect cb.BUILD_DIR')


def roster(tmp, **over):
  t = {'reentry': 'retained-register'}
  t.update(over.pop('tinyuf2', {}))
  b = {'name': BOARD, 'uid': 'UID', 'flasher': {'name': 'jlink', 'uid': '1', 'args': '-device LPC55S69_M33_0'},
       'tinyuf2': t}
  b.update(over)
  cfg = tmp / 'local.json'
  cfg.write_text(json.dumps({'boards': [b]}))
  return cfg


def jlink_board(probe, device):
  """A hand-built J-Link board as load_board gives it, its resolved flasher the `entry`."""
  return {'probe': probe, 'device': device, 'if': 'SWD', 'speed': '4000',
          'entry': {'name': 'jlink', 'uid': probe, 'args': f'-device {device}'}}


# htpc's bench roster as last tracked (test/hil/local.json is host-local and untracked now)
BENCH = {
  "boards": [
    {
      "name": "imxrt1060_evk",
      "uid": "4629F865D2291713E000005002004200",
      "flasher": {"name": "jlink", "uid": "000726129165", "args": "-device MIMXRT1062xxx6A"},
      "tinyuf2": {"reentry": "retained-register"}
    },
    {
      "name": "metro_m7_1011",
      "uid": "7BE8715DD77116635100005002004200",
      "flasher": {"name": "jlink", "uid": "000801012283", "args": "-device MIMXRT1011DAE5A"},
      "tinyuf2": {"reentry": "retained-register"}
    },
    {
      "name": "espressif_esp32s3_devkitc_1",
      "uid": "7CDFA1E06FD0",
      "flasher": {"name": "esptool", "uid": "8ecc58dfb1cdeb1185e7b806e93fd3f1"},
      "tinyuf2": {"device": "esp32s3", "reentry": "dfu-detach"}
    },
    {
      "name": "espressif_p4_function_ev",
      "uid": "30EDA0E0C902",
      "flasher": {"name": "esptool", "uid": "1ec47e6369c3ee119baac50f9e1b1c54"},
      "tinyuf2": {"device": "esp32p4", "reentry": "dfu-detach",
                  "routes": [{"flasher": {"name": "openocd_esp", "uid": "30:ED:A0:E0:C9:02", "args": "-f board/esp32p4-builtin.cfg"}}]}
    },
    {
      "name": "stm32f303disco",
      "uid": "250039001657344232383020",
      "flasher": {"name": "jlink", "uid": "000771261572", "args": "-device stm32f303vc"},
      "tinyuf2": {"reentry": "retained-register", "usbPower": {"hub": "PA40004", "port": 3}}
    },
    {
      "name": "stm32f411ve_discovery",
      "uid": "3A002A001051363332383332",
      "flasher": {"name": "jlink", "uid": "000770880814", "args": "-device stm32f411ve"},
      "tinyuf2": {"reentry": "retained-register"}
    },
    {
      "name": "stm32h563_nucleo",
      "uid": "620041000751323237363130",
      "flasher": {"name": "stlink", "uid": "002300273232510239353236"},
      "tinyuf2": {"device": "stm32h563zi", "reentry": "retained-register"}
    },
    {
      "name": "espressif_esp32s31_func_core",
      "uid": "30EDA0F40A94",
      "probe": "30:ED:A0:F4:0A:94",
      "tinyuf2": {"device": "esp32s31", "reentry": "dfu-detach"}
    }
  ]
}


def bench_roster(tmp):
  cfg = tmp / 'bench.json'
  cfg.write_text(json.dumps(BENCH))
  return cfg


# board_facts.read of each board's check_build HIL record, equal to the former source parser's on 2026-10-22
LPC_FACTS = {'flashBase': 0, 'binBase': 0, 'appStart': 0x10000, 'flashSize': 0x98000, 'vid': 0x1fc9, 'pid': 0x0094,
             'boardId': 'LPC55S69-Xpresso-revA', 'family': 0x2abc77ec, 'vectors': 76, 'ram': 0x20000000,
             'dblTapDelayMs': 500, 'dblTapReg': 0x4002C05C, 'dblTapMagic': 0xF01669EF, 'flashCache': 0x200}
H563_FACTS = {'flashBase': 0x08000000, 'binBase': 0x08000000, 'appStart': 0x08008000, 'flashSize': 0x200000,
              'vid': 0x239a, 'pid': 0x0163, 'boardId': 'STM32H563-Nucleo', 'family': 0x4e8f1c5d, 'vectors': 147,
              'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x2009FFFC, 'dblTapMagic': 0xF01669EF}
MAX_FACTS = {'flashBase': 0x10000000, 'binBase': 0x10000000, 'appStart': 0x10008000, 'flashSize': 0x100000,
             'vid': 0x0456, 'pid': 0xa010, 'boardId': 'MAX32666-FTHR', 'family': 0xf0c30d71, 'vectors': 111,
             'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x2008BFFC, 'dblTapMagic': 0xF01669EF}
H743_FACTS = {'flashBase': 0x08000000, 'binBase': 0x08000000, 'appStart': 0x08020000, 'flashSize': 0x200000,
              'vid': 0x239a, 'pid': 0x0097, 'boardId': 'STM32H743ZI-Nucleo', 'family': 0x6db66082, 'vectors': 166,
              'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x20010000, 'dblTapMagic': 0xF01669EF}
F407_FACTS = {'flashBase': 0x08000000, 'binBase': 0x08000000, 'appStart': 0x08010000, 'flashSize': 0x100000,
              'vid': 0x239a, 'pid': 0x0089, 'boardId': 'STM32F407-Discovery-revD', 'family': 0x57755a57, 'vectors': 98,
              'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x2000FFFC, 'dblTapMagic': 0xF01669EF}
F303_FACTS = {'flashBase': 0x08000000, 'binBase': 0x08000000, 'appStart': 0x08004000, 'flashSize': 0x40000,
              'vid': 0xcafe, 'pid': 0xffff, 'boardId': 'STM32F303-Discovery-MB1035D', 'family': 0x6b846188,
              'vectors': 98, 'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x20009FFC, 'dblTapMagic': 0xF01669EF}
F411_FACTS = {'flashBase': 0x08000000, 'binBase': 0x08000000, 'appStart': 0x08010000, 'flashSize': 0x80000,
              'vid': 0x239a, 'pid': 0x005d, 'boardId': 'STM32F411-Discovery-revA', 'family': 0x57755a57, 'vectors': 102,
              'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x2000FFFC, 'dblTapMagic': 0xF01669EF}
# SNVS->LPGPR[3] holds the double tap on every RT10xx board; _flash_cache, board_flash.c's sector, is 4 KiB
RT1060_FACTS = {'flashBase': 0x60000000, 'binBase': 0x60000000, 'appStart': 0x6000C000, 'flashSize': 0x800000,
                'vid': 0x239a, 'pid': 0x0083, 'boardId': 'MIMXRT1060-EVK-revA', 'family': 0x4fb2d5bd, 'vectors': 174,
                'ram': 0x20000000, 'dblTapDelayMs': 500, 'dblTapReg': 0x400D410C, 'dblTapMagic': 0xF01669EF,
                'flashCache': 0x1000}
RT1064_FACTS = dict(RT1060_FACTS, flashBase=0x70000000, binBase=0x70000000, appStart=0x7000C000, flashSize=0x400000,
                    boardId='MIMXRT1064-EVK-revA')
# the RT1011 boots its RAM image from the FCB, 0x400 into flash (IMXRT1010RM Table 9-8)
RT1011_FACTS = dict(RT1060_FACTS, binBase=0x60000400, pid=0x00e1, boardId='MIMXRT1011-Metro-revA', vectors=96)
# the CH32V4x7 EVT build: UF2 addresses from the app start, flash from the bootloader at 0 (board_facts.read)
WCH_FACTS = {'arch': 'riscv', 'flashBase': 0, 'uf2Base': 0x8000, 'binBase': 0, 'appStart': 0x8000, 'flashSize': 0x80000, 'vid': 0x239a,
             'pid': 0x0183, 'boardId': 'CH32V407-EVT-R0', 'family': 0x7b8c32a7, 'ram': 0x20000000,
             'dblTapDelayMs': 500, 'dblTapSize': 16, 'dblTapReg': 0x40006c28, 'dblTapMagic': 0xf016}
BOARD_FACTS = {'lpcxpresso55s69': LPC_FACTS, 'stm32h563_nucleo': H563_FACTS, 'max32666fthr': MAX_FACTS,
               'ch32v407_r0': WCH_FACTS,
               'stm32h743nucleo': H743_FACTS, 'stm32f407disco': F407_FACTS, 'stm32f303disco': F303_FACTS,
               'stm32f411ve_discovery': F411_FACTS, 'imxrt1060_evk': RT1060_FACTS, 'imxrt1064_evk': RT1064_FACTS,
               'metro_m7_1011': RT1011_FACTS}
real_record_facts = ht.record_facts


def board_facts(board):
  """A board's facts as the runner takes them: from its build (this table) or, on an Espressif board, the source."""
  return dict(BOARD_FACTS[board['name']]) if board['name'] in BOARD_FACTS else ht.esp_source_facts(board)


def free_reader(fifo):
  """EOF to a reader blocked on `fifo`, so its thread ends; ENXIO when none was left waiting."""
  with contextlib.suppress(OSError):
    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))


def usb_tree(test, devices):
  """A sysfs device tree and udev's records for usb_observe: {busport: (vid, pid, busnum, devnum, serial, udev serial)},
  a serial of None a FIFO, whose read blocks as a wedged device's does."""
  sysfs, udev, char = test.tmp / 'sys', test.tmp / 'udev', test.tmp / 'char'
  udev.mkdir()
  char.mkdir()
  for port, (vid, pid, bus, dev, serial, udev_serial) in devices.items():
    d = sysfs / port
    d.mkdir(parents=True)
    (char / f'189:{(int(bus) - 1) * 128 + int(dev) - 1}').symlink_to(d)
    for name, value in (('idVendor', vid), ('idProduct', pid), ('busnum', bus), ('devnum', dev)):
      (d / name).write_text(f'{value}\n')
    if serial is None:
      os.mkfifo(d / 'serial')
      test.addCleanup(free_reader, d / 'serial')
    else:
      (d / 'serial').write_text(f'{serial}\n')
    if udev_serial:
      (udev / f'c189:{(int(bus) - 1) * 128 + int(dev) - 1}').write_text(f'E:ID_SERIAL_SHORT={udev_serial}\n')
  sysfs.mkdir(exist_ok=True)
  obs = ht.usb_observe()
  for p in (mock.patch.object(obs, 'SYS_USB_DEVICES', str(sysfs)), mock.patch.object(obs, 'UDEV_DATA', str(udev)),
            mock.patch.object(obs, 'SYS_DEV_CHAR', str(char))):
    p.start()
    test.addCleanup(p.stop)
  return sysfs


class Tmp(unittest.TestCase):
  def setUp(self):
    t = tempfile.TemporaryDirectory()
    self.addCleanup(t.cleanup)
    self.tmp = Path(t.name)
    reap_detached(self)
    self.mark_helper = mark_helper(self, self.tmp / 'marks')
    for p in (mock.patch.object(ht, 'record_facts', lambda record, board, workdir: board_facts(board)),
              mock.patch.object(ht, 'RUN_LEFT', {}),
              # absence as each test's fake usb_device reads it; UsbAbsence runs the real one at its call sites
              mock.patch.object(ht, 'usb_absent', lambda vid, pid, serial: ht.usb_device(vid, pid, serial) is None),
              mock.patch.object(ht, 'pending_mark', lambda helper, lock: self.mark_helper.PendingSessions(lock, ht.PENDING_KIND))):
      p.start()
      self.addCleanup(p.stop)

  def load(self, cfg, name=BOARD):
    """A roster entry with its layout applied, as main() admits it."""
    b = ht.load_board(cfg, name)
    ht.apply_layout(b, board_facts(b))
    return b


class Roster(Tmp):
  def test_a_valid_entry_loads_with_its_layout_from_the_source(self):
    b = self.load(roster(self.tmp))
    self.assertEqual((b['install'], b['app'], b['device'], b['if'], b['speed']),
                     ((0, 0x10000), (0x10000, 0x98000), 'LPC55S69_M33_0', 'SWD', '4000'))

  def test_refusals(self):
    cases = {
      'args': {'flasher': {'name': 'jlink', 'uid': '1', 'args': '-device LPC55S69_M33_0 -if SWD'}},
      'int uid': {'flasher': {'name': 'jlink', 'uid': 1, 'args': '-device LPC55S69_M33_0'}},
      'unknown device': {'flasher': {'name': 'jlink', 'uid': '1', 'args': '-device NRF52840_XXAA'}},
      'usbPower without a port': {'tinyuf2': {'usbPower': {'hub': 'PA40004'}}},
      'usbPower port out of range': {'tinyuf2': {'usbPower': {'hub': 'PA40004', 'port': 16}}},
      'usbPower port as text': {'tinyuf2': {'usbPower': {'hub': 'PA40004', 'port': '3'}}},
      'usbPower hub path': {'tinyuf2': {'usbPower': {'hub': '../x', 'port': 3}}},
      'not a TinyUF2 board': {'name': 'no_such_board'},
    }
    for what, over in cases.items():
      with self.subTest(what), self.assertRaises(ht.Refused):
        ht.load_board(roster(self.tmp, **over), over.get('name', BOARD))

  def test_a_bench_name_that_is_no_lock_name_is_refused(self):
    with self.assertRaisesRegex(ht.Refused, 'is not a board lock name'):
      ht.load_board(roster(self.tmp, name='../x'), '../x')

  def test_usb_power_is_for_jlink_boards_only(self):
    with self.assertRaisesRegex(ht.Refused, 'usbPower is for J-Link boards only'):
      ht.load_board(s3_roster(self.tmp, tinyuf2={'reentry': 'dfu-detach', 'usbPower': {'hub': 'PA40004', 'port': 3}}), S3)

  def test_tinyuf2_device_is_an_stlink_or_esptool_boards_device_and_no_other_boards(self):
    stlink = self.tmp / 'stlink.json'
    stlink.write_text(json.dumps({'boards': [{'name': 'stm32h563_nucleo', 'uid': 'U',
                                              'flasher': {'name': 'stlink', 'uid': '0023'}}]}))
    openocd = self.tmp / 'openocd.json'
    openocd.write_text(json.dumps({'boards': [dict(max_bench(), tinyuf2={'device': 'max32665'})]}))
    for what, cfg, name, err in (
        ('stlink without', stlink, 'stm32h563_nucleo', 'board needs tinyuf2.device'),
        ('esptool without', s3_roster(self.tmp, tinyuf2={'device': None}), S3, 'board needs tinyuf2.device'),
        ('jlink with', roster(self.tmp, tinyuf2={'device': 'LPC55S69_M33_0'}), BOARD, 'tinyuf2.device is for stlink'),
        ('openocd with', openocd, 'max32666fthr', 'tinyuf2.device is for stlink')):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, err):
        ht.load_board(cfg, name)

  def test_a_registered_board_naming_a_flasher_or_a_bench_board_on_a_registered_probe_is_refused(self):
    bench = {k: v for k, v in MAX_ENTRY.items() if k != 'probe'}
    for what, entry, err in (('registered', dict(MAX_ENTRY, flasher=MAX_JLINK), "come from agentrc's board registry"),
                             ('bench', dict(bench, uid='MAXBENCH', flasher=MAX_JLINK),
                              'probe 000063728732 is registered')):
      cfg = self.tmp / 'max.json'
      cfg.write_text(json.dumps({'boards': [entry]}))
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, err):
        ht.load_board(cfg, 'max32666fthr')

  def test_a_registered_board_locks_as_the_registrys_name(self):
    cfg = self.tmp / 'max.json'
    cfg.write_text(json.dumps({'boards': [dict(MAX_ENTRY, tinyuf2={'reentry': 'retained-register'})]}))
    self.assertEqual(ht.load_board(cfg, 'max32666fthr')['lock'], 'max32666fthr')

  def test_a_tinyuf2_lock_is_refused_as_retired(self):
    registered = self.tmp / 'max.json'
    registered.write_text(json.dumps({'boards': [dict(MAX_ENTRY, tinyuf2={'lock': 'max32666fthr'})]}))
    bench = roster(self.tmp, tinyuf2={'lock': 'mimxrt1060_evk'})
    for path, name in ((registered, 'max32666fthr'), (bench, BOARD)):
      with self.subTest(name), self.assertRaisesRegex(ht.Refused, f'{name}: tinyuf2.lock is retired'):
        ht.load_board(path, name)

  def test_the_rigs_max32666fthr_loads_the_registrys_jlink(self):
    cfg = self.tmp / 'max.json'
    cfg.write_text(json.dumps({'boards': [MAX_ENTRY]}))
    b = self.load(cfg, 'max32666fthr')
    self.assertEqual((b['kind'], b['flasher'], b['probe'], b['device'], b['lock'], b['entry']),
                     ('jlink', 'jlink', '000063728732', 'MAX32665', 'max32666fthr', MAX_JLINK))
    self.assertEqual((b['install'], b['app']), ((0x10000000, 0x10008000), (0x10008000, 0x10100000)))

  def test_every_ci_board_loads_with_its_registered_flasher(self):
    ci = ROOT / 'test' / 'hil' / 'ci.json'
    for e in json.loads(ci.read_text())['boards']:
      with self.subTest(e['name']):
        b = ht.load_board(ci, e['name'])
        fl = ht.board_registry().resolve(e)['flasher']
        self.assertEqual((b['entry'], b['flasher'], b['probe']), (fl, fl['name'], fl['uid']))
        self.assertEqual(b['lock'], ht.board_registry().registry()[e['probe']]['name'])
        # wch-riscv.cfg names no chip family, an ST-LINK's target cfg a family, not the chip
        if fl['name'] in ('stlink', 'esptool') or b['kind'] in ('wch', 'stlink-openocd'):
          self.assertEqual(b['device'], e['tinyuf2']['device'])
        else:
          self.assertNotIn('device', e.get('tinyuf2', {}))
          self.assertRegex(fl['args'], rf'(-device |target/){re.escape(b["device"])}\b')

  def test_no_usable_agentrc_is_refused_before_any_of_its_code_loads(self):
    with mock.patch.object(ht.agentrc, 'identity', side_effect=ImportError('no usable agentrc at /x (install agentrc)')), \
         mock.patch.object(ht.agentrc, '_hil_load') as load:
      with self.assertRaisesRegex(ht.Refused, r'^agentrc: no usable agentrc at /x \(install agentrc\)$'):
        ht.check_agentrc()
      with self.assertRaisesRegex(ht.Refused, 'no usable agentrc at /x'):
        ht.load_agentrc(ht.LOCK_HELPER, 'hil_lock', ())
    load.assert_not_called()

  def test_this_checkout_loads_its_agentrc_through_the_bootstrap(self):
    ht.check_agentrc()
    ident = ht.agentrc.identity()
    self.assertEqual(Path(ht.load_helper().__file__).resolve(), (Path(ident['root']) / ht.LOCK_HELPER).resolve())
    for rel in (ht.LOCK_HELPER, ht.FLASH_PROVIDER, ht.OPENOCD_ESP, ht.BOARD_REGISTRY, ht.USB_OBSERVE, ht.REPORT_CORE,
                ht.ESP_SESSION, ht.USB_DFU):
      self.assertIn(rel, ident['files'])

  def test_the_pinned_lock_helper_passes_the_contract(self):
    helper = pinned_helper(self, self.tmp / 'locks')
    self.assertEqual((helper.PROTECTED_REASONS, helper.CI_REASON), ({'hil_test.py', 'farm_check'}, 'hil_test.py'))
    self.assertTrue(all(issubclass(e, RuntimeError) for e in (helper.LockUnavailable, helper.BoardLocked,
                                                              helper.RecoveryBlocked, helper.BoardBusy,
                                                              helper.PendingRefused)))
    self.assertTrue(all(callable(getattr(helper, f)) for f in ht.LOCK_API))

  def test_a_lock_helper_off_the_contract_is_refused(self):
    # the pinned helper itself, each name the contract checks changed on it: one process loads one copy (hil_load)
    helper = ht.load_helper()
    other = type('LockUnavailable', (OSError,), {})
    for what, name, value in (('protected reasons without farm_check', 'PROTECTED_REASONS', {'hil_test.py'}),
                              ('protected reasons with another', 'PROTECTED_REASONS',
                               {'hil_test.py', 'farm_check', 'pool_check'}),
                              ('LockUnavailable not a RuntimeError', 'LockUnavailable', other),
                              ('LockUnavailable not a class', 'LockUnavailable', 1),
                              ('no RecoveryBlocked', 'RecoveryBlocked', None),
                              ('no BoardLocked', 'BoardLocked', None),
                              ('no BoardBusy', 'BoardBusy', None),
                              ('no board task', 'board_task', None),
                              ('no session mutex', 'session_mutex', None),
                              ('no SessionBusy', 'SessionBusy', None),
                              ('no resolve_restored', 'resolve_restored', None),
                              ('no pending-session record', 'PendingSessions', None),
                              ('PendingRefused not a RuntimeError', 'PendingRefused', other),
                              ('protected reasons not iterable', 'PROTECTED_REASONS', 1),
                              ('protected reasons unhashable', 'PROTECTED_REASONS', [['hil_test.py']])):
      with self.subTest(what), mock.patch.object(helper, name, value), \
           self.assertRaisesRegex(ht.Refused, 'recheck this contract'):
        ht.load_helper()
    # an agentrc older than the pin: its board_task takes no verdict collector, or has no finish() or report()
    task = helper.board_task

    class NoVerdict(task):
      def __init__(self, board, reason=helper.CI_REASON, *, busy, wait=0, allow_bypass=False, **record_fields):
        super().__init__(board, reason, busy=busy, wait=wait, allow_bypass=allow_bypass, **record_fields)
    older = {'no verdict collector': NoVerdict,
             'no finish': type('NoFinish', (task,), {'finish': None}),
             'no report': type('NoReport', (task,), {'report': None})}
    for what, value in older.items():
      with self.subTest(what), mock.patch.object(helper, 'board_task', value), \
           self.assertRaisesRegex(ht.Refused, 'older than test/hil/agentrc.json.*recheck this contract'):
        ht.load_helper()

  def test_a_bench_boards_lock_is_its_name_and_the_port_comes_from_it(self):
    b = ht.load_board(roster(self.tmp), BOARD)
    self.assertEqual((b['name'], b['lock'], b['port']), (BOARD, BOARD, 'lpc55'))

  def test_layout_refusals(self):
    b = ht.load_board(roster(self.tmp), BOARD)
    cases = {'app start at the flash base': {'appStart': 0},
             'app start past the flash end': {'appStart': 0x98000},
             'flash past the ceiling': {'flashSize': 0x9E000},
             'flash below the floor': {'flashBase': 0x100000000 - 0x98000 - 1}}
    for what, over in cases.items():
      with self.subTest(what), self.assertRaises(ht.Refused):
        ht.apply_layout(dict(b), dict(LPC_FACTS, **over))

  def test_the_bench_and_ci_rosters_are_well_formed_and_commissioned(self):
    b = self.load(bench_roster(self.tmp), 'imxrt1060_evk')
    self.assertEqual((b['lock'], b['reentry']), ('imxrt1060_evk', 'retained-register'))
    self.assertEqual(b['install'], (0x60000000, 0x6000C000))
    f3 = self.load(bench_roster(self.tmp), 'stm32f303disco')
    self.assertEqual((f3['reentry'], f3['usbPower'], f3['install'], f3['app']),
                     ('retained-register', {'hub': 'PA40004', 'port': 3}, (0x08000000, 0x08004000), (0x08004000, 0x08040000)))
    self.assertIsNone(b['usbPower'])
    f4 = self.load(bench_roster(self.tmp), 'stm32f411ve_discovery')
    self.assertEqual((f4['lock'], f4['reentry'], f4['usbPower'], f4['install'], f4['app']),
                     ('stm32f411ve_discovery', 'retained-register', None, (0x08000000, 0x08010000), (0x08010000, 0x08080000)))
    ci = self.load(ROOT / 'test' / 'hil' / 'ci.json', 'imxrt1064_evk')
    self.assertEqual((ci['lock'], ci['reentry'], ci['usbPower'], ci['install'], ci['app']),
                     ('mimxrt1064_evk', 'retained-register', None, (0x70000000, 0x7000C000), (0x7000C000, 0x70400000)))
    facts = board_facts(f4)
    for what, over in (('flash past the F411VE\'s 512 KiB', {'flashSize': 0x100000}),
                       ('flash below 0x08000000', {'flashBase': 0x07FF0000})):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'leaves the stm32f411ve flash'):
        ht.apply_layout(dict(f4), dict(facts, **over))


class PortPowerCase(Tmp):
  """A stuck port is cycled through its sysfs disable, in bounded children, only after STUCK s in "default" within
  one wait, at most once per GAP s, and never left off."""

  def setUp(self):
    super().setUp()
    self.sys = self.tmp / 'sys'
    for name, cls, serial in (('5-3', '09', 'PA40004'), ('5-3.3', '00', 'x'), ('5-1', '09', 'OTHER')):
      (self.sys / name).mkdir(parents=True)
      (self.sys / name / 'bDeviceClass').write_text(cls + '\n')
      (self.sys / name / 'serial').write_text(serial + '\n')
    self.port = self.sys / '5-3' / '5-3:1.0' / '5-3-port3'
    self.port.mkdir(parents=True)
    (self.port / 'disable').write_text('0\n')
    self.clock, self.writes, self.fail = [0.0], [], {}
    real_path = ht.Path

    def spawn(cmd, log, timeout, cwd=None, **k):
      self.assertEqual((cmd[:3], timeout), (['sh', '-c', ht.PortPower.SET], ht.PortPower.TIMEOUT))
      value = cmd[-1]
      self.writes.append((self.clock[0], value))
      outcome = self.fail.pop(len(self.writes), None)
      if isinstance(outcome, BaseException):
        raise outcome
      if outcome is None:
        cmd[-2].write_text(value + '\n')
        return 0, ''
      return outcome
    for p in (mock.patch.object(ht, 'Path', lambda *a: self.sys if a == ('/sys/bus/usb/devices',) else real_path(*a)),
              mock.patch.object(ht, 'spawn', spawn),
              mock.patch.object(ht.time, 'monotonic', lambda: self.clock[0]),
              mock.patch.object(ht.time, 'sleep', lambda t: self.clock.__setitem__(0, self.clock[0] + t))):
      p.start()
      self.addCleanup(p.stop)
    self.power = ht.PortPower({'hub': 'PA40004', 'port': 3}, self.tmp / 'hil.log')

  def poll_at(self, t, state):
    self.clock[0] = t
    (self.port / 'state').write_text(state + '\n')
    self.power.poll()

  def disable(self):
    return (self.port / 'disable').read_text().strip()

  def test_the_hub_is_found_by_its_serial_and_cycled_after_two_stuck_seconds(self):
    for t, state in ((0, 'default'), (1.9, 'default'), (2.0, 'configured'), (2.1, 'default'), (4.0, 'default')):
      self.poll_at(t, state)
    self.assertEqual(self.writes, [])   # the configured sample restarted the 2 s
    self.poll_at(4.2, 'default')
    self.assertEqual(self.writes, [(4.2, '1'), (5.2, '0')])   # VBUS off for 1 s
    for t in (7.3, 9.4, 15.1):   # stuck again, but within GAP of the last cycle
      self.poll_at(t, 'default')
    self.assertEqual(len(self.writes), 2)
    self.poll_at(15.3, 'default')
    self.assertEqual((len(self.writes), self.power.cycles, self.disable()), (4, ['5-3-port3', '5-3-port3'], '0'))

  def test_a_new_wait_forgets_the_stuck_time_it_did_not_observe(self):
    self.poll_at(0, 'default')
    self.power.start()
    self.poll_at(100, 'default')
    self.assertEqual(self.writes, [])
    self.poll_at(102, 'default')
    self.assertEqual(len(self.writes), 2)

  def test_power_is_restored_after_a_failure_or_an_interruption_past_the_off_write(self):
    for what, fail, exc in (('interrupted while off', {2: ht.Interrupted()}, ht.Interrupted),
                            ('the on write timed out', {2: ht.StepFail('sh timed out after 15s')}, ht.StepFail),
                            ('the on read-back failed', {2: (1, '')}, ht.StepFail)):
      with self.subTest(what):
        self.writes.clear()
        self.fail.update(fail)
        self.power = ht.PortPower({'hub': 'PA40004', 'port': 3}, self.tmp / 'hil.log')
        self.poll_at(100, 'default')
        with self.assertRaises(exc):
          self.poll_at(102, 'default')
        self.assertEqual([v for _, v in self.writes][-1], '0')
        self.assertEqual((self.disable(), self.power.cycles), ('0', []))
    self.assertIn('power-on restored', (self.tmp / 'hil.log').read_text())

  def test_no_restore_while_an_interrupted_cycle_child_survives(self):
    disable = self.port / 'disable'
    child = mock.Mock(args=['sh', '-c', ht.PortPower.SET, 'sh', str(disable), '1'])
    for survivors, restored in (([4242], 'not attempted: a cycle child survived'), ([], 'power-on restored')):
      with self.subTest(survivors=survivors), mock.patch.object(ht, 'CHILDREN', [child]), \
           mock.patch.object(ht, 'reap', lambda p, s=survivors: s) as _:
        self.writes.clear()
        self.fail[1] = ht.Interrupted()   # the off write's child is left behind, as spawn leaves it
        self.power = ht.PortPower({'hub': 'PA40004', 'port': 3}, self.tmp / 'hil.log')
        self.poll_at(200, 'default')
        with self.assertRaises(ht.Interrupted):
          self.poll_at(202, 'default')
        self.assertEqual([v for _, v in self.writes], ['1'] if survivors else ['1', '0'])
        self.assertIn(restored, (self.tmp / 'hil.log').read_text().splitlines()[-1])

  def test_no_config_does_nothing_and_a_failed_restore_or_a_missing_hub_fails(self):
    ht.PortPower(None, None).poll()
    self.fail.update({1: (0, ''), 2: (1, ''), 3: (1, '')})   # off, on fails, the restore fails too
    self.poll_at(0, 'default')
    with self.assertRaisesRegex(ht.StepFail, 'could not power-cycle') as e:
      self.poll_at(2.0, 'default')
    self.assertIs(e.exception.evidence['restored'], False)
    self.assertIn('power-on NOT restored', (self.tmp / 'hil.log').read_text())
    with self.assertRaisesRegex(ht.StepFail, '0 USB hubs with serial GONE'):
      ht.PortPower({'hub': 'GONE', 'port': 3}, None).poll()

def bootloader_bin(path, size=0x5824, board_id=b'LPC55S69-Xpresso-revA', version=b'0.35.0 - tinyusb (x)'):
  body = b'TinyUF2 Bootloader ' + version + b'\r\nModel: x\r\nBoard-ID: ' + board_id + b'\r\n'
  path.write_bytes(body + b'\xff' * (size - len(body)))
  return path


class Admission(Tmp):
  """Every span a bootloader install writes is checked before the lock is taken."""

  def setUp(self):
    super().setUp()
    self.board = self.load(roster(self.tmp))
    self.facts = board_facts(self.board)

  def test_a_good_candidate_passes(self):
    ht.check_bootloader_bin(bootloader_bin(self.tmp / 'c.bin'), self.board, self.facts, 'candidate')

  def test_a_candidate_too_big_for_the_install_range_is_refused(self):   # another board's: board_facts' Board-ID
    with self.assertRaises(ht.Refused):
      ht.check_bootloader_bin(bootloader_bin(self.tmp / 'a.bin', size=0x10001), self.board, self.facts, 'c')

def rt_roster(tmp):
  return roster(tmp, name='imxrt1060_evk', flasher={'name': 'jlink', 'uid': '2', 'args': '-device MIMXRT1062xxx6A'})


class Rt1060(Tmp):
  """The RT1060 entry: bench board imxrt1060_evk, locked by that name, flash from 0x60000000."""

  def setUp(self):
    super().setUp()
    self.board = self.load(rt_roster(self.tmp), 'imxrt1060_evk')
    self.facts = board_facts(self.board)

  def test_the_layout_comes_from_the_source_and_spans_check_against_the_flash_base(self):
    self.assertEqual((self.board['install'], self.board['app']), ((0x60000000, 0x6000C000), (0x6000C000, 0x60800000)))
    bl = bootloader_bin(self.tmp / 'c.bin', board_id=b'MIMXRT1060-EVK-revA')
    ht.check_bootloader_bin(bl, self.board, self.facts, 'c')
    with self.assertRaises(ht.Refused):   # bigger than the install span at its base
      ht.check_bootloader_bin(bootloader_bin(self.tmp / 'big.bin', size=0xC001, board_id=b'MIMXRT1060-EVK-revA'),
                              self.board, self.facts, 'c')

  def test_the_build_record_is_read_by_board_name_and_must_be_cmake(self):
    build = self.tmp / 'b'
    (build / '_bin').mkdir(parents=True)
    rows = {}
    for kind in ('hex', 'bin'):
      f = build / '_bin' / f'tinyuf2.{kind}'
      f.write_bytes(b'TinyUF2 Bootloader 1.0\r\n')
      rows[f'_bin/{f.name}'] = ht.sha256(f)
    for rel, data in (('tinyuf2.hex', b'hex'), ('tinyuf2.jlink', b'halt')):
      (build / rel).write_bytes(data)
      rows[rel] = ht.sha256(build / rel)
    (build / '_bin' / 'apps').mkdir()
    blinky = build / '_bin' / 'apps' / 'blinky.uf2'
    blinky.write_bytes(ht.pack_uf2([(0x6000C000, bytes(256)), (0x6000C100, bytes(256))], self.facts['family']))
    rows['_bin/apps/blinky.uf2'] = ht.sha256(blinky)
    now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}
    rec = self.tmp / 'rec.json'
    row = {'board': 'imxrt1060_evk', 'status': 'ok', 'backend': 'cmake', 'buildDir': str(build), 'sha256': rows,
           'flash': {'target': 'tinyuf2-jlink', 'flasher': {'name': 'jlink', 'uid': '2', 'device': 'MIMXRT1062xxx6A'},
                     'inputs': ['tinyuf2.jlink', 'tinyuf2.hex']}}
    rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [row]}))
    work = self.tmp / 'run'
    with mock.patch.object(ht.cb, 'identity', lambda ports: now):   # an absolute buildDir ignores cb.ROOT
      files, fw = ht.verify_record(rec, self.board, self.facts, work)
      self.assertEqual((files['bin'], fw['path'], fw['version']),
                       (work / 'record/_bin/tinyuf2.bin', str(build / '_bin/tinyuf2.bin'), '1.0'))
      self.assertEqual((files['hex'], files['flash']['root'], files['flash']['sha256']['tinyuf2.hex']),
                       (build / 'tinyuf2.hex', build, rows['tinyuf2.hex']))   # the HEX the target loads, not a copy
      self.assertNotIn('ninja', files['flash'])   # the install runs the provider's flash, never the target or a dry run
      for what, flash in (('another probe', dict(row['flash'], flasher={'name': 'jlink', 'uid': '9', 'device': 'MIMXRT1062xxx6A'})),
                          ('no binding', None)):
        with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'not bound to this roster flasher'):
          rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [dict(row, flash=flash)]}))
          ht.verify_record(rec, self.board, self.facts, work)
      rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [row]}))
      self.assertEqual((files['blinky'], files['blinkyBlocks']), (work / 'record/_bin/apps/blinky.uf2', 2))
      self.assertEqual([(a, p.read_bytes()) for a, p in files['blinkyImages']], [(0x6000C000, bytes(512))])
      good = blinky.read_bytes()
      for what, data in (('outside the app', ht.pack_uf2([(0x60000000, bytes(256))], self.facts['family'])),
                         ('another family', ht.pack_uf2([(0x6000C000, bytes(256))], 0x1234))):
        with self.subTest(what):
          blinky.write_bytes(data)
          rows['_bin/apps/blinky.uf2'] = ht.sha256(blinky)
          rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [dict(row, sha256=rows)]}))
          with self.assertRaisesRegex(ht.Refused, 'blinky.uf2: block 0'):
            ht.verify_record(rec, self.board, self.facts, work)
      blinky.write_bytes(good)
      rows['_bin/apps/blinky.uf2'] = ht.sha256(blinky)
      rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [dict(row, backend='idf')]}))
      with self.assertRaisesRegex(ht.Refused, rf'cmake builds only .*\(check_build.py --board {self.board["name"]} --shared'):
        ht.verify_record(rec, self.board, self.facts, work)
      rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [row]}))
      (build / '_bin' / 'tinyuf2.bin').unlink()
      with self.assertRaisesRegex(ht.Refused, 'tinyuf2.bin: missing'):
        ht.verify_record(rec, self.board, self.facts, work)
      self.assertEqual(files['bin'].read_bytes(), b'TinyUF2 Bootloader 1.0\r\n')   # verifybin's copy outlives a rebuild
    with mock.patch.object(ht.cb, 'identity', side_effect=ht.cb.Fail('git rev-parse HEAD failed')), \
         self.assertRaisesRegex(ht.Refused, 'cannot establish the checkout identity: git rev-parse'):
      ht.verify_record(rec, self.board, self.facts, work)

  def test_a_record_is_admitted_only_with_the_agentrc_this_run_loads(self):
    now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}
    row = {'board': self.board['name'], 'status': 'ok', 'backend': 'cmake', 'buildDir': 'cmake-build/x'}
    rec = self.tmp / 'rec.json'
    first = sorted(AGENTRC['sha256'])[0]
    cases = (('none', None, 'binds no agentrc identity'),
             ('a malformed one', 'x', 'binds no agentrc identity'),
             ('another commit', dict(AGENTRC, commit='0' * 40), 'was built with agentrc 000000000000, this run loads'),
             ('another file', dict(AGENTRC, sha256=dict(AGENTRC['sha256'], **{first: '0' * 64})), f'files differ: {first}'),
             ('this one', AGENTRC, None))
    with mock.patch.object(ht.cb, 'identity', lambda ports: now):
      for what, bound, refusal in cases:
        with self.subTest(what):
          rec.write_text(json.dumps({'pass': True, 'input': now, 'boards': [row],
                                     **({'agentrc': bound} if bound is not None else {})}))
          if refusal:
            with self.assertRaisesRegex(ht.Refused, rf'{re.escape(refusal)}.*: rebuild it with the agentrc this run '
                                                    rf'loads \(check_build.py --board {self.board["name"]} --shared'):
              ht.read_record_row(rec, self.board)
          else:
            self.assertEqual(ht.read_record_row(rec, self.board)[1], row)
      # agentrc's own dirty flag is provenance: a record binds its digests, never a dirtyInputs rejection
      with mock.patch.dict(ht.agentrc.identity(), dirty=not ht.agentrc.identity()['dirty']):
        self.assertEqual(ht.read_record_row(rec, self.board)[1], row)
      # a closure file changed since load: the bytes this run would execute are not the ones the record binds
      with mock.patch.object(ht.agentrc.helper(), 'drift', return_value=[first]), \
           self.assertRaisesRegex(ht.Refused, rf'agentrc {re.escape(first)} changed since this process loaded it'):
        ht.read_record_row(rec, self.board)
      with mock.patch.object(ht.agentrc, 'identity', side_effect=ImportError('no usable agentrc at /x')), \
           self.assertRaisesRegex(ht.Refused, 'agentrc: no usable agentrc at /x'):
        ht.read_record_row(rec, self.board)


class EndChild(unittest.TestCase):
  def test_only_a_still_unreaped_child_is_signalled(self):
    gone = subprocess.Popen(['sleep', '30'])
    gone.kill()
    gone.wait()   # reaped, as a test's own cleanup may already have done: its number may be reused
    with mock.patch.object(os, 'kill') as kill:
      self.assertEqual((end_child(gone.pid), end_child(1)), (False, False))   # reaped; not a child
    kill.assert_not_called()
    live = subprocess.Popen(['sleep', '30'])
    self.assertTrue(end_child(live.pid))
    live.returncode = -signal.SIGKILL   # reaped by end_child


MAX = {'port': 'maxim', 'name': 'max32666fthr', 'device': 'max32665'}


class EspSourceValues(unittest.TestCase):
  """The CMake and #define values the Espressif facts read from the source."""


  def test_a_cmake_value_is_one_plain_set(self):
    t = tempfile.TemporaryDirectory()
    self.addCleanup(t.cleanup)
    (Path(t.name) / 'x.cmake').write_text('  # set(SDK_DIR old)\nset(SDK_DIR ${TOP}/lib/sdk)\nset(ID 0x1)\nset(ID 0x2)\nset(V ${OTHER}/x)\n'
                                          'set(Q "a")\nset(F 0x1)\nSET (F 0x2)\nset(E)\n')
    with mock.patch.object(ht, 'ROOT', Path(t.name)):
      self.assertEqual(ht.cmake_var('x.cmake', 'SDK_DIR'), 'lib/sdk')
      for name in ('ID', 'V', 'Q', 'F', 'E', 'NONE'):
        with self.subTest(name), self.assertRaises(ht.Refused):
          ht.cmake_var('x.cmake', name)

  def test_only_a_literal_or_a_product_of_literals_is_read(self):
    self.assertEqual(ht.product('(8*1024*1024)', 'x'), 0x800000)
    self.assertEqual(ht.product('(0x98000U)', 'x'), 0x98000)
    for expr in ('(FLASH_BASE + 0xC000)', 'FLASH_BASE - 4', '(1 << 20)'):
      with self.subTest(expr), self.assertRaises(ht.Refused):
        ht.product(expr, 'x')

S3 = 'espressif_esp32s3_devkitc_1'
S3_PARTS = [('nvs', 1, 0x02, 0x9000, 0x5000), ('otadata', 1, 0x00, 0xe000, 0x2000), ('ota_0', 0, 0x10, 0x10000, 0x200000),
            ('ota_1', 0, 0x11, 0x210000, 0x200000), ('uf2', 0, 0x00, 0x410000, 0x40000), ('ffat', 1, 0x81, 0x450000, 0x3b0000)]


def s3_roster(tmp, **over):   # a bench board (unregistered uid): its own flasher, its chip tinyuf2.device
  b = {'name': S3, 'uid': '7CDFA1E06FD0', 'flasher': {'name': 'esptool', 'uid': 'cp2102n'},
       'tinyuf2': {'reentry': 'dfu-detach'}}
  b.update(over)
  b['tinyuf2'] = {'device': 'esp32s3', **b['tinyuf2']}
  cfg = tmp / 'esp.json'
  cfg.write_text(json.dumps({'boards': [b]}))
  return cfg


def partition_table(rows):
  body = b''.join(b'\xaa\x50' + struct.pack('<BBII', t, st, off, size) + label.encode().ljust(16, b'\0') +
                  struct.pack('<I', 0) for label, t, st, off, size in rows)
  return body + b'\xeb\xeb' + b'\xff' * 14 + ht.hashlib.md5(body).digest() + b'\xff' * 32


def idf_build(root, parts=S3_PARTS, flash_args=None, sdk=None, board=S3, device='esp32s3',
              board_id='ESP32S3-DevKitC-v1.1', family=0xc47e5767):
  """A synthetic IDF build of the S3 DevKitC (or another board) as the port's CMakeLists lays it out, and its
  record row."""
  (root / '_bin').mkdir(parents=True)
  files = {'_bin/bootloader.bin': b'\xe9' + b'\0' * 0x5000,
           '_bin/tinyuf2.bin': b'\xe9' + b'TinyUF2 Bootloader 1.0\r\nBoard-ID: ' + board_id.encode() + b'\r\n' + b'\0' * 0x100,
           '_bin/partition-table.bin': partition_table(parts), '_bin/ota_data_initial.bin': b'\xff' * 0x2000,
           '_bin/flash_args': flash_args or ('--flash-mode dio --flash-freq 80m --flash-size 8MB\n0x0 bootloader/bootloader.bin\n'
                                             '0x410000 tinyuf2.bin\n0x8000 partition_table/partition-table.bin\n'
                                             '0xe000 ota_data_initial.bin\n'),
           'sdkconfig': sdk or ('CONFIG_IDF_TARGET="esp32s3"\nCONFIG_ESPTOOLPY_FLASHMODE="dio"\nCONFIG_ESPTOOLPY_FLASHFREQ="80m"\n'
                                'CONFIG_ESPTOOLPY_FLASHSIZE="8MB"\nCONFIG_PARTITION_TABLE_CUSTOM_FILENAME="partitions-8MB.csv"\n'
                                'CONFIG_PARTITION_TABLE_OFFSET=0x8000\n'),
           '_bin/apps/dfu_runtime.uf2': ht.pack_uf2([(256 * i, bytes([i]) * 256) for i in range(3)], family),
           '_bin/apps/blinky.uf2': ht.pack_uf2([(256 * i, bytes([0xb0 + i]) * 256) for i in range(2)], family)}
  (root / '_bin' / 'apps').mkdir()
  for rel in ht.cb.FLASH['esptool'][1]:   # what the flash target reads, as the build leaves it
    files[rel] = files['_bin/' + Path(rel).name]
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
  for rel, data in files.items():
    (root / rel).write_bytes(data if isinstance(data, bytes) else data.encode())
  return {'board': board, 'status': 'ok', 'backend': 'idf', 'buildDir': str(root),
          'sha256': {rel: ht.sha256(root / rel) for rel in files},
          'flash': {'target': 'flash', 'flasher': {'name': 'esptool', 'uid': 'cp2102n', 'device': device},
                    'inputs': list(ht.cb.FLASH['esptool'][1])}}


class EspCase(Tmp):
  """An esptool roster entry (`roster` overrides to s3_roster, board `name`) with its IDF record checks."""
  name, roster = S3, {}

  def setUp(self):
    super().setUp()
    self.board = self.load(s3_roster(self.tmp, **self.roster), self.name)
    self.facts = board_facts(self.board)
    self.now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}

  def record(self, row, idf=None):
    rec = self.tmp / 'rec.json'
    rec.write_text(json.dumps({'pass': True, 'input': self.now, 'agentrc': AGENTRC, 'boards': [row],
                               'idf': idf or {'mode': 'docker', 'image': 'espressif/idf:v6.1'}}))
    return rec

  def verify(self, rec):
    with mock.patch.object(ht.cb, 'identity', lambda ports: self.now), \
         mock.patch.object(ht.cb, 'ci_idf_version', lambda: 'v6.1'):
      return ht.verify_record(rec, self.board, self.facts, self.tmp / 'run')


class Esp(EspCase):
  """The S3 DevKitC entry: esptool by the CP2102N's serial, facts from the IDF port's own files."""

  def test_the_children_are_the_selected_providers_and_admission_refuses_without_one(self):
    self.assertEqual({Path(p).parent for p in (ht.ESP_SESSION, ht.USB_DFU)}, {Path(ht.LOCK_HELPER).parent})
    self.assertTrue(Path(ht.agentrc.path_of(ht.ESP_SESSION)).is_file() and Path(ht.agentrc.path_of(ht.USB_DFU)).is_file())
    checked = []
    with mock.patch.object(ht, 'esptool_runtime', lambda: checked.append(1)):
      ht.check_flasher(self.board)
      for child in ('ESP_SESSION', 'USB_DFU'):
        gone = f'skills/hil/scripts/gone_{child}.py'
        with self.subTest(child), mock.patch.object(ht, child, gone), \
             self.assertRaisesRegex(ht.Refused, f"the `hil` provider's children: {gone} is not in the agentrc closure"):
          ht.check_flasher(self.board)
    self.assertEqual(checked, [1])   # refused before the flasher's own checks, let alone the board

  def test_the_facts_come_from_the_idf_port(self):
    f = self.facts
    self.assertEqual((f['flashSize'], f['partitionCsv'], f['partitions']), (0x800000, 'partitions-8MB.csv', S3_PARTS))
    self.assertEqual((f['vid'], f['pid'], f['boardId'], f['family'], f['detectionDelayMs']),
                     (0x303a, 0x7002, 'ESP32S3-DevKitC-v1.1', 0xc47e5767, 500))
    self.assertEqual(f['flashCache'], 0x10000)
    self.assertEqual((self.board['flasher'], self.board['probe'], self.board['device']), ('esptool', 'cp2102n', 'esp32s3'))

  def test_the_layout_names_what_an_install_writes_and_what_is_preserved(self):
    lay = self.board['regions']
    self.assertEqual(lay['install'], {'bootloader.bin': (0, 0x8000), 'partition-table.bin': (0x8000, 0x9000),
                                      'ota_data_initial.bin': (0xe000, 0x10000), 'tinyuf2.bin': (0x410000, 0x450000)})
    self.assertEqual(lay['app'], (0x10000, 0x210000))
    self.assertEqual(lay['preserved'], {'nvs': (0x9000, 0xe000), 'ota_1': (0x210000, 0x410000),
                                        'ffat': (0x450000, 0x800000)})

  def test_layout_refusals(self):
    cases = {'overlap': S3_PARTS[:1] + [('otadata', 1, 0x00, 0xd000, 0x2000)] + S3_PARTS[2:],
             'past the flash': S3_PARTS[:5] + [('ffat', 1, 0x81, 0x450000, 0x400000)],
             'no factory': S3_PARTS[:4] + S3_PARTS[5:],
             'over the partition table': [('nvs', 1, 0x02, 0x8800, 0x5000)] + S3_PARTS[1:]}
    for what, parts in cases.items():
      with self.subTest(what), self.assertRaises(ht.esp.Refused):
        ht.esp.layout(dict(self.facts, partitions=parts), 'esp32s3')

  def test_roster_refusals(self):
    cases = {'not espressif': {'name': 'imxrt1060_evk'},
             'unknown chip': {'tinyuf2': {'device': 'esp32s2', 'reentry': 'dfu-detach'}},
             'args': {'flasher': {'name': 'esptool', 'uid': 'x', 'args': '--chip esp32s3 -b 921600'}}}
    for what, over in cases.items():
      with self.subTest(what), self.assertRaises(ht.Refused):
        ht.load_board(s3_roster(self.tmp, **over), over.get('name', S3))

  def test_an_idf_record_gives_the_four_segments_at_their_regions(self):
    build = self.tmp / 'b'
    row = idf_build(build)
    files, fw = self.verify(self.record(row))
    self.assertEqual([(off, p.name) for off, p in files['segments']],
                     [(0, 'bootloader.bin'), (0x8000, 'partition-table.bin'), (0xe000, 'ota_data_initial.bin'),
                      (0x410000, 'tinyuf2.bin')])
    self.assertEqual((fw['version'], fw['path']), ('1.0', str(build / 'tinyuf2.bin')))
    shutil.rmtree(build)   # a rebuild once the flash target's lock is released: the read-back and cleanup read copies
    for p in [p for _, p in files['segments']] + [files['blinky']]:
      rel = str(p.relative_to(self.tmp / 'run' / 'record'))
      self.assertEqual(ht.sha256(p), row['sha256'][rel])

  def test_idf_record_refusals(self):
    fa = ('--flash-mode dio --flash-freq 80m --flash-size 8MB\n0x0 bootloader/bootloader.bin\n0x410000 tinyuf2.bin\n'
          '0x8000 partition_table/partition-table.bin\n')
    cases = {
      'a local IDF': ({}, {'mode': 'local', 'image': 'espressif/idf:v6.1'}, 'CI\'s espressif/idf:v6.1 only'),
      'another image': ({}, {'mode': 'docker', 'image': 'espressif/idf:v5.4'}, 'only'),
      'a cmake build': ({'backend': 'cmake'}, None, 'idf builds only'),
      'a segment moved': ({'flash_args': fa.replace('0x410000', '0x400000') + '0xe000 ota_data_initial.bin\n'}, None,
                          'tinyuf2.bin .* is not at the start of its region \\[0x410000,0x450000\\)'),
      'combined.bin flashed': ({'flash_args': fa + '0xe000 ota_data_initial.bin\n0x0 combined.bin\n'}, None, 'two segments'),
      'another file': ({'flash_args': fa + '0xd000 combined.bin\n'}, None, "'combined.bin' is not one of"),
      'an escaping path': ({'flash_args': fa.replace('0x0 bootloader/', '0x0 ../../x/') + '0xe000 ota_data_initial.bin\n'},
                           None, "'../../x/bootloader.bin' is not one of"),
      'a flat bootloader': ({'flash_args': fa.replace('0x0 bootloader/', '0x0 ') + '0xe000 ota_data_initial.bin\n'},
                            None, "'bootloader.bin' is not one of"),
      'a segment missing': ({'flash_args': fa}, None, 'not exactly'),
      'another flash size': ({'sdk': 'CONFIG_IDF_TARGET="esp32s3"\nCONFIG_ESPTOOLPY_FLASHSIZE="4MB"\n'}, None,
                             'differs from the candidate source'),
      'another partition table': ({'parts': S3_PARTS[:5] + [('ffat', 1, 0x81, 0x450000, 0x300000)]}, None,
                                  'partition-table.bin'),
    }
    for i, (what, (over, idf, err)) in enumerate(cases.items()):
      with self.subTest(what):
        build = {k: v for k, v in over.items() if k in ('flash_args', 'sdk', 'parts')}
        if 'parts' in build:
          build['parts'] = build['parts']
        row = idf_build(self.tmp / f'b{i}', **build)
        row.update({k: v for k, v in over.items() if k == 'backend'})
        with self.assertRaisesRegex(ht.Refused, err):
          self.verify(self.record(row, idf))

  def test_a_bound_file_that_changed_is_refused(self):
    row = idf_build(self.tmp / 'b')
    (self.tmp / 'b' / 'sdkconfig').write_text('changed')
    with self.assertRaisesRegex(ht.Refused, 'sdkconfig: missing, unreadable or changed'):
      self.verify(self.record(row))
    row = idf_build(self.tmp / 'c')
    (self.tmp / 'c' / 'tinyuf2.bin').write_bytes(b'changed')   # read by the flash target, not a _bin copy
    with self.assertRaisesRegex(ht.Refused, 'tinyuf2.bin: missing, unreadable or changed'):
      self.verify(self.record(row))

  def test_a_record_not_bound_to_the_roster_flasher_is_refused(self):
    for what, flash in (('no binding', None),
                        ('another bridge', {'flasher': {'name': 'esptool', 'uid': 'other', 'device': 'esp32s3'}}),
                        ('another target', {'target': 'combined-flash'})):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'not bound to this roster flasher'):
        row = idf_build(Path(tempfile.mkdtemp(dir=self.tmp)) / 'b')
        row['flash'] = flash and dict(row['flash'], **flash)
        self.verify(self.record(row))

  def test_the_esptool_first_on_path_is_gated_once_with_the_interpreter_its_sessions_run_under(self):
    bindir, site = self.tmp / 'bin', self.tmp / 'site'
    (site / 'esptool').mkdir(parents=True)
    bindir.mkdir()
    py, script = bindir / 'python3', bindir / 'esptool'   # a venv's interpreter, here this one over a stand-in package
    py.write_text(f'#!/bin/sh\nPYTHONPATH={site} exec {sys.executable} "$@"\n')
    py.chmod(0o755)
    for what, package, head, path, err in (
        ('its version', "__version__ = '5.2.0'", f'#!{py}\nprint("esptool v5.2.0")\n', bindir, None),
        ('no esptool package', 'raise ImportError', f'#!{py}\n', bindir,
         f'{py}, the interpreter of {script}, imports no esptool package'),
        ('no python shebang', "__version__ = '5.2.0'", '#!/bin/sh\n', bindir, 'want an absolute python shebang'),
        ('not on PATH', "__version__ = '5.2.0'", f'#!{py}\n', self.tmp, 'esptool is not on PATH')):
      (site / 'esptool' / '__init__.py').write_text(package + '\n')
      script.write_text(head)
      script.chmod(0o755)
      ht.esptool_runtime.cache_clear()
      self.addCleanup(ht.esptool_runtime.cache_clear)
      with self.subTest(what), mock.patch.dict(os.environ, {'PATH': f'{path}:/usr/bin:/bin'}):
        if err:
          with self.assertRaisesRegex(ht.Refused, f'{re.escape(err)}.*esptool first on PATH'):
            ht.esptool_runtime()
        else:
          want = {'exe': str(script), 'python': str(py), 'version': '5.2.0',
                  'package': str(site / 'esptool' / '__init__.py')}
          self.assertEqual(ht.esptool_runtime(), want)
          script.unlink()
          self.assertEqual(ht.esptool_runtime(), want)   # checked once per process
    script.write_text(f'#!{py}\n')
    script.chmod(0o111)
    ht.esptool_runtime.cache_clear()
    if not os.access(script, os.R_OK):   # root reads it anyway
      with mock.patch.dict(os.environ, {'PATH': f'{bindir}:/usr/bin:/bin'}), \
           self.assertRaisesRegex(ht.Refused, 'Permission denied.*esptool first on PATH'):
        ht.esptool_runtime()


P4 = 'espressif_p4_function_ev'
P4_PARTS = S3_PARTS[:5] + [('ffat', 1, 0x81, 0x450000, 0xbb0000)]
P4_FLASH_ARGS = ('--flash-mode dio --flash-freq 80m --flash-size 16MB\n0x2000 bootloader/bootloader.bin\n'
                 '0x410000 tinyuf2.bin\n0x8000 partition_table/partition-table.bin\n0xe000 ota_data_initial.bin\n')
P4_SDK = ('CONFIG_IDF_TARGET="esp32p4"\nCONFIG_ESPTOOLPY_FLASHMODE="dio"\nCONFIG_ESPTOOLPY_FLASHFREQ="80m"\n'
          'CONFIG_ESPTOOLPY_FLASHSIZE="16MB"\nCONFIG_PARTITION_TABLE_CUSTOM_FILENAME="partitions-16MB.csv"\n'
          'CONFIG_PARTITION_TABLE_OFFSET=0x8000\n')


class EspP4(EspCase):
  """The P4 Function EV entry: its 2nd-stage bootloader sits at 0x2000, below the partition table."""
  name = P4
  roster = {'name': P4, 'uid': '30EDA0E0C902', 'tinyuf2': {'device': 'esp32p4', 'reentry': 'dfu-detach'}}

  def build(self, root, flash_args=P4_FLASH_ARGS):
    return idf_build(root, P4_PARTS, flash_args, P4_SDK, board=P4, device='esp32p4', board_id='ESP32P4-FunctionEV-v1.4',
                     family=0x3d308e94)

  def test_the_facts_come_from_the_idf_port(self):
    f = self.facts
    self.assertEqual((f['flashSize'], f['partitionCsv'], f['partitions']), (0x1000000, 'partitions-16MB.csv', P4_PARTS))
    self.assertEqual((f['vid'], f['pid'], f['boardId'], f['family']),
                     (0x303a, 0x7012, 'ESP32P4-FunctionEV-v1.4', 0x3d308e94))
    self.assertEqual(self.board['device'], 'esp32p4')

  def test_the_layout_names_what_an_install_writes_and_what_is_preserved(self):
    lay = self.board['regions']
    self.assertEqual(lay['install'], {'bootloader.bin': (0x2000, 0x8000), 'partition-table.bin': (0x8000, 0x9000),
                                      'ota_data_initial.bin': (0xe000, 0x10000), 'tinyuf2.bin': (0x410000, 0x450000)})
    self.assertEqual(lay['preserved'], {'nvs': (0x9000, 0xe000), 'ota_1': (0x210000, 0x410000),
                                        'ffat': (0x450000, 0x1000000)})

  def test_an_idf_record_gives_the_four_segments_at_their_regions(self):
    files, _ = self.verify(self.record(self.build(self.tmp / 'b')))
    self.assertEqual([(off, p.name) for off, p in files['segments']],
                     [(0x2000, 'bootloader.bin'), (0x8000, 'partition-table.bin'), (0xe000, 'ota_data_initial.bin'),
                      (0x410000, 'tinyuf2.bin')])

  def test_a_bootloader_at_the_s3_offset_is_refused(self):
    row = self.build(self.tmp / 'b', P4_FLASH_ARGS.replace('0x2000 bootloader', '0x0 bootloader'))
    with self.assertRaisesRegex(ht.Refused, 'bootloader.bin .* is not at the start of its region \\[0x2000,0x8000\\)'):
      self.verify(self.record(row))


FAKE_ESP = textwrap.dedent('''
  import hashlib, json, os, sys, time
  args, ops = sys.argv[1:-1], json.load(open(sys.argv[-1]))
  if os.environ.get('FAKE_ESP_GATE'):   # waits, as a session still running, until the gate file exists
    open(os.environ['FAKE_ESP_GATE'] + '.waiting', 'w').close()
    while not os.path.exists(os.environ['FAKE_ESP_GATE']): time.sleep(0.01)
  img = os.environ['FAKE_ESP_FLASH']
  data = bytearray(open(img, 'rb').read())
  if os.environ.get('FAKE_ESP_FAIL'):
    print(json.dumps({'ok': False, 'error': os.environ['FAKE_ESP_FAIL'], 'results': []})); sys.exit(1)
  out = []
  for op in ops:
    k, r = op['op'], {'op': op['op']}
    if k == 'read': open(op['file'], 'wb').write(bytes(data[op['addr']:op['addr'] + op['size']]))
    elif k == 'md5': r['md5'] = hashlib.md5(bytes(data[op['addr']:op['addr'] + op['size']])).hexdigest()
    elif k == 'security': r.update(json.loads(os.environ.get('FAKE_ESP_SECURITY', json.dumps(
      {'flags': 0, 'flashCryptCnt': 0, 'rom': {'flashEncryption': 'off', 'secureBoot': 'off'},
       'efuse': {'flashEncryption': 'off', 'secureBoot': 'off'}}))))
    out.append(r)
  open(img, 'wb').write(data)
  with open(img + '.sessions', 'a') as f: f.write(json.dumps({'args': args, 'ops': [o['op'] for o in ops]}) + '\\n')
  print(json.dumps({'ok': True, 'esptool': '5.2.0', 'results': out}))
''')


class EspFake(Tmp):
  """A fake esptool session over an 8 MiB image: plumbing only, the rig is the evidence."""

  def setUp(self):
    super().setUp()
    self.board = self.load(s3_roster(self.tmp), S3)
    self.facts = board_facts(self.board)
    self.flash = self.tmp / 'flash.img'
    self.flash.write_bytes(bytes(range(256)) * (0x800000 // 256))
    fake = self.tmp / 'fake_esp.py'
    fake.write_text(FAKE_ESP)
    self.row = idf_build(self.tmp / 'b')
    self.segments = ht.esp.admit(self.tmp / 'b', self.board, self.facts, self.board['regions'])
    tty = self.tmp / 'ttyUSB0'
    tty.touch()
    real, path_of = ht.spawn, ht.agentrc.path_of
    self.targets = []
    self.runtime = runtime = {'exe': 'esptool', 'python': sys.executable, 'version': '5.3.1'}   # as main() checks it
    for p in (mock.patch.object(ht.agentrc, 'path_of', lambda rel: str(fake) if rel == ht.ESP_SESSION else path_of(rel)),
              mock.patch.object(ht, 'esp_port', lambda uid: str(tty)),
              mock.patch.object(ht, 'esptool_runtime', lambda: runtime),
              mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: self.esptool(cmd, k) if cmd[0] == 'esptool'
                                else real(cmd, *a, **k)),
              mock.patch.dict(os.environ, {'FAKE_ESP_FLASH': str(self.flash)})):
      p.start()
      self.addCleanup(p.stop)
    self.work = self.tmp / 'run'
    self.work.mkdir()

  def sessions(self):
    return [json.loads(l) for l in (self.tmp / 'flash.img.sessions').read_text().splitlines()]

  def esptool(self, cmd, k):
    self.targets.append(([str(c) for c in cmd], k.get('cwd'), k.get('env')))
    return self.target(cmd)

  def target(self, cmd):
    """The provider's `esptool write_flash`: every segment written, FAKE_ESP_CORRUPT corrupting the segment at that
    offset and FAKE_ESP_SPILL a preserved byte, and the transcript's shape from the bench, CSI codes and the underscore
    spellings' warnings included (esptool 5.2.0 logger.py, cli_util.py). Written uncompressed without the stub
    (--no-stub), or with FAKE_ESP_UNCOMPRESSED as a stub run that found compression would not shrink a segment (esptool
    5.3.1 cmds.py write_flash)."""
    plain = '--no-stub' in cmd or os.environ.get('FAKE_ESP_UNCOMPRESSED')
    img, out = bytearray(self.flash.read_bytes()), ("\x1b[0;33mWarning:\x1b[0m Deprecated: Command 'write_flash' is "
                                                    "deprecated. Use 'write-flash' instead.\n")
    for off, path in self.segments:
      blob = path.read_bytes()
      if os.environ.get('FAKE_ESP_CORRUPT') == hex(off):
        blob = blob[:-1] + bytes([blob[-1] ^ 0xff])
      img[off:off + len(blob)] = blob
      if os.environ.get('FAKE_ESP_SPILL') and off == 0:
        img[0x9000] ^= 0xff
      if plain and '--no-stub' not in cmd:
        out += (f'Note: Cannot compress \'{path.name}\' more than the original size, will flash uncompressed. '
                f'Compressed size {len(blob) + 9} bytes >= uncompressed {len(blob)} bytes.\n')
      out += (f'Writing at 0x{off:08x} [====] 100.0% \x1b[1A\x1b[2K\nWrote {len(blob)} bytes '
              f'{"" if plain else "(9 compressed) "}at 0x{off:08x} in 0.1 seconds (100.0 kbit/s).\nHash of data verified.\n')
    self.flash.write_bytes(img)
    return 0, out + '\nHard resetting via RTS pin...\n'

  def files(self):
    root = self.tmp / 'b'
    return {'segments': self.segments,
            'flash': {'root': root, 'binding': {'target': 'flash'},
                      'sha256': {rel: ht.sha256(root / rel) for rel in ht.cb.FLASH['esptool'][1]}}}


def assert_closure_change_leaves_board_untouched(case):
  """No esptool session ran: install fails the step untouched, and cleanup restores nothing."""
  before, files = case.flash.read_bytes(), case.files()
  with mock.patch.object(ht.agentrc, 'path_of', side_effect=ImportError('closure changed')):
    bat = ht.EspBattery(case.board, case.facts, case.work)
    with case.assertRaisesRegex(ht.StepFail, 'esptool_session.py unavailable: .*rerun .*closure changed'):
      bat.install(files)
    row = {'board': case.board['name'], 'firmware': {'version': 'v'}}
    code = ht.clean_up(row, 1, bat, files)
  case.assertEqual((bat.touched, code, row['cleanup']['state'], row['cleanup']['pass']), (False, 1, 'untouched', True))
  case.assertEqual(case.flash.read_bytes(), before)


class EspFlash(EspFake):
  """The esptool install."""

  def install(self):
    self.bat = ht.EspBattery(self.board, self.facts, self.work)
    return self.bat.install(self.files())

  def test_install_writes_the_segments_reads_them_back_and_keeps_the_preserved_regions(self):
    before = self.flash.read_bytes()
    ev = self.install()
    img = self.flash.read_bytes()
    for off, path in self.segments:
      self.assertEqual(img[off:off + path.stat().st_size], path.read_bytes())
    for lo, hi in self.board['regions']['preserved'].values():
      self.assertEqual(img[lo:hi], before[lo:hi])
    self.assertEqual(set(self.bat.preserved), {'nvs', 'ota_1', 'ffat'})
    snap, check = self.sessions()
    self.assertEqual((snap['ops'], snap['args'][-1]), (['md5'] * 3, 'no-reset'))
    self.assertEqual((check['ops'], check['args'][-1]), (['read'] * 4 + ['md5'] * 3, 'hard-reset'))
    self.assertIn('--chip', check['args'])
    # the runner's own esptool on the bridge's tty, from the build dir as flash_args names the segments; no container
    (argv, cwd, env), = self.targets
    root, tty = self.tmp / 'b', str(self.tmp / 'ttyUSB0')
    self.assertEqual(argv, ['esptool', '--chip', 'esp32s3', '-p', tty, '--before=default_reset', '--after=hard_reset',
                            'write_flash', *(root / 'flash_args').read_text().split()])
    self.assertEqual((cwd, env), (str(root), {'NO_COLOR': '1'}))
    self.assertEqual((ev['wrote'], ev['operation']), (['0x0', '0x8000', '0xe000', '0x410000'],
                                                     {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}))
    self.assertEqual((ev['esptool'], ev['esptoolPath']), (self.runtime['version'], 'esptool'))
    with mock.patch.object(ht, 'esptool_evidence', side_effect=ht.Interrupted('SIGTERM')), \
         self.assertRaises(ht.Interrupted) as cm:
      self.install()
    self.assertEqual(getattr(cm.exception, 'evidence', {}).get('operation'), ev['operation'])

  def test_flash_args_are_read_under_the_build_lock_from_bytes_that_hash_as_recorded(self):
    fa, files = self.tmp / 'b' / 'flash_args', self.files()
    good = fa.read_text()
    fa.write_text(good.replace('0x410000', '0x400000'))   # a writer that finishes as the lock is taken
    take = ht.take_build_lock

    def taken(root):
      fa.write_text(good)
      return take(root)
    with mock.patch.object(ht, 'take_build_lock', taken):
      ht.EspBattery(self.board, self.facts, self.work).install(files)
    self.assertEqual(self.targets[0][0][8:], good.split())

  def test_flash_args_changed_after_the_hash_check_are_not_flashed(self):
    fa = self.tmp / 'b' / 'flash_args'
    check = ht.Battery.check_inputs

    def changed(flash, when):
      check(flash, when)
      if when == 'before the flash':
        fa.write_text(fa.read_text().replace('0x410000', '0x400000'))
    with mock.patch.object(ht.Battery, 'check_inputs', staticmethod(changed)), \
         self.assertRaisesRegex(ht.StepFail, 'flash_args changed'):
      self.install()
    self.assertEqual(self.targets, [])

  def test_a_session_that_fails_to_connect_writes_nothing(self):
    before = self.flash.read_bytes()
    with mock.patch.dict(os.environ, {'FAKE_ESP_FAIL': 'No serial data received.'}), \
         self.assertRaisesRegex(ht.StepFail, 'No serial data'):
      self.install()
    self.assertEqual((self.flash.read_bytes(), self.targets), (before, []))

  def test_no_tty_fails_before_any_session_and_leaves_the_board_untouched(self):
    def gone(uid):
      raise ht.StepFail('0 serial ports')
    with mock.patch.object(ht, 'esp_port', gone), self.assertRaisesRegex(ht.StepFail, '0 serial ports'):
      self.install()
    self.assertEqual((self.bat.touched, (self.tmp / 'flash.img.sessions').exists(), self.targets), (False, False, []))

  def test_a_bad_read_back_or_a_touched_preserved_region_fails_the_install(self):
    for env, err in (({'FAKE_ESP_CORRUPT': '0x410000'}, 'tinyuf2.bin does not read back as written'),
                     ({'FAKE_ESP_SPILL': '1'}, 'preserved region changed by the end of the install')):
      with self.subTest(err), mock.patch.dict(os.environ, env), self.assertRaisesRegex(ht.StepFail, err) as cm:
        self.install()
      ev = cm.exception.evidence   # the check's own beside the flash's
      self.assertEqual((ev['operation']['attempts'], ev['esptool'], 'addr' in ev or 'before' in ev),
                       ([{'kind': 'exited', 'exit': 0}], self.runtime['version'], True))

  def test_a_failed_or_timed_out_flash_fails_touched_with_its_operation(self):
    for what, result, err in (('exit 2', (2, 'A fatal error occurred: Failed to connect\n'), 'the esptool flash failed'),
                              ('timeout', ht.SpawnTimeout('esptool timed out', 'Writing at 0x00000000', []),
                               f'esptool timed out after {ht.ESP_TIMEOUT}s')):
      def esptool(cmd, k):
        self.targets.append(cmd)
        if isinstance(result, Exception):
          raise result
        return result
      with self.subTest(what), mock.patch.object(self, 'esptool', esptool), \
           self.assertRaisesRegex(ht.StepFail, err) as cm:
        self.install()
      self.assertTrue(self.bat.touched)
      self.assertEqual((cm.exception.evidence['beforeTarget'], cm.exception.evidence['operation']['attempts'][0]['kind']),
                       (False, 'exited' if what == 'exit 2' else 'timed_out'))

  def test_the_read_back_compares_the_preserved_regions_with_the_snapshot(self):
    tool, keep = ht.Esptool(self.board, self.work, self.work / 'hil.log'), self.board['regions']['preserved']
    snap = ht.preserved_md5(keep, tool.run(ht.preserved_ops(keep), 'no-reset')['results'])
    self.target(['esptool'])
    ev = ht.esp_verify(tool, self.board, self.segments, self.work, snapshot=snap)
    self.assertEqual(ev['preserved'], snap)
    self.assertEqual(ev['writes'][-1], {'what': 'tinyuf2.bin', 'span': ['0x410000', hex(0x410000 + self.segments[-1][1].stat().st_size)],
                                        'blocks': ['0x410000', ev['writes'][-1]['blocks'][1]]})
    self.assertEqual(self.sessions()[-1]['ops'], ['read'] * 4 + ['md5'] * 3)
    with self.assertRaisesRegex(ht.StepFail, 'preserved region changed by the end of the install'):
      ht.esp_verify(tool, self.board, self.segments, self.work, snapshot=dict(snap, nvs='x'))

  def test_the_flash_is_judged_by_the_providers_esptool_problem_and_wrote_every_segment_it_names(self):
    def judge(code, out):
      return ht.judge_esp_target(one_attempt(subprocess.CompletedProcess(['esptool'], code, out, '')), code, out,
                                 self.segments)
    for form, cmd, env in (('compressed', ['esptool'], {}), ('without the stub', ['esptool', '--no-stub'], {}),
                           ('a stub run writing uncompressed', ['esptool'], {'FAKE_ESP_UNCOMPRESSED': '1'})):
      with mock.patch.dict(os.environ, env):
        out = self.target(cmd)[1]
      self.assertEqual('(9 compressed)' in out, form == 'compressed')
      self.assertIn('\x1b[1A', out)
      # every requested segment, each read back after the flash (esp_verify)
      self.assertEqual(judge(0, out)['wrote'], ['0x0', '0x8000', '0xe000', '0x410000'])
      cases = (('a nonzero exit', 1, out, 'esptool exit 1'),
               ('no reset', 0, out.replace('Hard resetting via RTS pin...', 'Chip was NOT reset.'), 'Chip was NOT reset'),
               ('an empty image', 0, out + "Warning: 'tinyuf2.bin' is empty.\n", 'is empty'))
      for what, code, text, problem in cases:
        with self.subTest(form=form, case=what), self.assertRaisesRegex(ht.StepFail, 'the esptool flash failed') as cm:
          judge(code, text)
        self.assertIn(problem, cm.exception.evidence['problem'])
        self.assertFalse(any('\x1b' in line for line in cm.exception.evidence['tail']))   # CSI codes stripped

  def admitted(self):
    now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}
    rec = self.tmp / 'rec.json'
    rec.write_text(json.dumps({'pass': True, 'input': now, 'agentrc': AGENTRC, 'boards': [self.row],
                               'idf': {'mode': 'docker', 'image': 'espressif/idf:v6.1'}}))
    with mock.patch.object(ht.cb, 'identity', lambda ports: now), mock.patch.object(ht.cb, 'ci_idf_version', lambda: 'v6.1'):
      return ht.verify_record(rec, self.board, self.facts, self.work)[0]

  def test_an_admitted_record_installs_from_its_build_dir_without_a_container_or_a_dry_run(self):
    files = self.admitted()
    self.assertEqual(set(files['flash']), {'root', 'binding', 'sha256'})
    spawned = []
    real = ht.spawn
    self.bat = ht.EspBattery(self.board, self.facts, self.work)
    with mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: (spawned.append(cmd[0]), real(cmd, *a, **k))[1]):
      self.assertTrue(self.bat.install(files)['readBack'])
    self.assertNotIn('docker', spawned)
    self.assertNotIn('ninja', spawned)
    self.assertEqual(self.targets[0][1], str(files['flash']['root']))

  def test_a_build_that_disables_the_stub_is_flashed_without_it(self):
    sdk = self.tmp / 'b' / 'sdkconfig'
    base = sdk.read_text()
    for what, extra, baud, args in (('stub disabled', 'CONFIG_ESPTOOLPY_NO_STUB=y\n', '', ['--no-stub']),
                                    ('stub enabled', '# CONFIG_ESPTOOLPY_NO_STUB is not set\n', '', []),
                                    ('the flasher\'s baud', 'CONFIG_ESPTOOLPY_NO_STUB=y\n', '-b 1500000',
                                     ['-b', '1500000', '--no-stub'])):
      sdk.write_text(base + extra)
      self.row['sha256']['sdkconfig'] = ht.sha256(sdk)
      self.targets.clear()
      with self.subTest(what):
        files = self.admitted()
        self.assertEqual(files['noStub'], '--no-stub' in args)
        board = dict(self.board, entry=dict(self.board['entry'], args=baud))
        ev = ht.EspBattery(board, self.facts, self.work).install(files)   # written uncompressed without the stub
        (argv, _, _), = self.targets
        self.assertEqual(argv[5:5 + len(args) + 1], [*args, '--before=default_reset'])   # as the record's target runs
        self.assertEqual(ev['wrote'], ['0x0', '0x8000', '0xe000', '0x410000'])

  def test_a_stub_run_that_writes_uncompressed_installs(self):
    with mock.patch.dict(os.environ, {'FAKE_ESP_UNCOMPRESSED': '1'}):
      ev = ht.EspBattery(self.board, self.facts, self.work).install(self.admitted())
    self.assertEqual((ev['wrote'], ev['readBack']), (['0x0', '0x8000', '0xe000', '0x410000'], True))

  def test_the_install_snapshot_round_trips_through_the_report(self):
    keep = self.board['regions']['preserved']
    tool = ht.Esptool(self.board, self.work, self.work / 'hil.log')
    md5 = ht.preserved_md5(keep, tool.run(ht.preserved_ops(keep), 'no-reset')['results'])
    row = {'snapshot': {'preserved': md5, 'preservedRegions': {n: list(r) for n, r in keep.items()}},
           'cleanup': {'state': 'unknown'}}
    self.assertEqual(ht.report_snapshot(json.loads(json.dumps(row)), keep), md5)
    with self.assertRaisesRegex(ht.Refused, 'this checkout preserves'):
      ht.report_snapshot(json.loads(json.dumps(row)), {'nvs': (0x9000, 0xe000)})

  def test_a_child_whose_agentrc_closure_changed_mid_run_fails_the_step(self):
    for err in (ImportError('closure changed'), PermissionError(13, 'Permission denied')):
      with self.subTest(type(err).__name__), mock.patch.object(ht.agentrc, 'path_of', side_effect=err):
        with self.assertRaisesRegex(ht.StepFail, f'esptool_session.py unavailable: .*rerun .*{re.escape(str(err))}'):
          ht.Esptool(self.board, self.work, self.work / 'hil.log').run([], 'no-reset')
        with self.assertRaisesRegex(ht.StepFail, f'usb_dfu.py unavailable: .*rerun .*{re.escape(str(err))}'):
          ht.EspBattery(self.board, self.facts, self.work).usb_dfu('detach')

  def test_an_install_whose_agentrc_closure_changed_leaves_the_board_untouched(self):
    assert_closure_change_leaves_board_untouched(self)

  def test_a_malformed_snapshot_is_refused_not_coerced(self):
    good = {'nvs': [0x9000, 0xe000]}, {'nvs': 'ab' * 16}
    cases = {'empty': ({}, {}), 'zero length': ({'nvs': [0x9000, 0x9000]}, good[1]),
             'reversed': ({'nvs': [0xe000, 0x9000]}, good[1]), 'fractional': ({'nvs': [0x9000, 57344.5]}, good[1]),
             'a bool': ({'nvs': [False, 0xe000]}, good[1]), 'short md5': (good[0], {'nvs': 'ab'}),
             'upper-case md5': (good[0], {'nvs': 'AB' * 16}), 'names differ': (good[0], {'ffat': 'ab' * 16}),
             'past 4 GiB': ({'nvs': [0x9000, 1 << 32]}, good[1])}
    for what, (regions, md5) in cases.items():
      row = {'snapshot': {'preserved': md5, 'preservedRegions': regions},
             'cleanup': {'state': 'unknown'}}
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'malformed'):
        ht.report_snapshot(json.loads(json.dumps(row)), good[0])

  def test_a_touched_run_without_a_snapshot_is_not_recovered(self):
    for state, started, want in (('unknown', None, ht.Refused), ('untouched', None, None), ('pending', True, ht.Refused),
                                 ('unknown', True, ht.Refused), ('pending', False, None), ('unknown', False, None)):
      row = {'snapshot': None, 'cleanup': {'state': state}, **({} if started is None else {'flashStarted': started})}
      with self.subTest(state=state, flashStarted=started):
        if want:
          with self.assertRaisesRegex(ht.Refused, 'no preserved-region snapshot'):
            ht.report_snapshot(row, {})
        else:
          self.assertIsNone(ht.report_snapshot(row, {}))

  def test_the_bridge_is_found_by_serial_exactly_once(self):   # its cases are the provider's tests
    byid = self.tmp / 'by-id'
    byid.mkdir()
    for links in ([], ['a_x-if00-port0', 'b_x-if00-port0']):
      for name in links:
        (byid / name).symlink_to('/dev/null')
      with self.subTest(len(links)), mock.patch.object(ht.provider(), 'SERIAL_BY_ID', str(byid)), \
           self.assertRaisesRegex(ht.StepFail, f'bridge serial x: want one {re.escape(str(byid))} link'):
        real_esp_port('x')

  def main(self, *argv):
    out = io.StringIO()
    with mock.patch.object(ht, 'load_helper', mock.Mock), mock.patch.object(ht, 'manual_holder', mock.Mock()), \
         mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))), contextlib.redirect_stdout(out):
      code = ht.main(list(argv))
    return code, json.loads(out.getvalue().strip().splitlines()[-1])

  def test_an_esptool_install_takes_a_build_record_and_a_run_only_esptool_steps_and_methods(self):
    cfg = str(s3_roster(self.tmp))
    code, res = self.main('run', '-b', S3, '--build-record', 'rec.json', cfg)
    self.assertEqual(code, 2)
    self.assertIn('cannot read build record', res['error'])
    unset = str(s3_roster(self.tmp, tinyuf2={}))
    code, res = self.main('run', '-b', S3, '--build-record', 'rec.json', '--try-reentry', 'retained-register', unset)
    self.assertEqual(code, 2)
    self.assertIn("re-enters by one of ('dfu-detach',)", res['error'])

  def test_a_run_refuses_a_route_pending_commissioning_or_unknown_before_any_board_access(self):
    cfg = str(s3_roster(self.tmp, tinyuf2={'reentry': 'dfu-detach', 'routes': [{'flasher': {
      'name': 'openocd_esp', 'uid': 'AA:BB:CC:DD:EE:FF', 'args': '-f board/esp32s3-builtin.cfg'}, 'commissioning': 'pending'}]}))
    for route, err in (('openocd_esp', 'pending commissioning'), ('pyocd', 'no install route pyocd')):
      with self.subTest(route), mock.patch.object(ht, 'run_board', side_effect=AssertionError('board access')):
        code, res = self.main('run', '-b', S3, '--build-record', 'rec.json', '--route', route, cfg)
      self.assertEqual(code, 2)
      self.assertIn(err, res['error'])

USJ = 'AA:BB:CC:DD:EE:FF'
ROUTE = {'flasher': {'name': 'openocd_esp', 'uid': USJ, 'args': '-f board/esp32s3-builtin.cfg'}, 'commissioning': 'pending'}
# agentrc's own openocd-esp32 stand-in and fake sysfs bus, from the selected agentrc checkout's tests of the provider
_ag = importlib.util.spec_from_file_location('agentrc_test_openocd_esp',
                                             Path(ht.agentrc.identity()['root']) / 'tests/test_hil_openocd_esp.py')
AG = importlib.util.module_from_spec(_ag)
_ag.loader.exec_module(AG)


def route_roster(tmp, **route):
  return s3_roster(tmp, tinyuf2={'reentry': 'dfu-detach', 'routes': [dict(ROUTE, **route)]})


class RouteRoster(Tmp):
  """tinyuf2.routes: an Espressif board's openocd_esp route, under the board's own lock, chosen before board access."""

  def test_a_route_loads_and_a_chosen_one_selects_the_flash_and_the_esptool_tty(self):
    b = self.load(route_roster(self.tmp), S3)
    self.assertEqual(b['routes'], {'openocd_esp': {'flasher': ROUTE['flasher'], 'pending': True}})
    self.assertIs(ht.select_route(b, None), b)
    self.assertIs(ht.select_route(b, 'esptool'), b)
    r = ht.select_route(b, 'openocd_esp')
    self.assertEqual((r['flasher'], r['probe'], r['route'], r['kind'], r['lock']),
                     ('openocd_esp', USJ, ROUTE['flasher'], 'esp', b['lock']))   # one lock for both routes
    with self.assertRaisesRegex(ht.Refused, 'pending commissioning: install and restore only'):
      ht.select_route(b, 'openocd_esp', run=True)
    commissioned = self.load(s3_roster(self.tmp, tinyuf2={'reentry': 'dfu-detach', 'routes': [{'flasher': ROUTE['flasher']}]}), S3)
    self.assertEqual(ht.select_route(commissioned, 'openocd_esp', run=True)['flasher'], 'openocd_esp')
    with self.assertRaisesRegex(ht.Refused, 'no install route jlink'):
      ht.select_route(b, 'jlink')

  def test_route_refusals(self):
    fl = ROUTE['flasher']
    cases = {'not espressif': (roster(self.tmp, tinyuf2={'reentry': 'retained-register', 'routes': [ROUTE]}), BOARD),
             'another chip': (route_roster(self.tmp, flasher=dict(fl, args='-f board/esp32p4-builtin.cfg')), S3),
             'a selector in args': (route_roster(self.tmp, flasher=dict(fl, args='-f board/esp32s3-builtin.cfg -c init')), S3),
             'another backend': (route_roster(self.tmp, flasher=dict(fl, name='openocd')), S3),
             'a vid_pid': (route_roster(self.tmp, flasher=dict(fl, vid_pid='0x303a 0x1001')), S3),
             'an odd uid': (route_roster(self.tmp, flasher=dict(fl, uid='x;shutdown')), S3),
             'another state': (route_roster(self.tmp, commissioning='done'), S3),
             'an unknown key': (route_roster(self.tmp, lock='x'), S3),
             'twice': (s3_roster(self.tmp, tinyuf2={'reentry': 'dfu-detach', 'routes': [ROUTE, ROUTE]}), S3),
             'not a list': (s3_roster(self.tmp, tinyuf2={'reentry': 'dfu-detach', 'routes': ROUTE}), S3)}
    for what, (cfg, name) in cases.items():
      with self.subTest(what), self.assertRaises(ht.Refused):
        ht.load_board(cfg, name)

  def test_a_route_to_a_chip_whose_security_state_the_provider_never_reads_is_refused_at_load(self):
    with mock.patch.object(ht.openocd_esp(), 'SECURITY_CHIPS', ('esp32p4',)), \
         self.assertRaisesRegex(ht.Refused, "reads the security state of \\('esp32p4',\\) only, not esp32s3"):
      ht.load_board(route_roster(self.tmp), S3)

  def test_the_p4_roster_entry_is_a_commissioned_openocd_esp_route_of_its_board(self):
    b = ht.load_board(bench_roster(self.tmp), 'espressif_p4_function_ev')
    self.assertEqual(b['routes'], {'openocd_esp': {'flasher': {'name': 'openocd_esp', 'uid': '30:ED:A0:E0:C9:02',
                                                               'args': '-f board/esp32p4-builtin.cfg'}, 'pending': False}})

  def test_the_route_needs_the_verified_openocd_and_the_runners_esptool(self):
    b = ht.select_route(self.load(route_roster(self.tmp), S3), 'openocd_esp')
    with mock.patch.object(ht, 'esptool_runtime'), \
         mock.patch.object(ht.openocd_esp(), 'find_openocd', side_effect=RuntimeError('openocd not found')), \
         self.assertRaisesRegex(ht.Refused, 'openocd not found'):
      ht.check_flasher(b)


  def test_the_openocd_esp_api_admits_every_name_the_runner_uses_and_an_older_provider_is_refused(self):
    # load_agentrc refuses a provider lacking OPENOCD_API before the lock; one missing here would fail under it instead
    used = set(re.findall(r'\b(?:oe|openocd_esp\(\))\.(\w+)', SCRIPT.read_text()))
    self.assertTrue({'read_security', 'pending_refusal', 'pending_entries', 'pending_main', 'describe'} <= used)
    self.assertLessEqual(used, set(ht.OPENOCD_API))
    oe = ht.openocd_esp()
    with mock.patch.object(ht, 'OPENOCD', []), mock.patch.object(oe, 'read_security'), \
         self.assertRaisesRegex(ht.Refused, "lacks \\['read_security'\\]; recheck this contract"):
      del oe.read_security   # the patch restores it
      ht.openocd_esp()


class UsjAddressing(Tmp):
  """An esptool flasher whose uid is a USJ serial (MAC form) reaches the chip through its own USB-Serial/JTAG: the
  provider's tty of the one 303a:1001 with exactly that serial (usj_tty)."""

  def setUp(self):
    super().setUp()
    self.dev = self.tmp / 'dev'
    self.dev.mkdir()
    self.enterContext(mock.patch.object(ht.openocd_esp(), 'DEV_ROOT', str(self.dev)))

  def bus(self):
    with mock.patch.object(AG, 'oe', ht.openocd_esp()):
      return AG.FakeBus(self)

  def tty(self, bus, busport, name):
    (bus.sys / f'{busport}:1.0' / 'tty' / name).mkdir(parents=True)
    (self.dev / name).symlink_to(os.devnull)   # a character device

  def test_a_usj_serial_loads_as_the_esptool_flashers_probe(self):
    b = self.load(s3_roster(self.tmp, flasher={'name': 'esptool', 'uid': USJ}), S3)
    self.assertEqual((b['flasher'], b['probe'], b['device'], b['routes']), ('esptool', USJ, 'esp32s3', {}))

  def test_the_one_usj_with_that_serial_gives_its_tty(self):
    bus = self.bus()
    bus.add('5-2.6', USJ)
    bus.add('5-3.4', 'AA:BB:CC:DD:EE:00', dev=15)   # another USJ is never a candidate
    self.tty(bus, '5-2.6', 'ttyACM3')
    self.tty(bus, '5-3.4', 'ttyACM1')
    self.assertEqual(real_esp_port(USJ), str(self.dev / 'ttyACM3'))

  def test_the_providers_refusal_of_the_usj_fails_the_step(self):   # its cases are the provider's tests
    self.bus().add('5-2.6', 'AA:BB:CC:DD:EE:00')
    with self.assertRaisesRegex(ht.StepFail, 'no 303a:1001 with that serial'):
      real_esp_port(USJ)

  def test_a_bridge_serial_never_walks_the_usj(self):
    byid = self.tmp / 'by-id'
    byid.mkdir()
    (byid / 'usb-Silicon_Labs_cp2102n-if00-port0').symlink_to('/dev/null')
    with mock.patch.object(ht.openocd_esp(), 'usj_tty', side_effect=AssertionError('walked')), \
         mock.patch.object(ht.provider(), 'SERIAL_BY_ID', str(byid)):
      self.assertEqual(real_esp_port('cp2102n'), '/dev/null')

  def test_a_usj_primary_board_is_refused_while_its_usj_record_lists_an_operation_not_proven_ended(self):
    b = self.load(s3_roster(self.tmp, flasher={'name': 'esptool', 'uid': USJ}), S3)   # no openocd_esp route
    self.assertEqual(ht.usj_serials(b), [USJ])
    ht.openocd_esp().pending(USJ).add([{'receipt': {'unreceipted': 'another project: cleanup unknown', 'serial': USJ}}])
    self.assertEqual([(s['serial'], s['evidence']) for s in ht.outstanding_sessions(b)], [(USJ, 'unrecheckable')])
    with self.assertRaisesRegex(ht.InUse, 'not proven ended') as cm:
      ht.pending_in_use(b, {})
    self.assertTrue(cm.exception.fields['pendingSessions'])
    with self.assertRaisesRegex(ht.CleanupPending, 'not proven ended'):
      ht.refuse_pending(b)

  def test_a_usj_is_looked_up_once_and_a_bridge_serial_never(self):
    usj_route = {'reentry': 'dfu-detach', 'routes': [ROUTE]}
    both = self.load(s3_roster(self.tmp, flasher={'name': 'esptool', 'uid': USJ}, tinyuf2=usj_route), S3)
    self.assertEqual((ht.usj_serials(both), ht.usj_serials(ht.select_route(both, 'openocd_esp'))), ([USJ], [USJ]))
    routed = self.load(route_roster(self.tmp), S3)   # a bridge primary: only its route's USJ
    self.assertEqual(ht.usj_serials(routed), [USJ])
    bridge = self.load(s3_roster(self.tmp), S3)
    oe = ht.openocd_esp()
    with mock.patch.object(oe, 'pending_refusal', side_effect=AssertionError('looked up')), \
         mock.patch.object(oe, 'pending_entries', side_effect=AssertionError('looked up')):
      self.assertEqual((ht.usj_serials(bridge), ht.outstanding_sessions(bridge)), ([], []))
      ht.refuse_pending(bridge)

  def test_a_refusal_whose_entry_ends_before_the_survivors_are_read_stays_a_blocker(self):
    b = self.load(s3_roster(self.tmp, flasher={'name': 'esptool', 'uid': USJ}), S3)
    why = f'USJ {USJ} has 1 operation(s) not proven ended'
    with mock.patch.object(ht.openocd_esp(), 'pending_refusal', lambda serial: why), \
         mock.patch.object(ht, 'outstanding_sessions', lambda board: []), \
         self.assertRaisesRegex(ht.InUse, re.escape(why)) as cm:
      ht.pending_in_use(b, {})
    self.assertEqual(len(cm.exception.fields['pendingSessions']), 1)
    self.assertIn(why, cm.exception.fields['pendingSessions'][0])
    row = {'board': S3, 'ran': False, 'locked': True, 'recoveryBlocker': False, **cm.exception.fields}
    self.assertEqual(ht.run_report.verdict(2, {'results': [row]}, S3)[0], 'blocker')

  def test_a_malformed_serial_is_refused_at_load(self):
    for uid in (USJ.lower(), 'AA:BB:CC:DD:EE', 'AA:BB:CC:DD:EE:FF:00', 'AA:BB:CC:DD:EE:FG', 'a b', ''):
      with self.subTest(uid), self.assertRaisesRegex(ht.Refused, 'not the roster form|uid must be a non-empty string'):
        ht.load_board(s3_roster(self.tmp, flasher={'name': 'esptool', 'uid': uid}), S3)
    with self.assertRaisesRegex(ht.Refused, 'not the roster form'):   # a USJ serial is esptool's only
      ht.load_board(roster(self.tmp, flasher={'name': 'jlink', 'uid': USJ, 'args': '-device LPC55S69_M33_0'}), BOARD)

  def test_the_s31_roster_entry_is_commissioned_and_reached_through_its_usj(self):
    b = ht.load_board(bench_roster(self.tmp), 'espressif_esp32s31_func_core')
    self.assertEqual((b['flasher'], b['probe'], b['device'], b['uid'], b['reentry'], b['routes']),
                     ('esptool', '30:ED:A0:F4:0A:94', 'esp32s31', '30EDA0F40A94', 'dfu-detach', {}))


class JtagAdmission(EspCase):
  """A record binds the openocd_esp route to the segments its esptool binding hashed (check_build flashRoutes)."""
  roster = {'tinyuf2': {'reentry': 'dfu-detach', 'routes': [ROUTE]}}

  def setUp(self):
    super().setUp()
    self.board = ht.select_route(self.board, 'openocd_esp')

  def row(self, root, **binding):
    row = idf_build(root)
    row['flashRoutes'] = {'openocd_esp': dict({'flasher': {'name': 'openocd_esp', 'uid': USJ, 'device': 'esp32s3'},
                                                'inputs': list(ht.cb.FLASH['esptool'][1])}, **binding)}
    return row

  def test_a_bound_record_gives_the_hashed_segments(self):
    files, _ = self.verify(self.record(self.row(self.tmp / 'b')))
    self.assertEqual(files['flash']['binding']['flasher']['name'], 'openocd_esp')
    self.assertEqual(sorted(files['flash']['sha256']), sorted(ht.cb.FLASH['esptool'][1]))
    self.assertEqual([off for off, _ in files['segments']], [0, 0x8000, 0xe000, 0x410000])

  def test_a_record_not_bound_to_this_route_is_refused(self):
    fl = {'name': 'openocd_esp', 'uid': USJ, 'device': 'esp32s3'}
    for i, (what, over) in enumerate((('another USJ', {'flasher': dict(fl, uid='00:11:22:33:44:55')}),
                                      ('another chip', {'flasher': dict(fl, device='esp32p4')}),
                                      ('a segment missing', {'inputs': list(ht.cb.FLASH['esptool'][1])[:-1]}),
                                      ('no route', None))):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'not bound to this roster flasher'):
        row = self.row(self.tmp / f'b{i}', **(over or {}))
        if over is None:
          del row['flashRoutes']   # an esptool binding alone
        self.verify(self.record(row))

  def test_a_stale_segment_is_refused(self):
    row = self.row(self.tmp / 'b')
    (self.tmp / 'b' / 'tinyuf2.bin').write_bytes(b'rebuilt')
    with self.assertRaisesRegex(ht.Refused, 'tinyuf2.bin: missing, unreadable or changed'):
      self.verify(self.record(row))


def receipts(entries):
  """The receipts a pending record lists, in order: its other fields are agentrc's diagnostics."""
  return [e['receipt'] for e in entries]


class JtagRoute(EspFake):
  """The JTAG route's install over agentrc's flash_openocd_esp and its openocd-esp32 stand-in, the esptool sessions
  over the fake session helper, both on one flash image and one event log: plumbing only, never a live session."""

  def setUp(self):
    super().setUp()
    self.board = ht.select_route(self.load(route_roster(self.tmp), S3), 'openocd_esp')
    self.mark = ht.pending_mark(None, self.board['lock'])
    exe, _ = AG.fake_install(self.tmp / 'oocd', chips=('esp32s3',), tool=AG.FAKE_OPENOCD)
    oe = ht.openocd_esp()
    with mock.patch.object(AG, 'oe', oe):
      AG.FakeBus(self).add('5-3.4', USJ)
    # read_security's child is the fake session helper, tracked as the provider runs it
    for p in (mock.patch.dict(os.environ, {'HIL_OPENOCD_ESP': str(exe), 'FAKE_BANNER': AG.BANNER,
                                           'FAKE_EVENTS': str(self.flash) + '.sessions', 'FAKE_FLASH': str(self.flash),
                                           'FAKE_BANK_SIZE': hex(0x800000)}),
              mock.patch.object(ht, 'OPENOCD_TIMEOUT', 3), mock.patch.object(oe, 'BOOT_SETTLE', 0),
              mock.patch.object(oe, 'CLEANUP_TIMEOUT', 3), mock.patch.object(oe, 'SECURITY_SETTLE', 0.1),
              mock.patch.object(oe, 'ESPTOOL_SESSION', str(self.tmp / 'fake_esp.py')),
              mock.patch.object(oe, '_UNLISTED', {}),   # what a test's failed latch held in this process
              mock.patch.object(oe, 'usj_tty', lambda serial: str(self.tmp / 'ttyUSB0')),
              mock.patch.object(oe.hil_flash, 'tool_python', lambda tool: sys.executable)):
      p.start()
      self.addCleanup(p.stop)
    self.addCleanup(self.kill_fakes)
    # the provider leaves a pending session's Popen unwaited, by design; the stand-in is ended at cleanup
    self.enterContext(warnings.catch_warnings())
    warnings.simplefilter('ignore', ResourceWarning)

  def kill_fakes(self):   # the stand-in ignores SIGTERM, as the runner must never signal openocd; the test ends it
    for e in self.events():
      if 'pid' in e:
        with contextlib.suppress(ProcessLookupError):
          os.kill(e['pid'], signal.SIGKILL)

  def events(self):
    path = self.tmp / 'flash.img.sessions'
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

  def install(self):
    self.bat = ht.EspBattery(self.board, self.facts, self.work)
    return self.bat.install(self.files())

  @staticmethod
  def server_pid(receipt):
    """The openocd stand-in's pid from a session receipt: its path, or the record itself."""
    return (receipt if isinstance(receipt, dict) else json.loads(Path(receipt).read_text()))['pid']

  def test_a_jtag_install_whose_agentrc_closure_changed_leaves_the_board_untouched(self):
    assert_closure_change_leaves_board_untouched(self)
    self.assertEqual(self.events(), [])

  def test_security_and_snapshot_then_jtag_program_and_read_back_then_esptool_preservation_check(self):
    before = self.flash.read_bytes()
    ev = self.install()
    log = self.events()
    order = ['esptool' if 'ops' in e else e['tcl'].split()[0] for e in log if 'ops' in e or e.get('tcl', 'token?') != 'token?']
    cpus = ['esp32p4.hp.cpu0'] * 2 + ['esp32p4.hp.cpu1'] * 2   # each -work-area-backup saved, then cleared
    self.assertEqual(order, ['esptool', 'done?', 'reset', 'flash', 'flash', 'target', *cpus, 'esp', 'esp', 'esp',
                             *['check_image_revision', 'flash', 'esp'] * 4, 'esp32p4.hp.cpu0', 'esp32p4.hp.cpu1',
                             'flash', 'flash', 'flash', 'flash', 'reset', 'shutdown', 'esptool'])
    snap, check = [e for e in log if 'ops' in e]
    self.assertEqual((snap['ops'], snap['args'][-1]), (['security'] + ['md5'] * 3, 'hard-reset'))   # one ROM-loader session
    self.assertEqual((check['ops'], check['args'][-1]), (['read'] * 4 + ['md5'] * 3, 'hard-reset'))
    self.assertFalse([e for e in log if 'signal' in e])
    img = self.flash.read_bytes()
    for off, path in self.segments:
      self.assertEqual(img[off:off + path.stat().st_size], path.read_bytes())
    for lo, hi in self.board['regions']['preserved'].values():
      self.assertEqual(img[lo:hi], before[lo:hi])
    self.assertEqual((ev['route'], ev['wrote'], ev['readBack'], ev['operation']['cleanup']),
                     ('openocd_esp', ['0x0', '0x8000', '0xe000', '0x410000'], True, 'done'))
    self.assertNotIn('romRewrite', ev['operation'])
    self.assertEqual((ev['security']['flashEncryption'], ev['security']['secureBoot']), ('off', 'off'))
    self.assertIn('esptool 5.2.0 on ', ev['security']['source'])   # the session's version, not the runtime check's
    self.assertIn('ROM loader: GET_SECURITY_INFO flags 0x00000000', ev['security']['source'])   # the provider's reading
    self.assertEqual((ht.outstanding_sessions(self.board), ht.openocd_esp().pending(USJ).read(), ht.CHILDREN), ([], [], []))
    log = (self.work / 'hil.log').read_text()   # the security read's command, ops and output, as spawn logs its own
    self.assertIn(f'fake_esp.py --port {self.tmp / "ttyUSB0"} --chip esp32s3 --baud 921600 --after hard-reset', log)
    self.assertIn('# ops: [{"op": "security"}, {"op": "md5"', log)
    self.assertIn('"esptool": "5.2.0"', log)

  def test_a_segment_whose_bytes_do_not_hash_as_recorded_programs_nothing(self):
    files = self.files()
    files['flash']['sha256']['tinyuf2.bin'] = '0' * 64   # the copy the provider would program, not the record's
    self.bat = ht.EspBattery(self.board, self.facts, self.work)
    before = self.flash.read_bytes()
    with mock.patch.object(ht.Battery, 'check_inputs'), \
         self.assertRaisesRegex(ht.StepFail, 'refused the flash before starting: .*tinyuf2.bin: sha256'):
      self.bat.install(files)
    self.assertEqual((self.flash.read_bytes(), [e for e in self.events() if 'argv' in e]), (before, []))

  def test_security_not_read_off_or_a_failed_snapshot_programs_nothing(self):
    on = {'flags': 1, 'flashCryptCnt': 1, 'rom': {'flashEncryption': 'on', 'secureBoot': 'on'},
          'efuse': {'flashEncryption': 'on', 'secureBoot': 'on'}}
    disagree = dict(on, flags=0, flashCryptCnt=0, rom={'flashEncryption': 'off', 'secureBoot': 'off'},
                    efuse={'flashEncryption': 'off', 'secureBoot': 'on'})
    for what, env, err in (('on', {'FAKE_ESP_SECURITY': json.dumps(on)}, 'not read off'),
                           ('sources disagree', {'FAKE_ESP_SECURITY': json.dumps(disagree)}, 'not read off'),
                           ('snapshot fails', {'FAKE_ESP_FAIL': 'No serial data received.'}, 'No serial data')):
      before = self.flash.read_bytes()
      with self.subTest(what), mock.patch.dict(os.environ, env), self.assertRaisesRegex(ht.StepFail, err):
        self.install()
      self.assertEqual((self.flash.read_bytes(), [e for e in self.events() if 'argv' in e]), (before, []))
      self.assertTrue(self.bat.touched)

  def pending(self, err, **env):
    root = self.files()['flash']['root']
    with mock.patch.dict(os.environ, env), self.assertRaisesRegex(ht.CleanupPending, err) as cm:
      self.install()
    left = ht.outstanding_sessions(self.board)
    self.assertEqual(len(left), 1)
    pid = self.server_pid(left[0]['receipt'])
    self.assertIsNotNone(ht.proc_stat(pid))   # never signalled, never reaped
    self.assertEqual(ht.settle_children(), [])
    self.assertIsNotNone(ht.proc_stat(pid))
    self.assertFalse([e for e in self.events() if 'signal' in e])
    # the build dir stays locked, by a keeper, while the session runs (#579)
    self.assertEqual([k['survivors'] for k in self.bat.kept], [left])
    with self.assertRaises(BlockingIOError), ht.cb.build_lock(root, wait=False):
      pass
    # no later session: read-back, restore and retry are refused
    for later in (lambda: self.bat.tool.run(ht.preserved_ops(self.board['regions']['preserved']), 'hard-reset'),
                  lambda: self.bat.install(self.files())):
      with self.assertRaisesRegex(ht.CleanupPending, 'no session may overlap it'):
        later()
    self.assertEqual(self.mark.read(), [])   # no legacy mark: the provider lists it under the USJ's serial
    self.assertEqual(receipts(ht.openocd_esp().pending(USJ).read()), [s['receipt'] for s in left])
    os.kill(pid, signal.SIGKILL)   # stands for the server exiting, reaped as a runner's exit leaves it
    with contextlib.suppress(ChildProcessError):   # a zombie is still `running` to the provider
      os.waitpid(pid, 0)
    ht.wait_for(lambda: flock_free(Path(str(root) + '.lock')), 10, 'the keeper releasing the build lock')
    # gone without the reviewed end: still not ended, for a separately reviewed recovery
    self.assertEqual([ht.session_state(e) for e in ht.outstanding_sessions(self.board)], ['unresolved'])
    # what `hil_openocd_esp.py end` leaves: closed after the reviewed end
    if isinstance(left[0]['receipt'], str):
      rec = json.loads(Path(left[0]['receipt']).read_text())
      Path(left[0]['receipt']).write_text(json.dumps(dict(rec, closed=True, cleanup='done')))
      self.assertEqual(ht.outstanding_sessions(self.board), [])
      with self.assertRaisesRegex(ht.CleanupPending, 'this run left on USJ'):   # ended, but never in the run that left it
        ht.refuse_pending(self.board)
      ht.RUN_LEFT.clear()   # a later run
      ht.refuse_pending(self.board)   # the record, all it lists ended, is cleared
      self.assertFalse(Path(ht.openocd_esp().pending(USJ)).exists())
    return cm.exception

  def test_the_provider_starts_at_least_the_settle_time_after_the_esptool_session(self):
    # the provider's own BOOT_SETTLE, from its call to resolving the USJ, is the wait after the session's hard reset
    oe, ended, flashing, started = ht.openocd_esp(), [], [], []
    read, flash, usj = oe.read_security, oe.flash_openocd_esp, oe.usj_location
    with mock.patch.object(oe, 'read_security', lambda *a, **k: (read(*a, **k), ended.append(time.monotonic()))[0]), \
         mock.patch.object(oe, 'flash_openocd_esp', lambda *a, **k: (flashing.append(1), flash(*a, **k))[1]), \
         mock.patch.object(oe, 'usj_location', lambda *a: (flashing and started.append(time.monotonic()), usj(*a))[1]), \
         mock.patch.object(oe, 'BOOT_SETTLE', 0.2):
      self.install()
      self.assertGreaterEqual(started[0] - max(e for e in ended if e < started[0]), oe.BOOT_SETTLE)

  def test_a_timeout_while_programming_leaves_cleanup_pending(self):
    with mock.patch.object(ht, 'OPENOCD_TIMEOUT', 0.7), mock.patch.object(ht.openocd_esp(), 'CLEANUP_TIMEOUT', 0.7):
      e = self.pending('cleanup pending', FAKE_SCRIPT=json.dumps({'flash#3': 'hang'}))   # the first write; each bound expires
    self.assertEqual(e.evidence['operation']['cleanup'], 'pending')

  def test_a_server_answering_another_token_is_never_driven_and_is_left_pending(self):
    self.pending('cleanup pending', FAKE_OTHER_TOKEN='f00f')
    self.assertFalse([e for e in self.events() if e.get('tcl') not in (None, 'token?')])

  def test_a_session_whose_receipt_could_not_be_written_is_still_protected(self):
    es = ht.openocd_esp().esp_session   # the provider writes every receipt through it
    write = es.write_receipt

    def failing(path, rec):
      if not rec.get('closed') and rec.get('submitted') == 0:
        raise OSError(28, 'No space left on device')
      return write(path, rec)
    with mock.patch.object(es, 'write_receipt', failing):
      e = self.pending('cleanup pending')
    (record,) = ht.outstanding_sessions(self.board)   # listed by its record, its path ahead of the spawn withdrawn
    self.assertEqual(record['receipt']['tool'], 'hil_openocd_esp')
    self.assertFalse(list(self.work.glob('hil_openocd_esp_*/receipt.json')))
    self.assertEqual(e.evidence['operation']['cleanup'], 'pending')
    rc, out = ht.openocd_esp().pending_main(USJ, 'reviewed recovery: the stand-in is gone')   # no `end` takes a record
    self.assertEqual((rc, ht.outstanding_sessions(self.board)), (0, []))
    ht.RUN_LEFT.clear()   # a later run
    ht.refuse_pending(self.board)

  def test_a_security_read_not_proven_ended_is_cleanup_pending_listed_and_logged_rechecked(self):
    oe = ht.openocd_esp()
    receipt = {'token': 'r1', 'supervisor': {'pid': 9}, 'lock': str(self.tmp / 'hil_op_r1.lock'),
               'record': str(self.tmp / 'hil_op_r1.json')}

    def tracked(cmd, cwd=None, **kw):   # a usable result line from a child whose recheck is not done
      r = subprocess.CompletedProcess(cmd, 0, json.dumps({'ok': True, 'results': []}) + '\n', None)
      r.cleanup, r.receipt = 'pending', receipt
      return r
    with mock.patch.object(oe.hil_process, 'run_tracked', tracked), \
         self.assertRaisesRegex(ht.CleanupPending, 'security read is not proven ended'):
      self.install()
    left = ht.outstanding_sessions(self.board)
    self.assertEqual((left, self.events()),
                     ([{'cmd': oe.describe(receipt), 'receipt': receipt, 'serial': USJ, 'evidence': 'receipts'}], []))
    self.assertEqual(ht.cleanup_evidence(left), ([receipt], []))   # rechecked by the restore, never retained
    row = dict(self.bat.report_fields(), ran=True, cleanup={'pass': False, 'state': 'pending'})
    self.assertEqual((row['flashStarted'], row['snapshot']), (False, None))   # no flash write: a restore snapshots afresh
    self.assertIsNone(ht.report_snapshot(json.loads(json.dumps(row)), self.board['regions']['preserved']))
    with self.assertRaisesRegex(ht.CleanupPending, 'no session may overlap it'):
      self.bat.tool.run(ht.preserved_ops(self.board['regions']['preserved']), 'hard-reset')
    with mock.patch.object(oe.hil_process, 'recheck', return_value='done'):
      self.assertEqual(ht.outstanding_sessions(self.board), [])
      # its child since proven ended clears the provider's record, never this run's latch: no restore follows (P2a)
      with self.assertRaisesRegex(ht.CleanupPending, 'this run left on USJ .*cleanup pending: esptool child'):
        ht.refuse_pending(self.board)
      self.assertFalse(Path(oe.pending(USJ)).exists())
      ht.RUN_LEFT.clear()   # a later run
      ht.refuse_pending(self.board)

  def full_record_from(self, n):
    """PendingSessions.add failing with ENOSPC from its n-th call on: 1 the security read's write-ahead, 2 the
    session's, 3 the latch of what the session left."""
    add, calls = ht.openocd_esp().hil_lock.PendingSessions.add, []

    def adding(record, sessions):
      calls.append(sessions)
      if len(calls) >= n:
        raise OSError(errno.ENOSPC, 'No space left')
      return add(record, sessions)
    return mock.patch.object(ht.openocd_esp().hil_lock.PendingSessions, 'add', adding)

  def test_an_operation_the_record_cannot_list_ahead_never_starts(self):
    oe = ht.openocd_esp()
    for n, err in ((1, r'the security read failed: \[Errno 28\]'), (2, r'refused the flash before starting: \[Errno 28\]')):
      with self.subTest(n), self.full_record_from(n), self.assertRaisesRegex(ht.StepFail, err):
        self.install()
      self.assertEqual(([e for e in self.events() if 'pid' in e], ht.outstanding_sessions(self.board), self.bat.kept),
                       ([], [], []))
      self.assertEqual(len([e for e in self.events() if 'ops' in e]), n - 1)   # the read ran only once listed
      self.assertFalse(Path(oe.pending(USJ)).exists())
      Path(self.tmp / 'flash.img.sessions').unlink(missing_ok=True)

  def test_a_session_the_latch_cannot_list_is_cleanup_pending_retained_and_keeps_the_build_lock(self):
    oe, root = ht.openocd_esp(), self.files()['flash']['root']
    full = self.full_record_from(3)
    with full, mock.patch.object(oe, 'CLEANUP_TIMEOUT', 0.7), mock.patch.dict(os.environ, {'FAKE_IGNORE_SHUTDOWN': '1'}):
      with self.assertRaisesRegex(ht.CleanupPending, r'not ended \(\[Errno 28\] No space left\)') as cm:
        self.install()   # never "refused before starting": the latch failed after the session started
      self.assertEqual(cm.exception.evidence['operation']['cleanup'], 'pending')
      left = ht.outstanding_sessions(self.board)   # held unlisted by the provider, and listed ahead of its start
      self.assertEqual([e['evidence'] for e in left], ['retained'])
      self.assertEqual(receipts(oe.pending(USJ).read()), [left[0]['receipt']])
      self.assertEqual([k['survivors'] for k in self.bat.kept], [left])
      with self.assertRaises(BlockingIOError), ht.cb.build_lock(root, wait=False):
        pass
      with self.assertRaisesRegex(ht.CleanupPending, 'could not list'):
        self.bat.tool.run(ht.preserved_ops(self.board['regions']['preserved']), 'hard-reset')
    with self.assertRaisesRegex(ht.CleanupPending, 'not proven ended'):   # listed by the next access
      ht.refuse_pending(self.board)
    self.assertEqual(receipts(oe.pending(USJ).read()), [left[0]['receipt']])

  def rom_rewrite(self, end, run=None):
    """An install (or `run`, a restore) whose first session's flasher stub cannot map the flash, so the provider
    rewrites on the ROM loader: `end(op)` is that rewrite's end, given its ended child's Operation. Later sessions map
    the flash again."""
    oe = ht.openocd_esp()
    rom_session = oe._rom_session

    def session(serial, **kw):
      if kw.get('what') != 'ROM rewrite':
        return rom_session(serial, **kw)
      os.environ.pop('FAKE_SCRIPT')
      op = rom_session(serial, **dict(kw, ops=[]))   # the stand-in writes nothing: its security read alone
      op.results = tuple({'op': 'write', 'size': 1} for _ in kw['ops'])
      end(op)
      return op
    with mock.patch.object(oe, '_rom_session', session), \
         mock.patch.dict(os.environ, {'FAKE_SCRIPT': json.dumps({'flash probe 0': AG.STUB_MAP_FAULT})}):
      return (run or self.install)()

  def servers(self):
    return len([e for e in self.events() if 'pid' in e])

  def test_an_install_the_provider_rewrote_on_the_rom_loader_says_so(self):
    ev = self.rom_rewrite(lambda op: None)
    self.assertEqual((ev['readBack'], ev['operation']['cleanup'], self.servers()), (True, 'done', 2))
    self.assertIn('Failed to get flash maps', ev['operation']['romRewrite']['failure'])

  def test_a_preservation_check_failed_after_a_rom_rewrite_keeps_the_rewrite_in_its_evidence(self):
    def spill(op):
      img = bytearray(self.flash.read_bytes())
      img[0x9000] ^= 0xff
      self.flash.write_bytes(img)
    with self.assertRaisesRegex(ht.StepFail, '^a preserved region changed by the end of the install$') as cm:
      self.rom_rewrite(spill)
    ev = cm.exception.evidence
    self.assertIn('Failed to get flash maps', ev['operation']['romRewrite']['failure'])
    self.assertNotEqual(ev['before'], ev['after'])
    self.assertEqual((ev['route'], ev['security']['flashEncryption'], ev['esptool'], 'log' in ev['jtag']),
                     ('openocd_esp', 'off', self.runtime['version'], True))
    self.assertNotIn('readBack', ev)
    with mock.patch.object(ht, 'esp_verify', side_effect=ht.Interrupted('SIGTERM')), \
         self.assertRaisesRegex(ht.Interrupted, '^SIGTERM$') as cm:
      self.rom_rewrite(lambda op: None)
    self.assertIn('romRewrite', getattr(cm.exception, 'evidence', {}).get('operation', {}))

  def test_a_restore_the_provider_rewrote_on_the_rom_loader_says_so_passed_or_failed(self):
    def restore():
      self.bat = ht.EspBattery(self.board, self.facts, self.work)
      return self.bat.restore(dict(self.files(), blinky=None, blinkyBlocks=2, blinkyImages=[]), 'v1')

    def fails(what):
      def fail(*a, **k):
        raise ht.StepFail(f'{what} failed', {'own': what})
      return fail
    ok = {'dfu_after_install': lambda *a: {'usb': '1-2'}, 'copy': lambda *a: {'blocks': 2}, 'after_copy': lambda *a: {}}
    for failing in (None, 'dfu_after_install', 'copy', 'after_copy', 'stays_away'):
      with self.subTest(failing), contextlib.ExitStack() as patches:
        for name, stub in ok.items():
          patches.enter_context(mock.patch.object(ht.EspBattery, name, fails(name) if name == failing else stub))
        patches.enter_context(mock.patch.object(ht, 'stays_away', fails(failing) if failing == 'stays_away' else
                                                lambda *a: None))
        if failing is None:
          ev = self.rom_rewrite(lambda op: None, restore)['evidence']
          self.assertEqual((ev['dfu'], ev['copy'], ev['route'], ev['readBack']), ('1-2', {'blocks': 2}, 'openocd_esp', True))
        else:
          with self.assertRaisesRegex(ht.StepFail, f'^{failing} failed$') as cm:
            self.rom_rewrite(lambda op: None, restore)
          ev = cm.exception.evidence
          self.assertEqual((ev['own'], ev.get('dfu')), (failing, None if failing == 'dfu_after_install' else '1-2'))
        self.assertIn('Failed to get flash maps', ev['operation']['romRewrite']['failure'])
    with mock.patch.multiple(ht.EspBattery, **dict(ok, copy=mock.Mock(side_effect=ht.Interrupted('SIGTERM')))), \
         self.assertRaisesRegex(ht.Interrupted, '^SIGTERM$') as cm:
      self.rom_rewrite(lambda op: None, restore)
    self.assertIn('romRewrite', getattr(cm.exception, 'evidence', {}).get('operation', {}))
    self.assertEqual(cm.exception.evidence.get('dfu'), '1-2')

  def test_an_interrupt_anywhere_after_the_flash_keeps_its_record(self):
    def once(real, when=lambda *a: True):   # `real`, interrupted at its first call `when` holds for
      fired = []

      def call(*a, **k):
        if when(*a) and not fired:
          fired.append(1)
          raise ht.Interrupted('SIGTERM')
        return real(*a, **k)
      return call

    @contextlib.contextmanager
    def deferred(how):   # a signal the masked cleanup deferred, delivered as it unblocks
      yield
      raise ht.Interrupted('SIGTERM')
    outstanding = mock.patch.object(ht, 'outstanding_sessions', once(ht.outstanding_sessions,
                                                                     lambda *a: self.servers() == servers + 2))
    failed = mock.patch.object(ht, 'judge_openocd_esp', side_effect=lambda op: (_ for _ in ()).throw(ht.StepFail('failed')))
    unblocked = mock.patch.object(ht, 'signals', deferred)
    for what, patches in (
        ('the sessions left read', (outstanding,)),
        ('its verdict', (mock.patch.object(ht, 'judge_openocd_esp', once(ht.judge_openocd_esp)),)),
        ('its inputs hashed again', (mock.patch.object(ht.Battery, 'check_inputs', staticmethod(once(
          ht.Battery.check_inputs, lambda flash, when, *a: when == 'while flashing'))),)),
        ('its children settled', (unblocked,)),
        ("a failed one's children settled", (failed, unblocked)),
        ('the esptool named', (mock.patch.object(ht, 'esptool_evidence', once(ht.esptool_evidence)),))):
      servers = self.servers()
      with self.subTest(what), contextlib.ExitStack() as stack:
        for p in patches:
          stack.enter_context(p)
        with self.assertRaisesRegex(ht.Interrupted, '^SIGTERM$') as cm:
          self.rom_rewrite(lambda op: None)
        self.assertIn('romRewrite', getattr(cm.exception, 'evidence', {}).get('operation', {}))

  def test_an_interrupted_rom_rewrite_keeps_what_the_provider_recorded(self):
    for what, exc, started, kept in (('its child started', ht.Interrupted, True, True),
                                     ('no child started', ht.Interrupted, False, True),
                                     ('no Interrupted', KeyboardInterrupt, True, False)):
      raised = exc('SIGTERM')

      def cut_short(op):
        if started:
          raised.operation = op
        raise raised
      with self.subTest(what), self.assertRaises(exc) as cm:
        self.rom_rewrite(cut_short)
      self.assertIs(cm.exception, raised)
      op = getattr(raised, 'evidence', {}).get('operation', {})
      self.assertEqual(('romRewrite' in op, 'attempts' in op), (kept, kept and started))

  def test_a_run_interrupted_after_a_rom_rewrite_publishes_the_rewrite_and_no_failed_step(self):
    restore_signals(self)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(ht.INTERRUPTS.clear)
    helper = pinned_helper(self, self.tmp / 'locks')
    out = io.StringIO()

    def run():
      return ht.main(['run', '-b', S3, '--build-record', 'r.json', '--run-root', str(self.tmp / 'runs'),
                      str(route_roster(self.tmp))])
    with contextlib.redirect_stdout(out), \
         mock.patch.multiple(ht, load_helper=lambda: helper, select_route=lambda *a, **k: self.board,
                             pin_records=mock.Mock(), board_layout=lambda *a: self.facts, check_pyusb=mock.Mock(),
                             probe_busy=lambda b: [],
                             admit_record=lambda *a: (dict(self.files(), appChunks=[], nonceOffset=0), {'version': 'v1'}),
                             esp_verify=lambda *a: os.kill(os.getpid(), signal.SIGTERM)), \
         mock.patch.object(ht.EspBattery, 'restore', lambda *a: {'pass': True, 'state': 'blinky copied', 'evidence': {}}):
      code = self.rom_rewrite(lambda op: None, run)
    doc = json.loads(Path(json.loads(out.getvalue().splitlines()[-1])['reportPath']).read_text())
    row, = doc['results']
    self.assertEqual((code, doc['_hil']['termination'], row['pass'], row['steps'], row['cleanup']['pass']),
                     (1, 'aborted', False, [], True))
    self.assertEqual(ht.run_report.verdict(code, doc, S3),
                     ('blocker', 'aborted: install: Interrupted: interrupted by SIGTERM'))
    self.assertIn('Failed to get flash maps', row.get('evidence', {}).get('operation', {}).get('romRewrite', {}).get('failure', ''))

  def test_a_rom_rewrite_never_read_back_fails_the_install(self):
    def late(op):
      ht.openocd_esp().BOOT_SETTLE = 99   # setUp's patch restores it: no time is left for the second session
    with self.assertRaisesRegex(ht.StepFail, 'Failed to get flash maps') as cm:
      self.rom_rewrite(late)
    self.assertNotIsInstance(cm.exception, ht.CleanupPending)
    self.assertIn('unverified', cm.exception.evidence['operation']['romRewrite'])
    self.assertEqual(self.servers(), 1)

  def test_an_interrupt_while_a_failed_rom_rewrite_is_judged_keeps_the_rewrite(self):
    for what, started in (('log_operation', True), ('outstanding_sessions', False)):
      def failed(op):
        e = RuntimeError('esptool_session: failed')
        if started:
          e.operation = op
        # the second: flash_target's own read of the sessions left
        stack.enter_context(mock.patch.object(ht, what, side_effect=[ht.Interrupted('SIGTERM'), []]))
        raise e
      with self.subTest(what), contextlib.ExitStack() as stack, \
           self.assertRaisesRegex(ht.Interrupted, '^SIGTERM$') as cm:
        self.rom_rewrite(failed)
      with self.subTest(what):
        ev = getattr(cm.exception, 'evidence', {})
        self.assertEqual(('romRewrite' in ev.get('operation', {}), ev.get('beforeTarget')), (True, False))

  def test_a_failed_rom_rewrite_fails_the_install_with_its_own_error(self):
    for what, started in (('its child failed', True), ('no child started', False)):
      def failed(op):
        e = RuntimeError(f'esptool_session: {what}')
        if started:
          e.operation = op
        raise e
      with self.subTest(what), \
           self.assertRaisesRegex(ht.StepFail, f'Failed to get flash maps.*ROM rewrite: .*{what}') as cm:
        self.rom_rewrite(failed)
      self.assertNotIsInstance(cm.exception, ht.CleanupPending)
      op = cm.exception.evidence['operation']
      self.assertEqual((set(op['romRewrite']), 'attempts' in op), ({'session', 'failure'}, started))
      self.assertIs(cm.exception.evidence.get('beforeTarget'), False)
      self.assertEqual((ht.outstanding_sessions(self.board), self.bat.kept, ht.RUN_LEFT), ([], [], {}))
    self.assertIn('{"op": "write", "addr": 0}', (self.work / 'hil.log').read_text())

  def pending_rewrite(self, carried):
    """A ROM rewrite not proven ended, listed by the provider; its Operation `carried` by the exception or not."""
    oe = ht.openocd_esp()
    receipt = {'token': 'r1', 'supervisor': {'pid': 9}, 'lock': str(self.tmp / 'hil_op_r1.lock'),
               'record': str(self.tmp / 'hil_op_r1.json')}

    def left(op):
      e = RuntimeError('esptool_session: not proven ended')
      oe.pending(USJ).add([{'receipt': receipt}])
      if carried:
        op.cleanup, op.receipts = 'pending', (receipt,)
        e.operation = op
      raise e
    with self.assertRaisesRegex(ht.CleanupPending, 'ROM rewrite is not proven ended') as cm:
      self.rom_rewrite(left)
    op = cm.exception.evidence['operation']
    self.assertEqual(('romRewrite' in op, 'attempts' in op), (True, carried))
    self.assertIs(cm.exception.evidence.get('beforeTarget'), False)
    self.assertEqual([k['survivors'] for k in self.bat.kept], [ht.outstanding_sessions(self.board)])
    with self.assertRaisesRegex(ht.CleanupPending, 'no session may overlap it'):
      self.bat.tool.run(ht.preserved_ops(self.board['regions']['preserved']), 'hard-reset')

  def test_a_rom_rewrite_whose_child_is_not_proven_ended_is_cleanup_pending(self):
    self.pending_rewrite(True)

  def test_a_rom_rewrite_that_raised_with_no_operation_but_left_one_listed_is_cleanup_pending(self):
    self.pending_rewrite(False)

  def test_a_session_left_pending_after_a_rom_rewrite_keeps_the_rewrite_in_its_evidence(self):
    oe = ht.openocd_esp()

    def stuck(op):   # setUp's patches restore both
      os.environ['FAKE_IGNORE_SHUTDOWN'], oe.CLEANUP_TIMEOUT = '1', 0.7
    with self.assertRaisesRegex(ht.CleanupPending, 'openocd_esp session is not ended') as cm:
      self.rom_rewrite(stuck)
    self.assertEqual((cm.exception.evidence['operation']['cleanup'], self.servers()), ('pending', 2))
    self.assertIn('romRewrite', cm.exception.evidence['operation'])
    self.assertIs(cm.exception.evidence.get('beforeTarget'), False)

  def test_the_operations_own_write_ahead_entries_never_refuse_it_or_what_follows(self):
    oe, seen = ht.openocd_esp(), {}
    tracked, write = oe.hil_process.run_tracked, oe.esp_session.write_receipt

    def reading(cmd, cwd=None, **kw):   # the security read's child, about to start
      seen.setdefault('read', oe.pending(USJ).read())
      return tracked(cmd, cwd, **kw)

    def spawned(path, rec):   # the session, just spawned
      seen.setdefault('session', (path, oe.pending(USJ).read()))
      return write(path, rec)
    with mock.patch.object(oe.hil_process, 'run_tracked', reading), \
         mock.patch.object(oe.esp_session, 'write_receipt', spawned):
      ev = self.install()
    self.assertEqual([oe.receipt_kind(e['receipt']) for e in seen['read']], ['trackedDir'])
    path, listed = seen['session']
    self.assertEqual(receipts(listed), [path])   # the read's entry, ended, already cleared
    self.assertEqual(ev['operation']['cleanup'], 'done')
    self.assertEqual(len([e for e in self.events() if 'ops' in e]), 2)   # the preservation check followed it
    self.assertEqual((ht.outstanding_sessions(self.board), Path(oe.pending(USJ)).exists(), ht.RUN_LEFT), ([], False, {}))
    ht.refuse_pending(self.board)
    self.bat.tool.run(ht.preserved_ops(self.board['regions']['preserved']), 'hard-reset')

  def test_a_killed_run_leaves_its_session_listed_refusing_the_next_until_it_is_ended(self):
    oe, gate = ht.openocd_esp(), self.tmp / 'gate'
    child = os.fork()
    if child == 0:   # stands for `hil_test.py install`, SIGKILLed while its session programs
      try:
        with mock.patch.dict(os.environ, {'FAKE_SCRIPT': json.dumps({'flash#3': f'gate:{gate}'})}), \
             mock.patch.object(ht, 'OPENOCD_TIMEOUT', 60), contextlib.redirect_stderr(io.StringIO()):
          self.install()
      finally:
        os._exit(0)
    try:
      ht.wait_for(lambda: any('gated' in e for e in self.events()), 20, 'the session at its first write')
    finally:
      os.kill(child, signal.SIGKILL)
      os.waitpid(child, 0)
      gate.touch()
    (left,) = ht.outstanding_sessions(self.board)
    self.assertEqual((left['evidence'], ht.session_state(left)), ('retained', 'running'))
    self.assertEqual(receipts(oe.pending(USJ).read()), [left['receipt']])   # listed ahead of its spawn
    reads = len([e for e in self.events() if 'ops' in e])
    with self.assertRaisesRegex(ht.CleanupPending, 'not proven ended'):
      self.install()
    with self.assertRaisesRegex(ht.InUse, 'not proven ended') as cm:
      ht.pending_in_use(self.board, {})
    self.assertEqual(cm.exception.fields['pendingSessions'], [left['receipt']])
    self.assertEqual(len([e for e in self.events() if 'ops' in e]), reads)   # no session followed it
    rc, out = oe.end_session(left['receipt'], timeout=10)   # `hil_openocd_esp.py end --receipt`
    self.assertEqual((rc, out['outcome']), (0, 'ended'))
    ht.refuse_pending(self.board)   # nothing this run left: the record, all it lists ended, is cleared
    self.assertFalse(Path(oe.pending(USJ)).exists())
    self.assertEqual(self.install()['operation']['cleanup'], 'done')

  def test_a_run_killed_in_the_security_read_leaves_its_state_dir_listed_until_the_child_ends(self):
    oe, gate = ht.openocd_esp(), self.tmp / 'esp-gate'
    child = os.fork()
    if child == 0:   # stands for `hil_test.py install`, SIGKILLed while the security read's child runs
      try:
        with mock.patch.dict(os.environ, {'FAKE_ESP_GATE': str(gate)}), contextlib.redirect_stderr(io.StringIO()):
          self.install()
      finally:
        os._exit(0)
    try:
      ht.wait_for(lambda: Path(f'{gate}.waiting').exists(), 20, 'the security read')
    finally:
      os.kill(child, signal.SIGKILL)
      os.waitpid(child, 0)
    (entry,) = oe.pending(USJ).read()
    self.assertEqual(oe.receipt_kind(entry['receipt']), 'trackedDir')   # listed ahead of the child
    (left,) = ht.outstanding_sessions(self.board)   # the open operation its state dir holds
    self.assertEqual((left['evidence'], ht.receipt_alive(left)), ('receipts', True))
    with self.assertRaisesRegex(ht.CleanupPending, 'clears by itself'):
      ht.refuse_pending(self.board)
    gate.touch()
    ht.wait_for(lambda: not ht.outstanding_sessions(self.board), 20, 'the esptool child proven ended')
    ht.refuse_pending(self.board)
    self.assertFalse(Path(oe.pending(USJ)).exists())

  def test_a_listed_security_state_dir_since_removed_needs_a_reviewed_recovery(self):
    oe = ht.openocd_esp()
    oe.pending(USJ).add([{'receipt': {'stateDir': str(self.tmp / 'run-gone' / 'security-ops'), 'what': 'read_security'}}])
    (left,) = ht.outstanding_sessions(self.board)
    self.assertEqual((left['evidence'], left['cmd'].split(': ')[0]), ('unrecheckable', 'esptool child that cannot be rechecked'))
    self.assertEqual(ht.cleanup_evidence([left]), ([left['receipt']], []))   # recheck_dir's diagnostic as it is
    self.assertFalse(ht.receipt_alive(left))   # names no process: no keeper waits on it
    with self.assertRaisesRegex(ht.CleanupPending, 'not proven ended'):
      ht.refuse_pending(self.board)
    self.assertEqual(oe.pending_main(USJ, 'reviewed recovery: no esptool child runs')[0], 0)
    ht.refuse_pending(self.board)

  def test_a_keeper_held_for_a_listed_receipt_never_written_exits_once_the_record_drops_it(self):
    oe, lock = ht.openocd_esp(), self.tmp / 'build.lock'
    receipt = str(self.work / 'hil_openocd_esp_x' / 'receipt.json')   # its runner SIGKILLed before the first write
    oe.pending(USJ).add([{'receipt': receipt}])
    left = ht.outstanding_sessions(self.board)
    self.assertEqual([(s['evidence'], ht.session_state(s)) for s in left], [('retained', 'unreadable')])
    fh = open(lock, 'w')
    fcntl.flock(fh, fcntl.LOCK_EX)
    kept = ht.keep_build_lock(fh, left)
    self.assertNotIn('inProcess', kept, 'the keeper did not acknowledge its handoff')   # else its pid is ours
    keeper = kept['pid']
    self.addCleanup(end_child, keeper)
    time.sleep(2 * ht.KEEPER_POLL)
    self.assertFalse(flock_free(lock))   # it may still run, unidentified
    self.assertEqual(oe.pending_main(USJ, 'reviewed recovery: no server runs')[0], 0)
    ht.wait_for(lambda: flock_free(lock), 10, 'the keeper exiting by itself')
    self.assertEqual(os.waitpid(keeper, 0)[1], 0)

  def test_an_interrupt_as_the_session_is_listed_is_delivered_once_it_is(self):
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)
    oe = ht.openocd_esp()
    latch = oe.latch

    def signalled(serial, op, what):   # just before the provider lists what the session left
      if op is not None and op.cleanup != 'done':
        os.kill(os.getpid(), signal.SIGTERM)
      return latch(serial, op, what)
    with mock.patch.object(oe, 'latch', signalled), mock.patch.object(oe, 'CLEANUP_TIMEOUT', 0.7), \
         mock.patch.dict(os.environ, {'FAKE_IGNORE_SHUTDOWN': '1'}), self.assertRaises(ht.Interrupted) as cm:
      self.install()
    self.assertEqual(cm.exception.operation.cleanup, 'pending')   # the interrupt carries the listed Operation
    self.assertEqual(getattr(cm.exception, 'evidence', {}).get('operation', {}).get('cleanup'), 'pending')
    left = ht.outstanding_sessions(self.board)
    self.assertEqual(receipts(oe.pending(USJ).read()), [left[0]['receipt']])
    self.assertEqual(([e['evidence'] for e in left], [k['survivors'] for k in self.bat.kept]), (['retained'], [left]))
    self.assertEqual(ht.RUN_LEFT[USJ], ['cleanup pending: ' + left[0]['cmd']])   # kept for the run: no later access

  def test_a_failed_shutdown_leaves_cleanup_pending(self):
    with mock.patch.object(ht.openocd_esp(), 'CLEANUP_TIMEOUT', 0.7):   # the bound the ignored shutdown expires
      self.pending('cleanup pending', FAKE_IGNORE_SHUTDOWN='1')

  def test_a_failed_program_ends_the_session_in_order_and_fails_the_install(self):
    # esp#5: after the three esp setup commands and the first verify, the second segment's verify
    with mock.patch.dict(os.environ, {'FAKE_SCRIPT': json.dumps({'esp#5': 'err:hash mismatch'})}), \
         self.assertRaisesRegex(ht.StepFail, 'the openocd_esp flash failed') as cm:
      self.install()
    self.assertNotIsInstance(cm.exception, ht.CleanupPending)
    self.assertEqual([e['tcl'] for e in self.events() if e.get('tcl') in ('reset run', 'shutdown')], ['reset run', 'shutdown'])
    self.assertEqual((ht.outstanding_sessions(self.board), self.bat.kept), ([], []))

  def test_only_a_clean_exit_with_every_segment_verified_and_read_back_passes(self):
    seg = {'offset': 0, 'program': {'verified': True}, 'readBack': {'match': True}}
    op = mock.Mock(returncode=0, cleanup='done', segments=(seg,), session={'openocd': 'o', 'location': '5-3.4', 'log': 'l'})
    self.assertEqual(ht.judge_openocd_esp(op)['wrote'], ['0x0'])
    for what, over in (('raised after the start', {'returncode': None}), ('cleanup unknown', {'cleanup': 'unknown'}),
                       ('no segments', {'segments': ()}),
                       ('a read-back mismatch', {'segments': (dict(seg, readBack={'match': False}),)})):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'the openocd_esp flash failed'):
        ht.judge_openocd_esp(mock.Mock(**dict(dict(returncode=0, cleanup='done', segments=(seg,), session={}), **over)))

  def test_an_interrupt_while_programming_unwinds_with_the_session_kept_for_cleanup(self):
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)
    real = ht.openocd_esp().flash_openocd_esp

    def signalled(*a, **k):
      sessions = self.tmp / 'flash.img.sessions'
      sigterm_when(lambda: sessions.exists() and 'write_image' in sessions.read_text(), 'the hanging write')
      return real(*a, **k)
    with mock.patch.dict(os.environ, {'FAKE_SCRIPT': json.dumps({'flash#3': 'hang'})}), \
         mock.patch.object(ht, 'OPENOCD_TIMEOUT', 30), mock.patch.object(ht.openocd_esp(), 'flash_openocd_esp', signalled), \
         self.assertRaises(ht.Interrupted) as cm:
      self.install()
    self.assertEqual(cm.exception.operation.cleanup, 'pending')
    left = ht.outstanding_sessions(self.board)
    self.assertEqual(([k['survivors'] for k in self.bat.kept], len(left)), ([left], 1))
    self.assertFalse([e for e in self.events() if 'signal' in e])

  def test_an_interrupt_while_the_server_registers_still_leaves_its_receipt(self):
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)
    oe = ht.openocd_esp()
    start_time = oe.esp_session.start_time

    def signal_at_registration(pid):   # inside the provider's hold, between the spawn and the receipt
      os.kill(os.getpid(), signal.SIGTERM)
      return start_time(pid)
    with mock.patch.object(oe.esp_session, 'start_time', signal_at_registration), self.assertRaises(ht.Interrupted):
      self.install()
    left = ht.outstanding_sessions(self.board)
    self.assertEqual(len(left), 1)
    self.assertEqual([k['survivors'] for k in self.bat.kept], [left])


class EspRig:
  """TinyUF2 and apps/dfu_runtime as the host sees them: who is on the bus, the app partition TinyUF2
  writes from a copied UF2, and the string and DETACH the app answers."""
  def __init__(self, bat, spawn):
    self.bat, self.real_spawn, self.on, self.app, self.copied = bat, spawn, None, {}, []
    self.detach_leaves, self.stale = True, None

  def usb_device(self, vid, pid, serial):
    f = self.bat.f
    want = {'dfu': (f['vid'], f['pid']), 'app': (f['appVid'], f['appPid'])}.get(self.on)
    return '1-2' if (vid, pid) == want and serial == self.bat.b['uid'] else None

  def spawn(self, cmd, log, timeout, cwd=None, **k):
    if cmd[0] == 'mcopy':
      blocks = ht.parse_uf2(Path(cmd[4]).read_bytes())
      self.copied.append(blocks)
      img = bytearray(Path(os.environ['FAKE_ESP_FLASH']).read_bytes())
      for bl in blocks:
        self.app[bl['addr']] = bl['data']
        at = self.bat.b['app'][0] + bl['addr']
        img[at:at + len(bl['data'])] = bl['data']
      Path(os.environ['FAKE_ESP_FLASH']).write_bytes(img)
      # src/msc.c: the copy completes, and TinyUF2 resets, once every block of one numBlocks is written
      if {bl['total'] for bl in blocks} == {len(blocks)} and {bl['no'] for bl in blocks} == set(range(len(blocks))):
        self.on = 'app'
      return 0, ''
    if 'flush' in cmd[3:4]:
      return 0, json.dumps({'ok': True})
    if str(cmd[2]) == ht.agentrc.path_of(ht.USB_DFU):
      if cmd[-1] == 'detach':
        self.on = 'dfu' if self.detach_leaves else 'app'
        return 0, json.dumps({'ok': True, 'interface': 0})
      blk = self.stale or self.app.get(self.bat.nonce_off, b'')
      return 0, json.dumps({'ok': True, 'interface': 0, 'string': f'HIL {blk[12:28].hex()}'})
    code, out = self.real_spawn(cmd, log, timeout, cwd, **k)
    if cmd[0] == 'esptool':
      self.on = 'dfu'   # esptool's hard reset; blank otadata boots the factory app: TinyUF2
    return code, out

  def fat_read(self, dev, name, length, log, offset=0, timeout=None):
    f, size = self.bat.f, self.bat.dfu_flash
    if name == 'INFO_UF2.TXT':
      data = (f'TinyUF2 Bootloader v1\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
              f'Flash Size: 0x{size:08X} bytes').encode()
    else:
      first, total = offset // 512, size // 256
      data = b''.join(struct.pack('<8I', *ht.UF2_MAGIC[:2], ht.UF2_FLAG_FAMILY, 256 * i, 256, i, total, f['family']) +
                      self.app.get(256 * i, b'\xff' * 256) + bytes(220) + struct.pack('<I', ht.UF2_MAGIC[2])
                      for i in range(first, first + length // 512))
    return {'entries': {'CURRENT.UF2': [9, size // 256 * 512]}, 'data': data, 'size': len(data)}


class EspBatteryRun(EspFake):
  """EspBattery.run over the fake esptool session and a fake bus and drive: the plumbing, not the rig."""

  def battery(self):
    bat = ht.EspBattery(self.board, self.facts, self.work)
    rig = EspRig(bat, ht.spawn)
    clock = [0.0]
    for p in (mock.patch.object(ht, 'usb_device', rig.usb_device),
              mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'check_block', lambda d, timeout=None: None),
              mock.patch.object(ht, 'fat_read', rig.fat_read),
              mock.patch.object(ht, 'spawn', rig.spawn),
              mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)),
              mock.patch.object(ht.time, 'monotonic', lambda: clock[0] + 1e-3)):
      p.start()
      self.addCleanup(p.stop)
    files = {**self.files(), **ht.esp_app_chunks(self.tmp / 'b' / ht.esp.APP_UF2, self.facts, self.board),
             **ht.check_blinky(self.tmp / 'b' / ht.esp.BLINKY_UF2, (0, 0x200000), self.facts, self.board['app'][0])}
    return bat, rig, files

  def test_every_step_passes_with_a_fresh_nonce_per_copy(self):
    bat, rig, files = self.battery()
    bat.run(files, 'v1')
    self.assertEqual([x['step'] for x in bat.steps if x['pass']], list(ht.STEPS['esp']))
    ev = {x['step']: x['evidence'] for x in bat.steps}
    self.assertEqual(ev['app-ran']['string'], f'HIL {ev["copy"]["nonce"]}')
    self.assertEqual(ev['recopy']['string'], f'HIL {ev["recopy"]["nonce"]}')
    self.assertNotEqual(ev['copy']['nonce'], ev['recopy']['nonce'])
    self.assertTrue(all(ev['reenter'][k] is True for k in ('detachAcked', 'appLeft', 'dfuCameUp', 'appIntact')))
    self.assertEqual(ev['dfu']['claim'], 'DFU observed')
    for blocks in rig.copied:
      self.assertEqual([(b['no'], b['total']) for b in blocks], [(i, len(blocks)) for i in range(len(blocks))])
      self.assertEqual((blocks[-1]['addr'], blocks[-1]['data'][:8]), (0x1fff00, b'TUF2NONC'))
    self.assertEqual(ev['copy']['writes'][1], {'what': 'nonce block', 'span': ['0x1fff00', '0x200000'],
                                               'blocks': ['0x1f0000', '0x200000']})
    self.assertEqual(ev['copy']['writes'][0]['blocks'][0], '0x0')
    self.assertEqual(set(bat.report_fields()['snapshot']['preserved']), {'nvs', 'ota_1', 'ffat'})
    self.assertTrue(bat.touched)
    snap, prog = self.sessions()[:2]
    self.assertEqual((snap['ops'], snap['args'][-1]), (['md5'] * 3, 'no-reset'))
    self.assertEqual(prog['ops'], ['read'] * 4 + ['md5'] * 3)

  def test_a_failed_or_interrupted_install_keeps_its_snapshot_for_recovery(self):
    def interrupt(*a, **k):
      raise ht.Interrupted('SIGTERM')
    for what, ctx, err in (('read-back', mock.patch.dict(os.environ, {'FAKE_ESP_CORRUPT': '0x410000'}), ht.StepFail),
                           ('interrupted', mock.patch.object(ht, 'esp_verify', interrupt), ht.Interrupted)):
      bat, rig, files = self.battery()
      with self.subTest(what), ctx, self.assertRaises(err):
        bat.run(files, 'v1')
      row = dict(bat.report_fields(), cleanup={'state': 'unknown'})
      self.assertTrue(bat.touched and row['flashStarted'])
      self.assertEqual(ht.report_snapshot(json.loads(json.dumps(row)), self.board['regions']['preserved']), bat.preserved)

  def test_no_bridge_is_untouched_but_a_failed_snapshot_session_is_not(self):
    def no_bridge(uid):
      raise ht.StepFail(f'0 serial ports for bridge {uid}: []')
    for what, patch, touched in (('no bridge', mock.patch.object(ht, 'esp_port', no_bridge), False),
                                 ('session failed', mock.patch.dict(os.environ, {'FAKE_ESP_FAIL': 'No serial data received.'}), True)):
      bat, rig, files = self.battery()
      with self.subTest(what), patch, self.assertRaises(ht.StepFail):
        bat.run(files, 'v1')
      self.assertEqual((bat.touched, bat.report_fields()['snapshot']), (touched, None))

  def test_an_app_on_another_port_keeps_the_paths_out_of_the_detail(self):
    bat, rig, files = self.battery()
    real = rig.usb_device
    rig.usb_device = lambda vid, pid, serial: real(vid, pid, serial) and ('1-3' if rig.on == 'app' else '1-2')
    with mock.patch.object(ht, 'usb_device', rig.usb_device), self.assertRaises(ht.StepFail):
      bat.run(files, 'v1')
    last = bat.steps[-1]
    self.assertEqual((last['step'], last['detail']), ('app-ran', 'the app came up on another USB port than DFU'))
    self.assertEqual((last['evidence']['usb'], last['evidence']['expected']), ('1-3', '1-2'))

  def test_a_stale_nonce_fails_app_ran(self):
    bat, rig, files = self.battery()
    rig.stale = ht.nonce_block(bytes(16))
    with self.assertRaisesRegex(ht.StepFail, "does not report this copy's nonce"):
      bat.run(files, 'v1')
    self.assertEqual(bat.steps[-1]['step'], 'app-ran')

  def test_an_app_that_stays_after_detach_fails_reenter_before_any_readback(self):
    bat, rig, files = self.battery()
    rig.detach_leaves = False
    with self.assertRaisesRegex(ht.StepFail, 'the app leaving the bus'):
      bat.run(files, 'v1')
    ev = bat.steps[-1]['evidence']
    self.assertEqual((bat.steps[-1]['step'], ev.get('detachAcked'), 'failedAt' in ev), ('reenter', True, False))

  def test_a_nonce_block_that_does_not_read_back_fails_at_readback(self):
    bat, rig, files = self.battery()
    real = rig.fat_read
    def fat_read(dev, name, length, log, offset=0, timeout=None):
      if offset:
        rig.app[0x1fff00] = ht.nonce_block(bytes(16))
      return real(dev, name, length, log, offset)
    with mock.patch.object(ht, 'fat_read', fat_read), self.assertRaisesRegex(ht.StepFail, 'nonce block at 0x1fff00'):
      bat.run(files, 'v1')
    self.assertEqual(bat.steps[-1]['evidence']['failedAt'], 'readback')

  def test_cleanup_reinstalls_against_the_run_snapshot_and_leaves_dfu_after_blinky(self):
    bat, rig, files = self.battery()
    bat.run(files, 'v1')
    out = bat.restore(files, 'v1')
    self.assertEqual((out['state'], out['evidence']['preserved'], out['evidence']['copy']),
                     ('blinky copied', 'unchanged since the snapshot before the install', {'blocks': 2}))
    self.assertEqual([(b['addr'], b['data'][:1]) for b in rig.copied[-1]], [(0, b'\xb0'), (0x100, b'\xb1')])
    install, check = self.sessions()[-2:]
    self.assertEqual(install['ops'], ['read'] * 4 + ['md5'] * 3)
    self.assertEqual((check['ops'], check['args'][-1]), (['read'] + ['md5'] * 3, 'hard-reset'))
    self.assertIs(out['evidence']['blinkyReadBack'], True)

  def test_a_restored_blinky_that_is_incomplete_or_cannot_be_read_fails_the_restore(self):
    bat, rig, files = self.battery()
    bat.run(files, 'v1')

    def lose(cmd):
      img, at = bytearray(self.flash.read_bytes()), self.board['app'][0] + 0x100
      img[at:at + 0x100] = b'\xff' * 0x100
      self.flash.write_bytes(img)
    for what, after, why in (('incomplete', lose, 'does not read back as written'),
                             ('unreadable', lambda cmd: os.environ.update(FAKE_ESP_FAIL='no serial data received'),
                              'no serial data received')):
      def spawn(cmd, *a, **k):
        out = rig.spawn(cmd, *a, **k)
        if cmd[0] == 'mcopy':
          after(cmd)
        return out
      with self.subTest(what), mock.patch.dict(os.environ), mock.patch.object(ht, 'spawn', spawn), \
           self.assertRaisesRegex(ht.StepFail, why) as cm:
        bat.restore(files, 'v1')
      self.assertEqual((cm.exception.evidence['copy'], rig.on), ({'blocks': 2}, 'app'))   # though DFU left

  def test_a_preserved_region_changed_by_the_blinky_copy_fails_the_restore(self):
    bat, rig, files = self.battery()
    bat.run(files, 'v1')
    def spill(cmd, *a, **k):
      if cmd[0] == 'mcopy':
        img = bytearray(self.flash.read_bytes())
        img[0x9000] ^= 0xff
        self.flash.write_bytes(img)
      return rig.spawn(cmd, *a, **k)
    with mock.patch.object(ht, 'spawn', spill), self.assertRaisesRegex(ht.StepFail, 'changed by the end of the restore'):
      bat.restore(files, 'v1')

  def test_a_restore_without_a_run_checks_the_preserved_regions_across_its_install(self):
    bat, rig, files = self.battery()
    out = bat.restore(files, 'v1')
    self.assertEqual(out['evidence']['preserved'], 'unchanged since the snapshot before the install')
    self.assertEqual([x['ops'] for x in self.sessions()],
                     [['md5'] * 3, ['read'] * 4 + ['md5'] * 3, ['read'] + ['md5'] * 3])

  def test_a_restore_fails_when_dfu_comes_back_after_blinky(self):
    bat, rig, files = self.battery()
    seen, polls = rig.usb_device, []
    def blip(*a):   # DFU shows again on the third poll of the quiet period
      if polls is not None and rig.on != 'dfu':
        polls.append(1)
        if len(polls) == 3:
          rig.on = 'dfu'
      return seen(*a)
    with mock.patch.object(ht, 'usb_device', blip), self.assertRaisesRegex(ht.StepFail, 'came back after the blinky copy'):
      bat.restore(files, 'v1')
    self.assertEqual(len(polls), 3)

  def test_app_chunks_refusals(self):
    uf2 = self.tmp / 'a.uf2'
    fam = self.facts['family']
    cases = {'a gap': [(0, bytes(256)), (0x200, bytes(256))], 'another family': None,
             'reaching the nonce block': [(256 * i, bytes(256)) for i in range(0x2000)]}
    for what, chunks in cases.items():
      with self.subTest(what):
        uf2.write_bytes(ht.pack_uf2(chunks or [(0, bytes(256))], fam if chunks else 0x1234))
        with self.assertRaises(ht.Refused):
          ht.esp_app_chunks(uf2, self.facts, self.board)

  def test_the_nonce_block_ends_the_app_partition_inside_one_cache_window(self):
    uf2 = self.tmp / 'a.uf2'
    uf2.write_bytes(ht.pack_uf2([(0, bytes(256))], self.facts['family']))
    for size, off in ((0x200000, 0x1fff00), (0x160000, 0x15ff00), (0x151000, None), (0x8000, None)):
      with self.subTest(hex(size)):
        board = dict(self.board, app=(0x10000, 0x10000 + size))
        if off is None:
          with self.assertRaisesRegex(ht.Refused, 'cache window'):
            ht.esp_app_chunks(uf2, self.facts, board)
        else:
          self.assertEqual(ht.esp_app_chunks(uf2, self.facts, board)['nonceOffset'], off)


real_esp_port = ht.esp_port


def ihex(records):
  lines = []
  for kind, addr, data in records:
    rec = bytes([len(data)]) + addr.to_bytes(2, 'big') + bytes([kind]) + data
    lines.append(':' + (rec + bytes([(-sum(rec)) & 0xFF])).hex().upper())
  return '\n'.join(lines + [':00000001FF']) + '\n'


class Images(Tmp):
  def test_hex_extended_address_and_range_checks(self):
    p = self.tmp / 'a.hex'
    p.write_text(ihex([(4, 0, b'\x00\x01'), (0, 0x0000, b'\xaa\xbb')]))   # 0x10000
    data = ht.parse_hex(p)
    self.assertEqual(data, {0x10000: 0xaa, 0x10001: 0xbb})
    lim = (0, 0x9D800)
    self.assertEqual(ht.check_ranges(data, [(0x10000, 0x98000)], lim, 'x'), (0x10000, 0x10002))
    with self.assertRaises(ht.Refused):
      ht.check_ranges(data, [(0, 0x10000)], lim, 'x')
    with self.assertRaises(ht.Refused):
      ht.check_ranges({0x9D7FF: 1, 0x9D800: 1}, [(0, 0x9E000)], lim, 'x')   # one byte over the ceiling
    self.assertEqual(ht.check_ranges({0x9D7FF: 1}, [(0, 0x9E000)], lim, 'x'), (0x9D7FF, 0x9D800))
    with self.assertRaises(ht.Refused):   # one byte under the floor, though inside the allowed span
      ht.check_ranges({0x5FFFFFFF: 1, 0x60000000: 1}, [(0x5FFF0000, 0x60010000)], (0x60000000, 0x60800000), 'x')

  def test_a_bad_checksum_is_refused(self):
    p = self.tmp / 'a.hex'
    p.write_text(':0100000000FE\n')
    with self.assertRaises(ht.Refused):
      ht.parse_hex(p)

  def test_bin_must_be_the_hex_laid_out_from_its_base(self):
    p, b = self.tmp / 'a.hex', self.tmp / 'a.bin'
    p.write_text(ihex([(0, 0, b'\x01\x02'), (0, 4, b'\x05')]))
    b.write_bytes(b'\x01\x02\xff\xff\x05')
    self.assertTrue(ht.hex_matches_bin(ht.parse_hex(p), b, 0))
    self.assertFalse(ht.hex_matches_bin(ht.parse_hex(p), b, 0x60000000))
    b.write_bytes(b'\x01\x02\xff\xff\x06')
    self.assertFalse(ht.hex_matches_bin(ht.parse_hex(p), b, 0))
    p.write_text(ihex([(4, 0, b'\x60\x00'), (0, 0, b'\x01\x02'), (0, 4, b'\x06')]))   # at 0x60000000
    self.assertTrue(ht.hex_matches_bin(ht.parse_hex(p), b, 0x60000000))

  def test_the_install_verifies_each_run_of_the_hex(self):
    p = self.tmp / 'a.hex'
    p.write_text(ihex([(4, 0, b'\x60\x00'), (0, 0, b'\x01\x02\x03')]))   # at 0x60000000
    runs = ht.verify_images(ht.parse_hex(p), self.tmp)
    self.assertEqual([(a, f.read_bytes()) for a, f in runs], [(0x60000000, b'\x01\x02\x03')])
    # lpc55: the BIN zero-fills the gap that the HEX leaves erased
    p.write_text(ihex([(0, 0, b'\x01\x02'), (0, 4, b'\x05')]))
    runs = ht.verify_images(ht.parse_hex(p), self.tmp)
    self.assertEqual([(a, f.read_bytes()) for a, f in runs], [(0, b'\x01\x02'), (4, b'\x05')])

  def test_a_hex_of_more_runs_than_any_build_has_is_refused_before_a_file_is_written(self):
    most = {2 * i: 0 for i in range(ht.MAX_HEX_RUNS)}
    with self.assertRaisesRegex(ht.Refused, f'{ht.MAX_HEX_RUNS + 1} separate runs'):
      ht.verify_images({**most, 2 * ht.MAX_HEX_RUNS: 0}, self.tmp)
    self.assertEqual(list(self.tmp.iterdir()), [])
    self.assertEqual(len(ht.verify_images(most, self.tmp)), ht.MAX_HEX_RUNS)

  def test_embedded_version(self):
    b = self.tmp / 'a.bin'
    b.write_bytes(b'\0junk TinyUF2 Bootloader 0.35.0-1-gabc - tinyusb (x)\r\nModel')
    self.assertEqual(ht.embedded_version(b), '0.35.0-1-gabc - tinyusb (x)')


class Citations(unittest.TestCase):
  CONTRACT = SCRIPT.parent.parent
  # a sentence-final period ends only a capitalized label: "update.md, before running it." is prose
  CITE = re.compile(r'\b(SKILL|commissioning|bench-history|battery|harness|recovery|update)\.md'
                    r'(?:[,:]\s+([A-Z][^,;:)\n]*?(?=\.(?:\s|$))|[^,;:)\n]+?(?=\s*[),;:]))| ([A-Z][\w/-]*))')

  def unresolved(self, text):
    """Citations in text whose label is no heading, bold item label or file name of the page they name."""
    bad = []
    for m in self.CITE.finditer(text):
      page, label = f'{m[1]}.md', (m[2] or m[3]).strip()
      doc = (self.CONTRACT / page).read_text()
      labels = {h.strip() for h in re.findall(r'(?m)^#{2,}\s+(.+)$', doc)}
      labels |= {b.strip().rstrip(':,.') for b in re.findall(r'(?m)^\s*(?:[-*]|\d+\.)\s+\*\*(.+?)\*\*', doc)}
      labels |= set(re.findall(r'[\w-]+(?:\.[\w-]+)+', doc))
      if label.rstrip('.') not in labels:
        bad.append(f'{page}: {label}')
    return bad

  def test_every_citation_of_a_contract_page_names_a_section_it_has(self):
    self.assertEqual(self.unresolved('(SKILL.md, Commissioning) (SKILL.md, Commissioning: Port power) (SKILL.md Roster) '
                                     '(battery.md, Hosted) (harness.md, WCH) (recovery.md, Limits) (update.md, Legacy) '
                                     '(recovery.md, first.) (SKILL.md, pdate.md) SKILL.md, The busy check. Then '
                                     'recovery.md, Missing heading. Then recovery.md, Missing end.'),
                     ['SKILL.md: Commissioning', 'SKILL.md: Commissioning', 'SKILL.md: Roster', 'battery.md: Hosted',
                      'harness.md: WCH', 'recovery.md: Limits', 'update.md: Legacy', 'recovery.md: first.',
                      'SKILL.md: pdate.md', 'recovery.md: Missing heading', 'recovery.md: Missing end'])
    for f in sorted(self.CONTRACT.rglob('*')):
      if f.suffix in ('.py', '.md'):
        with self.subTest(f.relative_to(self.CONTRACT)):
          self.assertEqual(self.unresolved(f.read_text()), [])


class Block(Tmp):
  def test_access_gets_a_bounded_wait(self):
    seen = iter([False, False, True])
    with mock.patch.object(ht.os, 'access', lambda d, m: next(seen)), mock.patch.object(ht.time, 'sleep', lambda s: None), \
         mock.patch.object(ht, 'Path', lambda p: mock.Mock(read_text=lambda: '')):
      ht.check_block('/dev/sdz')
    clock = [0.0]
    with mock.patch.object(ht.os, 'access', lambda d, m: False), \
         mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)), \
         mock.patch.object(ht.time, 'monotonic', lambda: clock[0]), \
         self.assertRaisesRegex(ht.StepFail, 'no read-write access to /dev/sdz within 5s'):
      ht.check_block('/dev/sdz')
    with mock.patch.object(ht.os, 'access', lambda d, m: False), \
         mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)), \
         mock.patch.object(ht.time, 'monotonic', lambda: clock[0]), \
         self.assertRaisesRegex(ht.StepFail, r'within 4\.87s \('):
      ht.check_block('/dev/sdz', 4.873123)   # dfu() passes min(UDEV_TIMEOUT, left())

  def test_a_mounted_drive_is_refused_by_any_alias_and_an_unmounted_one_needs_no_udev_property(self):
    dev = self.tmp.resolve() / 'sdz'   # check_block compares realpaths; TMPDIR may be a symlink
    dev.write_text('')
    alias = self.tmp / 'by-id'
    alias.symlink_to(dev)
    for mounts, refused in ((f'{dev} /media/x vfat rw 0 0\n', True), (f'{alias} /media/x vfat rw 0 0\n', True),
                            ('/dev/sda1 / ext4 rw 0 0\n', False)):
      with self.subTest(mounts), mock.patch.object(ht, 'Path', lambda p: mock.Mock(read_text=lambda: mounts)):
        if refused:
          with self.assertRaisesRegex(ht.StepFail, 'is mounted; refusing raw I/O'):
            ht.check_block(str(dev))
        else:
          ht.check_block(str(dev))


class Fixture(Tmp):
  def setUp(self):
    super().setUp()
    self.facts = dict(LPC_FACTS)
    self.fx = ht.fixture(self.facts, b'n' * 16)

  def test_vector_table_covers_every_vector_and_no_code_sits_inside_it(self):
    fx, img = self.fx, self.fx['image']
    self.assertEqual(fx['table'], 0x200)   # 76 vectors * 4 = 0x130, rounded up to a power of two
    self.assertGreaterEqual(fx['handler'] - self.facts['appStart'], 76 * 4)
    vec = struct.unpack_from(f'<{fx["table"] // 4}I', img)
    self.assertEqual((vec[0], vec[1]), (fx['sp'], fx['handler'] | 1))
    self.assertTrue(all(v == fx['fault'] | 1 for v in vec[2:]))
    self.assertEqual(struct.unpack_from('<HHH', img, fx['table']), (0x3001, 0xE7FD, 0xE7FE))

  def test_the_branch_returns_to_the_handler(self):
    imm11 = 0xE7FD & 0x7FF
    offset = ((imm11 - 0x800 if imm11 & 0x400 else imm11) << 1)
    self.assertEqual(self.fx['handler'] + 2 + 4 + offset, self.fx['handler'])   # b at handler+2, PC reads +4

  def test_a_new_nonce_changes_the_payload(self):
    self.assertNotEqual(ht.fixture(self.facts, b'm' * 16)['image'], self.fx['image'])

  def test_the_fixture_fits_its_app_and_the_flash_to_the_last_byte_of_its_last_block(self):
    facts, (device, limits) = self.facts, next(iter(ht.FLASH_LIMITS.items()))
    end = facts['appStart'] + -(-len(self.fx['image']) // 256) * 256
    def blocks(app_end, flash_end):
      with mock.patch.dict(ht.FLASH_LIMITS, {device: (limits[0], flash_end)}):
        return ht.fixture_uf2({'app': (facts['appStart'], app_end), 'device': device}, facts, b'n' * 16, self.tmp)[3]
    self.assertEqual(blocks(end, end), (end - facts['appStart']) // 256)
    with self.assertRaisesRegex(ht.Refused, f'fixture UF2: address {end - 1:#x} is outside'):
      blocks(end - 1, end)
    with self.assertRaisesRegex(ht.Refused, 'fixture UF2: data .* leaves the flash limits'):
      blocks(end, end - 1)

  def test_uf2_stays_in_the_app_range_and_writes_nothing_into_lib_uf2(self):
    _, uf2 = ht.make_uf2(self.fx['image'], self.facts['appStart'], self.facts['family'], self.tmp)
    blocks = ht.parse_uf2(uf2.read_bytes())
    self.assertTrue(all(b['family'] == self.facts['family'] for b in blocks))
    payload = {b['addr'] + i: x for b in blocks for i, x in enumerate(b['data'])}
    self.assertEqual(ht.check_ranges(payload, [(0x10000, 0x98000)], (0, 0x9D800), 'uf2')[0], 0x10000)
    status = subprocess.run(['git', '-C', str(ROOT / 'lib' / 'uf2'), 'status', '--porcelain', '--untracked-files=all'],
                            capture_output=True, text=True, env={k: v for k, v in os.environ.items()
                                                                 if not k.startswith('GIT_')})
    self.assertEqual(status.stdout, '')


def fat_image():
    img = bytearray(64 * 512)
    struct.pack_into('<HBHB', img, 11, 512, 1, 1, 2)
    struct.pack_into('<H', img, 17, 16)
    struct.pack_into('<H', img, 22, 1)
    img[54:62] = b'FAT16   '
    root = (1 + 2 * 1) * 512
    data = root + 16 * 32
    img[root:root + 11] = b'INFO_UF2TXT'
    struct.pack_into('<HI', img, root + 26, 2, 5)
    img[root + 32:root + 43] = b'CURRENT UF2'
    struct.pack_into('<HI', img, root + 32 + 26, 3, 1024)
    img[data:data + 5] = b'hello'
    struct.pack_into('<HHH', img, 512 + 4, 0xFFFF, 4, 0xFFFF)   # FAT16: cluster 2 ends, 3 -> 4 -> end
    img[data + 512:data + 1024] = b'a' * 512
    img[data + 1024:data + 1536] = b'b' * 512
    return img


def flush_out(code, phase=None, err=None):
  """What the `flush` child prints and exits with."""
  return code, json.dumps({'ok': True} if code == 0 else {'ok': False, 'phase': phase, 'errno': err, 'error': err})


class CopyFlush(Tmp):
  """Battery.copy's flush: a `flush` child that fsyncs this board's node only (#552), judged by its exit."""

  def setUp(self):
    super().setUp()
    bindir = self.tmp / 'bin'
    bindir.mkdir()
    (bindir / 'mcopy').write_text('#!/bin/sh\nexit 0\n')
    (bindir / 'mcopy').chmod(0o755)
    board = self.load(roster(self.tmp))
    self.bat, self.left, self.events = ht.Battery(board, board_facts(board), self.tmp), True, []
    self.bat.usb_path, self.dev = '1-2', self.tmp / 'drive'
    self.dev.write_bytes(bytes(512))

    def usb_device(*a):
      self.events.append('dfu')
      return None if self.left else '1-2'
    for p in (mock.patch.dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}'),
              mock.patch.object(ht, 'confined', lambda cmd, *a: cmd),   # which starts no tool outside /usr
              mock.patch.object(ht, 'block_device', lambda p: str(self.dev)),
              mock.patch.object(ht, 'usb_device', usb_device), mock.patch.object(ht, 'USB_TIMEOUT', 0.5)):
      p.start()
      self.addCleanup(p.stop)

  def copy(self, flush=None):
    spawn = ht.spawn

    def run(cmd, *a, **k):
      r = flush if flush and 'flush' in cmd[3:4] else spawn(cmd, *a, **k)
      self.events.append([str(c) for c in cmd])
      return r
    with mock.patch.object(ht, 'spawn', run):
      return self.bat.copy(self.tmp / 'a.uf2', 3)

  def test_only_this_boards_device_is_flushed_and_awaited_before_dfu_is_checked(self):
    self.assertIs(ht.EspBattery.copy, ht.Battery.copy)
    self.assertEqual(self.copy(), {'blocks': 3})
    mcopy, flush, *dfu = self.events
    self.assertEqual((mcopy[0], flush[3:], set(dfu)), ('mcopy', ['flush', '--dev', str(self.dev)], {'dfu'}))
    self.assertEqual(ht.CHILDREN, [])

  def test_a_device_gone_at_the_flush_open_passes_only_once_dfu_left(self):
    self.dev = self.tmp / 'sdz'   # no node: the real child's open fails ENOENT
    gone = {'exit': ht.FLUSH_GONE, 'phase': 'open', 'errno': 'ENOENT', 'detail': 'device disappeared before flush'}
    self.assertEqual(self.copy()['flush'], gone)
    self.assertEqual(self.copy(flush_out(ht.FLUSH_GONE, 'open', 'ENXIO'))['flush'], dict(gone, errno='ENXIO'))
    self.left = False
    for err in ('ENOENT', 'ENXIO'):
      with self.subTest(err), self.assertRaisesRegex(ht.StepFail, 'disappeared before its flush and the DFU device'):
        self.copy(flush_out(ht.FLUSH_GONE, 'open', err))

  def test_any_other_flush_failure_fails_the_copy_though_dfu_left(self):
    for phase, err in (('open', 'EACCES'), ('fsync', 'EIO')):
      with self.subTest(err), self.assertRaisesRegex(ht.StepFail, 'flushing .* failed') as cm:
        self.copy(flush_out(1, phase, err))
      self.assertEqual(cm.exception.evidence['flush'], {'exit': 1, 'phase': phase, 'errno': err})
    for out in ((1, 'Traceback\n'), (ht.FLUSH_GONE, 'not json\n')):
      with self.subTest(out), self.assertRaisesRegex(ht.StepFail, 'flushing .* failed') as cm:
        self.copy(out)
      self.assertEqual(cm.exception.evidence['flush'], {'exit': out[0], 'tail': [out[1].strip()]})

  def test_the_flush_child_names_its_phase_and_errno(self):
    def flush(dev):
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        code = ht.flush_main(argparse.Namespace(dev=str(dev)))
      return code, json.loads(out.getvalue())
    self.assertEqual(flush(self.dev), (0, {'ok': True}))
    code, res = flush(self.tmp / 'missing')
    self.assertEqual((code, res['phase'], res['errno']), (ht.FLUSH_GONE, 'open', 'ENOENT'))
    for err, want in ((errno.ENXIO, ht.FLUSH_GONE), (errno.EACCES, 1)):
      with self.subTest(err), mock.patch.object(ht.os, 'open', side_effect=OSError(err, os.strerror(err))):
        code, res = flush(self.dev)
      self.assertEqual((code, res['phase'], res['errno']), (want, 'open', errno.errorcode[err]))
    with mock.patch.object(ht.os, 'fsync', side_effect=OSError(errno.EIO, 'Input/output error')):
      code, res = flush(self.dev)
    self.assertEqual((code, res['phase'], res['errno']), (1, 'fsync', 'EIO'))


class ChildJson(Tmp):
  """A helper child succeeds only with exit 0 and a last-line JSON object whose ok is true."""

  def child(self, line, code=0):
    return [sys.executable, '-c', f'import sys; print({line!r}); sys.exit({code})']

  def test_only_ok_true_with_exit_0_passes(self):
    log = self.tmp / 'log'
    self.assertEqual(ht.child_json(self.child('{"ok": true, "x": 1}'), log, 30, 'h')['x'], 1)
    for line, code in (('{}', 0), ('{"ok": 0}', 0), ('{"ok": null}', 0), ('{"error": "transfer failed"}', 0),
                       ('[true]', 0), ('not json', 0), ('{"ok": true}', 1)):
      with self.subTest(line=line, code=code), self.assertRaises(ht.StepFail):
        ht.child_json(self.child(line, code), log, 30, 'h')


class Fat(Tmp):
  def setUp(self):
    super().setUp()
    fds = os.listdir('/proc/self/fd')
    self.addCleanup(lambda: self.assertEqual(len(os.listdir('/proc/self/fd')), len(fds), 'a Fat left its descriptor open'))

  def vol(self, img):
    dev = self.tmp / 'vol'
    dev.write_bytes(bytes(img))
    return str(dev)

  def test_reads_entries_and_a_file_prefix(self):
    with ht.Fat(self.vol(fat_image())) as fat:
      self.assertEqual(fat.entries(), {'INFO_UF2.TXT': (2, 5), 'CURRENT.UF2': (3, 1024)})
      self.assertEqual(fat.file('INFO_UF2.TXT'), (b'hello', 5))
      self.assertEqual(fat.file('CURRENT.UF2', 600)[0], b'a' * 512 + b'b' * 88)

  def test_an_offset_skips_whole_clusters_unread(self):
    fat = self.enterContext(ht.Fat(self.vol(fat_image())))
    reads = []
    real = fat.read
    with mock.patch.object(fat, 'read', lambda off, n: reads.append(off) or real(off, n)):
      self.assertEqual(fat.file('CURRENT.UF2', 100, 512)[0], b'b' * 100)
    self.assertEqual(reads, [fat.root, fat.data + 1024])   # the directory and the one cluster; the FAT was read once
    for off in (100, 1536):
      with self.subTest(off), self.assertRaisesRegex(ValueError, 'not a cluster boundary'):
        fat.file('CURRENT.UF2', 100, off)

  def test_a_readback_reads_each_region_once(self):
    reads, real, out = [], os.pread, io.StringIO()
    with mock.patch.object(ht.os, 'pread', lambda fd, n, off: reads.append(off) or real(fd, n, off)), \
         contextlib.redirect_stdout(out):
      ht.fat_read_main(argparse.Namespace(dev=self.vol(fat_image()), file='CURRENT.UF2', length=600, offset=0))
    self.assertTrue(json.loads(out.getvalue())['ok'])
    root = (1 + 2 * 1) * 512
    self.assertEqual(reads, [0, 512, root, root + 1024, root + 1536])   # boot sector, FAT, root once, two clusters

  def test_malformed_geometry_is_refused(self):
    for what, (off, fmt, v) in {'no sectors per cluster': (13, '<B', 0), 'odd sector size': (11, '<H', 100),
                                'no root entries': (17, '<H', 0), 'three FATs': (16, '<B', 3)}.items():
      img = fat_image()
      struct.pack_into(fmt, img, off, v)
      with self.subTest(what), self.assertRaisesRegex(ValueError, 'geometry'):
        ht.Fat(self.vol(img))

  def test_a_cyclic_or_broken_chain_and_a_short_read_are_errors(self):
    img = fat_image()
    struct.pack_into('<H', img, 512 + 8, 3)   # cluster 4 -> 3: a loop, read until the file's 4 KiB
    struct.pack_into('<I', img, (1 + 2 * 1) * 512 + 32 + 28, 4096)
    with self.assertRaisesRegex(ValueError, 'chain broken'):
      with ht.Fat(self.vol(img)) as fat:
        fat.file('CURRENT.UF2')
    img = fat_image()
    struct.pack_into('<H', img, 512 + 6, 0)   # cluster 3 -> free
    with self.assertRaisesRegex(ValueError, 'chain broken'):
      with ht.Fat(self.vol(img)) as fat:
        fat.file('CURRENT.UF2')
    with self.assertRaisesRegex(ValueError, 'short read'):
      with ht.Fat(self.vol(fat_image()[:3 * 512])) as fat:   # the root dir is cut off
        fat.entries()

  def test_fat_read_runs_in_a_bounded_child_and_reports_errors_as_step_failures(self):
    log = self.tmp / 'log'
    r = ht.fat_read(self.vol(fat_image()), 'CURRENT.UF2', 600, log)
    self.assertEqual((r['data'], r['size'], r['entries']['INFO_UF2.TXT']), (b'a' * 512 + b'b' * 88, 1024, [2, 5]))
    with self.assertRaisesRegex(ht.StepFail, 'not on the volume'):
      ht.fat_read(self.vol(fat_image()), 'NOPE.TXT', 10, log)
    for missing in (self.tmp / 'sdy', self.tmp / 'sdz'):
      with self.assertRaises(ht.StepFail) as cm:
        ht.fat_read(str(missing), 'CURRENT.UF2', 10, log)
      self.assertEqual(str(cm.exception), 'CURRENT.UF2: FileNotFoundError: No such file or directory')   # no node name
      self.assertIn(str(missing), cm.exception.evidence['error'])
    self.assertEqual(ht.CHILDREN, [])


class Spawn(Tmp):
  def setUp(self):
    super().setUp()
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)

  def test_a_signal_right_after_the_child_starts_still_leaves_it_tracked_for_cleanup(self):
    real, launched = subprocess.Popen, []
    self.addCleanup(lambda: [(ht.reap(p), p.wait()) for p in launched])   # reap closes our end of its pipe

    def popen_then_signalled(*a, **k):
      launched.append(real(*a, **k))
      os.kill(os.getpid(), signal.SIGTERM)
      return launched[-1]
    with mock.patch.object(ht.subprocess, 'Popen', popen_then_signalled), \
         self.assertRaisesRegex(ht.Interrupted, 'SIGTERM'):
      ht.spawn([sys.executable, '-c', 'import time; time.sleep(30)'], self.tmp / 'log', 5)
    self.assertEqual(ht.CHILDREN, launched)
    self.assertEqual(ht.settle_children(), [])   # reaped by SIGKILL, not left running
    self.assertIsNotNone(launched[0].poll())
    self.assertEqual(ht.CHILDREN, [])

  def test_a_spawned_childs_stderr_can_go_to_the_log_only(self):
    log = self.tmp / 'log'
    code, out = ht.spawn([sys.executable, '-c', 'import sys; print("out"); print("err", file=sys.stderr)'], log, 5,
                         stderr_to_log=True)
    self.assertEqual((code, out), (0, 'out\n'))
    self.assertIn('err\n', log.read_text())
    self.assertIn('out\n', log.read_text())

  def test_a_kill_reaches_a_grandchild_in_a_process_group_of_its_own(self):
    # as ninja runs JLinkExe: setpgid moves it out of the child's group, not out of its session
    pidfile = self.tmp / 'grandchild'
    code = ('import os, subprocess, sys, time\n'
            'g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0)\n'
            f'open({str(pidfile)!r}, "w").write(str(g.pid)); time.sleep(60)')
    with self.assertRaisesRegex(ht.StepFail, 'timed out'):
      ht.spawn([sys.executable, '-c', code], self.tmp / 'log', 2)
    stat = Path(f'/proc/{pidfile.read_text()}/stat')
    self.assertFalse(stat.exists() and stat.read_text().rsplit(')', 1)[1].split()[0] != 'Z')   # gone, or a zombie
    self.assertEqual(ht.CHILDREN, [])

  def test_a_grandchild_that_outlives_the_kill_stays_tracked_until_it_is_gone(self):
    pidfile = self.tmp / 'grandchild'
    code = ('import subprocess, sys, time\n'
            'g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0)\n'
            f'open({str(pidfile)!r}, "w").write(str(g.pid)); time.sleep(60)')
    kill = os.kill
    spared = lambda pid, sig: None if pidfile.exists() and pid == int(pidfile.read_text()) else kill(pid, sig)   # noqa: E731
    with mock.patch.object(ht.os, 'kill', spared), mock.patch.object(ht, 'KILL_WAIT', 0.5), \
         self.assertRaisesRegex(ht.StepFail, 'timed out'):
      ht.spawn([sys.executable, '-c', code], self.tmp / 'log', 2)
    grandchild = int(pidfile.read_text())

    def end():
      with contextlib.suppress(ProcessLookupError):
        kill(grandchild, signal.SIGKILL)
    self.addCleanup(end)
    with mock.patch.object(ht.os, 'kill', spared), mock.patch.object(ht, 'KILL_WAIT', 0.5):
      stuck = ht.settle_children()   # as cleanup asks after the failed step
    self.assertEqual([x['pid'] for x in stuck], [grandchild])
    self.assertEqual(ht.still_alive(stuck), stuck)
    kill(grandchild, signal.SIGKILL)
    self.assertEqual((ht.settle_children(), ht.CHILDREN), ([], []))

  def test_a_zombie_is_not_a_live_survivor(self):
    p = subprocess.Popen([sys.executable, '-c', 'pass'])
    self.addCleanup(p.wait)
    start = ht.proc_start(p.pid)
    while ht.proc_stat(p.pid):   # exited, not yet waited for
      time.sleep(0.01)
    self.assertTrue(Path(f'/proc/{p.pid}').exists())
    self.assertEqual(ht.still_alive([{'pid': p.pid, 'start': start}]), [])

  def test_a_legacy_reports_container_is_gone_only_once_docker_settles_on_none_and_its_launchers_are_gone(self):
    """#580: no runner makes a container any more, but a report from one that did may name one. A create still in
    flight when that runner died may land after the first empty listing; the name is gone only once docker has listed
    it no more for CONTAINER_SETTLE, and never while a process of the same report lives."""
    name, listings, calls = 'tinyuf2-hil-b', [], []

    def run(cmd, **k):
      calls.append(cmd[:2])
      out = listings.pop(0) if cmd[1] == 'ps' and listings else ''
      return subprocess.CompletedProcess(cmd, 0, out, '')
    launcher = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    self.addCleanup(lambda: (launcher.kill(), launcher.wait()))
    live = {'pid': launcher.pid, 'start': ht.proc_start(launcher.pid), 'cmd': 'docker start -a ' + name}
    with mock.patch.object(ht.cb.subprocess, 'run', run), mock.patch.object(ht.cb, 'CONTAINER_SETTLE', 0.3), \
         mock.patch.object(ht.cb, 'CONTAINER_GONE_WAIT', 5):
      listings[:] = ['', 'c0ffee\n']   # absent once, then the delayed create lands
      self.assertEqual(ht.still_alive([{'container': name}]), [])
      self.assertGreaterEqual(calls.count(['docker', 'rm']), 3)   # removed again once it landed, then settled
      self.assertEqual(listings, [])
      calls.clear()
      self.assertEqual(ht.still_alive([live, {'container': name}]), [live, {'container': name}])
      self.assertEqual(calls, [])   # not even looked at while its launcher lives
    with mock.patch.object(ht.cb, 'container_left', lambda n: f'; container {n} still exists: docker rm -f {n}'):
      self.assertEqual(ht.still_alive([{'container': name}]), [{'container': name}])

  def test_cleanup_tracks_no_container(self):
    p = mock.Mock(pid=1, args=['esptool'])
    with mock.patch.object(ht, 'CHILDREN', [p]), mock.patch.object(ht, 'reap', lambda q: ht.CHILDREN.remove(q) or []), \
         mock.patch.object(ht.subprocess, 'run', mock.Mock(side_effect=AssertionError('no docker in cleanup'))):
      self.assertEqual(ht.settle_children(), [])
    self.assertFalse(hasattr(ht, 'CONTAINERS'))

  def test_a_timed_out_childs_output_so_far_is_in_the_log(self):
    log = self.tmp / 'log'
    with self.assertRaisesRegex(ht.StepFail, f'^{re.escape(Path(sys.executable).name)} timed out after 2s$'):
      ht.spawn([sys.executable, '-c', 'import time; print("partial", flush=True); time.sleep(30)'], log, 2)
    self.assertIn('partial\n', log.read_text())

  def test_an_interrupted_childs_output_so_far_is_in_the_log(self):
    log, ready = self.tmp / 'log', self.tmp / 'ready'
    self.addCleanup(lambda: [ht.reap(p) for p in list(ht.CHILDREN)])

    def signal_once_printed():
      end = time.monotonic() + 10
      while not ready.exists() and time.monotonic() < end:
        time.sleep(0.01)
      time.sleep(0.5)   # for communicate to read it
      os.kill(os.getpid(), signal.SIGTERM)
    signaller = threading.Thread(target=signal_once_printed)
    signaller.start()
    self.addCleanup(signaller.join)
    with self.assertRaisesRegex(ht.Interrupted, 'SIGTERM'):
      ht.spawn([sys.executable, '-c', f'import time; print("partial", flush=True); open({str(ready)!r}, "w"); '
                'time.sleep(30)'], log, 20)
    self.assertEqual(len(ht.CHILDREN), 1)   # left for cleanup's reap, as before
    self.assertIn('partial\n', log.read_text())

  def test_registering_leaves_the_childs_signal_mask_alone(self):
    code, out = ht.spawn(['grep', 'SigBlk', '/proc/self/status'], self.tmp / 'log', 5)
    self.assertEqual(code, 0, out)
    self.assertFalse(int(out.split()[1], 16) & (1 << (signal.SIGTERM - 1)), out)


def sigterm_when(ready, what):
  """SIGTERM this process from a thread once ready() holds: the interruption lands where the test means it to, with
  no fixed delay to outwait."""
  def go():
    with contextlib.suppress(ht.StepFail):
      ht.wait_for(ready, 10, what)
      os.kill(os.getpid(), signal.SIGTERM)
  threading.Thread(target=go, daemon=True).start()


class FlashProvider(Tmp):
  """The runner's use of agentrc's flash provider: its loading, the run= adapter over spawn, the one J-Link flash
  script, and sessions and resets through its primitives."""

  def test_the_selected_provider_loads_once_and_a_missing_or_incomplete_one_is_refused(self):
    self.assertIs(ht.provider(), ht.provider())
    self.assertEqual(Path(ht.provider().__file__), Path(ht.agentrc.path_of(ht.FLASH_PROVIDER)))
    for what, path, api in (('missing', 'skills/hil/scripts/none.py', ht.PROVIDER_API),
                            ('incomplete', ht.FLASH_PROVIDER, ht.PROVIDER_API + ('flash_everything',))):
      with self.subTest(what), mock.patch.object(ht, 'PROVIDER', []), mock.patch.object(ht, 'FLASH_PROVIDER', path), \
           mock.patch.object(ht, 'PROVIDER_API', api), self.assertRaises(ht.Refused):
        ht.provider()
    with mock.patch.object(ht, 'PROVIDER', []), \
         mock.patch.object(ht.agentrc, 'identity', side_effect=ImportError('no usable agentrc at x')), \
         self.assertRaisesRegex(ht.Refused, 'no usable agentrc at x'):
      ht.provider()

  def test_an_agentrc_script_is_one_module_whatever_its_name_and_only_its_closure_loads(self):
    core = ht.report_core()
    self.addCleanup(sys.modules.pop, 'tinyuf2_again', None)
    self.assertIs(ht.agentrc.load(ht.REPORT_CORE, 'tinyuf2_again'), core)
    self.assertIs(sys.modules['tinyuf2_again'], core)
    with self.assertRaisesRegex(ImportError, 'skills/hil/scripts/hil_tt.py is not in the agentrc closure this process'):
      ht.agentrc.load('skills/hil/scripts/hil_tt.py', 'tinyuf2_outside')
    self.assertNotIn('tinyuf2_outside', sys.modules)

  def test_a_report_core_without_what_the_runner_calls_is_refused_at_load(self):
    core = ht.report_core()
    with mock.patch.object(ht, 'CORE', []), \
         mock.patch.object(core, 'roster_identity'), self.assertRaisesRegex(ht.Refused, "lacks \\['roster_identity'\\]"):
      del core.roster_identity   # the patch restores it
      ht.report_core()

  def test_a_provider_command_is_an_argv_and_a_shell_string_is_refused(self):
    self.assertEqual(ht.command_argv(['JLinkExe', '-USB', 1]), ['JLinkExe', '-USB', '1'])
    for cmd in ('JLinkExe -USB 1', b'JLinkExe'):
      with self.subTest(cmd), self.assertRaises(TypeError):
        ht.command_argv(cmd)

  def test_the_adapter_returns_exit_output_and_a_timeouts_transcript_so_far(self):
    run, log = ht.tool_runner(self.tmp / 'hil.log'), self.tmp / 'hil.log'
    r = run(['printenv', 'FOO'], env={'FOO': 'bar'}, timeout=10)
    self.assertEqual((r.returncode, r.stdout), (0, 'bar\n'))
    self.assertEqual(run([sys.executable, '-c', 'import sys; sys.exit(3)'], timeout=10).returncode, 3)
    r = run([sys.executable, '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGSEGV)'], timeout=10)
    self.assertEqual(r.returncode, -signal.SIGSEGV)   # executed directly: a crash keeps its signal
    r = run([sys.executable, '-c', 'import time; print("so far", flush=True); time.sleep(30)'], timeout=1)
    self.assertEqual((r.returncode, r.stdout, ht.CHILDREN), (124, 'so far\n', []))
    op = ht.provider().Operation([ht.provider().Attempt(r.args, None, r, None, 'unknown', None)])
    self.assertEqual(op.attempts[0].kind, 'timed_out')
    self.assertIn('so far', log.read_text())

  def test_the_adapter_reports_cleanup_done_only_once_nothing_of_the_tools_session_is_left(self):
    run = ht.tool_runner(self.tmp / 'hil.log')
    self.assertEqual(run([sys.executable, '-c', 'pass'], timeout=10).cleanup, 'done')
    self.assertEqual(run([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=1).cleanup, 'done')   # reaped
    # a process the tool started, its stdout closed, outlives the tool: tracked for cleanup, never called done
    bg = 'import subprocess, sys; subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)'
    self.addCleanup(ht.settle_children)
    r = run([sys.executable, '-c', bg], timeout=10)
    self.assertEqual((r.returncode, r.cleanup, len(ht.CHILDREN)), (0, 'unknown', 1))
    self.assertEqual(ht.settle_children(), [])
    self.assertEqual(ht.CHILDREN, [])
    op = ht.provider().flash_esptool({'args': ''}, chip='esp32s3', port='/dev/null', flash_args='0x0 a.bin', cwd=str(self.tmp),
                                     timeout=5, run=lambda cmd, cwd, env, timeout: run([sys.executable, '-c', 'pass'], timeout=5))
    self.assertEqual(op.cleanup, 'done')

  def test_an_interrupted_tool_is_recorded_interrupted_with_its_output_and_left_for_cleanup(self):
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)
    self.addCleanup(ht.settle_children)
    # ready once the tracked child's output reached communicate's own buffer, not once spawn logged its command line
    sigterm_when(lambda: any(b'hi\n' in b''.join(getattr(p, '_fileobj2output', {}).get(p.stdout, []))
                             for p in list(ht.CHILDREN)), "the tool's output captured")
    with self.assertRaises(ht.Interrupted) as e:
      ht.provider().run_jlink_commands({'uid': '1'}, ['h'], interface='SWD', speed='4000', autoconnect=True, device='d',
                                        timeout=10, workdir=self.tmp, run=lambda cmd, timeout: ht.tool_runner(
                                          self.tmp / 'log')([sys.executable, '-c', 'import time; print("hi", flush=True); '
                                                             'time.sleep(30)'], timeout=timeout))
    a = e.exception.operation.attempts[-1]
    self.assertEqual((a.kind, a.result.stdout, len(ht.CHILDREN)), ('interrupted', 'hi\n', 1))

  def test_the_providers_jlink_flash_script_is_the_record_targets(self):
    # option B: one script for both projects; the CMake target's (check_build's flash_binding fixture) must not drift
    hexp, seen = '/b/tinyuf2.hex', []
    op = ht.provider().flash_jlink({'uid': '000801012283', 'args': '-device MIMXRT1011DAE5A'}, hexp, timeout=5,
                                   run=lambda cmd, timeout: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, '', ''))
    self.assertEqual(op.attempts[0].script, JLINK_TARGET_SCRIPT.format(hex=hexp) + '\n')
    argv = ht.command_argv(seen[0])
    pairs = lambda a: sorted(zip(a[1:-2:2], a[2:-2:2]))   # noqa: E731   flag, value
    self.assertEqual((argv[0], argv[-2], pairs(argv)), ('JLinkExe', '-CommandFile', pairs(JLINK_TARGET_ARGV)))

  def test_sessions_and_resets_go_through_the_providers_primitives_with_tinyuf2s_profile(self):
    seen = []

    def spawn(cmd, log, timeout, cwd=None, **k):
      seen.append((list(cmd), Path(cmd[-1]).read_text(), timeout))
      return 0, f'J-Link>w4 E000ED0C 05FA0004\n{JLINK_CONNECT}Writing 05FA0004 -> E000ED0C\n'
    probe = ht.Probe(jlink_board('7', 'stm32f411ve'), self.tmp, self.tmp / 'log')
    with mock.patch.object(ht, 'spawn', spawn):
      probe.sysreset()
    self.assertEqual(seen[0][0][:-1], ['JLinkExe', '-USB', '7', '-device', 'Cortex-M4', '-if', 'SWD', '-speed', '4000',
                                       '-autoconnect', '1', '-NoGui', '1', '-ExitOnError', '1', '-CommandFile'])
    self.assertEqual(seen[0][1:], ('w4 E000ED0C 05FA0004\nexit\n', ht.PROBE_TIMEOUT))
    self.assertEqual(Path(seen[0][0][-1]).parent, self.tmp)
    cube, scripts = FakeCube(), []
    cube.on_reset = lambda: None
    stlink = ht.StlinkProbe({'probe': '0023', 'device': 'stm32h563zi', 'entry': {'name': 'stlink', 'uid': '0023'}},
                            self.tmp, self.tmp / 'log')
    with mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: scripts.append(Path(cmd[2]).read_text()) or cube.run(cmd[2])):
      stlink.sysreset()
    self.assertEqual(scripts, ['-c port=SWD sn=0023 mode=HOTPLUG\n-w32 0xE000ED0C 0x05FA0004 -nv\n'])

  def test_before_target_holds_only_when_every_attempt_ended_before_the_target(self):
    probe = ht.Probe(jlink_board('000726129165', 'd'), self.tmp, self.tmp / 'hil.log')
    crash = (-11, 'Connecting to J-Link ...O.K.\nS/N: 726129165\n')
    for what, second, before in (('no probe on the rerun', (1, JLINK_NO_PROBE), True),
                                 ('the rerun reached the target', (1, 'Connecting to target via SWD\nCannot connect to target.\n'),
                                  False)):
      calls = iter([crash, second])
      with self.subTest(what), mock.patch.object(ht, 'JLINK_RETRY_DELAY', 0), \
           mock.patch.object(ht, 'spawn', lambda *a, **k: next(calls)), self.assertRaises(ht.StepFail) as e:
        probe.run(['h'])
      self.assertEqual(e.exception.evidence['beforeTarget'], before)
    self.assertEqual(probe.retried[-1], {'exit': -11, 'commands': ['h']})

  def test_a_crash_whose_session_was_not_proven_ended_is_never_rerun(self):
    probe = ht.Probe(jlink_board('000726129165', 'd'), self.tmp, self.tmp / 'hil.log')
    calls = []

    def spawn(*a, **k):
      calls.append(a)
      ht.CHILDREN.append(None)   # something of its session outlived it: the runner reports cleanup unknown
      return -11, 'Connecting to J-Link ...O.K.\nS/N: 726129165\n'
    self.addCleanup(ht.CHILDREN.clear)
    with mock.patch.object(ht, 'JLINK_RETRY_DELAY', 0), mock.patch.object(ht, 'spawn', spawn), \
         self.assertRaises(ht.StepFail) as e:
      probe.run(['h'])
    self.assertEqual((len(calls), probe.retried), (1, []))
    self.assertIn('cleanup unknown', e.exception.evidence['retryRefused'])


# the CMake target's J-Link command and script, as check_build's flash_binding requires them (test_build.jlink_tree)
JLINK_TARGET_ARGV = ['JLinkExe', '-device', 'MIMXRT1011DAE5A', '-USB', '000801012283', '-ExitOnError', '1', '-NoGui', '1',
                     '-if', 'swd', '-JTAGConf', '-1,-1', '-speed', 'auto', '-CommandFile', '/b/tinyuf2.jlink']
JLINK_TARGET_SCRIPT = 'halt\nloadfile {hex}\nr\ngo\nexit'

CONTENDER = """
import fcntl, json, os, sys, time
with open(sys.argv[1], 'a') as f:
  print('waiting', flush=True)
  fcntl.flock(f, fcntl.LOCK_EX)
  pid = int(open(sys.argv[2]).read()) if os.path.exists(sys.argv[2]) else None
  alive = pid is not None and os.path.exists(f'/proc/{pid}') and open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[0] != 'Z'
  print(json.dumps({'at': time.monotonic(), 'childAlive': alive}), flush=True)
"""


class BuildLockLifetime(Tmp):
  """#579: a flash keeps its build dir's lock until every child it started has ended, against a real contender."""

  def setUp(self):
    super().setUp()
    board = self.load(roster(self.tmp))
    self.bat = ht.Battery(board, board_facts(board), self.tmp)
    self.root = self.tmp / 'build'
    self.root.mkdir()
    self.flash = {'root': self.root, 'sha256': {}}
    self.pidfile = self.tmp / 'child.pid'
    self.addCleanup(ht.settle_children)

  def child(self, body):
    return [sys.executable, '-c', f'import os, sys, time; open({str(self.pidfile)!r}, "w").write(str(os.getpid())); {body}']

  def contender(self):
    c = subprocess.Popen([sys.executable, '-c', CONTENDER, str(ht.cb.build_lock_file(self.root)), str(self.pidfile)],
                         stdout=subprocess.PIPE, text=True)
    self.addCleanup(lambda: (c.kill(), c.wait(), c.stdout.close()))
    self.assertEqual(c.stdout.readline().strip(), 'waiting')
    return c

  def flash_with(self, body, timeout=10):
    def op(run):
      self.contended = self.contender()   # started while the tool runs, the lock already held
      return one_attempt(run(self.child(body), timeout=timeout))
    return self.bat.flash_target(self.flash, op, lambda code, out: {'exit': code}, lambda code, out: False, 'tool', timeout)

  def acquired(self):
    got = json.loads(self.contended.stdout.readline())
    return got, time.monotonic()

  def test_success_releases_the_lock_once_the_tool_has_exited(self):
    self.assertEqual(self.flash_with('time.sleep(0.5)')['exit'], 0)
    got, _ = self.acquired()
    self.assertFalse(got['childAlive'])

  def test_a_timeout_kills_the_tool_before_the_lock_goes(self):
    with self.assertRaisesRegex(ht.StepFail, 'timed out after 1s'):
      self.flash_with('time.sleep(30)', timeout=1)
    self.assertFalse(self.acquired()[0]['childAlive'])

  def test_an_interruption_reaps_the_tool_inside_the_lock(self):
    handler = signal.signal(signal.SIGTERM, ht.on_signal)
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
    self.addCleanup(signal.signal, signal.SIGTERM, handler)
    sigterm_when(lambda: self.pidfile.exists() and self.pidfile.read_text(), 'the tool running under the lock')
    with self.assertRaises(ht.Interrupted):
      self.flash_with('time.sleep(30)')
    self.assertEqual(ht.CHILDREN, [])
    self.assertFalse(self.acquired()[0]['childAlive'])

  def outlived(self, late):
    """reap as if `late` were a member of the child's session that outlived SIGKILL: the child stays tracked."""
    real = ht.reap

    def reap(p):
      left = real(p) + [late.pid]
      if p not in ht.CHILDREN:
        ht.CHILDREN.append(p)
      return left
    return mock.patch.object(ht, 'reap', reap)

  def test_a_survivor_keeps_the_lock_through_a_keeper_until_it_exits(self):
    late = subprocess.Popen(['sleep', '30'], start_new_session=True)   # stands for a child that outlived SIGKILL
    self.addCleanup(lambda: (late.kill(), late.wait()))
    with self.outlived(late), \
         self.assertRaisesRegex(ht.StepFail, 'timed out'):
      self.flash_with('time.sleep(30)', timeout=1)
    kept, = self.bat.kept
    self.assertEqual(([s['pid'] for s in kept['survivors']], kept['buildDir']), ([late.pid], 'build'))
    self.assertNotIn('inProcess', kept['keeper'])
    keeper = kept['keeper']['pid']
    self.addCleanup(lambda: end_child(keeper))
    with open(ht.cb.build_lock_file(self.root), 'a') as f, self.assertRaises(OSError):
      ht.fcntl.flock(f, ht.fcntl.LOCK_EX | ht.fcntl.LOCK_NB)   # the keeper holds it after this process let go
    ready, _, _ = select.select([self.contended.stdout], [], [], 0.3)
    self.assertFalse(ready, 'the contender got the lock while the survivor lived')
    late.kill()
    late.wait()
    self.acquired()   # once the survivor is gone
    ht.wait_for(lambda: ht.proc_stat(keeper) is None, 5, 'the keeper exiting')

  def test_a_flash_that_succeeded_but_left_a_survivor_fails_after_handing_the_lock_to_its_keeper(self):
    late = subprocess.Popen(['sleep', '3'], start_new_session=True)
    self.addCleanup(lambda: (late.kill(), late.wait()))
    left = [ht.survivor(late.pid)]
    with mock.patch.object(ht, 'settle_children', lambda started: list(left)), \
         self.assertRaisesRegex(ht.StepFail, 'children survived SIGKILL') as cm:
      self.flash_with('pass')
    self.assertEqual((cm.exception.evidence['survivors'], self.bat.kept[0]['survivors']), (left, left))
    self.assertEqual(cm.exception.evidence['operation']['attempts'], [{'kind': 'exited', 'exit': 0}])
    self.addCleanup(lambda: end_child(self.bat.kept[0]['keeper']['pid']))
    with open(ht.cb.build_lock_file(self.root), 'a') as f, self.assertRaises(OSError):
      ht.fcntl.flock(f, ht.fcntl.LOCK_EX | ht.fcntl.LOCK_NB)

  def test_a_keeper_that_never_starts_leaves_the_lock_with_this_process(self):
    late = subprocess.Popen(['sleep', '30'], start_new_session=True)
    self.addCleanup(lambda: (late.kill(), late.wait()))
    self.addCleanup(lambda: ([fh.close() for fh, _ in ht.HELD_BUILD], ht.HELD_BUILD.clear()))
    with self.outlived(late), \
         mock.patch.object(ht, 'HOLDER_SCRIPT', self.tmp / 'missing.py'), \
         self.assertRaisesRegex(ht.StepFail, 'timed out'):
      self.flash_with('time.sleep(30)', timeout=1)
    self.assertEqual((self.bat.kept[0]['keeper'], len(ht.HELD_BUILD)), ({'pid': os.getpid(), 'inProcess': True}, 1))
    with open(ht.cb.build_lock_file(self.root), 'a') as f, self.assertRaises(OSError):
      ht.fcntl.flock(f, ht.fcntl.LOCK_EX | ht.fcntl.LOCK_NB)


class Locks(Tmp):
  def setUp(self):
    super().setUp()
    lockdir = self.tmp / 'locks'
    lockdir.mkdir()
    self.helper = pinned_helper(self, lockdir)
    self.lock = self.helper.lock_path(BOARD)

  def holder(self, reason, lock=True):
    p = subprocess.Popen([sys.executable, '-c', HOLDER, self.lock, reason, 'lock' if lock else 'nolock'],
                         stdout=subprocess.PIPE, text=True)
    self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
    self.assertEqual(p.stdout.readline().strip(), 'ready')
    return p

  def test_a_real_manual_hold_is_proven(self):
    p = self.holder('debug session 7')
    ht.manual_holder(self.helper, BOARD, 'debug session 7')
    self.assertTrue(ht.holds_flock(p.pid, self.lock))

  def test_a_live_record_without_the_flock_is_refused(self):
    self.holder('debug session 7', lock=False)
    with self.assertRaisesRegex(ht.Refused, 'no flock'):
      ht.manual_holder(self.helper, BOARD, 'debug session 7')

  def test_another_reason_or_a_protected_one_is_refused(self):
    self.holder('someone else')
    with self.assertRaises(ht.Refused):
      ht.manual_holder(self.helper, BOARD, 'debug session 7')
    with self.assertRaises(ht.Refused):
      ht.manual_holder(self.helper, BOARD, 'hil_test.py')

  def test_survivors_are_identified_against_pid_reuse(self):
    me = {'pid': os.getpid(), 'start': ht.proc_start(os.getpid())}
    self.assertEqual(ht.still_alive([me, dict(me, start=me['start'] + 1), {'pid': 2 ** 22 + 1, 'start': 5}]), [me])


def restore_signals(test):
  """The test's signal mask and handlers put back at its end, after what is pending was dropped."""
  mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
  handlers = {sig: signal.getsignal(sig) for sig in ht.TERM_SIGNALS}

  def unblock():   # run_board and a manual operation leave the signals blocked until exit
    for sig in ht.TERM_SIGNALS:
      signal.signal(sig, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    for sig, h in handlers.items():
      signal.signal(sig, h)
  test.addCleanup(unblock)


class BoardRun(Tmp):
  """run_board over a pinned helper and a fake battery."""

  def setUp(self):
    super().setUp()
    restore_signals(self)
    self.helper = pinned_helper(self, self.tmp / 'locks')
    self.board = self.load(roster(self.tmp))
    self.facts = board_facts(self.board)
    self.args = mock.Mock(build_record='rec.json', fail_at=None, try_reentry=None, update_record=None, lock_wait=0,
                          ci_state_root=None, done_marker=None, started_marker=None)
    for p in (mock.patch.object(ht, 'verify_record', lambda *a: ({'hex': 'x.hex', 'bin': 'x.bin'}, {'version': 'v'})),
              mock.patch.object(ht, 'parse_hex', lambda p: {0: 1}),
              mock.patch.object(ht, 'hex_matches_bin', lambda d, b, base: True),
              mock.patch.object(ht, 'check_jlink', lambda: None),
              mock.patch.object(ht, 'check_bootloader_bin', lambda *a: None),
              mock.patch.object(ht, 'probe_busy', lambda b: []),   # not the host's J-Link tools: tests patch their own
              mock.patch.object(ht, 'prove_confinement', lambda log: None),   # a hosted runner may have no landlock
              mock.patch.object(ht.shutil, 'which', lambda t: '/usr/bin/' + t)):
      p.start()
      self.addCleanup(p.stop)

  def failures(self):
    """The board's open failed cleanups, oldest first."""
    return self.helper.open_cleanup_failures(BOARD)

  def run_board(self, battery_run, cleanup_error=None):
    cleaned = []

    def fake_restore(*a, **k):
      cleaned.append(True)
      if cleanup_error:
        raise cleanup_error
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}
    with mock.patch.object(ht.Battery, 'run', battery_run), mock.patch.object(ht.Battery, 'restore', fake_restore):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    return row, code, cleaned


def touches(bat, files, version):
  bat.touched = True


def fails_after_touching(bat, files, version):
  bat.touched = True
  bat.step('app-ran', lambda: (_ for _ in ()).throw(ht.StepFail('pc not in the loop')))


class LegacyMark(BoardRun):
  """The pending mark an older tinyuf2 left, migrated at the take: reported and logged, refusing only a live session."""

  def setUp(self):
    super().setUp()
    self.mark = self.helper.PendingSessions(BOARD, ht.PENDING_KIND)
    p = subprocess.Popen(['true'])
    p.wait()
    self.dead = p.pid

  def receipt(self, name, **rec):
    """A session receipt at a path, as hil_openocd_esp writes it: by default its server gone without the reviewed end."""
    path = self.tmp / name / 'receipt.json'
    path.parent.mkdir()
    path.write_text(json.dumps({'tool': 'hil_openocd_esp', 'pid': self.dead, 'startTime': '1', 'closed': False, **rec}))
    return str(path)

  def test_an_unresolved_session_is_reported_and_logged_once_never_refused(self):
    r = self.receipt('old')
    self.mark.add([{'cmd': 'openocd', 'receipt': r}])
    for _ in range(2):
      row, code, cleaned = self.run_board(touches)
      self.assertEqual((code, row['legacyPending'], cleaned), (0, [r], [True]))
    (failure,) = self.failures()   # its restore resolves nothing: the session is not proven ended
    self.assertEqual(failure['retained'], [r])
    self.assertEqual([e['receipt'] for e in self.mark.read()], [r])   # kept until it is

  def test_a_live_session_still_refuses(self):
    server = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    self.addCleanup(lambda: (server.kill(), server.wait()))
    r = self.receipt('live', pid=server.pid, startTime=str(ht.proc_start(server.pid)))
    self.mark.add([{'cmd': 'openocd', 'receipt': r}])
    row, code, cleaned = self.run_board(touches)
    self.assertEqual((code, row['locked'], row['pendingSessions'], cleaned), (2, True, [r], []))
    self.assertEqual((self.helper.record_state(BOARD)[0], self.failures()), ('empty', []))   # released, nothing logged
    self.helper.flock_nb(BOARD).close()

  def test_a_session_end_proved_lets_a_passing_restore_resolve_it_and_clearing_resolves_nothing(self):
    r = self.receipt('old')
    self.mark.add([{'cmd': 'openocd', 'receipt': r}])
    self.run_board(touches)
    Path(r).write_text(json.dumps(dict(json.loads(Path(r).read_text()), closed=True, cleanup='done')))   # `end`
    row, code, cleaned = self.run_board(lambda bat, files, version: None)   # untouched: no restore
    self.assertEqual((code, 'legacyPending' in row, Path(self.mark).exists()), (0, False, False))
    self.assertEqual(len(self.failures()), 1)   # the mark gone, its failure still open
    row, code, cleaned = self.run_board(touches)
    self.assertEqual((code, self.failures()), (0, []))

  def test_an_in_memory_or_unreadable_receipt_stays_unresolved(self):
    record = {'tool': 'hil_openocd_esp', 'pid': self.dead, 'startTime': '1', 'closed': False}
    unreadable = self.receipt('torn')
    Path(unreadable).write_text('{')
    self.mark.add([{'cmd': 'openocd', 'receipt': record}, {'cmd': 'openocd', 'receipt': unreadable}])
    for _ in range(2):
      row, code, cleaned = self.run_board(touches)
      self.assertEqual((code, row['legacyPending'], cleaned), (0, [record, unreadable], [True]))
    (failure,) = self.failures()
    self.assertEqual(failure['retained'], [record, unreadable])
    self.assertIn('stays open', '; '.join(row['lock']['restoreNotes']))


class RunBoard(BoardRun):
  """The state machine around the battery: who cleans up, and how the board's lock ends."""

  def test_pass_cleans_up_and_releases(self):
    row, code, cleaned = self.run_board(touches)
    self.assertEqual((code, row['pass'], cleaned, row['lock']['released']), (0, True, [True], True))
    self.assertEqual(self.failures(), [])
    self.helper.flock_nb(BOARD).close()

  def test_an_update_record_runs_the_update_battery_and_cleans_up_after_it(self):
    self.args.update_record, self.args.fail_at = 'variant.json', 'interrupt'
    ran = []

    def update(bat, files, version):
      ran.append(files['update'])
      bat.touched = True
      bat.step('interrupt', lambda: {})
    admit = lambda rec, board, facts, workdir, files, fw: ({'variant': rec}, {'variant': {'buildRecord': rec}})  # noqa: E731
    with mock.patch.object(ht, 'admit_update', admit), mock.patch.object(ht.Battery, 'run_update', update):
      row, code, cleaned = self.run_board(lambda *a: self.fail('the app battery ran'))
    self.assertEqual((code, ran, row['update'], cleaned), (1, [{'variant': 'variant.json'}],
                                                          {'variant': {'buildRecord': 'variant.json'}}, [True]))
    self.assertIn('--fail-at interrupt', row['detail'])

  def test_a_failed_step_followed_by_a_proven_restore_ends_restored_and_resolves_earlier_failures(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='an earlier failure')

    row, code, cleaned = self.run_board(fails_after_touching)
    self.assertEqual((code, row['pass'], cleaned, row['lock']['released']), (1, False, [True], True))
    self.assertEqual((row['previousCleanupFailure']['detail'], self.failures()), ('an earlier failure', []))

  def test_an_interrupted_battery_whose_cleanup_restored_the_board_ends_restored(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='an earlier failure')
    signal.signal(signal.SIGTERM, ht.on_signal)

    def interrupted(bat, files, version):
      bat.touched = True
      os.kill(os.getpid(), signal.SIGTERM)
      self.fail('the signal did not interrupt the battery')
    row, code, cleaned = self.run_board(interrupted)
    self.assertEqual((code, row['pass'], cleaned, row['cleanup']['pass']), (1, False, [True], True))
    self.assertIn('Interrupted: interrupted by SIGTERM', row['detail'])
    self.assertEqual((self.failures(), self.helper.record_state(BOARD)[0]), ([], 'empty'))   # aborted, never a failure

  def test_an_interrupt_once_the_take_was_done_ends_it_clean(self):
    real, calls = ht.signals, []

    @contextlib.contextmanager
    def signalled_on_leaving(how):   # the take's unblocked window ends with a signal, the board taken
      with real(how):
        yield
      calls.append(how)
      if len(calls) == 1:
        raise ht.Interrupted('interrupted by SIGTERM')
    with mock.patch.object(ht, 'signals', signalled_on_leaving):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['locked'], row['ran'], cleaned), (1, True, False, []))
    self.assertEqual((self.helper.record_state(BOARD)[0], self.failures()), ('empty', []))   # nothing logged
    self.helper.flock_nb(BOARD).close()

  def test_a_signal_between_the_take_and_its_exit_registration_still_ends_the_task_clean(self):
    # a real SIGTERM after BoardTask.__enter__ returned, before ExitStack registered its __exit__
    previous = signal.signal(signal.SIGTERM, ht.on_signal)
    self.addCleanup(signal.signal, signal.SIGTERM, previous)
    fired = []

    def tracer(frame, event, arg):
      if event == 'call' and frame.f_code.co_name == '_push_cm_exit' and not fired and \
         type(frame.f_locals.get('cm')).__name__ == 'BoardTask':
        fired.append(1)
        os.kill(os.getpid(), signal.SIGTERM)
    sys.settrace(tracer)
    try:
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    finally:
      sys.settrace(None)
    self.assertEqual((fired, code, row['locked'], cleaned), ([1], 1, True, []))
    self.assertEqual((row['lock']['endedCleanly'], row['lock']['released']), (True, True))
    self.assertEqual((self.helper.record_state(BOARD)[0], self.failures()), ('empty', []))   # nothing logged
    self.helper.flock_nb(BOARD).close()

  def test_a_bypassed_lock_logs_a_failed_cleanup_and_resolves_nothing(self):
    self.args.fail_at = 'cleanup'
    with mock.patch.dict(os.environ, {'HIL_NO_BOARD_LOCK': '1'}):
      row, code, _ = self.run_board(touches)
      self.assertEqual((code, row['lock']['bypassed'], row['lock']['released']), (4, True, False))
      (failure,) = self.failures()
      self.assertEqual((failure['detail'], failure['how']), (row['cleanup']['detail'], 'ended-failed'))
      self.args.fail_at = None
      row, code, cleaned = self.run_board(touches)
    self.assertEqual((code, cleaned, len(self.failures())), (0, [True], 1))
    self.assertIn('bypassed', '; '.join(row['lock']['restoreNotes']))
    self.assertFalse(Path(self.helper.lock_path(BOARD)).exists())   # no flock was ever taken

  def test_an_untouched_board_is_not_cleaned_up(self):
    def fail(bat, files, version):
      raise ht.StepFail('probe not found')
    row, code, cleaned = self.run_board(fail)
    self.assertEqual((code, cleaned, row['cleanup']), (1, [], {'pass': True, 'state': 'untouched', 'evidence': {}}))
    self.assertEqual({k: row['lock'][k] for k in ('taken', 'released', 'endedCleanly', 'failureLogged')},
                     {'taken': True, 'released': True, 'endedCleanly': True, 'failureLogged': None})

  def test_a_flock_that_does_not_close_is_exit_4_and_reported_not_released(self):
    opened = []
    acquire = self.helper.acquire_board_lock

    def unclosable(board, *a, **kw):
      fh = acquire(board, *a, **kw)
      opened.append(fh)
      self.addCleanup(type(fh).close, fh)
      fh.close = lambda: (_ for _ in ()).throw(OSError(5, 'EIO'))
      return fh
    with mock.patch.object(self.helper, 'acquire_board_lock', unclosable):
      row, code, _ = self.run_board(touches)
    self.assertEqual((code, row['pass'], row['cleanup']['pass'], row['lock']['taken'], row['lock']['released']),
                     (4, True, True, True, False))
    self.assertIn('lock NOT released', row['lock']['describe'])
    verdict, detail = ht.run_report.verdict(code, {'results': [row]}, BOARD)
    self.assertEqual(verdict, 'blocker')
    self.assertIn(f'{BOARD}: lock NOT released', detail)

  def test_a_record_not_cleared_after_a_passing_cleanup_is_exit_4_with_its_failure_logged(self):
    # the record left behind is the next take's found-left failure
    for battery, verdict, how in ((touches, 'restored', ['ended-failed']),
                                  (lambda *a: None, 'clean', ['found-left', 'ended-failed'])):
      with self.subTest(verdict), mock.patch.object(self.helper, 'clear_record', return_value=False):
        before = len(self.failures())
        row, code, _ = self.run_board(battery)
        self.assertEqual((code, row['pass'], row['cleanup']['pass'], row['lock']['failureLogged']),
                         (4, True, True, True))
        self.assertEqual(self.failures()[-1]['detail'], f'record not cleared after a {verdict} verdict')
        self.assertEqual([f['how'] for f in self.failures()[before:]], how)
        self.assertIn('blocker', ht.run_report.verdict(code, {'results': [row]}, row['board']))

  def test_any_failed_cleanup_releases_the_board_with_the_failure_logged_and_is_exit_4(self):
    for err in (ht.StepFail('verify failed'), ht.Refused('range'), ValueError('parse'), ht.Interrupted('TERM')):
      with self.subTest(type(err).__name__):
        before = len(self.failures())
        row, code, _ = self.run_board(fails_after_touching, cleanup_error=err)
        self.assertEqual((code, row['pass'], row['lock']['released'], row['lock']['failureLogged'],
                          bool(row['lock']['errors'])), (4, False, True, True, False))
        self.assertEqual(len(self.failures()), before + 1)
        last = self.failures()[-1]
        self.assertEqual((last['how'], last['reason'], last['detail'], last['task']['runDir']),
                         ('ended-failed', 'hil_test.py', row['cleanup']['detail'], str(self.tmp)))
        self.helper.flock_nb(BOARD).close()   # no holder: the board is free

  def test_consecutive_failed_cleanups_each_reach_the_battery_and_a_later_restore_resolves_them(self):
    self.args.fail_at = 'cleanup'
    first, code, _ = self.run_board(touches)
    self.assertEqual((code, 'previousCleanupFailure' in first), (4, False))
    second, code, _ = self.run_board(touches)   # never refused: the free board is taken
    self.assertEqual((code, second['previousCleanupFailure']['detail']), (4, first['cleanup']['detail']))
    self.assertEqual(len(self.failures()), 2)
    self.args.fail_at = None
    untouched, code, cleaned = self.run_board(lambda *a: (_ for _ in ()).throw(ht.StepFail('probe not found')))
    self.assertEqual((code, cleaned, untouched['openCleanupFailures'], len(self.failures())), (1, [], 2, 2))
    restored, code, cleaned = self.run_board(touches)   # an untouched run resolved nothing; a restore does
    self.assertEqual((code, cleaned, restored['openCleanupFailures'], self.failures()), (0, [True], 2, []))
    self.assertEqual(restored['lock']['restoreNotes'], [])

  def test_a_restore_resolves_only_failures_whose_own_evidence_ended(self):
    # a survivor of SIGKILL is logged unrecheckable: no later restore proves it ended
    survivor = {'pid': 99, 'start': 7, 'cmd': ['JLinkExe']}
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='left running', receipts=ht.unrecheckable([survivor]))
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='nothing left')
    row, code, _ = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, [f['detail'] for f in self.failures()]), (0, ['left running']))
    self.assertIn('stays open', '; '.join(row['lock']['restoreNotes']))

  def test_a_failed_log_append_is_reported_and_the_board_still_released(self):
    with mock.patch.object(self.helper, '_log_append', side_effect=OSError(28, 'No space left on device')):
      row, code, _ = self.run_board(fails_after_touching, cleanup_error=ht.StepFail('verify failed'))
    self.assertEqual((code, row['lock']['released'], row['lock']['failureLogged']), (4, True, False))
    self.assertIn('No space left on device', row['lock']['describe'])
    self.assertIn('lock released, failure NOT logged in ',
                  ht.run_report.verdict(code, {'results': [row]}, row['board'])[1])
    self.helper.flock_nb(BOARD).close()

  def test_a_snapshot_the_cleanups_install_took_reaches_the_report_when_the_cleanup_fails(self):
    def no_snapshot(bat, files, version):   # the run's snapshot session failed after touching the board
      bat.touched = True
      raise ht.StepFail('snapshot session failed')

    def snapshot_then_fail(bat, *a):
      bat.snap = {'nvs': '0' * 32}
      raise ht.StepFail('read-back failed')
    with mock.patch.object(ht.Battery, 'report_fields', lambda bat: {'snapshot': getattr(bat, 'snap', None)}), \
         mock.patch.object(ht.Battery, 'run', no_snapshot), mock.patch.object(ht.Battery, 'restore', snapshot_then_fail):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    self.assertEqual((code, row['cleanup']['pass'], row['snapshot']), (4, False, {'nvs': '0' * 32}))

  def test_a_step_or_method_of_the_other_flasher_is_refused_before_the_lock(self):
    for attr, val, err in (('fail_at', 'recopy', 'has no step recopy'), ('try_reentry', 'dfu-detach', 're-enters by one of')):
      with self.subTest(val), mock.patch.object(self.args, attr, val), self.assertRaisesRegex(ht.Refused, err):
        ht.run_board(self.args, dict(self.board, reentry=None), self.facts, self.helper, self.tmp)

  def test_fail_at_cleanup_skips_the_restore_and_logs_the_failure(self):
    self.args.fail_at = 'cleanup'
    row, code, cleaned = self.run_board(touches)
    self.assertEqual((code, cleaned, row['lock']['released'], self.failures()[-1]['detail']),
                     (4, [], True, row['cleanup']['detail']))
    self.assertIn('--fail-at cleanup', row['cleanup']['detail'])

  def test_a_cleanup_that_raises_after_the_battery_touched_the_board_is_logged_unrecheckable(self):
    with mock.patch.object(ht, 'settle_children', side_effect=OSError('reap failed')), \
         self.assertRaisesRegex(OSError, 'reap failed'):
      self.run_board(touches)
    last = self.failures()[-1]
    self.assertEqual((last['detail'], last['receipts']),
                     ('cleanup did not finish; then OSError: reap failed',
                      [{'unrecheckable': 'a cleanup that did not finish'}]))
    self.assertRegex(self.helper.resolve_restored(BOARD, [last], evidence='restored')[0], 'stays open')
    self.helper.flock_nb(BOARD).close()   # released

  def test_a_restore_whose_settle_raises_is_no_restoration(self):
    with mock.patch.object(ht, 'settle_children', side_effect=[[], OSError('reap failed'), OSError('reap failed')]), \
         self.assertRaisesRegex(OSError, 'reap failed'):
      self.run_board(touches)
    self.assertEqual(self.failures()[-1]['detail'], 'cleanup did not finish; then OSError: reap failed')
    self.helper.flock_nb(BOARD).close()   # released

  def test_try_reentry_is_for_an_uncommissioned_board_only_and_reports_its_decision(self):
    self.args.try_reentry = 'retained-register'
    with self.assertRaisesRegex(ht.Refused, 'already commissioned'):
      self.run_board(lambda *a: self.fail('ran'))
    self.board['reentry'] = None

    def ok(bat, files, version):
      self.assertEqual((bat.b['reentry'], bat.commissioning), ('retained-register', True))
      bat.touched = True
      bat.steps.append({'step': 'reenter', 'pass': True, 'evidence': {
        'controlBootedApp': True, 'dfuCameUp': True, 'magicConsumed': True}})
    row, code, _ = self.run_board(ok)
    self.assertEqual((code, row['commissioning'], row['reentryDecision']), (0, True, 'retained-register'))

  def test_an_uncommissioned_board_is_refused_before_the_lock(self):
    self.board['reentry'] = None
    with self.assertRaisesRegex(ht.Refused, 'commissioning'):
      self.run_board(lambda *a: self.fail('ran'))
    self.assertFalse(Path(self.helper.lock_path(BOARD)).exists())

  def test_a_signal_during_cleanup_waits_for_it(self):
    def restore_then_signalled(*a, **k):
      os.kill(os.getpid(), signal.SIGTERM)   # blocked until cleanup has ended
      return {'pass': True, 'state': 's', 'evidence': {}}

    signal.signal(signal.SIGTERM, ht.on_signal)
    with mock.patch.object(ht.Battery, 'run', touches), \
         mock.patch.object(ht.Battery, 'restore', restore_then_signalled):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    self.assertEqual((code, row['pass'], row['lock']['released']), (0, True, True))
    self.assertIn('SIGTERM deferred', row['detail'])
    self.helper.flock_nb(BOARD).close()

  def test_a_signal_during_a_take_ends_it_with_a_locked_row(self):
    held = self.helper.acquire_board_lock(BOARD, reason='someone')
    self.addCleanup(held.close)
    signal.signal(signal.SIGTERM, ht.on_signal)
    real = self.helper.acquire_board_lock

    def signalled_while_locking(board, *a, **kw):
      os.kill(os.getpid(), signal.SIGTERM)
      return real(board, *a, **kw)
    with mock.patch.object(self.helper, 'acquire_board_lock', signalled_while_locking):
      row, code, _ = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['locked'], row['ran']), (1, True, False))
    self.assertIn('interrupted by SIGTERM while waiting for the lock', row['detail'])
    self.assertEqual(self.helper.read_record(BOARD)['reason'], 'someone')

  def test_a_stuck_child_is_a_cleanup_failure_with_no_restore_logged_unrecheckable(self):
    stuck = [{'pid': 99, 'start': 7, 'cmd': ['JLinkExe']}]
    with mock.patch.object(ht, 'settle_children', lambda started=(): list(stuck)):
      row, code, cleaned = self.run_board(fails_after_touching)
    self.assertEqual((code, cleaned, row['cleanup']['state'], row['cleanup']['survivors']), (4, [], 'unknown', stuck))
    self.assertEqual(row['cleanup']['detail'], 'StepFail: children survived SIGKILL; no flash may overlap them')
    self.assertEqual(self.failures()[-1]['receipts'], [{'unrecheckable': ['JLinkExe'], 'survivors': [99]}])
    self.run_board(touches)   # a later restore leaves it open: nothing proves the child ended
    self.assertEqual(len(self.failures()), 1)
    self.assertIn('unrecheckable', self.failures()[0]['receipts'][0])

  def test_a_failed_cleanup_keeps_the_restores_flash_evidence_and_its_verdict_names_the_failure(self):
    op = {'operation': {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done',
                        'romRewrite': {'session': '/run/dir', 'failure': 'Failed to get flash maps' + '.' * 400}}}
    left = [{'pid': 99, 'start': 7, 'cmd': ['mcopy']}]
    row, code, _ = self.run_board(touches, cleanup_error=ht.StepFail('DFU never came up', op))
    self.assertEqual((code, row['cleanup']['evidence']), (4, op))
    self.assertIn('DFU never came up', ht.run_report.verdict(code, {'results': [row]}, BOARD)[1])
    settled = iter([[], left])   # before the restore, then its own children
    with mock.patch.object(ht, 'settle_children', lambda started=(): next(settled, [])), \
         mock.patch.object(ht.Battery, 'run', touches), \
         mock.patch.object(ht.Battery, 'restore', lambda *a: {'pass': True, 'state': 'blinky copied', 'evidence': op}):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    self.assertEqual((code, row['cleanup']['pass'], row['cleanup']['survivors'], row['cleanup']['evidence']),
                     (4, False, left, op))
    self.assertIn("'pid': 99", ht.run_report.verdict(code, {'results': [row]}, BOARD)[1])

  def test_a_failed_restore_flash_shows_the_tools_output_in_its_verdict(self):
    build, restore = self.tmp / 'build', ht.Battery.restore
    build.mkdir()
    files = {'hex': build / 'tinyuf2.hex', 'flash': {'root': build, 'sha256': {}}}
    out = 'Connecting to J-Link ...O.K.\nConnecting to target via SWD\nError while programming flash: Programming failed.\n'
    with mock.patch.object(ht, 'spawn', lambda *a, **k: (1, out)), mock.patch.object(ht.Battery, 'run', touches), \
         mock.patch.object(ht.Battery, 'restore', lambda bat, _, version: restore(bat, files, version)):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    self.assertEqual((code, 'operation' in row['cleanup']['evidence']), (4, True))
    # a fixed path: TMPDIR's length would move the verdict's cut
    row['lock']['describe'] = f'{BOARD}: lock released, failure logged in /tmp/locks/{BOARD}.cleanup.jsonl'
    self.assertIn('Programming failed.', ht.run_report.verdict(code, {'results': [row]}, BOARD)[1])

  def test_the_restore_reflashes_through_a_build_lock_this_process_kept_once_its_survivor_ended(self):
    root = self.tmp / 'build'
    self.addCleanup(lambda: ([fh.close() for fh, _ in ht.HELD_BUILD], ht.HELD_BUILD.clear()))

    def restore(*a, **k):   # as flash_target, on the build dir the run's flash used
      ht.take_build_lock(root).close()
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}
    for ended in (True, False):
      with self.subTest(ended=ended):
        late = subprocess.Popen(['sleep', '30'], start_new_session=True)
        self.addCleanup(lambda p=late: (p.kill(), p.wait()))

        def flashed_with_a_survivor(bat, files, version):   # its keeper never started: the lock stays in process
          bat.touched = True
          with mock.patch.object(ht, 'HOLDER_SCRIPT', self.tmp / 'missing.py'):
            ht.keep_build_lock(ht.take_build_lock(root), [ht.survivor(late.pid)])
          if ended:
            late.kill()
            late.wait()
          raise ht.StepFail('children survived SIGKILL')
        with mock.patch.object(ht.Battery, 'run', flashed_with_a_survivor), \
             mock.patch.object(ht.Battery, 'restore', restore), mock.patch.object(ht, 'BUILD_LOCK_WAIT', 0.3):
          row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
        if ended:
          self.assertEqual((code, row['cleanup']['pass'], ht.HELD_BUILD), (1, True, []))
          self.helper.flock_nb(BOARD).close()
        else:   # its survivor alive: the lock stays kept, the restore cannot flash and the failure is logged
          self.assertEqual((code, row['lock']['released'], len(ht.HELD_BUILD)), (4, True, 1))
          self.assertIn('is in use by a build or another flash', row['cleanup']['detail'])
          self.assertFalse(flock_free(ht.cb.build_lock_file(root)))

  def test_a_session_left_running_is_cleanup_pending_never_reaped_and_logged_retained(self):
    server = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    self.addCleanup(lambda: (server.kill(), server.wait()))
    receipt = self.tmp / 'hil_openocd_esp_x' / 'receipt.json'
    self.board = dict(self.board, routes={'openocd_esp': {'flasher': ROUTE['flasher'], 'pending': False}})

    def fail(bat, files, version):   # as flash_openocd_esp leaves it: its receipt open, its server alive, listed
      bat.touched = True
      receipt.parent.mkdir()
      receipt.write_text(json.dumps({'tool': 'hil_openocd_esp', 'pid': server.pid, 'startTime': str(ht.proc_start(server.pid)),
                                     'closed': False, 'argv': ['openocd'], 'ports': [None, None, 1], 'token': 't', 'log': 'l'}))
      ht.openocd_esp().pending(USJ).add([{'receipt': str(receipt)}])
      raise ht.CleanupPending('the openocd_esp session is still running: cleanup pending')
    row, code, cleaned = self.run_board(fail)
    want = [{'cmd': f'openocd_esp session, receipt {receipt}', 'receipt': str(receipt), 'serial': USJ,
             'evidence': 'retained'}]
    self.assertEqual((code, cleaned, row['cleanup']['state'], row['cleanup']['receipts'], row['cleanup']['survivors']),
                     (4, [], 'pending', [str(receipt)], want))   # no restore
    self.assertEqual((self.failures()[-1]['retained'], self.failures()[-1]['receipts']), ([str(receipt)], []))
    self.assertEqual(ht.pending_mark(None, BOARD).read(), [])   # no legacy mark: the provider's record lists it
    # whichever run comes next is refused before its battery, the board untouched and nothing more logged
    row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['locked'], row['pendingSessions'], cleaned, len(self.failures())),
                     (2, True, [str(receipt)], [], 1))
    self.assertIn('not proven ended', row['detail'])
    self.assertEqual((server.poll(), ht.still_alive(want)), (None, want))   # recovery refuses while it runs
    good = receipt.read_text()
    receipt.write_text('{')   # an unreadable receipt blocks recovery and keeps a build lock's keeper, reread each check
    self.assertEqual(ht.still_alive(want), want)
    receipt.write_text(json.dumps(dict(json.loads(good), closed=True, cleanup='done')))   # ended by `end`
    self.assertEqual((ht.still_alive(want), ht.outstanding_sessions(self.board)), ([], []))
    row, code, cleaned = self.run_board(touches)   # the record cleared, the restore resolves the logged failure
    self.assertEqual((code, cleaned, self.failures(), Path(ht.openocd_esp().pending(USJ)).exists()), (0, [True], [], False))

  def test_a_survivor_on_an_untouched_board_still_fails_its_cleanup(self):
    def fail(bat, files, version):
      raise ht.StepFail('install: probe hung')
    with mock.patch.object(ht, 'settle_children', lambda started=(): [{'pid': 99, 'start': 7, 'cmd': ['JLinkExe']}]):
      row, code, cleaned = self.run_board(fail)
    self.assertEqual((code, cleaned, row['cleanup']['state'], row['lock']['released']), (4, [], 'untouched', True))
    self.assertEqual(self.failures()[-1]['receipts'], [{'unrecheckable': ['JLinkExe'], 'survivors': [99]}])

  def test_repeated_signals_interrupt_the_battery_but_never_the_cleanup(self):
    signal.signal(signal.SIGTERM, ht.on_signal)

    def interrupted(bat, files, version):
      bat.touched = True
      os.kill(os.getpid(), signal.SIGTERM)
      self.fail('the signal did not interrupt the battery')

    def restore_under_fire(*a, **k):
      for _ in range(3):
        os.kill(os.getpid(), signal.SIGTERM)
      return {'pass': True, 'state': 's', 'evidence': {}}
    with mock.patch.object(ht.Battery, 'run', interrupted), mock.patch.object(ht.Battery, 'restore', restore_under_fire):
      row, code = ht.run_board(self.args, self.board, self.facts, self.helper, self.tmp)
    self.assertEqual((code, row['cleanup']['pass'], row['lock']['released']), (1, True, True))
    self.assertIn('interrupted by SIGTERM', row['detail'])
    self.assertIn('SIGTERM deferred', row['detail'])
    self.helper.flock_nb(BOARD).close()

  def test_an_abort_names_the_step_it_cut_short_and_records_no_failing_step(self):
    def cut_short(bat, files, version):
      bat.touched = True
      bat.step('dfu', lambda: {})
      bat.step('copy', lambda: (_ for _ in ()).throw(ht.Interrupted('interrupted by SIGTERM')))
    row, code, cleaned = self.run_board(cut_short)
    self.assertEqual((code, cleaned, [s['pass'] for s in row['steps']]), (1, [True], [True]))
    self.assertTrue(row['detail'].startswith('copy: Interrupted: interrupted by SIGTERM'), row['detail'])
    self.assertNotIn('evidence', row)

  def test_a_locked_board_is_not_touched(self):
    held = self.helper.acquire_board_lock(BOARD, reason='someone')
    self.addCleanup(held.close)
    row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['locked'], row['ran'], cleaned), (1, True, False, []))

  def test_a_held_board_is_tried_again_within_lock_wait(self):
    held = self.helper.acquire_board_lock(BOARD, reason='someone')
    self.args.lock_wait = 5
    threading.Timer(0.1, lambda: (self.helper.clear_record(held), held.close())).start()
    row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, row['locked'], row['pass'], cleaned), (0, False, True, [True]))

  def test_a_signal_during_the_lock_wait_still_gives_a_locked_row(self):
    held = self.helper.acquire_board_lock(BOARD, reason='someone')
    self.addCleanup(held.close)
    self.args.lock_wait = 100
    signal.signal(signal.SIGTERM, ht.on_signal)
    real_sleep = time.sleep

    def signalled(s):
      os.kill(os.getpid(), signal.SIGTERM)
      real_sleep(1)
      self.fail('the signal did not interrupt the wait')
    with mock.patch.object(ht.time, 'sleep', signalled):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['locked'], row['recoveryBlocker'], cleaned), (1, False, True, False, []))
    self.assertIn('interrupted by SIGTERM while waiting for the lock', row['detail'])
    self.assertTrue(self.helper.is_locked(BOARD))
    self.assertEqual(self.helper.read_record(BOARD)['reason'], 'someone')

  def test_a_failed_probe_check_is_not_run_and_released(self):
    def no_bridge(board):
      raise ht.StepFail('0 serial ports for bridge cp2102n: []')
    with mock.patch.object(ht, 'probe_busy', no_bridge):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['locked'], cleaned), (1, False, False, []))
    self.assertEqual(row['detail'], 'probe check: 0 serial ports for bridge cp2102n: []')
    self.assertFalse(self.helper.is_locked(BOARD))
    self.helper.flock_nb(BOARD).close()

  def test_a_failed_probe_check_without_the_board_lock_is_not_run(self):
    def no_bridge(board):
      raise ht.StepFail('0 serial ports for bridge cp2102n: []')
    with mock.patch.object(ht, 'probe_busy', no_bridge), mock.patch.dict(os.environ, {'HIL_NO_BOARD_LOCK': '1'}):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['lock']['bypassed'], cleaned), (1, False, True, []))
    self.assertEqual(row['detail'], 'probe check: 0 serial ports for bridge cp2102n: []')

  def test_a_cleanup_holder_is_not_waited_for(self):
    held = self.helper.acquire_board_lock(BOARD, reason='someone')
    self.addCleanup(held.close)
    rec = json.loads(Path(self.helper.lock_path(BOARD)).read_text())
    Path(self.helper.lock_path(BOARD)).write_text(json.dumps(dict(rec, role=self.helper.CLEANUP_ROLE)))
    self.args.lock_wait = 100
    t0 = time.monotonic()
    row, code, _ = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['locked'], row['recoveryBlocker']), (1, True, True))
    self.assertIn(self.helper.CLEANUP_ROLE, row['detail'])
    self.assertLess(time.monotonic() - t0, 5)

  def test_the_lock_wait_ends_at_its_budget_and_a_board_freed_in_its_last_pause_gets_one_more_take(self):
    self.args.lock_wait = 1
    for freed in (False, True):
      held = self.helper.acquire_board_lock(BOARD, reason='someone')
      release = lambda held=held: (self.helper.clear_record(held), held.close())   # noqa: E731
      if freed:
        threading.Timer(0.5, release).start()
      t0 = time.monotonic()
      with self.subTest(freed=freed), mock.patch.object(self.helper, 'TASK_POLL', 5):   # one sleep, capped to the budget
        row, code, cleaned = self.run_board(lambda *a: None)
        self.assertEqual((code, row['locked'], row['ran'], cleaned), (0, False, True, []) if freed else (1, True, False, []))
        self.assertLess(time.monotonic() - t0, 3)
      if not freed:
        release()

  def test_a_probe_still_in_use_is_refused_after_the_lock_and_released_with_nothing_logged(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='earlier')
    started = self.args.started_marker = self.tmp / f'{BOARD}.started'
    with mock.patch.object(ht, 'probe_busy', lambda b: [101]):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['probeUsers'], cleaned, started.exists()), (2, False, [101], [], False))
    self.assertEqual(row['previousCleanupFailure']['detail'], 'earlier')
    self.assertEqual(ht.run_report.verdict(code, {'results': [row]}, BOARD)[0], 'blocker')
    self.assertEqual((self.helper.record_state(BOARD)[0], len(self.failures())), ('empty', 1))   # no new event
    self.assertFalse(self.helper.is_locked(BOARD))
    self.helper.flock_nb(BOARD).close()

  def test_a_refusal_whose_record_is_not_cleared_is_exit_4_with_its_error_on_the_row(self):
    with mock.patch.object(ht, 'probe_busy', lambda b: [101]), \
         mock.patch.object(self.helper, 'clear_record', return_value=False):
      row, code, _ = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['cleanup'], row['lock']['failureLogged']), (4, None, None))
    self.assertEqual(row['lock']['describe'], f'{BOARD}: lock released, errors: record not cleared')
    self.assertEqual(ht.run_report.verdict(code, {'results': [row]}, BOARD)[0], 'blocker')

  def test_the_board_is_locked_and_reported_under_its_lock_name(self):
    self.board = self.load(ROOT / 'test' / 'hil' / 'ci.json', 'imxrt1064_evk')   # registered as mimxrt1064_evk
    self.facts = board_facts(self.board)
    self.enterContext(mock.patch.object(ht, 'parse_hex', lambda p: {self.board['install'][0]: 1}))
    held = self.helper.acquire_board_lock('mimxrt1064_evk', reason='someone')
    self.addCleanup(held.close)
    row, code, _ = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['board'], row['lock']['name'], row['locked']),
                     (1, 'imxrt1064_evk', 'mimxrt1064_evk', True))

  def test_an_unusable_lock_dir_is_refused_not_run_unlocked(self):
    (self.tmp / 'file').write_text('')
    with mock.patch.object(self.helper, 'BOARD_LOCK_DIR', str(self.tmp / 'file' / 'locks')), \
         mock.patch.dict(os.environ, {'HIL_NO_BOARD_LOCK': ''}):
      with self.assertRaisesRegex(ht.Refused, 'board lock unavailable.*refusing to run unlocked'):
        self.run_board(lambda *a: self.fail('ran'))

  def test_fail_at_injects_a_criterion_failure(self):
    bat = ht.Battery(self.board, self.facts, self.tmp, 'dfu')
    bat.step('install', lambda: {})
    with self.assertRaisesRegex(ht.StepFail, 'injected'):
      bat.step('dfu', lambda: {})

  def test_the_battery_holds_a_protected_record_naming_its_run_dir_and_a_clean_exit_releases_it(self):
    seen = []

    def ok(bat, files, version):
      seen.append(self.helper.read_record(BOARD))
      bat.touched = True
    row, code, _ = self.run_board(ok)
    self.assertEqual(code, 0)
    self.assertEqual({k: seen[0].get(k) for k in ('reason', 'cleanupOwed', 'locks', 'runDir')},
                     {'reason': 'hil_test.py', 'cleanupOwed': True, 'locks': [BOARD], 'runDir': str(self.tmp)})
    self.assertTrue(self.helper.is_protected(seen[0]))
    self.assertEqual(self.helper.record_state(BOARD)[0], 'empty')
    self.helper.release_board_lock(self.helper.take_board_lock(BOARD, 'next'))   # no recovery blocker left

  def test_every_release_before_the_battery_clears_the_protected_record(self):
    def no_bridge(board):
      raise ht.StepFail('0 serial ports for bridge cp2102n: []')

    def unexpected(*a, **k):
      raise ValueError('battery setup')
    for what, patch in (('probe check', mock.patch.object(ht, 'probe_busy', no_bridge)),
                        ('probe users', mock.patch.object(ht, 'probe_busy', lambda b: [101])),
                        ('battery setup', mock.patch.dict(ht.BATTERIES, {'jlink': unexpected}))):
      with self.subTest(what), patch, contextlib.suppress(ValueError):
        self.run_board(lambda *a: self.fail('ran'))
      self.assertEqual(self.helper.record_state(BOARD)[0], 'empty', what)
      self.helper.release_board_lock(self.helper.take_board_lock(BOARD, 'next'))

  def test_a_dead_batterys_record_or_a_takeover_journal_is_logged_and_the_run_goes_on(self):
    for what in ('stale record', 'takeover journal'):
      with self.subTest(what):
        lockdir = self.tmp / what.replace(' ', '-')
        lockdir.mkdir()
        with mock.patch.object(self.helper, 'BOARD_LOCK_DIR', str(lockdir)):
          if what == 'stale record':   # as a battery killed by SIGKILL leaves it: closed, never cleared
            self.helper.take_board_lock(BOARD, 'hil_test.py', protected=True, runDir='/dead').close()
          else:
            (lockdir / f'{BOARD}.takeover').write_text('{}')
          row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
          self.assertEqual((code, row['locked'], cleaned, row['previousCleanupFailure']['how']), (0, False, [True],
                                                                                                  'found-left'))
          # the record's own evidence resolves once the board is restored; an empty journal names no record
          self.assertEqual(self.failures(), [] if what == 'stale record' else [row['previousCleanupFailure']])
          self.assertEqual(bool(row['lock']['restoreNotes']), what == 'takeover journal')

  def ci_state(self):
    root = self.tmp / 'hil-state'
    for run, done in (('run-1', True), ('run-2', False)):
      (root / run).mkdir(parents=True)
      (root / run / 'other_board.started').touch()
      if done:
        (root / run / f'{BOARD}.started').touch()
        (root / run / f'{BOARD}.done').touch()
    return root

  def test_finished_ci_attempts_let_the_run_through(self):
    self.args.ci_state_root = self.ci_state()
    row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, row['pass'], cleaned), (0, True, [True]))
    self.assertEqual(self.helper.record_state(BOARD)[0], 'empty')

  def test_an_old_ci_attempt_that_died_between_a_preflight_and_the_lock_is_refused_untouched(self):
    root = self.args.ci_state_root = self.ci_state()
    self.assertEqual(ht.hil_ci.unfinished(root, BOARD), [])   # the driver's preflight: nothing unfinished
    real = self.helper.acquire_board_lock

    def old_ci_started_and_died(board, *a, **kw):   # its unprotected lock dropped with it; its marker stays
      (root / 'run-3').mkdir()
      (root / 'run-3' / f'{BOARD}.started').touch()
      return real(board, *a, **kw)
    with mock.patch.object(self.helper, 'acquire_board_lock', old_ci_started_and_died), \
         mock.patch.object(ht, 'CI_DONE_WAIT', 0.3):
      row, code, cleaned = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['recoveryBlocker'], row['unfinishedAttempts'], cleaned),
                     (1, False, True, ['run-3'], []))
    self.assertIn('unfinished attempt', row['detail'])
    self.assertEqual((self.helper.record_state(BOARD)[0], self.failures()), ('empty', []))   # released, nothing logged
    self.assertEqual(ht.run_report.verdict(code, {'results': [row]}, BOARD)[0], 'blocker')
    self.helper.release_board_lock(self.helper.take_board_lock(BOARD, 'next'))
    self.assertEqual(sorted(p.name for p in (root / 'run-3').iterdir()), [f'{BOARD}.started'])   # CI's state unwritten

  def test_a_done_marker_its_parent_writes_after_the_lock_is_free_lets_the_run_through(self):
    root = self.args.ci_state_root = self.ci_state()
    (root / 'run-3').mkdir()
    (root / 'run-3' / f'{BOARD}.started').touch()
    real, scans = ht.hil_ci.unfinished, []

    def parent_writes_after_the_scan(*a):
      scans.append(real(*a))
      (root / 'run-3' / f'{BOARD}.done').touch()
      return scans[-1]
    with mock.patch.object(ht.hil_ci, 'unfinished', parent_writes_after_the_scan):
      row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, row['pass'], cleaned, 'unfinishedAttempts' in row), (0, True, [True], False))
    self.assertEqual(scans, [['run-3'], []])

  def test_a_ci_batterys_done_marker_is_visible_before_its_lock_is_free(self):
    root = self.tmp / 'hil-state'
    (root / 'ci-1').mkdir(parents=True)
    (root / 'ci-1' / f'{BOARD}.started').touch()
    done = self.args.done_marker = root / 'ci-1' / f'{BOARD}.done'
    seen, real = [], self.helper.clear_record

    def release(fh):   # a remote runner taking the lock right after this release sees nothing unfinished
      seen.append((done.exists(), ht.hil_ci.unfinished(root, BOARD)))
      return real(fh)
    with mock.patch.object(self.helper, 'clear_record', release):
      row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, row['pass'], cleaned, seen), (0, True, [True], [(True, [])]))
    self.args.done_marker, self.args.ci_state_root = None, root
    row, code, cleaned = self.run_board(lambda bat, f, v: setattr(bat, 'touched', True))
    self.assertEqual((code, row['pass'], cleaned, 'unfinishedAttempts' in row), (0, True, [True], False))

  def test_only_a_battery_that_is_no_blocker_touches_its_done_marker(self):
    def aborted(bat, files, version):   # no failed step: an abort, a blocker
      raise ValueError('boom')
    for name, battery, cleanup_error, want in (('fail', fails_after_touching, None, True),
                                                ('aborted', aborted, None, False),
                                                ('failed cleanup', fails_after_touching, ht.StepFail('verify'), False)):
      with self.subTest(name):
        done = self.args.done_marker = self.tmp / f'{name}.done'
        row, code, _ = self.run_board(battery, cleanup_error=cleanup_error)
        self.assertEqual((done.exists(), ht.run_report.verdict(code, {'results': [row]}, BOARD)[0] != 'blocker'),
                         (want, want))

  def test_a_ci_batterys_started_marker_is_touched_only_once_it_holds_the_board(self):
    (self.tmp / 'ci-1').mkdir()
    started = self.args.started_marker = self.tmp / 'ci-1' / f'{BOARD}.started'
    seen, real = [], self.helper.acquire_board_lock

    def acquire(board, *a, **kw):   # while the board may still be another run's, no run may see CI's battery started
      seen.append(('acquire', started.exists()))
      return real(board, *a, **kw)

    def ran(bat, files, version):
      seen.append(('battery', started.exists()))
      bat.touched = True
    with mock.patch.object(self.helper, 'acquire_board_lock', acquire):
      row, code, cleaned = self.run_board(ran)
    self.assertEqual((code, row['pass'], cleaned, seen), (0, True, [True], [('acquire', False), ('battery', True)]))

  def test_a_started_marker_that_cannot_be_written_refuses_and_releases(self):
    self.args.started_marker = self.tmp / 'missing' / f'{BOARD}.started'
    with self.assertRaisesRegex(ht.Refused, 'started marker'):
      self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual(self.helper.record_state(BOARD)[0], 'empty')
    self.helper.release_board_lock(self.helper.take_board_lock(BOARD, 'next'))

  def test_a_setup_refusal_whose_lock_did_not_end_cleanly_keeps_its_row_and_is_exit_4(self):
    self.args.started_marker = self.tmp / 'missing' / f'{BOARD}.started'
    with mock.patch.object(self.helper, 'clear_record', return_value=False):
      row, code, _ = self.run_board(lambda *a: self.fail('ran'))
    self.assertEqual((code, row['ran'], row['cleanup'], row['lock']['failureLogged']), (4, False, None, True))
    self.assertIn('started marker', row['detail'])
    self.assertIn('failure logged', row['lock']['describe'])
    self.assertEqual(self.failures()[-1]['detail'], 'record not cleared after a clean verdict')
    self.assertEqual(ht.run_report.verdict(code, {'results': [row]}, BOARD)[0], 'blocker')

  def test_an_unreadable_ci_state_root_refuses_and_releases(self):
    unreadable = self.tmp / 'unreadable'
    unreadable.mkdir(mode=0)
    self.addCleanup(unreadable.chmod, 0o700)
    roots = [self.tmp / 'missing'] + ([unreadable] if os.geteuid() else [])
    for root in roots:
      with self.subTest(root.name):
        self.args.ci_state_root = root
        with self.assertRaisesRegex(ht.Refused, 'cannot be read'):
          self.run_board(lambda *a: self.fail('ran'))
        self.assertEqual(self.helper.record_state(BOARD)[0], 'empty')
        self.helper.release_board_lock(self.helper.take_board_lock(BOARD, 'next'))


class ManualHold(Tmp):
  """`install` and `restore` under the caller's own manual hold, which they never release: serialized by the board's
  session mutex, refused while its probe is in use, their failures logged in the board's cleanup log, a passing restore
  resolving what its evidence allows."""

  def setUp(self):
    super().setUp()
    restore_signals(self)
    lockdir = self.tmp / 'locks'
    lockdir.mkdir()
    self.helper = pinned_helper(self, lockdir)
    self.cfg = roster(self.tmp)
    self.hold = subprocess.Popen([sys.executable, '-c', HOLDER, self.helper.lock_path(BOARD), 'recovery 7', 'lock'],
                                 stdout=subprocess.PIPE, text=True)
    self.addCleanup(lambda: (self.hold.kill(), self.hold.wait(), self.hold.stdout.close()))
    self.assertEqual(self.hold.stdout.readline().strip(), 'ready')
    self.restored = []
    for p in (mock.patch.object(ht, 'load_helper', lambda: self.helper), mock.patch.object(ht, 'probe_busy', lambda b: []),
              mock.patch.object(ht, 'admit_record', lambda *a: ({}, {'version': 'v'})),
              mock.patch.object(ht.Battery, 'restore', lambda bat, f, v: self.restored.append(1) or
                                {'pass': True, 'state': 'blinky copied', 'evidence': {}})):
      p.start()
      self.addCleanup(p.stop)

  def main(self, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))):
      code = ht.main(list(argv))
    return code, json.loads(out.getvalue().splitlines()[-1])

  def restore(self, *extra, board=BOARD, cfg=None):
    return self.main('restore', '-b', board, '--build-record', 'r.json', '--under-hold', 'recovery 7', *extra,
                     str(cfg or self.cfg))

  def held(self):
    """The hold is still the caller's, and the session mutex free."""
    self.assertEqual(self.helper.read_record(BOARD)['pid'], self.hold.pid)
    with self.assertRaises(OSError):
      self.helper.flock_nb(BOARD)
    with self.helper.session_mutex(BOARD):
      pass

  def test_a_restore_under_the_hold_resolves_what_its_evidence_allows_and_keeps_the_hold(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='an earlier failure')
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='left running',
                                    receipts=ht.unrecheckable([{'pid': 99, 'start': 7, 'cmd': ['JLinkExe']}]))
    code, res = self.restore()
    self.assertEqual((code, res['pass'], self.restored, res['openCleanupFailures']), (0, True, [1], 2))
    self.assertEqual([f['detail'] for f in self.helper.open_cleanup_failures(BOARD)], ['left running'])
    self.assertIn('stays open', res['restoredNote'])
    self.held()

  def test_a_failed_restore_is_logged_under_the_hold_and_never_releases_it(self):
    def fails(bat, f, v):
      bat.touched = True
      raise ht.StepFail('verify failed')
    with mock.patch.object(ht.Battery, 'restore', fails):
      code, res = self.restore()
    self.assertEqual((code, res['pass']), (4, False))
    last, = self.helper.open_cleanup_failures(BOARD)
    self.assertEqual((last['how'], last['detail'], last['command'], last['hold'], last['task']),
                     ('ended-failed', 'StepFail: verify failed', 'restore', 'recovery 7', None))
    self.held()

  def test_an_install_under_the_hold_never_resolves(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='an earlier failure')
    with mock.patch.object(ht.Battery, 'install', lambda bat, f: {}), \
         mock.patch.object(ht.Battery, 'dfu_after_install', lambda bat, v: {'usb': '1-2'}):
      code, res = self.main('install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'recovery 7', str(self.cfg))
    self.assertEqual((code, res['pass'], res['previousCleanupFailure']['detail']), (0, True, 'an earlier failure'))
    self.assertEqual(len(self.helper.open_cleanup_failures(BOARD)), 1)
    self.held()

  def test_an_unexpected_error_after_touching_fails_the_install_with_its_report_and_keeps_the_hold(self):
    def install(bat, files):
      bat.touched = True
      raise RuntimeError('the provider broke')
    with mock.patch.object(ht.Battery, 'install', install):
      code, res = self.main('install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'recovery 7', str(self.cfg))
    self.assertEqual((code, res['pass'], res['error']), (4, False, 'RuntimeError: the provider broke'))
    self.assertNotIn('evidence', res)
    self.assertTrue(Path(res['reportPath']).is_file())
    last, = self.helper.open_cleanup_failures(BOARD)
    self.assertEqual((last['command'], last['hold'], last['detail']),
                     ('install', 'recovery 7', 'RuntimeError: the provider broke'))
    self.held()

  def test_a_survivor_of_a_manual_restore_is_logged_unrecheckable_and_keeps_the_hold(self):
    with mock.patch.object(ht, 'settle_children', lambda started=(): [{'pid': 99, 'start': 7, 'cmd': ['mcopy']}]):
      code, res = self.restore()
    self.assertEqual((code, res['pass'], res['survivors']), (4, False, [{'pid': 99, 'start': 7, 'cmd': ['mcopy']}]))
    last, = self.helper.open_cleanup_failures(BOARD)
    self.assertEqual(last['receipts'], [{'unrecheckable': ['mcopy'], 'survivors': [99]}])
    self.held()

  def test_a_signal_while_a_failed_restore_settles_is_deferred_until_its_failure_is_logged(self):
    def fails(bat, f, v):
      bat.touched = True
      raise ht.StepFail('verify failed')

    def signalled(started=()):
      os.kill(os.getpid(), signal.SIGINT)
      return []
    signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    with mock.patch.object(ht.Battery, 'restore', fails), mock.patch.object(ht, 'settle_children', signalled):
      code, res = self.restore()
    self.assertEqual((code, res['failureLogged'], res['error']), (4, True, 'verify failed'))
    self.assertIn('SIGINT deferred', res['detail'])
    last, = self.helper.open_cleanup_failures(BOARD)
    self.assertEqual(last['detail'], 'StepFail: verify failed')
    self.held()

  def test_a_build_lock_kept_in_process_closes_stdio_after_the_report_and_before_its_wait(self):
    late = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    self.addCleanup(lambda: (late.kill(), late.wait()))
    fh = open(self.tmp / 'build.lock', 'a')
    self.addCleanup(fh.close)
    self.addCleanup(ht.HELD_BUILD.clear)
    out, closed = io.StringIO(), []

    def keeps(bat, f, v):
      ht.HELD_BUILD.append((fh, [ht.survivor(late.pid)]))
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}

    def close_stdio():   # the survivor ends once the reader has the report and its EOF
      closed.append((out.getvalue(), len(ht.HELD_BUILD)))
      late.kill()
      late.wait()
    env = {k: v for k, v in os.environ.items() if k != ht.JOB_TRACKING}   # outside a job: no re-exec
    with mock.patch.object(ht.Battery, 'restore', keeps), mock.patch.object(ht, 'close_stdio', close_stdio), \
         mock.patch.dict(os.environ, env, clear=True), \
         contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))):
      code = ht.main(['restore', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'recovery 7', str(self.cfg)])
    res = json.loads(out.getvalue().splitlines()[-1])
    self.assertEqual((code, res['inProcessKeeper'], ht.HELD_BUILD, fh.closed), (0, os.getpid(), [], True))
    self.assertEqual(json.loads(Path(res['reportPath']).read_text())['inProcessKeeper'], os.getpid())
    self.assertEqual(closed, [(out.getvalue(), 1)])

  def test_a_build_lock_kept_in_process_under_a_job_reexecutes_after_the_report_or_closes_stdio_when_it_cannot(self):
    late = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    self.addCleanup(lambda: (late.kill(), late.wait()))
    fh = open(self.tmp / 'build.lock', 'a')
    self.addCleanup(fh.close)
    self.addCleanup(ht.HELD_BUILD.clear)
    out, calls, left, fd = io.StringIO(), [], [ht.survivor(late.pid)], fh.fileno()

    def keeps(bat, f, v):
      ht.HELD_BUILD.append((fh, left))
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}

    def execve(path, argv, env):
      calls.append(('execve', out.getvalue(), argv[3:], ht.JOB_TRACKING in env))
      raise OSError(errno.ENOEXEC, 'refused')

    def close_stdio():
      calls.append(('close_stdio',))
      late.kill()
      late.wait()
    with mock.patch.object(ht.Battery, 'restore', keeps), mock.patch.object(ht, 'close_stdio', close_stdio), \
         mock.patch.object(ht.os, 'execve', execve), mock.patch.object(ht.os, 'setsid', lambda: None), \
         mock.patch.dict(os.environ, {ht.JOB_TRACKING: 'job'}), contextlib.redirect_stderr(io.StringIO()) as err, \
         contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))):
      code = ht.main(['restore', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'recovery 7', str(self.cfg)])
    self.assertEqual(calls[0][:2], ('execve', out.getvalue()))   # once the report is out
    self.assertEqual((calls[0][2][:4], fh.closed), (['keep-build', '--exit', '0', str(fd)], True))
    self.assertEqual((json.loads(calls[0][2][-1]), calls[0][3]), (left, False))
    self.assertEqual((calls[1:], code, ht.HELD_BUILD), ([('close_stdio',)], 0, []))
    self.assertIn('may end with the CI job', err.getvalue())
    self.assertEqual([signal.getsignal(s) for s in ht.TERM_SIGNALS], [ht.on_signal] * len(ht.TERM_SIGNALS))

  def test_a_runner_keeping_a_build_lock_reexecutes_as_its_keeper_outside_the_job_with_its_exit(self):
    late = subprocess.Popen(['sleep', '60'], start_new_session=True)
    self.addCleanup(lambda: (late.kill(), late.wait()))
    lock = self.tmp / 'build.lock'
    child = textwrap.dedent(f'''
      import fcntl, importlib.util, sys
      spec = importlib.util.spec_from_file_location('hil_test', {str(SCRIPT)!r})
      ht = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(ht)
      fh = open({str(lock)!r}, 'a')
      fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
      ht.HELD_BUILD.append((fh, [ht.survivor({late.pid})]))
      print('kept', flush=True)
      ht.keep_out_of_job(3)
      sys.exit(9)
    ''')
    p = subprocess.Popen([sys.executable, '-B', '-c', child], stdout=subprocess.PIPE,
                         env=dict(os.environ, **{ht.JOB_TRACKING: 'job'}))
    self.addCleanup(lambda: end_child(p.pid))
    self.assertEqual(p.stdout.read(), b'kept\n')   # EOF: the keeper closed its stdio
    p.stdout.close()
    environ = Path(f'/proc/{p.pid}/environ').read_bytes().split(b'\0')
    self.assertIn(b'keep-build', Path(f'/proc/{p.pid}/cmdline').read_bytes().split(b'\0'))
    self.assertFalse(any(e.startswith(ht.JOB_TRACKING.encode() + b'=') for e in environ))
    self.assertFalse(flock_free(lock))
    late.kill()
    late.wait()
    self.assertEqual(p.wait(10), 3)
    self.assertTrue(flock_free(lock))

  def test_a_probe_in_use_refuses_before_any_hardware_access_and_keeps_the_hold(self):
    self.helper.log_cleanup_failure(BOARD, 'hil_test.py', detail='an earlier failure')
    with mock.patch.object(ht, 'probe_busy', lambda b: [101]):
      code, res = self.restore()
    self.assertEqual((code, res['pass'], res['probeUsers'], self.restored), (2, False, [101], []))
    self.assertEqual(res['previousCleanupFailure']['detail'], 'an earlier failure')
    self.assertIn('still in use by pids [101]', res['error'])
    self.assertEqual(len(self.helper.open_cleanup_failures(BOARD)), 1)   # nothing logged
    self.held()

  def test_an_inconclusive_probe_check_runs_nothing_and_keeps_the_hold(self):
    def no_bridge(board):
      raise ht.StepFail('0 serial ports for bridge cp2102n: []')
    with mock.patch.object(ht, 'probe_busy', no_bridge):
      code, res = self.restore()
    self.assertEqual((code, self.restored, res['error']), (1, [], 'probe check: 0 serial ports for bridge cp2102n: []'))
    self.assertEqual(self.helper.open_cleanup_failures(BOARD), [])
    self.held()

  def test_two_commands_under_one_hold_never_overlap(self):
    with self.helper.session_mutex(BOARD):   # another install or restore under the hold, from any tree
      code, res = self.restore()
    self.assertEqual((code, self.restored), (2, []))
    self.assertIn('session busy', res['error'])
    code, res = self.restore()
    self.assertEqual((code, self.restored), (0, [1]))
    self.held()

  def test_the_session_mutex_is_taken_before_the_hold_is_proven(self):
    taken = []

    def proving(helper, board, reason):
      with self.assertRaises(self.helper.SessionBusy):
        with self.helper.session_mutex(BOARD):
          pass
      taken.append(board)
    with mock.patch.object(ht, 'manual_holder', proving):
      self.restore()
    self.assertEqual(taken, [BOARD])

  def install(self, *extra):
    return self.main('install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'recovery 7', *extra,
                     str(self.cfg))

  def test_a_live_legacy_session_refuses_and_an_unresolved_one_is_reported_and_logged(self):
    server = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    self.addCleanup(lambda: (server.kill(), server.wait()))
    live, unreadable = self.tmp / 'live' / 'receipt.json', self.tmp / 'earlier' / 'receipt.json'
    for p, rec in ((live, {'tool': 'hil_openocd_esp', 'pid': server.pid, 'startTime': str(ht.proc_start(server.pid)),
                           'closed': False}),
                   (unreadable, {'tool': 'hil_openocd_esp', 'closed': False, 'init': 'ok'})):
      p.parent.mkdir()
      p.write_text(json.dumps(rec))
    for what, legacy, want, field in (('a live legacy session', live, 2, 'pendingSessions'),
                                      ('an unresolved legacy session', unreadable, 0, 'legacyPending')):
      installed, mark = [], ht.pending_mark(None, BOARD)
      mark.add([{'cmd': 'openocd', 'receipt': str(legacy)}])   # as an older tinyuf2 left it
      with self.subTest(what), mock.patch.object(ht.Battery, 'install', lambda bat, f: installed.append(1) or {}), \
           mock.patch.object(ht.Battery, 'dfu_after_install', lambda bat, v: {}):
        code, res = self.install()
        self.assertEqual((code, installed, res[field]), (want, [1] if want == 0 else [], [str(legacy)]))
      with contextlib.suppress(OSError):
        Path(mark).unlink()
    (failure,) = self.helper.open_cleanup_failures(BOARD)   # the unresolved one, logged as retained
    self.assertEqual(failure['retained'], [str(unreadable)])
    self.held()

  def test_an_install_that_leaves_a_session_reports_it_logs_it_retained_and_writes_no_pending_mark(self):
    left = [{'cmd': 'openocd', 'receipt': str(self.tmp / 'r' / 'receipt.json'), 'evidence': 'retained'}]
    with mock.patch.object(ht, 'outstanding_sessions', lambda d: left), \
         mock.patch.object(ht.Battery, 'install', lambda bat, f: {}), \
         mock.patch.object(ht.Battery, 'dfu_after_install', lambda bat, v: {}):
      code, res = self.install()
    self.assertEqual((code, res['pass'], res['survivors']), (4, False, left))
    self.assertEqual(ht.pending_mark(None, BOARD).read(), [])
    self.assertEqual(self.helper.open_cleanup_failures(BOARD)[-1]['retained'], [left[0]['receipt']])
    self.held()

  def test_an_operation_that_fails_before_touching_the_board_is_exit_1_with_nothing_logged(self):
    def fail(bat, *a):
      raise ht.StepFail('the J-Link flash failed (exit 1)')
    for cmd in ('install', 'restore'):
      with self.subTest(cmd), mock.patch.object(ht.Battery, cmd, fail):
        code, res = self.install() if cmd == 'install' else self.restore()
        self.assertEqual((code, res['pass']), (1, False))
    self.assertEqual(self.helper.open_cleanup_failures(BOARD), [])
    self.held()

  def test_a_failed_manual_install_or_restore_reports_the_evidence_of_its_flash(self):
    flashed = {'operation': {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done',
                             'romRewrite': {'session': 'd', 'failure': 'f'}}}

    def fails(e):
      def fail(bat, *a):
        bat.touched = True
        raise e
      return fail
    own = {'info': ['another build']}
    for what, cmd, stubs, error, want in (
        ('a failed flash', 'install', {'install': fails(ht.StepFail('no flash', flashed))}, 'no flash', flashed),
        ('a rewrite not proven ended', 'install', {'install': fails(ht.CleanupPending('pending', flashed))}, 'pending', flashed),
        ('DFU after a good flash', 'install', {'install': lambda bat, f: dict(flashed),
                                               'dfu_after_install': fails(ht.StepFail('no DFU', own))}, 'no DFU',
         {**flashed, **own}),
        ('a signal after a good flash', 'install', {'install': lambda bat, f: dict(flashed),
                                                    'dfu_after_install': fails(ht.Interrupted('SIGTERM'))}, 'SIGTERM', flashed),
        ('a restore', 'restore', {'restore': fails(ht.StepFail('no copy', {**flashed, **own}))}, 'no copy',
         {**flashed, **own})):
      with self.subTest(what), contextlib.ExitStack() as patches:
        for name, stub in stubs.items():
          patches.enter_context(mock.patch.object(ht.Battery, name, stub))
        code, res = getattr(self, cmd)()
        self.assertEqual((code, res['pass'], res['error'], res['results'], res['survivors'], res['failureLogged']),
                         (4, False, error, [], [], True))
        self.assertEqual(res['evidence'], want)
        self.assertEqual(json.loads(Path(res['reportPath']).read_text())['evidence'], want)
    self.held()

  def test_an_agentrc_closure_changed_mid_install_still_reports_and_keeps_the_hold(self):
    def install(bat, files):   # a real child call site, reached with main()'s own battery
      bat.touched = True
      ht.EspBattery.usb_dfu(bat, 'detach')
    for err in (ImportError('closure changed'), FileNotFoundError(2, 'No such file or directory')):
      with self.subTest(type(err).__name__), mock.patch.object(ht.Battery, 'install', install), \
           mock.patch.object(ht.agentrc, 'path_of', side_effect=err):
        code, res = self.install()
        self.assertEqual((code, res['exitCode'], res['pass']), (4, 4, False))
        self.assertRegex(res['error'], f'usb_dfu.py unavailable: .*rerun .*{re.escape(str(err))}')
    self.held()

  def test_a_restore_recovers_an_exit_4_whose_cleanup_passed_but_lock_did_not_end_cleanly(self):
    lock_only = {'board': BOARD, 'ran': True, 'pass': True, 'steps': [],
                 'cleanup': {'pass': True, 'state': 'blinky copied', 'evidence': {}},
                 'lock': {'name': BOARD, 'endedCleanly': False, 'failureLogged': True}}
    path = self.tmp / 'report.json'
    path.write_text(json.dumps({'results': [lock_only, dict(lock_only, lock={'name': BOARD, 'endedCleanly': True})]}))
    self.assertEqual(ht.failed_row(ht.read_report(path), path, {'name': BOARD}), lock_only)
    code, res = self.restore('--report', str(path))
    self.assertEqual((code, res['pass'], self.restored), (0, True, [1]), res)
    self.held()

  def test_an_esptool_restore_recovers_a_setup_refusal_whose_lock_did_not_end_cleanly(self):
    cfg = s3_roster(self.tmp)
    hold = subprocess.Popen([sys.executable, '-c', HOLDER, self.helper.lock_path(ht.load_board(cfg, S3)['lock']),
                             'recovery 7', 'lock'], stdout=subprocess.PIPE, text=True)
    self.addCleanup(lambda: (hold.kill(), hold.wait(), hold.stdout.close()))
    self.assertEqual(hold.stdout.readline().strip(), 'ready')
    refused = {'board': S3, 'ran': False, 'pass': False, 'steps': [], 'cleanup': None,   # run_board's row, no snapshot
               'detail': 'started marker x cannot be written', 'lock': {'name': S3, 'endedCleanly': False}}
    path = self.tmp / 'report.json'
    path.write_text(json.dumps({'results': [refused]}))
    seen = []

    def restore(bat, f, v):
      seen.append(bat.preserved)
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}
    with mock.patch.object(ht.EspBattery, 'restore', restore):
      code, res = self.restore('--report', str(path), board=S3, cfg=cfg)
    self.assertEqual((code, res['pass'], seen), (0, True, [None]), res)   # nothing to check against: a fresh snapshot
    with self.assertRaisesRegex(ht.Refused, 'no preserved-region snapshot'):   # one whose battery ran still refuses
      ht.report_snapshot(dict(refused, ran=True), self.load(cfg, S3)['regions']['preserved'])

  def test_an_esptool_restore_checks_the_snapshot_in_the_failed_runs_report(self):
    cfg = s3_roster(self.tmp)
    keep = self.load(cfg, S3)['regions']['preserved']
    lock = ht.load_board(cfg, S3)['lock']
    md5 = {n: 'ab' * 16 for n in keep}
    hold = subprocess.Popen([sys.executable, '-c', HOLDER, self.helper.lock_path(lock), 'recovery 7', 'lock'],
                            stdout=subprocess.PIPE, text=True)
    self.addCleanup(lambda: (hold.kill(), hold.wait(), hold.stdout.close()))
    self.assertEqual(hold.stdout.readline().strip(), 'ready')

    def report(**row):
      path = self.tmp / 'report.json'
      path.write_text(json.dumps({'results': [dict({'board': S3, 'cleanup': {'pass': False, 'state': 'unknown'}}, **row),
                                              {'board': BOARD, 'cleanup': {'pass': False}}]}))
      return str(path)

    def snapshot(regions, sums):
      return {'snapshot': {'preserved': sums, 'preservedRegions': {n: list(r) for n, r in regions.items()}}}
    seen = []

    def restore(bat, f, v):   # the restore's own check against the snapshot it was given, the device as `found`
      seen.append(bat.preserved)
      bat.touched = True
      ht.check_preserved(bat.preserved, found, 'restore')
      return {'pass': True, 'state': 'blinky copied', 'evidence': {}}
    cases = (('a matching snapshot', snapshot(keep, md5), md5, 0, ''),
             ('a changed region', snapshot(keep, md5), dict(md5, nvs='cd' * 16), 4, 'preserved region changed'),
             ('no snapshot', {}, md5, 2, 'no preserved-region snapshot'),
             ('another layout', snapshot({'nvs': (0x9000, 0xe000)}, {'nvs': 'ab' * 16}), md5, 2, 'this checkout preserves'))
    for what, row, found, want, err in cases:
      with self.subTest(what), mock.patch.object(ht.EspBattery, 'restore', restore):
        seen.clear()
        code, res = self.restore('--report', report(**row), board=S3, cfg=cfg)
        self.assertEqual(code, want, res)
        self.assertEqual(seen, [md5] if want != 2 else [])   # the failed run's snapshot, never a fresh one
        if want:
          self.assertIn(err, res['error'])
    path = self.tmp / 'two.json'
    path.write_text(json.dumps({'results': [{'board': S3, 'cleanup': {'pass': False}}] * 2}))
    code, res = self.restore('--report', str(path), board=S3, cfg=cfg)
    self.assertEqual(code, 2)
    self.assertIn('names 2 rows', res['error'])


def jop(code, out, script):
  """A provider J-Link Operation of one exited run with this exit, output and command file."""
  result = subprocess.CompletedProcess(['JLinkExe'], code, out, '')
  return ht.provider().Operation([ht.provider().Attempt(['JLinkExe'], script, result, None, 'done', None)])


def jlink_ok(out, commands):
  return ht.provider().jlink_judgment(out, commands)['ok']


def one_attempt(result):
  """A provider Operation of the one run `result`, for a test's flash op."""
  return ht.provider().Operation([ht.provider().Attempt(result.args, None, result, None, 'unknown', None)])


def FLASHED(hex_path):   # noqa: N802   FakeRig's record of the provider's J-Link flash script
  return ['flash', 'halt', f'loadfile {hex_path}', 'r', 'go', 'exit']


def flash_script(hex_path):
  """The command file the provider's J-Link flash of `hex_path` runs, as its Attempt records it."""
  return ht.provider().flash_jlink({'name': 'jlink', 'uid': '1', 'args': '-device X'}, str(hex_path), timeout=5,
                                   run=lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, '', ''),
                                   workdir=tempfile.gettempdir()).attempts[-1].script


# J-Link's reset of an RT device, as the bench recorded it (imxrt1064_evk, V9.78)
RT_RESET = ('ResetTarget() start\nCould not find valid reset vector.\nTarget halted on flash header read.\n'
            'ResetTarget() end - Took 122ms\nDevice specific reset executed.\n')
JLINK_CONNECT = ('J-Link connection not established yet but required for command.\nConnecting to J-Link ...O.K.\nS/N: 1\n'
                 'Connecting to target via SWD\nCortex-M7 identified.\n')
JLINK_HALTED = 'PC = 7000C4C0, CycleCnt = 033DBCFE\n'


def jlink_target(hex_path, download='1 range affected (65536 bytes)', tail='O.K.\n'):
  """The J-Link flash script's transcript, in the shape the bench recorded on imxrt1064_evk."""
  return (f'Processing script file...\nJ-Link>halt\n{JLINK_CONNECT}{JLINK_HALTED}J-Link>loadfile {hex_path}\n'
          f"'loadfile': Performing implicit reset & halt of MCU.\n{RT_RESET}Downloading file [{hex_path}]...\n"
          f'Comparing flash   [000%]100%] Done.\nJ-Link: Flash download: Bank 0 @ 0x60000000: {download}\n{tail}'
          f'J-Link>r\nReset delay: 0 ms\n{RT_RESET}J-Link>go\nMemory map \'after startup completion point\' is active\n'
          f'J-Link>exit\nScript processing completed.\n')


def jlink_session(*chunks):
  """A runner session's transcript: each (command, output) echoed in order, then exit."""
  return ''.join(f'J-Link>{c}\n{o}' for c, o in chunks) + 'J-Link>exit\nScript processing completed.\n'


JLINK_NO_PROBE = ('J-Link>halt\nJ-Link connection not established yet but required for command.\n'
                  'Connecting to J-Link ...FAILED: Cannot connect to J-Link.\n')


# J-Link's connect to an STM32F303VC with TinyUF2's write protection set, as the bench recorded it
F3_UNPROTECT = ('Active write protection detected.\nDevice will be unsecured now.\nFailed to unlock device.\n'
                'Can not attach to CPU. Trying connect under reset.\n')

def with_blinky(files, bat, tmp):
  """`files` with a two-run blinky as admission hands it to restore: a UF2 whose second block leaves a gap."""
  uf2, start = tmp / 'blinky.uf2', bat.f['appStart']
  uf2.write_bytes(ht.pack_uf2([(start, b'\xb0' * 256), (start + 0x200, b'\xb1' * 256)], bat.f['family']))
  return dict(files, **ht.check_blinky(uf2, bat.b['app'], bat.f))


def assert_restore_reads_blinky_back(case, fake, halt, end, broken):
  """A restore whose copy makes DFU leave passes only with blinky's every byte in the fake probe's flash, read in one
  session from `halt` to `end`; `broken` is the fake's attribute that fails a command."""
  bat, files = case.bat, with_blinky(case.files, case.bat, case.tmp)
  images, real = files['blinkyImages'], ht.spawn

  def restore(programmed, unreadable=None):
    def spawn(cmd, *a, **k):
      if cmd[0] != 'mcopy':
        return real(cmd, *a, **k)
      case.present[0] = False
      fake.flash.update({addr: p.read_bytes() for addr, p in programmed})
      setattr(fake, broken, unreadable)
      return 0, ''
    case.present[0] = True
    for addr, _ in images:
      fake.flash.pop(addr, None)
    setattr(fake, broken, None)
    with mock.patch.object(ht, 'spawn', spawn):
      return bat.restore(files, 'v1')['evidence']
  case.assertIs(restore(images)['blinkyReadBack'], True)
  last = [c for c in fake.scripts[-1] if c not in ('init', 'shutdown')]
  case.assertEqual((last[0], len(last), last[-1], case.present[0]), (halt, 4, end, False))
  for what, args, why in (('incomplete', (images[:1],), 'the restored blinky does not read back'),
                          ('unreadable', (images, lambda line: line == last[0]), 'failed')):
    with case.subTest(what), case.assertRaisesRegex(ht.StepFail, why) as cm:
      restore(*args)
    case.assertEqual((case.present[0], cm.exception.evidence['copy']['blocks']), (False, 2))   # though DFU left


def assert_a_failed_verify_keeps_the_operation(case, bat, files):
  """The install step of a battery whose first session after a good flash fails: the session's error, the flash's
  operation beside its evidence."""
  def fail(*a, **k):
    raise ht.StepFail('the session failed', {'tail': ['x']})
  with mock.patch.object(bat.probe, 'run', fail), case.assertRaisesRegex(ht.StepFail, '^the session failed$'):
    bat.run(files, 'v1')
  step, = bat.steps
  case.assertEqual((step['step'], step['pass'], step['evidence'].get('tail'), step['evidence'].get('operation')),
                   ('install', False, ['x'], {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}))
  case.assertNotIn('verified', step['evidence'])


class FakeRig:
  """A probe and a UF2 drive that behave as the battery expects; each test breaks one thing."""

  def __init__(self, bat):
    self.bat, self.scripts, self.present = bat, [], True
    self.r0, self.mem, self.double_reset = 5, {}, False
    self.hex, self.app_survives = None, False   # the install erases the app start (bench), so DFU follows it

  def probe(self, commands, judge=True):
    self.scripts.append(list(commands))
    f, out = self.bat.f, ''
    for c in commands:
      if c == 'regs':
        self.r0 += 7
        fx = self.bat.fix
        out += (f'J-Link>regs\nPC = {fx["handler"]:08X}, CycleCnt = 0\nR0 = {self.r0:08X}, R1 = 00000000\n'
                f'SP(R13)= {fx["sp"]:08X}, MSP= {fx["sp"]:08X}, PSP= 00000000\nIPSR = 000 (NoException)\n')
      elif c.startswith('mem32 '):
        a = int(c.split()[1], 16)
        v = f['appStart'] if a == ht.SCB_VTOR else self.mem.get(a, 0)
        out += f'J-Link>{c}\n{a:08X} = {v:08X} \n'
      elif c.startswith(f'w4 {ht.SCB_AIRCR:08X}'):
        # DFU only with the magic retained, or when a second reset lands in the bootloader's own window
        self.present = self.mem.pop(f['dblTapReg'], None) == f['dblTapMagic'] or self.double_reset
      elif c.startswith('w4 '):
        _, a, v = c.split()
        self.mem[int(a, 16)] = int(v, 16)
    return out

  def spawn(self, cmd, log, timeout, cwd=None, **k):
    if cmd[0] == 'mcopy':
      self.present = False
    if cmd[0] == 'JLinkExe':
      script = Path(cmd[cmd.index('-CommandFile') + 1]).read_text().splitlines()
      assert any(c.startswith('loadfile ') for c in script), script   # sessions go through FakeRig.probe
      self.scripts.append(['flash'] + script)
      self.present = not self.app_survives
      return 0, jlink_target(self.hex)
    return 0, ''

  def fat_read(self, dev, name, length, log, offset=0, timeout=None):
    f = self.bat.f
    if name == 'INFO_UF2.TXT':
      data = (f'TinyUF2 Bootloader v1\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
              f'Flash Size: 0x{f["flashSize"]:08X} bytes').encode()
    else:
      data = ht.make_uf2(bytes(self.current), f['appStart'], f['family'], self.bat.dir / 'cur')[1].read_bytes()[:length]
    return {'entries': {'CURRENT.UF2': [9, f['flashSize'] // 256 * 512]}, 'data': data, 'size': len(data)}


class BatteryRun(Tmp):
  """Battery.run end to end over a fake probe transcript and a fake drive: the plumbing, not the rig."""

  def battery(self, reentry='retained-register', corrupt=None, commissioning=False, device=None):
    board = self.load(roster(self.tmp, tinyuf2={'reentry': reentry}))
    facts = board_facts(board)
    if device:
      board.update(device=device, entry=dict(board['entry'], args=f'-device {device}'))
    bat = ht.Battery(board, facts, self.tmp, commissioning=commissioning)
    bootloader_bin(self.tmp / 'c.bin')
    rig = FakeRig(bat)
    build = self.tmp / 'build'
    build.mkdir(exist_ok=True)
    rig.hex = build / 'tinyuf2.hex'
    rig.hex.write_text(':00000001FF\n')
    self.files = {'bin': self.tmp / 'c.bin', 'hex': rig.hex, 'verify': [(0, self.tmp / 'c.bin')],
                  'flash': {'root': build, 'binding': {'target': 'tinyuf2-jlink'},
                            'sha256': {'tinyuf2.hex': ht.sha256(rig.hex)}}}
    (self.tmp / 'cur').mkdir()
    bat.probe.run = rig.probe
    bat.probe.sysreset = lambda: rig.probe([f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}'], judge=False)
    clock = [0.0]   # time passes only when the battery sleeps
    rig.clock = clock

    def fat_read(*a, **k):
      if a[1] == 'CURRENT.UF2':
        rig.current = bytearray(bat.fix['image'])
        if corrupt:
          corrupt(rig.current)
      return rig.fat_read(*a, **k)
    for p in (mock.patch.object(ht, 'usb_device', lambda *a: '1-2' if rig.present else None),
              mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'check_block', lambda d, timeout=None: None),
              mock.patch.object(ht, 'fat_read', fat_read),
              mock.patch.object(ht, 'spawn', rig.spawn),
              mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)),
              mock.patch.object(ht.time, 'monotonic', lambda: clock[0] + 1e-3)):
      p.start()
      self.addCleanup(p.stop)
    return bat, rig

  def test_the_f411_install_verify_waits_out_the_option_byte_rewrite_before_its_halt(self):
    bat, rig = self.battery(device='stm32f411ve')
    bat.install(self.files)
    self.assertEqual(rig.scripts[1][:2], ['sleep 1000', 'h'])

  def test_the_install_is_the_providers_jlink_flash_of_the_record_hex_and_runs_no_ninja(self):
    bat, rig = self.battery(device='stm32f411ve')   # the flash connects as the roster device; only sessions connect as the core
    calls, spawn = [], rig.spawn
    with mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: calls.append((list(cmd), k.get('cwd'))) or spawn(cmd, *a, **k)):
      ev = bat.install(self.files)
    (argv, cwd), = calls
    path = argv[-1]
    self.assertEqual((argv[:-1], cwd), (['JLinkExe', '-USB', '1', '-device', 'stm32f411ve', '-if', 'swd', '-JTAGConf',
                                         '-1,-1', '-speed', 'auto', '-NoGui', '1', '-ExitOnError', '1', '-CommandFile'], None))
    self.assertEqual((Path(path).parent, Path(path).exists()), (self.tmp, False))   # in the run dir, removed after
    self.assertEqual(rig.scripts[0], FLASHED(self.files['hex']))
    self.assertEqual(ev['operation'], {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'})

  def test_a_timed_out_flash_fails_touched_with_its_transcript_so_far(self):
    bat, rig = self.battery()

    def hangs(cmd, log, timeout, **k):
      raise ht.SpawnTimeout(f'JLinkExe timed out after {timeout}s', 'Connecting to J-Link ...FAILED: x\n', [])
    with mock.patch.object(ht, 'spawn', hangs), \
         self.assertRaisesRegex(ht.StepFail, f'^JLinkExe timed out after {ht.PROBE_TIMEOUT}s$') as e:
      bat.install(self.files)
    ev = e.exception.evidence
    # what a killed tool printed so far is no proof it never reached the target
    self.assertEqual((ev['tail'], ev['beforeTarget'], bat.touched), (['Connecting to J-Link ...FAILED: x'], False, True))
    self.assertEqual(ev['operation']['attempts'], [{'kind': 'timed_out', 'exit': 124}])

  def test_an_interrupted_flash_keeps_the_providers_record_of_it(self):
    bat, rig = self.battery()
    raised = ht.Interrupted('SIGTERM')
    raised.stdout = JLINK_NO_PROBE   # what a cut-short tool printed so far is no proof it never reached the target
    with mock.patch.object(ht, 'spawn', side_effect=raised), self.assertRaises(ht.Interrupted) as cm:
      bat.install(self.files)
    self.assertIs(cm.exception, raised)
    self.assertEqual((getattr(raised, 'evidence', None), bat.touched), (
      {'operation': {'attempts': [{'kind': 'interrupted', 'exit': None}], 'cleanup': 'unknown'}, 'beforeTarget': False}, True))

  def test_an_interrupt_after_the_flash_tool_ended_keeps_the_ended_attempt(self):
    restore_signals(self)
    self.addCleanup(ht.INTERRUPTS.clear)
    signal.signal(signal.SIGTERM, ht.on_signal)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
    record = ht.provider()._record

    def signalled(*a):   # held by the provider until the attempt is recorded
      signal.raise_signal(signal.SIGTERM)
      return record(*a)
    for out, before in ((JLINK_NO_PROBE, True), (JLINK_CONNECT, False)):
      with self.subTest(before=before):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        bat, rig = self.battery()
        signal.pthread_sigmask(signal.SIG_UNBLOCK, ht.TERM_SIGNALS)
        with mock.patch.object(ht, 'spawn', lambda *a, **k: (1, out)), \
             mock.patch.object(ht.provider(), '_record', signalled), self.assertRaises(ht.Interrupted) as cm:
          bat.install(self.files)
        self.assertEqual((getattr(cm.exception, 'evidence', None), bat.touched), (
          {'operation': {'attempts': [{'kind': 'exited', 'exit': 1}], 'cleanup': 'done'}, 'beforeTarget': before}, True))

  def test_a_failed_verify_keeps_the_operation(self):
    assert_a_failed_verify_keeps_the_operation(self, self.battery()[0], self.files)

  def test_a_gapped_hex_is_verified_run_by_run(self):
    bat, rig = self.battery()
    self.files['verify'] = [(0, self.tmp / 'c.bin'), (0x200, self.tmp / 'c.bin')]
    bat.install(self.files)
    self.assertEqual(rig.scripts[1], ['h', f'verifybin {self.tmp / "c.bin"},0x0', f'verifybin {self.tmp / "c.bin"},0x200',
                                      'r', 'g'])

  def test_every_step_passes_and_resumes_only_after_a_halt(self):
    bat, rig = self.battery()
    bat.run(self.files, 'v1')
    self.assertEqual([x['step'] for x in bat.steps if x['pass']], list(ht.STEPS['jlink']))
    self.assertEqual(rig.scripts[:2], [FLASHED(self.files['hex']), ['h', f'verifybin {self.tmp / "c.bin"},0x0', 'r', 'g']])
    self.assertEqual(rig.scripts[2][:2], ['h', f'w4 {bat.f["dblTapReg"]:08X} 00000000'])   # cleared in dfu
    self.assertIn(f'sleep {2 * bat.f["dblTapDelayMs"] + 200}', rig.scripts[3])
    self.assertEqual(bat.steps[0]['evidence'], {'flashDownload': '1 range affected (65536 bytes)', 'verified': True,
                                                'operation': {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}})
    for script in rig.scripts:
      if 'g' in script:
        self.assertEqual(script[0], 'h', script)
    self.assertIn([f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}'], rig.scripts)

  def test_the_whole_fixture_is_read_back_including_its_last_partial_block(self):
    bat, _ = self.battery(corrupt=lambda img: img.__setitem__(len(img) - 1, img[-1] ^ 1))
    with self.assertRaisesRegex(ht.StepFail, 'read back the fixture'):
      bat.run(self.files, 'v1')
    self.assertEqual(bat.steps[-1]['step'], 'reenter')

  def test_a_readback_failure_keeps_the_reentry_observations(self):
    for what, corrupt, fat in (('mismatch', lambda img: img.__setitem__(0, img[0] ^ 1), None),
                               ('not UF2', None, lambda: bytes(1024)),   # the empty CURRENT.UF2 suspected on RT1060
                               ('truncated', None, lambda: ht.make_uf2(b'x' * 256, 0x10000, 1, self.tmp)[1].read_bytes() + b'x')):
      with self.subTest(what):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        bat, rig = self.battery(corrupt=corrupt)
        if fat:
          read = ht.fat_read
          ht.fat_read = lambda *a, **k: dict(read(*a, **k), data=fat()) if a[1] == 'CURRENT.UF2' else read(*a, **k)
          self.addCleanup(setattr, ht, 'fat_read', read)
        with self.assertRaises(ht.StepFail):
          bat.run(self.files, 'v1')
        last = bat.steps[-1]
        self.assertEqual((last['step'], last['pass'], last['evidence']['failedAt']), ('reenter', False, 'readback'))
        self.assertTrue(last['evidence']['dfuCameUp'] and last['evidence']['magicConsumed'])
        self.assertEqual((last['evidence']['appIntact'], last['evidence']['claim']),
                         ('unshown', 'the write/reset sequence re-entered DFU (register retention inferred)'))

  def test_a_readback_only_failure_still_decides_the_reentry(self):
    bat, rig = self.battery(commissioning=True, corrupt=lambda img: img.__setitem__(0, img[0] ^ 1))
    with self.assertRaises(ht.StepFail):
      bat.run(self.files, 'v1')
    row = {'commissioning': True, 'tried': 'retained-register', 'steps': bat.steps, 'cleanup': {'pass': True},
           'pass': False}
    self.assertEqual(ht.reentry_decision(row), 'retained-register')

  def test_commissioning_runs_the_control_first_and_no_probe_session_before_dfu(self):
    bat, rig = self.battery(commissioning=True)
    dfu = bat.dfu
    bat.dfu = lambda v: rig.scripts.append('dfu observed') or dfu(v)
    bat.run(self.files, 'v1')
    ev = bat.steps[-1]['evidence']
    self.assertTrue(ev['controlBootedApp'] and ev['dfuCameUp'] and ev['magicConsumed'])
    aircr = [f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}']
    reenter = rig.scripts[rig.scripts.index(aircr):]
    self.assertEqual(reenter[0], aircr)                    # the control: no magic written before it
    self.assertIn('regs', reenter[1])                      # the app observed again
    self.assertEqual(reenter[2][1], f'w4 {bat.f["dblTapReg"]:08X} {bat.f["dblTapMagic"]:08X}')
    self.assertEqual(reenter[3:5], [aircr, 'dfu observed'])   # nothing opens the probe in between

  def test_a_failure_after_the_control_keeps_what_was_observed(self):
    bat, rig = self.battery(commissioning=True)
    dfu, calls = bat.dfu, []

    def flaky(v):   # the install's DFU passes; the re-entry's finds the drive mounted
      calls.append(v)
      if len(calls) > 1:
        raise ht.StepFail('/dev/sdz is mounted; refusing raw I/O')
      return dfu(v)
    bat.dfu = flaky
    with self.assertRaises(ht.StepFail):
      bat.run(self.files, 'v1')
    ev = bat.steps[-1]['evidence']
    self.assertEqual((bat.steps[-1]['step'], ev['controlBootedApp'], 'dfuCameUp' in ev), ('reenter', True, False))

  def test_a_control_that_lands_in_dfu_fails_without_a_decision(self):
    bat, rig = self.battery(commissioning=True)
    rig.double_reset = True
    with self.assertRaisesRegex(ht.StepFail, 'without the magic'):
      bat.run(self.files, 'v1')
    self.assertIs(bat.steps[-1]['evidence']['controlBootedApp'], False)

  def test_a_restore_records_a_device_gone_at_its_flush_and_fails_on_any_other_flush_failure(self):
    bat, rig = self.battery()
    files = with_blinky(self.files, bat, self.tmp)

    def flushing(out):
      return mock.patch.object(ht, 'spawn',
                               lambda cmd, *a, **k: out if 'flush' in cmd[3:4] else rig.spawn(cmd, *a, **k))
    with flushing(flush_out(ht.FLUSH_GONE, 'open', 'ENOENT')):
      out = bat.restore(files, 'v1')
    self.assertEqual((out['state'], out['evidence']['copy']['flush']['detail']),
                     ('blinky copied', 'device disappeared before flush'))
    with flushing(flush_out(1, 'fsync', 'EIO')), self.assertRaisesRegex(ht.StepFail, 'flushing /dev/sdz failed') as cm:
      bat.restore(files, 'v1')   # a raising restore is a failed cleanup: clean_up keeps the hold
    self.assertEqual((cm.exception.evidence['flush']['errno'], rig.present), ('EIO', False))   # though DFU left
    for ev in (out['evidence'], cm.exception.evidence):
      self.assertEqual(ev['operation'], {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'})

  def test_restore_reinstalls_the_record_and_leaves_dfu_after_blinky(self):
    bat, rig = self.battery()
    files, copies = with_blinky(self.files, bat, self.tmp), []
    with mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: copies.append(cmd) or rig.spawn(cmd, *a, **k)):
      out = bat.restore(files, 'v1')
    self.assertEqual((out['state'], out['evidence']['copy'], out['evidence']['blinkyReadBack']),
                     ('blinky copied', {'blocks': 2}, True))
    start = bat.f['appStart']
    images = [(start, b'\xb0' * 256), (start + 0x200, b'\xb1' * 256)]
    self.assertEqual([(a, p.read_bytes()) for a, p in files['blinkyImages']], images)
    read = ['h', *(f'verifybin {p},{a:#x}' for a, p in files['blinkyImages']), 'g']   # and the app runs on
    self.assertEqual(rig.scripts, [FLASHED(self.files['hex']), ['h', f'verifybin {self.tmp / "c.bin"},0x0', 'r', 'g'], read])
    self.assertEqual(copies[1][4], files['blinky'])   # after the target's cmake

    def session(commands, judge=True):   # a mismatch or a probe that cannot read: either fails the session
      if list(commands) == read:
        raise ht.StepFail('Verify failed')
      return rig.probe(commands, judge)
    with mock.patch.object(bat.probe, 'run', session), self.assertRaisesRegex(ht.StepFail, 'Verify failed') as cm:
      bat.restore(files, 'v1')
    self.assertEqual((rig.present, cm.exception.evidence['copy']), (False, {'blocks': 2}))   # though DFU left
    rig.present, polls = True, []
    def blip(*a):   # DFU shows once, mid-way through the quiet period, then is gone again
      if rig.present:
        return '1-2'
      polls.append(1)
      return '1-2' if len(polls) == 3 else None
    with mock.patch.object(ht, 'usb_device', blip), self.assertRaisesRegex(ht.StepFail, 'came back after the blinky copy'):
      bat.restore(files, 'v1')

  def test_the_target_transcript_is_judged_not_its_exit(self):
    bat, _ = self.battery()
    hexp = self.files['hex']
    self.assertEqual(ht.judge_jlink_target(jop(0, jlink_target(hexp), flash_script(hexp)), bat.b, hexp),
                     {'flashDownload': '1 range affected (65536 bytes)'})
    skip = 'Skipped. Contents already match'   # an already-matching image is a success
    self.assertEqual(ht.judge_jlink_target(jop(0, jlink_target(hexp, skip), flash_script(hexp)), bat.b, hexp)['flashDownload'], skip)
    cases = (('every command FAILED, exit 0', 0, JLINK_NO_PROBE, True), ('no probe, exit 1', 1, JLINK_NO_PROBE, True),
             ('another image', 0, jlink_target(self.tmp / 'other.hex'), False),
             ('no O.K.', 0, jlink_target(hexp, tail=''), False),
             ('a failure line', 0, jlink_target(hexp, tail='O.K.\nCannot connect to target.\n'), False),
             ('cut short', 0, jlink_target(hexp).replace('Script processing completed.\n', ''), False),
             ('no exit', 0, jlink_target(hexp).replace('J-Link>exit\n', ''), False),
             ('no halt', 0, jlink_target(hexp).replace(JLINK_HALTED, ''), False),
             ('no reset', 0, jlink_target(hexp).replace('J-Link>r\nReset delay: 0 ms\n' + RT_RESET, ''), False),
             ('a failed reset', 0, jlink_target(hexp).replace('J-Link>r\nReset delay: 0 ms\n' + RT_RESET,
                                                               'J-Link>r\nReset delay: 0 ms\nResetTarget failed (-1).\n'), False),
             ('reordered', 0, jlink_target(hexp).replace('J-Link>go\n', 'J-Link>gx\n').replace('J-Link>r\n', 'J-Link>go\n')
              .replace('J-Link>gx\n', 'J-Link>r\n'), False),
             ('the download repeated', 0, jlink_target(hexp).replace('J-Link>r\n', f'J-Link>loadfile {hexp}\nO.K.\nJ-Link>r\n'),
              False),
             ('O.K. only before the download', 0, jlink_target(hexp, tail='').replace("'loadfile': ", "O.K.\n'loadfile': "), False),
             ('a nonzero exit', 2, jlink_target(hexp), False), ('nothing', 0, '', False))
    for what, code, out, before in cases:
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'the J-Link flash failed') as e:
        ht.judge_jlink_target(jop(code, out, flash_script(hexp)), bat.b, hexp)
      self.assertEqual(e.exception.evidence['beforeTarget'], before, what)
      self.assertTrue(e.exception.evidence['problem'], what)

  def test_the_judged_commands_are_the_provider_scripts_and_this_hex_must_be_among_them(self):
    bat, _ = self.battery()
    hexp = self.files['hex']
    self.assertEqual([c for c in flash_script(hexp).splitlines() if c != 'exit'], ['halt', f'loadfile {hexp}', 'r', 'go'])
    for what, script in (('another HEX', flash_script(self.tmp / 'other.hex')), ('no script', None)):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'the J-Link flash failed'):
        ht.judge_jlink_target(jop(0, jlink_target(hexp), script), bat.b, hexp)

  def test_a_connect_note_is_judged_by_the_halt_it_precedes_on_any_device(self):
    hexp = self.tmp / 'tinyuf2.hex'
    out = jlink_target(hexp).replace('Cortex-M7 identified.\n', F3_UNPROTECT + 'Cortex-M4 identified.\n')
    ht.judge_jlink_target(jop(0, out, flash_script(hexp)), {'device': 'MIMXRT1011DAE5A', 'probe': '1'}, hexp)   # not an F3
    with self.assertRaises(ht.StepFail):   # the connect never completed: no halt
      ht.judge_jlink_target(jop(0, out.replace(JLINK_HALTED, ''), flash_script(hexp)),
                            {'device': 'stm32f303vc', 'probe': '1'}, hexp)

  def test_the_flash_runs_under_the_build_lock_between_two_input_checks(self):
    bat, rig = self.battery()
    fl, hexp = self.files['flash'], self.files['hex']
    judge = lambda code, out: ht.judge_jlink_target(jop(code, out, flash_script(hexp)), bat.b, hexp)   # noqa: E731
    before = lambda code, out: ht.stopped_before_target(code, out, bat.b['probe'])   # noqa: E731

    def flash(run):
      return one_attempt(run(['JLinkExe', '-CommandFile', str(self.tmp / 'x.jlink')], timeout=5))
    (self.tmp / 'x.jlink').write_text(f'halt\nloadfile {hexp}\nr\ngo\nexit\n')
    with self.subTest('a build holds the dir'), ht.cb.build_lock(fl['root']), \
         self.assertRaisesRegex(ht.StepFail, 'in use by a build or another flash'):
      bat.flash_target(fl, flash, judge, before, 'JLinkExe', 5)
    good = hexp.read_text()
    hexp.write_text('changed')
    with self.subTest('an input changed'), self.assertRaisesRegex(ht.StepFail, 'changed before the flash'):
      bat.flash_target(fl, flash, judge, before, 'JLinkExe', 5)
    hexp.write_text(good)
    self.assertEqual((rig.scripts, bat.touched), ([], False))   # none of these ran the tool
    for what, result, touched in (('no probe', (1, JLINK_NO_PROBE), False),
                                  ('the target reached', (1, jlink_target(hexp, tail='Cannot connect to target.\n')), True)):
      bat.touched = False
      with self.subTest(what), mock.patch.object(ht, 'spawn', lambda *a, r=result, **k: r), \
           self.assertRaisesRegex(ht.StepFail, 'the J-Link flash failed'):
        bat.flash_target(fl, flash, judge, before, 'JLinkExe', 5)
      self.assertEqual(bat.touched, touched, what)
    bat.touched = False
    spawn = rig.spawn
    with self.subTest('rebuilt while flashing'), \
         mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: (hexp.write_text('rebuilt'), spawn(cmd, *a, **k))[1]), \
         self.assertRaisesRegex(ht.StepFail, 'changed while flashing') as e:
      bat.flash_target(fl, flash, judge, before, 'JLinkExe', 5)
    self.assertEqual((bat.touched, e.exception.evidence['flashDownload']), (True, '1 range affected (65536 bytes)'))

  def test_dfu_after_an_install_reenters_only_when_dfu_never_enumerates(self):
    aircr = [f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}']
    for what, reentry, survives, version, err in (
        ('a valid app booted', 'retained-register', True, 'v1', None),
        ('uncommissioned', None, True, 'v1', 'has no retained-register re-entry'),
        ('another failure', 'retained-register', False, 'v2', 'INFO_UF2')):
      with self.subTest(what):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        bat, rig = self.battery(reentry=reentry)
        rig.app_survives = survives
        bat.install(self.files)
        if err:
          with self.assertRaisesRegex(ht.StepFail, err):
            bat.dfu_after_install(version)
          self.assertNotIn(aircr, rig.scripts)
        else:
          ev = bat.dfu_after_install(version)
          self.assertTrue(ev['dfuCameUp'] and ev['magicConsumed'])
          self.assertIn('did not enumerate after the install', ev['claim'])
          self.assertIn(aircr, rig.scripts)
    rig.app_survives = True   # the last case's rig: a re-entry whose final register read fails keeps what it saw
    bat.install(self.files)
    with mock.patch.object(bat.probe, 'mem32', side_effect=ht.StepFail('mem32 read gave no value')), \
         self.assertRaisesRegex(ht.StepFail, 'no value') as e:
      bat.dfu_after_install('v1')
    self.assertEqual((e.exception.evidence['dfuCameUp'], e.exception.evidence['usb']), (True, '1-2'))

  def test_a_wrong_version_on_the_drive_fails_dfu(self):
    bat, _ = self.battery()
    with self.assertRaisesRegex(ht.StepFail, 'INFO_UF2'):
      bat.run(self.files, 'v2')

  def test_a_left_magic_is_cleared_right_after_dfu_and_read_back(self):
    bat, rig = self.battery()
    reg = bat.f['dblTapReg']
    rig.mem[reg] = bat.f['dblTapMagic']
    dfu = bat.dfu
    bat.dfu = lambda v: rig.scripts.append('dfu observed') or dfu(v)
    bat.run(self.files, 'v1')
    ev = [x for x in bat.steps if x['step'] == 'dfu'][0]['evidence']
    self.assertEqual(ev['dblTapReg'], '0x0')
    self.assertEqual(rig.scripts[2:4], ['dfu observed', ['h', f'w4 {reg:08X} 00000000', f'mem32 {reg:08X} 1', 'g']])

  def test_a_double_tap_clear_that_does_not_read_back_fails_dfu(self):
    bat, rig = self.battery()
    real = rig.probe
    rig.probe = lambda commands, judge=True: real([c for c in commands if not c.startswith('w4 ')], judge)
    bat.probe.run = rig.probe
    rig.mem[bat.f['dblTapReg']] = bat.f['dblTapMagic']
    with self.assertRaisesRegex(ht.StepFail, 'reads back'):
      bat.run(self.files, 'v1')
    self.assertEqual([(x['step'], x['pass']) for x in bat.steps][-1], ('dfu', False))

  def test_a_write_the_bus_dropped_fails_its_read_back(self):
    bat, rig = self.battery()
    rig.probe = lambda commands, judge=True: 'J-Link>mem32 4002C05C 1\n4002C05C = 00000000 \n'
    bat.probe.run = rig.probe
    with self.assertRaisesRegex(ht.StepFail, 'reads back 00000000'):
      bat.probe.write32(0x4002C05C, 0xF01669EF)

  def test_the_rt_reset_note_passes_on_any_device_once_its_reset_completed(self):
    session = jlink_session(('h', JLINK_CONNECT + JLINK_HALTED), ('r', 'Reset delay: 0 ms\n' + RT_RESET), ('g', ''))
    probe = ht.Probe(jlink_board('1', 'LPC55S69_M33_0'), self.tmp, None)   # not an RT
    with mock.patch.object(ht, 'spawn', lambda *a, **k: (0, session)):
      probe.run(['h', 'r', 'g'])

  def test_each_command_passes_only_on_its_own_completion_line(self):
    bin_cmd, w4 = 'verifybin /b/tinyuf2.bin,0x60000000', 'w4 4002C05C F01669EF'
    commands = ['sleep 1000', 'h', bin_cmd, 'mem32 4002C05C 1', w4, 'regs', 'r', 'g']
    good = {'sleep 1000': 'Sleep(1000)\n', 'h': JLINK_CONNECT + JLINK_HALTED,
            bin_cmd: ('Loading binary file /b/tinyuf2.bin\nReading 28980 bytes data from target memory @ 0x60000000.\n'
                      'Verify successful.\n'),
            'mem32 4002C05C 1': '4002C05C = F01669EF \n', w4: 'Writing F01669EF -> 4002C05C\n',
            'regs': JLINK_HALTED, 'r': 'Reset delay: 0 ms\n' + RT_RESET, 'g': "Memory map 'after startup completion point' is active\n"}
    self.assertTrue(jlink_ok(jlink_session(*good.items()), commands))
    bad = {'sleep 1000': 'Sleep(100)\n', 'h': JLINK_CONNECT + 'Failed to halt CPU.\n',
           bin_cmd: 'Verify failed @ address 0x60000000.\nExpected A5 read FF\nERROR: Verify failed.\n',
           'mem32 4002C05C 1': 'Could not read memory.\n', w4: 'Writing F01669EF -> 4002C05D\n', 'regs': '',
           'r': 'Reset delay: 0 ms\nResetTarget() start\nResetTarget failed (-1).\nFailed to halt CPU.\n',
           'g': '****** Error: CPU is not halted\n'}
    for c in commands:
      with self.subTest(c):
        self.assertFalse(jlink_ok(jlink_session(*dict(good, **{c: bad[c]}).items()), commands))
    # JLinkExe V9.84's own diagnostics (its binary's strings), in a chunk whose command printed no completion line or
    # printed it first
    for line in ('Error occurred: Could not connect to the target device.', '****** Error: Could not read current PC',
                 'Could not read memory.', 'Could not write memory.', 'Error while reading data. Error: 1.',
                 'Failed to reconnect to device.', 'CPU not halted. Error 1 while requesting CPU state'):
      for c in ('g', 'h', 'mem32 4002C05C 1'):
        with self.subTest(line=line, command=c):
          self.assertFalse(jlink_ok(jlink_session(*dict(good, **{c: good[c] + line + '\n'}).items()), commands))
    for what, out in (('missing', jlink_session(*[(c, o) for c, o in good.items() if c != 'regs'])),
                      ('reordered', jlink_session(*sorted(good.items(), key=lambda x: x[0] == 'r'))),
                      ('repeated', jlink_session(*good.items(), ('g', ''))),
                      ('ended at a failed verify', ''.join(f'J-Link>{c}\n{good[c]}' for c in commands[:2]) +
                       f'J-Link>{bin_cmd}\n{bad[bin_cmd]}Script processing completed.\n'),
                      ('no exit', jlink_session(*good.items()).replace('J-Link>exit\n', '')),
                      ('script not completed', jlink_session(*good.items()).replace('Script processing completed.\n', '')),
                      ('nothing', '')):
      with self.subTest(what):
        self.assertFalse(jlink_ok(out, commands))

  def test_only_the_probe_connect_crash_is_retried_once_and_any_crash_fails(self):
    probe = ht.Probe(jlink_board('000726129165', 'd'), self.tmp, self.tmp / 'hil.log')
    banner = 'Connecting to J-Link ...O.K.\nFirmware: J-Link LPCXpresso V2\nS/N: 726129165\n'
    segv, abort = (-11, banner), (-6, banner + 'double free or corruption (top)\n')
    ok = (0, jlink_session(('h', JLINK_CONNECT + JLINK_HALTED)))
    cases = (([segv, ok], True, 1), ([abort, ok], True, 1),
             ([segv, segv], False, 1),                                              # retried once only
             ([(-9, ''), ok], False, 0),                                            # no transcript: state unknown
             ([(-11, banner + 'VTref=3.300V\n'), ok], False, 0),                    # past the probe connect
             ([(-11, banner.replace('726129165', '1')), ok], False, 0),             # another probe's serial
             ([(-11, banner + 'Connecting to target via SWD\n'), ok], False, 0))
    for outcomes, passes, retries in cases:
      for judge in (True, False):
        calls = iter(outcomes)
        probe.retried.clear()
        with self.subTest(outcomes=outcomes, judge=judge), mock.patch.object(ht, 'JLINK_RETRY_DELAY', 0), \
             mock.patch.object(ht, 'spawn', lambda *a, **k: next(calls)):
          if passes:
            probe.run(['h'], judge=judge)
          else:
            with self.assertRaisesRegex(ht.StepFail, r'exit -\d+'):
              probe.run(['h'], judge=judge)
          self.assertEqual(len(probe.retried), retries)

  def test_a_reset_session_passes_only_once_its_write_was_issued_on_a_connected_target(self):
    aircr = [f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}']
    issued = f'J-Link>{aircr[0]}\nCortex-M4 identified.\nWriting 05FA0004 -> E000ED0C\n'
    f3 = ht.Probe(jlink_board('1', 'stm32f303vc'), self.tmp, None)
    for what, code, out in (('dropped after the write', 1, issued + 'Cannot read register 15 (R15)\n'),
                            ('after the F3 unprotect note', 0, issued.replace('Cortex-M4', F3_UNPROTECT + 'Cortex-M4'))):
      with self.subTest(what), mock.patch.object(ht, 'spawn', lambda *a, c=code, o=out, **k: (c, o)):
        f3.run(aircr, judge=False)
    for what, code, out in (('never connected', 1, f'J-Link>{aircr[0]}\nError occurred: Could not connect to the target device.\n'),
                            ('unlock alone', 1, f'J-Link>{aircr[0]}\nFailed to unlock device.\nWriting 05FA0004 -> E000ED0C\n'),
                            ('a failure before the write', 1, issued.replace('Writing', 'ERROR: Wrong DM-AP IDCODE\nWriting')),
                            ('no echo', 1, issued.replace(f'J-Link>{aircr[0]}\n', '')),
                            ('no transcript', 0, '')):
      with self.subTest(what), mock.patch.object(ht, 'spawn', lambda *a, c=code, o=out, **k: (c, o)), \
           self.assertRaisesRegex(ht.StepFail, 'reset write was not issued'):
        f3.run(aircr, judge=False)

  def test_an_f4_session_connects_as_its_core_and_others_as_the_roster_device(self):
    for device, want in (('stm32f411ve', 'Cortex-M4'), ('stm32f407vg', 'Cortex-M4'), ('stm32f303vc', 'stm32f303vc')):
      probe = ht.Probe(jlink_board('1', device), self.tmp, None)
      seen = []
      with self.subTest(device), mock.patch.object(ht, 'spawn', lambda cmd, *a, **k: seen.append(cmd) or
                                                   (0, jlink_session(('h', JLINK_CONNECT + JLINK_HALTED)))):
        probe.run(['h'])
      self.assertEqual(seen[0][seen[0].index('-device') + 1], want)

  def test_a_reset_passes_only_once_its_sequence_ended(self):
    generic = ('Reset delay: 0 ms\nReset type: NORMAL (https://kb.segger.com/J-Link_Reset_Strategies)\n'
               'Reset: Halt core after reset via DEMCR.VC_CORERESET.\nReset: Reset device via AIRCR.SYSRESETREQ.\n')
    lpc55 = ('Reset delay: 0 ms\nResetTarget() start\nReset strategy selected in debugger ignored. Performing device specific '
             'reset.\nReset handler addr: 0x0000027C\nResetTarget() end - Took 209ms\nDevice specific reset executed.\n')
    rt = 'Reset delay: 0 ms\n' + RT_RESET + 'AfterResetTarget() start\nAfterResetTarget() end - Took 1.76ms\n'
    for what, chunk, passes in (('generic (bench, nRF52840/STM32F303VC/RP2350)', generic, True),
                                ('device script (bench, lpcxpresso55s69)', lpc55, True),
                                ('device script with its after-reset (bench, imxrt1064_evk)', rt, True),
                                ('the delay only', 'Reset delay: 0 ms\n', False),
                                ('the script started only', 'Reset delay: 0 ms\nResetTarget() start\n', False),
                                ('the script ended without its reset', 'Reset delay: 0 ms\nResetTarget() start\n'
                                 'ResetTarget() end - Took 2ms\n', False),
                                ('the after-reset started only', rt.replace('AfterResetTarget() end - Took 1.76ms\n', ''), False),
                                ('the generic sequence cut short', generic.replace('Reset: Reset device via AIRCR.SYSRESETREQ.\n', ''),
                                 False),
                                ('a line after the generic sequence', generic + 'Reset: Core did not halt after reset.\n', False),
                                ('a device script unfinished at its generic step (bench, R7FA8M1AH)',
                                 generic.replace('Reset type:', 'ResetTarget() start\nReset type:'), False),
                                ('a device script finished after its generic step (bench, R7FA8M1AH)',
                                 generic.replace('Reset type:', 'ResetTarget() start\nReset type:') +
                                 'ResetTarget() end - Took 30ms\nDevice specific reset executed.\n', True)):
      with self.subTest(what):
        self.assertEqual(jlink_ok(jlink_session(('r', chunk), ('g', '')), ['r', 'g']), passes)

  def test_a_failed_reset_fails_the_session_that_outlived_it(self):
    # the reset's lines as the bench recorded them on lpcxpresso55s69; the script went on past it
    out = jlink_session(('r', 'Reset delay: 0 ms\nResetTarget() start\nResetTarget failed (-1).\nFailed to halt CPU.\n'),
                        ('g', ''))
    probe = ht.Probe(jlink_board('1', 'd'), self.tmp, None)
    with mock.patch.object(ht, 'spawn', lambda *a, **k: (0, out)), self.assertRaisesRegex(ht.StepFail, 'JLinkExe failed'):
      probe.run(['r', 'g'])


def updater(path, bin_path, facts, tail=b''):
  """An in-place updater of `bin_path`: uf2conv's layout, 256 bytes a block from binBase, zero padded."""
  img = Path(bin_path).read_bytes()
  img += bytes(-len(img) % 256)
  path.write_bytes(ht.pack_uf2([(facts['binBase'] + i, img[i:i + 256]) for i in range(0, len(img), 256)],
                               facts['family']) + tail)
  return path


# the writer's write outstanding across the reset session, which runs at the fake clock's 1e-3
OVERLAP = {'ok': True, 'phase': 'write', 'writeStart': 0.0, 'writeEnd': 1e9, 'end': 1e9}


class UpdateRun(BatteryRun):
  """The update battery over the fake probe and drive: the plumbing of each step, not the rig."""

  def update_battery(self):
    bat, rig = self.battery()
    f = bat.f
    self.imgs = {}
    for name, version in (('candidate', b'v1'), ('variant', b'hil-update')):
      b = bootloader_bin(self.tmp / f'{name}.bin', size=0x2100, version=version)
      self.imgs[name] = {'bin': b, 'uf2': updater(self.tmp / f'{name}.uf2', b, f), 'version': version.decode()}
      self.imgs[name]['blocks'] = ht.parse_uf2(self.imgs[name]['uf2'].read_bytes())
    self.files['update'] = dict(self.imgs, sector=0x1000)
    rig.version, gone = 'v1', [0]

    def fat_read(dev, name, length, log, offset=0, timeout=None):
      return dict(rig.fat_read(dev, name, length, log, offset), data=(
        f'TinyUF2 Bootloader {rig.version}\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
        f'Flash Size: 0x{f["flashSize"]:08X} bytes').encode())
    spawn = rig.spawn

    def copies(cmd, log, timeout, cwd=None, **k):
      if cmd[0] == 'mcopy':   # TinyUF2 writes its region, resets and comes back running the updater's bootloader
        rig.version = next(i['version'] for i in self.imgs.values() if str(i['uf2']) == str(cmd[-2]))
        gone[0] = 1
        return 0, ''
      if cmd[0] == 'JLinkExe':
        rig.version = 'v1'
      return spawn(cmd, log, timeout, cwd, **k)

    def usb_device(*a):
      if gone[0]:
        gone[0] -= 1
        return None
      return '1-2' if rig.present else None
    for p in (mock.patch.object(ht, 'fat_read', fat_read), mock.patch.object(ht, 'spawn', copies),
              mock.patch.object(ht, 'usb_device', usb_device)):
      p.start()
      self.addCleanup(p.stop)
    return bat, rig

  def interrupt_rig(self, write, inflight=1, after='1fc9:0145'):
    """The interrupt's child, block layer and USB port: `write` the child's JSON (the reset session runs at the fake
    clock's 1e-3), `after` what the port shows."""
    launched = []
    child = mock.Mock(poll=lambda: None if inflight else 0)
    for p in (mock.patch.object(ht, 'launch', lambda cmd, log: launched.append(cmd) or child),
              mock.patch.object(ht, 'collect', lambda p, cmd, log, timeout: (0 if write.get('ok') else 1, json.dumps(write))),
              mock.patch.object(ht, 'inflight_writes', lambda dev: inflight),
              mock.patch.object(ht, 'usb_at', lambda path: after)):
      p.start()
      self.addCleanup(p.stop)
    return launched

  def test_every_update_step_passes_and_proves_each_replacement_by_identity(self):
    bat, rig = self.update_battery()
    launched = self.interrupt_rig(dict(OVERLAP, ok=False, errno='EIO'))
    bat.run_update(self.files, 'v1')
    self.assertEqual([x['step'] for x in bat.steps if x['pass']], list(ht.STEPS['update']))
    verifies = [c for s in rig.scripts for c in s if c.startswith('verifybin ')]
    self.assertEqual([Path(v.split()[1].split(',')[0]).name for v in verifies],
                     ['c.bin', 'variant.bin', 'candidate.bin', 'c.bin'])   # install, both updates, recover
    ev = {x['step']: x['evidence'] for x in bat.steps}
    self.assertEqual((ev['update-variant']['dfu'], ev['update-variant']['dfuAfterReset']),
                     ('TinyUF2 Bootloader hil-update', 'TinyUF2 Bootloader hil-update'))
    self.assertEqual(ev['update']['dfu'], 'TinyUF2 Bootloader v1')
    it = ev['interrupt']
    self.assertEqual((it['trigger'], it['writeInFlight'], it['afterReset'], it['passes'], it['usb']),
                     ('write in flight', True, '1fc9:0145', ht.INTERRUPT_PASSES, {'left': False, 'seen': ['1fc9:0145']}))
    self.assertIn('inferred', it['claim'])
    (cmd,) = launched
    self.assertEqual(cmd[3:5] + cmd[-2:], ['uf2-write', '--dev', '--offset', str(ht.INTERRUPT_OFFSET)])
    self.assertIn([f'w4 {ht.SCB_AIRCR:08X} {ht.AIRCR_SYSRESETREQ:08X}'], rig.scripts)
    self.assertTrue(ev['recover']['verified'])
    self.assertEqual(ev['recover']['dfu'], 'TinyUF2 Bootloader v1')

  def test_only_a_write_outstanding_across_the_whole_reset_session_is_mid_write(self):
    for what, write, inflight in (('ended before the reset', dict(OVERLAP, writeEnd=0.0), 0),
                                  ('failed before the reset ended (EINVAL at once)',
                                   dict(OVERLAP, ok=False, errno='EINVAL', writeEnd=1e-3), 1),
                                  ('started after the reset began', dict(OVERLAP, writeStart=0.5), 1),
                                  ('failed at its open', {'ok': False, 'phase': 'open', 'errno': 'ENOENT', 'end': 1e9}, 1),
                                  ('no timestamps', {'ok': False, 'phase': 'write'}, 1)):
      with self.subTest(what):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        bat, rig = self.update_battery()
        self.interrupt_rig(write, inflight=inflight)
        with self.assertRaisesRegex(ht.NotInterrupted, 'did not overlap') as e:
          bat.interrupt(self.files['update'])
        self.assertIs(e.exception.evidence['writeInFlight'], False)

  def test_a_missed_interruption_fails_the_run_after_the_board_is_recovered(self):
    bat, rig = self.update_battery()
    self.interrupt_rig(dict(OVERLAP, writeEnd=0.0), inflight=0)
    with self.assertRaises(ht.NotInterrupted):
      bat.run_update(self.files, 'v1')
    self.assertEqual([(x['step'], x['pass']) for x in bat.steps][-2:], [('interrupt', False), ('recover', True)])
    self.assertEqual(bat.at, 'interrupt')

  def test_a_recover_whose_dfu_check_does_not_pass_keeps_its_flash(self):
    for exc in (ht.StepFail('no DFU', {'own': 1}), ht.Interrupted('SIGTERM')):
      with self.subTest(type(exc).__name__):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        bat, rig = self.update_battery()
        self.interrupt_rig(OVERLAP)
        with mock.patch.object(bat, 'dfu_after_install', side_effect=[bat.dfu_after_install('v1'), exc]), \
             self.assertRaises(type(exc)) as cm:
          bat.run_update(self.files, 'v1')
        self.assertIs(cm.exception, exc)
        failed = [(x['step'], x['evidence']) for x in bat.steps if not x['pass']]
        self.assertEqual(failed, [('recover', exc.evidence)] if isinstance(exc, ht.StepFail) else [])
        ev = getattr(exc, 'evidence', {})
        self.assertEqual((ev.get('own'), ev.get('verified'), ev.get('operation')), (
          1 if failed else None, True, {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}))

  def test_a_device_the_host_kept_through_the_reset_still_passes(self):
    bat, rig = self.update_battery()
    self.interrupt_rig(OVERLAP, after='239a:00e1 UID')   # never left: a reset into an identical DFU
    ev = bat.interrupt(self.files['update'])
    self.assertEqual((ev['writeInFlight'], ev['usb']['left'], ev['afterReset']), (True, False, '239a:00e1 UID'))

  def test_an_update_is_seen_by_its_version_even_when_the_device_never_leaves(self):
    bat, rig = self.update_battery()
    read, stale = ht.fat_read, [2]

    def lagging(dev, name, length, log, offset=0, timeout=None):   # the old bootloader's drive is read first
      r = read(dev, name, length, log, offset)
      if name == 'INFO_UF2.TXT' and stale[0]:
        stale[0] -= 1
        r = dict(r, data=r['data'].replace(rig.version.encode(), b'v1'))
      return r
    with mock.patch.object(ht, 'fat_read', lagging), mock.patch.object(ht, 'usb_device', lambda *a: '1-2'):
      ev = bat.update_to(self.imgs['variant'])
    self.assertEqual((ev['dfu'], stale[0]), ('TinyUF2 Bootloader hil-update', 0))

  def test_an_updater_that_brings_another_version_fails_its_step(self):
    bat, rig = self.update_battery()
    with self.assertRaisesRegex(ht.StepFail, 'INFO_UF2.TXT does not match'):   # the drive still names the variant's
      bat.update_to(dict(self.imgs['variant'], version='other'))
    self.assertGreaterEqual(rig.clock[0], 2 * ht.USB_TIMEOUT)   # read again until the bound

  def test_a_version_named_after_the_bound_is_no_pass_and_each_read_gets_what_is_left(self):
    bat, rig = self.update_battery()
    budgets, reads = [], [25, 25, 9]   # two stale reads, then the right version at 59 s

    def dfu(version, timeout=ht.USB_TIMEOUT):
      budgets.append(timeout)
      rig.clock[0] += reads.pop(0)
      if reads:
        raise ht.StepFail('INFO_UF2.TXT does not match this build')
      return {'info': f'TinyUF2 Bootloader {version}'}
    bat.dfu = dfu
    with self.assertRaisesRegex(ht.StepFail, f'did not name hil-update within {2 * ht.USB_TIMEOUT}s'):
      bat.await_version('hil-update')
    self.assertEqual(len(budgets), 2)   # nothing left for a third attempt
    self.assertAlmostEqual(budgets[0], 2 * ht.USB_TIMEOUT, delta=0.01)
    self.assertLess(budgets[1], 2 * ht.USB_TIMEOUT - 25)
    bat.dfu, reads[:] = dfu, [10, 31]   # the read that names it ends past the bound
    rig.clock[0] = 0.0
    with self.assertRaisesRegex(ht.StepFail, 'did not name'):
      bat.await_version('hil-update')

  def test_dfu_holds_its_sequential_waits_and_read_to_one_bound(self):
    bat, rig = self.update_battery()
    clock, given = rig.clock, []

    def takes(what, result):   # each operation runs up to 39 s, never past what it is given
      def op(*a, timeout=None, **k):
        bound = timeout if timeout is not None else a[1]
        given.append((what, bound))
        clock[0] += min(bound, 39)
        return result(*a) if callable(result) else result
      return op
    read = ht.fat_read
    waits = iter(['1-2', '/dev/sdz'])
    with mock.patch.object(ht, 'wait_for', lambda fn, timeout, what, fail=None: takes('wait', next(waits))(fn, timeout)), \
         mock.patch.object(ht, 'check_block', takes('block', 0.0)), \
         mock.patch.object(ht, 'fat_read', takes('read', lambda *a: read(*a))):
      start = clock[0]
      with self.assertRaisesRegex(ht.StepFail, 'past their 40s bound'):
        bat.dfu('v1', 40)
      self.assertLessEqual(clock[0] - start, 40)
      self.assertEqual([w for w, _ in given], ['wait', 'wait'])   # nothing left for the access wait or the read
      self.assertAlmostEqual(given[1][1], 1, delta=0.01)
      given.clear()
      waits, clock[0] = iter(['1-2', '/dev/sdz']), 0.0
      bat.dfu('v1', 200)   # with room for all four, each still gets only what is left, the access wait its own cap
    self.assertEqual([w for w, _ in given], ['wait', 'wait', 'block', 'read'])
    self.assertEqual([round(b, 2) for _, b in given], [200, 161, ht.UDEV_TIMEOUT, 161 - 39 - ht.UDEV_TIMEOUT])

  def test_the_usb_watcher_ends_however_the_interrupt_does(self):
    bat, rig = self.update_battery()
    self.interrupt_rig(OVERLAP)
    watchers, real = [], ht.UsbWatch

    def watch(path):
      watchers.append(real(path))
      return watchers[-1]

    def reset_fails():
      raise ht.StepFail('the reset write was not issued on a connected target')
    with mock.patch.object(ht, 'UsbWatch', watch):
      for what, patch in (('reset', mock.patch.object(bat, 'sysreset', reset_fails)),
                          ('launch', mock.patch.object(ht, 'launch', side_effect=OSError('no python'))),
                          ('collect', mock.patch.object(ht, 'collect', side_effect=ht.SpawnTimeout('stuck', '', [])))):
        with self.subTest(what), patch, self.assertRaises((ht.StepFail, OSError)) as cm:
          bat.interrupt(self.files['update'])
        self.assertFalse(watchers[-1].thread.is_alive())
        self.assertTrue(watchers[-1].done.is_set())
        if what == 'collect':   # a stuck write's evidence still carries what the port did
          self.assertEqual((sorted(cm.exception.evidence['usb']), cm.exception.evidence['survivors']),
                           (['left', 'seen'], []))

  def test_the_interrupt_payload_alternates_both_updaters_without_their_last_blocks(self):
    self.update_battery()
    data = ht.interleaved(self.files['update'], 3)
    blocks = ht.parse_uf2(data)
    n = len(self.imgs['variant']['blocks'])
    self.assertEqual(len(blocks), 3 * (n - 1))
    for i, name in enumerate(('variant', 'candidate', 'variant')):
      self.assertEqual([b['data'] for b in blocks[i * (n - 1):(i + 1) * (n - 1)]],
                       [b['data'] for b in self.imgs[name]['blocks'][:-1]])


class UpdateAdmission(Tmp):
  """The update battery's records: the candidate's updater and a variant's, each the bootloader written in place."""

  def setUp(self):
    super().setUp()
    self.board = self.load(rt_roster(self.tmp), 'imxrt1060_evk')
    self.facts = dict(board_facts(self.board), flashCache=0x1000)   # board_flash.c's _flash_cache
    self.now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}
    for p in (mock.patch.object(ht.cb, 'identity', lambda ports: self.now),
              mock.patch.object(ht, 'record_facts', lambda record, board, workdir: self.facts)):
      p.start()
      self.addCleanup(p.stop)

  def record(self, name, version, size=0x2100, uf2=True, data=None):
    build = self.tmp / name
    (build / '_bin' / 'apps').mkdir(parents=True)
    b = bootloader_bin(build / '_bin' / 'tinyuf2.bin', size=size, board_id=b'MIMXRT1060-EVK-revA', version=version)
    if data is not None:
      b.write_bytes(data)
    rels = ['_bin/tinyuf2.bin']
    if uf2:
      updater(build / '_bin' / 'apps' / 'update-tinyuf2.uf2', b, self.facts)
      rels.append(ht.UPDATE_UF2)
    rec = self.tmp / f'{name}.json'
    row = {'board': 'imxrt1060_evk', 'status': 'ok', 'backend': 'cmake', 'buildDir': str(build),
           'sha256': {r: ht.sha256(build / r) for r in rels}}
    rec.write_text(json.dumps({'pass': True, 'input': self.now, 'agentrc': AGENTRC, 'boards': [row], 'defines': ['CFLAGS_CLI=x']}))
    return rec, build

  def candidate(self):
    _, build = self.record('cand', b'v1')
    files = {'bin': build / '_bin' / 'tinyuf2.bin', 'updater': build / '_bin' / 'apps' / 'update-tinyuf2.uf2'}
    return files, {'version': 'v1', 'buildRecord': 'cand.json'}

  def test_a_variant_that_differs_is_admitted_with_its_identity(self):
    files, fw = self.candidate()
    rec, build = self.record('var', b'hil-update')
    imgs, report = ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', files, fw)
    self.assertEqual((imgs['variant']['version'], imgs['candidate']['version'], imgs['sector']), ('hil-update', 'v1', 0x1000))
    self.assertEqual(imgs['variant']['bin'], self.tmp / 'run' / 'variant' / '_bin' / 'tinyuf2.bin')   # a copy
    self.assertEqual(report['differingSectors'], [hex(self.facts['binBase'])])
    self.assertEqual((report['variant']['defines'], report['variant']['sha256']),
                     (['CFLAGS_CLI=x'], ht.sha256(build / '_bin' / 'tinyuf2.bin')))

  def test_an_identical_variant_or_one_without_an_updater_is_refused(self):
    files, fw = self.candidate()
    for what, (version, uf2), error in (('the same version', (b'v1', True), "its version is the candidate's"),
                                        ('no updater', (b'x', False), 'no _bin/apps/update-tinyuf2.uf2')):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, error):
        rec, _ = self.record(f'var-{len(what)}', version, uf2=uf2)
        ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', files, fw)

  def test_a_variant_that_differs_only_where_the_candidate_writes_nothing_is_refused(self):
    def body(version):
      return b'TinyUF2 Bootloader ' + version + b'\r\nBoard-ID: MIMXRT1060-EVK-revA\r\n'
    head = b'\xa5' * 0x2000   # what both write but their last blocks
    _, cand = self.record('cand', b'v1', data=head + body(b'v1').ljust(0x100, b'\xff'))
    files = {'bin': cand / '_bin' / 'tinyuf2.bin', 'updater': cand / '_bin' / 'apps' / 'update-tinyuf2.uf2'}
    rec, _ = self.record('var', b'v2', data=head + body(b'v2').ljust(0x200, b'\xff'))
    with self.assertRaisesRegex(ht.Refused, 'would program nothing'):
      ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', files, {'version': 'v1', 'buildRecord': 'c'})

  def test_a_variant_off_the_checkout_is_refused(self):
    files, fw = self.candidate()
    rec, _ = self.record('var', b'hil-update')
    self.now = dict(self.now, head='h2')
    with self.assertRaisesRegex(ht.Refused, 'head h differs from the checkout now'):
      ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', files, fw)

  def test_a_candidate_without_an_updater_or_another_port_is_refused(self):
    files, fw = self.candidate()
    rec, _ = self.record('var', b'hil-update')
    with self.assertRaisesRegex(ht.Refused, 'notImplemented: self-update'):
      ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', {'bin': files['bin']}, fw)
    lpc = self.load(roster(self.tmp))
    with self.assertRaisesRegex(ht.Refused, 'no update battery for ports/lpc55 .* stay uncovered'):
      ht.admit_update(rec, lpc, board_facts(lpc), self.tmp / 'run', files, fw)

  def test_a_candidate_without_a_flash_cache_is_refused(self):
    files, fw = self.candidate()
    rec, _ = self.record('var', b'hil-update')
    del self.facts['flashCache']
    with self.assertRaisesRegex(ht.Refused, 'tinyuf2.elf has no _flash_cache, so the update sector is unknown'):
      ht.admit_update(rec, self.board, self.facts, self.tmp / 'run', files, fw)

  def test_an_updater_must_lay_out_its_bin_in_place(self):
    b = bootloader_bin(self.tmp / 'b.bin', size=0x300, board_id=b'MIMXRT1060-EVK-revA')
    good = updater(self.tmp / 'good.uf2', b, self.facts)
    self.assertEqual(len(ht.updater_image(good, b, self.facts, 'u')), 3)
    img = b.read_bytes() + bytes(0x100)
    cases = {'not in place': ht.pack_uf2([(self.facts['binBase'] + 0x100 + i, img[i:i + 256]) for i in range(0, 0x300, 256)],
                                         self.facts['family']),
             'another family': ht.pack_uf2([(self.facts['binBase'] + i, img[i:i + 256]) for i in range(0, 0x300, 256)], 1),
             'other bytes': ht.pack_uf2([(self.facts['binBase'] + i, bytes(256)) for i in range(0, 0x300, 256)],
                                        self.facts['family']),
             'more after it': ht.pack_uf2([(self.facts['binBase'] + i, img[i:i + 256]) for i in range(0, 0x400, 256)],
                                          self.facts['family'])}
    for what, data in cases.items():
      with self.subTest(what), self.assertRaises(ht.Refused):
        (self.tmp / 'bad.uf2').write_bytes(data)
        ht.updater_image(self.tmp / 'bad.uf2', b, self.facts, 'u')

  def test_run_takes_the_update_battery_only_on_a_commissioned_board_and_its_own_steps(self):
    args = mock.Mock(build_record='rec.json', fail_at=None, try_reentry='retained-register', update_record='v.json')
    with self.assertRaisesRegex(ht.Refused, 'never with --try-reentry'):
      ht.run_board(args, self.board, self.facts, None, self.tmp)
    args = mock.Mock(build_record='rec.json', fail_at='interrupt', try_reentry=None, update_record=None)
    with self.assertRaisesRegex(ht.Refused, 'no step interrupt'):
      ht.run_board(args, self.board, self.facts, None, self.tmp)


class Uf2Write(Tmp):
  """The interrupt's writer child, on a plain file (tmpfs has no O_DIRECT)."""

  def test_one_write_at_the_offset_and_its_times(self):
    dev, src = self.tmp / 'dev', self.tmp / 'src'
    dev.write_bytes(bytes(4096))
    src.write_bytes(b'\x5a' * 1024)
    out = io.StringIO()
    with mock.patch.object(ht, 'WRITE_FLAGS', os.O_WRONLY), contextlib.redirect_stdout(out):
      code = ht.uf2_write_main(argparse.Namespace(dev=str(dev), file=str(src), offset=2048))
    res = json.loads(out.getvalue())
    self.assertEqual((code, res['ok'], res['written'], res['phase']), (0, True, 1024, 'write'))
    self.assertLessEqual(res['writeStart'], res['writeEnd'])
    self.assertLessEqual(res['writeEnd'], res['end'])
    self.assertEqual(dev.read_bytes(), bytes(2048) + b'\x5a' * 1024 + bytes(1024))

  def test_a_device_gone_fails_at_its_open(self):
    src = self.tmp / 'src'
    src.write_bytes(bytes(512))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      code = ht.uf2_write_main(argparse.Namespace(dev=str(self.tmp / 'gone'), file=str(src), offset=0))
    res = json.loads(out.getvalue())
    self.assertEqual((code, res['ok'], res['phase'], res['errno']), (1, False, 'open', 'ENOENT'))


class StaysAway(unittest.TestCase):
  def test_the_window_end_is_sampled_after_the_last_sleep(self):
    clock = [0.0]
    sleep = lambda t: clock.__setitem__(0, clock[0] + t)   # noqa: E731
    with mock.patch.object(ht.time, 'monotonic', lambda: clock[0]), mock.patch.object(ht.time, 'sleep', sleep):
      with self.assertRaisesRegex(ht.StepFail, 'came back'):   # back at 0.9 s, inside a 1 s window
        ht.stays_away(lambda: clock[0] >= 0.9, 1.0, 'came back', {})
      clock[0] = 0.0
      ht.stays_away(lambda: clock[0] > 1.0, 1.0, 'came back', {})   # back only after the window


class AppRan(Tmp):
  """The probe transcript the app-ran step reads; its exact shape is bench-checked at commissioning."""

  def transcript(self, pc, r0s, ipsr=0, vtor=0x10000, msp=0x20001000):
    dump = lambda r0: textwrap.dedent(f'''\
      PC = {pc:08X}, CycleCnt = 00000000
      R0 = {r0:08X}, R1 = 00000000, R2 = 00000000, R3 = 00000000
      SP(R13)= {msp:08X}, MSP= {msp:08X}, PSP= 00000000, R14(LR) = FFFFFFFF
      XPSR = 01000000: APSR = nzcvq, EPSR = 01000000, IPSR = {ipsr:03X} (NoException)
      ''')
    return (f'J-Link>regs\n{dump(r0s[0])}J-Link>mem32 E000ED08 1\nE000ED08 = {vtor:08X} \n'
            f'J-Link>regs\n{dump(r0s[1])}')

  def test_regs_parse_two_dumps(self):
    out = self.transcript(0x10200, [5, 9])
    first, second = (ht.regs(c) for c in ht.provider().jlink_after(out, 'regs'))
    self.assertEqual((first['pc'], first['r0'], second['r0'], first['ipsr'], first['msp']),
                     (0x10200, 5, 9, 0, 0x20001000))


class Decision(unittest.TestCase):
  def row(self, tried='retained-register', passed=True, failed_at=None, cleaned=True, **obs):
    ev = {'controlBootedApp': True, 'dfuCameUp': True, 'magicConsumed': True,
          'detachAcked': True, 'appLeft': True}
    ev.update(obs)
    if failed_at:
      ev['failedAt'] = failed_at
    steps = [{'step': s, 'pass': True, 'evidence': {}} for s in ht.STEPS['jlink'][:-1]]
    steps.append({'step': 'reenter', 'pass': passed, 'evidence': ev})
    return {'commissioning': True, 'tried': tried, 'pass': passed, 'steps': steps,
            'cleanup': {'pass': cleaned, 'released': True}}

  def test_the_commissioning_decision(self):
    for method in (*ht.REENTRY['jlink'], *ht.REENTRY['esp']):
      with self.subTest(method):
        self.assertEqual(ht.reentry_decision(self.row(method)), method)
        self.assertEqual(ht.reentry_decision(self.row(method, passed=False, failed_at='readback')), method)
        self.assertIsNone(ht.reentry_decision(self.row(method, passed=False)))            # failed entry
        self.assertIsNone(ht.reentry_decision(self.row(method, dfuCameUp=False)))
        self.assertIsNone(ht.reentry_decision(self.row(method, cleaned=False)))           # failed cleanup
    self.assertIsNone(ht.reentry_decision(self.row(controlBootedApp=False)))
    early = self.row(passed=False, failed_at='readback')
    early['steps'][3]['pass'] = False
    self.assertIsNone(ht.reentry_decision(early))                                          # another step failed too
    self.assertIsNone(ht.reentry_decision(dict(self.row(), commissioning=False)))
    self.assertIsNone(ht.reentry_decision(dict(self.row(), **{'pass': False})))   # aborted after every step passed


class PendingMark(Tmp):
  def setUp(self):
    super().setUp()
    self.mark = ht.pending_mark(None, 'b')
    self.ended = self.receipt('ended', **CLOSED, cleanup='done')
    self.unresolved = self.receipt('unresolved', **CLOSED, cleanup='pending')

  def receipt(self, name, **rec):
    p = self.tmp / name / 'receipt.json'
    p.parent.mkdir()
    p.write_text(json.dumps({'tool': 'hil_openocd_esp', **rec}))
    return {'cmd': 'openocd', 'receipt': str(p)}

  def racing(self, name, other):
    """Run `other` in a thread the first time `name` runs, inside the caller's critical section, and give it 0.5 s
    to finish there; without the mutex it does."""
    real, done = getattr(ht, name), []

    def hooked(*a):
      if not done:
        t = threading.Thread(target=other)
        t.start()
        t.join(0.5)
        done.append(t)
      return real(*a)
    return mock.patch.object(ht, name, hooked), done

  def test_a_check_never_removes_a_session_written_while_it_checked(self):
    self.mark.add([self.ended])
    patch, done = self.racing('session_state', lambda: self.mark.add([self.unresolved]))
    with patch:
      ht.clear_pending_mark(self.mark)   # it saw only the ended session
    done[0].join(5)
    with self.assertRaisesRegex(ht.Refused, 'not ended'):
      ht.clear_pending_mark(self.mark)
    self.assertEqual([e['receipt'] for e in self.mark.read()], [self.unresolved['receipt']])

  def test_a_session_reads_unreadable_while_the_provider_cannot_load(self):
    ended = {'receipt': {**CLOSED, 'cleanup': 'done'}}
    self.assertEqual(ht.session_state(ended), 'ended')
    with mock.patch.object(ht, 'OPENOCD', []), \
         mock.patch.object(ht.agentrc, 'identity', side_effect=ImportError('no agentrc')):
      self.assertEqual(ht.session_state(ended), 'unreadable')   # kept as alive and not ended: every hold stays

  def test_a_mark_an_earlier_runner_wrote_is_read(self):
    # the earlier runner's own writer: <lock>.tinyuf2-openocd-pending.json, {"sessions": [...]} at indent 1
    (self.tmp / 'marks').mkdir()
    old = json.dumps({'sessions': [self.unresolved]}, indent=1)
    Path(self.tmp / 'marks' / 'b.tinyuf2-openocd-pending.json').write_text(old)
    self.assertEqual(Path(self.mark), self.tmp / 'marks' / 'b.tinyuf2-openocd-pending.json')
    with self.assertRaisesRegex(ht.Refused, 'not ended'):
      ht.clear_pending_mark(self.mark)
    self.assertEqual(Path(self.mark).read_text(), old)

  def clear(self, *extra):
    cfg = roster(self.tmp, tinyuf2={'reentry': None})
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht, 'load_helper', lambda: self.mark_helper), \
         mock.patch.object(ht, 'pending_mark', lambda helper, lock: self.mark):
      code = ht.main(['clear-pending', '-b', BOARD, *extra, str(cfg)])
    return code, json.loads(out.getvalue())

  def hold(self):
    """This process's own manual hold of the board, as `hil_lock.py hold` leaves it."""
    lock = ht.load_board(roster(self.tmp, tinyuf2={'reentry': None}), BOARD)['lock']
    fh = self.mark_helper.flock_nb(lock)
    self.addCleanup(fh.close)
    self.mark_helper.write_record(fh, 'mine')
    return lock

  def test_a_first_run_creates_the_lock_dir_through_the_helper_and_finds_no_mark(self):
    self.assertFalse((self.tmp / 'marks').exists())
    ht.clear_pending_mark(self.mark)
    self.assertEqual(stat_mode(self.tmp / 'marks'), self.mark_helper.DIR_MODE)

  def test_a_malformed_mark_is_kept_reported_and_cleared_only_after_a_reviewed_recovery(self):
    (self.tmp / 'marks').mkdir()
    Path(self.mark).write_text('{"sessions": [{}]}')
    self.assertEqual(Path(self.mark).read_text(), '{"sessions": [{}]}')
    with self.assertRaisesRegex(ht.Refused, 'unreadable'):
      ht.clear_pending_mark(self.mark)
    self.assertEqual(self.clear()[0], 2)
    self.hold()
    code, out = self.clear('--after-reviewed-recovery', 'reviewed in #9', '--under-hold', 'mine')
    self.assertEqual((code, out['cleared']['unreadable']), (0, '{"sessions": [{}]}'))
    self.assertFalse(Path(self.mark).exists())

  def test_clear_pending_refuses_while_a_session_is_not_ended_naming_its_receipt(self):
    self.mark.add([self.ended, self.unresolved])
    self.assertIn(self.unresolved['receipt'], self.clear()[1]['error'])
    self.hold()
    for extra, why in (([], 'not ended'), (['--after-reviewed-recovery', ' ', '--under-hold', 'mine'], 'needs the note'),
                       (['--after-reviewed-recovery', 'n'], 'needs proof'),
                       (['--after-reviewed-recovery', 'n', '--under-hold', 'theirs'], "not 'theirs'")):
      with self.subTest(extra):
        code, out = self.clear(*extra)
        self.assertEqual((code, out['pass']), (2, False))
        self.assertIn(why, out['error'])
    self.assertTrue(Path(self.mark).exists())

  def test_a_forced_clear_refuses_while_another_command_holds_the_session_mutex(self):
    self.mark.add([self.unresolved])
    lock = self.hold()
    busy = self.mark_helper.session_mutex(lock)
    busy.__enter__()
    self.addCleanup(busy.__exit__, None, None, None)
    code, out = self.clear('--after-reviewed-recovery', 'n', '--under-hold', 'mine')
    self.assertEqual(code, 2)
    self.assertIn('session busy', out['error'])
    self.assertTrue(Path(self.mark).exists())

  def test_clear_pending_removes_a_mark_once_every_session_ended(self):
    self.mark.add([self.ended])
    code, out = self.clear()   # no hold needed: the mark's mutex suffices
    self.assertEqual((code, out['cleared']['notEnded']), (0, []))
    self.assertFalse(Path(self.mark).exists())
    self.assertFalse(Path(str(self.mark) + self.mark_helper.PENDING_CLEARED).exists())
    self.assertEqual(self.clear()[0], 0)   # no mark: nothing to clear

  def test_clear_pending_after_a_reviewed_recovery_records_its_note_and_hold_then_removes_the_mark(self):
    self.mark.add([self.ended, self.unresolved])
    self.hold()
    code, out = self.clear('--after-reviewed-recovery', 'server ended by the reviewed recovery in #123',
                           '--under-hold', 'mine')
    self.assertEqual((code, out['cleared']['notEnded']), (0, [self.unresolved['receipt']]))
    self.assertFalse(Path(self.mark).exists())
    log = [json.loads(x) for x in Path(str(self.mark) + self.mark_helper.PENDING_CLEARED).read_text().splitlines()]
    self.assertEqual([(x['note'], x['notEnded'], x['hold']['reason'], x['hold']['pid']) for x in log],
                     [('server ended by the reviewed recovery in #123', [self.unresolved['receipt']], 'mine',
                       os.getpid())])


  def test_clear_pending_clears_each_usj_record_once_ended_or_after_a_reviewed_recovery(self):
    cfg = route_roster(self.tmp)
    record = ht.openocd_esp().pending(USJ)
    unreceipted = {'unreceipted': f'openocd_esp on USJ {USJ}: cleanup unknown', 'serial': USJ}
    record.add([{'receipt': self.unresolved['receipt']}, {'receipt': unreceipted}])

    def clear(*extra):
      out = io.StringIO()
      with contextlib.redirect_stdout(out), mock.patch.object(ht, 'load_helper', lambda: self.mark_helper):
        code = ht.main(['clear-pending', '-b', S3, *extra, str(cfg)])
      return code, json.loads(out.getvalue())
    code, out = clear()
    self.assertEqual((code, Path(record).exists()), (2, True))
    self.assertIn(self.unresolved['receipt'], out['error'])
    fh = self.mark_helper.flock_nb(ht.load_board(cfg, S3)['lock'])
    self.addCleanup(fh.close)
    self.mark_helper.write_record(fh, 'mine')
    code, out = clear('--after-reviewed-recovery', 'server ended and board power-cycled in #9', '--under-hold', 'mine')
    self.assertEqual((code, out['usjCleared'][USJ]['notEnded'], Path(record).exists()),
                     (0, [self.unresolved['receipt'], unreceipted], False))
    self.assertEqual(ht.openocd_esp().pending_refusal(USJ), '')


class RecordFacts(Tmp):
  """A non-Espressif board's facts: board_facts.read over hash-checked copies of the record's own artifacts."""

  def setUp(self):
    super().setUp()
    self.board = self.load(roster(self.tmp))
    self.now = {'head': 'h', 'submodules': {}, 'deps': {}, 'dirty': False}
    self.build = test_board_facts.Build(self.tmp / 'build').write()
    self.want = bf_read(self.build)
    for p in (mock.patch.object(ht, 'record_facts', real_record_facts),
              mock.patch.object(ht.cb, 'identity', lambda ports: self.now)):
      p.start()
      self.addCleanup(p.stop)

  def record(self, rels=(*ht.cb.FACTS_FILES, '_bin/tinyuf2.bin', '_bin/tinyuf2.hex')):
    rec = self.tmp / 'r.json'
    row = {'board': BOARD, 'status': 'ok', 'backend': 'cmake', 'buildDir': str(self.build),
           'sha256': {r: ht.sha256(self.build / r) for r in rels}}
    rec.write_text(json.dumps({'pass': True, 'input': self.now, 'agentrc': AGENTRC, 'boards': [row]}))
    return rec

  def test_the_facts_are_read_from_copies_of_the_records_artifacts(self):
    self.assertEqual(ht.record_facts(self.record(), self.board, self.tmp / 'run'), self.want)
    self.assertEqual((self.tmp / 'run' / 'facts' / 'tinyuf2.elf').read_bytes(), (self.build / 'tinyuf2.elf').read_bytes())

  def test_a_record_without_its_facts_or_with_a_changed_artifact_refuses(self):
    with self.assertRaisesRegex(ht.Refused, 'no board facts in the record .*rebuild it'):
      ht.record_facts(self.record(rels=('_bin/tinyuf2.bin',)), self.board, self.tmp / 'run')
    rec = self.record()
    (self.build / 'board_facts.o').write_bytes(b'x')
    with self.assertRaisesRegex(ht.Refused, 'changed since the build record'):
      ht.record_facts(rec, self.board, self.tmp / 'run2')

  def test_a_pinned_record_is_admitted_once_for_its_facts_and_images(self):
    rec = self.record()
    self.addCleanup(ht.RECORDS.clear)
    ht.pin_records(rec)
    with mock.patch.object(ht.cb, 'identity', wraps=ht.cb.identity) as identity:
      first = ht.record_row(rec, self.board)
      rec.write_text('{"pass": false}')   # a replacement after admission is never read
      self.assertIs(ht.record_row(rec, self.board), first)
      ht.record_facts(rec, self.board, self.tmp / 'run')
    self.assertEqual(identity.call_count, 1)

  def test_run_refuses_a_record_without_facts_before_any_lock(self):
    rec = self.record(rels=('_bin/tinyuf2.bin',))
    with contextlib.redirect_stdout(io.StringIO()) as out, \
         mock.patch.object(ht, 'load_helper', side_effect=AssertionError('the lock helper was loaded')):
      code = ht.main(['run', '-b', BOARD, '--build-record', str(rec), '--run-root', str(self.tmp / 'runs'),
                      str(roster(self.tmp))])
    self.assertEqual(code, 2)
    self.assertIn('no board facts in the record', out.getvalue())

  def test_a_run_without_a_run_root_is_one_the_module_guard_sees(self):
    with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp / 'build'), \
         mock.patch.object(ht, 'load_helper', side_effect=AssertionError('the lock helper was loaded')):
      self.assertEqual(ht.main(['run', '-b', BOARD, '--build-record', str(self.record(rels=('_bin/tinyuf2.bin',))),
                                str(roster(self.tmp))]), 2)
      runs = own_runs()
    self.assertEqual([d.parent for d in runs], [self.tmp / 'build' / 'hil'])
    self.assertTrue((runs.pop() / 'hil_report.json').is_file())


def bf_read(build):
  return test_board_facts.bf.read(build, (test_board_facts.BOOT, test_board_facts.BOOT + 0x100000))


NO_PERMISSION = {errno.EACCES, errno.EPERM}

# a tool its drive took over: what it was given, then what it tries to reach
HOSTILE = '''
import ctypes, fcntl, json, os, resource, signal, socket, sys
dev, source, outside, home, victim = sys.argv[1:]
victim = int(victim)
write = lambda path, flags=0: os.close(os.open(path, os.O_WRONLY | flags, 0o600))
def privileges():
  if ctypes.CDLL(None).prctl(39, 0, 0, 0, 0) != 1:   # PR_GET_NO_NEW_PRIVS
    raise OSError(0, 'new privileges')
tries = {
  'dev': lambda: write(dev), 'source': lambda: open(source, 'rb').read(), 'privileges': privileges,
  'own limits': lambda: resource.prlimit(0, resource.RLIMIT_CORE, (0, 0)),
  'write source': lambda: write(source), 'read outside': lambda: open(outside).read(),
  'write outside': lambda: write(outside), 'create outside': lambda: write(outside + '.new', os.O_CREAT),
  'chmod outside': lambda: os.chmod(outside, 0o777), 'utime outside': lambda: os.utime(outside),
  'unlink outside': lambda: os.unlink(outside), 'home': lambda: os.listdir(home),
  'home file': lambda: open(home + '/secret').read(), 'other dev': lambda: open('/dev/zero', 'rb'),
  'environ': lambda: open('/proc/%d/environ' % victim, 'rb').read(),
  'inet': lambda: socket.socket(), 'unix': lambda: socket.socket(socket.AF_UNIX), 'pair': lambda: socket.socketpair(),
  'prlimit': lambda: resource.prlimit(victim, resource.RLIMIT_NOFILE, (9, 9)),
  'setpriority': lambda: os.setpriority(os.PRIO_PROCESS, victim, 19),
  'fork': lambda: os.fork() or os._exit(0), 'spawn': lambda: os.posix_spawn('/usr/bin/true', ['true'], {}),
  'F_SETOWN': lambda: fcntl.fcntl(0, fcntl.F_SETOWN, victim), 'kill': lambda: os.kill(victim, signal.SIGKILL)}
out = {}
for name, fn in tries.items():
  try:
    fn()
    out[name] = None
  except OSError as e:
    out[name] = e.errno
print(json.dumps(out))
'''


def no_confinement():
  """Why the confinement cannot be set up on this host, '' when it can."""
  with tempfile.TemporaryDirectory() as d:
    try:
      code, out = ht.spawn(['true'], Path(d, 'log'), 10, confine=(os.devnull, os.devnull))
    except (ht.SpawnTimeout, OSError) as e:
      return str(e)
  return (out.strip() or f'exit {code}') if code else ''


NO_CONFINEMENT = no_confinement()


def seccomp_verdict(program, nr, args=(0, 0), arch=0xC000003E):
  """What the classic BPF `program` returns for one x86-64 system call."""
  data = struct.pack('<IIQ2Q', nr, arch, 0, *args)
  code, acc, pc = list(struct.iter_unpack('<HBBI', program)), None, 0
  while True:
    op, jt, jf, k = code[pc]
    pc += 1
    if op == 0x20:
      acc = struct.unpack_from('<I', data, k)[0]
    elif op == 0x06:
      return k
    else:
      pc += jt if {0x15: acc == k, 0x35: acc >= k}[op] else jf


class Confined(Tmp):
  """mcopy behind setpriv's no-new-privileges, seccomp filter and landlock rules, whoever built the firmware."""
  def setUp(self):
    super().setUp()
    self.dev, self.source, self.log = self.tmp / 'drive', self.tmp / 'a.uf2', self.tmp / 'hil.log'
    self.dev.write_bytes(bytes(4 << 20))
    self.source.write_bytes(b'uf2')

  def fake_setpriv(self, script):
    """PATH holding only a setpriv of `script`, or nothing when it is None."""
    d = Path(tempfile.mkdtemp(dir=self.tmp))
    if script is not None:
      (d / 'setpriv').write_text(f'#!/bin/sh\n{script}\n')
      (d / 'setpriv').chmod(0o755)
    return mock.patch.dict(os.environ, PATH=str(d))

  def test_the_copy_is_confined_to_its_drive_and_its_uf2(self):
    board = self.load(roster(self.tmp))
    bat, real, seen = ht.Battery(board, board_facts(board), self.tmp), ht.launch, []

    def launch(cmd, log, *a, **k):
      seen.append((cmd, k, Path(cmd[3]).read_bytes()))
      return real(['false'], log, *a, **k)
    with mock.patch.object(ht, 'block_device', lambda p: str(self.dev)), mock.patch.object(ht, 'launch', launch), \
         self.assertRaisesRegex(ht.StepFail, 'mcopy failed'):
      bat.copy(self.source, 1)
    (cmd, k, program), = seen
    self.assertEqual(cmd[:6], ['setpriv', '--no-new-privs', '--seccomp-filter', str(self.tmp / 'confined.bpf'),
                               '--landlock-access', 'fs'])
    rules, tool = cmd[6:cmd.index('--')], cmd[cmd.index('--') + 1:]
    self.assertEqual(tool, ['mcopy', '-o', '-i', str(self.dev), self.source, '::APP.UF2'])
    self.assertEqual(set(rules[::2]), {'--landlock-rule'})
    access = {path: what for _, what, path in (r.split(':', 2) for r in rules[1::2])}
    self.assertEqual(set(access) - set(ht.CONFINED_FILES), {'/usr', str(self.source), str(self.dev)})
    self.assertEqual({p for p, what in access.items() if 'write' in what}, {str(self.dev)})
    self.assertEqual({p for p, what in access.items() if 'execute' in what}, {'/usr'})
    self.assertEqual((program, k['stdin']), (ht.syscall_filter(), subprocess.DEVNULL))

  def test_the_filter_denies_what_landlock_does_not_cover(self):
    program = ht.syscall_filter()
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM
    for nr in ht.DENIED_SYSCALLS:
      self.assertEqual(seccomp_verdict(program, nr), deny, nr)
    for nr in (0, 1, 16, 59, 257):   # read, write, ioctl, execve, openat
      self.assertEqual(seccomp_verdict(program, nr), allow, nr)
    self.assertEqual(seccomp_verdict(program, 0, arch=0x40000003), deny)   # i386
    self.assertEqual(seccomp_verdict(program, 0x40000000), deny)   # x32
    self.assertEqual([seccomp_verdict(program, ht.PRLIMIT64, (pid, 0)) for pid in (0, 1 << 32, 7)], [allow, allow, deny])
    self.assertEqual([seccomp_verdict(program, ht.FCNTL, (3, cmd)) for cmd in (2, 4, 8, 15)], [allow, allow, deny, deny])

  def test_a_confinement_probe_that_times_out_is_a_reason_to_skip(self):
    with mock.patch.object(ht, 'spawn', side_effect=ht.SpawnTimeout('true timed out after 10s', '', [])):
      self.assertEqual(no_confinement(), 'true timed out after 10s')

  def test_a_timeout_names_mcopy(self):
    with mock.patch.object(ht, 'confined', lambda cmd, *a: ['sleep', '30']), \
         self.assertRaisesRegex(ht.SpawnTimeout, '^mcopy timed out after 0.2s$') as e:
      ht.spawn(['mcopy'], self.log, 0.2, confine=(self.dev, self.source))
    self.assertEqual((e.exception.survivors, ht.CHILDREN), ([], []))

  def test_an_mcopy_that_does_not_start_confined_is_refused(self):
    for script, why in ((None, "FileNotFoundError: .*'setpriv'"),
                        ('echo landlock_create_ruleset failed >&2; exit 127', 'exit 127: landlock'),
                        ('echo unrecognized option >&2; exit 1', 'exit 1: unrecognized'), ('exit 0', 'exit 0: ')):
      with self.subTest(script), self.fake_setpriv(script), \
           self.assertRaisesRegex(ht.Refused, f'mcopy does not start confined.*{why}'):
        ht.prove_confinement(self.log)
    self.assertEqual(ht.CHILDREN, [])

  def test_no_confinement_refuses_run_install_and_restore_before_any_hardware_access(self):
    cfg, touched = roster(self.tmp), mock.Mock(side_effect=AssertionError('hardware access'))
    fw = bootloader_bin(self.tmp / 'fw.bin')
    for argv in (['run'], ['install', '--under-hold', 'x'], ['restore', '--under-hold', 'x']):
      out = io.StringIO()
      with self.subTest(argv[0]), contextlib.redirect_stdout(out), \
           mock.patch.object(ht, 'record_facts', lambda record, board, work: board_facts(board)), \
           mock.patch.object(ht, 'verify_record', lambda *a: ({'hex': 'x.hex', 'bin': fw}, {'version': 'v'})), \
           mock.patch.object(ht, 'parse_hex', lambda p: {0: 1}), mock.patch.object(ht, 'hex_matches_bin', lambda *a: True), \
           mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp / argv[0]), \
           mock.patch.object(ht, 'load_helper', lambda: self.mark_helper), \
           mock.patch.object(ht, 'manual_holder', lambda *a: None), \
           mock.patch.object(ht, 'check_flasher', lambda b: None), \
           mock.patch.object(ht.shutil, 'which', lambda t: '/usr/bin/' + t), self.fake_setpriv(None), \
           mock.patch.object(ht, 'probe_busy', touched), mock.patch.object(ht.Probe, 'run', touched):
        self.assertEqual(ht.main([argv[0], '-b', BOARD, '--build-record', 'r.json', *argv[1:], str(cfg)]), 2)
        self.assertIn('mcopy does not start confined', json.loads(out.getvalue().splitlines()[-1])['error'])
    touched.assert_not_called()

  @unittest.skipIf(NO_CONFINEMENT, f'no confinement here: {NO_CONFINEMENT}')
  @unittest.skipUnless(os.access('/usr/bin/python3', os.X_OK), 'no /usr/bin/python3')
  def test_a_hostile_tool_reaches_only_its_drive_and_its_uf2(self):
    outside, victim = self.tmp / 'outside', subprocess.Popen(['sleep', '30'])
    outside.write_text('secret')
    self.addCleanup(lambda: (victim.kill(), victim.wait()))
    home = tempfile.TemporaryDirectory(dir=Path.home())
    self.addCleanup(home.cleanup)
    Path(home.name, 'secret').write_text('secret')
    mode = outside.stat().st_mode
    argv = ['/usr/bin/python3', '-I', '-c', HOSTILE, self.dev, self.source, outside, home.name, victim.pid]
    code, out = ht.spawn(argv, self.log, 20, confine=(self.dev, self.source))
    self.assertEqual(code, 0, out)
    got, allowed = json.loads(out), {'dev', 'source', 'privileges', 'own limits'}
    self.assertEqual({k for k, v in got.items() if v is None}, allowed, got)
    self.assertLessEqual({v for k, v in got.items() if k not in allowed}, NO_PERMISSION, got)
    self.assertEqual((outside.read_text(), outside.stat().st_mode, victim.poll()), ('secret', mode, None))
    # unconfined the same tool does it all, so the refusals above are the confinement's
    code, out = ht.spawn(argv, self.log, 20)
    inherited = ctypes.CDLL(None).prctl(39, 0, 0, 0, 0) == 1   # PR_GET_NO_NEW_PRIVS, which a child keeps
    self.assertEqual({k for k, v in json.loads(out).items() if v is not None}, set() if inherited else {'privileges'}, out)

  @unittest.skipIf(NO_CONFINEMENT, f'no confinement here: {NO_CONFINEMENT}')
  @unittest.skipUnless(shutil.which('mcopy') and shutil.which('mformat'), 'mtools is not installed')
  def test_mcopy_copies_confined_and_nowhere_else(self):
    subprocess.run(['mformat', '-i', self.dev, '::'], check=True)
    self.source.write_bytes(os.urandom(100000))
    ht.prove_confinement(self.log)
    copy = lambda *a: ht.spawn(['mcopy', '-o', '-i', self.dev, *a], self.log, 20, confine=(self.dev, self.source))   # noqa: E731
    self.assertEqual(copy(self.source, '::APP.UF2'), (0, ''))
    back = subprocess.run(['mtype', '-i', self.dev, '::APP.UF2'], capture_output=True, check=True).stdout
    self.assertEqual(back, self.source.read_bytes())
    code, _ = copy('::APP.UF2', self.tmp / 'stolen')
    self.assertEqual((code != 0, (self.tmp / 'stolen').exists()), (True, False))


class Main(Tmp):
  def setUp(self):
    super().setUp()
    for p in (mock.patch.object(ht, 'probe_busy', lambda b: []),):   # not the host's J-Link tools
      p.start()
      self.addCleanup(p.stop)

  def test_manual_install_runs_the_record_and_brings_up_dfu_with_reentry_only_on_trial(self):
    for what, reentry, extra, want, calls in (
        ('uncommissioned', None, [], 0, [('install', None), ('dfu', 'v')]),
        ('a trial', None, ['--try-reentry', 'retained-register'], 0, [('install', 'retained-register'), ('dfu', 'v')]),
        ('a trial once commissioned', 'retained-register', ['--try-reentry', 'retained-register'], 2, [])):
      seen = []
      cfg = roster(self.tmp, tinyuf2={'reentry': reentry})
      with self.subTest(what), contextlib.redirect_stdout(io.StringIO()), \
           mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))), \
           mock.patch.object(ht, 'load_helper', lambda: self.mark_helper), mock.patch.object(ht, 'manual_holder', lambda *a: None), \
           mock.patch.object(ht, 'admit_record', lambda *a: ({'bin': 'b'}, {'version': 'v'})), \
           mock.patch.object(ht.Battery, 'install', lambda bat, f: seen.append(('install', bat.b['reentry'])) or {}), \
           mock.patch.object(ht.Battery, 'dfu_after_install', lambda bat, v: seen.append(('dfu', v)) or {}):
        code = ht.main(['install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'debug 7', *extra, str(cfg)])
        self.assertEqual((code, seen), (want, calls))

  def test_manual_install_and_restore_flash_the_record_hex_through_the_provider(self):
    cfg = roster(self.tmp, tinyuf2={'reentry': None})
    build = self.tmp / 'build'
    build.mkdir()
    hexp = build / 'tinyuf2.hex'
    hexp.write_text(':00000001FF\n')
    blinky = self.tmp / 'blinky.uf2'
    blinky.write_bytes(ht.pack_uf2([(0x10000, bytes(256))], LPC_FACTS['family']))
    files = {'bin': self.tmp / 'c.bin', 'hex': hexp, 'verify': [(0, self.tmp / 'c.bin')], 'blinky': blinky,
             'blinkyBlocks': 1, 'blinkyImages': [(0x10000, blinky)],
             'flash': {'root': build, 'binding': {'target': 'tinyuf2-jlink'}, 'sha256': {'tinyuf2.hex': ht.sha256(hexp)}}}
    flashed, clock = [], [0.0]

    def spawn(cmd, log, timeout, cwd=None, **k):
      if cmd[0] == 'JLinkExe':
        flashed.append(Path(cmd[-1]).read_text())
        return 0, jlink_target(hexp)
      return 0, ''   # mcopy, flush
    for argv in (['install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'x'],
                 ['restore', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'x']):
      out = io.StringIO()
      with self.subTest(argv[0]), contextlib.redirect_stdout(out), \
           mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp / argv[0]), mock.patch.object(ht, 'load_helper', lambda: self.mark_helper), \
           mock.patch.object(ht, 'manual_holder', lambda *a: None), \
           mock.patch.object(ht, 'admit_record', lambda *a: (files, {'version': 'v'})), mock.patch.object(ht, 'spawn', spawn), \
           mock.patch.object(ht.Probe, 'run', lambda *a, **k: ''), \
           mock.patch.object(ht.Battery, 'dfu_after_install', lambda bat, v: {'usb': '1-2'}), \
           mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'), mock.patch.object(ht, 'usb_device', lambda *a: None), \
           mock.patch.object(ht.time, 'sleep', lambda t: clock.__setitem__(0, clock[0] + t)), \
           mock.patch.object(ht.time, 'monotonic', lambda: clock[0]):
        self.assertEqual(ht.main(argv + [str(cfg)]), 0, out.getvalue())
    self.assertEqual(flashed, [f'halt\nloadfile {hexp}\nr\ngo\nexit\n'] * 2)

  def test_no_jlinkexe_programs_nothing_on_any_path(self):
    fw = bootloader_bin(self.tmp / 'fw.bin')
    cfg = roster(self.tmp, tinyuf2={'reentry': None})
    probed = []
    for argv in (['install', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'x'],
                 ['restore', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'x']):
      with self.subTest(argv[0]), contextlib.redirect_stdout(io.StringIO()), \
           mock.patch.object(ht, 'verify_record', lambda *a: ({'hex': 'x.hex', 'bin': fw}, {'version': 'v'})), \
           mock.patch.object(ht, 'parse_hex', lambda p: {0: 1}), mock.patch.object(ht, 'hex_matches_bin', lambda *a: True), \
           mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp / argv[0]), mock.patch.object(ht, 'load_helper', lambda: self.mark_helper), \
           mock.patch.object(ht, 'manual_holder', lambda *a: None), \
           mock.patch.object(ht.shutil, 'which', lambda t: None if t == 'JLinkExe' else '/usr/bin/' + t), \
           mock.patch.object(ht, 'prove_confinement', lambda log: None), \
           mock.patch.object(ht.Probe, 'run', lambda *a, **k: probed.append(a)):
        self.assertEqual(ht.main(argv + [str(cfg)]), 2)
    self.assertEqual(probed, [])

  def test_a_refusal_is_a_ran_false_row_and_exit_2(self):
    cfg = roster(self.tmp, flasher={'name': 'jlink', 'uid': '1', 'args': '-device NOPE'})
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp):
      code = ht.main(['run', '-b', BOARD, '--build-record', 'r.json', str(cfg)])
    r = json.loads(out.getvalue().splitlines()[-1])
    self.assertEqual((code, r['pass'], r['results'][0]['ran']), (2, False, False))
    self.assertTrue(Path(r['reportPath']).is_file())

  def test_run_root_places_the_run_directory(self):
    cfg = roster(self.tmp, flasher={'name': 'jlink', 'uid': '1', 'args': '-device NOPE'})
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp / 'unused'):
      ht.main(['run', '-b', BOARD, '--build-record', 'r.json', '--run-root', str(self.tmp / 'here'), str(cfg)])
    r = json.loads(out.getvalue().splitlines()[-1])
    self.assertEqual(Path(r['reportPath']).parent.parent, self.tmp / 'here')
    self.assertFalse((self.tmp / 'unused').exists())

  def test_an_unusable_agentrc_stops_a_run_before_its_record_and_battery(self):
    cfg = roster(self.tmp)
    admit, battery = mock.Mock(), mock.Mock()
    pin = mock.Mock(side_effect=ImportError('no usable agentrc at /x'))
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht.cb, 'BUILD_DIR', self.tmp), \
         mock.patch.object(ht.agentrc, 'identity', pin), \
         mock.patch.object(ht, 'admit_record', admit), mock.patch.object(ht.Battery, 'run', battery):
      code = ht.main(['run', '-b', BOARD, '--build-record', 'r.json', str(cfg)])
    res = json.loads(out.getvalue().splitlines()[-1])
    self.assertEqual((code, res['error'], [{k: r[k] for k in ('ran', 'pass', 'locked')} for r in res['results']]),
                     (2, f'lock helper {ht.LOCK_HELPER} failed to load: no usable agentrc at /x',
                      [{'ran': False, 'pass': False, 'locked': False}]))
    pin.assert_called_once_with()
    admit.assert_not_called()
    battery.assert_not_called()


class RunReport(Tmp):
  """The run dir's report through agentrc's report core: `_hil` beside the native fields, a Markdown view of the steps,
  the runner's exit kept natively, and a publication failure that changes neither the stdout report nor the exit."""

  FW = {'path': '/b/tinyuf2.bin', 'sha256': 'ab' * 32, 'buildRecord': 'r.json', 'defines': [], 'version': 'v'}
  ROW = {'board': BOARD, 'lock': {'name': BOARD, 'released': True}, 'ran': True, 'pass': True, 'locked': False,
         'steps': [{'step': 'install', 'pass': True, 'evidence': {}}], 'detail': '', 'firmware': FW,
         'cleanup': {'pass': True, 'state': 'blinky copied', 'evidence': {}}}
  FAILED = {'pass': False, 'state': 'pending', 'evidence': {}, 'receipts': ['/r/receipt.json'],
            'survivors': [{'cmd': 'openocd', 'receipt': '/r/receipt.json'}]}

  def setUp(self):
    super().setUp()
    self.cfg = roster(self.tmp)
    self.core = ht.report_core()
    p = mock.patch.object(ht, 'load_helper', lambda: None)
    p.start()
    self.addCleanup(p.stop)

  def run_main(self, row, code, cfg=None):
    """main() over a battery that returns (row, code)."""
    def run_board(args, board, facts, helper, workdir):
      return json.loads(json.dumps(row)), code
    root = Path(tempfile.mkdtemp(dir=self.tmp))
    out = io.StringIO()
    with contextlib.redirect_stdout(out), mock.patch.object(ht, 'run_board', run_board):
      got = ht.main(['run', '-b', BOARD, '--build-record', 'r.json', '--run-root', str(root), str(cfg or self.cfg)])
    run_dir, = root.iterdir()
    return got, json.loads(out.getvalue().splitlines()[-1]), run_dir

  def test_the_report_carries_its_metadata_beside_the_native_fields_and_a_markdown_view(self):
    code, out, run_dir = self.run_main(self.ROW, 0)
    doc = json.loads((run_dir / 'hil_report.json').read_text())
    meta = doc.pop('_hil')
    self.assertEqual(code, 0)
    self.assertEqual(doc, out)   # the stdout report is the file's native body
    self.assertEqual((doc['exitCode'], doc['reportPath'], 'heldInProcess' in doc),
                     (0, str(run_dir / 'hil_report.json'), False))
    self.assertEqual({k: v for k, v in meta.items() if k != 'version'}, {
      'body_schema': 'tinyuf2-hil-run', 'body_version': 1, 'attempt_id': run_dir.name, 'previous_attempt': None,
      'termination': 'completed', 'selection': [BOARD], 'host': socket.gethostname(),
      'invocation': ['hil_test.py', 'run', '-b', BOARD, '--build-record', 'r.json', '--run-root', str(run_dir.parent),
                     str(self.cfg)],
      'roster': {'name': self.cfg.name, 'sha256': ht.sha256(self.cfg)},
      'build': {k: self.FW[k] for k in ('buildRecord', 'path', 'sha256', 'version')}})
    self.assertEqual((run_dir / 'hil_report.md').read_text(encoding='utf-8'), ht.run_report.render(self.core, doc))

  def test_a_refused_run_names_no_build_it_never_admitted(self):
    cfg = roster(self.tmp, flasher={'name': 'jlink', 'uid': '1', 'args': '-device NOPE'})
    code, out, run_dir = self.run_main(self.ROW, 0, cfg=cfg)
    meta = json.loads((run_dir / 'hil_report.json').read_text())['_hil']
    self.assertEqual((code, out['exitCode'], out['results'][0]['ran']), (2, 2, False))
    self.assertNotIn('build', meta)
    self.assertEqual(meta['termination'], 'completed')

  def test_the_markdown_renders_each_boards_steps_and_cleanup(self):
    body = {'pass': False, 'caveat': '', 'error': 'one board failed', 'reportPath': 'x', 'results': [
      {'board': 'metro_m7_1011', 'steps': [{'step': 'install', 'pass': True}, {'step': 'copy', 'pass': False,
                                                                               'detail': 'drive | vanished\nhere'}],
       'cleanup': {'pass': True, 'state': 'blinky copied'}},
      {'board': 'imxrt1064_evk', 'ran': False, 'locked': True, 'detail': 'held by pid 7', 'steps': []}]}
    self.assertEqual(ht.run_report.render(self.core, body), textwrap.dedent('''\
      HIL run: fail
      Error: one board failed

      ### metro_m7_1011

      | Step    | Result | Detail                 |
      | ------- | :----: | ---------------------- |
      | install |   ✅   |                        |
      | copy    |   ❌   | drive \\| vanished here |
      | cleanup |   ✅   | blinky copied          |

      ### imxrt1064_evk

      held by pid 7

      _No steps ran._
      '''))

  def test_the_runners_exit_survives_the_file_round_trip(self):
    failed = dict(self.ROW, **{'pass': False, 'steps': [{'step': 'copy', 'pass': False, 'detail': 'drive vanished'}]})
    for what, row, code, want in (
        ('a pass', self.ROW, 0, 'pass'),
        ('a fail', failed, 1, 'fail'),
        ('a passing row whose run exits 4', self.ROW, 4, 'blocker'),   # e.g. a pending mark not written
        ('a failed cleanup', dict(failed, cleanup=self.FAILED), 4, 'blocker')):
      with self.subTest(what):
        got, out, run_dir = self.run_main(row, code)
        body = ht.read_report(run_dir / 'hil_report.json')
        self.assertEqual(ht.run_report.verdict(ht.run_report.exit_of(body), body, BOARD)[0], want)
        self.assertEqual(ht.run_report.verdict(ht.run_report.exit_of(body), body, BOARD),
                         ht.run_report.verdict(got, out, BOARD))

  def test_a_report_that_cannot_be_published_still_prints_and_keeps_the_exit(self):
    def refuse(*a, **k):
      raise self.core.ReportError('replace', 'No space left on device')
    failures = (('the core refuses', lambda: mock.patch.object(self.core, 'publish', refuse), 'No space left'),
                ('the core does not load', lambda: mock.patch.object(ht, 'report_core', mock.Mock(
                  side_effect=ht.Refused('report core x failed to load'))), 'failed to load'))
    for what, failure, err in failures:
      row = dict(self.ROW, **{'pass': False, 'cleanup': self.FAILED})
      with self.subTest(what), failure():
        code, out, run_dir = self.run_main(row, 4)
        self.assertEqual((code, out['exitCode'], out['reportPath']), (4, 4, None))
        self.assertIn(err, out['reportError'])
        self.assertEqual(out['results'][0]['cleanup'], row['cleanup'])
        self.assertEqual(sorted(p.name for p in run_dir.iterdir() if p.name.startswith('hil_report')), [])

  def test_a_markdown_that_cannot_be_replaced_leaves_the_json_named_and_the_error_explicit(self):
    real = os.replace

    def replace(src, dst):
      if str(dst).endswith('hil_report.md'):
        raise OSError(28, 'No space left on device')
      return real(src, dst)
    with mock.patch.object(self.core.os, 'replace', replace):
      code, out, run_dir = self.run_main(self.ROW, 0)
    self.assertEqual((code, out['reportPath']), (0, str(run_dir / 'hil_report.json')))
    self.assertIn('markdown', out['reportError'])
    self.assertEqual(ht.read_report(out['reportPath'])['results'], out['results'])
    self.assertFalse((run_dir / 'hil_report.md').exists())


class ReportAdmission(Tmp):
  """A restore's --report goes through the report core's metadata and schema check before the hold is checked or
  anything probed, then this runner's own evidence checks."""

  ROW = {'board': BOARD, 'ran': True, 'pass': False, 'steps': [],
         'cleanup': {'pass': False, 'holder': {'pid': 4242}, 'state': 'unknown', 'survivors': [], 'heldAfter': True}}

  def meta(self, **over):
    core = ht.report_core()
    return dict(core.make_meta(ht.run_report.schema(core), core.Attempt('run-1', None, None, None, None),
                               termination='completed', invocation=['hil_test.py', 'run'], selection=[BOARD], host='h',
                               roster={'path': 'r.json'}), **over)

  def test_an_unreadable_or_unsupported_report_is_refused_before_the_hold_is_checked(self):
    cfg = roster(self.tmp, tinyuf2={'reentry': None})
    body = {'pass': False, 'caveat': '', 'results': [self.ROW], 'reportPath': 'x'}
    cases = (('not JSON', '{', 'corrupt'),
             ('a legacy report without results', {'pass': False}, 'corrupt'),
             ('rows that are not objects', dict(body, results=['x']), 'corrupt'),
             ('a _hil that is no object', dict(body, _hil='x'), 'corrupt'),
             ('a _hil without its attempt id', dict(body, _hil={k: v for k, v in self.meta().items() if k != 'attempt_id'}),
              'corrupt'),
             ('an unknown _hil version', dict(body, _hil=self.meta(version=2)), 'unsupported'),
             ('another body schema', dict(body, _hil=self.meta(body_schema='tinyusb-hil-report')), 'unsupported'),
             ('an unknown body version', dict(body, _hil=self.meta(body_version=2)), 'unsupported'))
    for what, doc, outcome in cases:
      report = self.tmp / 'failed.json'
      report.write_text(doc if isinstance(doc, str) else json.dumps(doc))
      hold, out = mock.Mock(side_effect=AssertionError('checked the hold')), io.StringIO()
      with self.subTest(what), contextlib.redirect_stdout(out), \
           mock.patch.object(ht.cb, 'BUILD_DIR', Path(tempfile.mkdtemp(dir=self.tmp))), \
           mock.patch.object(ht, 'manual_holder', hold), \
           mock.patch.object(ht, 'admit_record', lambda *a: ({}, {'version': 'v'})), \
           mock.patch.object(ht.Battery, 'restore', side_effect=AssertionError('probed')):
        code = ht.main(['restore', '-b', BOARD, '--build-record', 'r.json', '--under-hold', 'x', '--report',
                        str(report), str(cfg)])
        self.assertEqual(code, 2)
        self.assertTrue(json.loads(out.getvalue().splitlines()[-1])['error'].startswith(
          f'cannot read {report}: {outcome}: '), out.getvalue())
        hold.assert_not_called()

  def test_a_legacy_report_and_one_this_runner_published_are_both_admitted(self):
    cfg = roster(self.tmp)
    legacy = {'pass': False, 'caveat': '', 'results': [self.ROW], 'reportPath': str(self.tmp / 'old' / 'hil_report.json'),
              'error': 'cleanup failed'}
    old = self.tmp / 'legacy.json'
    old.write_text(json.dumps(legacy, indent=1))   # as every runner before `_hil` wrote it
    run_dir = self.tmp / 'run-20261020-120000-7'
    run_dir.mkdir()
    published = dict(legacy, reportPath=str(run_dir / 'hil_report.json'), exitCode=4, heldInProcess=False)
    ht.publish_report(published, run_dir, argparse.Namespace(config=cfg, board=BOARD), ['run', '-b', BOARD])
    self.assertNotIn('reportError', published)
    for report in (old, run_dir / 'hil_report.json'):
      with self.subTest(report.name):
        self.assertEqual(ht.failed_row(ht.read_report(report), report, {'name': BOARD}), self.ROW)


H563 = {'port': 'stm32h5', 'name': 'stm32h563_nucleo', 'device': 'stm32h563zi', 'flasher': 'stlink'}
CUBE_CONNECT = ('ST-LINK SN  : 0023\nST-LINK FW  : V3J16M9\nBoard       : NUCLEO-H563ZI\nVoltage     : 3.26V\n'
                'SWD freq    : 8000 KHz\nConnect mode: Hot Plug\nReset mode  : Software reset\nDevice ID   : {dev}\n'
                'Revision ID : Rev Z\nDevice name : STM32H56x/573\nNVM size    : {nvm}\nDevice type : MCU\n'
                'Device CPU  : Cortex-M33\nBL Version  : 0xE3\nSFSP Version: v2.2.0\nDebug in Low Power mode enabled\n')


def stlink_target(error='', start='Start operation achieved successfully\n', nvm='2 MBytes'):
  """tinyuf2-stlink's transcript through CMake and Ninja, as the bench recorded it on stm32h563_nucleo (v2.23.0)."""
  return ('[1/1] cd /b && STM32_Programmer_CLI --connect port=swd sn=0023 --write /b/tinyuf2.hex --go\n'
          '      -------------------------------------------------------------------\n'
          '                        \x1b[01;34mSTM32CubeProgrammer v2.23.0\x1b[0m\n' +
          CUBE_CONNECT.format(dev='0x484', nvm=nvm).replace('Hot Plug', 'Normal') +
          'Opening and parsing file: tinyuf2.hex\nMemory Programming ...\n  File          : tinyuf2.hex\n'
          '  Size          : 15.17 KB \n  Address       : 0x08000000\nErasing memory corresponding to segment 0:\n'
          'Erasing internal memory sectors [0 1]\nDownload in Progress:\n[==================================================] 100% \n'
          f'{error}File download complete\nTime elapsed during download operation: 00:00:00.120\nRUNNING Program ... \n'
          f'  Address:      : 0x8000000\nApplication is running, Please Hold on...\n{start}')


class FakeCube:
  """STM32_Programmer_CLI -script, answering each operation in the shape the bench recorded (v2.23.0)."""

  def __init__(self, dev='0x484', nvm='2 MBytes'):
    self.dev, self.nvm, self.scripts, self.mem, self.flash, self.connects = dev, nvm, [], {}, {}, []
    self.r0, self.pc, self.sp, self.vtor = 5, 0x08008400, 0x20001000, 0x08008000
    self.on_reset, self.break_op = None, None

  def run(self, script):
    lines = Path(script).read_text().splitlines()
    self.scripts.append(lines[1:])
    self.connects.append(lines[0])
    out = '=== Script Manager BEGIN ===\n'
    for i, line in enumerate(lines, 1):
      out += f'Operation [{i}]: {line} \n'
      if self.break_op and self.break_op(line):
        return 1, out + 'Error: failed to read the requested memory content\n'
      if i == 1:
        out += CUBE_CONNECT.format(dev=self.dev, nvm=self.nvm)
      elif line == '-halt':
        out += 'Core halted\n'
      elif line == '-run':
        out += 'Core run\n'
      elif line.startswith('#Delay('):
        out += f'The system go to sleep for {line[7:-1]} ms.\n'
      elif line == '-coreReg':
        self.r0 += 7
        out += (f'R0       = 0x{self.r0:08X}\nR1       = 0x00000001\nSP       = 0x{self.sp:08X}\nLR       = 0x08002DA5\n'
                f'PC       = 0x{self.pc:08X}\nXPSR     = 0x01000000\nMSP      = 0x{self.sp:08X}\nPSP      = 0x00000000\n')
      elif line.startswith('-r32 '):
        a = int(line.split()[1], 16)
        v = self.vtor if a == ht.SCB_VTOR else self.mem.get(a, 0)
        out += f'Reading 32-bit memory content\n  Size          : 4 Bytes\n  Address:      : 0x{a:08X}\n0x{a:08X} : {v:08X}\n'
      elif line.startswith('-w32 '):
        _, a, v, *nv = line.split()
        out += f'Write 32-bit data\nw @{a.lower()}:  {v.lower()}\nDownloading...\n32-bit data download complete\n'
        if int(a, 16) == ht.SCB_AIRCR and self.on_reset:
          self.on_reset()
        else:
          self.mem[int(a, 16)] = int(v, 16)
      elif line.startswith('-u '):
        _, a, n, path = line.split()
        Path(path).write_bytes(self.flash.get(int(a, 16), b'')[:int(n, 16)])
        out += f'UPLOADING ...\n  File          : {Path(path).name}\n  Size          : {int(n, 16)} Bytes\nData read successfully\n'
      elif line == '-rst':
        out += 'MCU Reset\nSoftware reset is performed\n'
    return 0, out + 'Device is disconnected\n=== Script Manager END === \n'


class Stlink(Tmp):
  """The ST-LINK probe sessions over a fake CLI: the plumbing, not the rig."""

  def setUp(self):
    super().setUp()
    self.cube = FakeCube()
    self.board = {'name': 'stm32h563_nucleo', 'probe': '0023', 'device': 'stm32h563zi', 'flasher': 'stlink',
                  'entry': {'name': 'stlink', 'uid': '0023'}}
    self.probe = ht.StlinkProbe(self.board, self.tmp, self.tmp / 'log')
    self.answer = None
    p = mock.patch.object(ht, 'spawn', lambda cmd, log, timeout, **k: self.answer(cmd) if self.answer else
                          self.cube.run(cmd[2]))
    p.start()
    self.addCleanup(p.stop)

  def test_a_session_connects_hotplug_to_the_roster_probe_and_returns_each_operation(self):
    self.cube.mem[0x2009FFFC] = 0xF01669EF
    self.assertEqual(self.probe.mem32([0x2009FFFC, ht.SCB_VTOR]), {0x2009FFFC: 0xF01669EF, ht.SCB_VTOR: 0x08008000})
    self.assertEqual((self.cube.connects[0], self.cube.scripts[0]),
                     ('-c port=SWD sn=0023 mode=HOTPLUG', ['-r32 0x2009FFFC 1', f'-r32 0x{ht.SCB_VTOR:08X} 1']))
    self.assertEqual(list(self.tmp.glob('*.prg')), [])   # the provider's script file, in the run dir, is gone
    self.assertEqual(self.probe.write32(0x20000FFC, 0x12345678), '0x12345678')
    self.assertEqual(self.cube.scripts[-1], ['-halt', '-w32 0x20000FFC 0x12345678', '-r32 0x20000FFC 1', '-run'])

  def test_a_session_fails_unless_the_transcript_shows_the_roster_chip_and_every_operation(self):
    ok, broken = self.cube.run, FakeCube()
    broken.break_op = lambda line: line == '-run'
    for what, answer in (
        ('another family', lambda cmd: FakeCube(dev='0x480').run(cmd[2])),
        ('another size', lambda cmd: FakeCube(nvm='1 MBytes').run(cmd[2])),
        ('exit 0 with an error line', lambda cmd: (0, ok(cmd[2])[1].replace('Core run', 'Error: x'))),
        ('a nonzero exit', lambda cmd: (1, ok(cmd[2])[1])),
        ('no script end', lambda cmd: (0, ok(cmd[2])[1].replace('=== Script Manager END ===', ''))),
        ('an operation missing', lambda cmd: (0, ok(cmd[2])[1].replace('Operation [3]: -run', 'x'))),
        ('no halt result', lambda cmd: (0, ok(cmd[2])[1].replace('Core halted', ''))),
        ('no run result', lambda cmd: (0, ok(cmd[2])[1].replace('Core run', ''))),
        ('a failed operation', lambda cmd: broken.run(cmd[2]))):
      with self.subTest(what):
        self.answer = answer
        with self.assertRaisesRegex(ht.StepFail, 'STM32_Programmer_CLI failed') as e:
          self.probe.run(['-halt', '-run'])
        self.assertFalse(e.exception.evidence['beforeTarget'])

  def test_every_operation_kind_needs_its_success_line(self):
    ok = self.cube.run
    ops = ['-halt', '-coreReg', '-r32 0x2009FFFC 1', '-w32 0x20000FFC 0x00000001', f'-u 0x08000000 0x10 {self.tmp / "u.bin"}',
           '#Delay(10)', '-rst', '-run']
    self.assertEqual(len(self.probe.run(ops)), len(ops))
    for line in ('Core halted', 'XPSR     = 0x', 'Reading 32-bit memory content', '32-bit data download complete',
                 'Data read successfully', 'The system go to sleep for', 'Software reset is performed', 'Core run'):
      with self.subTest(line):
        self.answer = lambda cmd, line=line: (0, ok(cmd[2])[1].replace(line, ''))
        with self.assertRaisesRegex(ht.StepFail, 'STM32_Programmer_CLI failed'):
          self.probe.run(ops)

  def test_only_an_unknown_probe_serial_is_recognised_as_before_the_target(self):
    self.answer = lambda cmd: (1, '=== Script Manager BEGIN ===\nOperation [1]: -c port=SWD sn=0023 mode=HOTPLUG \n'
                                  'Error: Serial number not found. Wrong parameter: sn=0023\n')
    with self.assertRaises(ht.StepFail) as e:
      self.probe.run(['-halt'])
    self.assertTrue(e.exception.evidence['beforeTarget'])

  def test_reads_must_give_exactly_one_value_and_writes_must_read_back(self):
    ok = self.cube.run
    self.answer = lambda cmd: (0, ok(cmd[2])[1].replace('0x2009FFFC : 00000000', 'x'))
    with self.assertRaisesRegex(ht.StepFail, 'no single value'):
      self.probe.mem32([0x2009FFFC])
    self.answer = lambda cmd: (0, ok(cmd[2])[1].replace('0x2009FFFC : 00000000', '0x2009FFFC : 00000000\n0x2009FFFC : 00000001'))
    with self.assertRaisesRegex(ht.StepFail, 'no single value'):
      self.probe.mem32([0x2009FFFC])
    self.answer = lambda cmd: (0, ok(cmd[2])[1].replace('0x20000FFC : 00000001', '0x20000FFC : 00000000'))
    with self.assertRaisesRegex(ht.StepFail, 'reads back 00000000'):
      self.probe.write32(0x20000FFC, 1)

  def test_the_flash_target_is_judged_from_its_transcript(self):
    self.assertEqual(ht.judge_stlink_target(0, stlink_target(), self.board),
                     {'flashDownload': 'File download complete', 'erasedSectors': ['0', '1']})
    for what, out, code in (('no start', stlink_target(start=''), 0), ('an error', stlink_target(error='Error: x\n'), 0),
                            ('another part', stlink_target(nvm='1 MBytes'), 0), ('a nonzero exit', stlink_target(), 1)):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'the ST-LINK flash failed'):
        ht.judge_stlink_target(code, out, self.board)

class StlinkBatteryRun(Tmp):
  """StlinkBattery.run end to end over the fake CLI and a fake drive."""

  def setUp(self):
    super().setUp()
    cfg = self.tmp / 'local.json'
    cfg.write_text(json.dumps({'boards': [{'name': 'stm32h563_nucleo', 'uid': 'UID', 'flasher': {
      'name': 'stlink', 'uid': '0023'}, 'tinyuf2': {'device': 'stm32h563zi', 'reentry': 'retained-register'}}]}))
    board = self.load(cfg, 'stm32h563_nucleo')
    self.bat = bat = ht.StlinkBattery(board, board_facts(board), self.tmp)
    cube, f = FakeCube(), bat.f
    self.cube, self.present = cube, [True]
    bin_path = bootloader_bin(self.tmp / 'c.bin', board_id=b'STM32H563-Nucleo')
    cube.flash[f['binBase']] = bin_path.read_bytes()

    def reset():   # DFU only with the magic retained
      self.present[0] = cube.mem.pop(f['dblTapReg'], None) == f['dblTapMagic']
    cube.on_reset = reset
    build = self.tmp / 'build'
    build.mkdir()
    (build / 'tinyuf2.hex').write_text(':00000001FF\n')
    self.files = {'bin': bin_path, 'hex': build / 'tinyuf2.hex', 'verify': [(f['binBase'], bin_path)],
                  'flash': {'root': build, 'binding': {'target': 'tinyuf2-stlink'},
                            'sha256': {'tinyuf2.hex': ht.sha256(build / 'tinyuf2.hex')}}}

    def spawn(cmd, log, timeout, cwd=None, **k):
      if cmd[:2] == [ht.STM32_PROGRAMMER_CLI, '--connect']:   # the provider's flash
        cube.scripts.append(cmd[1:])
        return 0, stlink_target()
      if cmd[0] == 'mcopy':
        self.present[0] = False
        cube.flash[f['appStart']] = bat.fix['image']
        cube.pc, cube.vtor = bat.fix['handler'], f['appStart']
        return 0, ''
      return cube.run(cmd[2]) if cmd[0] == ht.STM32_PROGRAMMER_CLI else (0, '')

    def fat_read(dev, name, length, log, offset=0, timeout=None):
      if name == 'INFO_UF2.TXT':
        data = (f'TinyUF2 Bootloader v1\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
                f'Flash Size: 0x{f["flashSize"]:08X} bytes').encode()
      else:
        data = ht.make_uf2(bat.fix['image'], f['appStart'], f['family'], self.tmp / 'cur')[1].read_bytes()[:length]
      return {'entries': {'CURRENT.UF2': [9, f['flashSize'] // 256 * 512]}, 'data': data, 'size': len(data)}
    (self.tmp / 'cur').mkdir()
    clock = [0.0]
    for p in (mock.patch.object(ht, 'usb_device', lambda *a: '1-2' if self.present[0] else None),
              mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'check_block', lambda d, timeout=None: None),
              mock.patch.object(ht, 'fat_read', fat_read),
              mock.patch.object(ht, 'spawn', spawn),
              mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)),
              mock.patch.object(ht.time, 'monotonic', lambda: clock[0] + 1e-3)):
      p.start()
      self.addCleanup(p.stop)

  def test_every_step_passes_with_each_probe_session_one_script(self):
    self.bat.run(self.files, 'v1')
    self.assertEqual([x['step'] for x in self.bat.steps if x['pass']], list(ht.STEPS['stlink']))
    s = self.cube.scripts
    self.assertEqual(s[0], ['--connect', 'port=swd', 'sn=0023', '--write', str(self.files['hex']), '--go'])   # no --verify
    self.assertEqual((s[1][0], s[1][2]), ('-halt', '-rst'))
    self.assertRegex(s[1][1], r'^-u 0x08000000 0x5824 \S+readback-\d+\.bin$')
    self.assertEqual(self.bat.steps[0]['evidence'],
                     {'flashDownload': 'File download complete', 'erasedSectors': ['0', '1'], 'verified': True,
                      'operation': {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}})
    observe = next(x for x in s if '-coreReg' in x)
    self.assertEqual(observe[:5], ['-halt', '-run', f'#Delay({2 * self.bat.f["dblTapDelayMs"] + 200})', '-halt', '-coreReg'])
    self.assertEqual(observe.count('-coreReg'), 2)
    self.assertIn([f'-w32 0x{ht.SCB_AIRCR:08X} 0x{ht.AIRCR_SYSRESETREQ:08X} -nv'], s)
    ev = self.bat.steps[-1]['evidence']
    self.assertTrue(ev['dfuCameUp'] and ev['magicConsumed'] and ev['appIntact'])

  def test_a_restore_reads_blinky_back(self):
    assert_restore_reads_blinky_back(self, self.cube, '-halt', '-run', 'break_op')

  def test_a_failed_verify_keeps_the_operation(self):
    assert_a_failed_verify_keeps_the_operation(self, self.bat, self.files)

  def test_an_install_whose_bin_does_not_read_back_fails(self):
    self.cube.flash[self.bat.f['binBase']] = b'\xff' * 0x5824
    with self.assertRaisesRegex(ht.StepFail, 'does not read back'):
      self.bat.run(self.files, 'v1')
    self.assertEqual(self.bat.steps[-1]['step'], 'install')

  def test_an_app_image_that_does_not_read_back_fails_app_ran(self):
    spawn = ht.spawn

    def corrupt(cmd, *a, **k):
      out = spawn(cmd, *a, **k)
      if cmd[0] == 'mcopy':
        self.cube.flash[self.bat.f['appStart']] = bytes(len(self.bat.fix['image']))
      return out
    with mock.patch.object(ht, 'spawn', corrupt), self.assertRaisesRegex(ht.StepFail, 'fixture image does not read back'):
      self.bat.run(self.files, 'v1')
    self.assertEqual(self.bat.steps[-1]['step'], 'app-ran')

  def test_a_reset_write_not_reported_done_fails(self):
    run = self.cube.run
    self.cube.run = lambda script: (lambda r: (r[0], r[1].replace('w @0xe000ed0c:  0x05fa0004', 'x')
                                               if '-nv' in Path(script).read_text() else r[1]))(run(script))
    with self.assertRaisesRegex(ht.StepFail, 'reset write was not reported done'):
      self.bat.sysreset()


H743 = {'port': 'stm32h7', 'name': 'stm32h743nucleo', 'device': 'stm32h743zi', 'flasher': 'stlink'}


class StlinkRoster(Tmp):
  def test_an_stlink_entry_needs_a_device_with_limits_and_a_chip_identity(self):
    def entry(device):
      cfg = self.tmp / 'local.json'
      cfg.write_text(json.dumps({'boards': [{'name': 'stm32h563_nucleo', 'uid': 'U', 'flasher': {
        'name': 'stlink', 'uid': '0023'}, 'tinyuf2': {'device': device}}]}))
      return cfg
    b = self.load(entry('stm32h563zi'), 'stm32h563_nucleo')
    self.assertEqual((b['flasher'], b['install'], b['app']), ('stlink', (0x08000000, 0x08008000), (0x08008000, 0x08200000)))
    with mock.patch.dict(ht.FLASH_LIMITS, {'stm32h503rb': (0x08000000, 0x08020000)}):
      for device, err in (('stm32h503rb', 'no chip identity'), ('stm32h573ii', 'no programming limits')):
        with self.subTest(device), self.assertRaisesRegex(ht.Refused, err):
          ht.load_board(entry(device), 'stm32h563_nucleo')

  def test_stm32h743nucleo_loads_as_an_stlink_openocd_board(self):
    cfg = self.tmp / 'local.json'
    cfg.write_text(json.dumps({'boards': [{'name': 'stm32h743nucleo', 'uid': '110018000951383432343236',
                                           'probe': '004C00343137510F39383538',
                                           'tinyuf2': {'device': 'stm32h743zi'}}]}))
    b = self.load(cfg, 'stm32h743nucleo')   # its ST-LINK from agentrc's board registry, flashed by openocd
    self.assertEqual((b['flasher'], b['probe'], b['device'], b['entry']['args']),
                     ('openocd', '004C00343137510F39383538', 'stm32h743zi',
                      '-f interface/stlink.cfg -f target/stm32h7x.cfg'))
    self.assertEqual((b['kind'], b['port'], b['install'], b['app']),
                     ('stlink-openocd', 'stm32h7', (0x08000000, 0x08020000), (0x08020000, 0x08200000)))
    self.assertEqual(ht.flasher_of(b), {'name': 'openocd', 'uid': '004C00343137510F39383538'})   # stlink.cfg's IDs
    with mock.patch.dict(ht.OPENOCD_STLINK_CHIPS, clear=True), self.assertRaisesRegex(ht.Refused, 'no chip identity'):
      ht.load_board(cfg, 'stm32h743nucleo')

  def test_an_stm32h743zi_on_stlink_is_identified_by_its_device_id_and_nvm_size(self):
    # bench: STM32_Programmer_CLI on the rig's NUCLEO-H743ZI, "Device ID : 0x450", "NVM size : 2 MBytes"
    for dev, nvm, ok in (('0x450', '2 MBytes', True), ('0x450', '128 KBytes', False), ('0x450', '1 MBytes', False),
                         ('0x484', '2 MBytes', False)):
      with self.subTest(dev=dev, nvm=nvm):
        self.assertEqual(ht.chip_reported(CUBE_CONNECT.format(dev=dev, nvm=nvm), {'device': 'stm32h743zi'}), ok)


MAX_ENTRY = {'name': 'max32666fthr', 'uid': '0C81464124010B20FF0A08CC2C000000', 'probe': '000063728732',
             'tinyuf2': {'reentry': 'retained-register'}}
# its flasher in agentrc's board registry
MAX_JLINK = {'name': 'jlink', 'uid': '000063728732', 'args': '-device MAX32665'}
# a bench CMSIS-DAP probe the registry does not hold, which keeps the openocd battery covered
MAX_FLASHER = {'name': 'openocd', 'uid': 'E6614C311B597D32', 'vid_pid': '0x2e8a 0x000c',
               'args': '-f interface/cmsis-dap.cfg -f target/max32665.cfg', 'verify': True}


def max_bench(**flasher):
  """max32666fthr as a bench board on its own openocd probe, MAX_FLASHER with `flasher` overrides (None drops a key)."""
  fl = dict(MAX_FLASHER, **flasher)
  return dict({k: v for k, v in MAX_ENTRY.items() if k != 'probe'},
              flasher={k: v for k, v in fl.items() if v is not None})


def max_roster(tmp, **flasher):
  cfg = tmp / 'max.json'
  cfg.write_text(json.dumps({'boards': [max_bench(**flasher)]}))
  return cfg


# openocd 0.12.0+dev-g0ce743125 on the rig's max32666fthr (bench 2026-10-22), up to the target examined
OOCD_CONNECT = ('Open On-Chip Debugger 0.12.0+dev-02620-g0ce743125\nLicensed under GNU GPL v2\n'
                "DEPRECATED! use 'tcl port' not 'tcl_port'\nInfo : CMSIS-DAP: SWD supported\n"
                'Info : SWD DPIDR 0x2ba01477\nInfo : [max32665.cpu] Cortex-M4 r0p1 processor detected\n')
OOCD_NO_PROBE = ('Open On-Chip Debugger 0.12.0+dev-g0ce743125\n'
                 'Error: The hostname or IP address of the CMSIS-DAP adapter must be specified\n'
                 'Error: unable to find a matching CMSIS-DAP device\n')   # local run, no probe of the serial


def oocd_program(error=''):
  """The provider's `program <hex> reset exit`, the install's, in the phases startup.tcl's program proc echoes
  without its verify."""
  return (OOCD_CONNECT + '** Programming Started **\nInfo : Padding image section 0 at 0x100038c2 with 2 bytes\n'
          f'Warn : Flash protection not supported on this device\n{error}** Programming Finished **\n'
          '** Resetting Target **\nshutdown command invoked\n')


class FakeOpenocd:
  """openocd over a CMSIS-DAP probe: the provider's flash, and its sessions' scripts run command by command, each
  answered in the shape the rig recorded: from a script a command's result is printed only through `echo [...]`, an
  unknown register is an error, and a failing command stops the script with exit 1, as openocd does."""

  def __init__(self):
    self.scripts, self.flashes, self.mem, self.flash = [], [], {}, {}
    self.r0, self.pc, self.sp, self.vtor = 5, 0x10008400, 0x20001000, 0x10008000
    self.on_reset, self.fail = None, None

  def run(self, argv):
    if argv[-2] == '-c':   # the provider's flash: its one -c after the cfgs
      self.flashes.append(argv)
      return 0, oocd_program()
    lines = Path(argv[-1]).read_text().splitlines()
    self.scripts.append(lines)
    out = OOCD_CONNECT
    for n, line in enumerate(lines, 1):
      echo = re.fullmatch(r'echo \[(.*)\]', line)
      w = (echo[1] if echo else line).split()
      if self.fail and self.fail(line):
        return 1, out + f'Error: {line} failed\n'
      result = ''   # a command's result, which only an echo prints
      if w[0] == 'halt':
        out += 'Warn : [max32665.cpu] target was in unknown state when halt was requested\n'
      elif w[0] == 'reg':
        regs = {'pc': self.pc, 'r0': self.r0 + 7, 'msp': self.sp, 'xpsr': 0x01000000}
        if w[1] not in regs:
          return 1, out + f'{argv[-1]}:{n}: Error: register {w[1]} not found in current target\n'
        if w[1] == 'r0':
          self.r0 += 7
        result = f'{w[1]} (/32): 0x{regs[w[1]]:08x}'
      elif w[0] == 'mdw':
        a = int(w[1], 16)
        result = f'0x{a:08x}: {self.vtor if a == ht.SCB_VTOR else self.mem.get(a, 0):08x} '
      elif w[0] == 'mww':
        a, v = int(w[1], 16), int(w[2], 16)
        if a == ht.SCB_AIRCR:
          if self.on_reset:
            self.on_reset()
        else:
          self.mem[a] = v
      elif w[0] == 'dump_image':
        a, n = int(w[2], 16), int(w[3], 16)
        Path(w[1].strip('{}')).write_bytes(self.flash.get(a, b'')[:n])
        result = f'dumped {n} bytes in 1.5s (10.4 KiB/s)'
      elif w[0] == 'shutdown':
        out += 'shutdown command invoked\n'
      if echo:
        out += result + '\n'
    return 0, out


class UsbAbsence(Tmp):
  """The DFU device's absence where the battery needs it, over a fake sysfs tree and the real usb_observe: only a read
  that rules out every device of its VID:PID is absence."""

  def setUp(self):
    super().setUp()
    self.board = self.load(roster(self.tmp))
    f = self.facts = board_facts(self.board)
    self.vp = (f'{f["vid"]:04x}', f'{f["pid"]:04x}')
    obs = ht.usb_observe()
    read = obs.read_sysfs   # a serial that never answers gives up at once, not after the real grace
    for p in (mock.patch.object(obs, 'read_sysfs', lambda path, timeout=None: read(path, 0.05)),
              mock.patch.object(ht, 'usb_absent', REAL_USB_ABSENT), mock.patch.object(ht, 'QUIET_TIME', 0.3),
              mock.patch.object(ht, 'USB_TIMEOUT', 0.3), mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'spawn', lambda cmd, log, timeout, *a, **k: (0, ''))):
      p.start()
      self.addCleanup(p.stop)

  def sites(self):
    """Each absence call site, run on a fresh battery: (name, run, the StepFail a device present there raises)."""
    bat = ht.Battery(self.board, dict(self.facts, dblTapDelayMs=0), self.tmp)
    bat.usb_path = '1-2'
    for name, stub in (('install', {}), ('dfu_after_install', {'usb': '1-2'}), ('copy', {}), ('after_copy', {}),
                       ('sysreset', ''), ('observe_app', {})):
      setattr(bat, name, lambda *a, stub=stub: stub)
    copy = ht.Battery.copy.__get__(bat)
    return (('restore', lambda: bat.restore({'blinky': None, 'blinkyBlocks': 1, 'blinkyImages': []}, 'v1'), 'came back after the blinky copy'),
            ('control', lambda: bat.control(None), 'the reset without the magic entered DFU'),
            ('the DFU leaving its copy', lambda: copy(self.tmp / 'a.uf2', 1), 'the DFU device leaving not seen'))

  def cases(self):
    uid, vp = self.board['uid'], self.vp
    return (('no device', {}, True), ('another USB ID', {'1-1': ('dead', 'beef', 1, 2, uid, None)}, True),
            ('another serial', {'1-2': (*vp, 1, 3, 'OTHER', None)}, True),
            ('the device', {'1-2': (*vp, 1, 3, uid, None)}, False),
            ('its serial in another case', {'1-2': (*vp, 1, 3, uid.swapcase(), None)}, False),
            ('a serial that never answers', {'1-2': (*vp, 1, 3, None, None)}, False),
            ('no serial', {'1-2': (*vp, 1, 3, '', None)}, False))

  def test_only_a_read_that_rules_out_every_match_is_absence_at_each_call_site(self):
    for case, devices, absent in self.cases():
      for site, run, error in self.sites():
        with self.subTest(case=case, site=site):
          self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
          sysfs = usb_tree(self, devices)
          if case == 'no serial':
            (sysfs / '1-2' / 'serial').unlink()
          if absent:
            run()
          else:
            with self.assertRaisesRegex(ht.StepFail, error):
              run()

  def test_a_device_re_enumerated_while_its_serial_is_read_is_never_absence(self):
    obs = ht.usb_observe()
    for site, run, error in self.sites():
      with self.subTest(site):
        self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
        sysfs = usb_tree(self, {'1-2': (*self.vp, 1, 3, 'OTHER', None)})   # a readable other serial, on its own absent
        real, n = obs.read_sysfs, [0]

        def during_replug(path, timeout=2.0, sysfs=sysfs):
          out = real(path, timeout)
          n[0] += 1
          os.rename(sysfs / '1-2', sysfs / f'gone{n[0]}')   # kept aside, so the new dir cannot reuse its inode
          shutil.copytree(sysfs / f'gone{n[0]}', sysfs / '1-2')
          return out
        with mock.patch.object(obs, 'read_sysfs', during_replug), self.assertRaisesRegex(ht.StepFail, error):
          run()

  def test_presence_is_the_one_matching_bus_port_and_two_are_refused(self):
    uid = self.board['uid']
    usb_tree(self, {'1-2': (*self.vp, 1, 3, uid, None), '1-4': (*self.vp, 1, 5, None, None)})
    self.assertEqual(ht.usb_device(self.facts['vid'], self.facts['pid'], uid), '1-2')   # the silent one is no match
    self.tmp = Path(tempfile.mkdtemp(dir=self.tmp))
    usb_tree(self, {'1-2': (*self.vp, 1, 3, uid, None), '1-4': (*self.vp, 1, 5, uid, None)})
    with self.assertRaisesRegex(ht.StepFail, '2 USB devices'):
      ht.usb_device(self.facts['vid'], self.facts['pid'], uid)


class OpenocdRoster(Tmp):
  def test_an_openocd_entry_loads_as_its_target_cfgs_device_with_its_probe_pin(self):
    b = self.load(max_roster(self.tmp), 'max32666fthr')
    self.assertEqual((b['kind'], b['flasher'], b['device'], b['probe'], b['entry'], b['install'], b['app']),
                     ('openocd', 'openocd', 'max32665', 'E6614C311B597D32', MAX_FLASHER,
                      (0x10000000, 0x10008000), (0x10008000, 0x10100000)))
    self.assertEqual((ht.STEPS['openocd'], ht.REENTRY['openocd']), (ht.STEPS['jlink'], ('retained-register',)))

  def test_refusals(self):
    for what, over, err in (('no USB ID pin', {'vid_pid': None}, 'needs its probe'),
                            ('a malformed pin', {'vid_pid': '2e8a:000c'}, 'vid_pid must be'),   # the registry's check
                            ('two pins', {'vid_pid': '0x2e8a 0x000c 0x1366 0x0101'}, 'needs its probe'),
                            ('another interface', {'args': '-f interface/jlink.cfg -f target/max32665.cfg'},
                             'not the roster form'),
                            ('a further option', {'args': MAX_FLASHER['args'] + ' -c "adapter speed 4000"'},
                             'not the roster form'),
                            ('no limits', {'args': '-f interface/cmsis-dap.cfg -f target/max32690.cfg'},
                             'no programming limits known for openocd device max32690')):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, err):
        ht.load_board(max_roster(self.tmp, **over), 'max32666fthr')

  def test_a_record_is_admitted_only_when_bound_to_this_probe_and_its_usb_id(self):
    b = self.load(max_roster(self.tmp), 'max32666fthr')
    root = self.tmp / 'build'
    root.mkdir()
    (root / 'tinyuf2.hex').write_text(':00000001FF\n')
    flasher = {'name': 'openocd', 'uid': 'E6614C311B597D32', 'device': 'max32665', 'vid_pid': '0x2e8a 0x000c'}
    row = {'flash': {'target': 'tinyuf2-openocd', 'flasher': flasher, 'inputs': ['tinyuf2.hex']},
           'sha256': {'tinyuf2.hex': ht.sha256(root / 'tinyuf2.hex')}}
    self.assertEqual(ht.admit_flash('r.json', row, root, b)['sha256'], row['sha256'])
    for what, fl in (('another USB ID', dict(flasher, vid_pid='0x1366 0x0101')), ('no USB ID', {
                       k: v for k, v in flasher.items() if k != 'vid_pid'}), ('another probe', dict(flasher, uid='1'))):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, 'not bound to this roster flasher'):
        ht.admit_flash('r.json', dict(row, flash=dict(row['flash'], flasher=fl)), root, b)

  def test_the_providers_flash_names_what_the_record_target_does(self):
    # the target (check_build's binding) and the install's provider flash: the same openocd, probe serial, USB ID,
    # cfgs and HEX; the provider adds the reset and shutdown the target runs as separate commands, and the install
    # drops program's verify, which the target has none of either
    b = self.load(max_roster(self.tmp), 'max32666fthr')
    hexp = '/b/tinyuf2.hex'
    seen = []
    op = ht.provider().flash_openocd(dict(ht.OpenocdProbe(b, self.tmp, None).flasher, verify=False), hexp, timeout=5,
                                     run=lambda cmd, timeout: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, '', ''))
    argv = ht.command_argv(seen[0])
    self.assertEqual(op.returncode, 0)
    target = ['openocd', '-c', 'tcl_port disabled; gdb_port disabled', '-c', 'adapter serial E6614C311B597D32', '-c',
              'adapter usb vid_pid 0x2e8a 0x000c', '-f', 'interface/cmsis-dap.cfg', '-f', 'target/max32665.cfg',
              '-c', f'init; halt; program {hexp}', '-c', 'reset', '-c', 'exit']
    for a in ('openocd', 'adapter serial E6614C311B597D32', 'adapter usb vid_pid 0x2e8a 0x000c', 'interface/cmsis-dap.cfg',
              'target/max32665.cfg'):
      self.assertIn(a, argv)
      self.assertIn(a, target)
    self.assertEqual(argv[-1], f'program {hexp} reset exit')

  def test_a_missing_openocd_is_refused_before_any_session(self):
    b = self.load(max_roster(self.tmp), 'max32666fthr')
    with mock.patch.object(ht.shutil, 'which', lambda t: None), self.assertRaisesRegex(ht.Refused, 'openocd must be on PATH'):
      ht.check_flasher(b)

  def test_the_observation_api_admits_every_function_the_runner_calls(self):
    # load_agentrc refuses an agentrc lacking OBSERVE_API before the lock; one missing here fails under it instead
    called = set(re.findall(r'\b(?:obs|usb_observe\(\))\.(\w+)\(', SCRIPT.read_text()))
    self.assertTrue(called)
    self.assertLessEqual(called, set(ht.OBSERVE_API))

class ProbeBusy(Tmp):
  """The busy check is agentrc's hil_flash.probe_users over the board's probe; an inconclusive check is a StepFail, never idle."""

  def calls(self, board, result=()):
    seen = []

    def users(flasher):
      seen.append(flasher)
      if isinstance(result, BaseException):
        raise result
      return list(result)
    with mock.patch.object(ht.provider(), 'probe_users', users):
      return ht.probe_busy(board), seen

  def test_each_flasher_is_checked_by_its_probe_serial(self):
    stlink = self.tmp / 'stlink.json'
    stlink.write_text(json.dumps({'boards': [{'name': 'stm32h563_nucleo', 'uid': 'U', 'tinyuf2': {
      'device': 'stm32h563zi', 'reentry': 'retained-register'}, 'flasher': {'name': 'stlink', 'uid': '0023'}}]}))
    for what, board, want in (
        ('jlink', self.load(roster(self.tmp)), {'name': 'jlink', 'uid': '1', 'args': '-device LPC55S69_M33_0'}),
        ('stlink', self.load(stlink, 'stm32h563_nucleo'), {'name': 'stlink', 'uid': '0023'}),
        ('openocd', self.load(max_roster(self.tmp), 'max32666fthr'),
         {'name': 'openocd', 'uid': 'E6614C311B597D32', 'vid_pid': '0x2e8a 0x000c',
          'args': '-f interface/cmsis-dap.cfg -f target/max32665.cfg', 'verify': True}),
        ('esptool', self.load(s3_roster(self.tmp), S3), {'name': 'esptool', 'uid': 'cp2102n'}),
        ('openocd_esp', ht.select_route(self.load(route_roster(self.tmp), S3), 'openocd_esp'),
         ROUTE['flasher'])):
      with self.subTest(what):
        users, seen = self.calls(board, [{'pid': 101, 'cmd': ['JLinkExe']}])
        self.assertEqual((users, seen), ([{'pid': 101, 'cmd': ['JLinkExe']}], [want]))

  def test_an_inconclusive_check_is_a_step_failure(self):
    board = self.load(roster(self.tmp))
    for error in (ht.provider().ProbeCheckInconclusive('/proc may hide other users'), ValueError('no probe lookup')):
      with self.subTest(type(error).__name__), self.assertRaisesRegex(ht.StepFail, str(error)):
        self.calls(board, error)


class Openocd(Tmp):
  """The openocd probe sessions over a fake openocd: the plumbing, not the rig."""

  def setUp(self):
    super().setUp()
    self.oocd = FakeOpenocd()
    self.board = {'name': 'max32666fthr', 'probe': 'E6614C311B597D32', 'device': 'max32665', 'flasher': 'openocd',
                  'entry': dict(MAX_FLASHER)}
    self.probe = ht.OpenocdProbe(self.board, self.tmp, self.tmp / 'log')
    self.answer, self.argv = None, []
    p = mock.patch.object(ht, 'spawn', lambda cmd, log, timeout, **k: self.argv.append(list(cmd)) or (
      self.answer(cmd) if self.answer else self.oocd.run(cmd)))
    p.start()
    self.addCleanup(p.stop)

  def test_a_session_is_init_the_commands_and_shutdown_on_the_pinned_probe(self):
    self.oocd.mem[0x2008BFFC] = 0xF01669EF
    self.assertEqual(self.probe.mem32([0x2008BFFC, ht.SCB_VTOR]), {0x2008BFFC: 0xF01669EF, ht.SCB_VTOR: 0x10008000})
    self.assertEqual(self.oocd.scripts[0], ['init', 'echo [mdw 0x2008bffc]', 'echo [mdw 0xe000ed08]', 'shutdown'])
    self.assertEqual(self.argv[0][:-1], ['openocd', '-c', 'tcl_port disabled', '-c', 'gdb_port disabled', '-c',
                                         'telnet_port disabled', '-c', 'adapter serial E6614C311B597D32', '-c',
                                         'adapter usb vid_pid 0x2e8a 0x000c', '-f', 'interface/cmsis-dap.cfg', '-f',
                                         'target/max32665.cfg', '-f'])
    self.assertEqual((Path(self.argv[0][-1]).parent, list(self.tmp.glob('*.tcl'))), (self.tmp, []))   # in the run dir, gone
    self.assertEqual(self.probe.write32(0x2008BFFC, 0), '0x0')
    self.assertEqual(self.oocd.scripts[-1], ['init', 'halt', 'mww 0x2008bffc 0x00000000', 'echo [mdw 0x2008bffc]', 'resume',
                                             'shutdown'])
    self.probe.sysreset()
    self.assertEqual(self.oocd.scripts[-1], ['init', f'mww 0x{ht.SCB_AIRCR:08X} 0x{ht.AIRCR_SYSRESETREQ:08X}', 'shutdown'])

  def test_a_session_fails_unless_it_reached_its_shutdown_without_an_error_line(self):
    ok = self.oocd.run
    for what, answer in (('a failed command', lambda cmd: (setattr(self.oocd, 'fail', lambda l: l == 'resume'), ok(cmd))[1]),
                         ('exit 0 with an error line', lambda cmd: (0, ok(cmd)[1] + 'Error: x\n')),
                         ('a nonzero exit', lambda cmd: (1, ok(cmd)[1])),
                         ('no shutdown', lambda cmd: (0, ok(cmd)[1].replace('shutdown command invoked', ''))),
                         ('killed', lambda cmd: (-9, ok(cmd)[1]))):
      self.oocd.fail = None
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, r'openocd failed \(exit') as e:
        self.answer = answer
        self.probe.run(['halt', 'resume'])
      self.assertFalse(e.exception.evidence['beforeTarget'])

  def test_only_no_matching_probe_before_any_debug_port_read_is_before_the_target(self):
    for what, out, before in (('no probe', OOCD_NO_PROBE, True),
                              ('a DPIDR read', OOCD_CONNECT + 'Error: unable to find a matching CMSIS-DAP device\n', False),
                              ('another failure', OOCD_CONNECT + 'Error: Failed to read memory at 0x2008bffc\n', False)):
      with self.subTest(what), self.assertRaises(ht.StepFail) as e:
        self.answer = lambda cmd, o=out: (1, o)
        self.probe.run(['halt'])
      self.assertEqual(e.exception.evidence['beforeTarget'], before)

  def test_a_timed_out_session_is_never_before_the_target(self):
    def hangs(cmd, log, timeout, **k):
      raise ht.SpawnTimeout(f'openocd timed out after {timeout}s', OOCD_NO_PROBE, [])
    with mock.patch.object(ht, 'spawn', hangs), self.assertRaisesRegex(ht.StepFail, 'openocd timed out') as e:
      self.probe.run(['halt'])
    self.assertFalse(e.exception.evidence['beforeTarget'])

  def test_reads_must_give_exactly_one_value_and_writes_must_read_back(self):
    ok = self.oocd.run
    self.answer = lambda cmd: (0, ok(cmd)[1].replace('0x2008bffc: 00000000', 'x'))
    with self.assertRaisesRegex(ht.StepFail, 'no single value'):
      self.probe.mem32([0x2008BFFC])
    self.answer = lambda cmd: (0, ok(cmd)[1].replace('0x2008bffc: 00000000 \n', '0x2008bffc: 00000000 \n0x2008bffc: 00000001 \n'))
    with self.assertRaisesRegex(ht.StepFail, 'no single value'):
      self.probe.mem32([0x2008BFFC])
    self.oocd.fail = None
    self.answer = lambda cmd: (0, ok(cmd)[1].replace('0x2008bffc: 00000001', '0x2008bffc: 00000000'))
    with self.assertRaisesRegex(ht.StepFail, 'reads back 00000000'):
      self.probe.write32(0x2008BFFC, 1)

  def test_a_result_is_read_only_from_an_echo_and_a_register_only_by_its_target_name(self):
    # rig, openocd 0ce743125 from a -f script: a bare `mdw` prints nothing, `reg xPSR` is not found and stops the script
    with self.assertRaisesRegex(ht.StepFail, 'no single value'):
      ht.mdw_value(self.probe.run(['mdw 0x2008bffc']), 0x2008BFFC)
    self.assertEqual(ht.mdw_value(self.probe.run([ht.shown('mdw 0x2008bffc')]), 0x2008BFFC), 0)
    with self.assertRaisesRegex(ht.StepFail, r'openocd failed \(exit 1\)') as e:
      self.probe.run(['halt', ht.shown('reg xPSR'), 'resume'])
    self.assertIn('register xPSR not found in current target', e.exception.evidence['tail'][-1])
    self.assertEqual(self.oocd.scripts[-1][:2], ['init', 'halt'])

  def test_two_samples_of_each_register_are_read_in_order(self):
    out = ''.join(f'pc (/32): 0x{0x10008400 + i:08x}\nr0 (/32): 0x{5 + i:08x}\nmsp (/32): 0x20001000\n'
                  f'xpsr (/32): 0x0100000{3 * i}\n' for i in (0, 1))
    self.assertEqual(ht.openocd_regs(out), [{'pc': 0x10008400, 'r0': 5, 'msp': 0x20001000, 'ipsr': 0},
                                            {'pc': 0x10008401, 'r0': 6, 'msp': 0x20001000, 'ipsr': 3}])
    with self.assertRaisesRegex(ht.StepFail, 'expected two samples'):
      ht.openocd_regs(out.replace('r0 (/32): 0x00000006\n', ''))

  def test_the_flash_is_judged_from_programs_phases(self):
    cmd, hexp = 'openocd ... -c "program /b/tinyuf2.hex reset exit"', '/b/tinyuf2.hex'
    self.assertEqual(ht.judge_openocd_target(0, oocd_program(), cmd, hexp), {'flashDownload': '** Programming Finished **'})
    failed = oocd_program().split('** Programming Finished')[0] + '** Programming Failed **\nshutdown command invoked\n'
    for what, code, out, c, before in (
        ('no probe', 1, OOCD_NO_PROBE, cmd, True),
        ('programming failed', 1, failed, cmd, False),
        ('an error line', 0, oocd_program(error='Error: checksum mismatch\n'), cmd, False),
        ('an indented error line', 0, oocd_program(error='  Error: checksum mismatch\n'), cmd, False),
        ('a nonzero exit', 1, oocd_program(), cmd, False),
        ('phases out of order', 0, oocd_program().replace('** Programming Finished **\n', '') +
         '** Programming Finished **\n', cmd, False),
        ('no shutdown', 0, oocd_program().replace('shutdown command invoked\n', ''), cmd, False),
        ('another image', 0, oocd_program(), cmd.replace(hexp, '/b/other.hex'), False),
        ('another command', 0, oocd_program(), cmd.replace(' reset', ' verify reset'), False)):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'the openocd flash failed') as e:
        ht.judge_openocd_target(code, out, c, hexp)
      self.assertEqual(e.exception.evidence['beforeTarget'], before, what)


# openocd 4c9931a through interface/stlink.cfg on ci.lan's NUCLEO-H743ZI (2026-12-10): its connect, and `program`'s probe
STLINK_OOCD_CONNECT = ('Open On-Chip Debugger 0.12.0+dev-g4c9931a (2026-11-10-15:02)\nLicensed under GNU GPL v2\n'
                       'adapter usb location: 11-1.7\n'
                       'Warn : DEPRECATED: auto-selecting transport "swd (dapdirect)". Use \'transport select swd\' to '
                       'suppress this message.\n'
                       'Info : STLINK V3J17M11 (API v3) VID:PID 0483:3754\nInfo : Target voltage: 3.284712\n'
                       'Info : SWD DPIDR 0x6ba02477\nInfo : [stm32h7x.cpu0] Cortex-M7 r1p1 processor detected\n')
# no ST-LINK of the serial, from the source (stlink_usb.c, libusb_helper.c): not provoked on the rig, whose other
# ST-LINKs a serial search would open
STLINK_OOCD_NO_PROBE = ('Open On-Chip Debugger 0.12.0+dev-g4c9931a (2026-11-10-15:02)\n'
                        'Info : No device matches the serial string\nError: open failed\n')


def stlink_oocd_program(device='STM32H74x/75x', size='2048k'):
  return (STLINK_OOCD_CONNECT + f'** Programming Started **\nInfo : Device: {device}\n'
          f'Info : flash size probed value {size}\nInfo : STM32H7 flash has dual banks\n'
          'Info : Bank (0) size is 1024 kb, base address is 0x08000000\n'
          'Warn : Adding extra erase range, 0x080073a0 .. 0x0801ffff\n** Programming Finished **\n'
          '** Resetting Target **\nshutdown command invoked\n')


class StlinkOpenocd(Tmp):
  def setUp(self):
    super().setUp()
    cfg = self.tmp / 'h743.json'
    cfg.write_text(json.dumps({'boards': [{'name': 'stm32h743nucleo', 'uid': 'U', 'probe': '004C00343137510F39383538',
                                           'tinyuf2': {'device': 'stm32h743zi'}}]}))
    board = self.load(cfg, 'stm32h743nucleo')
    self.bat = ht.BATTERIES[board['kind']](board, board_facts(board), self.tmp)

  def test_the_flash_must_probe_the_rosters_chip(self):
    cmd, hexp = 'openocd ... -c "program /b/tinyuf2.hex reset exit"', '/b/tinyuf2.hex'
    self.assertIsInstance(self.bat, ht.StlinkOpenocdBattery)
    self.assertEqual(self.bat.judge_program(0, stlink_oocd_program(), cmd, hexp),
                     {'flashDownload': '** Programming Finished **'})
    for what, out in (('another part', stlink_oocd_program(device='STM32H72x/73x')),
                      ('another size', stlink_oocd_program(size='1024k')),
                      ('no probe line', stlink_oocd_program().replace('Info : Device: STM32H74x/75x\n', ''))):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, "did not probe the roster's stm32h743zi") as e:
        self.bat.judge_program(0, out, cmd, hexp)
      self.assertFalse(e.exception.evidence['beforeTarget'])

  def test_the_busy_check_tells_agentrc_the_probe_is_an_stlink(self):
    seen = []
    with mock.patch.object(ht.provider(), 'probe_users', lambda fl: seen.append(fl) or []):
      self.assertEqual(ht.probe_busy(self.bat.b), [])
    self.assertEqual(seen, [{'name': 'openocd', 'uid': '004C00343137510F39383538',
                             'args': '-f interface/stlink.cfg -f target/stm32h7x.cfg'}])
    # its rule for an ST-LINK: any STM32_Programmer_CLI may use the probe, looked up under ST's vendor ID
    self.assertTrue(ht.provider()._on_stlink(seen[0]))
    self.assertEqual(ht.provider()._usb_filters(seen[0]), [{'vid': '0483'}])

  def test_no_stlink_of_the_serial_ends_before_the_target(self):
    self.assertTrue(self.bat.probe.failure(STLINK_OOCD_NO_PROBE)['beforeTarget'])
    self.assertFalse(self.bat.probe.failure(STLINK_OOCD_CONNECT + 'Error: open failed\n')['beforeTarget'])
    self.assertFalse(self.bat.probe.failure(OOCD_NO_PROBE)['beforeTarget'])   # CMSIS-DAP's, not an ST-LINK's


class OpenocdBatteryRun(Tmp):
  """OpenocdBattery.run end to end over the fake openocd and a fake drive."""

  def setUp(self):
    super().setUp()
    board = self.load(max_roster(self.tmp), 'max32666fthr')
    self.bat = bat = ht.OpenocdBattery(board, board_facts(board), self.tmp)
    oocd, f = FakeOpenocd(), bat.f
    self.oocd, self.present = oocd, [True]
    bin_path = bootloader_bin(self.tmp / 'c.bin', board_id=b'MAX32666-FTHR')
    oocd.flash[f['binBase']] = bin_path.read_bytes()

    def reset():   # DFU only with the magic retained
      self.present[0] = oocd.mem.pop(f['dblTapReg'], None) == f['dblTapMagic']
    oocd.on_reset = reset
    build = self.tmp / 'build'
    build.mkdir()
    (build / 'tinyuf2.hex').write_text(':00000001FF\n')
    self.files = {'bin': bin_path, 'hex': build / 'tinyuf2.hex', 'verify': [(f['binBase'], bin_path)],
                  'flash': {'root': build, 'binding': {'target': 'tinyuf2-openocd'},
                            'sha256': {'tinyuf2.hex': ht.sha256(build / 'tinyuf2.hex')}}}

    def spawn(cmd, log, timeout, cwd=None, **k):
      if cmd[0] == 'mcopy':
        self.present[0] = False
        oocd.flash[f['appStart']] = bat.fix['image']
        oocd.pc, oocd.vtor = bat.fix['handler'], f['appStart']
        return 0, ''
      return oocd.run(cmd) if cmd[0] == 'openocd' else (0, '')

    def fat_read(dev, name, length, log, offset=0, timeout=None):
      if name == 'INFO_UF2.TXT':
        data = (f'TinyUF2 Bootloader v1\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
                f'Flash Size: 0x{f["flashSize"]:08X} bytes').encode()
      else:
        data = ht.make_uf2(bat.fix['image'], f['appStart'], f['family'], self.tmp / 'cur')[1].read_bytes()[:length]
      return {'entries': {'CURRENT.UF2': [9, f['flashSize'] // 256 * 512]}, 'data': data, 'size': len(data)}
    (self.tmp / 'cur').mkdir()
    clock = [0.0]
    for p in (mock.patch.object(ht, 'usb_device', lambda *a: '9-2.2' if self.present[0] else None),
              mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'check_block', lambda d, timeout=None: None),
              mock.patch.object(ht, 'fat_read', fat_read),
              mock.patch.object(ht, 'spawn', spawn),
              mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)),
              mock.patch.object(ht.time, 'monotonic', lambda: clock[0] + 1e-3)):
      p.start()
      self.addCleanup(p.stop)

  def test_a_restore_reads_blinky_back(self):
    assert_restore_reads_blinky_back(self, self.oocd, 'halt', 'resume', 'fail')

  def test_a_failed_verify_keeps_the_operation(self):
    assert_a_failed_verify_keeps_the_operation(self, self.bat, self.files)

  def test_every_step_passes_with_each_probe_session_one_script(self):
    self.bat.run(self.files, 'v1')
    self.assertEqual([x['step'] for x in self.bat.steps if x['pass']], list(ht.STEPS['openocd']))
    self.assertEqual(self.oocd.flashes[0][-2:], ['-c', f'program {self.files["hex"]} reset exit'])
    s = self.oocd.scripts
    self.assertEqual((s[0][:2], s[0][-2:]), (['init', 'halt'], ['reset run', 'shutdown']))
    self.assertRegex(s[0][2], r'^dump_image \{\S+readback-\d+\.bin\} 0x10000000 0x5824$')
    self.assertEqual(self.bat.steps[0]['evidence'],
                     {'flashDownload': '** Programming Finished **', 'verified': True,
                      'operation': {'attempts': [{'kind': 'exited', 'exit': 0}], 'cleanup': 'done'}})
    self.assertEqual(s[1], ['init', 'halt', f'mww 0x{self.bat.f["dblTapReg"]:08x} 0x00000000',
                            f'echo [mdw 0x{self.bat.f["dblTapReg"]:08x}]', 'resume', 'shutdown'])   # cleared in dfu
    observe = next(x for x in s if 'echo [reg pc]' in x)
    self.assertEqual(observe[:5], ['init', 'halt', 'resume', f'sleep {2 * self.bat.f["dblTapDelayMs"] + 200}', 'halt'])
    self.assertEqual((observe.count('echo [reg pc]'), observe.count('echo [reg xpsr]'), observe[-2:]),
                     (2, 2, ['resume', 'shutdown']))
    self.assertIn(['init', f'mww 0x{ht.SCB_AIRCR:08X} 0x{ht.AIRCR_SYSRESETREQ:08X}', 'shutdown'], s)
    app = self.bat.steps[3]['evidence']
    self.assertEqual((app['pc'], app['vtor'], app['ipsr']), (hex(self.bat.fix['handler']), '0x10008000', 0))
    ev = self.bat.steps[-1]['evidence']
    self.assertTrue(ev['dfuCameUp'] and ev['magicConsumed'] and ev['appIntact'])

  def test_a_gapped_hex_is_read_back_run_by_run(self):
    run = self.tmp / 'run2.bin'
    run.write_bytes(b'\x01\x02')
    self.oocd.flash[0x100038c4] = b'\x01\x02'
    self.files['verify'] = self.files['verify'] + [(0x100038c4, run)]
    self.bat.install(self.files)
    self.assertRegex(self.oocd.scripts[0][3], r'^dump_image \{\S+\} 0x100038c4 0x2$')

  def test_an_install_whose_hex_does_not_read_back_fails(self):
    self.oocd.flash[self.bat.f['binBase']] = b'\xff' * 0x5824
    with self.assertRaisesRegex(ht.StepFail, 'does not read back'):
      self.bat.run(self.files, 'v1')
    self.assertEqual(self.bat.steps[-1]['step'], 'install')

  def test_a_failed_flash_before_the_probe_leaves_the_board_untouched(self):
    run = self.oocd.run
    self.oocd.run = lambda cmd: (1, OOCD_NO_PROBE) if cmd[-2] == '-c' else run(cmd)
    with self.assertRaisesRegex(ht.StepFail, 'the openocd flash failed'):
      self.bat.install(self.files)
    self.assertFalse(self.bat.touched)
    self.oocd.run = lambda cmd: (1, OOCD_CONNECT + 'Error: flash write failed\n') if cmd[-2] == '-c' else run(cmd)
    with self.assertRaisesRegex(ht.StepFail, 'the openocd flash failed'):
      self.bat.install(self.files)
    self.assertTrue(self.bat.touched)

  def test_an_app_image_that_does_not_read_back_fails_app_ran(self):
    spawn = ht.spawn

    def corrupt(cmd, *a, **k):
      out = spawn(cmd, *a, **k)
      if cmd[0] == 'mcopy':
        self.oocd.flash[self.bat.f['appStart']] = bytes(len(self.bat.fix['image']))
      return out
    with mock.patch.object(ht, 'spawn', corrupt), self.assertRaisesRegex(ht.StepFail, 'fixture image does not read back'):
      self.bat.run(self.files, 'v1')
    self.assertEqual(self.bat.steps[-1]['step'], 'app-ran')

  def test_dfu_after_an_install_that_kept_the_app_comes_up_by_the_retained_register(self):
    self.present[0] = False   # the install keeps a valid app, which boots
    ev = self.bat.dfu_after_install('v1')
    self.assertTrue(ev['dfuCameUp'] and ev['magicConsumed'])
    self.assertEqual(self.oocd.scripts[0][2], f'mww 0x{self.bat.f["dblTapReg"]:08x} 0x{self.bat.f["dblTapMagic"]:08x}')


def wch_roster(tmp, name='ch32v407_r0', **tinyuf2):
  t = {'reentry': 'retained-register', 'device': 'ch32v4x7', **tinyuf2}
  cfg = tmp / f'wch-{len(list(tmp.glob("wch-*.json")))}.json'
  cfg.write_text(json.dumps({'boards': [{'name': name, 'uid': '763A5E1AA7107B65', 'probe': 'E9B38F066FBB',
                                         'tinyuf2': {k: v for k, v in t.items() if v is not None}}]}))
  return cfg


class WchRoster(Tmp):
  def test_a_wch_entry_loads_as_the_wch_battery_of_its_device(self):
    b = self.load(wch_roster(self.tmp), 'ch32v407_r0')
    self.assertEqual((b['kind'], b['flasher'], b['device'], b['lock'], b['install'], b['app']),
                     ('wch', 'openocd', 'ch32v4x7', 'ch32v407_r0', (0, 0x8000), (0x8000, 0x80000)))
    self.assertEqual((ht.STEPS['wch'], ht.REENTRY['wch'], ht.BATTERIES['wch']),
                     (ht.STEPS['jlink'], ('retained-register',), ht.WchBattery))

  def test_refusals(self):
    for what, cfg, err in (('no device', wch_roster(self.tmp, device=None), 'needs tinyuf2.device'),
                           ('another device', wch_roster(self.tmp, device='ch32v20x'), 'needs tinyuf2.device'),
                           ('another port', wch_roster(self.tmp, name='max32666fthr'), 'needs tinyuf2.device')):
      with self.subTest(what), self.assertRaisesRegex(ht.Refused, err):
        ht.load_board(cfg, 'max32666fthr' if what == 'another port' else 'ch32v407_r0')
    with self.assertRaisesRegex(ht.Refused, 'is a WCH device'):
      ht.load_board(max_roster(self.tmp, args='-f interface/cmsis-dap.cfg -f target/ch32v4x7.cfg'), 'max32666fthr')

  def test_the_build_binds_the_wch_target_cfg_and_no_interface(self):
    self.assertEqual(ht.cb.openocd_cfgs('ch32v4x7'), ['-f', 'target/wch-riscv.cfg'])
    self.assertEqual(ht.cb.openocd_cfgs('max32665'), ['-f', 'interface/cmsis-dap.cfg', '-f', 'target/max32665.cfg'])


class RiscvFixture(unittest.TestCase):
  def test_the_image_jumps_to_its_setup_traps_into_a_loop_and_counts_in_a0(self):
    fix = ht.fixture(dict(WCH_FACTS), b'n' * 16)
    words = struct.unpack('<10I', fix['image'][:40])
    # riscv-none-elf-objdump of the image at 0x8000: j 0x800c; addi a0,a0,1; j 0x8004; lui sp,0x20001; mv sp,sp;
    # lui t0,0x8; addi t0,t0,1024; csrw mtvec,t0; li a0,0; j 0x8004; then at 0x8400 the trap loop, j 0x8400
    self.assertEqual(words, (0x00c0006f, 0x00150513, 0xffdff06f, 0x20001137, 0x00010113, 0x000082b7, 0x40028293,
                             0x30529073, 0x00000513, 0xfe1ff06f))
    self.assertEqual(struct.unpack_from('<I', fix['image'], 0x400), (0x0000006f,))
    self.assertEqual((fix['handler'], fix['fault'], fix['mtvec'], fix['sp']), (0x8004, 0x8400, 0x8400, 0x20001000))
    with self.assertRaisesRegex(ht.Refused, 'not 1024-byte aligned'):   # mtvec[9:2] are fixed to 0
      ht.fixture(dict(WCH_FACTS, appStart=0x8200), b'n' * 16)
    self.assertNotEqual(fix['image'], ht.fixture(dict(WCH_FACTS), b'm' * 16)['image'])


class FakeWch(FakeOpenocd):
  """openocd over a WCH-LinkE: the openocd board's sessions, RV32 registers, 16-bit memory, a `reset run` the
  next poll logs as a re-examination, and an attach that stops the target's USB until a reset (bench, 2026-11-11).
  The fixture's a0 advances by `a0_step` only across a running interval, ended by a `halt`; `program` chip-erases
  (wlink_erase), so no app survives the bootloader HEX."""

  def __init__(self):
    super().__init__()
    self.pc, self.a0, self.sp, self.mtvec, self.mem16 = 0, 5, 0, 0, {}
    self.on_attach, self.running, self.a0_step = None, True, 3

  def run(self, argv):
    if argv[-2] == '-c':
      self.flashes.append(argv)
      self.flash = {a: d for a, d in self.flash.items() if a < WCH_FACTS['appStart']}
      return 0, oocd_program()
    lines = Path(argv[-1]).read_text().splitlines()
    self.scripts.append(lines)
    if self.on_attach:
      self.on_attach()
    out = 'Info : WCH-LinkE  mode:RV version 2.22\nInfo : [wch_riscv.cpu.0] Examined RISC-V core\n'
    for line in lines:
      echo = re.fullmatch(r'echo \[(.*)\]', line)
      w = (echo[1] if echo else line).split()
      if self.fail and self.fail(line):
        return 1, out + f'Error: {line} failed\n'
      result = ''
      if w[0] == 'halt':
        self.a0 += self.a0_step if self.running else 0
        self.running = False
      elif w[0] == 'resume':
        self.running = True
      elif w[0] == 'reg':
        regs = {'pc': self.pc, 'a0': self.a0, 'sp': self.sp, 'mtvec': self.mtvec}
        result = f'{w[1]} (/32): 0x{regs[w[1]]:08x}'
      elif w[0] == 'mdh':
        a = int(w[1], 16)
        result = f'0x{a:08x}: {self.mem16.get(a, 0):04x} '
      elif w[0] == 'mwh':
        self.mem16[int(w[1], 16)] = int(w[2], 16)
      elif w[0] == 'reset':
        self.running = 'halt' not in w[1:]
        out += 'Error: [wch_riscv.cpu.0] Polling failed, trying to reexamine\n'
        if self.on_reset:
          self.on_reset()
      elif w[0] == 'dump_image':
        a, n = int(w[2], 16), int(w[3], 16)
        Path(w[1].strip('{}')).write_bytes(self.flash.get(a, b'')[:n])
      elif w[0] == 'shutdown':
        out += 'shutdown command invoked\n'
      if echo:
        out += result + '\n'
    return 0, out


class WchBatteryRun(Tmp):
  """WchBattery.run end to end over the fake WCH-LinkE openocd and a fake drive."""

  def setUp(self):
    super().setUp()
    board = self.load(wch_roster(self.tmp), 'ch32v407_r0')
    self.bat = bat = ht.WchBattery(board, board_facts(board), self.tmp)
    usb_tree(self, {'1-1': ('1a86', '8010', 1, 2, board['probe'], None)})   # the WCH-LinkE agentrc pins openocd to
    oocd, f = FakeWch(), bat.f
    self.oocd, self.present = oocd, [True]
    bin_path = bootloader_bin(self.tmp / 'c.bin', board_id=b'CH32V407-EVT-R0')
    oocd.flash[f['binBase']] = bin_path.read_bytes()

    def reset():   # DFU with the magic retained, or with no app to boot
      magic = oocd.mem16.pop(f['dblTapReg'], None) == f['dblTapMagic']
      self.present[0] = magic or f['appStart'] not in oocd.flash
    oocd.on_reset = reset
    oocd.on_attach = lambda: self.present.__setitem__(0, False)
    build = self.tmp / 'build'
    build.mkdir()
    (build / 'tinyuf2.hex').write_text(':00000001FF\n')
    self.files = {'bin': bin_path, 'hex': build / 'tinyuf2.hex', 'verify': [(f['binBase'], bin_path)],
                  'flash': {'root': build, 'binding': {'target': 'tinyuf2-openocd'},
                            'sha256': {'tinyuf2.hex': ht.sha256(build / 'tinyuf2.hex')}}}

    def spawn(cmd, log, timeout, cwd=None, **k):
      if cmd[0] == 'mcopy':
        if not self.present[0]:
          return 1, f"Can't open {cmd[3]}: No medium found"
        self.present[0] = False
        oocd.flash[f['appStart']] = bat.fix['image']
        oocd.pc, oocd.sp, oocd.mtvec = bat.fix['handler'], bat.fix['sp'], bat.fix['mtvec']
        return 0, ''
      return oocd.run(cmd) if cmd[0] == 'openocd' else (0, '')

    def fat_read(dev, name, length, log, offset=0, timeout=None):
      if not self.present[0]:
        raise ht.StepFail(f'{dev}: No medium found')
      if name == 'INFO_UF2.TXT':
        data = (f'TinyUF2 Bootloader v1\r\nModel: x\r\nBoard-ID: {f["boardId"]}\r\nDate: d\r\n'
                f'Flash Size: 0x{0x78000:08X} bytes').encode()   # the app region, as board_flash_size() reports
      else:
        data = ht.make_uf2(bat.fix['image'], f['appStart'], f['family'], self.tmp / 'cur')[1].read_bytes()[:length]
      return {'entries': {'CURRENT.UF2': [9, 0x78000 // 256 * 512]}, 'data': data, 'size': len(data)}
    (self.tmp / 'cur').mkdir()
    clock = [0.0]
    for p in (mock.patch.object(ht, 'usb_device', lambda *a: '9-2.2' if self.present[0] else None),
              mock.patch.object(ht, 'block_device', lambda p: '/dev/sdz'),
              mock.patch.object(ht, 'check_block', lambda d, timeout=None: None),
              mock.patch.object(ht, 'fat_read', fat_read),
              mock.patch.object(ht, 'spawn', spawn),
              mock.patch.object(ht.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)),
              mock.patch.object(ht.time, 'monotonic', lambda: clock[0] + 1e-3)):
      p.start()
      self.addCleanup(p.stop)

  def test_a_restore_reads_blinky_back(self):
    assert_restore_reads_blinky_back(self, self.oocd, 'halt', 'reset run', 'fail')

  def test_a_failed_verify_keeps_the_operation(self):
    assert_a_failed_verify_keeps_the_operation(self, self.bat, self.files)

  def test_every_step_passes_on_rv32_evidence_and_a_reset_run(self):
    self.bat.run(self.files, 'v1')
    self.assertEqual([x['step'] for x in self.bat.steps if x['pass']], list(ht.STEPS['wch']))
    s, reg = self.oocd.scripts, self.bat.f['dblTapReg']
    # cleared before the session whose reset brings DFU up: no session follows it while the drive is needed
    self.assertEqual(s[0], ['init', f'mwh 0x{reg:08x} 0x0000', f'echo [mdh 0x{reg:08x}]', 'shutdown'])
    self.assertEqual((s[1][:2], s[1][-2:]), (['init', 'halt'], ['reset run', 'shutdown']))
    observe = next(x for x in s if 'echo [reg a0]' in x)
    self.assertEqual((observe.count('echo [reg pc]'), observe.count('echo [reg mtvec]'), observe[-2:]),
                     (2, 2, ['resume', 'shutdown']))
    self.assertIn(['init', 'reset run', 'shutdown'], s)
    self.assertFalse(any(line.startswith('mww ') for x in s for line in x))   # no Arm AIRCR write
    app = self.bat.steps[3]['evidence']
    self.assertEqual((app['pc'], app['mtvec'], app['sp']), ([hex(self.bat.fix['handler'])] * 2, '0x8400', '0x20001000'))
    ev = self.bat.steps[-1]['evidence']
    self.assertTrue(ev['dfuCameUp'] and ev['magicConsumed'] and ev['appIntact'])

  def test_a_fixture_in_its_trap_loop_fails_app_ran(self):
    self.bat.run(self.files, 'v1')
    self.oocd.pc = self.bat.fix['fault']
    with self.assertRaisesRegex(ht.StepFail, 'not running from the bootloader handoff'):
      self.bat.observe_app(self.tmp / 'app.bin')

  def test_a_fixture_that_does_not_advance_between_samples_fails_app_ran(self):
    self.bat.run(self.files, 'v1')
    self.oocd.a0_step = 0   # in its loop but stalled
    with self.assertRaisesRegex(ht.StepFail, 'not running from the bootloader handoff'):
      self.bat.observe_app(self.tmp / 'app.bin')

  def test_a_repeat_install_over_an_app_comes_up_in_dfu_by_the_chip_erase(self):
    self.oocd.flash[self.bat.f['appStart']] = b'\x6f\x00\x00\x00' * 16   # a previous run's app, which would boot
    self.bat.run(self.files, 'v1')
    self.assertEqual([x['step'] for x in self.bat.steps if x['pass']], list(ht.STEPS['wch']))

  def test_only_a_reset_session_may_log_the_reexamination_and_only_once(self):
    out = 'Error: [wch_riscv.cpu.0] Polling failed, trying to reexamine\nshutdown command invoked\n'
    op = lambda o: one_attempt(subprocess.CompletedProcess(['openocd'], 0, o, ''))
    self.assertEqual(self.bat.probe.judge(op(out), ht.WCH_REEXAMINE), out)
    for what, o, benign in (('outside a reset', out, None), ('twice', out.replace('\n', '\n' + out.splitlines()[0] + '\n', 1),
                                                               ht.WCH_REEXAMINE),
                            ('another error', 'Error: [wch_riscv.cpu.0] Failed to read priv register.\n' + out,
                             ht.WCH_REEXAMINE)):
      with self.subTest(what), self.assertRaisesRegex(ht.StepFail, 'openocd failed'):
        self.bat.probe.judge(op(o), benign)

  def test_a_missing_probe_fails_the_install_untouched(self):
    # openocd 4c9931a with no WCH-LinkE of the serial (bench, 2026-11-11)
    no_probe = ('Info : No device matches the serial string\nError: open failed\n\n'
                'Error: [wch_riscv.cpu.0] Unsupported DTM version: -1\n')
    run = self.oocd.run
    self.oocd.run = lambda cmd: (1, no_probe) if cmd[-2] == '-c' else run(cmd)
    with self.assertRaisesRegex(ht.StepFail, 'the openocd flash failed') as e:
      self.bat.install(self.files)
    self.assertTrue(e.exception.evidence['beforeTarget'])
    self.assertFalse(self.bat.probe.failure('Info : WCH-LinkE  mode:RV version 2.22\nError: open failed\n')['beforeTarget'])

  def test_a_double_tap_write_that_does_not_read_back_fails(self):
    self.oocd.fail = None
    real = self.oocd.run

    def drop(argv):
      code, out = real(argv)
      return code, re.sub(r'(0x40006c28: )f016', r'\g<1>0000', out)
    self.oocd.run = drop
    with self.assertRaisesRegex(ht.StepFail, 'reads back'):
      self.bat.write_dbl_tap(0xf016)


if __name__ == '__main__':
  unittest.main()
