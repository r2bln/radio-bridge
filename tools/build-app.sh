#!/usr/bin/env bash
# Сборка overlay-приложения Radio Bridge (.app) для прошивки F4HWN.
#
# Скрипт кладёт неглубокий клон репозитория прошивки в .build/firmware (тег
# FW_TAG), копирует туда radio_app/ как App/apps/radiobridge и собирает его
# build.sh. Результат — .build/RadioBridge.app; на рацию его ставит
# install_app.py из прошивки:
#   python3 .build/firmware/App/apps/install_app.py <порт> .build/RadioBridge.app
#
# Тулчейн — arm-none-eabi-gcc: из PATH, из $TOOLCHAIN_DIR/bin или из
# /opt/toolchain/bin (образ uvk1-uvk5v3 прошивки); нет его — архив качается в
# .build/toolchain (та же версия, что в Dockerfile прошивки).
#
#   tools/build-app.sh                       # собрать
#   FIRMWARE_DIR=дерево tools/build-app.sh   # своё дерево прошивки вместо клона
set -euo pipefail

cd "$(dirname "$0")/.."
BUILD=$PWD/.build
FW_TAG=${FW_TAG:-v8.0.0}
FW_REPO=${FW_REPO:-https://github.com/armel/uv-k1-k5v3-firmware-custom}
TC_VER=${TC_VER:-13.3.rel1}
TC_DIR=${TOOLCHAIN_DIR:-$BUILD/toolchain}

FW=${FIRMWARE_DIR:-$BUILD/firmware}
if [ ! -f "$FW/App/apps/pack_app.py" ]; then
    if [ -n "${FIRMWARE_DIR:-}" ]; then
        echo "в $FIRMWARE_DIR нет App/apps/pack_app.py — это дерево прошивки?" >&2
        exit 1
    fi
    echo "клонирую прошивку ($FW_TAG) в $FW"
    rm -rf "$FW"
    git clone --quiet --depth 1 --branch "$FW_TAG" "$FW_REPO" "$FW"
fi

find_tc() {
    command -v arm-none-eabi-gcc >/dev/null 2>&1 && return 0
    local d
    for d in "$TC_DIR"/bin "$TC_DIR"/*/bin /opt/toolchain/bin; do
        if [ -x "$d/arm-none-eabi-gcc" ]; then PATH="$d:$PATH"; return 0; fi
    done
    return 1
}

if ! find_tc; then
    case "$(uname -m)" in
        x86_64|amd64) host=x86_64 ;;
        aarch64|arm64) host=aarch64 ;;
        *) echo "не знаю тулчейн для $(uname -m)" >&2; exit 1 ;;
    esac
    tb="arm-gnu-toolchain-${TC_VER}-${host}-arm-none-eabi.tar.xz"
    echo "скачиваю тулчейн ARM GNU $TC_VER в $TC_DIR"
    mkdir -p "$TC_DIR"
    curl -fsSL --retry 3 -o "$TC_DIR/$tb" \
        "https://armkeil.blob.core.windows.net/developer/Files/downloads/gnu/${TC_VER}/binrel/${tb}"
    tar -C "$TC_DIR" -xf "$TC_DIR/$tb"
    rm "$TC_DIR/$tb"
    find_tc
fi

APP=$FW/App/apps/radiobridge
rm -rf "$APP"
mkdir -p "$APP"
cp radio_app/radiobridge_app.c radio_app/app.ld radio_app/build.sh "$APP/"
(cd "$APP" && bash build.sh)

mkdir -p "$BUILD"
cp "$APP/RadioBridge.app" "$BUILD/RadioBridge.app"
echo "готово: .build/RadioBridge.app ($(wc -c < "$BUILD/RadioBridge.app") B)"
