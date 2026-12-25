/*
 * The MIT License (MIT)
 *
 * Copyright (c) 2018 Ha Thach for Adafruit Industries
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

#include "board_api.h"
#include "romapi_flash.h"

// FLEXSPI_INSTANCE is based on FLASH_BASE defined in fsl_flexspi_nor_boot.h
#if defined(MIMXRT1064_SERIES) || defined(MIMXRT1176_cm7_SERIES)
  #define FLEXSPI_INSTANCE   1
#else
  #define FLEXSPI_INSTANCE   0
#endif

// Mask off lower 12 bits to get FCFB offset
#define FLASH_FCFB_ADDR (FLASH_BASE + (((uint32_t)_fcfb_origin) & 0xFFFl))
#define FLASH_IVT_ADDR  (FLASH_BASE + 0x1000)

//--------------------------------------------------------------------+
// IVT and BOOT Data
//--------------------------------------------------------------------+
// The FCFB has different offsets, but the IVT is consistent within the family
#define BOARD_BOOT_START (((uint32_t)_ivt_origin) - 0x1000)

// The ROM bootloader loader needs instructed to
// copy the text section, IVT structure and interrupt table.
#define BOARD_BOOT_LENGTH ((uint32_t)&_board_boot_length)

__attribute__((section(".boot_hdr.ivt"))) const ivt image_vector_table = {
  IVT_HEADER,                    /* IVT Header */
  IMAGE_ENTRY_ADDRESS,           /* Image Entry Function */
  IVT_RSVD,                      /* Reserved = 0 */
  (uint32_t)DCD_ADDRESS,         /* Address where DCD information is stored */
  (uint32_t)BOOT_DATA_ADDRESS,   /* Address where BOOT Data Structure is stored */
  (uint32_t)&image_vector_table, /* Pointer to IVT Self (absolute address) */
  (uint32_t)CSF_ADDRESS,         /* Address where CSF file is stored */
  IVT_RSVD                       /* Reserved = 0 */
};

__attribute__((section(".boot_hdr.boot_data"))) const BOOT_DATA_T g_boot_data = {
  BOARD_BOOT_START,               /* boot start location */
  BOARD_BOOT_LENGTH, PLUGIN_FLAG, /* Plugin flag */
  0xFFFFFFFF                      /* empty - extra data word */
};

const uint8_t dcd_data[] = {0x00};

#if defined(MIMXRT1176_cm7_SERIES)
  #define USE_BLHOST

// For blhost image-load, to create ivt at zero address we cooks boot data and left-out fcfb section. We need a copy to
// write to flash.
const BOOT_DATA_T g_boot_data_copy = {
  BOARD_BOOT_START,  /* boot start location */
  BOARD_BOOT_LENGTH, /* bootloader length */
  PLUGIN_FLAG,       /* Plugin flag */
  0xFFFFFFFF         /* empty - extra data word */
};

extern const flexspi_nor_config_t flash_nor_config_copy;
#endif

//--------------------------------------------------------------------+
// Flash with Caching
//--------------------------------------------------------------------+
// Flash Configuration Structure
extern const flexspi_nor_config_t flash_nor_config;
static flexspi_nor_config_t       flash_cfg; // local copy since ROM API may modify it

#define FLASH_CACHE_SIZE         4096
#define SECTOR_SIZE              (4 * 1024)
#define FLASH_CACHE_INVALID_ADDR 0xffffffff
#define FLASH_PAGE_SIZE          256
#define INSTALL_ATTEMPTS         3

static uint32_t _flash_page_addr = FLASH_CACHE_INVALID_ADDR;
static uint8_t  _flash_cache[SECTOR_SIZE] __attribute__((aligned(4)));
static bool     _install_failed; // flash holds an incomplete TinyUF2: refuse writes until reset

//--------------------------------------------------------------------+
//
//--------------------------------------------------------------------+

// Write TinyUF2 from SRAM to Flash: fcfb + bootloader (ivt, interrupt, text)
static bool write_tinyuf2_to_flash(void) {
  TUF2_LOG1("Writing TinyUF2 image to flash.\r\n");

#ifdef USE_BLHOST
  // blhost load-image with ivt at address 0, no FCFB in RAM, manual write it using copies
  // Write FCFB
  TUF2_ASSERT(board_flash_write(FLASH_FCFB_ADDR, &flash_nor_config_copy, sizeof(flexspi_nor_config_t)));

  // Write IVT (image vector table + boot data)
  TUF2_ASSERT(board_flash_write(FLASH_IVT_ADDR, &image_vector_table, sizeof(ivt)));
  TUF2_ASSERT(board_flash_write(FLASH_IVT_ADDR + sizeof(ivt), &g_boot_data_copy, sizeof(BOOT_DATA_T)));
  // DCD is not used, skip writing it

  // Write Interrupts + Text
  const uint8_t *image_data = (const uint8_t *)((uint32_t)_interrupts_origin);
  uint32_t       flash_addr = FLASH_IVT_ADDR + ((uint32_t)_ivt_length);
#else
  // sdphost write from fcfb to end of bootloader
  const uint8_t *image_data = (const uint8_t *)&flash_nor_config;
  uint32_t       flash_addr = FLASH_FCFB_ADDR;
#endif
  const uint32_t flash_end = FLASH_BASE + BOARD_BOOT_LENGTH;

  while (flash_addr < flash_end) {
    TUF2_ASSERT(board_flash_write(flash_addr, image_data, FLASH_PAGE_SIZE));
    flash_addr += FLASH_PAGE_SIZE;
    image_data += FLASH_PAGE_SIZE;
  }
  board_flash_flush();
  TUF2_ASSERT(board_flash_ok());
  TUF2_LOG1("TinyUF2 copied to flash.\r\n");
  return true;
}

void board_flash_init(void) {
#if defined(MIMXRT1176_cm7_SERIES)
  // MIMXRT1176 requires ROM_API_Init to be called before using ROM API functions
  ROM_API_Init();
  flash_cfg = flash_nor_config_copy;
#else
  flash_cfg = flash_nor_config;
#endif

  ROM_FLEXSPI_NorFlash_Init(FLEXSPI_INSTANCE, &flash_cfg);

  // TinyUF2 will copy its image to flash if one of conditions meets:
  // - Boot Mode is '01' i.e Serial Download Mode (BootRom)
  // - Flash FCFB is invalid (blank)
  //
  // NOTE: Self-flash is only performed when running from RAM (loaded via SDP).
  // When running from flash (XIP mode), we skip self-flash since TinyUF2 is
  // already in flash and re-flashing while executing from flash would crash.
  const uint32_t boot_mode  = (SRC->SBMR2 & SRC_SBMR2_BMOD_MASK) >> SRC_SBMR2_BMOD_SHIFT;
  const bool     fcfb_valid = (*(uint32_t *)FLASH_FCFB_ADDR == FLEXSPI_CFG_BLK_TAG);

  TUF2_LOG1("Boot Mode = %lu, fcfb_valid = %u\r\n", boot_mode, fcfb_valid);
  if (boot_mode == 1 || !fcfb_valid) {
    // Each attempt starts over; sectors that already match are not rewritten
    for (int i = 0; i < INSTALL_ATTEMPTS; i++) {
      if (write_tinyuf2_to_flash()) {
        return;
      }
    }
    TUF2_LOG1("TinyUF2 installation failed!\r\n");
    _install_failed = true;
  }
}

uint32_t board_flash_size(void) {
  return BOARD_FLASH_UF2_SIZE;
}

void board_flash_read(uint32_t addr, void *buffer, uint32_t len) {
  // Must write out anything in cache before trying to read.
  // board_flash_flush();

  memcpy(buffer, (uint8_t *)addr, len);
}

void board_flash_flush(void) {
  status_t status;

  if (_flash_page_addr == FLASH_CACHE_INVALID_ADDR) {
    return;
  }

  TUF2_LOG1("Erase and Write at address = 0x%08lX\r\n", _flash_page_addr);

  // Skip if data is the same
  if (memcmp(_flash_cache, (void *)_flash_page_addr, SECTOR_SIZE) != 0) {
    const uint32_t sector_addr = (_flash_page_addr - FLASH_BASE);

    __disable_irq();
    status = ROM_FLEXSPI_NorFlash_Erase(FLEXSPI_INSTANCE, &flash_cfg, sector_addr, SECTOR_SIZE);
    __enable_irq();

    // Use absolute address for cache invalidation, not the offset
    SCB_InvalidateDCache_by_Addr((uint32_t *)_flash_page_addr, SECTOR_SIZE);

    if (status != kStatus_Success) {
      TUF2_LOG1("Erase failed: status = %ld!\r\n", status);
      return;
    }

    for (int i = 0; i < SECTOR_SIZE / FLASH_PAGE_SIZE; ++i) {
      const uint32_t page_addr = sector_addr + i * FLASH_PAGE_SIZE;
      void          *page_data = _flash_cache + i * FLASH_PAGE_SIZE;

      __disable_irq();
      status = ROM_FLEXSPI_NorFlash_ProgramPage(FLEXSPI_INSTANCE, &flash_cfg, page_addr, (uint32_t *)page_data);
      __enable_irq();

      if (status != kStatus_Success) {
        TUF2_LOG1("Page program failed: status = %ld!\r\n", status);
        return;
      }
    }

    // Use absolute address for cache invalidation, not the offset
    SCB_InvalidateDCache_by_Addr((uint32_t *)_flash_page_addr, SECTOR_SIZE);
  }

  _flash_page_addr = FLASH_CACHE_INVALID_ADDR;
}

// A failed flush keeps its sector pending, so the next flush retries it
bool board_flash_ok(void) {
  return _flash_page_addr == FLASH_CACHE_INVALID_ADDR;
}

bool board_flash_write(uint32_t addr, const void *src, uint32_t len) {
  if (_install_failed) {
    return false;
  }

  const uint32_t page_addr = addr & ~(SECTOR_SIZE - 1);

  if (page_addr != _flash_page_addr) {
    // Write out anything in cache before overwriting it.
    board_flash_flush();
    if (!board_flash_ok()) {
      return false;
    }

    _flash_page_addr = page_addr;

    // Copy the current contents of the entire page into the cache.
    memcpy(_flash_cache, (void *)page_addr, SECTOR_SIZE);
  }

  // Overwrite part or all of the page cache with the src data.
  memcpy(_flash_cache + (addr & (SECTOR_SIZE - 1)), src, len);

  return true;
}

void board_flash_erase_app(void) {
  TUF2_LOG1("Erase whole chip\r\n");

  // Erase requests are handled before board_flash_init(). Initialize the ROM
  // configuration here as well, without writing the image before the erase.
#ifdef USE_BLHOST
  ROM_API_Init();
  flash_cfg = flash_nor_config_copy;
#else
  flash_cfg = flash_nor_config;
#endif

  // Perform chip erase first
  status_t status = ROM_FLEXSPI_NorFlash_Init(FLEXSPI_INSTANCE, &flash_cfg);
  if (status != kStatus_Success) {
    TUF2_LOG1("Flash init failed: status = %ld!\r\n", status);
    while (1) {}
  }

  status = ROM_FLEXSPI_NorFlash_EraseAll(FLEXSPI_INSTANCE, &flash_cfg);
  if (status != kStatus_Success) {
    TUF2_LOG1("Chip erase failed: status = %ld!\r\n", status);
    while (1) {}
  }

  // Read every flash word after discarding cached contents.
  SCB_InvalidateDCache_by_Addr((uint32_t*) FLASH_BASE, BOARD_FLASH_SIZE);
  volatile uint32_t const* flash = (volatile uint32_t const*) FLASH_BASE;
  for (uint32_t i = 0; i < BOARD_FLASH_SIZE / sizeof(uint32_t); ++i) {
    if (flash[i] != 0xffffffff) {
      TUF2_LOG1("Chip erase verification failed at 0x%08lX!\r\n", FLASH_BASE + i * sizeof(uint32_t));
      while (1) {}
    }
  }
  _flash_page_addr = FLASH_CACHE_INVALID_ADDR;
  TUF2_LOG1("Whole-chip erase verified.\r\n");

  // Re-write bootloader to flash after chip erase (only when running from RAM)
  TUF2_LOG1("Erase app firmware: ");
  write_tinyuf2_to_flash();

  SCB_InvalidateDCache_by_Addr((uint32_t*) FLASH_BASE, BOARD_BOOT_LENGTH);
#ifdef USE_BLHOST
  // RT1176 constructs its flash headers separately from the loaded image.
  if (memcmp((void const*) FLASH_FCFB_ADDR, &flash_nor_config_copy, sizeof(flexspi_nor_config_t)) != 0 ||
      memcmp((void const*) FLASH_IVT_ADDR, &image_vector_table, sizeof(ivt)) != 0 ||
      memcmp((void const*) (FLASH_IVT_ADDR + sizeof(ivt)), &g_boot_data_copy, sizeof(BOOT_DATA_T)) != 0) {
    TUF2_LOG1("TinyUF2 header verification failed!\r\n");
    while (1) {}
  }
  uint32_t const image_address = FLASH_IVT_ADDR + (uint32_t) _ivt_length;
  void const* image_data = _interrupts_origin;
#else
  uint32_t const image_address = FLASH_FCFB_ADDR;
  void const* image_data = &flash_nor_config;
#endif
  uint32_t const image_length = FLASH_BASE + BOARD_BOOT_LENGTH - image_address;
  if (memcmp((void const*) image_address, image_data, image_length) != 0) {
    TUF2_LOG1("TinyUF2 installation verification failed!\r\n");
    while (1) {}
  }
  TUF2_LOG1("TinyUF2 installation verified.\r\n");
}

#if defined(MIMXRT1011_SERIES)
// The factory tester (PID5600 Metro M7 Brains) patches this initializer in the SDP-loaded
// image, at __DATA_ROM + (&tester_erase_request - __DATA_RAM), to request a verified chip erase.
// Keep its name and .data placement: the tester derives that address from the ELF.
volatile uint32_t tester_erase_request = 0x13579BDF;
extern uint8_t __DATA_ROM[], __DATA_RAM[];

// Runs before check_dfu_mode(), so an existing app cannot start first
void board_init2(void) {
  if (tester_erase_request != DBL_TAP_MAGIC_ERASE_APP) {
    return;
  }

  // Only reached when the tester uploaded this image over SDP with the erase request patched in.
  // The image copy is what gets installed to flash: clear it so the erase stays one-shot
  uintptr_t const offset = (uintptr_t) &tester_erase_request - (uintptr_t) __DATA_RAM;
  *((volatile uint32_t*) ((uintptr_t) __DATA_ROM + offset)) = 0;
  tester_erase_request = 0;
  TINYUF2_DBL_TAP_REG = 0;

  indicator_set(STATE_WRITING_STARTED);
  board_flash_erase_app();
  indicator_set(STATE_WRITING_FINISHED);
}
#endif

bool board_flash_protect_bootloader(bool protect) {
  // TODO implement later
  (void)protect;
  return false;
}
