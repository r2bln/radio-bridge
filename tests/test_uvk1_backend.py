"""Бэкенд uvk1: ссылка на рацию и такт движка — на фейковом порте, за которым
стоит программная модель приложения Radio Bridge."""
import asyncio
import logging
import struct
import threading
import time
import wave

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
        self.freq_hz = 145_500_000   # частота VFO, Гц
        self.on_bus = True           # рация на шине USB: после EXIT она перезагружается
        self.wdt_armed = True        # сторожевой таймер пущен: тогда за EXIT следует перезагрузка
        self.knows_exit = True       # сборка 1.3+ выходит по команде EXIT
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
        self._serve()                  # рация разбирает запись сразу, а не при следующем чтении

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
        self._send(P.command(P.STATE, struct.pack("<BBBBHIIBB", f, 0, 0, 65, 0,
                                                   self.freq_hz // 10, self.freq_hz // 10, 0, 0)))
        self._state_t = time.monotonic()

    def _die(self):
        self.silent = True                      # рация застряла: больше ни байта

    def _exit(self):
        """EXIT: приложение выходит; если сторожевой таймер пущен — рация перезагружается."""
        self.running = False
        if self.wdt_armed:
            self.on_bus = False
            threading.Timer(0.3, setattr, args=(self, "on_bus", True)).start()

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
                    self._send(P.command(P.INFO, struct.pack("<BBBBHHB", 0x13, 8, N, 0, 180, 512,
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
                elif f.type == P.EXIT and self.knows_exit:
                    self._exit()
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
        assert got["links"][0][0] is True and "Radio Bridge 1.3" in got["links"][0][1]
        assert "2368 Б" in got["links"][0][1]        # водяной знак стека рации — в журнале
        assert link.info.version == 0x13 and link.state.host and link.info.stack_free == 2368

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


def test_link_reports_a_run_after_watchdog_reset(caplog):
    """Флаг «после сброса» бывает и после обычного выхода: это не повод для предупреждения."""
    fake = FakeSerial()
    fake.recovered = True
    link, got, _ = make_link(fake)
    with caplog.at_level(logging.INFO, logger="radio_bridge.uvk1"):
        link.start()
        try:
            assert wait(lambda: link.connected)
            assert link.info.recovered and link.info.ring == 512
        finally:
            link.stop()
    noted = [r for r in caplog.records if "сброса от сторожевого таймера" in r.message]
    assert noted and all(r.levelno == logging.INFO for r in noted)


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


# ---- смена частоты с компьютера --------------------------------------------

def tune_setup(monkeypatch, fake):
    """Быстрые тайминги и «шина USB» фейковой рации для проверки смены частоты."""
    import os
    from radio_bridge import uvk1_launch
    monkeypatch.setattr(uvk1, "HELLO_TIMEOUT_S", 0.4)
    monkeypatch.setattr(uvk1, "HELLO_S", 0.1)
    monkeypatch.setattr(uvk1, "REOPEN_S", 0.1)
    monkeypatch.setattr(uvk1, "TUNE_BOOT_S", 0.05)
    monkeypatch.setattr(uvk1, "TUNE_WDT_S", 0.3)
    for name in ("T_OPEN", "T_F", "T_MENU", "T_SELECT", "T_EXIT", "T_RUN", "T_KEY", "T_SETTLE"):
        monkeypatch.setattr(uvk1_launch, name, 0.05)
    real_exists = os.path.exists
    monkeypatch.setattr(uvk1.os.path, "exists",
                        lambda p: fake.on_bus if p == "/dev/fake" else real_exists(p))


def test_tune_exits_reboots_types_frequency_and_relaunches(monkeypatch):
    from test_uvk1_launch import FakeRadio
    fake = FakeRadio()                                  # приложение запущено, VFO на 145.5 МГц
    tune_setup(monkeypatch, fake)
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        assert link.tune_sync(433075000, timeout=10) == {"ok": True, "text": "частота 433.075 МГц"}
        assert count(fake, P.EXIT) == 1                 # приложение просили выйти
        assert fake.keys[:7] == [0x0D, 4, 3, 3, 0, 7, 5]   # короткий EXIT и цифры частоты
        assert wait(lambda: link.connected) and link.state.rx_freq == 43307500   # VFO сверён по STATE
    finally:
        link.stop()


def test_tune_works_while_app_is_not_running(monkeypatch):
    from test_uvk1_launch import FakeRadio
    fake = FakeRadio()
    fake.running = False                                # резидент на главном экране
    tune_setup(monkeypatch, fake)
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert link.tune_sync(433500000, timeout=10) == {"ok": True, "text": "частота 433.5 МГц"}
        assert count(fake, P.EXIT) == 0                 # выходить было не из чего
        assert wait(lambda: link.connected) and link.state.rx_freq == 43350000
    finally:
        link.stop()


def test_tune_reports_an_app_that_cannot_exit(monkeypatch):
    from test_uvk1_launch import FakeRadio
    fake = FakeRadio()
    fake.knows_exit = False                             # сборка старше 1.3 команду EXIT не знает
    monkeypatch.setattr(uvk1, "TUNE_GONE_S", 0.5)
    tune_setup(monkeypatch, fake)
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        res = link.tune_sync(433075000, timeout=10)
        assert res["ok"] is False and "старше 1.3" in res["text"]
        assert fake.typed == [] and wait(lambda: link.connected), "сеанс не восстановился"
    finally:
        link.stop()


def test_tune_types_at_once_when_no_watchdog_was_running(monkeypatch):
    """Таймер пускается не сразу (через 5 с, после сброса — через 2 мин): тогда за EXIT
    рация не перезагружается, и ждать пропажи порта нельзя — её не будет."""
    from test_uvk1_launch import FakeRadio
    fake = FakeRadio()
    fake.wdt_armed = False
    tune_setup(monkeypatch, fake)
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        assert link.tune_sync(433500000, timeout=10) == {"ok": True, "text": "частота 433.5 МГц"}
        assert fake.keys[:7] == [0x0D, 4, 3, 3, 5, 0, 0]   # короткий EXIT и цифры частоты
        assert wait(lambda: link.connected) and link.state.rx_freq == 43350000
    finally:
        link.stop()


def test_tune_right_after_autostart_skips_the_watchdog_wait(monkeypatch):
    """Демон сам запустил приложение только что — таймер точно не пущен, шестисекундной паузы
    перед набором нет, даже если этот запуск прошёл после сброса от таймера."""
    from test_uvk1_launch import FakeRadio
    fake = FakeRadio()
    fake.running, fake.wdt_armed, fake.recovered = False, False, True
    tune_setup(monkeypatch, fake)
    monkeypatch.setattr(uvk1, "TUNE_WDT_S", 5.0)
    link, got, _ = make_link(fake)
    link.start()
    try:
        assert wait(lambda: link.connected)
        t0 = time.monotonic()
        assert link.tune_sync(433500000, timeout=10) == {"ok": True, "text": "частота 433.5 МГц"}
        assert time.monotonic() - t0 < 3.5, "пауза перед набором не пропущена"
        assert wait(lambda: link.connected) and link.state.rx_freq == 43350000
    finally:
        link.stop()


def test_backend_refuses_to_tune_while_transmitting(tmp_path):
    fake = FakeSerial(armed=True)
    cfg = Config(audio_device="uvk1:/dev/fake,-", tx_mode="ptt", squelch="radio", vox_tone_ms=100)
    asked = []
    link, got, _ = make_link(fake)
    link.tune_sync = lambda hz, timeout=0: asked.append(hz) or {"ok": True, "text": "ok"}
    engine = Engine(cfg)
    backend = Uvk1Backend(engine, lambda: None, cfg, "/dev/fake", None, False, tmp_path,
                          link=link, sink=None)

    async def go():
        await backend.start()
        try:
            assert await asyncio.to_thread(wait, lambda: link.connected)
            assert await backend.tune(433.5) == {"ok": True, "text": "ok"}
            engine.ptt_down()
            assert await backend.tune(145.5) == {"ok": False, "text": "нельзя менять частоту во время передачи"}
            assert asked == [433500000]
        finally:
            await backend.stop()
    asyncio.run(go())


class FakeSink:
    """Выход на звуковуху: запоминает всё, что ему выдали."""

    def __init__(self):
        self.fed = []

    def feed(self, frame):
        self.fed.append(np.array(frame, dtype=np.float32))


def _transmit(tmp_path, dry_run):
    """PTT с голосом 0.8 с: что ушло на звуковуху и что записано в WAV."""
    from radio_bridge import ulaw
    cfg = Config(audio_device="uvk1:/dev/fake,-", tx_mode="ptt", squelch="radio", vox_tone_ms=100)
    link, _, _ = make_link(FakeSerial(armed=True))
    sink = FakeSink()
    engine = Engine(cfg)
    backend = Uvk1Backend(engine, lambda: None, cfg, "/dev/fake", "-", dry_run, tmp_path, link=link, sink=sink)
    engine.ptt_down()
    frame = ulaw.encode(np.full(FRAME, 0.5, dtype=np.float32))
    for _ in range(40):                     # пауза на разгорание передатчика, затем голос
        engine.push_voice(frame)
        backend._tick()
    engine.ptt_up()
    backend._tick()
    return sink.fed, sorted(tmp_path.glob("tx-*.wav"))


def test_dry_run_silences_the_sound_card_and_records_the_voice(tmp_path):
    fed, wavs = _transmit(tmp_path, dry_run=True)
    assert wavs, "передача не записана"
    with wave.open(str(wavs[0])) as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    assert np.abs(samples).max() > 10000, "в записи нет голоса"
    assert not any(np.any(f) for f in fed), "сухой режим подал голос на выход — тот уйдёт в эфир"


def test_live_run_sends_the_voice_to_the_sound_card(tmp_path):
    fed, wavs = _transmit(tmp_path, dry_run=False)
    assert not wavs
    assert sum(1 for f in fed if np.any(f)) >= 35, "голос не доходит до выхода"
