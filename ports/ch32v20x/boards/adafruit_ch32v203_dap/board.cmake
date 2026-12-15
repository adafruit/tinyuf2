set(MCU_VARIANT D6)
set(LD_FLASH_SIZE 224K)
set(LD_FLASH_BOOT_SIZE 16K)
set(LD_RAM_SIZE 10K)

function(update_board TARGET)
  target_compile_definitions(${TARGET} PUBLIC
    BOARD_CLOCK_HSI=1
    BOARD_FLASH_ENHANCED=1
    )
endfunction()
