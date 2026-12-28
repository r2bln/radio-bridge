#!/usr/bin/env bash
# Сборка overlay-приложения Radio Bridge (.app). Рассчитан на запуск из
# каталога приложения в дереве прошивки (App/apps/radiobridge) — так делает
# tools/build-app.sh из репозитория radio-bridge. Нужны arm-none-eabi-gcc
# (в PATH или в /opt/toolchain/bin, как в образе uvk1-uvk5v3) и python3.
#
# По образцу build.sh приложений прошивки F4HWN (Apache-2.0).
#
# Переменные сборки: RB_NO_WATCHDOG=1 — без сторожевого таймера; RB_WDT_TEST=1 —
# проверочная сборка (таймер пускается на 5-й секунде и не кормится с 20-й, версия 1.2t).
set -euo pipefail

APP="$(basename "$PWD")"            # в дереве прошивки каталог называется radiobridge
APP_NAME="Radio Bridge"             # имя в заголовке .app (до 16 символов)
APP_VER="1.2"
[ -n "${RB_WDT_TEST:-}" ] && APP_VER="1.2t"
APP_API_MIN=3                       # serial_*, af_capture_*, cycles_48mhz, tx_prepare, blit_page
APP_VMA=${APP_VMA:-0x20000280}      # оверлей в RAM (Core/py32f071xb.ld)
OUT="${APP_NAME// /}"               # RadioBridge.app

CC=/opt/toolchain/bin/arm-none-eabi-gcc
OBJCOPY=/opt/toolchain/bin/arm-none-eabi-objcopy
command -v arm-none-eabi-gcc >/dev/null 2>&1 && { CC=arm-none-eabi-gcc; OBJCOPY=arm-none-eabi-objcopy; }

CFLAGS="-mcpu=cortex-m0plus -mthumb -Os -std=gnu11 -ffreestanding -fno-builtin -fno-common \
  -fomit-frame-pointer -ffunction-sections -fdata-sections -Wall -Wextra \
  -fno-jump-tables -fno-move-loop-invariants \
  ${RB_NO_WATCHDOG:+-DRB_NO_WATCHDOG} ${RB_WDT_TEST:+-DRB_WDT_TEST}"
LDFLAGS="-nostdlib -nostartfiles -T app.ld -Wl,--defsym,APP_VMA=${APP_VMA} \
  -Wl,--gc-sections -Wl,-Map=${APP}.map -Wl,--build-id=none -Wl,--no-warn-rwx-segments"

rm -f ./*.app ./*.elf ./*.bin        # без устаревших артефактов

"$CC" $CFLAGS $LDFLAGS "${APP}_app.c" -lgcc -o "${APP}.elf"
"$OBJCOPY" -O binary "${APP}.elf" "${APP}.bin"
python3 ../pack_app.py "${APP}.bin" "${OUT}.app" \
  --name "$APP_NAME" --ver "$APP_VER" --api-min "$APP_API_MIN" --vma "${APP_VMA}" \
  --shortcut none --require serial --exit-main >/dev/null

BYTES=$(wc -c < "${APP}.bin")
if [ "$BYTES" -gt 4096 ]; then
  printf '\r  🚨 %-13s OVERFLOWS 4 KiB (%d B)     \n' "$APP_NAME" "$BYTES"; exit 1
fi
if [ -f ../app_report.sh ]; then
  . ../app_report.sh
  app_report "$APP_NAME" "${OUT}.app"
else
  printf '  ✅ %-13s %6d B  (%3d%% of   4 KB)  ->  %s\n' "$APP_NAME" "$BYTES" "$((BYTES * 100 / 4096))" "${OUT}.app"
fi
