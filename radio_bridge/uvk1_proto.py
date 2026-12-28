"""Кадры протокола overlay-приложения Radio Bridge на рации (radio_app/PROTOCOL.md).

Команды в обе стороны: `AB CD | type | len | payload[len] | sum`, где sum —
8-битная сумма type, len и payload. Звук с рации: `A5 5A | cfg | n | index u16
LE | fill | payload | sum`, отсчёты по 12 бит, 3 байта на 2 отсчёта.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Iterator

import numpy as np

SYNC = b"\xab\xcd"
AUDIO_SYNC = b"\xa5\x5a"
MAX_PAYLOAD = 64

# хост → рация; EXIT — с версии приложения 1.3
HELLO, PTT, ALIVE, STREAM, SET, EXIT = 0x01, 0x10, 0x11, 0x12, 0x13, 0x14
# рация → хост
INFO, STATE = 0x81, 0x82

# флаги STATE
S_PTT_REQ = 0x01    # просят передачу: хост или кнопка
S_TX_ON = 0x02      # передатчик включён
S_ARMED = 0x04
S_SQL = 0x08        # приём: шумоподавитель открыт (и тон, если VFO с тоном)
S_TONE = 0x10       # найден CTCSS/DCS; в INFO — на VFO задан тон
S_HOST = 0x20       # рация видит кадры хоста
S_LOCAL_PTT = 0x40  # нажат аппаратный PTT
S_LOCK = 0x80       # после watchdog ждёт от хоста PTT 0

# почему рация отказала в передаче
WHY_NONE, WHY_NOT_ARMED, WHY_TX_STATE, WHY_WATCHDOG, WHY_TOT = 0, 1, 2, 3, 4
REASONS = {WHY_NONE: "ok", WHY_NOT_ARMED: "not_armed", WHY_TX_STATE: "tx_disabled",
           WHY_WATCHDOG: "watchdog", WHY_TOT: "tot"}

# флаги SET / INFO
SET_SPK = 0x01      # динамик рации включается, когда идёт приём
SET_NOLOCAL = 0x02  # не слушать аппаратный PTT

AUDIO_RESTART = 0x08  # бит cfg: первый кадр после разрыва потока

FREQ_UNIT_HZ = 10     # частоты — в единицах по 10 Гц, как в прошивке


def command(kind: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload длиннее 64 байт")
    body = bytes((kind, len(payload))) + payload
    return SYNC + body + bytes((sum(body) & 0xFF,))


def set_command(tot_s: int, spk: bool = False, no_local_ptt: bool = False) -> bytes:
    flags = (SET_SPK if spk else 0) | (SET_NOLOCAL if no_local_ptt else 0)
    return command(SET, struct.pack("<BH", flags, tot_s))


def unpack12(payload: bytes) -> np.ndarray:
    """12-битные отсчёты (0–4095 вокруг 2048) из 3-байтовых пар."""
    b = np.frombuffer(payload, dtype=np.uint8)
    b = b[: len(b) // 3 * 3]
    lo, mid, hi = (b[i::3].astype(np.int32) for i in range(3))
    out = np.empty(len(b) // 3 * 2, dtype=np.int32)
    out[0::2] = lo | ((mid & 0x0F) << 8)
    out[1::2] = (mid >> 4) | (hi << 4)
    return out


def pack12(samples) -> bytes:
    """Обратно к unpack12 (нужно подделкам рации в тестах)."""
    a = np.asarray(samples, dtype=np.uint32) & 0x0FFF
    a = a[: len(a) // 2 * 2]
    e, o = a[0::2], a[1::2]
    out = np.empty((len(e), 3), dtype=np.uint8)
    out[:, 0] = e & 0xFF
    out[:, 1] = ((e >> 8) & 0x0F) | ((o & 0x0F) << 4)
    out[:, 2] = o >> 4
    return out.tobytes()


def audio_frame(samples, index: int, fill: int = 0, restart: bool = False) -> bytes:
    payload = pack12(samples)
    cfg = 0x04 | (AUDIO_RESTART if restart else 0)   # 12 бит
    head = bytes((0xA5, 0x5A, cfg, len(samples))) + struct.pack("<H", index & 0xFFFF) + bytes((fill,))
    body = head[2:] + payload
    return head + payload + bytes((sum(body) & 0xFF,))


@dataclass(frozen=True)
class Cmd:
    type: int
    payload: bytes


@dataclass(frozen=True)
class Audio:
    restart: bool
    index: int
    fill: int          # больше 248 — кольцо в рации переехали, отсчёты потеряны
    payload: bytes

    @property
    def n(self) -> int:
        return len(self.payload) * 2 // 3

    def samples(self) -> np.ndarray:
        return unpack12(self.payload)


@dataclass(frozen=True)
class RadioState:
    flags: int
    reason: int
    tx_code: int
    rssi_dbm: int
    tx_s: int
    rx_freq: int
    tx_freq: int
    lost: int
    timeouts: int

    @property
    def ptt_req(self) -> bool: return bool(self.flags & S_PTT_REQ)
    @property
    def tx_on(self) -> bool: return bool(self.flags & S_TX_ON)
    @property
    def armed(self) -> bool: return bool(self.flags & S_ARMED)
    @property
    def squelch(self) -> bool: return bool(self.flags & S_SQL)
    @property
    def tone(self) -> bool: return bool(self.flags & S_TONE)
    @property
    def host(self) -> bool: return bool(self.flags & S_HOST)
    @property
    def local_ptt(self) -> bool: return bool(self.flags & S_LOCAL_PTT)
    @property
    def locked(self) -> bool: return bool(self.flags & S_LOCK)


@dataclass(frozen=True)
class RadioInfo:
    version: int       # 0x12 = 1.2
    rate: int          # кГц
    n: int             # отсчётов в кадре звука
    armed: bool
    tone_required: bool
    spk: bool
    no_local_ptt: bool
    tot_s: int
    ring: int
    recovered: bool = False   # рацию перезагрузил сторожевой таймер (с версии 1.1)
    stack_free: int = 0       # наименьший свободный стек рации, байт (с версии 1.2; 0 — не сообщает)


def parse_state(p: bytes) -> RadioState:
    """flags, reason, txCode, rssi (dBm+160), tx_s u16, rx u32, tx u32, lost, timeouts."""
    flags, reason, code, rssi, tx_s, rx, tx, lost, to = struct.unpack_from("<BBBBHIIBB", p)
    return RadioState(flags, reason, code, rssi - 160, tx_s, rx, tx, lost, to)


def parse_info(p: bytes) -> RadioInfo:
    ver, rate, n, flags, tot, ring = struct.unpack_from("<BBBBHH", p)
    tail = p[8] if len(p) >= 9 else 0          # бит 0 — сброс от таймера; биты 1–7 — стек порциями по 64 Б
    return RadioInfo(ver, rate, n, bool(flags & S_ARMED), bool(flags & S_TONE),
                     bool(flags & SET_SPK), bool(flags & SET_NOLOCAL), tot, ring,
                     bool(tail & 1), (tail >> 1) * 64)


_BAD = object()


class Parser:
    """Разбирает поток байтов от рации. Мусор между кадрами и кадры с неверной
    суммой отбрасывает; недошедший кадр ждёт в буфере."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> Iterator[Cmd | Audio]:
        self._buf += data
        buf = self._buf
        pos = 0
        while True:
            c, a = buf.find(SYNC, pos), buf.find(AUDIO_SYNC, pos)
            found = [i for i in (c, a) if i >= 0]
            if not found:
                # начала кадра нет: всё уходит, кроме, возможно, первого байта заголовка
                pos = len(buf) - 1 if pos < len(buf) and buf[-1] in (0xAB, 0xA5) else len(buf)
                break
            pos = min(found)
            frame, end = self._parse(pos)
            if frame is _BAD:
                pos += 2
                continue
            if frame is None:
                break
            yield frame
            pos = end
        del buf[:pos]

    def _parse(self, pos: int):
        buf = self._buf
        if buf[pos] == 0xA5:
            if len(buf) - pos < 7:
                return None, 0
            n = buf[pos + 3]
            size = (n + 1) // 2 * 3
            end = pos + 7 + size + 1
            if n == 0 or n > 64:       # до 64 отсчётов = 96 байт
                return _BAD, 0
            if len(buf) < end:
                return None, 0
            if sum(buf[pos + 2:end - 1]) & 0xFF != buf[end - 1]:
                return _BAD, 0
            index = buf[pos + 4] | (buf[pos + 5] << 8)
            return Audio(bool(buf[pos + 2] & AUDIO_RESTART), index, buf[pos + 6], bytes(buf[pos + 7:end - 1])), end
        if len(buf) - pos < 4:
            return None, 0
        kind, length = buf[pos + 2], buf[pos + 3]
        if length > MAX_PAYLOAD:
            return _BAD, 0
        end = pos + 5 + length
        if len(buf) < end:
            return None, 0
        if (kind + length + sum(buf[pos + 4:end - 1])) & 0xFF != buf[end - 1]:
            return _BAD, 0
        return Cmd(kind, bytes(buf[pos + 4:end - 1])), end
