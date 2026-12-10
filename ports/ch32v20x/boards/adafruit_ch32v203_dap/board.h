// SPDX-FileCopyrightText: Copyright (c) 2026 Adafruit Industries
// SPDX-License-Identifier: MIT
#ifndef BOARD_H_
#define BOARD_H_

// The yellow TX LED uses a pin otherwise reserved for the MCU debug port.
#define LED_PORT GPIOA
#define LED_PIN GPIO_Pin_13
#define LED_STATE_ON 1
#define LED_MODE GPIO_Mode_Out_PP
#define BOARD_DISABLE_SWJ 1
#define TINYUF2_LED 1
#define BOARD_FLASH_SECTOR_ERASE 1

#define NEOPIXEL_PORT GPIOB
#define NEOPIXEL_PIN GPIO_Pin_1
#define NEOPIXEL_CLOCK RCC_APB2Periph_GPIOB
#define NEOPIXEL_BRIGHTNESS 16

// Prototype IDs, shared with the existing CH32 development-board target.
// Allocate a production USB PID before distributing this board commercially.
#define USB_VID 0xcafe
#define USB_PID 0xbabe
#define USB_MANUFACTURER "Adafruit"
#define USB_PRODUCT "CH32V203 DAP UART"
#define UF2_PRODUCT_NAME USB_MANUFACTURER " " USB_PRODUCT
#define UF2_BOARD_ID "CH32V203G6-Adafruit-DAP-UART-v1"
#define UF2_VOLUME_LABEL "DAPBOOT"
#define UF2_INDEX_URL "https://www.adafruit.com"

#endif
