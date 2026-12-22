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

// Crescent City: draw the UF2 "drag & drop" screen on the SSD1306 OLED.
//
// Monochrome take on the colour TFT screen (src/screen.c) used by the Feather
// ESP32-S3 Reverse TFT:
//
//   +--------------------------------+
//   |######## Crescent City ########|  inverted title bar
//   |             0.36.0             |  UF2_VERSION_BASE
//   | firmware.uf2         CCITYBOOT |
//   |    [dl]      ==>      [usb]    |  16x16 icons
//   |####### circuitpython.org ######|  inverted footer bar
//   +--------------------------------+
//
// The NeoPixel needs nothing here: main.c already shows red while USB is
// unplugged and green once the host mounts the drive (RGB_USB_MOUNTED).
//
// The screen is drawn into a 1 KB page-format framebuffer using TinyUF2's own
// 6x8 font (font8[] in src/images.c, the same one the TFT screen uses), then
// pushed once through the in-tree components/ssd1306 SPI driver.

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifndef CC_OLED_HOST_PREVIEW
#include "board_api.h"
#include "ssd1306.h"
#endif

// The boards component is also linked into the helper apps (apps/blinky,
// apps/update_tinyuf2, apps/erase_firmware). They define BUILD_APPLICATION
// and don't link src/images.c (font8), so the OLED is only drawn by the
// real UF2 bootloader.
#ifndef BUILD_APPLICATION

#ifndef UF2_VERSION_BASE
#define UF2_VERSION_BASE "TinyUF2"
#endif

extern const uint8_t font8[]; // src/images.c: 6 bytes (columns) per glyph, LSB = top row, ' '..'~'

#define FB_PAGES (OLED_HEIGHT / 8)
static uint8_t _fb[OLED_WIDTH * FB_PAGES];

//--------------------------------------------------------------------+
// Icons, 16x16, one uint16_t per row, bit 15 = leftmost pixel
//--------------------------------------------------------------------+

// download into tray (the TFT's "file" icon)
static const uint16_t icon_download[16] = {
  0x0000, 0x03C0, 0x03C0, 0x03C0, 0x03C0, 0x1FF8, 0x0FF0, 0x07E0,
  0xC3C3, 0xC183, 0xC003, 0xC003, 0xFFFF, 0xFFFF, 0x0000, 0x0000,
};

// solid right arrow
static const uint16_t icon_arrow[16] = {
  0x0000, 0x0000, 0x0080, 0x00C0, 0x00E0, 0xFFF0, 0xFFF8, 0xFFFC,
  0xFFFC, 0xFFF8, 0xFFF0, 0x00E0, 0x00C0, 0x0080, 0x0000, 0x0000,
};

// USB stick, plug up
static const uint16_t icon_usb[16] = {
  0x0FF0, 0x0810, 0x0A50, 0x0810, 0x1FF8, 0x1008, 0x1008, 0x1008,
  0x1008, 0x1008, 0x1008, 0x1008, 0x1008, 0x1008, 0x1FF8, 0x0000,
};

//--------------------------------------------------------------------+
// Framebuffer drawing
//--------------------------------------------------------------------+

static void fb_pixel(int x, int y, bool on) {
  if (x < 0 || x >= OLED_WIDTH || y < 0 || y >= OLED_HEIGHT) {
    return;
  }
  uint8_t* p = &_fb[(y >> 3) * OLED_WIDTH + x];
  uint8_t mask = (uint8_t) (1u << (y & 7));
  if (on) {
    *p |= mask;
  } else {
    *p &= (uint8_t) ~mask;
  }
}

static void fb_fill_rect(int x, int y, int w, int h, bool on) {
  for (int i = x; i < x + w; i++) {
    for (int j = y; j < y + h; j++) {
      fb_pixel(i, j, on);
    }
  }
}

static const uint8_t* glyph(char c) {
  if (c < ' ' || c > '~') {
    c = '?';
  }
  return &font8[(c - ' ') * 6];
}

// Proportional spacing: trim blank columns on both sides of each glyph,
// one blank column between glyphs, spaces 3 columns wide.
static void glyph_span(char c, int* first, int* last) {
  const uint8_t* g = glyph(c);
  int f = 0, l = 5;
  while (f < 6 && g[f] == 0) f++;
  while (l >= 0 && g[l] == 0) l--;
  if (f > l) { // blank glyph (space)
    f = 0;
    l = 1;
  }
  *first = f;
  *last = l;
}

static int text_width(const char* s, int sx, bool prop) {
  int w = 0;
  for (; *s; s++) {
    if (prop) {
      int f, l;
      glyph_span(*s, &f, &l);
      w += (l - f + 2) * sx;
    } else {
      w += 6 * sx;
    }
  }
  return w > 0 ? w - sx : 0; // drop the trailing inter-glyph gap
}

static void draw_text(int x, int y, const char* s, int sx, int sy, bool prop, bool on) {
  for (; *s; s++) {
    const uint8_t* g = glyph(*s);
    int f = 0, l = 5;
    if (prop) {
      glyph_span(*s, &f, &l);
    }
    for (int col = f; col <= l; col++) {
      for (int row = 0; row < 8; row++) {
        if (g[col] & (1u << row)) {
          fb_fill_rect(x + (col - f) * sx, y + row * sy, sx, sy, on);
        }
      }
    }
    x += prop ? (l - f + 2) * sx : 6 * sx;
  }
}

static void draw_text_centered(int y, const char* s, int sx, int sy, bool prop, bool on) {
  int x = (OLED_WIDTH - text_width(s, sx, prop)) / 2;
  draw_text(x < 0 ? 0 : x, y, s, sx, sy, prop, on);
}

static void draw_icon(int x, int y, const uint16_t icon[16]) {
  for (int row = 0; row < 16; row++) {
    for (int col = 0; col < 16; col++) {
      if (icon[row] & (0x8000u >> col)) {
        fb_pixel(x + col, y + row, true);
      }
    }
  }
}

//--------------------------------------------------------------------+
// Screen layout (128x64)
//--------------------------------------------------------------------+

#define TITLE_BAR_H   18
#define VERSION_Y     20
#define LABEL_Y       29
#define ICON_Y        38
#define FOOTER_Y      54

static void draw_drag_screen(void) {
  memset(_fb, 0, sizeof(_fb));

  // Title: black text on a white bar. Use double-size proportional text if
  // it fits, otherwise double-height only.
  fb_fill_rect(0, 0, OLED_WIDTH, TITLE_BAR_H, true);
  if (text_width(DISPLAY_TITLE, 2, true) <= OLED_WIDTH - 4) {
    draw_text_centered(0, DISPLAY_TITLE, 2, 2, true, false);
  } else {
    draw_text_centered(0, DISPLAY_TITLE, 1, 2, false, false);
  }

  // TinyUF2 version
  draw_text_centered(VERSION_Y, UF2_VERSION_BASE, 1, 1, false, true);

  // "firmware.uf2" on the left, volume label on the right (as on the TFT)
  const int file_w = text_width(DISPLAY_FILE_NAME, 1, false);
  const int vol_w = text_width(UF2_VOLUME_LABEL, 1, false);
  const int vol_x = OLED_WIDTH - vol_w;
  draw_text(0, LABEL_Y, DISPLAY_FILE_NAME, 1, 1, false, true);
  draw_text(vol_x, LABEL_Y, UF2_VOLUME_LABEL, 1, 1, false, true);

  // Icons centred under their labels, arrow centred between them
  const int dl_x = file_w / 2 - 8;
  const int usb_x = vol_x + vol_w / 2 - 8;
  draw_icon(dl_x, ICON_Y, icon_download);
  draw_icon((dl_x + usb_x) / 2 + 1, ICON_Y, icon_arrow);
  draw_icon(usb_x, ICON_Y, icon_usb);

  // Footer: black text on a white bar
  fb_fill_rect(0, FOOTER_Y, OLED_WIDTH, OLED_HEIGHT - FOOTER_Y, true);
  draw_text_centered(FOOTER_Y + 1, DISPLAY_FOOTER, 1, 1, false, false);
}

//--------------------------------------------------------------------+
// Hardware
//--------------------------------------------------------------------+

#ifndef CC_OLED_HOST_PREVIEW

// Called from board_init() in boards.c because board.h sets BOARD_INIT_CUSTOM.
// On ESP32 TinyUF2 only runs when the 2nd stage bootloader has already chosen
// UF2 mode, so the screen is never drawn on a normal boot.
bool board_init_extension(void) {
  static SSD1306_t dev; // ~1 KB, keep it off the stack

  memset(&dev, 0, sizeof(dev));
  // Sets up SPI2_HOST (1 MHz) with hardware CS, and pulses RST
  spi_master_init(&dev, OLED_PIN_MOSI, OLED_PIN_SCK, OLED_PIN_CS, OLED_PIN_DC, OLED_PIN_RST);
  dev._offset = 0;    // SSD1306 (the SH1106 needs 2)
  dev._flip = false;  // default init = 0xA1 / 0xC8, same orientation as CircuitPython

  ssd1306_init(&dev, OLED_WIDTH, OLED_HEIGHT);

  draw_drag_screen();
  ssd1306_set_buffer(&dev, _fb);
  ssd1306_show_buffer(&dev);

  return true;
}

#endif // CC_OLED_HOST_PREVIEW

#else // BUILD_APPLICATION

bool board_init_extension(void) {
  return true;
}

#endif // BUILD_APPLICATION
