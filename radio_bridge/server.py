"""HTTP(S) + WebSocket: отдаёт страницу клиента и гоняет звук/PTT (протокол — docs/SPEC.md §6)."""
import asyncio
import base64
import binascii
import json
import logging
from pathlib import Path

import numpy as np
from aiohttp import WSCloseCode, WSMsgType, web

from . import FRAME, FRAME_MS, PROTOCOL_VERSION, RATE, __version__, sstv
from .audio import make_backend
from .config import Config
from .engine import Engine

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
CLOSE_BUSY = 4001

ENGINE = web.AppKey("engine", Engine)
CONFIG = web.AppKey("config", Config)


class Hub:
    """Единственный клиент + перекачка событий движка в его WebSocket."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.backend = None             # звуковой бэкенд: у uvk1 есть смена частоты (tune)
        self.ws: web.WebSocketResponse | None = None
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()

    def notify(self) -> None:
        """Зовётся из звукового потока после каждого кадра."""
        self._loop.call_soon_threadsafe(self._wake.set)

    async def pump(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            events = self.engine.drain_events()
            ws = self.ws
            if ws is None or ws.closed:
                continue
            try:
                for ev in events:
                    if ev.kind == "rx":
                        await ws.send_bytes(ev.data)
                    else:
                        await ws.send_str(json.dumps({"type": ev.kind, **(ev.data or {})}))
            except (ConnectionResetError, RuntimeError) as e:
                log.info("отправка клиенту не удалась: %s", e)


HUB = web.AppKey("hub", Hub)


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    app = request.app
    hub, engine, cfg = app[HUB], app[ENGINE], app[CONFIG]
    ws = web.WebSocketResponse(heartbeat=5.0, max_msg_size=2 * 1024 * 1024)  # картинка SSTV ~330 КБ
    await ws.prepare(request)
    peer = request.remote
    if hub.ws is not None and not hub.ws.closed:
        log.info("отказ %s: станция занята", peer)
        await ws.close(code=CLOSE_BUSY, message=b"busy")
        return ws

    hub.ws = ws
    log.info("клиент подключился: %s", peer)
    await ws.send_str(json.dumps({
        "type": "hello", "version": PROTOCOL_VERSION, "server": __version__,
        "tot_s": cfg.tx_tot_s, "rate": RATE, "frame_ms": FRAME_MS,
        "tx_mode": cfg.tx_mode, "radio": spec_is_radio(cfg),
        "sstv_modes": [{"name": m.name, "title": m.title, "width": m.width, "height": m.height}
                       for m in sstv.MODES.values()],
    }))
    await ws.send_str(json.dumps({"type": "state", **engine.snapshot()}))
    tuning: asyncio.Task | None = None
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if len(msg.data) == FRAME:
                    engine.push_voice(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                kind = data.get("type")
                if kind == "ptt":
                    if data.get("state") == "down":
                        engine.ptt_down()
                    elif data.get("state") == "up":
                        engine.ptt_up()
                elif kind == "freq":
                    if tuning is not None and not tuning.done():
                        await ws.send_str(json.dumps({"type": "tuned", "ok": False,
                                                      "text": "частота уже меняется"}))
                    else:
                        tuning = asyncio.create_task(tune_frequency(ws, hub.backend, data))
                elif kind == "sstv":
                    err = await start_sstv(engine, cfg, data)
                    if err:
                        await ws.send_str(json.dumps({"type": "error", "code": "sstv", "message": err}))
                elif kind == "sstv_stop":
                    engine.stop_sstv()
            elif msg.type == WSMsgType.ERROR:
                log.warning("ws ошибка: %s", ws.exception())
    finally:
        if tuning is not None:
            tuning.cancel()
        engine.client_gone()
        if hub.ws is ws:
            hub.ws = None
        log.info("клиент отключился: %s", peer)
    return ws


async def tune_frequency(ws: web.WebSocketResponse, backend, data: dict) -> None:
    """Смена частоты VFO на рации — дело долгое (рация перезагружается), поэтому не в цикле
    приёма сообщений: WebSocket, который не читают, закрывается по тайм-ауту heartbeat."""
    tune = getattr(backend, "tune", None)
    try:
        mhz_value = float(str(data.get("mhz", "")).strip().replace(",", "."))
    except ValueError:
        mhz_value = 0.0
    if tune is None:
        res = {"ok": False, "text": "частоту можно менять только на Quansheng с приложением Radio Bridge"}
    elif not 0.1 <= mhz_value <= 1000.0:
        res = {"ok": False, "text": "частота — число в мегагерцах, например 433.500"}
    else:
        log.info("частота: просят %.6f МГц", mhz_value)
        res = await tune(mhz_value)
        log.info("частота: %s", res["text"])
    try:
        await ws.send_str(json.dumps({"type": "tuned", "mhz": mhz_value, **res}))
    except (ConnectionResetError, RuntimeError) as e:      # клиент ушёл, не дождавшись
        log.info("ответ о частоте не отправлен: %s", e)


async def start_sstv(engine: Engine, cfg: Config, data: dict) -> str | None:
    mode = sstv.MODES.get(data.get("mode", ""))
    if mode is None:
        return "неизвестный режим SSTV"
    try:
        raw = base64.b64decode(data.get("rgb", ""), validate=True)
    except (binascii.Error, ValueError):
        return "картинка повреждена"
    if len(raw) != mode.width * mode.height * 3:
        return f"{mode.title}: нужна картинка {mode.width}×{mode.height}"
    rgb = np.frombuffer(raw, dtype=np.uint8).reshape(mode.height, mode.width, 3)
    samples = await asyncio.to_thread(sstv.encode, mode.name, rgb, cfg.sstv_dbfs)
    err = engine.start_sstv(samples, mode.name)
    if err is None:
        log.info("SSTV %s: %.1f с", mode.title, len(samples) / RATE)
    return err


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC / "index.html")


def spec_is_radio(cfg: Config) -> bool:
    """Станция на приложении Radio Bridge: клиент покажет её статус (арминг, уровень)."""
    return cfg.audio_device == "uvk1" or cfg.audio_device.startswith("uvk1:")


def build_app(cfg: Config) -> web.Application:
    app = web.Application()
    app[CONFIG] = cfg
    app[ENGINE] = Engine(cfg)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_static("/static/", STATIC)

    async def lifecycle(app: web.Application):
        hub = Hub(app[ENGINE])
        app[HUB] = hub
        backend = make_backend(cfg, app[ENGINE], hub.notify)
        hub.backend = backend
        pump = asyncio.create_task(hub.pump())
        await backend.start()
        yield
        hub.backend = None
        await backend.stop()
        pump.cancel()
        if hub.ws is not None:
            await hub.ws.close(code=WSCloseCode.GOING_AWAY, message=b"shutdown")

    app.cleanup_ctx.append(lifecycle)
    return app
