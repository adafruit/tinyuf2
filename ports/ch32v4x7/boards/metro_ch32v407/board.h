// SPDX-License-Identifier: MIT
#pragma once
// D13 is PA15. PB12 selects the external flash.
#define LED_PORT            GPIOA
#define LED_PIN             GPIO_Pin_15
#define LED_STATE_ON        1
#define LED_CLOCK           RCC_PB2Periph_GPIOA
#define NEOPIXEL_PORT       GPIOC
#define NEOPIXEL_PIN        GPIO_Pin_14
#define NEOPIXEL_CLOCK      RCC_PB2Periph_GPIOC
#define NEOPIXEL_BRIGHTNESS 16
#define USB_VID             0x239a
#define USB_PID             0x017d
#define USB_MANUFACTURER    "Adafruit"
#define USB_PRODUCT         "Metro CH32V407 TinyUF2"
#define UF2_PRODUCT_NAME    USB_MANUFACTURER " " USB_PRODUCT
#define UF2_BOARD_ID        "Metro-CH32V407-RevC"
#define UF2_VOLUME_LABEL    "METRO407"
#define UF2_INDEX_URL       "https://www.adafruit.com"
