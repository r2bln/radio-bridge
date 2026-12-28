"""Движок с настоящим PTT (tx_mode=ptt), шумоподавителем рации и её статусом."""
import numpy as np
import pytest

from radio_bridge import FRAME
from radio_bridge.engine import LOCKED, VOICE, Engine

from test_engine import VOICE_FRAME, kinds, loud, make, QUIET


def test_ptt_mode_wake_is_silence_then_voice():
    e = make(tx_mode="ptt")
    e.ptt_down()
    for _ in range(5):               # 100 мс разгона передатчика — тишина, голос копится
        e.push_voice(VOICE_FRAME)
        assert not e.process(QUIET).any()
    out = e.process(QUIET)           # шестой кадр: переход в VOICE и голос из очереди
    assert e.tx_state == VOICE and np.max(np.abs(out)) > 0.1


def test_ptt_mode_never_emits_tone():
    e = make(tx_mode="ptt", vox_tone_dbfs=0)
    e.ptt_down()
    for _ in range(3):
        e.process(QUIET)
    assert all(not ev.kind == "rx" for ev in e.drain_events())


def test_radio_squelch_gates_rx():
    e = make(squelch="radio", rx_preroll_ms=0, rx_hang_ms=20)
    e.set_squelch(False)
    for _ in range(10):
        e.process(loud(-10))         # громко, но шумоподавитель закрыт
    assert not e.rx_open and not kinds(e.drain_events(), "rx")
    e.set_squelch(True)
    e.process(QUIET)                # тихо, но шумоподавитель открыт: кадр приёма уходит
    assert e.rx_open and len(kinds(e.drain_events(), "rx")) >= 1
    e.set_squelch(False)
    e.process(loud(-10))            # громко, но шумоподавитель закрыл
    e.process(loud(-10))
    assert not e.rx_open and len(kinds(e.drain_events(), "rx")) <= 1   # последний открытый кадр


def test_squelch_falls_back_to_level_without_radio():
    e = make(squelch="radio", rx_hang_ms=20)
    e.process(loud(-10))
    assert e.rx_open                # рация ничего не сказала — решает уровень
    e.set_squelch(False)
    e.process(loud(-10))
    assert not e.rx_open


def test_level_mode_ignores_radio_squelch():
    e = make(squelch="level")
    e.set_squelch(True)
    e.process(QUIET)
    assert not e.rx_open


def test_radio_status_rides_level_events():
    e = make()
    e.set_radio({"connected": True, "armed": True, "rssi_dbm": -95})
    e.process(QUIET)
    ev = kinds(e.drain_events(), "level")
    assert ev and ev[0].data["radio"] == {"connected": True, "armed": True, "rssi_dbm": -95}
    e.set_radio(None)
    for _ in range(6):              # level уходит раз в 5 кадров
        e.process(QUIET)
    assert "radio" not in kinds(e.drain_events(), "level")[0].data


def test_radio_tot_locks_until_ptt_up():
    e = make()
    e.ptt_down()
    e.push_voice(VOICE_FRAME)
    e.process(QUIET)
    e.radio_tot()
    assert e.tx_state == LOCKED and not e.process(QUIET).any()
    ev = kinds(e.drain_events(), "tot_expired")
    assert ev and ev[0].data["source"] == "radio"
    e.radio_tot()                    # в LOCKED — повтор ничего не меняет
    assert e.tx_state == LOCKED and not kinds(e.drain_events(), "tot_expired")
    e.ptt_up()
    assert e.tx_state != LOCKED
