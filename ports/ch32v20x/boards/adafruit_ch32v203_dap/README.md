# Adafruit CH32V203 DAP UART rev A

TinyUF2 lets you update the board's firmware by copying a UF2 file to a USB
drive. Normal updates use your operating system's built-in USB storage
driver; no Zadig setup is needed.

## Updating firmware

1. Connect the board to your computer with a USB data cable.
2. Double-click **RESET** within 500 ms. A drive named **DAPBOOT** appears.
3. Copy a UF2 application built for this board to **DAPBOOT**.
4. The board restarts automatically and runs the application.

The NeoPixel indicates bootloader status:

| Color | Status |
| --- | --- |
| Green | USB connected and ready for a UF2 file |
| Orange activity | Writing firmware |
| Red | Waiting for USB enumeration |
| Purple | Brief double-reset detection window |

The yellow TX LED also indicates bootloader activity. The bootloader does
not drive the target SWD/JTAG signals.

## Application requirements

| Setting | Value |
| --- | --- |
| Microcontroller | CH32V203G6U6 |
| Clock | 96 MHz internal oscillator |
| RAM | 10 KB |
| Total flash | 224 KB |
| Bootloader reservation | First 16 KiB |
| Application start address | `0x4000` |
| Available application flash | 208 KiB |
| UF2 family ID | `0x699b62ec` |
| Bootloader USB VID:PID | `239A:0189` |

Use a 96 MHz application clock with enhanced flash reads enabled. An
application linked at address zero will not work with this bootloader.
Timing-sensitive NeoPixel code must stay in the first 32 KB of flash,
below `0x8000`.

To convert a binary already linked for `0x4000`, run from the TinyUF2
repository root, then copy `app.uf2` to **DAPBOOT**:

```sh
python lib/uf2/utils/uf2conv.py -c -f 0x699b62ec -b 0x4000 -o app.uf2 app.bin
```

## Building TinyUF2

Run these commands from the repository root with the RISC-V toolchain and
CMake installed:

```sh
git submodule update --init lib/tinyusb lib/uf2
python tools/get_deps.py ch32v20x
cmake -S ports/ch32v20x -B build-dap -DBOARD=adafruit_ch32v203_dap
cmake --build build-dap
```

## Initial installation and recovery

To enter the WCH ROM loader, hold **BOOT**, press and release **RESET**, then
release **BOOT**. Install or restore TinyUF2 through WCH ROM ISP.
On Windows, this recovery method requires the official
[WCH CH372/CH375 driver](https://www.wch-ic.com/downloads/CH372DRV_ZIP.html).

When switching from a zero-offset application to TinyUF2, erase the previous
application before installing the bootloader. Leave the device's option
bytes unchanged. Once TinyUF2 is installed, use double-click RESET and
**DAPBOOT** for normal application updates.
