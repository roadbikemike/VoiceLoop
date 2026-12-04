#!/bin/sh
# Build the speaker firmware: xiaozhi-esp32 (pinned) for the ESP32-S3-Korvo-2 V3.0 (V3.1 too: same GPIO48 amp
# line), English, "Jarvis" wake word, device-side echo cancellation, config from this Mac (CONFIG_OTA_URL).
# Needs ESP-IDF release/v6.1 in ~/esp/esp-idf (or $IDF_PATH). Then: firmware/flash.sh
set -e
cd "$(dirname "$0")"
TAG=v2.6.0
[ -d xiaozhi-esp32 ] || git clone -q -b "$TAG" --depth 1 https://github.com/78/xiaozhi-esp32.git
# VoiceLoop patches (applied once; skipped when already in the checkout)
for p in patches/*.patch; do
  git -C xiaozhi-esp32 apply --reverse --check "../$p" 2>/dev/null || git -C xiaozhi-esp32 apply "../$p"
done
if [ ! -f local.env ]; then
  echo "Create firmware/local.env (git-ignored) with the address the speaker reaches this Mac at:"
  echo '  OTA_URL=http://<this Mac IP>:8765/xiaozhi/ota/'
  exit 1
fi
. ./local.env
case "$OTA_URL" in http://*:8765/xiaozhi/ota/) ;; *) echo "OTA_URL looks wrong: $OTA_URL"; exit 1 ;; esac
. "${IDF_PATH:-$HOME/esp/esp-idf}/export.sh" >/dev/null
BOARD_DIR=xiaozhi-esp32/main/boards/espressif/esp32-s3-korvo-2-v3.0
python3 - "$BOARD_DIR" "$OTA_URL" <<'PY'
import json, sys
board_dir, url = sys.argv[1:]
cfg = json.load(open(f"{board_dir}/config.json"))
extra = [l.strip() for l in open("voiceloop.defaults") if l.strip().startswith("CONFIG_")]
for b in cfg["builds"]:
    b["sdkconfig_append"] = b.get("sdkconfig_append", []) + extra + [f'CONFIG_OTA_URL="{url}"']
json.dump(cfg, open(f"{board_dir}/voiceloop.json", "w"), indent=2)
PY
cd xiaozhi-esp32
python scripts/build.py espressif/esp32-s3-korvo-2-v3.0 -c voiceloop.json --language en-US --wake-word wn9_jarvis_tts
echo "Built. Check: grep -E 'OTA_URL|DEVICE_AEC|JARVIS|SEND_WAKE' firmware/xiaozhi-esp32/build/sdkconfig"
