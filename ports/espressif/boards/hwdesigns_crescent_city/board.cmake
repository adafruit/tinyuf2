# Apply board specific content here
set(IDF_TARGET "esp32s3")

# OLED drawing (board_init_extension) — uses the in-tree components/ssd1306 SPI driver
set(BOARD_SOURCES "${BOARD}/board.c")
