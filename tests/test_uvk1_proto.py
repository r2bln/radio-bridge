"""Кадры протокола overlay-приложения Radio Bridge на рации (radio_app/PROTOCOL.md)."""
import struct

import numpy as np

from radio_bridge import uvk1_proto as P


def test_command_frames():
    assert P.command(P.HELLO) == b"\xab\xcd\x01\x00\x01"
    assert P.command(P.PTT, b"\x01") == b"\xab\xcd\x10\x01\x01\x12"     # 0x10 + 1 + 1
    assert P.set_command(180) == b"\xab\xcd\x13\x03\x00\xb4\x00\xca"     # TOT 180, без флагов
    assert P.set_command(10, spk=True, no_local_ptt=True) == bytes.fromhex("ab cd 13 03 03 0a 00 23")


def test_parser_byte_by_byte_through_garbage():
    stream = (b"\x00junk" + P.command(P.HELLO)
              + P.audio_frame(np.arange(64), 700, fill=9, restart=True)
              + P.command(P.STATE, bytes(16)) + b"\x55\xaa\xab")
    for cut in range(len(stream) + 1):
        p = P.Parser()
        got = list(p.feed(stream[:cut])) + list(p.feed(stream[cut:]))
        assert [type(f) for f in got] == [P.Cmd, P.Audio, P.Cmd]
        assert got[0].type == P.HELLO and got[2].type == P.STATE
        assert got[1].index == 700 and got[1].fill == 9 and got[1].restart and got[1].n == 64
    p = P.Parser()
    got = []
    for b in stream:
        got += list(p.feed(bytes([b])))
    assert len(got) == 3


def test_parser_drops_bad_sum_and_waits_for_header():
    bad = bytearray(P.command(P.HELLO))
    bad[-1] ^= 1
    alive = P.command(P.ALIVE)
    p = P.Parser()
    assert [f.type for f in p.feed(bytes(bad) + alive)] == [P.ALIVE]
    assert list(p.feed(b"\xab")) == []                 # начало заголовка ждёт продолжения
    assert [f.type for f in p.feed(b"\xcd\x11\x00\x11")] == [P.ALIVE]
    bad_audio = bytearray(P.audio_frame(np.zeros(32), 0))
    bad_audio[-1] ^= 0x80
    assert [f.type for f in P.Parser().feed(bytes(bad_audio) + alive)] == [P.ALIVE]


def test_audio_samples_roundtrip():
    s = np.arange(32) * 130
    (a,) = P.Parser().feed(P.audio_frame(s, 0x1234, fill=250, restart=True))
    assert a.restart and a.index == 0x1234 and a.fill == 250 and a.n == 32
    assert np.array_equal(a.samples(), s)
    assert P.unpack12(P.pack12([0, 1, 4095, 2048])).tolist() == [0, 1, 4095, 2048]
    f = P.audio_frame(np.zeros(8), 1)
    p = P.Parser()
    assert list(p.feed(f[:9])) == []                  # кадр не весь — ждёт
    assert len(list(p.feed(f[9:]))) == 1


def test_state_and_info():
    payload = struct.pack("<BBBBHIIBB", P.S_TX_ON | P.S_ARMED | P.S_SQL, P.WHY_TOT, 0, 65, 12,
                          14550000, 43350000, 3, 4)
    (cmd,) = P.Parser().feed(P.command(P.STATE, payload))
    st = P.parse_state(cmd.payload)
    assert st.tx_on and st.armed and st.squelch and not st.locked and not st.host
    assert not st.ptt_req and not st.tone and not st.local_ptt
    assert (st.reason, st.rssi_dbm, st.tx_s) == (P.WHY_TOT, -95, 12)
    assert st.rx_freq == 14550000 and st.tx_freq == 43350000   # единицы по 10 Гц
    assert (st.lost, st.timeouts) == (3, 4)

    info = P.parse_info(struct.pack("<BBBBHH", 0x10, 8, 32, P.S_ARMED | P.SET_SPK, 180, 512))
    assert (info.version, info.rate, info.n, info.tot_s, info.ring) == (16, 8, 32, 180, 512)
    assert info.armed and info.spk and not info.tone_required and not info.no_local_ptt
    assert not info.recovered and info.stack_free == 0          # INFO без хвоста (рация до 1.1)

    # байт 8: бит 0 — сброс от сторожевого таймера, биты 1–7 — наименьший свободный стек порциями по 64 Б
    tail = P.parse_info(struct.pack("<BBBBHHB", 0x12, 8, 32, 0, 180, 512, 0x4B))
    assert tail.recovered and tail.stack_free == 37 * 64
