"""Запуск приложения Radio Bridge на рации с компьютера (uvk1_launch.py): меню
приложений открывается кнопками K5Viewer, приложение находится на экране."""
import logging
import threading
import time

import numpy as np
import pytest

from radio_bridge import uvk1, uvk1_launch as L
from radio_bridge.uvk1 import RadioLink

from test_uvk1_backend import FakeSerial, wait

F, SEVEN, MENU, EXIT, THREE = 0x0F, 0x07, 0x0A, 0x0D, 0x03


def blank():
    return np.zeros((64, 128), dtype=bool)


def draw_name(screen, text, y0, inverse=False):
    """Имя малым шрифтом, как в меню; inverse — строка выделена (фон капсулы залит)."""
    x = L.NAME_X
    for ch in text:
        for b in L.GLYPHS.get(ch, (0x00,) * 6):
            for bit in range(7):
                screen[y0 + bit, x] = bool(b >> bit & 1)
            x += 1
        x += 1
    if inverse:
        block = screen[y0:y0 + 7, 24:109]
        screen[y0:y0 + 7, 24:109] = ~block


def k5_frame(screen):
    """Полный кадр K5Viewer: 128 блоков [номер, 8 колонок одного битового слоя]."""
    out = bytearray((0xF0, 0xAA, 0x55, 0x02, 0x04, 0x80))
    for idx in range(128):
        line, cin = idx // 16, idx % 16
        half, layer = (cin % 2) * 64, cin // 2
        out.append(idx)
        for j in range(8):
            acc = 0
            for k in range(8):
                acc |= int(screen[line * 8 + layer, half + j * 8 + k]) << k
            out.append(acc)
    out.append(0x0A)
    return bytes(out)


class FakeRadio(FakeSerial):
    """Пока приложение не запущено — резидент: экран по K5Viewer и кнопки.
    Запущенное приложение отвечает как FakeSerial."""

    def __init__(self, apps=("KISS TNC", "PMR446", "Radio Bridge"), selected=0, **kw):
        super().__init__(**kw)
        self.apps, self.selected = apps, selected
        self.keys = []
        self.viewer = False
        self.f = False
        self.menu = False
        self.screen = blank()
        self._shown = None
        self.typed = []                # цифры, набранные кнопками на главном экране

    def write(self, data):
        i, rest = 0, bytearray()
        while i < len(data):
            if data[i:i + 4] == L.KEEPALIVE:
                self.viewer = True
                i += 4
            elif data[i:i + 3] == L.KEY_SHORT:
                self._key(data[i + 3])
                i += 4
            else:
                rest.append(data[i])              # приложение ещё работает: команда хоста
                i += 1
        with self._lock:
            self._from_host += rest
        self._serve()

    def open(self):
        super().open()
        self._shown = None                 # новое подключение зрителя — экран уйдёт кадром
        return self

    def _key(self, code):
        self.keys.append(code)
        if code == F:
            self.f = True
        elif code == SEVEN and self.f:
            self.menu = True
        elif self.menu and 0 <= code <= 9:
            if code <= len(self.apps):
                self.selected = code - 1
        elif not self.menu and 0 <= code <= 9:
            self.typed.append(code)                 # главный экран: частота набирается цифрами
        elif code == MENU and self.menu:
            if self.apps[self.selected] == "Radio Bridge":
                if self.typed:                      # набранное — в VFO, как прошивка: знаки — килогерцы
                    self.freq_hz = int("".join(map(str, self.typed))) * 1000
                self.running, self.menu = True, False
        elif code == EXIT:
            self.menu = self.f = False

    def _serve(self):
        if self.viewer and not self.running:
            self.screen = blank()
            if self.menu:
                for n, name in enumerate(self.apps):
                    draw_name(self.screen, name, 16 + 8 * n, inverse=n == self.selected)
            if self.screen.tobytes() != self._shown:          # экран изменился — кадр
                self._shown = self.screen.tobytes()
                self._send(k5_frame(self.screen))
            return
        super()._serve()


@pytest.fixture(autouse=True)
def fast_viewer(monkeypatch):
    """В тестах экран рисуется мгновенно."""
    for name in ("T_OPEN", "T_F", "T_MENU", "T_SELECT", "T_EXIT", "T_RUN", "T_KEY", "T_SETTLE"):
        monkeypatch.setattr(L, name, 0.15)


def make_link(fake, **cfg_kw):
    got = []
    cfg = type("Cfg", (), dict(uvk1_autostart=True, uvk1_spk=False, uvk1_no_local_ptt=False,
                               tx_tot_s=180))()
    for k, v in cfg_kw.items():
        setattr(cfg, k, v)
    link = RadioLink("/dev/fake", cfg, lambda s: None, lambda st: None,
                     lambda up, text: got.append((up, text)), opener=lambda port: fake.open())
    return link, got


def test_find_app_matches_name_in_any_row_and_polarity():
    s = blank()
    assert L.find_app(s) is None
    draw_name(s, "Radio Bndge", 24)                        # чужое имя в другой строке
    assert L.find_app(s) is None
    draw_name(s, "Radio Bridge", 40)                       # наше — четвёртой строкой
    assert L.find_app(s) == (3, False)
    s2 = blank()
    draw_name(s2, "Radio Bridge", 16, inverse=True)
    assert L.find_app(s2) == (0, True)


def test_viewer_decodes_frame_and_tracks_changes():
    s = blank()
    draw_name(s, "Radio Bridge", 32)
    fake = FakeRadio()
    fake.running, fake.menu = False, False
    v = L.Viewer(fake.open())
    v.pump(0.5)
    assert v.frames == 1 and L.find_app(v.screen) is None    # пустой экран
    fake.menu = True
    v.pump(0.8)
    assert v.frames == 2 and L.find_app(v.screen) == (2, False)


def test_link_launches_app_from_menu(monkeypatch, caplog):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.5)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    fake = FakeRadio()
    fake.running = False                                    # на рации main screen
    link, got = make_link(fake)
    with caplog.at_level(logging.INFO, logger="radio_bridge.uvk1"):
        link.start()
        try:
            assert wait(lambda: link.connected, 10), "приложение не запущено"
            assert fake.keys == [F, SEVEN, THREE, MENU]
            assert fake.running
        finally:
            link.stop()
    assert any("запущен на рации с компьютера" in r.message for r in caplog.records)


def test_launch_uses_preselected_row_without_digit(monkeypatch):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.5)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    fake = FakeRadio(selected=2)
    fake.running = False
    link, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected, 10)
        assert fake.keys == [F, SEVEN, MENU]
    finally:
        link.stop()


def test_launch_refuses_when_app_is_not_in_menu(monkeypatch, caplog):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.4)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    monkeypatch.setattr(uvk1, "LAUNCH_EVERY_S", 5.0)
    fake = FakeRadio(apps=("KISS TNC", "PMR446"))
    fake.running = False
    link, got = make_link(fake)
    with caplog.at_level(logging.WARNING, logger="radio_bridge.uvk1"):
        link.start()
        try:
            time.sleep(2.0)
        finally:
            link.stop()
    assert not link.connected and not fake.running
    assert fake.keys == [F, SEVEN, EXIT]                    # одна попытка, меню закрыто
    assert any("не удалось запустить" in r.message for r in caplog.records)
    assert any("не отвечает" in r.message for r in caplog.records)


def test_launch_can_be_disabled(monkeypatch):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.4)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    fake = FakeRadio()
    fake.running = False
    link, _ = make_link(fake, uvk1_autostart=False)
    link.start()
    try:
        time.sleep(1.0)
        assert fake.keys == [] and not link.connected
    finally:
        link.stop()


def test_launch_does_nothing_while_app_runs():
    fake = FakeRadio()                                      # running = True: резидент молчит
    assert L.launch("/dev/fake", opener=lambda port: fake.open()) is not None
    assert fake.keys == [] and fake.closed


# ---- частота с главного экрана ---------------------------------------------

def test_enter_frequency_types_digits_on_the_main_screen():
    fake = FakeRadio()
    fake.running = False                             # резидент на главном экране
    assert L.enter_frequency("/dev/fake", 433075000, opener=lambda port: fake.open()) is None
    assert fake.keys == [EXIT, 4, 3, 3, 0, 7, 5]     # короткий EXIT на главный экран, потом цифры
    assert fake.closed


def test_enter_frequency_refuses_what_the_keypad_cannot_type():
    fake = FakeRadio()
    for hz in (433075050, 1_500_000_000):             # не кратно 100 Гц; больше шести знаков
        why = L.enter_frequency("/dev/fake", hz, opener=lambda port: fake.open())
        assert why and "не набирается" in why
    assert fake.keys == []


def test_enter_frequency_needs_the_resident_screen():
    fake = FakeRadio()
    fake.running = True                              # приложение ещё работает — резидент молчит
    why = L.enter_frequency("/dev/fake", 433075000, opener=lambda port: fake.open())
    assert why and "не показывает экран" in why and fake.keys == []
