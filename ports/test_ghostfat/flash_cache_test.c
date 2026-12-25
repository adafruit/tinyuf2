// SPDX-License-Identifier: MIT
// board_flash_write() of the page-cache port in FLASH_SOURCE, against a flash model in RAM.
// CMakeLists.txt defines TEST_<port> and supplies empty headers for the SDK ones the port includes.
#ifdef NDEBUG
  #undef NDEBUG
#endif
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PAGE_COUNT 4u
#define FLASH_SIZE (PAGE_COUNT * TEST_PAGE_SIZE)

static uint8_t  flash[FLASH_SIZE] __attribute__((aligned(TEST_PAGE_SIZE)));
static uint8_t  expected[FLASH_SIZE];
static unsigned erase_count[PAGE_COUNT];
static size_t   programmed[PAGE_COUNT];

static int flash_model_read(uintptr_t addr, void *buffer, size_t len) {
  assert(addr >= (uintptr_t)flash && addr + len <= (uintptr_t)flash + FLASH_SIZE);
  memcpy(buffer, (const void *)addr, len);
  return 0;
}

static int flash_model_erase(uintptr_t addr, size_t len) {
  const size_t offset = addr - (uintptr_t)flash;
  assert(offset < FLASH_SIZE && offset % TEST_PAGE_SIZE == 0 && len == TEST_PAGE_SIZE);
  memset(flash + offset, 0xff, len);
  erase_count[offset / TEST_PAGE_SIZE]++;
  return 0;
}

static int flash_model_program(uintptr_t addr, const void *data, size_t len) {
  const size_t offset = addr - (uintptr_t)flash;
  assert(offset < FLASH_SIZE && offset % TEST_PAGE_SIZE + len <= TEST_PAGE_SIZE);
  for (size_t i = 0; i < len; i++) {
    assert(flash[offset + i] == 0xff);
  }
  memcpy(flash + offset, data, len);
  programmed[offset / TEST_PAGE_SIZE] += len;
  return 0;
}

// Supply only what the port's source takes from boards.h and its SDK.
#define TUF2_LOG              0
#define BOARD_FLASH_SIZE      FLASH_SIZE
#define BOARD_FLASH_APP_START ((uintptr_t)flash)
#define __disable_irq()
#define __enable_irq()

// The ports hold flash addresses in uint32_t and cast them to pointers: widen it to the host's.
#define uint32_t uintptr_t

#if defined(TEST_ESPRESSIF)
typedef struct {
  uint32_t size;
} esp_partition_t;
static const esp_partition_t ota0 = {FLASH_SIZE};
  #define esp_partition_find_first(...)         (&ota0)
  #define esp_partition_read(_p, _a, _b, _n)    flash_model_read(_a, _b, _n)
  #define esp_partition_erase_range(_p, _a, _n) flash_model_erase(_a, _n)
  #define esp_partition_write(_p, _a, _b, _n)   flash_model_program(_a, _b, _n)

#elif defined(TEST_KINETIS_K32L2) || defined(TEST_LPC55)
typedef int status_t;
typedef int flash_config_t;
typedef int ftfx_cache_config_t;
enum {
  kStatus_Success      = 0,
  kStatus_FTFx_Success = 0,
  kStatus_FLASH_EccError,
};
  #define TU_LOG1(...)
  #define FLASH_Init(_c)                kStatus_Success
  #define FLASH_GetProperty(_c, _p, _v) ((void)(_v))
  #define FLASH_Read(_c, _a, _b, _n)    flash_model_read(_a, _b, _n)
  #define FLASH_Erase(_c, _a, _n, _k)   flash_model_erase(_a, _n)
  #define FLASH_Program(_c, _a, _b, _n) flash_model_program(_a, _b, _n)
  #define FTFx_CACHE_Init(_c)           kStatus_FTFx_Success
  #define FTFx_CACHE_ClearCachePrefetchSpeculation(_c, _pre)

  #if defined(TEST_LPC55)
    // the port's board code, which the test never calls, shares the file
    #define BUILD_NO_TINYUSB
static struct {
  uint32_t ICER[2], VTOR, CTRL;
} core_regs;
void board_timer_handler(void) {
}
    #define NVIC                            (&core_regs)
    #define SCB                             (&core_regs)
    #define SysTick                         (&core_regs)
    #define SysTick_CTRL_ENABLE_Msk         1u
    #define SysTick_Config(_t)
    #define USART_WriteBlocking(_u, _b, _n)
    #define CLOCK_EnableClock(_c)
    #define BOARD_BootClockFROHF96M()
    #define RTC_Init(_r)
    #define GPIO_PortInit(_g, _p)
    #define GPIO_PinWrite(_g, _p, _n, _v) ((void)(_v))
    #define NVIC_SystemReset()
    #define __set_MSP(_v)
    #define __set_PSP(_v)
    #define __NOP()
  #endif

#elif defined(TEST_MIMXRT10XX)
typedef int status_t;
typedef struct {
  uint32_t tag;
} flexspi_nor_config_t;
typedef struct {
  uint32_t word[8];
} ivt;
typedef struct {
  uint32_t word[4];
} BOOT_DATA_T;
const flexspi_nor_config_t flash_nor_config = {0};
static uint32_t            _fcfb_origin[1], _ivt_origin[1], _board_boot_length[1];
static struct {
  uint32_t SBMR2;
} src_regs;
  #define kStatus_Success                              0
  #define FSL_FEATURE_BOOT_ROM_HAS_ROMAPI              1
  #define FSL_ROM_FLEXSPINOR_API_HAS_FEATURE_ERASE_ALL 1
  #define FLASH_BASE                                   ((uintptr_t)flash)
  #define BOARD_FLASH_UF2_SIZE                         FLASH_SIZE
  #define SRC                                          (&src_regs)
  #define SRC_SBMR2_BMOD_MASK                          0
  #define SRC_SBMR2_BMOD_SHIFT                         0
  #define FLEXSPI_CFG_BLK_TAG                          0
  #define IVT_HEADER                                   0
  #define IVT_RSVD                                     0
  #define IMAGE_ENTRY_ADDRESS                          0
  #define DCD_ADDRESS                                  0
  #define BOOT_DATA_ADDRESS                            0
  #define CSF_ADDRESS                                  0
  #define PLUGIN_FLAG                                  0
  #define SCB_InvalidateDCache_by_Addr(_a, _n)
  #define ROM_FLEXSPI_NorFlash_Init(_i, _c)                kStatus_Success
  #define ROM_FLEXSPI_NorFlash_EraseAll(_i, _c)            kStatus_Success
  #define ROM_FLEXSPI_NorFlash_Erase(_i, _c, _a, _n)       flash_model_erase(FLASH_BASE + (_a), _n)
  #define ROM_FLEXSPI_NorFlash_ProgramPage(_i, _c, _a, _b) flash_model_program(FLASH_BASE + (_a), _b, 256)
#endif

#include FLASH_SOURCE
#undef uint32_t

static uint8_t payload[476]; // the largest UF2 payload

static void reset_flash(void) {
  memset(flash, 0x55, sizeof(flash));
  memset(expected, 0x55, sizeof(expected));
  memset(erase_count, 0, sizeof(erase_count));
  memset(programmed, 0, sizeof(programmed));
}

/** Write one payload whose bytes differ from the flash's and from the neighbouring payloads'. */
static void write_block(size_t offset, size_t len) {
  static uint8_t seed;
  seed++;
  for (size_t i = 0; i < len; i++) {
    payload[i] = (uint8_t)((i * 7 + seed) | 0x80);
  }
  memcpy(expected + offset, payload, len);
  assert(board_flash_write((uintptr_t)flash + offset, payload, len));
}

/** The flash holds every payload, and each page of the mask was erased and programmed exactly once. */
static void check_flash(unsigned page_mask) {
  board_flash_flush();
  assert(memcmp(flash, expected, sizeof(flash)) == 0);
  for (unsigned page = 0; page < PAGE_COUNT; page++) {
    const unsigned touched = (page_mask >> page) & 1;
    assert(erase_count[page] == touched);
    assert(programmed[page] == touched * TEST_PAGE_SIZE);
  }
}

int main(void) {
  // Page-contained blocks, the last one ending on the page boundary.
  reset_flash();
  for (size_t offset = 0; offset < 2 * TEST_PAGE_SIZE; offset += 256) {
    write_block(offset, 256);
  }
  check_flash(0x3);

  // One block across a boundary, by every split of the largest payload.
  for (size_t before = 1; before < sizeof(payload); before++) {
    reset_flash();
    write_block(2 * TEST_PAGE_SIZE - before, sizeof(payload));
    check_flash(0x6);
  }

  // Consecutive blocks, some of which cross.
  reset_flash();
  for (size_t offset = 16; offset + sizeof(payload) <= FLASH_SIZE; offset += sizeof(payload)) {
    write_block(offset, sizeof(payload));
  }
  check_flash(0xf);

  printf("PASS: page-cache flash writes, %s\n", FLASH_SOURCE);
  return 0;
}
