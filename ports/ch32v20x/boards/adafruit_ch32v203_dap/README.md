# Adafruit CH32V203 DAP UART rev A

CH32V203G6U6, internal 96 MHz clock, 10 KB RAM and 224 KB flash with
enhanced reads enabled. TinyUF2 occupies the first 24 KB; applications must
be linked at `0x6000` and use UF2 family `0x699b62ec`.
Use a 96 MHz application clock too: enhanced flash access runs at SYSCLK/2
and must stay at or below 60 MHz, while USB needs a 48 MHz clock.

The USB mass-storage volume is `DAPBOOT`. Double-click RESET within 500 ms
to enter TinyUF2. BOOT+RESET remains the WCH ROM recovery path.
PA13 drives the active-high yellow TX status LED, so the MCU debug function
on PA13/PA14 is disabled. Target debug pins are not driven by the bootloader.
The PB1 GRB NeoPixel shows TinyUF2 status at reduced brightness: green when
USB is ready, orange during writes, red before enumeration, and purple in
the double-reset detection window. Its SysTick-based sender is adapted from
the CH32V4x7 port and preserves the timer and interrupt state.
The bootloader uses Adafruit USB VID:PID `239A:0189`, assigned to
CH32V203 DAP UART in `MBAdafruitBoards/Production/usb_vid_pid.csv`.

Build with the existing TinyUF2 CMake workflow:

```sh
git submodule update --init lib/tinyusb lib/uf2
python tools/get_deps.py ch32v20x
cmake -S ports/ch32v20x -B build-dap -DBOARD=adafruit_ch32v203_dap
cmake --build build-dap
```

Install the bootloader through WCH ROM ISP. Erase any previous application
first when changing the application offset; otherwise bytes from the old
image at `0x6000` could be mistaken for a reset vector. Do not change the
device's option bytes. Windows ROM ISP uses WCH's official driver; normal
TinyUF2 updates use the built-in USB storage driver.

Convert an application linked for `0x6000`, then copy it to `DAPBOOT`:

```sh
python lib/uf2/utils/uf2conv.py -c -f 0x699b62ec -b 0x6000 -o app.uf2 app.bin
```

The Arduino profile and bench test live in
[Adafruit_Arduino_Tester_Code](https://github.com/adafruit/Adafruit_Arduino_Tester_Code/pull/61).
Use its **Adafruit CH32V203 DAP UART (TinyUF2)** profile, not the zero-offset
ROM-upload profile. Timing-sensitive NeoPixel code must stay below `0x8000`.

Bench-tested on rev A, 2026-12-10: two UF2 uploads, automatic application
startup, double-click RESET re-entry, exact 29,584-byte application readback,
and power-cycle startup passed. LEDs were visually confirmed and UART
loopback reached 19 rounds with zero failures after the power cycle.
The board uses standard 4 KB erases once per sector per session because
fast 256-byte erase reported completion without clearing programmed data
on this prototype. Programming remains 256 bytes with readback verification.
The existing generic CH32V203 board retains its fast-page erase path.
This is manual bench evidence; this board is not in the automated HIL roster.

The NeoPixel revision also passed both board builds, ROM installation,
UF2 upload and application startup. Steady green was visually confirmed;
the application's UART reached five loopback rounds with zero failures.
Orange write activity is implemented but was not visually confirmed.
