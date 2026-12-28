/* Симулятор рации для хост-сборки приложения Radio Bridge (tests/test_radio_app.py).
 *
 * Тот же radio_app/radiobridge_app.c, собранный с -DHOST_TEST: регистры
 * сэмплера — переменные, а время, USB, клавиши и BK4829 выдаёт этот файл.
 * Время виртуальное и идёт только внутри delay_ms() — приложение вызывает её
 * в каждом проходе цикла, так что всё детерминировано. Отсчёты АЦП — пила
 * (номер отсчёта по модулю 4096): по ним тест проверяет, что кадры идут подряд.
 *
 * stdin  — расписание, двоичные записи «u32 t_ms, u8 kind, u8 len, len байт»:
 *         kind 0 — байты с хоста (доступны приложению с момента t);
 *         kind 1 — клавиша: код APP_KEY_* (держится до следующей записи);
 *         kind 2 — BK4829: флаги REG_02 (1 байт), которые прочитает poll_sq;
 *         kind 3 — DTR хоста: 0/1 (0 — порт закрыт, записи в USB падают);
 *         kind 4 — tx_state(): код отказа (0 — передавать можно);
 *         kind 5 — RSSI, dBm (i8);
 *         kind 6 — хост есть, но не читает: записи в USB падают по таймауту;
 *         kind 7 — конец: u32 t_ms — момент, когда приложение снимается;
 *         kind 8 — RCC_CSR на старте: u32 (бит 29 — прошлый запуск снял IWDG);
 *         kind 9 — служба прошивки застревает: u32 мс (время идёт, цикл стоит).
 * stdout — журнал записи в USB: «u32 t_ms, u8 ok, u8 len, len байт»;
 * stderr — события: «t_ms ИМЯ [аргумент]» (TX_ON, TX_OFF, AF, PATH, LCD,
 *          WDT_START, WDT_RESET, ...), экран — счётчиками: LCD (перерисовка
 *          строки статуса), GLYPH n / GLYPHS (печатаемые знаки шрифта, каждый —
 *          чтение флешки),
 *          FB_OOB / FB_GUARD (запись за пределы буфера кадра). Сторожевой
 *          таймер считается так же, как на рации: 3 с без кормления —
 *          WDT_RESET и конец.
 */
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <setjmp.h>

#include <app_api.h>

#define RING 512u
#define SAMPLES_PER_MS 8u

volatile uint32_t RB_ADC_SR, RB_ADC_CR2, RB_ADC_DR, RB_DMA_IFCR, RB_DMA_CCR1, RB_DMA_CNDTR1,
    RB_DMA_CPAR1, RB_SYSCFG_CFGR3, RB_RCC_APBENR1, RB_TIM3_CR1, RB_TIM3_CR2, RB_TIM3_EGR,
    RB_TIM3_PSC, RB_TIM3_ARR;
volatile uintptr_t RB_DMA_CMAR1;

extern void app_main(const app_api_t *api);

static jmp_buf sim_end;
static uint32_t vt_ms, end_ms, sample_no, lcds;
static uint8_t key = APP_KEY_INVALID, sq_flags, sq_pending, dtr = 1, stall, tx_code, ser_evt;
static int8_t rssi = -95;
static int last_af = -1, last_path = -1;
static uint8_t cfg[16];
static uint32_t rcc_csr, wd_last;       /* время последнего кормления */
static uint8_t wd_on, wd_reset;
static uint32_t glyphs;
/* Буфер кадра как у прошивки (7 строк по 128) и за ним — сторожевая строка:
 * запись за пределы буфера видна как событие FB_OOB. */
static uint8_t frame[8][128];
#define WDT_MS 3000u

static struct rec {
    uint32_t t;
    uint8_t kind, len, on;
    uint8_t *p;
} *recs;
static unsigned nrecs;

static void advance(uint32_t ms);

static void ev(const char *name, long arg)
{
    fprintf(stderr, "%u %s %ld\n", vt_ms, name, arg);
    fflush(stderr);
}

/* ---- время и сэмплер ---- */
static void dma_step(void)
{
    if (!(RB_TIM3_CR1 & 1u) || !(RB_DMA_CCR1 & 1u) || RB_DMA_CNDTR1 == 0u || RB_DMA_CNDTR1 > RING)
        return;
    uint16_t *const ring = (uint16_t *)(uintptr_t)RB_DMA_CMAR1;
    ring[RING - RB_DMA_CNDTR1] = (uint16_t)(sample_no & 0x0FFFu);
    sample_no++;
    RB_DMA_CNDTR1 = RB_DMA_CNDTR1 == 1u ? RING : RB_DMA_CNDTR1 - 1u;
}

static void apply(void)
{
    for (unsigned i = 0; i < nrecs; i++) {
        struct rec *const r = &recs[i];
        if (r->on || r->t > vt_ms || r->kind == 0 || r->kind >= 8)
            continue;                       /* 8 читается на старте, 9 — в firmware_stall() */
        r->on = 1;
        switch (r->kind) {
        case 1: key = r->p[0]; break;
        case 2: sq_flags = r->p[0]; sq_pending = 1; break;
        case 3: dtr = r->p[0]; ev("DTR", dtr); break;
        case 4: tx_code = r->p[0]; break;
        case 5: rssi = (int8_t)r->p[0]; break;
        case 6: stall = r->p[0]; break;
        default: break;
        }
    }
}

/* Служба прошивки блокирует на столько миллисекунд: время идёт (и таймер
 * тикает), а цикл приложения стоит. */
static void firmware_stall(void)
{
    for (unsigned i = 0; i < nrecs; i++) {
        struct rec *const r = &recs[i];
        if (r->kind == 9 && !r->on && r->t <= vt_ms) {
            r->on = 1;
            ev("STALL", *(uint32_t *)r->p);
            advance(*(uint32_t *)r->p);
        }
    }
}

static void advance(uint32_t ms)
{
    for (uint32_t i = 0; i < ms; i++) {
        vt_ms++;
        for (unsigned s = 0; s < SAMPLES_PER_MS; s++)
            dma_step();
        apply();
        if (wd_on && vt_ms - wd_last > WDT_MS) {     /* каждый миллисекунд: сброс в свой момент */
            wd_reset = 1;
            ev("WDT_RESET", (long)(vt_ms - wd_last));
            longjmp(sim_end, 2);
        }
    }
    if (vt_ms >= end_ms)
        longjmp(sim_end, 1);
}

/* ---- API прошивки ---- */
static void m_delay_ms(uint32_t ms) { advance(ms); }
static uint32_t m_ticks_ms(void) { return vt_ms; }
static uint32_t m_cycles(void) { return vt_ms * 48000u; }
static uint64_t m_uidivmod(uint32_t n, uint32_t d)
{
    return d ? ((uint64_t)(n % d) << 32) | (n / d) : (uint64_t)n << 32;
}
static char *m_append_u32(char *dst, uint32_t u) { return dst + sprintf(dst, "%u", u); }

static uint16_t m_serial_read(uint8_t port, void *buf, uint16_t len)
{
    (void)port;
    uint8_t *p = buf;
    uint16_t n = 0;
    for (unsigned i = 0; i < nrecs && n < len; i++) {
        struct rec *const r = &recs[i];
        if (r->kind != 0 || r->len == 0 || r->t > vt_ms)
            continue;
        while (n < len && r->len) { p[n++] = *r->p++; r->len--; }
    }
    return n;
}

static bool m_serial_write(uint8_t port, const void *buf, uint16_t len)
{
    (void)port;
    bool ok = dtr != 0;
    if (ok && stall) {                     /* хост не забирает: прошивка ждёт 50 мс и бросает */
        advance(50);
        ok = false;
        ser_evt |= APP_SERIAL_TIMEOUT;
    }
    unsigned char hdr[6];
    uint32_t t = vt_ms;
    memcpy(hdr, &t, 4);
    hdr[4] = ok;
    hdr[5] = (uint8_t)len;
    fwrite(hdr, 1, sizeof hdr, stdout);
    fwrite(buf, 1, len, stdout);
    fflush(stdout);
    return ok;
}

static uint8_t m_serial_ctl(uint8_t port, uint32_t baud) { (void)port; (void)baud; uint8_t st = APP_SERIAL_OK | (dtr ? APP_SERIAL_HOST : 0u) | ser_evt; ser_evt = 0; return st; }

static uint16_t m_bk_read(uint8_t reg)
{
    if (reg == 0x0Cu)
        return sq_pending;
    if (reg == 0x02u && sq_pending) {
        sq_pending = 0;
        return sq_flags;
    }
    return 0;
}
static void m_bk_write(uint8_t reg, uint16_t v) { (void)reg; (void)v; }
static int16_t m_rssi(void) { return rssi; }

static void m_set_af(uint8_t mode) { if ((int)mode != last_af) { last_af = mode; ev("AF", mode); } }
static void m_audio_path(bool on) { if ((int)on != last_path) { last_path = on; ev("PATH", on); } }
static void m_backlight_on(void) {}
static void m_backlight_update(void) { firmware_stall(); }
static void m_display_clear(void) { memset(frame, 0, sizeof frame - 128u); }
static void m_status_clear(void) {}
/* Текст как у прошивки: шрифт во внешней флешке, каждый знак — чтение (GLYPH n);
 * строки буфера кадра 0…6, пиксели 0…55 (в строке статуса 0…7), за пределами
 * прошивка не проверяет — считаем FB_OOB. */
static size_t text_len(const char *s)            /* пробел прошивка не читает */
{ size_t n = 0; for (; *s; s++) n += *s > ' '; return n; }
static long glyph_count(const char *s)
{
    const size_t n = text_len(s);
    glyphs += (uint32_t)n;
    ev("GLYPH", (long)n);
    return (long)n;
}
static void m_text(const char *s, uint8_t a, uint8_t b, uint8_t line)
{ (void)a; (void)b; if (line > 6u) ev("FB_OOB", line); (void)glyph_count(s); }
static void m_text3(const char *s, uint8_t a, uint8_t y, bool statusbar, bool d)
{ (void)a; (void)d; if (y + 6u > (statusbar ? 8u : 56u)) ev("FB_OOB", y); (void)glyph_count(s); }
static void m_text5(const char *s, uint8_t a, uint8_t line, bool statusbar, bool d, uint8_t e)
{ (void)a; (void)d; (void)e; if (line > (statusbar ? 0u : 6u)) ev("FB_OOB", line); (void)glyph_count(s); }
static void m_freq(uint32_t f, uint8_t x, uint8_t y) { (void)f; (void)x; (void)y; }
static void m_blit_page(uint8_t page) { if (page == 0) { lcds++; ev("LCD", (long)lcds); } }
static uint8_t m_get_key(void) { return key; }
static void m_cfg_load(uint8_t *buf, uint8_t len) { memcpy(buf, cfg, len); }
static void m_cfg_save(const uint8_t *buf, uint8_t len) { memcpy(cfg, buf, len); ev("CFG", buf[2]); }
static void m_capture_open(void) { ev("CAPTURE", 1); }
static void m_capture_close(void) { ev("CAPTURE", 0); }
static uint8_t m_tx_state(void) { return tx_code; }
static void m_tx_prepare(void) { ev("TX_PREP", 0); }
static void m_tx_carrier(bool on) { ev(on ? "TX_ON" : "TX_OFF", 0); }
static void m_tx_end(void) { ev("TX_END", 0); }
static uint32_t m_rx_freq(void) { return 14550000u;    /* 145.500 МГц в единицах по 10 Гц */ }
static uint32_t m_tx_freq(void) { return 14550000u;    /* 145.500 МГц в единицах по 10 Гц */ }
static uint32_t m_stack_min(void) { return 2400u; }    /* водяной знак стека: INFO унесёт 2400 >> 6 = 37 порций */

/* ---- сторожевой таймер (см. wdt_start в приложении) ---- */
void rb_wdt_start(void) { wd_on = 1; wd_last = vt_ms; ev("WDT_START", 0); }
void rb_wdt_feed(void) { wd_last = vt_ms; }
uint8_t rb_reset_was_wdt(void) { return (rcc_csr >> 29) & 1u; }

int main(void)
{
    /* всё расписание — в память */
    static unsigned char in[1 << 20];
    size_t n = fread(in, 1, sizeof in, stdin);
    for (size_t off = 0; off + 6 <= n;) {
        uint32_t t;
        memcpy(&t, in + off, 4);
        uint8_t kind = in[off + 4], len = in[off + 5];
        off += 6;
        if (off + len > n)
            break;
        recs = realloc(recs, (nrecs + 1) * sizeof *recs);
        struct rec *const r = &recs[nrecs++];
        r->t = t; r->kind = kind; r->len = len; r->on = 0;
        r->p = malloc(len ? len : 1);
        memcpy(r->p, in + off, len);
        if (kind == 7) {
            memcpy(&end_ms, r->p, 4);
            r->len = 0;
        }
        if (kind == 8)
            memcpy(&rcc_csr, r->p, 4);
        off += len;
    }
    if (!end_ms) {
        fprintf(stderr, "no end record\n");
        return 2;
    }
    memset(cfg, 0xFF, sizeof cfg);     /* ничего не сохранено */
    memset(frame[7], 0xA5, 128u);      /* сторожевая строка за буфером кадра */

    app_api_t api;
    memset(&api, 0, sizeof api);
    api.fb = frame;
    api.abi_major = APP_ABI_MAJOR;
    api.api_level = APP_API_LEVEL;
    api.api_size = sizeof api;
    api.display_clear = m_display_clear;
    api.status_clear = m_status_clear;
    api.print_bold = m_text;
    api.print_tiny = m_text3;
    api.get_key = m_get_key;
    api.delay_ms = m_delay_ms;
    api.print_normal = m_text;
    api.print_inverse = m_text5;
    api.draw_frequency = m_freq;
    api.rssi_dbm = m_rssi;
    api.bk_read = m_bk_read;
    api.bk_write = m_bk_write;
    api.set_af = m_set_af;
    api.audio_path = m_audio_path;
    api.cfg_load = m_cfg_load;
    api.cfg_save = m_cfg_save;
    api.backlight_on = m_backlight_on;
    api.backlight_update = m_backlight_update;
    api.tx_state = m_tx_state;
    api.tx_end = m_tx_end;
    api.tx_carrier = m_tx_carrier;
    api.tx_freq = m_tx_freq;
    api.ticks_ms = m_ticks_ms;
    api.uidivmod = m_uidivmod;
    api.af_capture_open = m_capture_open;
    api.af_capture_close = m_capture_close;
    api.cycles_48mhz = m_cycles;
    api.append_u32 = m_append_u32;
    api.tx_prepare = m_tx_prepare;
    api.serial_read = m_serial_read;
    api.serial_write = m_serial_write;
    api.serial_ctl = m_serial_ctl;
    api.blit_page = m_blit_page;
    api.rx_freq = m_rx_freq;
    api.sys_stack_free_min = m_stack_min;

    apply();
    if (setjmp(sim_end) == 0) {
        app_main(&api);
        ev("APP_RETURN", 0);
        /* что приложение оставило железу */
        ev("END_SAMPLER", RB_TIM3_CR1 & 1u);
        ev("END_PATH", last_path);
        ev("END_AF", last_af);
    }
    {                               /* писало ли приложение за пределы буфера кадра */
        unsigned bad = 0;
        for (unsigned i = 0; i < 128u; i++)
            bad += frame[7][i] != 0xA5u;
        ev("FB_GUARD", (long)bad);
        ev("GLYPHS", (long)glyphs);
    }
    ev(wd_reset ? "SIM_RESET" : "SIM_END", 0);
    return 0;               // расписание не освобождается: serial_read двигает указатели записей
}
