/*
 * The MIT License (MIT)
 *
 * Copyright (c) 2026 Bob (grgrant)
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
 * THE SOFTWARE.
 */

#ifndef HWDESIGNS_CRESCENT_CITY_H_
#define HWDESIGNS_CRESCENT_CITY_H_

// HW Designs Crescent City Dev Board
// ESP32-S3-WROOM-1-N8 (8MB flash, no PSRAM), SSD1306 128x64 SPI OLED, SK6812 on GPIO48

//--------------------------------------------------------------------+
// Button
//--------------------------------------------------------------------+

// Enter UF2 mode if GPIO is pressed while 2nd stage bootloader indicator
// is on e.g RGB = Purple. If it is GPIO0, user should not hold this while
// reset since that will instead run the 1st stage ROM bootloader
#define PIN_BUTTON_UF2        0

// GPIO that implement 1-bit memory with RC components which hold the
// pin value long enough for double reset detection.
// Crescent City has no RC double-reset circuit.
// #define PIN_DOUBLE_RESET_RC

//--------------------------------------------------------------------+
// LED
//--------------------------------------------------------------------+

// GPIO connected to Neopixel (SK6812) data
#define NEOPIXEL_PIN          48

// Brightness percentage from 1 to 255
#define NEOPIXEL_BRIGHTNESS   0x10

// Number of neopixels
#define NEOPIXEL_NUMBER       1

// No separate indicator LED: the NeoPixel is used for flash writing too
// #define LED_PIN
// #define LED_STATE_ON          1

//--------------------------------------------------------------------+
// OLED (SSD1306 128x64, 4-wire SPI, internal pins only)
//
// Drawn by board.c from board_init_extension(). DISPLAY_PIN_SCK is deliberately NOT
// defined: that name switches on TinyUF2's colour TFT (ST7789/ILI9341)
// driver in boards.c, which an SSD1306 can't use.
//--------------------------------------------------------------------+

#define OLED_PIN_SCK          12
#define OLED_PIN_MOSI         11
#define OLED_PIN_CS           10
#define OLED_PIN_DC           9
#define OLED_PIN_RST          14

#define OLED_WIDTH            128
#define OLED_HEIGHT           64

// boards.c calls board_init_extension() (in board.c) at the end of board_init()
#define BOARD_INIT_CUSTOM     1

// Text shown on the OLED (title bar, version, file -> drive, footer)
#define DISPLAY_TITLE         "Crescent City"
#define DISPLAY_FILE_NAME     "firmware.uf2"
#define DISPLAY_FOOTER        "circuitpython.org"

//--------------------------------------------------------------------+
// USB UF2
//--------------------------------------------------------------------+

// Espressif allocated PID
#define USB_VID               0x303A
#define USB_PID               0x8437

// Keep these matching the CircuitPython board definition's USB strings
#define USB_MANUFACTURER      "HW Designs"
#define USB_PRODUCT           "Crescent City"

#define UF2_PRODUCT_NAME      USB_MANUFACTURER " " USB_PRODUCT
#define UF2_BOARD_ID          "ESP32S3-CrescentCity-v2.0"
#define UF2_VOLUME_LABEL      "CCITYBOOT"   // FAT label: 11 chars max
#define UF2_INDEX_URL         "https://www.crowdsupply.com/hw-designs/crescent-city-dev-board"

#endif
