/* Сценарий линковки overlay-приложения Radio Bridge.
 *
 * Блоб исполняется из оверлея в RAM — секторного кэша PY25Q16 (тот же адрес,
 * что и RAM-заглушка multiboot; одновременно они не активны). Код, rodata,
 * data и bss должны уложиться в 4 КиБ оверлея. objcopy -O binary выдаёт
 * text+rodata+data; загрузчик обнуляет оверлей перед копированием, так что
 * bss стартует чистым.
 *
 * APP_VMA должен совпадать с ADDR(.mb_workspace) в Core/py32f071xb.ld прошивки.
 * Значение передаётся из build.sh; здесь только запасное для проверки размера.
 * Копия app.ld из KISS TNC ( прошивка F4HWN, Apache-2.0). */

APP_VMA    = DEFINED(APP_VMA) ? APP_VMA : 0x20000280;
APP_LENGTH = 0x1000;       /* 4 КиБ оверлея */

ENTRY(app_main)

MEMORY {
    APP (rwx) : ORIGIN = APP_VMA, LENGTH = APP_LENGTH
}

SECTIONS {
    .app APP_VMA : {
        KEEP(*(.text.entry))      /* app_main закреплён на смещении 0 */
        *(.text .text.*)
        *(.rodata .rodata.*)
        . = ALIGN(4);
        *(.data .data.*)
        . = ALIGN(4);
        __app_bss_start = .;
        *(.bss .bss.* COMMON)
        . = ALIGN(4);
        __app_bss_end = .;
    } > APP

    __app_end = .;
    ASSERT(__app_end <= APP_VMA + APP_LENGTH,
           "Radio Bridge overlay app overflows the 4 KiB overlay")

    /DISCARD/ : { *(.ARM.exidx*) *(.ARM.extab*) *(.eh_frame*) *(.comment) *(.note.*) }
}
