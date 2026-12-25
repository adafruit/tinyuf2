cmake_minimum_required(VERSION 3.20)
include(${CMAKE_CURRENT_LIST_DIR}/../family_support.cmake)

project(tinyuf2)

add_executable(tinyuf2
  boards.c
  main.c
  msc_test.c
  ${TOP}/src/ghostfat.c
  )
target_include_directories(tinyuf2 PUBLIC
  ${TOP}/src
  ${TOP}/lib/tinyusb/src
  ${TOP}/src/favicon
  .
  boards/${BOARD}
  )

set(GIT_VERSION 0.0.0-selftest)
set(GIT_SUBMODULE_VERSIONS "tinyusb (0.0.1-selftest)")

target_compile_definitions(tinyuf2 PUBLIC
  BOARD_UF2_FAMILY_ID=0x00000000
  UF2_VERSION_BASE="${GIT_VERSION}"
  UF2_VERSION="${GIT_VERSION} - ${GIT_SUBMODULE_VERSIONS}"
  COMPILE_DATE=\"Mar\ 11\ 2020\"
  COMPILE_TIME=\"17:35:07\"
  )

include(boards/${BOARD}/board.cmake)
update_board(tinyuf2)

if(NOT DEFINED CFG_UF2_FLASH_SIZE)
  set(CFG_UF2_FLASH_SIZE 0x00400000)
endif ()

target_compile_definitions(tinyuf2 PUBLIC
  CFG_UF2_FLASH_SIZE=${CFG_UF2_FLASH_SIZE}
  )

add_custom_target(mk-knowngood
  DEPENDS tinyuf2
  COMMAND ${CMAKE_COMMAND} -E copy $<TARGET_FILE_DIR:tinyuf2>/ghostfat.img ${CMAKE_BINARY_DIR}/knowngood.img
  COMMAND gzip ${CMAKE_BINARY_DIR}/knowngood.img
  COMMAND gzip --force --best ${CMAKE_BINARY_DIR}/knowngood.img.gz
  COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_BINARY_DIR}/knowngood.img.gz.gz ${CMAKE_CURRENT_LIST_DIR}/boards/${BOARD}/knowngood.img.gz.gz
  )

# native self-test: the generated image must match the board's known-good one, which it never rewrites.
# Known-good images are stored double-compressed: huge's is 1.5 GiB raw, 85 MiB gzipped once, 10 MiB twice.
add_executable(ch32v4x7_flash_test ch32v4x7_flash_test.c)
target_include_directories(ch32v4x7_flash_test PRIVATE ${TOP}/src)

# flash_cache_test.c declares what each port's source needs from its SDK, so the SDK headers can be empty
foreach(header boards.h esp_log.h esp_system.h esp_partition.h esp_ota_ops.h tusb.h clock_config.h
    fsl_device_registers.h fsl_romapi.h fsl_flash.h
    fsl_rtc.h fsl_iap.h fsl_iap_ffr.h fsl_gpio.h fsl_usart.h fsl_power.h fsl_iocon.h)
  file(WRITE ${CMAKE_BINARY_DIR}/empty_sdk/${header} "")
endforeach()

macro(add_flash_cache_test port page_size source)
  set(target flash_cache_test_${port})
  string(TOUPPER ${port} port_upper)
  add_executable(${target} flash_cache_test.c)
  target_include_directories(${target} PRIVATE ${CMAKE_BINARY_DIR}/empty_sdk ${TOP}/src)
  target_compile_definitions(${target} PRIVATE
    TEST_${port_upper} TEST_PAGE_SIZE=${page_size}u FLASH_SOURCE="../${port}/${source}")
  list(APPEND FLASH_CACHE_TESTS COMMAND ${target})
endmacro()

add_flash_cache_test(espressif 65536 boards/board_flash.c)
add_flash_cache_test(kinetis_k32l2 1024 board_flash.c)
add_flash_cache_test(lpc55 512 boards.c)
add_flash_cache_test(mimxrt10xx 4096 board_flash.c)

add_custom_target(selftest
  DEPENDS tinyuf2 ch32v4x7_flash_test
  COMMAND $<TARGET_FILE:ch32v4x7_flash_test>
  ${FLASH_CACHE_TESTS}
  COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_LIST_DIR}/boards/${BOARD}/knowngood.img.gz.gz knowngood.img.gz.gz
  COMMAND gzip -df knowngood.img.gz.gz
  COMMAND gzip -df knowngood.img.gz
  COMMAND $<TARGET_FILE:tinyuf2>
  WORKING_DIRECTORY ${CMAKE_BINARY_DIR}
  VERBATIM
  )
