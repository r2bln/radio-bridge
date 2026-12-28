"""Запуск приложения Radio Bridge на рации с компьютера.

Пока приложение не запущено, по USB работает резидентный протокол K5Viewer
(прошивка F4HWN): экран рации уходит в компьютер кадрами, кнопки нажимаются
командами. Меню приложений открывается клавишами F и 7, приложение выбирается
цифрой (его номер в списке) и запускается MENU. Перед MENU экран сверяется с
именем приложения: запустить чужое легко. Тем же способом с главного экрана
набирается частота VFO (enter_frequency) — приложение умеет только читать её.
Когда Radio Bridge уже работает, резидент молчит: кнопки доходят только до
приложения, а не до прошивки. Выйти из приложения просит команда EXIT (uvk1.py).
"""
from __future__ import annotations

import logging
import time

import numpy as np

log = logging.getLogger(__name__)

K_MENU, K_EXIT, K_F, K_7 = 0x0A, 0x0D, 0x0F, 0x07
KEY_SHORT = b"\xaa\x55\x03"          # короткое нажатие кнопки
KEEPALIVE = b"\x55\xaa\x00\x00"      # «зритель на связи»: без этого кадров нет
FRAME_DIFF = 0x02
MARKER = 0xF0

# Малый шрифт прошивки (gFontSmall): 6 колонок по 7 точек, младший бит — верхняя.
GLYPHS = {
    "B": (0x7F, 0x49, 0x49, 0x49, 0x49, 0x36),
    "R": (0x7F, 0x09, 0x09, 0x19, 0x29, 0x46),
    "a": (0x20, 0x54, 0x54, 0x54, 0x78, 0x00),
    "d": (0x38, 0x44, 0x44, 0x44, 0x7F, 0x00),
    "e": (0x38, 0x54, 0x54, 0x54, 0x48, 0x00),
    "g": (0x58, 0x54, 0x54, 0x54, 0x3C, 0x00),
    "i": (0x00, 0x00, 0x7A, 0x00, 0x00, 0x00),
    "o": (0x38, 0x44, 0x44, 0x44, 0x38, 0x00),
    "r": (0x7C, 0x04, 0x04, 0x04, 0x08, 0x00),
}
NAME_X, PITCH = 27, 7                # где начинается имя и шаг букв в списке меню
ROW_LINES = ((16, 23), (24, 31), (32, 39), (40, 47), (48, 55))   # пять строк списка
MATCH = 0.93                         # доля совпавших точек имени
# сколько смотреть экран после каждого шага: меню рисуется не мгновенно,
# а первый запрос после открытия порта иногда теряется
T_OPEN, T_F, T_MENU, T_SELECT, T_EXIT, T_RUN = 1.2, 0.6, 2.0, 1.0, 0.5, 0.3
T_KEY, T_SETTLE = 0.25, 1.5          # ввод частоты: между цифрами и до закрытия строки ввода


def name_pattern(name: str = "Radio Bridge") -> np.ndarray:
    """Имя так, как его рисует меню: 7 строк × столько колонок, сколько нужно."""
    cols = []
    for ch in name:
        for b in GLYPHS.get(ch, (0,) * 6):
            cols.append([(b >> bit) & 1 for bit in range(7)])
        cols.append([0] * 7)         # пустая колонка между буквами
    return np.array(cols, dtype=bool).T


def find_app(screen: np.ndarray, name: str = "Radio Bridge"):
    """Ищет имя в списке меню: (номер строки 0..4, выделена ли) или None."""
    pat = name_pattern(name)
    best = None
    for i, (y0, y1) in enumerate(ROW_LINES):
        area = screen[y0:y1, NAME_X:NAME_X + pat.shape[1]]
        if area.shape != pat.shape:
            continue
        direct = float((area == pat).mean())
        inverse = float((area != pat).mean())     # выделенная строка рисуется инверсно
        if max(direct, inverse) >= MATCH and (best is None or max(direct, inverse) > best[2]):
            best = (i, inverse > direct, max(direct, inverse))
    return best[:2] if best else None


class Viewer:
    """Экран рации и её кнопки через K5Viewer. Тот же порт, что у Radio Bridge:
    работает только пока на рации не запущено overlay-приложение."""

    def __init__(self, ser):
        self.ser = ser
        self.screen = np.zeros((64, 128), dtype=bool)
        self.frames = 0
        self._buf = bytearray()
        self._last_ka = 0.0

    def pump(self, seconds: float) -> None:
        """Держать связь и складывать кадры `seconds` секунд."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            now = time.monotonic()
            if now - self._last_ka >= 0.4:
                self.ser.write(KEEPALIVE)
                self._last_ka = now
            n = self.ser.in_waiting
            data = self.ser.read(n if n else 1)
            if data:
                self._buf += data
                self._parse()

    def key(self, code: int) -> None:
        self.ser.write(KEY_SHORT + bytes((code,)))

    def art(self) -> str:
        return "\n".join("".join("#" if p else "." for p in row) for row in self.screen)

    def _parse(self) -> None:
        """Кадр: F0|флаги, AA 55 02, длина (2 байта), блоки [номер, 8 байт], 0A.
        Блок = 8 колонок одной строки экрана в одном битовом слое."""
        buf, pos = self._buf, 0
        while True:
            i = buf.find(b"\xaa\x55\x02", pos)
            if i < 0:
                break
            if len(buf) < i + 5:
                break
            size = buf[i + 3] << 8 | buf[i + 4]
            if size % 9 or size > 128 * 9:       # не экран: ищем заголовок дальше
                pos = i + 3
                continue
            if len(buf) < i + 6 + size:
                break
            for c in range(size // 9):
                off = i + 5 + c * 9
                idx = buf[off]
                if idx < 128:
                    cin = idx % 16                   # 16 блоков на строку: 8 слоёв × 2 половины
                    line, half, layer = idx // 16, (cin % 2) * 64, cin // 2
                    for j in range(8):
                        acc = buf[off + 1 + j]
                        self.screen[line * 8 + layer, half + j * 8:half + j * 8 + 8] = \
                            [(acc >> k) & 1 for k in range(8)]
            self.frames += 1
            pos = i + 6 + size
        del buf[:pos]


def _open(port: str):
    import serial
    return serial.Serial(port, 115200, timeout=0.02, write_timeout=1.0)


def launch(port: str, opener=None, name: str = "Radio Bridge") -> str | None:
    """Открыть меню приложений и запустить `name`. None — запущено; иначе причина
    отказа (для журнала). Порт после вызова закрыт: рукопожатие — дело ссылки."""
    ser = (opener or _open)(port)
    try:
        v = Viewer(ser)
        v.pump(T_OPEN)
        if not v.frames:
            return "резидент не показывает экран (приложение уже работает или прошивка другая)"
        v.key(K_F)
        v.pump(T_F)
        v.key(K_7)
        v.pump(T_MENU)
        found = find_app(v.screen, name)
        if found is None:
            v.key(K_EXIT)
            v.pump(T_EXIT)
            return f"меню приложений не открылось или «{name}» в нём нет"
        row, selected = found
        if not selected:
            v.key(row + 1)                     # цифра = номер строки в списке
            v.pump(T_SELECT)
            again = find_app(v.screen, name)
            if again is None or again[0] != row or not again[1]:
                v.key(K_EXIT)
                v.pump(T_EXIT)
                return f"«{name}» не выделилось (строка {row + 1})"
        v.key(K_MENU)
        v.pump(T_RUN)
        return None
    finally:
        ser.close()


def resident_ready(port: str, opener=None) -> bool:
    """Резидентный протокол прошивки показывает экран: приложение не запущено или уже
    вышло. False — экрана нет (приложение работает, рация ещё загружается). Порт,
    который нельзя открыть, — исключение открытия."""
    ser = (opener or _open)(port)
    try:
        v = Viewer(ser)
        v.pump(T_OPEN)
        return bool(v.frames)
    finally:
        ser.close()


def enter_frequency(port: str, freq_hz: int, opener=None) -> str | None:
    """Набрать частоту VFO на главном экране кнопками K5Viewer: None — набрана, иначе
    причина отказа. Работает, только пока приложение Radio Bridge не запущено.

    Прошивка вводит частоту знаками слева направо в килогерцах (MAIN_Key_DIGITS:
    шесть знаков до 1 ГГц, недостающие заменяются нулями): «433075» → 433.075 МГц,
    и каждый знак сразу применяется к VFO. Строка ввода закрывается сама по тайм-ауту;
    MENU нажимать нельзя: опоздаешь на полсекунды — откроется меню. Рация округляет
    частоту до шага VFO — сверяет вызывающий.
    """
    digits = str(freq_hz // 1000)
    if freq_hz % 1000 or len(digits) > 6:
        return (f"частота {freq_hz / 1e6:.6f} МГц не набирается кнопками "
                "(шаг 1 кГц, до 999.999 МГц)")
    ser = (opener or _open)(port)
    try:
        v = Viewer(ser)
        v.pump(T_OPEN)
        if not v.frames:
            return "резидент не показывает экран (приложение ещё работает или прошивка другая)"
        v.key(K_EXIT)              # короткий EXIT на главном экране ничего не делает,
        v.pump(T_EXIT)             # а из открытого меню или недобранной строки ввода возвращает на него
        for d in digits:
            v.key(int(d))
            v.pump(T_KEY)
        v.pump(T_SETTLE)           # строка ввода закроется сама
    finally:
        ser.close()
    return None
