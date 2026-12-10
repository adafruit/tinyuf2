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

#include "ch32v20x.h"
#include "board_api.h"

#ifndef BUILD_NO_TINYUSB
#include "tusb.h"
#endif

#define CH32_UUID    ((volatile uint32_t *) 0x1FFFF7E8UL)

#define FLASH_SECTOR_SIZE 4096
#define FLASH_ADDR_PHY_BASE  0x08000000UL

#ifndef LED_MODE
#define LED_MODE GPIO_Mode_Out_OD
#endif

void SW_Handler(void) __attribute__((interrupt, used));

#if BOARD_FLASH_SECTOR_ERASE
// One bit per 4 KB sector, covering the family's maximum 480 KB flash.
static uint8_t erased_sectors[16];
#endif

//--------------------------------------------------------------------+
// MACRO TYPEDEF CONSTANT ENUM DECLARATION
//--------------------------------------------------------------------+

// convert to zero-based address
#define ADDR_BASE0(_addr) ((_addr) & ~FLASH_ADDR_PHY_BASE)

// convert to absolute address
#define ADDR_ABS(_addr) ((_addr) | FLASH_ADDR_PHY_BASE)

uint32_t SysTick_Config(uint32_t ticks) {
  NVIC_EnableIRQ(SysTicK_IRQn);
  SysTick->CTLR = 0;
  SysTick->SR = 0;
  SysTick->CNT = 0;
  SysTick->CMP = ticks - 1;
  SysTick->CTLR = 0xF;
  return 0;
}

void board_init(void) {
  __disable_irq();

#if BOARD_FLASH_ENHANCED
  // The G6 has 32 KB of fast flash plus 192 KB accessed in enhanced mode.
  // Enable it before inspecting or entering an application beyond 32 KB.
  FLASH_Unlock_Fast();
  FLASH_Enhance_Mode(ENABLE);
  FLASH_Lock_Fast();
#endif

  // double tap use backup register: enable PWR and BKP clock, and BKP write enable
  RCC_APB1PeriphClockCmd(RCC_APB1Periph_BKP | RCC_APB1Periph_PWR, ENABLE);
  PWR->CTLR |= PWR_CTLR_DBP;

  RCC_APB2PeriphClockCmd(RCC_APB2Periph_GPIOA, ENABLE);

#if BOARD_DISABLE_SWJ
  RCC_APB2PeriphClockCmd(RCC_APB2Periph_AFIO, ENABLE);
  GPIO_PinRemapConfig(GPIO_Remap_SWJ_Disable, ENABLE);
#endif

  GPIO_InitTypeDef GPIO_InitStructure = {
      .GPIO_Pin = LED_PIN,
      .GPIO_Mode = LED_MODE,
      .GPIO_Speed = GPIO_Speed_50MHz,
  };
  GPIO_Init(LED_PORT, &GPIO_InitStructure);

  #if CFG_TUSB_DEBUG || TUF2_LOG
  RCC_APB2PeriphClockCmd(RCC_APB2Periph_USART1, ENABLE);
  GPIO_InitTypeDef usart_init = {
      .GPIO_Pin = GPIO_Pin_9,
      .GPIO_Speed = GPIO_Speed_50MHz,
      .GPIO_Mode = GPIO_Mode_AF_PP,
  };
  GPIO_Init(GPIOA, &usart_init);

  USART_InitTypeDef usart = {
      .USART_BaudRate = 115200,
      .USART_WordLength = USART_WordLength_8b,
      .USART_StopBits = USART_StopBits_1,
      .USART_Parity = USART_Parity_No,
      .USART_Mode = USART_Mode_Tx,
      .USART_HardwareFlowControl = USART_HardwareFlowControl_None,
  };
  USART_Init(USART1, &usart);
  USART_Cmd(USART1, ENABLE);
  #endif

  __enable_irq();
}

void board_teardown(void) {
  __disable_irq();
  board_timer_stop();
  for (unsigned i = 0; i < 8; i++) {
    NVIC->IRER[i] = 0xffffffff;
    NVIC->IPRR[i] = 0xffffffff;
  }
}

void board_dfu_init(void) {
  __disable_irq();

  uint8_t usb_div;
  switch (SystemCoreClock) {
    case 48000000: usb_div = RCC_USBCLKSource_PLLCLK_Div1; break;
    case 96000000: usb_div = RCC_USBCLKSource_PLLCLK_Div2; break;
    case 144000000: usb_div = RCC_USBCLKSource_PLLCLK_Div3; break;
    default: TU_ASSERT(0,); break;
  }
  RCC_USBCLKConfig(usb_div);

#if CFG_TUD_WCH_USBIP_USBFS
  RCC_AHBPeriphClockCmd(RCC_AHBPeriph_OTG_FS, ENABLE); // USB FS
#endif

#if CFG_TUD_WCH_USBIP_FSDEV
  RCC_APB1PeriphClockCmd(RCC_APB1Periph_USB, ENABLE);  // FSDEV
#endif

  __enable_irq();
}

void board_reset(void) {
  NVIC_SystemReset();
}

void board_dfu_complete(void) {
  TINYUF2_DBL_TAP_REG = DBL_TAP_MAGIC_QUICK_BOOT;
  NVIC_SystemReset();
}

bool board_app_valid(void) {
  uint32_t app_start_contents = *((volatile uint32_t const*) ADDR_ABS(BOARD_FLASH_APP_START));
  TUF2_LOG1_HEX(app_start_contents);
  // for ch32 after erased the flash value is 0xe339e339 (mentioned in RM) instead of 0xffffffff
  // Accept the RISC-V JAL or compressed jump used by the reset vector.
  return (app_start_contents & 0x7f) == 0x6f || (app_start_contents & 0xe003) == 0xa001;
}

// Jump to application code
void board_app_jump(void) {
  // WCH startup enters user mode. The application's startup must run in
  // machine mode to initialize its CSRs, as in the CH32V4x7 port.
  NVIC_EnableIRQ(Software_IRQn);
  NVIC_SetPendingIRQ(Software_IRQn);
  __enable_irq();
  while (1) {}
}

void SW_Handler(void) {
  __disable_irq();
  NVIC_DisableIRQ(Software_IRQn);
  NVIC_ClearPendingIRQ(Software_IRQn);
  __asm volatile(".option push\n.option arch, +zifencei\nfence.i\n.option pop\n"
                 "la t0, __flash_boot_size\njr t0" ::: "t0", "memory");
  __builtin_unreachable();
}

uint8_t board_usb_get_serial(uint8_t serial_id[16]) {
  uint8_t const len = 12;
  uint32_t* serial_id32 = (uint32_t*) (uintptr_t) serial_id;

  serial_id32[0] = CH32_UUID[0];
  serial_id32[1] = CH32_UUID[1];
  serial_id32[2] = CH32_UUID[2];

  return len;
}

//--------------------------------------------------------------------+
// LED pattern
//--------------------------------------------------------------------+
void board_led_write(uint32_t state) {
  GPIO_WriteBit(LED_PORT, LED_PIN, state ? LED_STATE_ON : (1-LED_STATE_ON));
}

void board_rgb_write(uint8_t const rgb[]) {
  (void) rgb;
}

//--------------------------------------------------------------------+
// Timer
//--------------------------------------------------------------------+
void board_timer_start(uint32_t ms) {
  SysTick_Config( (SystemCoreClock/1000) * ms );
}

void board_timer_stop(void) {
  SysTick->CTLR = 0;
}

__attribute__((interrupt)) __attribute__((used))
void SysTick_Handler(void) {
  SysTick->SR = 0;
  board_timer_handler();
}

int board_uart_write(void const* buf, int len) {
#if CFG_TUSB_DEBUG || TUF2_LOG
  const char *bufc = (const char *) buf;
  for (int i = 0; i < len; i++) {
    USART_SendData(USART1, *bufc++);
    while (USART_GetFlagStatus(USART1, USART_FLAG_TXE) == RESET);
  }
  return len;
#else
  (void) buf;
  (void) len;
  return 0;
#endif
}

//--------------------------------------------------------------------+
// Flash
//--------------------------------------------------------------------+
void board_flash_init(void) {
#if BOARD_FLASH_SECTOR_ERASE
  memset(erased_sectors, 0, sizeof(erased_sectors));
#endif
}

uint32_t board_flash_size(void) {
  return BOARD_FLASH_SIZE;
}

void board_flash_read(uint32_t addr, void* buffer, uint32_t len) {
  memcpy(buffer, (void*) addr, len);
}

void board_flash_flush(void) {
  // nothing to do
}

bool board_flash_write(uint32_t addr, void const* data, uint32_t len) {
  const uint32_t offset = ADDR_BASE0(addr);
  if (len != 256 || (offset & 255) != 0 || offset < BOARD_FLASH_APP_START ||
      offset >= BOARD_FLASH_SIZE || len > BOARD_FLASH_SIZE - offset) {
    return false;
  }

  addr = ADDR_ABS(addr);
#if BOARD_FLASH_SECTOR_ERASE
  const uint32_t sector = offset / FLASH_SECTOR_SIZE;
  const uint8_t mask = 1u << (sector % 8);
  if (sector >= sizeof(erased_sectors) * 8 ||
      sector * FLASH_SECTOR_SIZE < BOARD_FLASH_APP_START) {
    return false;
  }
#endif

  // Follow WCH's flash example: keep USB and timer interrupt handlers out of
  // the fast-page erase/program sequence.
  uint32_t irq_state;
  __asm volatile("csrr %0, 0x800" : "=r"(irq_state));
  __disable_irq();
  FLASH_Unlock_Fast();
#if BOARD_FLASH_ENHANCED
  // RM section 32.3 requires leaving enhanced reads before any erase/program.
  FLASH_Enhance_Mode(DISABLE);
#endif
  FLASH_ClearFlag(FLASH_FLAG_EOP | FLASH_FLAG_WRPRTERR);
  bool success = true;
#if BOARD_FLASH_SECTOR_ERASE
  // Fast 256-byte erases did not clear programmed data on the G6 prototype.
  // Erase each sector once so later UF2 blocks preserve earlier page writes.
  if (!(erased_sectors[sector / 8] & mask)) {
    success = FLASH_ErasePage(ADDR_ABS(sector * FLASH_SECTOR_SIZE)) == FLASH_COMPLETE;
    if (success) {
      erased_sectors[sector / 8] |= mask;
    }
  }
#else
  FLASH_ErasePage_Fast(addr);
  success = !(FLASH->STATR & FLASH_FLAG_WRPRTERR);
#endif
  if (success) {
    FLASH_ClearFlag(FLASH_FLAG_EOP | FLASH_FLAG_WRPRTERR);
    FLASH_ProgramPage_Fast(addr, (uint32_t*) (uintptr_t) data);
    success = !(FLASH->STATR & FLASH_FLAG_WRPRTERR);
  }

#if BOARD_FLASH_ENHANCED
  FLASH_Enhance_Mode(ENABLE);
#endif
  FLASH_Lock_Fast();
  FLASH_Lock();
  __asm volatile("csrw 0x800, %0" :: "r"(irq_state) : "memory");

  // verify contents
  if (!success || memcmp((void*) addr, data, len) != 0) {
    TUF2_LOG1("Failed to write\r\n");
    return false;
  }

  return true;
}

void board_flash_erase_app(void) {
  // TODO implement later
}

bool board_flash_protect_bootloader(bool protect) {
  // TODO implement later
  (void) protect;
  return false;
}

#ifdef TINYUF2_SELF_UPDATE
void board_self_update(const uint8_t * bootloader_bin, uint32_t bootloader_len) {
  (void) bootloader_bin;
  (void) bootloader_len;
}
#endif

//--------------------------------------------------------------------+
// USB Interrupt Handler
//--------------------------------------------------------------------+

#ifndef BUILD_NO_TINYUSB
// USBFS
__attribute__((interrupt)) __attribute__((used))
void USBFS_IRQHandler(void) {
  #if CFG_TUD_WCH_USBIP_USBFS
  tud_int_handler(0);
  #endif
}

__attribute__((interrupt)) __attribute__((used))
void USBFSWakeUp_IRQHandler(void) {
  #if CFG_TUD_WCH_USBIP_USBFS
  tud_int_handler(0);
  #endif
}

// USBD (fsdev)
__attribute__((interrupt)) __attribute__((used))
void USB_LP_CAN1_RX0_IRQHandler(void) {
  #if CFG_TUD_WCH_USBIP_FSDEV
  tud_int_handler(0);
  #endif
}

__attribute__((interrupt)) __attribute__((used))
void USB_HP_CAN1_TX_IRQHandler(void) {
  #if CFG_TUD_WCH_USBIP_FSDEV
  tud_int_handler(0);
  #endif
}

__attribute__((interrupt)) __attribute__((used))
void USBWakeUp_IRQHandler(void) {
  #if CFG_TUD_WCH_USBIP_FSDEV
  tud_int_handler(0);
  #endif
}
#endif
