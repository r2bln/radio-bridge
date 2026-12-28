"""Приложение рации (radio_app/radiobridge_app.c) на симуляторе: гоняем тот же
код, что едет в рацию. Нужно дерево прошивки (tools/build-app.sh кладёт его в
.build/firmware; или RADIO_BRIDGE_FW=...) и gcc — без них тест пропускается.

Симулятор (tests/radio_sim/sim_main.c) читает расписание и ведёт виртуальное
время; здесь расписание собирается, а журнал его записей в USB разбирается тем
же Parser-ом, что работает с настоящей рацией.
"""
import os
import shutil
import struct
import subprocess

import pytest

from radio_bridge import uvk1_proto as P

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# kinds расписания — как в sim_main.c
K_SERIAL, K_KEY, K_SQL, K_DTR, K_TXSTATE, K_RSSI, K_STALL, K_END, K_RCCCSR, K_FWSTALL = range(10)
KEY_EXIT, KEY_F, KEY_PTT, KEY_NONE = 13, 15, 16, 19
SQL_FOUND, SQL_LOST, CTCSS_FOUND, CTCSS_LOST = 0x08, 0x04, 0x80, 0x40
CFG_SPK = 0x02                          # бит динамика в сохранённом конфиге приложения
ON, OFF = P.command(P.PTT, b"\x01"), P.command(P.PTT, b"\x00")
ARM = [(100, K_KEY, bytes([KEY_F])), (3300, K_KEY, bytes([KEY_NONE]))]   # F держать 3,2 с


@pytest.fixture(scope="session")
def sim(tmp_path_factory):
    fw = os.environ.get("RADIO_BRIDGE_FW") or os.path.join(ROOT, ".build", "firmware")
    apps = os.path.join(fw, "App", "apps")
    if not os.path.isfile(os.path.join(apps, "app_api.h")) or not shutil.which("gcc"):
        pytest.skip("нет дерева прошивки (tools/build-app.sh) или gcc")
    appdir = os.path.join(apps, "radiobridge")
    os.makedirs(appdir, exist_ok=True)       # приложение включает ../app_api.h
    exe = tmp_path_factory.mktemp("radiobridge") / "sim"
    # _Static_assert пуст: смещения в app_api.h верны для 32-битных указателей рации
    subprocess.run(
        ["gcc", "-std=gnu11", "-O1", "-Wall", "-Wextra", "-Werror", "-DHOST_TEST",
         "-D_Static_assert(...)=", "-I", apps,
         "-I", appdir, os.path.join(ROOT, "radio_app", "radiobridge_app.c"),
         os.path.join(ROOT, "tests", "radio_sim", "sim_main.c"), "-o", str(exe)],
        check=True,
    )
    return str(exe)


def run(sim, script, end_ms):
    """Прогон: расписание → (записи в USB [(t, ok, байты)], события [[t, имя, арг]]])."""
    buf = b"".join(struct.pack("<IBB", t, kind, len(p)) + bytes(p) for t, kind, p in script)
    buf += struct.pack("<IBBI", end_ms, K_END, 4, end_ms)
    proc = subprocess.run([sim], input=buf, capture_output=True, timeout=120, check=True)
    writes, out, off = [], proc.stdout, 0
    while off < len(out):
        t, ok, n = struct.unpack_from("<IBB", out, off)
        off += 6
        writes.append((t, bool(ok), out[off:off + n]))
        off += n
    events = [line.split() for line in proc.stderr.decode().splitlines()]
    return writes, events


def frames(writes):
    """[(t, кадр)] из удачных записей: каждая запись — ровно один кадр."""
    return [(t, f) for t, ok, w in writes if ok for f in P.Parser().feed(w)]


def states(fr):
    return [(t, P.parse_state(f.payload)) for t, f in fr
            if isinstance(f, P.Cmd) and f.type == P.STATE]


def audio(fr):
    return [(t, f) for t, f in fr if isinstance(f, P.Audio)]


def at(seq, t):
    """Элемент [(t, значение)], действовавший в момент t."""
    cur = None
    for ts, v in seq:
        if ts > t:
            break
        cur = v
    return cur


def event_times(events, name):
    return [int(e[0]) for e in events if e[1] == name]


def cmd(t, data, kind=K_SERIAL):
    return (t, kind, data)


def armed_with_host(*script):
    return ARM + [cmd(3400, P.command(P.HELLO))] + list(script)


def test_hello_and_audio_stream(sim):
    writes, events = run(sim, [cmd(100, P.command(P.HELLO))], end_ms=1500)
    fr = frames(writes)
    infos = [(t, f) for t, f in fr if isinstance(f, P.Cmd) and f.type == P.INFO]
    assert len(infos) == 1 and 100 <= infos[0][0] <= 130
    info = P.parse_info(infos[0][1].payload)
    assert (info.version, info.rate, info.n, info.tot_s) == (0x13, 8, 32, 180)
    assert (info.ring, info.recovered, info.stack_free) == (512, False, 2368)   # водяной знак стека 2400 >> 6 = 37 порций
    assert not info.armed and not info.tone_required

    au = audio(fr)
    assert au and au[0][1].restart            # первый кадр потока — с признаком разрыва
    assert all(f.n == 32 for _, f in au)
    # 8 кГц, по 32 отсчёта: кадр каждые 4 мс
    span = au[-1][0] - au[300][0]
    assert abs((len(au) - 300) / span - 0.25) < 0.005
    # отсчёты — пила симулятора: подряд, без дыр
    prev = None
    for _, f in au:
        s = f.samples()
        if prev is not None and not f.restart:
            assert int(s[0]) == (prev + 1) & 0xFFF
        assert all(int(b) == (int(a) + 1) & 0xFFF for a, b in zip(s, s[1:]))
        prev = int(s[-1])

    st = states(fr)
    assert st[0][0] <= 60 and not at(st, 90).host   # статус ушёл сразу; хоста ещё не было
    s = at(st, 1400)
    assert s.host and not s.tx_on and not s.armed and s.rssi_dbm == -95
    assert s.rx_freq == 14550000 and s.reason == P.WHY_NONE   # 145.500 МГц
    # STATE идёт и без событий: каждые 200 мс
    assert 5 <= len([1 for t, _ in st if t >= 400]) <= 8
    assert event_times(events, "TX_ON") == []
    assert event_times(events, "LCD")[0] <= 60    # экран нарисован сразу


def test_ptt_without_arming_is_refused(sim):
    writes, events = run(sim, [cmd(100, P.command(P.HELLO)), cmd(300, ON)], end_ms=1000)
    assert event_times(events, "TX_ON") == []
    s = at(states(frames(writes)), 999)
    assert s.reason == P.WHY_NOT_ARMED and not s.ptt_req and not s.tx_on


def test_armed_by_key_then_host_ptt(sim):
    writes, events = run(sim, armed_with_host(cmd(4000, ON), cmd(5000, OFF)), end_ms=5300)
    tx_on, tx_off = event_times(events, "TX_ON"), event_times(events, "TX_OFF")
    assert len(tx_on) == 1 and 4060 <= tx_on[0] <= 4110     # после разгона TX_DELAY_MS
    assert len(tx_off) == 1 and 5000 <= tx_off[0] <= 5030
    st = states(frames(writes))
    assert at(st, 4200).tx_on and at(st, 4200).ptt_req and at(st, 4200).armed
    assert not at(st, 5100).tx_on and at(st, 5100).armed
    assert any(e[1] == "CFG" and int(e[2]) == 1 for e in events)   # арминг сохранён
    # порядок разгона: подготовка TX, только потом PA; назад — PA, потом приёмник
    names = [e[1] for e in events]
    assert names.index("TX_PREP") < names.index("TX_ON") < names.index("TX_OFF") < names.index("TX_END")
    # переключение TX не считается потерей отсчётов, но помечает разрыв потока
    restarts = [t for t, f in audio(frames(writes)) if f.restart]
    assert len(restarts) == 3
    assert all(abs(r - e) <= 10 for r, e in zip(restarts[1:], [tx_on[0], tx_off[0]]))
    assert at(states(frames(writes)), 5200).lost == 0


def test_watchdog_drops_ptt_and_locks(sim):
    alives = [cmd(t, P.command(P.ALIVE)) for t in range(3700, 4000, 500)]
    script = armed_with_host(cmd(3500, ON), *alives, cmd(6000, ON), cmd(6300, OFF), cmd(6500, ON))
    writes, events = run(sim, script, end_ms=6800)
    tx_on, tx_off = event_times(events, "TX_ON"), event_times(events, "TX_OFF")
    # последний ALIVE в 3700 → передача сорвана watchdog-ом через 1,5 с
    assert len(tx_off) == 1 and 5200 <= tx_off[0] <= 5240
    st = states(frames(writes))
    s = at(st, 5900)
    assert s.locked and s.reason == P.WHY_WATCHDOG and not s.host and not s.tx_on
    # заблокированная рация не ключит по новому PTT 1, пока хост не отпустит
    assert [t for t in tx_on if 6000 <= t < 6500] == []
    assert len(tx_on) == 2 and 6560 <= tx_on[1] <= 6610
    assert at(st, 6700).host and not at(st, 6700).locked and at(st, 6700).tx_on


def test_tot(sim):
    # хост держит связь ALIVE-ами — иначе раньше сработает watchdog
    alives = [cmd(t, P.command(P.ALIVE)) for t in range(3700, 14400, 500)]
    script = armed_with_host(cmd(3500, P.set_command(10)), cmd(4000, ON), *alives)
    writes, events = run(sim, script, end_ms=14500)
    tx_off = event_times(events, "TX_OFF")
    assert len(tx_off) == 1 and 14000 <= tx_off[0] <= 14080     # TOT считается с PA on
    s = at(states(frames(writes)), 14400)
    assert s.reason == P.WHY_TOT and not s.tx_on and not s.ptt_req and not s.locked


def test_local_ptt_needs_hold_and_arming(sim):
    # дребезг 100 мс — не нажатие
    writes, events = run(sim, armed_with_host(cmd(3500, bytes([KEY_PTT]), K_KEY),
                                              cmd(3600, bytes([KEY_NONE]), K_KEY)), end_ms=3800)
    assert event_times(events, "TX_ON") == []
    # удержание — передача (150 мс подтверждение + 60 мс разгон); отпустил — конец
    writes, events = run(sim, armed_with_host(cmd(3500, bytes([KEY_PTT]), K_KEY),
                                              cmd(4500, bytes([KEY_NONE]), K_KEY)), end_ms=4800)
    assert 3710 <= event_times(events, "TX_ON")[0] <= 3730
    tx_off = event_times(events, "TX_OFF")
    assert len(tx_off) == 1 and 4500 <= tx_off[0] <= 4530
    st = states(frames(writes))
    assert at(st, 3800).local_ptt and at(st, 3800).tx_on
    # без арминга кнопка не ключит
    writes, events = run(sim, [cmd(100, bytes([KEY_PTT]), K_KEY)], end_ms=600)
    assert event_times(events, "TX_ON") == []
    assert at(states(frames(writes)), 599).reason == P.WHY_NOT_ARMED


def test_local_ptt_can_be_disabled_from_host(sim):
    writes, events = run(sim, armed_with_host(cmd(3500, P.command(P.SET, bytes([P.SET_NOLOCAL, 180, 0]))),
                                              cmd(3600, bytes([KEY_PTT]), K_KEY)), end_ms=4000)
    assert event_times(events, "TX_ON") == []
    assert any(e[1] == "CFG" and int(e[2]) == 0x05 for e in events)


def test_tx_disabled_by_radio(sim):
    script = armed_with_host(cmd(3400, ON)) + [(100, K_TXSTATE, bytes([2]))]
    writes, events = run(sim, script, end_ms=3800)
    assert event_times(events, "TX_ON") == []
    s = at(states(frames(writes)), 3700)
    assert s.reason == P.WHY_TX_STATE and s.tx_code == 2 and not s.ptt_req


def test_squelch_and_tone_follow_radio(sim):
    script = [cmd(300, bytes([SQL_FOUND]), K_SQL), cmd(500, bytes([SQL_LOST]), K_SQL),
              cmd(700, bytes([CTCSS_FOUND]), K_SQL)]
    writes, events = run(sim, script, end_ms=900)
    st = states(frames(writes))
    assert not at(st, 290).squelch and at(st, 310).squelch and not at(st, 510).squelch
    assert not at(st, 690).tone and at(st, 710).tone
    # STATE уходит сразу по событию, не через 200 мс
    assert any(300 <= t <= 310 for t, _ in st) and any(500 <= t <= 510 for t, _ in st)


def test_no_host_no_audio(sim):
    writes, events = run(sim, [cmd(0, b"\x00", K_DTR), cmd(200, P.command(P.HELLO))], end_ms=900)
    assert not any(ok for _, ok, _ in writes)
    assert audio(frames(writes)) == []


def test_stream_toggle_and_stall(sim):
    script = [cmd(300, P.command(P.STREAM, b"\x00")), cmd(600, P.command(P.STREAM, b"\x01")),
              cmd(900, b"\x01", K_STALL), cmd(1000, b"\x00", K_STALL), cmd(1100, P.command(P.STREAM, b"\x01"))]
    writes, events = run(sim, script, end_ms=1400)
    au = audio(frames(writes))
    assert not [t for t, _ in au if 300 < t < 600]                 # поток выключен
    assert not [t for t, _ in au if 1000 < t < 1100]               # хост не читал: рация погасила поток
    restarts = [t for t, f in au if f.restart]
    assert restarts and restarts[0] == au[0][0] and 600 <= restarts[1] <= 610 and 1100 <= restarts[2] <= 1110
    assert at(states(frames(writes)), 1399).timeouts >= 1


def test_exit_stops_tx_and_restores_radio(sim):
    writes, events = run(sim, armed_with_host(cmd(3400, ON), cmd(3800, bytes([KEY_EXIT]), K_KEY)), end_ms=4200)
    names = [e[1] for e in events]
    i = names.index("TX_OFF")
    assert names[i:i + 4] == ["TX_OFF", "TX_END", "AF", "APP_RETURN"]    # PA, приёмник, звук, выход
    assert names[i + 3:i + 7] == ["APP_RETURN", "END_SAMPLER", "END_PATH", "END_AF"]
    assert [int(e[2]) for e in events[i + 4:i + 7]] == [0, 0, 0]   # сэмплер и динамик выключены, AF приглушён
    assert names[-3:] == ["FB_GUARD", "GLYPHS", "SIM_END"] and events[-3][2] == "0"
    assert names.count("TX_ON") == 1 and names.count("TX_OFF") == 1


def test_exit_command_from_host_quits_and_stops_tx(sim):
    """EXIT по USB (хост меняет частоту) — то же, что кнопка: передача гаснет, приложение выходит."""
    writes, events = run(sim, armed_with_host(cmd(3400, ON), cmd(3800, P.command(P.EXIT))), end_ms=4200)
    names = [e[1] for e in events]
    i = names.index("TX_OFF")
    assert names[i:i + 4] == ["TX_OFF", "TX_END", "AF", "APP_RETURN"]
    assert event_times(events, "APP_RETURN")[0] < 3900      # не ждёт ничего после команды
    assert names[-3:] == ["FB_GUARD", "GLYPHS", "SIM_END"] and events[-3][2] == "0"


def test_garbage_between_frames_and_bad_sum(sim):
    bad = bytearray(P.command(P.HELLO))
    bad[-1] ^= 0x55
    blob = b"\x55\xaa\x00\x00" + bytes(bad) + b"\xab\x00junk" + P.command(P.HELLO)
    writes, events = run(sim, [cmd(200, blob)], end_ms=500)
    infos = [f for _, f in frames(writes) if isinstance(f, P.Cmd) and f.type == P.INFO]
    assert len(infos) == 1                 # битый кадр выброшен, хороший разобран


def test_settings_from_host(sim):
    writes, events = run(sim, [cmd(100, P.command(P.HELLO)),
                               cmd(200, P.command(P.SET, bytes([P.SET_SPK, 60, 0])))], end_ms=500)
    infos = [P.parse_info(f.payload) for _, f in frames(writes)
             if isinstance(f, P.Cmd) and f.type == P.INFO]
    assert infos[0].tot_s == 180            # INFO ушёл до SET
    assert any(e[1] == "CFG" and int(e[2]) == CFG_SPK for e in events)
    # динамик рации включается, когда открывается шумоподавитель
    writes, events = run(sim, [cmd(100, P.command(P.HELLO)),
                               cmd(200, P.command(P.SET, bytes([P.SET_SPK, 60, 0]))),
                               cmd(300, bytes([SQL_FOUND]), K_SQL)], end_ms=600)
    assert [int(e[0]) for e in events if e[1] == "PATH" and e[2] == "1"] == [300]


def alive(step=500, until=45000):
    """Поддерживать хост: HELLO и ALIVE — иначе рация погасит поток через 1,5 с."""
    return [cmd(t, P.command(P.HELLO if t == 100 else P.ALIVE)) for t in range(100, until, step)]


def test_watchdog_is_armed_after_five_seconds_of_healthy_loop(sim):
    writes, events = run(sim, alive(until=45000), end_ms=45000)
    start = event_times(events, "WDT_START")
    assert len(start) == 1 and 5000 <= start[0] <= 5200       # отсчёт от конца инициализации
    assert event_times(events, "WDT_RESET") == [] and events[-1][1] == "SIM_END"
    assert audio(frames(writes))[-1][0] >= 44900              # поток не прервался


def test_after_a_watchdog_reset_the_timer_waits_two_minutes(sim):
    """Запуск после сброса от таймера (RCC_CSR): зависание, повторяющееся сразу после
    каждого запуска, не должно превращаться в цикл перезагрузок."""
    writes, events = run(sim, [(0, K_RCCCSR, struct.pack("<I", 1 << 29))] + alive(until=130000)
                         + [cmd(10000, struct.pack("<I", 4000), K_FWSTALL)], end_ms=130500)
    start = event_times(events, "WDT_START")
    assert len(start) == 1 and 120000 <= start[0] <= 120200
    assert event_times(events, "WDT_RESET") == [] and events[-1][1] == "SIM_END"   # 4 с стояли — таймер ещё не заведён


def test_watchdog_resets_after_a_stall_once_armed(sim):
    writes, events = run(sim, alive(until=90000) + [cmd(40000, struct.pack("<I", 2000), K_FWSTALL),
                                                     cmd(60000, struct.pack("<I", 4000), K_FWSTALL)], end_ms=90000)
    reset = [e for e in events if e[1] == "WDT_RESET"]
    assert len(reset) == 1 and 60000 <= int(reset[0][0]) <= 63100
    assert [e[1] for e in events][-1] == "SIM_RESET"                   # цикл не вернулся
    assert event_times(events, "STALL") == [40000, 60000]  # 2 с пережили без сброса


def test_stall_before_watchdog_is_armed_does_not_reset(sim):
    writes, events = run(sim, alive(until=60000) + [cmd(3000, struct.pack("<I", 10000), K_FWSTALL)], end_ms=60000)
    assert event_times(events, "WDT_RESET") == []
    assert 13000 <= event_times(events, "WDT_START")[0] <= 13200    # 5 с отсчитываются от запуска


def test_info_reports_watchdog_recovery(sim):
    for csr, recovered in ((1 << 29, True), (1 << 26, False), (0, False)):
        writes, _ = run(sim, [(0, K_RCCCSR, struct.pack("<I", csr)), cmd(100, P.command(P.HELLO))],
                        end_ms=400)
        info = [P.parse_info(f.payload) for _, f in frames(writes)
                if isinstance(f, P.Cmd) and f.type == P.INFO][0]
        assert info.recovered is recovered


def test_silent_host_is_not_a_hang(sim):
    """Хост молчит (кадров нет) и ничего не читает: цикл жив, кормит таймер — сброса нет."""
    writes, events = run(sim, [cmd(100, P.command(P.HELLO))] + alive(until=2000)
                         + [cmd(40000, b"\x01", K_STALL)], end_ms=55000)
    assert event_times(events, "WDT_RESET") == [] and event_times(events, "WDT_START")
    assert [e[1] for e in events][-1] == "SIM_END"


def test_screen_is_redrawn_only_when_something_changes(sim):
    """Каждый знак шрифта — чтение внешней флешки без тайм-аута, каждый кадр дисплея —
    11 мс SPI. Поэтому keepalive хоста экран не трогает, фронт шумоподавителя
    обновляет две цифры, и ничего не пишется за пределы буфера кадра (7 строк)."""
    edges = [cmd(20000 + 3000 * i, bytes([flag]), K_SQL)
             for i, flag in enumerate((SQL_FOUND, SQL_LOST, SQL_FOUND, SQL_LOST))]
    writes, events = run(sim, [cmd(100, P.command(P.HELLO))] + alive(until=40000) + edges, end_ms=40000)
    assert event_times(events, "FB_OOB") == []                       # ни строки, ни пикселя за буфером
    assert [e[1:] for e in events[-3:]] == [["FB_GUARD", "0"], ["GLYPHS", "52"], ["SIM_END", "0"]]
    assert event_times(events, "LCD") == [50, 100]                    # строка статуса: «---», затем «USB» — и всё
    printed = [(int(e[0]), int(e[2])) for e in events if e[1] == "GLYPH"]
    assert [n for t, n in printed if t < 20000] == [11, 5, 3, 6, 1, 1, 3, 12, 1, 1]   # заголовок, подписи; «---», NO HOST; «USB», HOLD F…
    assert [(t, n) for t, n in printed if t >= 20000] == [(t, 1) for t in (20000, 20000, 23000, 23000,
                                                                           26000, 26000, 29000, 29000)]
    assert audio(frames(writes))[-1][0] >= 39900                      # и всё это время шёл звук
