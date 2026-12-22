# HIL bench history

Part of the HIL contract (`SKILL.md` beside this file): the measurements and dated bench observations behind its Limits.

## RT boards

metro_m7_1011 and imxrt1060_evk.

`install` from a blank board, or one whose ROM found no boot image, brings up DFU (measured on imxrt1060_evk 2026-10-12 and metro_m7_1011 2026-10-13). With no boot image a new J-Link session reads the flash wrong (imxrt1060_evk: zeros; metro_m7_1011: bytes shifted) until a `loadbin` has run; a `loadbin` compare reads it right. On metro_m7_1011, J-Link then prints "Invalid flash header detected." at the install's first reset.

On metro_m7_1011 (2026-10-13, J-Link V9.84), `tinyuf2-jlink`'s `loadfile` of the cmake HEX (0x60000400 on) reported "1 range affected (65536 bytes)" and, from a fresh session after it, 0x60000000, 0x6000BF00, 0x6000C000-0x6000C00F, 0x6000C200 and 0x6000FF00 read 0xFF while 0x60010000 kept its data. Its compare covered the whole block: over blinky it programmed, and right after a program it skipped ("Contents already match"). DFU came up within 2 s in each of these three runs. That every install by the target leaves [0x6000C000, 0x60010000), the app's first 16 KiB, erased is an inference from these samples and this HEX, not a measurement of every case.

On imxrt1060_evk (2026-10-13), the same target over blinky also reported "1 range affected (65536 bytes)"; from a fresh session after it, blinky's vectors at 0x6000C000-0x6000C00F and 0x6000C200 read 0xFF, while the FCB at 0x60000000 and 0x60010000 kept their data.

## imxrt1064_evk

On imxrt1064_evk (2026-10-18, the ci.lan rig, J-Link V9.78 on an external J-Link, S/N 000725299165, with "an old firmware
module: V1"; DIGPROG 0x006C0000, the marking that decides the silicon revision not read, the rig being remote, so both
IMXRT1064CE_A Rev 1.3 and IMXRT1064CE_B Rev 1.1 were checked), `tinyuf2-jlink`'s `loadfile` of the cmake HEX
([0x70000000, 0x70007134)) reported "1 range affected (65536 bytes)": from a fresh session after it, sentinels at 0x7000BF00
and 0x7000C000 (the app start) read 0xFF while 0x70010000 kept its data. So every install leaves [0x7000C000, 0x70010000),
the app's first 16 KiB, erased, as on the RT1060 (an inference from this sample and this HEX). The sentinels had been
programmed by `loadbin` over [0x7000BF00, 0x70010004) ("1 range affected (131072 bytes)"), which erased the FCB with block
0: a fresh session then read every flash word, the sentinels included, as 0xFF (no boot image, as on the RT1060), while
a session whose `loadbin` compare had run ("Contents already match") read them right. The install's reset after the
download printed "Could not find valid reset vector." then "Target halted on flash header read." (commissioning.md,
J-Link transcript shape), and "Invalid flash header detected." at the implicit reset before the download while the FCB
was erased. DFU came
up with serial BAE96FB95AFA6DBB8F00005002001200 (volume RT1064BOOT) at 1-1.2, on the same hub (1-1) as the probe at
1-1.1: the farm's cabling, which this contract's Limits records. The word at 0x20000FFC (the fixture's stack top, less
4, in DTCM) took a written value and read it back, then its saved value 0, so DTCM is enabled at the ROM default; the
FlexRAM fuse itself was not read.

## stm32f303disco

On stm32f303disco (2026-10-14, J-Link V9.84 on the board's J-Link OB), `tinyuf2-jlink`'s `loadfile` compared [0x08000000, 0x08004000) and reprogrammed only the 2 KiB pages that differed, erasing the rest of such a page past the image (a sentinel at 0x08003F00 read 0xFF from a fresh session after it), while 0x08004000 (the app start) and 0x08004800 kept their data. So an install keeps a valid app. DFU still came up without the fallback in the battery of 2026-10-14: the runner's verify session halted the core in TinyUF2's double-tap wait (`src/main.c`, magic armed), so its reset entered DFU as a double tap, an inference from that trace. When that reset misses the window the app boots, and the retained-register fallback brings DFU up after `dfu`'s 20 s wait.

stm32f303disco does not signal a disconnect when TinyUF2 comes up after a reset (by design, MB1035 Rev D.1 sheet 4, book 6582, the bench board's revision not read: USB USER's D+ has a fixed 1.5 kΩ pull-up, R16, to the 3V rail the ST-LINK USB keeps powered, so D+ stays high through an MCU reset; the F303 has no internal D+ pull-up, DS9118 Rev 14 Table 66 note 2; on the bench the host kept the old device), so the host does not re-enumerate it unless it was polling the device (TinyUF2 as an MSC disk) when the reset came. Its roster `usbPower` names its USB USER port on the Port Authority hub (PA40004, port 3).

A bench `uhubctl` cycle, a raw hub request, that met an enumeration in progress on hub 1-1 of an AMD 500-series xHCI controller killed that controller (2026-10-14: "HC died", every device on its buses lost, recovered by unbinding and binding `xhci_hcd`; the Port Authority hub needed a replug); hence the kernel's serialized `disable` and the 2 s in state `default`. On this hub `disable` 1 reads `off` from `uhubctl` (2026-10-14).

## stm32f303vc

On stm32f303vc, TinyUF2 write-protects its pages 0-7 at boot through the option bytes unless RCC_CSR's OBLRSTF is set, and it never clears that flag, so after any option-byte reload it skips protection until a power-on reset. A J-Link connect to a chip with that protection set prints the unlock note (commissioning.md, J-Link transcript shape) and, read from a fresh `-device Cortex-M4` session after it, leaves the option bytes at RDP 0xAA with no WRP and flash intact (three samples, 2026-10-14). Its double-tap word is the last SRAM word, 0x20009FFC; that it survives SYSRESETREQ is undocumented (RM0316 Rev 10, DS9118, PM0214, ES0204) and inferred from the commissioning run (2026-10-14: the reset without the magic booted the app, the one with it entered DFU and consumed it).

## stm32f411ve_discovery

On stm32f411ve_discovery (2026-10-15, J-Link V9.84 on the board's J-Link OB, rev A silicon: DBGMCU REV_ID 0x1000, ES0287 Rev 6), `tinyuf2-jlink`'s `loadfile` of the HEX ([0x08000000, 0x08003E18)) reported "1 range affected (16384 bytes)": from a fresh session after it, a sentinel at 0x08003F00 read 0xFF while sentinels at 0x08004000, 0x08007C00, 0x08008000, 0x0800C000, 0x08010000 (the app start) and 0x08010800 kept their data. So an install keeps a valid app.

TinyUF2 write-protects sectors 0-1 at every boot (`src/main.c`; on the F4 the option bytes take effect when OPTSTRT completes, with no reset, RM0383 Rev 4 3.6.2). A `-device stm32f411ve` connect to a chip with that protection prints the unlock note (J-Link transcript shape) and removes it by resetting the chip: with RCC_CSR cleared and TinyUF2 booted, the next such connect read RCC_CSR 0x14000000 (SFTRSTF, PINRSTF) and nWRP 0xFF, while a `-device Cortex-M4` connect read RCC_CSR 0 and nWRP 0xFC, the core running the app. A runner session that reset the chip that way after a retained-register re-entry booted the app and dropped DFU; the unlock is not in UM08001 Rev 9.78. Right after the flash target's unlock, a `Cortex-M4` session's halt failed ("CPU could not be halted", flash read back wrong) with no delay (three runs) and succeeded after a 200, 400, 600, 800 or 1500 ms `sleep`; TinyUF2's boot rewriting the option bytes is the inferred cause, and no rewrite time is documented.

Its double-tap word is 0x2000FFFC, the last word of the boot script's 64 KiB RAM; that it survives SYSRESETREQ is undocumented (RM0383 Rev 4 6.1.1) and inferred from the commissioning run (the reset without the magic booted the app, the one with it entered DFU and consumed it). DFU re-enumerated after each tested reset into DFU without port power control (OTG FS soft disconnect).

## lpcxpresso55s69

On lpcxpresso55s69 (2026-10-22, ci.lan, J-Link V9.78 on the board's LPC-Link2 at 1-1.3, rev 0A silicon: SYSCON DIEID 0x000426B0, UM11126 Rev 2.1 Table 149), `tinyuf2-jlink`'s `loadfile` of the HEX ([0x0, 0x130) and [0x200, 0x34CC); the BIN zero-fills the gap, the flash keeps it erased, so the install verifies each HEX run) reported "1 range affected (13824 bytes)" after a word at 0x3000 had been zeroed: from a fresh session after it, 0x3000 held the image again, a sentinel at 0x35F0 read 0xFF while 0x3600 and 0x10E00, past blinky in the app, kept theirs. So an install reprograms the 512-byte pages holding HEX data and keeps a valid app. TinyUF2's USB serial changed between builds: `FFR_GetUUID`, called without `FFR_Init` (UM11126 9.3.3.1), returned words of TinyUF2's own vector table. Read directly at 0x0009FC70 (UM11126 48.8) it is E059C3E208F9B955B3BA4C5CC7F3D13D, tinyusb's serial for this board.

## stm32f407disco

On stm32f407disco (2026-10-22, ci.lan, J-Link V9.78 on a J-Link OB at 13-2.4, rev Z silicon: DBGMCU REV_ID 0x1001, ES0182 Rev 19, whose rev Z rows match the other revisions; its 2.2.16, RDP level 2 with sector write protection, needs an RDP level this board never has), TinyUF2 write-protects sectors 0-1 at every boot as on the F411 (OPTCR 0x0FFCAAED: RDP 0xAA, nWRP 0xFFC). A `-device STM32F407VG` connect prints the unlock note, "Active write protection detected.", or "Active read protection detected." while TinyUF2 rewrites the option bytes, then "Device will be unsecured now." and "Device unlocked successfully.", and removes the protection by resetting the chip: after a `Cortex-M4` session cleared RCC_CSR, the next such connect read RCC_CSR 0x14000000 (SFTRSTF, PINRSTF) and nWRP 0xFFF, and TinyUF2 set nWRP 0xFFC again at its boot. Right after that unlock, a `Cortex-M4` session's halt stopped in TinyUF2's option-byte write and its flash read failed ("Could not read memory.") with no delay, and succeeded after a 1000 ms `sleep` (three runs). One unlock session's JLinkExe segfaulted (exit 139) without affecting the next. `tinyuf2-jlink`'s `loadfile` of the HEX ([0x08000000, 0x08003EA4)) reported "1 range affected (16384 bytes)" after a word at 0x08003000 had been zeroed: from a fresh session after it, 0x08003000 held the image again, a sentinel at 0x08003F00 read 0xFF while 0x08004000, 0x0800C000 and 0x08011000, past blinky in the app, kept theirs. So an install keeps a valid app, and DFU came up only through the retained-register re-entry.

## stm32h743nucleo

On stm32h743nucleo (2026-10-22, ci.lan, STM32CubeProgrammer v2.23.0 on the board's STLINK-V3 at 13-2.3, which reports "NUCLEO-H743ZI"; rev V silicon: DBGMCU IDC 0x20036450), TinyUF2 enumerates 239a:0097 at 13-1.4 (CN13) with serial 110018000951383432343236. `tinyuf2-stlink` of the HEX erased only sector 0 (128 KiB): with sector 0 rewritten beforehand holding a zeroed word at 0x08001000 and a sentinel at 0x08010000, and sector 1 holding blinky and a sentinel at 0x08030000, a fresh session after the install read the image at 0x08001000, 0xFF at 0x08010000, and blinky and the sentinel in sector 1. So an install keeps a valid app. The double-tap word 0x20010000 (DTCM) survives the CLI's software reset: by hand, with blinky installed, a reset with 0 there booted the app and one with the magic entered DFU and left the word 0; whether DTCM keeps its content over SYSRESETREQ is not stated in RM0433 Rev 8 as searched. The first battery's fixture, stack top 0x20001000, was refused by `board_app_valid`, whose stack test knew only the DTCM tops 0x20010000 and 0x20020000; it now takes any top inside the first DTCM 64 KiB.

On stm32h743nucleo (2026-10-22, ci.lan, TinyUF2 at 2b450c70 built with cmake by `check_build.py --hil-config test/hil/ci.json`, at 13-1.4 behind hub 13-1, readback over the ST-LINK with STM32CubeProgrammer), TinyUF2 programs internal flash across sector and bank boundaries. A prefill UF2 of one pseudo-random payload filled the target ranges and 0x08020000-0x08020100 in sector 1 (stack pointer 0, so TinyUF2 stays in DFU after a copy) and read back identical. After an ST-LINK reset into a fresh TinyUF2 session, a test UF2 with another fixed-seed payload, copied to the drive with mcopy, covered 0x080DC000-0x08120000, which crosses bank-1 sectors 6/7 and the bank boundary at 0x08100000 and covers bank-2 sectors 0-1, and 0x081E0000-0x081E4000 in bank-2 sector 7: every range read back byte-identical over the ST-LINK (SHA-256 e3fa9413, f762f5e6 and 10866569 for 0x080DC000-0x080E0000, 0x080E0000-0x08120000 and 0x081E0000-0x081E4000), and sector 1 still held the prefill. So the erase of non-blank sectors in both banks and the programming across the sector and bank boundaries work. The drive reported no error, but after neither copy did the host see a disconnect: the device kept its devnum and the kernel port-reset it, at +10.3 s after the prefill and +33.3 s after the test copy, after which the drive answered. A RAM read afterwards (`first_write` 1, `_wr_state.numBlocks` 0) matched a fresh TinyUF2 boot. The cause is not established (TinyUF2's reboot not seen by the host or hub 13-1, or something else), so whether a reset on this board shows the host a disconnect is open. The contract's `restore` then exited 0 with blinky copied, and DFU left and stayed away.

On stm32h743nucleo (2026-12-10, ci.lan, hathach/openocd `4c9931a` through `interface/stlink.cfg` on the board's STLINK-V3, which reports `STLINK V3J17M11 (API v3) VID:PID 0483:3754`; remote attempt `h743-openocd-1`, TinyUF2 at 4ba95e06), the battery passed install, dfu, copy, app-ran and reenter, and its cleanup restored blinky. `program` of the HEX probed `Device: STM32H74x/75x` and `flash size probed value 2048k` and erased sector 0 alone (`Adding extra erase range, 0x080073a0 .. 0x0801ffff`), and the double-tap word survived the provider's SYSRESETREQ (AIRCR write).

## stm32h563_nucleo

On stm32h563_nucleo (2026-10-15, STM32CubeProgrammer v2.23.0 on the board's STLINK-V3, STM32H563ZI rev Z), `tinyuf2-stlink` erased exactly the 8 KiB sectors holding HEX data (sectors 0 and 1 for a 15 KiB image): from a fresh session after it, a sentinel at 0x08003F00 read 0xFF while 0x08004000 and 0x08008000 (the app start) kept theirs. So an install keeps a valid app.

TinyUF2 sets no write protection on the H5 today: WRPSGn1 stayed 0xFFFFFFFF after it booted, since its boot-time call reads the option bytes with no bank selected. The H5's D+ pull-up is internal (RM0481 Rev 5 USB_BCDR.DPPU_DPD, reset value 0), so a reset shows the host a disconnect; its hub, 5-2 on htpc, has ganged power. The double-tap word is SRAM3's last, 0x2009FFFC, which a system reset keeps with option SRAM1_3_RST=1 (RM0481 Table 43; set on this chip).

The H5's debug AP stops answering after a killed ETM trace session until a power cycle (agentrc `target-debug`'s `etm-boards.md`; seen again 2026-10-15 before commissioning). Another board's run on the same hub can reset this one: on 2026-10-15 a P4 battery's ROM-mode enumeration errors on 5-2.3 made the hub power-cycle that port and reset 5-2.7 mid-read, and `install`'s FAT read timed out (exit 4).

## max32666fthr

On max32666fthr (2026-10-22, ci.lan, openocd 0.12.0+dev-02620-g0ce743125 on a Raspberry Pi debugprobe E6614C311B597D32 at 9-1.3, CMSIS-DAP at the target cfg's 100 kHz), TinyUF2 enumerates 0456:a010 at 9-2.2, 480M, with serial 0C81464124010B20FF0A08CC2C000000. No host rule opened its block device to the runner's user (tinyusb's `88-tinyusb.rules` covers 239a and 1fc9), so `/etc/udev/rules.d/89-tinyuf2-hil-access.rules` gives it group `adm`. That the double-tap word 0x2008BFFC survives SYSRESETREQ is undocumented (MAX32665 UG rev 3 4.3.3 keeps RAM over a system reset; the datasheet and errata are not in the library) and was shown by hand: with blinky installed, a SYSRESETREQ with 0 there booted the app, one with the magic entered DFU and left the word 0.

## metro_m4_express

On metro_m4_express (2026-11-01, ci.lan, J-Link V9.78 on a J-Link OB-Mini Plus 000063728691 at 9-1.1, ATSAMD51J19A DSU DID 0x60060005, BOOTPROT 13 already set in the user row), TinyUF2 enumerates 239a:0021 at 9-1.4 with serial 48AD95993243375320202031340A10FF, behind the same hub (9-1, 1a40:0201) as its probe. On htpc's bench, `loadfile` of the HEX programmed and verified it with BOOTPROT set and kept BOOTPROT and the app at 0x4000 (on ci.lan the contents already matched). Over a valid app DFU came up only through the retained-register re-entry, and the re-entry run passed with `controlBootedApp`, `dfuCameUp` and `magicConsumed` true. On htpc's bench, a J-Link session ending within ~600 ms of reset left SET_CONFIGURATION without its status stage (8/8 runs), fixed in `ports/samd51/boards.c`'s cycle-counter waits. That probe drops a session about 1 in 30 before any target access ("Communication timed out: Requested 4 bytes, received -1 bytes", VTref 0.000 V).

## ch32v407_r0

On ch32v407_r0 (2026-11-11, htpc, openocd 0.12.0+dev-g4c9931a, hathach/openocd `claude/wch-ch32v4x7`, on a
WCH-LinkE E9B38F066FBB, firmware 2.22, at 5-2.4; ESIG chip ID 0x46700010, the schematic's U2 a CH32V467VET; option bytes
0x40BF5AA5, RAM_CODE_MOD 0), TinyUF2 enumerates 239a:017d at 5-2.3, 480M, with serial 763A5E1AA7107B65 (the 8-byte
form; since e6cb28a1 TinyUF2 reports all 12 bytes), behind the same
ganged hub as its probe. tinyusb's HIL shares the board under the same name; what it had left on the board
before the first install is unknown, overwritten by a bench smoke test.

The flash driver's erase is the probe's chip erase (`wlink_erase`, command 81 02 01 01, `wchriscv.c` `ch32vx_erase`)
whatever the sectors, so `program` and `flash fillw` erase the whole code flash: sentinels at 0x5000 and 0x7FFC, past
the image, read erased from a fresh session after an install, and DFU comes up on the empty app.

The probe's attach (`wlink_init`'s 81 0d 01 02) leaves the clock tree on HSI with the core running: right after it
RCC_CTLR read 0x03006B83, HSEON and USBHS_PLLON clear (CH32V407RM Rev 1.3 3.4.1, book 6684, p24-25), where TinyUF2's
SystemInit and `board_dfu_init` set both. An enumerated TinyUF2 dropped off USB 2.4-3.2 s after the attach in each of
five trials (also with a `resume` right after `init`, and with the command alone over raw USB), its USBHS frame number
frozen and its other USBHS registers unchanged; it stays off until the next reset. With no probe session it stayed
enumerated for 25 s. So the WCH battery opens no probe session while it still needs the drive.

A `reset run` logs "Hart unexpectedly reset!" and then the `WCH_REEXAMINE` line; a `mww` to PFIC_CFGR fails with fence
and abstract-command errors, so `reset run` is the system reset.

On ci.lan (2026-11-12, openocd 0.12.0+dev-g4c9931a, the same probe at 21-1.3), TinyUF2 enumerates 239a:0183 at 21-1.1,
480M, with serial 763A5E1AA7107B65 (the 8-byte form), behind the same 1a40:0201 hub (21-1) as its probe and three
other WCH-LinkEs. Before
the first install tinyusb had left an example that enumerated nothing; its flash held "Hello from TinyUSB" (the first
128 KiB, sha256 ad515584605d62605f0e833a2246e858f4bf97d69c2159e36f69dc647ca770cd). A word at 0x20000FFC took 0xA5C3E1F0
and its saved value back under the hold, and the re-entry run (run-20261112-032534) passed with `controlBootedApp`,
`dfuCameUp` and `magicConsumed` true. tinyusb's HIL at its master 53c1d147 then passed on the board (14 tests, its two
FreeRTOS examples unbuilt).

## J-Link

J-Link's QSPI loader is undocumented (SEGGER UM08001 has nothing on it). Historically, at sampled sentinel points on both RT boards, the runner's former `loadbin` install (no longer issued) lost the rest of its 64 KiB block past the image while a sentinel at 0x60010000, in the next block, survived; a sample, not a guarantee for every image.

`JLinkExe` sometimes crashes in `libjlinkarm` at the probe connect on htpc (SIGSEGV; once a glibc double-free abort); the cause is unknown. Seen in 2 of 94 runner sessions on 2026-10-12.

## Shared hubs

A device hung mid-write makes the host controller retry its enumeration, which stalled a J-Link connect on the same hub for ~80 s (lpcxpresso55s69); that the hub is the cause is a hypothesis.

Port cycle reach (enumeration-reach evidence only: physical power removal on 5-3 was not measured), measured 2026-10-17 on htpc (kernel 6.12) on hub 5-3 (Adafruit Port Authority PA40004, Microchip USB2514B, `uhubctl` reports `ppps`), under a hold of every board on it (metro_m7_1011, espressif_p4_function_ev, bench_esp32s3 and espressif_esp32s3_devkitc_1): writing `disable` 1 then 0 on an empty port (5-3.1) produced no kernel log line and no device-number change on 5-3.2 or 5-3.4; the same on the occupied port 5-3.4 (the P4's USB-Serial-JTAG unit) disconnected and re-enumerated only that device (device number 69 to 14) while 5-3.2 kept device number 73. Not measured: whether VBUS on the cycled port actually dropped (no meter or bus-powered indicator was used, and a hub with no power switch would show the same disconnect and re-enumeration), an enumeration storm (no safe way to manufacture one), and the ganged hubs 5-1 and 5-2 (Terminus FE 2.1, 1a40:0201, `uhubctl` reports `ganged`), whose other devices are not rig boards.

Documented (read-doc, 2026-10-17): USB Specification 2.0 (book 775), section 11.11, p363: with per-port power switching a port's power is off in the Powered-off state; with ganged switching "the power to a gang is not turned off unless all ports in a gang are in the Powered-off or Not Configured states", so a `usbPower` cycle of one port on a ganged hub removes no power while another port in the gang is powered, and can switch the whole gang off when it is the last. Section 11.11 also lets a hub with no power switches report per-port switching, and 11.11.1 requires a hub with several gangs to report it, so `ppps` alone does not prove a port's power is switched on its own. Microchip DS00001692 USB251xB data sheet (book 6533), p19 and p22: individual port power switching is the default strap (`PORT_PWR`), and the ability to switch per port is "hardware implementation dependent" (p22). Microchip DS80000627D USB251xB errata (book 6531), module 4, p4: a full-/low-speed device that self-detaches and re-attaches within 100 µs of SE0 may not be seen as a detach, and "may result in a failure to establish a connection after re-attach"; workaround 2 is a port reset. No Terminus FE 2.1 document is in the library (searches FE2.1, Terminus, 1a40: no match). The kernel's `disable` attribute (drivers/usb/core/port.c `disable_store`, v6.12.48) clears PORT_POWER through `usb_hub_set_port_power`, which sends ClearPortFeature(PORT_POWER) for that port only.

Board design (read-pcb, 2026-10-18): the Port Authority is inferred to be Adafruit's Smart HIL Hub (adafruit/MBAdafruitBoards `Development/HIL Bench/Smart HIL Hub`, @ a2003e8687c1), the only four-port USB2514B design in that repository; its strings and configuration live in its EEPROM (U14), which was not read, and its revision is not known. Revisions A, B and C wire it the same way: each `PRTPWRn` drives the EN pin of its own Diodes AP22653 load switch (U2, U6, U8, U10 for ports 1-4), and each switch's output feeds only its own port: USB-A VBUS, JST-XH header, 100 µF, and a green LED to ground through 2.2 kΩ, so no port's power is ganged. The PRTPWR nets carry no battery-charging strap, but the EEPROM can still enable battery charging (USB251xB data sheet, book 6533, p18-19). Documented (read-doc): the hub asserts PRTPWR to enable VBUS through the switch's EN (book 6533, p17, §4.1.1); the AP22653's enable is active-high, and a disabled switch discharges its output through 600 Ω typical "for limited time", a duration the data sheet does not give (Diodes DS41186 Rev 5-2, book 6580, p1, p5 Note 9, p11). If that discharge lasts, an unloaded port's 100 µF falls with τ ≈ 60 ms, below 1 % of 5 V in about 0.3 s, inside the runner's 1 s off (`PortPower.OFF`); if it stops early, the LED branch drains the port only to about the LED's forward voltage. This is a design estimate, not a measurement. It does not cover a self-powered board that back-drives VBUS. stm32f303disco, the one `usbPower` board (port 3), is powered from its ST-LINK USB, but by design its USB USER VBUS goes only to two series BAT60J Schottky diodes pointing into the board's 5V (D4, D5, MB1035 Rev D.1 sheet 4, book 6582), so it does not back-drive the port beyond their reverse leakage; the bench board's revision was not read, and a cycle of port 3 itself was never measured. The INA3221 (IC2) senses ports 1-3's switched VBUS and is reachable only through the hub's STEMMA QT I2C header, so an I2C adapter there could measure the drop on port 3; that has not been tried.

## espressif_p4_function_ev JTAG route

Commissioned 2026-10-20 on htpc (ESP32-P4 rev v1.0, openocd-esp32 v0.12.0-esp32-20260703, agentrc 4f6a028). Documented (read-doc): the USB Serial/JTAG controller is a full-speed CDC-ACM and JTAG device on an internal PHY (ESP32-P4 TRM Rev 0.7, book 6567, p3187-3188); `EFUSE_USB_PHY_SEL` 0 gives it the GPIO24/25 PHY and OTG11 the GPIO26/27 one (p942; the bench chip's value was not read). RTS=1 with DTR=0 on its CDC resets the SoC (Table 54.3-2, p3190), a "USB (UART) reset", classified as an HP Core Reset (Table 11.1-1, p1082-1083); the TRM does not say whether the controller's USB connection survives it, and Deep-sleep powers it down (p3195). The errata (book 6568 v1.4) list nothing for it. Measured: the USJ (5-3.4) kept its device number through esptool hard resets, polled every 2 ms for 3 s after three sessions, and stayed available through two battery runs over the route (`run --route openocd_esp`, 04:30 and 04:33), whose esptool sessions follow the install; then `install` and `restore` under a hold passed, as did three restores before them. Each provider session logged no failed event and only "Reset cause (24)".

The provider starts no earlier than one second after the runner's call, which follows its esptool session's hard reset (agentrc's `BOOT_SETTLE`; until the `lib/agentrc` pin 7a3278e the runner waited that second itself). Without the wait (openocd started ~4 ms after the session ended), 6 of 6 route restores failed every `reset init` of the session: `reset-assert-post` could not write 0x500c2064 (sysbus access failed, target not halted) and the reset cause read 3, software system reset. The provider stopped before writing each time. Plain openocd sessions after the same esptool session passed 17 of 17 (driven by `-c` or over Tcl, the provider's argv and wrapper, 0.15-2 s gaps); the provider called ~150 ms after it passed 4 of 4 and called immediately failed 2 of 2. The cause is unknown (agentrc #160).

## esptool boards

At the end of a UF2 copy TinyUF2 restarts while the host's usb-storage is still talking to it: the host log shows a reset of that device and read errors on its block device. Seen on the S3 and the P4; other ports are unchecked. On the P4, while an esptool session holds the chip, the host log shows a full-speed device on TinyUF2's USB path that never answers its descriptor request (htpc 2026-10-14); the battery passed with it.

On ci.lan (2026-10-22) espressif_esp32s3_devkitm_1 (rev v0.1, 8 MB embedded flash) and espressif_p4_function_ev (rev v0.1, 16 MB; the build's minimum revision is v0.0, so esptool needs no `--force`) reach the host through the rig's TS3USB30 mux, whose select pin S is the chips' GPIO47. TinyUF2 never drives GPIO47 and it floats from reset; the TS3USB30 datasheet (TI, book 6585) gives S low as D1 and S high as D2 (Table 1, p12) and leaves a floating S undefined, recommending a pull (9.2.1, p13). On every install, battery and DETACH cycle that day TinyUF2 and the DFU runtime app enumerated on the host side, so the mux held that position; a `dfu` step that sees no device on these boards points here first. Ten DFU_DETACH cycles under a hold on each board (S3 on 11-1.3, P4 on 11-1.1) showed, in each DETACH window, only the app's disconnect and TinyUF2's re-enumeration, never a USB reset; the host's kernel clock read 5.02 s ahead of /proc/uptime, measured with a /dev/kmsg marker, when matching the windows.

## esptool USJ resets

Over a USJ, esptool 5.3.1, as 5.2.0, picks its USB-JTAG-Serial reset for a tty whose USB PID is 0x1001 (`loader.py` `_construct_reset_strategy_sequence`, `reset.py` `USBJTAGSerialReset`). 5.2.0 hard-reset the ESP32-S31 with its USB timing (`targets/esp32c5.py` `hard_reset`, which its `ESP32S31ROM` inherits); 5.3.1's `ESP32S31ROM.hard_reset` instead pulses RTS without that timing over a USJ (`loader.py` `hard_reset` with `uses_usb` false: RTS 1, 0.1 s, RTS 0), which on the board (2026-10-21) brought TinyUF2 up after the install, not the ROM loader, and 5.3.1 loads its v2 flasher stub on the ESP32-S31 unless `--no-stub`.

The USJ resets the chip while RTS is 1 and DTR 0 and holds a download flag set by RTS 0, DTR 1 (ESP32-S31 TRM v0.1 Table 22.3-2, Table 22.5-2, pp. 779, 785), so an open that clears DTR before RTS resets the chip: pyserial 3.5 applies DTR, then RTS, after the tty open has raised both (`serialposix.py` `open`), so opening with both cleared passes RTS 1, DTR 0. The runner opens no tty of its own; only its esptool sessions do, each of which resets the chip anyway.

On espressif_esp32s31_func_core a download-boot request made over TinyUF2's OTG side (a 1200-baud touch) survives a USJ reset, so a USJ `--after hard-reset` comes back in the ROM loader, not TinyUF2; esptool over the ROM's OTG CDC with `--after hard-reset` clears it (issue #555, bench-observed; undocumented in the TRM). The runner never makes that request.

## Update battery

The first bench run (metro_m7_1011, 2026-10-21, before `update-variant` read the drive's version) waited for DFU to leave, which the host's reset-and-verify never showed: the update's completion is inferred from the cleanup's J-Link compare finding the bootloader region changed and the core idle in `tud_task`, not read back.
