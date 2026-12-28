"""Бэкенд uvk1: ссылка на рацию и такт движка — на фейковом порте, за которым
стоит программная модель приложения Radio Bridge."""
import asyncio
import logging
import struct
import threading
import time

import numpy as np

from radio_bridge import FRAME, uvk1_proto as P
from radio_bridge.config import Config
from radio_bridge.engine import Engine
from radio_bridge import uvk1
from radio_bridge.uvk1 import RadioLink, Uvk1Backend

N = 32


class FakeSerial:
    """Порт, на другом конце которого работает приложение Radio Bridge: отвечает
    на команды и по своим часам выдаёт звук 8 кГц."""

    def __init__(self, armed=False):
        self.die_after = None        # замолчать через столько секунд после рукопожатия
        self.recovered = False       # запуск после сброса от сторожевого таймера
        self.running = True          # приложение на рации запущено
        self.silent = False          # рация перестала отвечать (кабель выдернули)
        self.armed, self.tx_on, self.locked, self.stream, self.squelch = armed, False, False, True, False
        self.commands = []           # (t, type, payload) — что прислал хост
        self.opens = 0
        self.closed = False
        self._from_host = bytearray()
        self._to_host = bytearray()
        self._lock = threading.Lock()
        self._t = time.monotonic()
        self._acc = 0.0
        self._handled = 0       # сколько команд уже обработано
        self._idx, self._restart, self._state_t = 0, True, 0.0

    def open(self):
        self.opens += 1
        self.closed = False
        self.silent = False
        return self

    def write(self, data):
        with self._lock:
            self._from_host += data

    def reset_input_buffer(self):
        with self._lock:
            self._from_host.clear()

    def close(self):
        self.closed = True

    @property
    def in_waiting(self):
        self._serve()
        return 0 if self.silent else len(self._to_host)

    def read(self, n=1):
        self._serve()
        if self.silent:
            time.sleep(0.02)
            return b""
        with self._lock:
            out = bytes(self._to_host[:n])
            del self._to_host[:n]
        if not out:
            time.sleep(0.02)              # как pyserial с timeout=0.02
        return out

    def _send(self, data):
        with self._lock:
            self._to_host += data

    def _state(self):
        f = P.S_HOST
        f |= (self.tx_on << 1) | (self.armed << 2) | (self.squelch << 3) | (self.locked << 7)
        self._send(P.command(P.STATE, struct.pack("<BBBBHIIBB", f, 0, 0, 65, 0, 14550000, 14550000, 0, 0)))
        self._state_t = time.monotonic()

    def _die(self):
        self.silent = True                      # рация застряла: больше ни байта

    def _serve(self):
        """Разобрать команды хоста, ответить и выдать звук за прошедшее время."""
        with self._lock:
            data = bytes(self._from_host)
            self._from_host.clear()
        for f in P.Parser().feed(data):
            if isinstance(f, P.Cmd):
                self.commands.append((time.monotonic(), f.type, f.payload))
        if self.running:                  # приложение запущено — отвечает
            for _, ftype, payload in self.commands[self._handled:]:
                self._handled += 1
                f = P.Cmd(ftype, payload)
                if f.type == P.HELLO:
                    self._send(P.command(P.INFO, struct.pack("<BBBBHHB", 0x12, 8, N, 0, 180, 512,
                                                              (1 if self.recovered else 0) | (37 << 1))))
                    self._state()
                    if self.die_after is not None:
                        threading.Timer(self.die_after, self._die).start()
                elif f.type == P.PTT:
                    if f.payload[0]:
                        self.tx_on = self.armed and not self.locked
                    else:
                        self.tx_on, self.locked = False, False
                    self._state()
                elif f.type == P.STREAM:
                    self.stream, self._restart = bool(f.payload[0]), True
            now = time.monotonic()
            self._acc += (now - self._t) * 8000
            self._t = now
            n = int(self._acc)
            self._acc -= n
            while n >= N:
                if self.stream:
                    s = np.arange(self._idx, self._idx + N) & 0xFFF
                    self._send(P.audio_frame(s, self._idx, restart=self._restart))
                    self._restart = False
                self._idx = (self._idx + N) & 0xFFFF
                n -= N
            if now - self._state_t >= 0.2:
                self._state()


def make_link(fake, **cfg_kw):
    cfg = Config(**cfg_kw)
    got = {"audio": [], "states": [], "links": []}
    lock = threading.Lock()

    def rec(kind, value):
        with lock:
            got[kind].append(value)

    link = RadioLink("/dev/fake", cfg, lambda s: rec("audio", s), lambda st: rec("states", st),
                     lambda up, text: rec("links", (up, text)), opener=lambda port: fake.open())
    return link, got, cfg


def wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def count(fake, kind):
    return sum(1 for _, t, _ in fake.commands if t == kind)


def test_link_handshake_keepalive_audio_and_ptt():
    fake = FakeSerial()
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected), "рукопожатие не прошло"
        assert wait(lambda: count(fake, P.SET) == 1)
        assert [t for _, t, _ in fake.commands][-3:] == [P.SET, P.STREAM, P.PTT]   # настройки, поток, снять блокировку
        assert got["links"][0][0] is True and "Radio Bridge 1.2" in got["links"][0][1]
        assert "2368 Б" in got["links"][0][1]        # водяной знак стека рации — в журнале
        assert link.info.version == 0x12 and link.state.host and link.info.stack_free == 2368

        n = count(fake, P.ALIVE)
        assert wait(lambda: count(fake, P.ALIVE) >= n + 2, 2.0), "keepalive не идёт"

        link.set_ptt(True)                       # без арминга рация отказывает
        assert wait(lambda: count(fake, P.PTT) == 2)
        time.sleep(0.05)
        assert not fake.tx_on

        fake.armed = True
        link.set_ptt(False)
        link.set_ptt(True)
        assert wait(lambda: fake.tx_on), "рация не ключит"
        assert link.set_ptt(True) is None        # повтор — не дублируется
        time.sleep(0.05)
        assert count(fake, P.PTT) == 4
        assert wait(lambda: any(s.tx_on for s in got["states"]))

        t0, n0 = time.monotonic(), sum(len(s) for s in got["audio"])
        assert wait(lambda: sum(len(s) for s in got["audio"]) - n0 >= 4000, 2.0)
        rate = (sum(len(s) for s in got["audio"]) - n0) / (time.monotonic() - t0)
        assert 7200 < rate < 8800, rate           # 8 кГц по часам рации
    finally:
        link.stop()
    assert fake.closed and got["links"][-1][0] is False and link.state is None


def test_stream_is_requested_again_when_it_stops():
    fake = FakeSerial()
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        fake.stream = False                      # рация погасила поток сама
        n = len(got["audio"])
        assert wait(lambda: count(fake, P.STREAM) >= 2, 4.0), "поток не перезапрошен"
        assert wait(lambda: len(got["audio"]) > n + 10, 2.0), "звук не вернулся"
    finally:
        link.stop()


def test_link_retries_while_app_is_not_running(monkeypatch):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.6)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    fake = FakeSerial()
    fake.running = False                         # приложение на рации не запущено
    link, got, _ = make_link(fake, uvk1_autostart=False)   # кнопки нажимает тест запуска
    link.start()
    try:
        time.sleep(1.5)
        assert not link.connected and not [up for up, _ in got["links"] if up]
        assert fake.opens >= 2 and count(fake, P.HELLO) >= 4
    finally:
        link.stop()


def test_launch_is_attempted_once_when_resident_does_not_answer(monkeypatch, caplog):
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.4)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.2)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    monkeypatch.setattr(uvk1, "LAUNCH_EVERY_S", 60.0)
    fake = FakeSerial()
    fake.running = False                         # и экрана по K5Viewer нет (чужая прошивка)
    link, got, _ = make_link(fake)
    with caplog.at_level(logging.INFO, logger="radio_bridge.uvk1"):
        link.start()
        try:
            time.sleep(2.0)
        finally:
            link.stop()
    assert not link.connected
    assert sum("не удалось запустить" in r.message for r in caplog.records) == 1
    assert fake.opens >= 3                            # а рукопожатие продолжается как обычно


def test_link_drops_and_reopens_when_radio_goes_silent(monkeypatch):
    monkeypatch.setattr(uvk1, "SILENT_S", 0.4)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    fake = FakeSerial()
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        fake.silent = True                       # кабель выдернули: порт молчит
        assert wait(lambda: not link.connected), "молчание не замечено"
        assert fake.opens == 1 and got["links"][-1][0] is False
        assert wait(lambda: link.connected, 3.0), "после возврата связь не восстановилась"
        assert fake.opens == 2
    finally:
        link.stop()


def test_backend_follows_engine_and_feeds_rx(tmp_path):
    fake = FakeSerial(armed=True)
    cfg = Config(audio_device="uvk1:/dev/fake,-", tx_mode="ptt", squelch="radio", vox_tone_ms=100)
    engine = Engine(cfg)
    events = []
    backend = Uvk1Backend(engine, lambda: events.append(engine.drain_events()), cfg, "/dev/fake",
                          None, True, tmp_path, opener=lambda port: fake.open())

    def rx_frames():
        return sum(1 for evs in events for e in evs if e.kind == "rx")

    async def go():
        await backend.start()
        try:
            assert await asyncio.to_thread(wait, lambda: backend.connected)
            for _ in range(10):                  # такт движка идёт и без клиента
                await asyncio.sleep(0.02)
            assert rx_frames() == 0              # шумоподавитель закрыт — клиенту ничего не уходит
            fake.squelch = True
            await asyncio.sleep(0.1)
            fake._state()
            assert await asyncio.to_thread(wait, lambda: rx_frames() >= 3, 2.0), "приём не дошёл до движка"
            fake.squelch = False
            fake._state()
            await asyncio.sleep(0.1)

            engine.ptt_down()
            assert await asyncio.to_thread(wait, lambda: fake.tx_on, 2.0), "PTT не ушёл на рацию"
            engine.ptt_up()
            assert await asyncio.to_thread(wait, lambda: not fake.tx_on, 2.0), "PTT не отпущен"
        finally:
            await backend.stop()

    asyncio.run(go())
    assert [p[0] for _, t, p in fake.commands if t == P.PTT] == [0, 1, 0]   # сброс, за движком
    radio = [e.data["radio"] for evs in events for e in evs
             if e.kind == "level" and "radio" in e.data]
    assert radio and radio[0]["connected"] and radio[0]["armed"] and radio[0]["rx_mhz"] == 145.5


def test_backend_stops_tx_when_link_drops():
    fake = FakeSerial(armed=True)
    cfg = Config(audio_device="uvk1", tx_mode="ptt", vox_tone_ms=100, tx_watchdog_ms=10000)
    engine = Engine(cfg)
    backend = Uvk1Backend(engine, lambda: None, cfg, "/dev/fake", None, False, None,
                          opener=lambda port: fake.open())

    async def go():
        await backend.start()
        try:
            assert await asyncio.to_thread(wait, lambda: backend.connected)
            engine.ptt_down()
            assert await asyncio.to_thread(wait, lambda: fake.tx_on, 2.0)
            backend._on_link(False, "тест: связь потеряна")
            for _ in range(5):
                await asyncio.sleep(0.02)
            assert engine.tx_state == "idle"
        finally:
            await backend.stop()

    asyncio.run(go())


def test_link_reports_watchdog_recovery(caplog):
    fake = FakeSerial()
    fake.recovered = True
    link, got, _ = make_link(fake)
    with caplog.at_level(logging.WARNING, logger="radio_bridge.uvk1"):
        link.start()
        try:
            assert wait(lambda: link.connected)
            assert link.info.recovered and link.info.ring == 512
        finally:
            link.stop()
    assert any("сторожевой таймер" in r.message for r in caplog.records)


def test_link_backs_off_when_sessions_die_immediately(monkeypatch, caplog):
    monkeypatch.setattr(uvk1, "SILENT_S", 0.2)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    monkeypatch.setattr(uvk1, "SETTLE_S", 0.05)
    monkeypatch.setattr(uvk1, "SHORT_SESSION_S", 10.0)
    fake = FakeSerial()
    fake.die_after = 0.1                      # рация застревает сразу после рукопожатия
    link, got, _ = make_link(fake)
    opens = []
    orig_open = fake.open

    def opening():
        opens.append(time.monotonic())
        return orig_open()

    fake.open = opening
    with caplog.at_level(logging.ERROR, logger="radio_bridge.uvk1"):
        link.start()
        try:
            time.sleep(2.6)
        finally:
            link.stop()
    gaps = [b - a for a, b in zip(opens, opens[1:])]
    assert len(opens) >= 4 and gaps == sorted(gaps), gaps     # каждая пауза не короче прежней
    assert gaps[-1] > gaps[0] + 0.2 and gaps[-1] > 0.5, gaps   # и заметно длиннее первой
    assert any("обрывает связь" in r.message for r in caplog.records)
