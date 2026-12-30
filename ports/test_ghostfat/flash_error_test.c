// SPDX-License-Identifier: MIT
// What board_flash_write() of the port in FLASH_SOURCE reports, against a flash model with injected failures.
// CMakeLists.txt defines TEST_<port> and supplies empty headers for the SDK ones the port includes.
#ifdef NDEBUG
  #undef NDEBUG
#endif
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>

// The ports hold addresses in 32 bits, so the flash and the payload are mapped below 4 GB
#define FLASH_START 0x08000000u
#define FLASH_SIZE  0x40000u
#define APP_START   (FLASH_START + 0x10000u)
#define FLASH_PTR   ((uint8_t *)(uintptr_t)FLASH_START)
#define PAYLOAD     ((uint8_t *)0x20000000u)

static bool     fail_erase;    // the erase reports an error, the flash keeps its content
static bool     fail_program;  // the program reports an error and writes nothing
static bool     drop_program;  // the program writes nothing but reports success
static unsigned program_count; // programs the model accepted

static uint32_t writable_start = APP_START; // lowest address the port may erase or program
static uint32_t bad_addr;                   // a program at this address reports an error and writes nothing,
static unsigned bad_count;                  // this many times

static inline int model_read(uint32_t addr, void *buffer, uint32_t len) {
  memcpy(buffer, (const void *)(uintptr_t)addr, len);
  return 0;
}

static int model_erase(uint32_t addr, uint32_t len) {
  assert(addr >= writable_start && addr + len <= FLASH_START + FLASH_SIZE);
  if (fail_erase) {
    return 1;
  }
  memset((void *)(uintptr_t)addr, 0xff, len);
  return 0;
}

/** `once`: programming a location that is not erased is skipped and reported as an error. */
static int model_program(uint32_t addr, const void *data, uint32_t len, bool once) {
  uint8_t *dst = (uint8_t *)(uintptr_t)addr;
  assert(addr >= writable_start && addr + len <= FLASH_START + FLASH_SIZE);
  for (uint32_t i = 0; once && i < len; i++) {
    if (dst[i] != 0xff) {
      return 1;
    }
  }
  if (fail_program || drop_program) {
    return fail_program;
  }
  if (addr == bad_addr && bad_count != 0) {
    bad_count--;
    return 1;
  }
  for (uint32_t i = 0; i < len; i++) {
    dst[i] &= ((const uint8_t *)data)[i];
  }
  program_count++;
  return 0;
}

// Supply only what the port's source takes from boards.h and its SDK.
#define TUF2_LOG              0
#define BOARD_FLASH_SIZE      FLASH_SIZE
#define BOARD_FLASH_APP_START APP_START

#define __disable_irq()
#define __enable_irq()

#if defined(TEST_ESPRESSIF)
  #include <stdlib.h>
  #define CACHE_PAGE_SIZE 0x10000u
  #define ESP_OK          0
typedef struct {
  uint32_t size;
} esp_partition_t;
static const esp_partition_t ota0 = {FLASH_SIZE};
  #define esp_partition_find_first(...)         (&ota0)
  #define esp_partition_read(_p, _a, _b, _n)    model_read(_a, _b, _n)
  #define esp_partition_erase_range(_p, _a, _n) model_erase(_a, _n)
  #define esp_partition_write(_p, _a, _b, _n)   model_program(_a, _b, _n, false)

#elif defined(TEST_KINETIS_K32L2) || defined(TEST_LPC55)
typedef int status_t;
typedef int flash_config_t;
typedef int ftfx_cache_config_t;
  #define kStatus_Success        0
  #define kStatus_FTFx_Success   0
  #define kStatus_FLASH_EccError 1
  #define TU_LOG1(...)
  #define FLASH_Init(_c)                kStatus_Success
  #define FLASH_GetProperty(_c, _p, _v) ((void)(_v))
  #define FLASH_Read(_c, _a, _b, _n)    model_read(_a, _b, _n)
  #define FLASH_Erase(_c, _a, _n, _k)   model_erase(_a, _n)
  #define FLASH_Program(_c, _a, _b, _n) model_program(_a, _b, _n, false)
  #define FTFx_CACHE_Init(_c)           kStatus_FTFx_Success
  #define FTFx_CACHE_ClearCachePrefetchSpeculation(_c, _pre)

  #if defined(TEST_KINETIS_K32L2)
    #define CACHE_PAGE_SIZE 1024u
  #else
    #define CACHE_PAGE_SIZE 512u
    // the port's board code, which the test never calls, shares the file
    #define BUILD_NO_TINYUSB
static struct {
  uint32_t ICER[2], VTOR, CTRL;
} core_regs;
void board_timer_handler(void) {
}
    #define NVIC                    (&core_regs)
    #define SCB                     (&core_regs)
    #define SysTick                 (&core_regs)
    #define SysTick_CTRL_ENABLE_Msk 1u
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
  #define CACHE_PAGE_SIZE                              4096u
typedef int status_t;
  // The bootloader image the port installs starts with its flash config, here it is all of it
  #define IMAGE_SIZE                                   (3 * CACHE_PAGE_SIZE)
typedef struct {
  uint32_t tag;
  uint8_t  image[IMAGE_SIZE - 4];
} flexspi_nor_config_t;
typedef struct {
  uintptr_t word[8];
} ivt;
typedef struct {
  uintptr_t word[4];
} BOOT_DATA_T;
const flexspi_nor_config_t flash_nor_config = {.image = {[4096] = 0x11, [IMAGE_SIZE - 5] = 0x22}};
static uint32_t            _fcfb_origin[1024] __attribute__((aligned(4096)));
static uint32_t            _ivt_origin[1];
  // a linker symbol: its address is the value
  #define _board_boot_length                           (*(uint8_t *)IMAGE_SIZE)
static struct {
  uint32_t SBMR2;
} src_regs;
  #define kStatus_Success                              0
  #define FSL_FEATURE_BOOT_ROM_HAS_ROMAPI              1
  #define FSL_ROM_FLEXSPINOR_API_HAS_FEATURE_ERASE_ALL 1
  #define FLASH_BASE                                   FLASH_START
  #define BOARD_FLASH_UF2_SIZE                         FLASH_SIZE
  #define SRC                                          (&src_regs)
  #define SRC_SBMR2_BMOD_MASK                          0
  #define SRC_SBMR2_BMOD_SHIFT                         0
  #define FLEXSPI_CFG_BLK_TAG                          0 // the tag of the zeroed flash board_flash_init() reads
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
  #define ROM_FLEXSPI_NorFlash_Erase(_i, _c, _a, _n)       model_erase(FLASH_START + (_a), _n)
  #define ROM_FLEXSPI_NorFlash_ProgramPage(_i, _c, _a, _b) model_program(FLASH_START + (_a), _b, 256, false)

#elif defined(TEST_MAXIM)
  #define CACHE_PAGE_SIZE            BOARD_FLASH_PAGE_SIZE
  #define BOARD_FLASH_ADDR_ZERO      FLASH_START
  #define BOARD_FLASH_ADDR_LAST      (FLASH_START + FLASH_SIZE)
  #define BOARD_FLASH_PAGE_SIZE      0x4000u
  #define BOARD_FLASH_APP_START_PAGE 4u
  #define BOARD_FLASH_NUM_PAGES      16u
  #define MXC_FLASH_PAGE_MASK        (~(BOARD_FLASH_PAGE_SIZE - 1u))
  #define MXC_FLASH_PAGE_ADDR(_p)    (FLASH_START + (_p) * BOARD_FLASH_PAGE_SIZE)
  #define MAX_PERIPH_ID              14
  #define E_NO_ERROR                 0
  #define MXC_CRITICAL(_code) \
    { _code; }
  #define MXC_ICC_Disable(...)
  #define MXC_ICC_Enable(...)
  #define MXC_FLC_Read(_a, _b, _n)  model_read(_a, _b, _n)
  #define MXC_FLC_PageErase(_a)     model_erase(_a, BOARD_FLASH_PAGE_SIZE)
  #define MXC_FLC_Write(_a, _n, _b) model_program(_a, _b, _n, false)

#else
typedef int       HAL_StatusTypeDef;
static inline int model_status(int status) {
  return status;
}
typedef struct {
  uint32_t TypeErase, PageAddress, NbPages, Banks, Page, Sector, NbSectors;
} FLASH_EraseInitTypeDef;
typedef struct {
  uint32_t OptionType, Banks, WRPPage, WRPSector, WRPState;
} FLASH_OBProgramInitTypeDef;
  #define HAL_OK        0
  #define HAL_MAX_DELAY 0
  #define HAL_FLASH_Unlock()
  #define HAL_FLASH_Lock()
  #define HAL_FLASH_OB_Unlock()
  #define HAL_FLASH_OB_Lock()
  #define HAL_FLASH_OB_Launch()
  #define HAL_FLASHEx_OBGetConfig(_ob)    ((void)(_ob))
  #define HAL_FLASHEx_OBProgram(_ob)      ((void)(_ob), HAL_OK)
  #define FLASH_WaitForLastOperation(_ms) model_status(HAL_OK)
  #define OPTIONBYTE_WRP                  0
  #define OB_WRPSTATE_ENABLE              1
  #define OB_WRPSTATE_DISABLE             0
  #define FLASH_BANK_1                    1

  #if defined(TEST_STM32F3)
    #define BOARD_PAGE_SIZE               2048u
    #define BOOTLOADER_PAGE_MASK          0xffffffffu
    #define FLASH_TYPEERASE_PAGES         0
    #define FLASH_TYPEPROGRAM_WORD        4
    #define board_reset_by_option_bytes() false
  #elif defined(TEST_STM32F4)
    #define FLASH_VOLTAGE_RANGE_3  0
    #define FLASH_TYPEPROGRAM_WORD 4
    #define FLASH_Erase_Sector(_s, _v)                                                                       \
      ((void)((_s) == 4 ? model_erase(APP_START, 0x10000u) : model_erase(FLASH_START + 0x20000u, 0x20000u)))
  #elif defined(TEST_STM32L4)
    #define BOARD_PAGE_SIZE              4096u
    #define TYPEERASE_PAGES              0
    #define FLASH_TYPEPROGRAM_DOUBLEWORD 8
  #elif defined(TEST_STM32H5)
    #define FLASH_SECTOR_SIZE          0x2000u
    #define FLASH_BANK_SIZE            (FLASH_SIZE / 2)
static struct {
  uint32_t OPTSR_CUR;
} flash_regs;
    #define FLASH                      (&flash_regs)
    #define READ_BIT(_reg, _bit)       ((_reg) & (_bit))
    #define FLASH_BANK_2               2
    #define FLASH_BANK_BOTH            3
    #define FLASH_OPTSR_SWAP_BANK      1
    #define FLASH_TYPEERASE_SECTORS    0
    #define FLASH_TYPEPROGRAM_QUADWORD 16
  #endif

  // The F3 and L4 skip a location that is not erased (RM0316 4.2.3, RM0432 3.3.7)
  #if defined(TEST_STM32F3) || defined(TEST_STM32L4)
    #define PROGRAM_ONCE true
  #else
    #define PROGRAM_ONCE false
  #endif

  #if defined(TEST_STM32H5)
    #define HAL_FLASH_Program(_type, _addr, _src)                                \
      model_program(_addr, (const void *)(uintptr_t)(_src), _type, PROGRAM_ONCE)
  #else
    #define HAL_FLASH_Program(_type, _addr, _data) model_program(_addr, &(uint64_t){_data}, _type, PROGRAM_ONCE)
  #endif

static inline int HAL_FLASHEx_Erase(FLASH_EraseInitTypeDef *erase, uint32_t *error) {
  #if defined(TEST_STM32F3)
  const uint32_t addr = erase->PageAddress, size = BOARD_PAGE_SIZE;
  #elif defined(TEST_STM32L4)
  const uint32_t addr = FLASH_START + erase->Page * BOARD_PAGE_SIZE, size = BOARD_PAGE_SIZE;
  #elif defined(TEST_STM32H5)
  const uint32_t size = FLASH_SECTOR_SIZE;
  const uint32_t addr = FLASH_START + (erase->Banks - 1) * FLASH_BANK_SIZE + erase->Sector * size;
  #else
  const uint32_t addr = erase->Sector, size = 0;
  #endif
  const int result = model_erase(addr, size);
  *error           = result ? addr : 0xffffffffu;
  return result;
}
#endif

#if defined(TEST_MIMXRT10XX)
  // its constant initializers cast pointers to uint32_t, which only compiles at the host's pointer width
  #define uint32_t uintptr_t
#endif
#include FLASH_SOURCE
#undef uint32_t

static void reset_flash(uint8_t fill) {
  fail_erase = fail_program = drop_program = false;
  board_flash_flush();
#if !defined(CACHE_PAGE_SIZE)
  memset(erased_sectors, 0, sizeof(erased_sectors));
#endif
  memset(FLASH_PTR, 0, FLASH_SIZE);
  board_flash_init();
  memset(FLASH_PTR, fill, FLASH_SIZE);
  memset(PAYLOAD, 0xa5, 256);
  program_count = 0;
}

/** Write one block and flush, as the core does after the last block. */
static bool write_block(uint32_t addr) {
  if (!board_flash_write(addr, PAYLOAD, 256)) {
    return false;
  }
  board_flash_flush();
  return !board_flash_ok || board_flash_ok();
}

#if defined(TEST_MIMXRT10XX)
/** Start on blank flash, where the port installs the bootloader and its second sector fails `failures` times. */
static bool install(unsigned failures) {
  reset_flash(0xff);
  writable_start = FLASH_START;
  bad_addr       = FLASH_START + CACHE_PAGE_SIZE;
  bad_count      = failures;
  board_flash_init();
  bad_count     = 0;
  program_count = 0;
  return memcmp(FLASH_PTR, &flash_nor_config, IMAGE_SIZE) == 0;
}
#endif

int main(void) {
  const int flags = MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE;
  assert(mmap(FLASH_PTR, FLASH_SIZE, PROT_READ | PROT_WRITE, flags, -1, 0) == FLASH_PTR);
  assert(mmap(PAYLOAD, 4096, PROT_READ | PROT_WRITE, flags, -1, 0) == PAYLOAD);

  // A block is accepted, also when the host writes it twice.
  reset_flash(0x55);
  assert(write_block(APP_START) && write_block(APP_START + 256) && write_block(APP_START));
  assert(memcmp(FLASH_PTR + 0x10000, PAYLOAD, 256) == 0 && memcmp(FLASH_PTR + 0x10100, PAYLOAD, 256) == 0);

  reset_flash(0x55);
  fail_erase = true;
  assert(!write_block(APP_START));

  reset_flash(0xff);
  fail_program = true;
  assert(!write_block(APP_START));

#if defined(CACHE_PAGE_SIZE)
  // The failure is met by a write to another page: the pending page is kept and written by the next flush.
  reset_flash(0x55);
  assert(board_flash_write(APP_START, PAYLOAD, 256));
  fail_program = true;
  assert(!board_flash_write(APP_START + CACHE_PAGE_SIZE, PAYLOAD, 256) && !board_flash_ok());
  fail_program = false;
  board_flash_flush();
  assert(board_flash_ok() && memcmp(FLASH_PTR + 0x10000, PAYLOAD, 256) == 0);

  #if defined(TEST_MIMXRT10XX)
  // The bootloader's install recovers from a passing failure.
  assert(install(1) && write_block(APP_START));

  // Without a complete bootloader no application is accepted, also after the flash recovers.
  assert(!install(UINT32_MAX));
  assert(!write_block(APP_START) && !write_block(APP_START + CACHE_PAGE_SIZE) && program_count == 0);
  #endif
#else
  reset_flash(0xff);
  drop_program = true;
  assert(!write_block(APP_START));

  // A block in the bootloader's flash is skipped without an error, up to the last one before the application.
  reset_flash(0x55);
  assert(write_block(FLASH_START) && write_block(APP_START - 256) && program_count == 0);

  // A block that crosses into the application or lies outside flash is an error, before anything is programmed.
  assert(!write_block(APP_START - 128) && !write_block(FLASH_START - 256) && !write_block(FLASH_START - 128));
  assert(!write_block(FLASH_START + FLASH_SIZE - 128) && !write_block(FLASH_START + FLASH_SIZE));
  assert(!write_block(0xffffff00u) && program_count == 0);
#endif

  printf("PASS: flash write errors, %s\n", FLASH_SOURCE);
  return 0;
}
