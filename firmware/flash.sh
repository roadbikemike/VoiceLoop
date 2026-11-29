#!/bin/sh
# Flash the built firmware over the Korvo-2's USB-to-UART port and show its log (Ctrl+] quits the log).
# First time on a board: ERASE=1 firmware/flash.sh  -- wipes saved settings, including a server address saved by
# earlier firmware (a saved "ota_url" or websocket address overrides the one built in). Wi-Fi is set up again after.
# Power the board from its USB power port too: loud playback draws ~0.9 A, more than the Mac's port alone.
set -e
cd "$(dirname "$0")/xiaozhi-esp32"
. "${IDF_PATH:-$HOME/esp/esp-idf}/export.sh" >/dev/null
PORT=${PORT:-$(ls /dev/cu.usbserial-* /dev/cu.SLAB_USBtoUART* /dev/cu.wchusbserial* /dev/cu.usbmodem* 2>/dev/null | head -1)}
[ -n "$PORT" ] || { echo "No board found on USB. Plug the Korvo-2's UART port into this Mac."; exit 1; }
echo "Flashing via $PORT"
[ "${ERASE:-0}" = 1 ] && idf.py -p "$PORT" erase-flash
idf.py -p "$PORT" flash monitor
