"""Бэкенд uvk1: Quansheng UV-K1/K5 (прошивка F4HWN) с overlay-приложением Radio Bridge.

Приём — поток отсчётов 8 кГц с рации по USB; передача — голос движка в
микрофонный вход K-разъёма через звуковую карту хоста; PTT и статус
шумоподавителя — командами по тому же USB (radio_app/PROTOCOL.md).

Такт движку (кадр 20 мс) задаёт свой таймер, а не рация: отсчёты с рации
копятся в буфере дрожания, и без рации движок тоже идёт — на тишине. Порт
в отдельном потоке: рукопожатие, keepalive, PTT и пересоединение.

AUDIO_DEVICE=uvk1[:порт[,выход]] — порт по умолчанию UVK1_PORT; выход —
устройство звука в эфир (подстрока имени или индекс), по умолчанию
UVK1_TX_DEVICE. Частота движка 8 кГц ресемплится в частоту устройства,
буфер гасит расхождение часов рации и звуковухи.
"""
import asyncio
import logging
import os
import queue
import struct
import threading
import time
from typing import Callable

import numpy as np

from . import FRAME, FRAME_MS, RATE
from .audio import TxRecorder
from .config import Config
from .engine import SILENCE, TX_ACTIVE, Engine
from .uvk1_launch import enter_frequency, launch, resident_ready
from .uvk1_proto import (ALIVE, EXIT, FREQ_UNIT_HZ, HELLO, INFO, PTT, REASONS, SET, SET_NOLOCAL,
                         SET_SPK, STATE, STREAM, WHY_TOT, Audio, Parser, RadioState, command,
                         parse_info, parse_state)

log = logging.getLogger(__name__)

ALIVE_S = 0.5            # keepalive: watchdog рации срабатывает через 1.5 с
HELLO_S = 0.5            # повтор рукопожатия
SETTLE_S = 0.2           # пауза после открытия порта: первый запрос иначе теряется
HELLO_TIMEOUT_S = 5.0
SILENT_S = 3.0           # подключённая рация молчит дольше — сессия потеряна
REOPEN_S = 3.0
REOPEN_MAX_S = 60.0      # пауза растёт, если сессии рвутся одна за другой сразу же
SHORT_SESSION_S = 10.0   # сессия короче — «сразу же»
LAUNCH_EVERY_S = 60.0    # не чаще: запуск приложения кнопками K5Viewer
JITTER_MAX_FRAMES = 5    # буфер дрожания больше — отсчёты выбрасываются
TX_TARGET_MS = 80        # запас в буфере выхода на звуковуху
TX_DRIFT_GAIN = 0.02     # подстройка под часы звуковухи: постоянная времени ~1 с
TUNE_GONE_S = 6.0        # смена частоты: сколько после EXIT ждать резидента (дольше — приложение не вышло)
TUNE_BACK_S = 15.0       # … и сколько — возврата рации на шину после перезагрузки
TUNE_BOOT_S = 1.5        # резидент поднимается не сразу после включения
TUNE_WDT_S = 6.0         # столько после появления резидента рация ещё может уйти в перезагрузку (таймер: 1.6–5 с)
# когда приложение пускает сторожевой таймер (radiobridge_app.c): через 5 с после старта,
# через 2 мин — если этот запуск прошёл после сброса от таймера; запас — на неточность старта
WDT_ARM_S, WDT_REARM_S, WDT_MARGIN_S = 5.0, 120.0, 2.0
TUNE_S = 60.0            # весь процесс смены частоты: столько ждать результат


def mhz(freq_hz: int) -> str:
    return f"{freq_hz / 1e6:.6f}".rstrip("0").rstrip(".")


class LinkError(Exception):
    pass


class NoApp(LinkError):
    """Рация отвечает, но приложение Radio Bridge на ней не запущено."""


class _Retune(Exception):
    """Приложение попросили выйти: поток порта выходит из сеанса, чтобы набрать частоту."""


def _open_serial(port: str):
    import serial  # лениво: остальным бэкендам pyserial не нужен
    return serial.Serial(port, 115200, timeout=0.02, write_timeout=1.0)


class RadioLink:
    """Поток, владеющий портом рации: рукопожатие, keepalive, PTT и пересоединение.
    В порт пишется только из этого потока."""

    def __init__(self, port: str, cfg: Config, on_audio: Callable[[np.ndarray], None],
                 on_state: Callable[[RadioState], None], on_link: Callable[[bool, str], None],
                 opener: Callable[[str], object] | None = None):
        self._port, self._cfg = port, cfg
        self._on_audio, self._on_state, self._on_link = on_audio, on_state, on_link
        self._opener = opener or _open_serial
        self._req: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ser = None
        self._ptt = False
        self._session = False
        self._linked = False             # сессия дошла до рукопожатия
        self._short = 0                  # подряд сессий, оборвавшихся сразу после рукопожатия
        self._last_launch = -LAUNCH_EVERY_S
        self._last_frame = 0.0
        self._audio_seen = 0
        self.state: RadioState | None = None   # последний STATE; None без связи
        self.info = None
        self.recovered = False                 # этот запуск прошёл после зависания (не после выхода)
        self._app_started: float | None = None # когда демон запустил приложение; None — запущено не им
        self._launched = False                 # приложение запущено демоном: ждём его рукопожатие
        self._tune_to: int | None = None       # частота в Гц, которую поток порта должен набрать
        self._tune_freq: int | None = None     # набрана: сверить с VFO, когда приложение ответит
        self._tune_result: dict | None = None
        self._tune_done = threading.Event()

    @property
    def connected(self) -> bool:
        return self._session

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="uvk1", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._req.put(None)
        self._tune_to = self._tune_freq = None
        self._finish_tune(False, "демон остановлен")
        if self._thread is not None:
            self._thread.join(3)
            self._thread = None

    def tune_sync(self, freq_hz: int, timeout: float = TUNE_S) -> dict:
        """Сменить частоту VFO (PROTOCOL.md §5): приложение выходит по команде EXIT, рация
        перезагружается (если сторожевой таймер успел пуститься — иначе просто возвращается
        на главный экран), частота набирается кнопками, приложение запускается снова —
        10–20 с. Ждёт результат: {"ok", "text"}."""
        if self._thread is None or not self._thread.is_alive():
            return {"ok": False, "text": "канал к рации не открыт"}
        self._tune_done.clear()
        self._tune_result = None
        self._tune_to = freq_hz
        self._tune_done.wait(timeout)
        result, self._tune_result = self._tune_result, None
        if result is None:
            self._tune_to = self._tune_freq = None
            return {"ok": False, "text": f"не дождались результата за {timeout:.0f} с — рация не на связи?"}
        return result

    def set_ptt(self, on: bool) -> None:
        if on == self._ptt:
            return
        self._ptt = on
        self._send(command(PTT, b"\x01" if on else b"\x00"))

    def _send(self, data: bytes) -> None:
        self._req.put(data)

    # ---- поток порта -------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._session_loop()
            except _Retune:
                pass                                # приложение попросили выйти — дальше _retune
            except NoApp as e:
                if not self._stop.is_set() and self._tune_to is None and self._autostart():
                    continue               # приложение запущено с компьютера — сразу handshake
                if self._tune_freq is not None:     # частоту набрали, а приложение кнопками не запустилось
                    self._finish_tune(False, "частота набрана, но приложение не запустилось с компьютера — "
                                             "запустите его на рации (F, 7)")
                if not self._stop.is_set():
                    log.warning("uvk1: %s", e)
            except Exception as e:  # SerialException, OSError, LinkError
                if not self._stop.is_set():
                    log.warning("uvk1: %s", e)
            linked = self._linked
            self._drop()
            if self._stop.is_set():
                return
            if self._tune_to is not None:
                self._retune(linked)                # приложение работало — оно вышло по команде
                continue                            # дальше рукопожатие и запуск как обычно
            if self._tune_freq is not None:
                self._finish_tune(False, "приложение запустилось и сразу пропало — частота не сверена")
            # Рация, которая застревает вскоре после подключения, перезагружается
            # своим сторожевым таймером и снова нас встречает: без паузы так
            # можно крутить её бесконечно.
            self._short = self._short + 1 if self._linked and time.monotonic() - started < SHORT_SESSION_S else 0
            wait = min(REOPEN_S * 2 ** max(0, self._short - 1), REOPEN_MAX_S)
            if self._short >= 2:
                log.error("uvk1: рация обрывает связь через несколько секунд после подключения "
                          "(подряд %d) — следующая попытка через %.0f с", self._short, wait)
            self._stop.wait(wait)

    # ---- смена частоты ------------------------------------------------------
    def _retune(self, exited: bool) -> None:
        """Поток порта: набрать частоту кнопками на главном экране. `exited` — приложение
        работало и вышло по EXIT. Результат отдает tune_sync(): сразу, если частоту набрать
        не удалось, иначе после запуска приложения — сверкой с STATE."""
        freq, self._tune_to = self._tune_to, None
        why = self._after_exit() if exited else None
        if why is None:
            why = self._enter(freq)
        if why is not None:
            log.warning("uvk1: частота не сменена: %s", why)
            self._finish_tune(False, why)
            return
        self._last_launch = -LAUNCH_EVERY_S             # запуск кнопками — сразу, не раз в минуту
        if not self._cfg.uvk1_autostart:
            self._finish_tune(True, f"частота набрана: {mhz(freq)} МГц; приложение не запущено — "
                                     "автозапуск отключён (UVK1_AUTOSTART=0)")
            return
        log.info("uvk1: частота набрана: %s МГц — запускаю приложение", mhz(freq))
        self._tune_freq = freq

    def _after_exit(self) -> str | None:
        """После EXIT дождаться резидента и убедиться, что перезагрузка позади: сторожевой
        таймер сбрасывает рацию не сразу, а через 1.6–5 с после выхода, и только если успел
        пуститься — иначе рация просто возвращается на главный экран. None — можно набирать
        частоту; иначе — почему нельзя."""
        gone, end = False, time.monotonic() + TUNE_GONE_S
        while not self._stop.is_set():
            if not os.path.exists(self._port):         # таймер сбросил рацию
                gone, end = True, time.monotonic() + TUNE_BACK_S
            elif time.monotonic() >= end:
                return ("рация не вернулась после перезагрузки — проверьте кабель" if gone else
                        "приложение не вышло по команде — на рации сборка старше 1.3; нажмите EXIT на рации")
            try:
                ready = resident_ready(self._port, self._opener)
            except Exception:                          # порт как раз пропал
                ready = False
            if ready:
                if not gone and not self._wdt_unarmed() and self._goes_away(TUNE_WDT_S):
                    continue                           # перезагрузка: следующий оборот увидит пропажу
                if self._stop.is_set():
                    break
                if gone:
                    self._stop.wait(TUNE_BOOT_S)       # резидент поднимается не сразу
                return None
            if self._stop.wait(0.2):
                break
        return "демон останавливается"

    def _goes_away(self, seconds: float) -> bool:
        """True — порт за `seconds` пропал (рация ушла в перезагрузку)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not os.path.exists(self._port):
                return True
            if self._stop.wait(0.05):
                break
        return False

    def _wdt_unarmed(self) -> bool:
        """Известно наверняка, что таймер приложения не пущен: его запустил демон, и с тех пор
        прошло меньше, чем таймер ждёт перед пуском. Тогда за EXIT перезагрузки не будет.
        Для приложения, запущенного руками, время его старта неизвестно — считаем, что пущен."""
        if self._app_started is None or self.info is None:
            return False
        delay = WDT_REARM_S if self.info.recovered else WDT_ARM_S
        return time.monotonic() - self._app_started < delay - WDT_MARGIN_S

    def _enter(self, freq: int) -> str | None:
        why = "резидент не показывает экран"
        for _ in range(3):                 # резидент поднимается не сразу, а рация может уйти в перезагрузку
            try:
                why = enter_frequency(self._port, freq, self._opener)
                again = why is not None and "не показывает экран" in why
            except Exception as e:         # порт пропал посреди набора
                why, again = str(e), True
            if not again or self._stop.wait(1.0):
                break
        return why

    def _report_tune(self) -> None:
        """Приложение ответило после набора: сверить VFO с запрошенным."""
        freq, self._tune_freq = self._tune_freq, None
        got = self.state.rx_freq * FREQ_UNIT_HZ
        if got == freq:
            self._finish_tune(True, f"частота {mhz(freq)} МГц")
        else:
            self._finish_tune(False, f"набрано {mhz(freq)} МГц, на VFO {mhz(got)} МГц — рация "
                                      "округлила до шага сетки или стоит в режиме каналов")

    def _finish_tune(self, ok: bool, text: str) -> None:
        self._tune_freq = None
        self._tune_result = {"ok": ok, "text": text}
        self._tune_done.set()

    def _autostart(self) -> bool:
        """UVK1_AUTOSTART: открыть на рации меню приложений и запустить Radio Bridge
        кнопками (K5Viewer). Не чаще раза в LAUNCH_EVERY_S."""
        if not self._cfg.uvk1_autostart or time.monotonic() - self._last_launch < LAUNCH_EVERY_S:
            return False
        self._last_launch = time.monotonic()
        self._drop()
        try:
            why = launch(self._port, opener=self._opener)
        except Exception as e:            # порт пропал и т. п.
            why = str(e)
        if why is None:
            log.info("uvk1: Radio Bridge запущен на рации с компьютера")
            self._app_started = time.monotonic()
            self._launched = True
            return True
        log.warning("uvk1: не удалось запустить приложение на рации: %s — запустите его в меню "
                    "приложений (F, 7)", why)
        return False

    def _drop(self) -> None:
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        self._ptt = False
        self.state = None
        if self._session:
            self._session = False
            self._on_link(False, "связь с рацией потеряна")

    def _session_loop(self) -> None:
        ser = self._opener(self._port)
        self._ser = ser
        self._linked = False
        time.sleep(SETTLE_S)           # первый запрос после открытия порта может потеряться
        ser.reset_input_buffer()
        parser = Parser()
        self.info = None
        deadline, next_hello = time.monotonic() + HELLO_TIMEOUT_S, 0.0
        while self.info is None:       # рукопожатие: HELLO, пока не придёт INFO
            if self._stop.is_set():
                return
            if self._tune_to is not None:          # частоту меняют и без запущенного приложения
                raise _Retune
            now = time.monotonic()
            if now >= deadline:
                raise NoApp(f"{self._port}: рация не отвечает — на ней запущено "
                            "приложение Radio Bridge?")
            if now >= next_hello:
                self._send(command(HELLO))
                next_hello = now + HELLO_S
            self._flush(ser)
            self._pump(ser, parser, HELLO_S, lambda: self.info is not None)
        cfg = self._cfg
        flags = (SET_SPK if cfg.uvk1_spk else 0) | (SET_NOLOCAL if cfg.uvk1_no_local_ptt else 0)
        self._send(command(SET, struct.pack("<BH", flags, int(cfg.tx_tot_s))))
        self._send(command(STREAM, b"\x01"))
        self._send(command(PTT, b"\x00"))      # снять блокировку, если рация видела обрыв
        self._ptt = False
        self._last_frame = time.monotonic()
        self._session = True
        self._linked = True
        v = self.info.version
        stack = f" (стек: не меньше {self.info.stack_free} Б свободно)" if self.info.stack_free else ""
        self._on_link(True, f"Radio Bridge {v >> 4}.{v & 15} на {self._port}{stack}")
        # Приложение поднимает флаг по любому сбросу от таймера — в том числе за обычным
        # выходом. Но зависание прошивка снимает сама, возвращая в приложение: запускать
        # кнопками приходится только после выхода.
        self.recovered = self.info.recovered and not self._launched
        self._launched = False
        if self.info.recovered:
            if self.recovered:
                log.warning("uvk1: рация перезагрузилась: прошлое зависание снял сторожевой таймер")
            else:
                log.info("uvk1: рация перезагружена после выхода из приложения (сторожевой таймер)")
        last_alive, audio_mark = 0.0, self._audio_seen
        while not self._stop.is_set():
            if self._tune_to is not None:          # хост меняет частоту: выйти из приложения
                self._send(command(EXIT))
                self._flush(ser)
                raise _Retune
            if self._tune_freq is not None and self.state is not None:
                self._report_tune()                # приложение запущено после набора — сверить VFO
            self._flush(ser)
            now = time.monotonic()
            if now - last_alive >= ALIVE_S:
                self._send(command(ALIVE))
                last_alive = now
                if self._audio_seen == audio_mark:   # рация гасит поток после сбоя — попросить снова
                    self._send(command(STREAM, b"\x01"))
                audio_mark = self._audio_seen
            if now - self._last_frame > SILENT_S:
                raise LinkError("рация замолчала")
            self._pump(ser, parser, 0.05)

    def _flush(self, ser) -> None:
        while True:
            try:
                data = self._req.get_nowait()
            except queue.Empty:
                return
            if data is not None:
                ser.write(data)

    def _pump(self, ser, parser: Parser, seconds: float, done=None) -> None:
        """Читать и разбирать около `seconds`, пока не скажут стоп или `done()`."""
        end = time.monotonic() + seconds
        while not self._stop.is_set():
            n = ser.in_waiting
            self._dispatch(parser, ser.read(n if n else 1))
            if time.monotonic() >= end or (done is not None and done()):
                return

    def _dispatch(self, parser: Parser, data: bytes) -> None:
        if not data:
            return
        for f in parser.feed(data):
            self._last_frame = time.monotonic()
            if isinstance(f, Audio):
                self._audio_seen += 1
                self._on_audio(f.samples())
            elif f.type == STATE:
                self.state = parse_state(f.payload)
                self._on_state(self.state)
            elif f.type == INFO:
                self.info = parse_info(f.payload)


class Jitter:
    """Буфер дрожания приёма: отсчёты рации → кадры движка по 20 мс."""

    def __init__(self) -> None:
        self._buf = np.zeros(0, dtype=np.float32)

    def put(self, samples: np.ndarray) -> None:
        self._buf = np.concatenate([self._buf, samples])

    def take(self, n: int) -> np.ndarray:
        if len(self._buf) > n * JITTER_MAX_FRAMES:   # рация ушла вперёд: догоняем одним скачком
            self._buf = self._buf[len(self._buf) - n * 2:]
        out, self._buf = self._buf[:n], self._buf[n:]
        if len(out) < n:
            out = np.concatenate([out, np.zeros(n - len(out), dtype=np.float32)])
        return out


class TxPipe:
    """Выход на звуковуху: 8 кГц движка → частота устройства. Буфер держит
    TX_TARGET_MS и подстраивает число отсчётов под часы звуковухи."""

    def __init__(self, rate: int, target_ms: int = TX_TARGET_MS):
        self.rate = rate
        self.target = rate * target_ms // 1000
        self.underruns = 0
        self._buf = np.zeros(0, dtype=np.float32)
        self._prev = 0.0

    def prefill(self) -> None:
        self._buf = np.zeros(self.target, dtype=np.float32)

    def feed(self, frame: np.ndarray) -> None:
        frame = np.asarray(frame, dtype=np.float32)
        n0 = round(len(frame) * self.rate / RATE)
        n = int(round(n0 - TX_DRIFT_GAIN * (len(self._buf) - self.target)))
        n = max(n0 - 4, min(n0 + 4, n))
        p = np.arange(n) * (len(frame) / n)     # координата 0 — последний отсчёт прошлого кадра
        j = p.astype(np.int64)
        f = (p - j).astype(np.float32)
        last = len(frame) - 1
        lo = np.where(j >= 1, frame[np.clip(j - 1, 0, last)], self._prev)
        hi = frame[np.clip(j, 0, last)]
        self._prev = float(frame[last])
        self._buf = np.concatenate([self._buf, lo + (hi - lo) * f])

    def pull(self, n: int) -> np.ndarray:
        out, self._buf = self._buf[:n], self._buf[n:]
        if len(out) < n:
            self.underruns += 1
            out = np.concatenate([out, np.zeros(n - len(out), dtype=np.float32)])
        return out


class SoundCardSink:
    """Вывод звука в эфир: выход звуковой карты хоста → микрофонный вход K-разъёма."""

    def __init__(self, spec: str, rate: int, channels: int):
        self._spec, self._rate, self._channels = spec, rate, channels
        self.pipe: TxPipe | None = None
        self.stream = None

    def open(self) -> None:
        import sounddevice as sd
        dev = self._spec or None
        info = sd.query_devices(dev, "output")
        rate = self._rate or int(info["default_samplerate"])
        channels = self._channels or min(2, info["max_output_channels"])
        self.pipe = TxPipe(rate)
        self.pipe.prefill()
        # Буфер потока — чистое запаздывание голоса: от дрожания защищает TxPipe, а не
        # PortAudio, поэтому просим самую короткую задержку.
        self.stream = sd.OutputStream(
            samplerate=rate, blocksize=0, channels=channels, dtype="float32",
            device=dev, callback=self._callback, latency="low",
        )
        self.stream.start()
        log.info("uvk1: вывод в эфир — «%s» @ %d Гц, %d кн.", info["name"], rate, channels)

    def _callback(self, outdata, frames, time_info, status) -> None:
        outdata[:] = self.pipe.pull(frames)[:, None]

    def feed(self, frame: np.ndarray) -> None:
        self.pipe.feed(frame)

    def close(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None


class Uvk1Backend:
    def __init__(self, engine: Engine, notify: Callable[[], None], cfg: Config, port: str,
                 tx_spec: str | None, dry_run: bool, data_dir, link: RadioLink | None = None,
                 sink=None, opener: Callable[[str], object] | None = None):
        self.engine, self.notify, self.cfg = engine, notify, cfg
        self.link = link or RadioLink(port, cfg, self._on_audio, self._on_state, self._on_link, opener)
        self.sink = sink or (SoundCardSink(tx_spec, cfg.uvk1_tx_rate, cfg.uvk1_tx_channels)
                             if tx_spec else None)
        self.recorder = TxRecorder(data_dir) if dry_run else None
        self.dry_run = dry_run
        self._jitter = Jitter()
        self._ptt = False
        self._task: asyncio.Task | None = None
        self.connected = False

    async def start(self) -> None:
        if self.sink is not None:
            await asyncio.to_thread(self.sink.open)
        self.link.start()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        await asyncio.to_thread(self.link.stop)
        if self.sink is not None:
            await asyncio.to_thread(self.sink.close)
        if self.recorder is not None:
            self.recorder.close()

    # ---- такт движка -------------------------------------------------------
    async def _run(self) -> None:
        period = FRAME_MS / 1000
        next_t = time.monotonic()
        while True:
            self._tick()
            next_t += period
            await asyncio.sleep(max(0.0, next_t - time.monotonic()))

    def _tick(self) -> None:
        out = self.engine.process(self._jitter.take(FRAME))
        self.notify()
        want = self.engine.tx_state in TX_ACTIVE
        if want != self._ptt:
            self._ptt = want
            self.link.set_ptt(want)
        if self.sink is not None:
            self.sink.feed(SILENCE if self.dry_run else out)   # сухой режим: в эфир — тишина, голос — в WAV
        if self.recorder is not None:
            self.recorder.feed(out, want)

    async def tune(self, mhz_value: float) -> dict:
        """Сменить частоту VFO с компьютера (PROTOCOL.md §5): около 15 с, рация перезагружается.
        Результат для клиента: {"ok": bool, "text": str}."""
        if self.engine.tx_state in TX_ACTIVE:
            return {"ok": False, "text": "нельзя менять частоту во время передачи"}
        return await asyncio.to_thread(self.link.tune_sync, int(round(mhz_value * 1e6)))

    # ---- из потока порта ---------------------------------------------------
    def _on_audio(self, samples: np.ndarray) -> None:
        self._jitter.put((samples - 2048.0) * (1.0 / 2048.0))

    def _on_state(self, st: RadioState) -> None:
        self.engine.set_squelch(st.squelch if self.cfg.squelch == "radio" else None)
        self.engine.set_radio({
            "connected": True, "armed": st.armed, "locked": st.locked, "tx_on": st.tx_on,
            "local_ptt": st.local_ptt, "squelch": st.squelch, "rssi_dbm": st.rssi_dbm,
            "rx_mhz": st.rx_freq / 1e5, "tx_mhz": st.tx_freq / 1e5, "tx_s": st.tx_s,
            "reason": REASONS.get(st.reason, st.reason), "lost": st.lost + st.timeouts,
            "recovered": self.link.recovered,
            "stack_free": int(self.link.info.stack_free) if self.link.info else 0,
        })
        if st.reason == WHY_TOT and self.engine.tx_state in TX_ACTIVE:
            self.engine.radio_tot()   # рация ушла в TOT — хосту незачем продолжать

    def _on_link(self, up: bool, text: str) -> None:
        self.connected = up
        (log.info if up else log.warning)("uvk1: %s", text)
        self._ptt = False
        if not up:
            self.engine.set_squelch(None)
            self.engine.client_gone()   # рации нет — передача прекращается
        self.engine.set_radio({"connected": up})


def parse_spec(spec: str, cfg: Config) -> tuple[str, str | None]:
    """`uvk1`, `uvk1:порт`, `uvk1:порт,выход`, `uvk1:,выход` → (порт, вывод; None — без вывода)."""
    parts = spec.split(":", 1)[1].split(",") if ":" in spec else []
    port = parts[0] if parts and parts[0] else cfg.uvk1_port
    if len(parts) > 1:
        tx = parts[1].strip()
        return port, (None if tx == "-" else tx)
    return port, (cfg.uvk1_tx_device or None)
