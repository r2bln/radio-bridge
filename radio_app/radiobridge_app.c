/* Radio Bridge — overlay-приложение Quansheng UV-K1 / UV-K5 V3 (прошивка F4HWN,
 * API level 3+). Исходники лежат в репозитории radio-bridge (radio_app/) и
 * копируются в дерево прошивки как App/apps/radiobridge (tools/build-app.sh).
 *
 * Мост «эфир ↔ компьютер» по кабелю USB-C:
 *   приём    — звук с линии AF (вывод PA4) оцифровывается в 8 кГц / 12 бит и
 *              уходит в компьютер кадрами по 32 отсчёта;
 *   передача — компьютер ключёт передатчик командой PTT, голос в эфир идёт
 *              аналогово: с микрофонного входа K-разъёма от USB-звуковухи;
 *   статус   — шумоподавитель, CTCSS/DCS, RSSI, состояние TX кадром STATE.
 * Из приложения частоту VFO менять нельзя (прошивка даёт её только читать),
 * поэтому хост меняет частоту так: команда EXIT (0x14) — приложение выходит,
 * рация перезагружается, хост набирает частоту кнопками на главном экране
 * (K5Viewer) и запускает приложение снова.
 *
 * Передача разрешена только после арминга на рации (удерживать F 3 с,
 * сохраняется в конфиге) и гаснет сама: нет кадров от хоста 1.5 с (watchdog),
 * TOT, выход из приложения. Аппаратный PTT работает как обычно, но тоже
 * только при арминге.
 *
 * Протокол — PROTOCOL.md рядом. Сэмплер (TIM3 TRGO → ADC → DMA1 канал 1,
 * кольцо без прерываний) перенят у KScope (dobrishinov/uvk1-kscope,
 * Apache-2.0): схема проверена на этой платформе.
 *
 * Сторожевой таймер (IWDG, ~3 с): цикл кормит его на каждом обороте. Если
 * цикл застрял в службе прошивки (на стене приложение не раз замолкало
 * навсегда при живом USB), таймер перезагружает рацию, и прошивка сама
 * возвращается в приложение (журнал RESUME). Таймер берётся за дело через 5 с
 * после запуска, а если этот запуск сам случился после сброса от таймера —
 * только через 2 минуты: зависание, которое повторяется сразу после каждого
 * запуска, не сможет устроить бесконечный цикл перезагрузок. IWDG нельзя
 * остановить, поэтому после выхода из приложения рация перезагрузится в
 * течение нескольких секунд. Сборка с -DRB_NO_WATCHDOG отключает таймер,
 * с -DRB_WDT_TEST — пускает его на 5-й секунде и перестаёт кормить на 20-й
 * (проверка таймера на железе: рация обязана перезагрузиться; запущенная после
 * этого сброса копия таймер уже не пускает и через 30 с выходит сама).
 *
 * Хост-сборка (-DHOST_TEST, tests/radio_sim) гоняет этот же код на компьютере:
 * регистры сэмплера становятся переменными, время и события выдаёт симулятор.
 */
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "../app_api.h"

/* ---- что совпадает с хостом (PROTOCOL.md) ---- */
#define PORT     APP_SERIAL_USB
#define RATE     8000u
#define CYC      (48000000u / RATE)      /* тактов ядра на отсчёт: 6000 */
#define RING     512u                    /* отсчётов в кольце: 64 мс */
#define GUARD    16u
#define N        32u                     /* отсчётов в кадре: 4 мс, 56 байт = один пакет USB */
#define VER      0x13u                   /* версия приложения: 1.3 */

enum { C_HELLO = 0x01, C_PTT = 0x10, C_ALIVE = 0x11, C_STREAM = 0x12, C_SET = 0x13, C_EXIT = 0x14 };
enum { R_INFO = 0x81, R_STATE = 0x82 };

#define S_PTT_REQ   0x01u    /* просят передачу: хост или кнопка */
#define S_TX_ON     0x02u    /* передатчик включён */
#define S_ARMED     0x04u
#define S_SQL       0x08u    /* приём: шумоподавитель открыт (и тон, если нужен) */
#define S_TONE      0x10u    /* найден CTCSS/DCS */
#define S_HOST      0x20u    /* хост на связи */
#define S_LOCAL_PTT 0x40u
#define S_LOCK      0x80u    /* после watchdog: ждём от хоста PTT 0 */

enum { WHY_NONE = 0, WHY_NOT_ARMED, WHY_TX_STATE, WHY_WATCHDOG, WHY_TOT };

#define SET_SPK     0x01u    /* динамик рации: динамик включён, когда идёт приём */
#define SET_NOLOCAL 0x02u    /* не слушать аппаратный PTT */

enum { RD_TEXT = 1, RD_SQ = 2 };    /* что перерисовать: надписи / только флаги приёма */

/* ---- тайминги ---- */
#define WATCHDOG_MS  1500u
#define TX_DELAY_MS  60u     /* TX настроен → PA on: синтезатор и фильтры успокаиваются */
#define STATE_MS     200u    /* периодический STATE без событий */
#define MUTE_MS      300u    /* после записи в никуда: не стоять по 50 мс на каждом кадре */
#define F_ARM_MS     3000u
#define LOCAL_PTT_MS 150u
#define TOT_MIN_S    10u
#define TOT_MAX_S    3600u
#define TOT_DEF_S    180u

#define CFG_MAGIC    0xB1u   /* конфиг приложения: magic, версия, флаги, 0, TOT (u16), 0, 0 */

/* ---- регистры PY32F071, которыми управляет сэмплер ---- */
#ifdef HOST_TEST
extern volatile uint32_t RB_ADC_SR, RB_ADC_CR2, RB_ADC_DR, RB_DMA_IFCR, RB_DMA_CCR1,
    RB_DMA_CNDTR1, RB_DMA_CPAR1, RB_SYSCFG_CFGR3, RB_RCC_APBENR1, RB_TIM3_CR1, RB_TIM3_CR2,
    RB_TIM3_EGR, RB_TIM3_PSC, RB_TIM3_ARR;
extern volatile uintptr_t RB_DMA_CMAR1;
#define ADC_SR       RB_ADC_SR
#define ADC_CR2      RB_ADC_CR2
#define ADC_DR       RB_ADC_DR
#define DMA_IFCR     RB_DMA_IFCR
#define DMA_CCR1     RB_DMA_CCR1
#define DMA_CNDTR1   RB_DMA_CNDTR1
#define DMA_CPAR1    RB_DMA_CPAR1
#define DMA_CMAR1    RB_DMA_CMAR1
#define SYSCFG_CFGR3 RB_SYSCFG_CFGR3
#define RCC_APBENR1  RB_RCC_APBENR1
#define TIM3_CR1     RB_TIM3_CR1
#define TIM3_CR2     RB_TIM3_CR2
#define TIM3_EGR     RB_TIM3_EGR
#define TIM3_PSC     RB_TIM3_PSC
#define TIM3_ARR     RB_TIM3_ARR
#else
#define ADC          ((volatile uint32_t *)0x40012400u)
#define ADC_SR       ADC[0]
#define ADC_CR2      ADC[2]
#define ADC_DR       ADC[20]                               /* 0x40012450 */
#define DMA          ((volatile uint32_t *)0x40020000u)
#define DMA_IFCR     DMA[1]
#define DMA_CCR1     DMA[2]
#define DMA_CNDTR1   DMA[3]
#define DMA_CPAR1    DMA[4]
#define DMA_CMAR1    DMA[5]
#define SYSCFG_CFGR3 (*(volatile uint32_t *)0x40010008u)    /* биты 5:0 — запрос канала 1, 0 = ADC1 */
#define RCC_APBENR1  (*(volatile uint32_t *)0x4002103Cu)    /* бит 1 — тактирование TIM3 */
#define TIM3         ((volatile uint32_t *)0x40000400u)
#define TIM3_CR1     TIM3[0]
#define TIM3_CR2     TIM3[1]
#define TIM3_EGR     TIM3[5]
#define TIM3_PSC     TIM3[10]
#define TIM3_ARR     TIM3[11]
#endif
#define CR2_CONT        0x00000002u
#define CR2_DMA         0x00000100u
#define CR2_EXTSEL      0x000E0000u            /* 111 — программный запуск (как в прошивке), 100 — TRGO от TIM3 */
#define CR2_TIM3_TRGO   0x00080000u
#define CR2_EXTTRIG     0x00100000u
#define CR2_SWSTART     0x00400000u
#define CCR_RING        0x000025A1u            /* включён, кольцевой, 16 бит с обеих сторон, из периферии, высокий приоритет */

/* ---- сторожевой таймер и причина сброса (PY32F071) ---- */
#ifdef HOST_TEST
void rb_wdt_start(void);                 /* симулятор отмечает события WDT_START / WDT_FEED */
void rb_wdt_feed(void);
uint8_t rb_reset_was_wdt(void);
#define wdt_start()      rb_wdt_start()
#define wdt_feed()       rb_wdt_feed()
#define reset_was_wdt()  rb_reset_was_wdt()
#define wdt_ready()      1u
#else
#define IWDG_KR    (*(volatile uint32_t *)0x40003000u)
#define IWDG_PR    (*(volatile uint32_t *)0x40003004u)
#define IWDG_RLR   (*(volatile uint32_t *)0x40003008u)
#define IWDG_SR    (*(volatile uint32_t *)0x4000300Cu)
#define RCC_CSR    (*(volatile uint32_t *)0x40021060u)    /* LSION бит 0, LSIRDY бит 1, RMVF бит 23, IWDGRSTF бит 29 */
#define wdt_ready()      (RCC_CSR & 2u)
#ifdef RB_NO_WATCHDOG
#define wdt_start()   ((void)0)
#define wdt_feed()    ((void)0)
#else
/* LSI 32768 / 128 = 256 Гц; 768 отсчётов ≈ 3 с (1.6–5 с при разбросе LSI). LSI включён
 * с самого старта (reset_was_wdt): таймер пускается только когда генератор готов. */
static void wdt_start(void)
{
    uint32_t n = 200000u;
    IWDG_KR = 0xCCCCu;                     /* пустить: с этого момента остановить нельзя */
    IWDG_KR = 0x5555u;                     /* разрешить запись делителя и перезагрузки */
    IWDG_PR = 5u;
    IWDG_RLR = 768u;
    while ((IWDG_SR & 3u) && --n) {}       /* значения записались (PVU, RVU); ждём недолго */
    IWDG_KR = 0xAAAAu;                     /* отсчёт заново */
}
static void wdt_feed(void) { IWDG_KR = 0xAAAAu; }
#endif
/* Прошивка флаги сброса не чистит: IWDGRSTF значит, что прошлый запуск застрял
 * и рацию перезагрузил сторожевой таймер (после чего прошивка вернулась в нас).
 * Здесь же включаем LSI — к моменту запуска таймера он давно готов. */
static uint8_t reset_was_wdt(void)
{
    const uint8_t w = (RCC_CSR & (1u << 29)) ? 1u : 0u;
    RCC_CSR = 1u | (1u << 23);            /* RMVF: следующие сбросы считаются заново; LSION */
    return w;
}
#endif
#define WDT_ARM_MS     5000u       /* столько цикл должен проработать, прежде чем таймер возьмётся за дело */
#ifdef RB_WDT_TEST
#define WDT_REARM_MS   30000u       /* проверка таймера: после сброса приложение уходит само */
#define WDT_TEST_STOP_MS 20000u     /* с этого момента цикл кормить перестаёт: сброс на ~23-й секунде */
#else
#define WDT_REARM_MS   120000u      /* запуск после сброса от таймера: подождать подольше, чтобы не зациклиться */
#define WDT_TEST_STOP_MS 0xFFFFFFFFu
#endif

static struct {
    const app_api_t *A;
    uint16_t *ring;
    uint32_t cr2, cfgr3, apb1;      /* регистры сэмплера до нас */
    uint32_t seen;                  /* cycles_48mhz последнего взгляда на кольцо */
    uint32_t lastHost, txStart, lastState, keySince, muteSince, t0;
    uint16_t aidx, backlog, rpos;   /* номер отсчёта, запас и место чтения в кольце */
    uint16_t tot_s;
    uint8_t  rb[80];                /* приём с USB */
    uint8_t  rn, fill, start, ser;
    uint8_t  hostPtt, localPtt, pttNew, txOn, armed, stream, spk, noLocal, spkOn, toneReq;
    uint8_t  lock, sq, tone, seenHost, quit, reason, txCode, prevFlags;
    uint8_t  key, keyDone, redraw, forceState, wdOn, recovered;
    uint8_t  txSec;                /* секунды TX на экране */
    uint8_t  nLost, nTo;           /* кольцо переехано; записи в USB, не взятые хостом */
} g;

static char *put(char *o, const char *s)
{
    while (*s) *o++ = *s++;
    return o;
}
static char *putu(char *o, uint32_t u) { return g.A->append_u32(o, u); }

/* GCC может вызвать их для инициализации массивов; libgcc здесь нет. */
void *memset(void *p, int c, size_t n) { uint8_t *b = p; while (n--) *b++ = (uint8_t)c; return p; }
void *memcpy(void *d, const void *s, size_t n) { uint8_t *a = d; const uint8_t *b = s; while (n--) *a++ = *b++; return d; }

/* ---- конфиг: арминг, динамик, локальный PTT, TOT ---- */
static void load_cfg(void)
{
    uint8_t c[8];
    g.A->cfg_load(c, sizeof c);
    g.tot_s = TOT_DEF_S;
    if (c[0] != CFG_MAGIC || c[1] != 1u) return;
    g.armed = c[2] & 1u;
    g.spk = (c[2] >> 1) & 1u;
    g.noLocal = (c[2] >> 2) & 1u;
    g.tot_s = (uint16_t)(c[4] | (c[5] << 8));
    if (g.tot_s < TOT_MIN_S || g.tot_s > TOT_MAX_S) g.tot_s = TOT_DEF_S;
}
static void save_cfg(void)
{
    uint8_t c[8] = {CFG_MAGIC, 1, 0, 0, 0, 0, 0, 0};
    c[2] = (uint8_t)(g.armed | (g.spk << 1) | (g.noLocal << 2));
    c[4] = (uint8_t)g.tot_s;
    c[5] = (uint8_t)(g.tot_s >> 8);
    g.A->cfg_save(c, sizeof c);
}

/* ---- кадры на хост. False — хост не взял (порт закрыт или не читает) ---- */
static bool send_frame(uint8_t type, const uint8_t *p, uint8_t len)
{
    uint8_t f[24], sum = (uint8_t)(type + len), i;
    f[0] = 0xAB; f[1] = 0xCD; f[2] = type; f[3] = len;
    for (i = 0; i < len; i++) { f[4 + i] = p[i]; sum += p[i]; }
    f[4 + len] = sum;
    if (g.A->ticks_ms() - g.muteSince < MUTE_MS) return false;
    if (g.A->serial_write(PORT, f, (uint16_t)(len + 5u))) return true;
    g.muteSince = g.A->ticks_ms();
    return false;
}

static uint8_t flags(void)
{
    uint8_t f = 0;
    if (g.hostPtt | g.localPtt) f |= S_PTT_REQ;
    if (g.txOn) f |= S_TX_ON;
    if (g.armed) f |= S_ARMED;
    if (g.sq) f |= S_SQL;
    if (g.tone) f |= S_TONE;
    if (g.seenHost) f |= S_HOST;
    if (g.localPtt) f |= S_LOCAL_PTT;
    if (g.lock) f |= S_LOCK;
    return f;
}

static bool send_info(void)
{
    uint8_t p[9];
    p[0] = VER;
    p[1] = (uint8_t)(RATE / 1000u);
    p[2] = N;
    p[3] = (uint8_t)((g.armed ? S_ARMED : 0u) | (g.toneReq ? S_TONE : 0u)
                     | (g.spk ? SET_SPK : 0u) | (g.noLocal ? SET_NOLOCAL : 0u));
    p[4] = (uint8_t)g.tot_s;
    p[5] = (uint8_t)(g.tot_s >> 8);
    p[6] = (uint8_t)RING;
    p[7] = (uint8_t)(RING >> 8);
    /* бит 0 — запуск после сброса от сторожевого таймера; биты 1–7 — наименьший
     * свободный стек с загрузки, в порциях по 64 байта (для хоста, чтобы видеть запас) */
    p[8] = (uint8_t)((g.recovered ? 1u : 0u) | ((g.A->sys_stack_free_min() >> 5) & 0xFEu));
    return send_frame(R_INFO, p, sizeof p);
}

static bool send_state(void)
{
    const app_api_t *const A = g.A;
    uint8_t p[16], i;
    uint32_t v = A->rx_freq();
    p[0] = flags();
    p[1] = g.reason;
    p[2] = g.txCode;
    p[3] = (uint8_t)((int8_t)A->rssi_dbm() + 160);    /* dBm + 160, как у KScope */
    for (i = 0; i < 4; i++) { p[6 + i] = (uint8_t)v; v >>= 8; }
    v = A->tx_freq();
    for (i = 0; i < 4; i++) { p[10 + i] = (uint8_t)v; v >>= 8; }
    v = g.txOn ? A->ticks_ms() - g.txStart : 0u;
    v = (uint32_t)A->uidivmod(v, 1000u);               /* секунд с key-up */
    p[4] = (uint8_t)v;
    p[5] = (uint8_t)(v >> 8);
    p[14] = g.nLost;
    p[15] = g.nTo;
    return send_frame(R_STATE, p, sizeof p);
}

/* ---- сэмплер ---- */
static void pump_sync(void);

static void adc_clean(void)        /* текущее преобразование кончилось, результата и флагов нет */
{
    for (volatile unsigned i = 0; i < 100u; i++) {}
    (void)ADC_DR;
    ADC_SR = 0;
    DMA_IFCR = 0x0Fu;
}

static void sampler_start(void)
{
    const uint32_t cr2 = ADC_CR2, cfgr3 = SYSCFG_CFGR3, apb1 = RCC_APBENR1;
    g.cr2 = cr2; g.cfgr3 = cfgr3; g.apb1 = apb1;
    g.A->af_capture_open();        /* PA4 в аналоговый режим, смещение от DAC, канал 4 */
    adc_clean();
    RCC_APBENR1 = apb1 | 2u;
    SYSCFG_CFGR3 = cfgr3 & ~0x3Fu;
    DMA_CCR1 = 0;
    DMA_CPAR1 = 0x40012450u;
    DMA_CMAR1 = (uintptr_t)g.ring;
    DMA_CNDTR1 = RING;
    DMA_CCR1 = CCR_RING;
    ADC_CR2 = (cr2 & ~(CR2_EXTSEL | CR2_SWSTART | CR2_CONT)) | CR2_TIM3_TRGO | CR2_EXTTRIG | CR2_DMA;
    TIM3_CR1 = 0;
    TIM3_PSC = 0;
    TIM3_ARR = CYC - 1u;
    TIM3_CR2 = 0x20u;              /* TRGO на каждом обновлении */
    TIM3_EGR = 1u;                 /* загрузить: первое преобразование */
    TIM3_CR1 = 1u;
    g.aidx = 0;
    pump_sync();                   /* первый кадр потока — с признаком разрыва */
}

/* Кольцо пусто, время отсчитывается заново, следующий кадр — с признаком разрыва:
 * так переключение TX и прочие паузы не считаются потерей отсчётов. */
static void pump_sync(void)
{
    g.rpos = (uint16_t)(RING - DMA_CNDTR1);
    g.backlog = 0; g.fill = 0; g.start = 0x08u;
    g.seen = g.A->cycles_48mhz();
}

static void sampler_stop(void)
{
    TIM3_CR1 = 0;
    adc_clean();
    DMA_CCR1 = 0;
    ADC_CR2 = g.cr2 & ~CR2_SWSTART;     /* снова программный запуск, без DMA */
    adc_clean();
    SYSCFG_CFGR3 = g.cfgr3;
    RCC_APBENR1 = g.apb1;
}

/* Кольцо не умеет сказать, что его переехали, — поэтому время: с прошлого
 * взгляда прошло больше, чем было свободного места. Тогда всё ждавшее
 * выбрасывается, индекс уходит вперёд по часам, следующий кадр скажет fill 255. */
static void pump(void)
{
    const app_api_t *const A = g.A;
    uint8_t pk[7u + N / 2u * 3u + 1u];
    for (;;) {
        unsigned w = RING - DMA_CNDTR1;
        if (w >= RING) w = 0;
        const uint32_t now = A->cycles_48mhz();
        uint32_t gone = now - g.seen;
        unsigned r = g.rpos, have = w >= r ? w - r : w + RING - r;
        g.seen = now;
        if (g.backlog >= RING - GUARD || gone >= (RING - GUARD - g.backlog) * CYC) {
            g.aidx = (uint16_t)(g.aidx + g.backlog + (uint32_t)A->uidivmod(gone, CYC));
            g.rpos = (uint16_t)w; g.backlog = 0; g.fill = 255u;
            g.nLost++;
            return;
        }
        g.backlog = (uint16_t)have;
        if (!g.stream || !(g.ser & APP_SERIAL_HOST)) {    /* некому: кольцо просто опустошаем */
            g.rpos = (uint16_t)w; g.backlog = 0; g.fill = 0;
            g.aidx = (uint16_t)(g.aidx + have);
            return;
        }
        if (g.fill != 255u && (have >> 3) > g.fill) g.fill = (uint8_t)(have >> 3);
        if (have < N) return;
        pk[0] = 0xA5; pk[1] = 0x5A;
        pk[2] = (uint8_t)(0x04u | g.start);               /* 12 бит; бит 3 — первый кадр после разрыва */
        pk[3] = N; pk[4] = (uint8_t)g.aidx; pk[5] = (uint8_t)(g.aidx >> 8);
        pk[6] = g.fill;
        uint8_t *o = pk + 7;
        const uint16_t *const ring = g.ring;
        for (unsigned i = 0; i < N / 2u; i++) {
            const unsigned a = ring[r] & 0x0FFFu; if (++r == RING) r = 0;
            const unsigned b = ring[r] & 0x0FFFu; if (++r == RING) r = 0;
            *o++ = (uint8_t)a; *o++ = (uint8_t)((a >> 8) | (b << 4)); *o++ = (uint8_t)(b >> 4);
        }
        unsigned sum = 0;
        for (const uint8_t *q = pk + 2; q < o; q++) sum += *q;
        *o = (uint8_t)sum;
        g.rpos = (uint16_t)r;
        g.backlog = (uint16_t)(have - N);
        g.aidx = (uint16_t)(g.aidx + N);
        g.fill = 0;
        g.start = 0;
        if (!A->serial_write(PORT, pk, sizeof pk)) {    /* хост не берёт: поток гаснет до новой просьбы */
            g.stream = 0; g.start = 0x08u; g.forceState = 1; g.muteSince = A->ticks_ms();
        }
    }
}

/* ---- команды хоста ---- */
static void drop(uint8_t k)
{
    uint8_t i;
    for (i = k; i < g.rn; i++) g.rb[i - k] = g.rb[i];
    g.rn -= k;
}

static void handle_cmd(uint8_t type, const uint8_t *p, uint8_t len)
{
    switch (type) {
    case C_HELLO:
        send_info();
        g.forceState = 1;
        break;
    case C_PTT:
        if (len >= 1) {
            g.hostPtt = p[0] ? 1u : 0u;
            if (!g.hostPtt && g.lock) { g.lock = 0; g.redraw = RD_TEXT; }   /* блокировка снимается только явным отпусканием */
        }
        break;
    case C_STREAM:
        if (len >= 1) { g.stream = p[0] ? 1u : 0u; g.start = 0x08u; }
        break;
    case C_SET:
        if (len >= 1) {
            g.spk = p[0] & SET_SPK;
            g.noLocal = (p[0] & SET_NOLOCAL) ? 1u : 0u;
            if (len >= 3) {
                const uint16_t t = (uint16_t)(p[1] | (p[2] << 8));
                if (t >= TOT_MIN_S && t <= TOT_MAX_S) g.tot_s = t;
            }
            save_cfg();
        }
        break;
    case C_EXIT:
        g.quit = 1;                 /* хост просит выйти: смена частоты, перезапуск */
        break;
    default:
        break;
    }
    /* Перерисовки по каждой команде нет: ALIVE идёт каждые 0.5 с, а каждая
     * перерисовка — десятки чтений шрифта из флешки. Экран меняют события. */
}

static void poll_serial(void)
{
    uint8_t n = sizeof g.rb - g.rn;
    if (n) g.rn += (uint8_t)g.A->serial_read(PORT, g.rb + g.rn, n);
    for (;;) {
        uint8_t type, len, i, sum;
        if (g.rn < 5) return;
        if (g.rb[0] != 0xAB || g.rb[1] != 0xCD) { drop(1); continue; }
        type = g.rb[2]; len = g.rb[3];
        if (len > 64) { drop(2); continue; }        /* не наш формат: ищем заголовок дальше */
        if (g.rn < len + 5) return;                 /* кадр ещё не весь */
        for (sum = (uint8_t)(type + len), i = 0; i < len; i++) sum += g.rb[4 + i];
        if (sum == g.rb[4 + len]) {
            if (!g.seenHost) g.redraw |= RD_TEXT;  /* на экране появилось «USB» */
            g.seenHost = 1;                          /* любой кадр — знак жизни хоста */
            g.lastHost = g.A->ticks_ms();
            handle_cmd(type, g.rb + 4, len);
        }
        drop((uint8_t)(len + 5));
    }
}

/* ---- приёмник: флаги BK4829 так, как их читает прошивка ---- */
static void poll_sq(void)
{
    const app_api_t *const A = g.A;
    if (!(A->bk_read(0x0Cu) & 1u)) return;           /* запрос прерывания */
    A->bk_write(0x02u, 0);                           /* сбросить, прочитать флаги */
    const uint16_t f = A->bk_read(0x02u);
    if (g.txOn) return;
    uint8_t sq = g.sq, tone = g.tone;
    if (f & (1u << 3)) sq = 1;                       /* SQUELCH_FOUND */
    if (f & (1u << 2)) sq = 0;                       /* SQUELCH_LOST */
    if (f & ((1u << 7) | (1u << 9))) tone = 1;       /* CTCSS / CDCSS найден */
    if (f & ((1u << 6) | (1u << 8))) tone = 0;
    if (g.toneReq) sq &= tone;                       /* с тоном динамик открывается только по тону */
    if (sq != g.sq || tone != g.tone) {
        g.sq = sq; g.tone = tone;
        g.forceState = 1; g.redraw |= RD_SQ;        /* на экране меняются только две цифры */
    }
}

/* ---- передача ---- */
static void tx_on(void)
{
    const app_api_t *const A = g.A;
    A->audio_path(false);
    g.spkOn = 0;
    A->tx_prepare();                /* TX настроен, PA ещё выключен */
    A->delay_ms(TX_DELAY_MS);
    A->tx_carrier(true);            /* PA on */
    g.txOn = 1;
    g.txStart = A->ticks_ms();
    g.reason = WHY_NONE; g.txCode = 0;
    pump_sync();                   /* во время разгона эфир не слушаем */
    g.redraw = 1; g.forceState = 1;
}

static void tx_off(void)
{
    const app_api_t *const A = g.A;
    A->tx_carrier(false);
    A->tx_end();                    /* PA off и назад в приём */
    g.txOn = 0;
    A->set_af(APP_AF_FM);
    g.sq = 0; g.tone = 0;           /* приёмник перезапущен: ждём новых фронтов */
    pump_sync();
    g.redraw = 1; g.forceState = 1;
}

static void refuse(uint8_t why, uint8_t code)
{
    g.hostPtt = 0; g.localPtt = 0; g.keyDone = 1;    /* до нового нажатия */
    g.reason = why; g.txCode = code;
    g.forceState = 1; g.redraw = 1;
}

static void tx_step(void)
{
    const app_api_t *const A = g.A;
    const uint32_t now = A->ticks_ms();
    if (g.seenHost && now - g.lastHost >= WATCHDOG_MS) {   /* хост замолчал */
        g.seenHost = 0; g.stream = 0; g.redraw = 1; g.forceState = 1;
        if (g.hostPtt) { g.hostPtt = 0; g.lock = 1; g.reason = WHY_WATCHDOG; }
    }
    if (g.txOn) {
        if (!(g.hostPtt | g.localPtt)) { tx_off(); return; }
        if (now - g.txStart >= (uint32_t)g.tot_s * 1000u) { refuse(WHY_TOT, 0); tx_off(); }
        return;
    }
    if (!(g.hostPtt | g.localPtt)) return;
    if (g.lock) return;
    if (!g.armed) { refuse(WHY_NOT_ARMED, 0); return; }
    const uint8_t ts = A->tx_state();
    if (ts) refuse(WHY_TX_STATE, ts);
    else tx_on();
}

/* ---- клавиши: F (3 с) — арминг, EXIT — выход, PTT — передача с рации ---- */
static void keys(void)
{
    const app_api_t *const A = g.A;
    const uint32_t now = A->ticks_ms();
    uint8_t k = A->get_key();
    if (k >= 0xFDu) return;                  /* служебные коды заставки экрана — не клавиши */
    if (k != g.key) {                                   /* нажатие или отпускание */
        g.key = k; g.keySince = now; g.keyDone = 0;
        if (k != APP_KEY_INVALID) A->backlight_on();
        if (k != APP_KEY_PTT) g.localPtt = 0;
        g.redraw = 1;
    }
    if (k == APP_KEY_PTT) {
        /* Линия PTT делит контакт K-разъёма с UART, и звук на кабеле даёт короткие
         * дребезги: ключим только удержание 150 мс и только со свежего нажатия. */
        if (!g.keyDone && !g.noLocal && now - g.keySince >= LOCAL_PTT_MS) {
            g.keyDone = 1; g.localPtt = 1; g.redraw = 1;
        }
    } else if (k == APP_KEY_F) {
        if (!g.keyDone && now - g.keySince >= F_ARM_MS) {
            g.keyDone = 1; g.armed ^= 1u; g.lock = 0;
            save_cfg();
            g.redraw = 1; g.forceState = 1;
        }
    } else if (k == APP_KEY_EXIT) {
        g.quit = 1;
    }
}

/* ---- экран ----
 * Шрифт прошивки лежит во внешней флешке: каждый напечатанный знак — отдельное
 * чтение по SPI без тайм-аута, и весь экран по SPI дисплея — 11 мс. Поэтому
 * неизменное (заголовок, частота, подписи «RX0 T0») рисуется один раз, дальше
 * обновляется только то, что изменилось, а флаги приёма — двумя цифрами.
 * Буфер кадра прошивки — 7 строк пикселей (0…55): функция рисования точек за
 * его пределы не проверяет, и строка ниже писала бы в чужую память — в
 * состояние загрузчика приложений. */

static void draw_static(void)
{
    const app_api_t *const A = g.A;
    A->display_clear();
    A->print_bold("RADIO BRIDGE", 0, 127, 1);
    A->draw_frequency(A->rx_freq(), 0, 3);
    A->print_normal("RX0 T0", 0, 0, 5);         /* цифры приёма и тона обновляет draw() */
}

static void draw(uint8_t text)      /* text: строка статуса и сообщение; всегда — цифры приёма */
{
    const app_api_t *const A = g.A;
    char s[24], *o;
    const char *msg;
    uint32_t el = 0;
    if (text) {
        A->status_clear();
        A->print_inverse(g.seenHost ? "USB" : "---", 2, 0, true, true, 14);
        const char *cap = g.txOn ? "TX" : g.lock ? "LOCK" : g.armed ? "ARM" : "";
        uint8_t w = 0;
        while (cap[w]) w++;
        if (w) A->print_inverse(cap, (uint8_t)(126u - 4u * w), 0, true, true, 126);
        if (g.txOn) { el = A->ticks_ms() - g.txStart; msg = "TX "; }
        else if (g.lock) msg = "LOCKED: HOST LOST";
        else if (g.reason == WHY_NOT_ARMED) msg = "REFUSED: NOT ARMED";
        else if (g.reason == WHY_TX_STATE) msg = "REFUSED: TX DISABLED";
        else if (g.reason == WHY_TOT) msg = "REFUSED: TOT";
        else if (!g.seenHost) msg = "NO HOST";
        else if (!g.armed) msg = "HOLD F 3S TO ARM";
        else msg = "READY";
        o = put(s, msg);
        if (g.txOn) { o = putu(o, (uint32_t)A->uidivmod(el, 1000u)); o = put(o, "S"); }
        *o = '\0';
        memset(A->fb[6], 0, 128);                /* строка сообщения */
        A->print_normal(s, 0, 0, 6);
        A->blit_page(7);
        A->blit_page(0);
    }
    A->print_normal(g.sq ? "1" : "0", 14, 0, 5);      /* RX0: цифра после «RX» */
    A->print_normal(g.tone ? "1" : "0", 35, 0, 5);    /* T0:  цифра после « T» */
    A->blit_page(6);
}

static void house(void)
{
    const app_api_t *const A = g.A;
    const uint32_t now = A->ticks_ms();
    const uint8_t f = flags();
    const uint8_t spk = (g.spk && g.sq && !g.txOn) ? 1u : 0u;
    if (spk != g.spkOn) { g.spkOn = spk; A->audio_path(spk != 0); }
    if (f != g.prevFlags || g.forceState || now - g.lastState >= STATE_MS) {
        if (send_state()) {              /* не ушло (хост не берёт) — повторим, как только сможет */
            g.prevFlags = f; g.forceState = 0; g.lastState = now;
        }
    }
    const uint8_t sec = g.txOn ? (uint8_t)A->uidivmod(now - g.txStart, 1000u) : 0u;
    if (sec != g.txSec) { g.txSec = sec; g.redraw |= RD_TEXT; }   /* таймер передачи тикает */
    if (g.redraw) { draw(g.redraw & RD_TEXT); g.redraw = 0; }
}

__attribute__((section(".text.entry"), used))
void app_main(const app_api_t *A)
{
    uint16_t ring[RING];           /* кольцо в стеке: 1 КиБ из ~5 доступных */
    app_beam_channel_t ch;
    g.A = A;
    g.ring = ring;
    g.key = APP_KEY_INVALID;
    g.stream = 1;
    g.muteSince = A->ticks_ms() - MUTE_MS;   /* записи разрешены */
    g.recovered = reset_was_wdt();
    load_cfg();
    /* На VFO с тоном (CTCSS/DCS) приём — только вместе с тоном, как у динамика рации. */
    if (A->beam_get) { A->beam_get(&ch); g.toneReq = ch.rx_codetype != 0u; }
    A->backlight_on();
    draw_static();                 /* заголовок и частота не меняются: один раз */
    g.redraw = RD_TEXT;            /* сразу показать свой экран и статус, не ждать события */
    g.forceState = 1;
    A->set_af(APP_AF_FM);
    A->delay_ms(50);
    A->audio_path(false);
    sampler_start();
    g.t0 = A->ticks_ms();
    while (!g.quit) {
        const uint32_t now = A->ticks_ms();
        if (!g.wdOn && now - g.t0 >= (g.recovered ? WDT_REARM_MS : WDT_ARM_MS) && wdt_ready()) {
#ifdef RB_WDT_TEST
            /* Сброс был, RESUME вернул нас: уйти самому, без нажатия EXIT — резидент
             * вернётся на экран, и сборку можно заменить с компьютера. */
            if (g.recovered) g.quit = 1;
            else
#endif
            { wdt_start(); g.wdOn = 1; }
        }
        if (g.wdOn && now - g.t0 < WDT_TEST_STOP_MS) wdt_feed();
        g.ser = A->serial_ctl(PORT, 0);
        if (g.ser & APP_SERIAL_TIMEOUT) g.nTo++;
        poll_serial();
        poll_sq();
        keys();
        tx_step();
        pump();
        house();
        A->backlight_update();
        A->delay_ms(1);
    }
    if (g.txOn) tx_off();
    sampler_stop();
    A->audio_path(false);
    A->set_af(APP_AF_MUTE);
}
