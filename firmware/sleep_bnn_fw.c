/*
 * sleep_bnn_fw.c
 * Bare-Metal RV32I Firmware for PL-Embedded Tiny RISC-V (PicoRV32)
 * Drives bnn_axi_lite_wrapper at 0x1000_0000 for Real-Time Sleep Staging.
 */
#include <stdint.h>

#define BNN_BASE        0x10000000U
#define BNN_CTRL        (*(volatile uint32_t *)(BNN_BASE + 0x00U))
#define BNN_STATUS      (*(volatile uint32_t *)(BNN_BASE + 0x04U))
#define BNN_RESULT      (*(volatile uint32_t *)(BNN_BASE + 0x08U))
#define BNN_PERF_CYCLES (*(volatile uint32_t *)(BNN_BASE + 0x0CU))
#define BNN_X_IN(k)     (*(volatile uint32_t *)(BNN_BASE + 0x40U + ((k) * 4U)))

#define UART_TX_DATA    (*(volatile uint32_t *)0x30000000U)
#define UART_TX_READY   (*(volatile uint32_t *)0x30000004U)

static const char *STAGE_NAMES[5] = { "W", "N1", "N2", "N3", "REM" };

static inline void uart_putc(char c) {
    while (!UART_TX_READY) { }
    UART_TX_DATA = (uint32_t)(uint8_t)c;
}

static void uart_puts(const char *s) {
    while (*s) uart_putc(*s++);
}

/**
 * Run one 3-window x 8-feature (24 x Q6.10 INT16) sleep epoch through
 * the AXI4-Lite BNN hardware accelerator and return predicted stage (0..4).
 */
uint32_t bnn_hw_infer(const int16_t feat_3x8[24], uint32_t *out_cycles) {
    // 1. Pack 24 x INT16 into 12 x 32-bit AXI4-Lite writes
    for (uint32_t k = 0; k < 12; k++) {
        uint32_t lo = (uint16_t)feat_3x8[2 * k];
        uint32_t hi = (uint16_t)feat_3x8[2 * k + 1];
        BNN_X_IN(k) = (hi << 16) | lo;
    }

    // 2. Trigger inference (auto-clears sticky done)
    BNN_CTRL = 1U;

    // 3. Poll STATUS[1] (done_sticky)
    while ((BNN_STATUS & 0x2U) == 0U) { }

    // 4. Read 5-class result and measured hardware cycle count
    uint32_t pred = BNN_RESULT & 0x7U;
    if (out_cycles) *out_cycles = BNN_PERF_CYCLES & 0xFFFFU;

    // 5. Clear sticky done (W1C)
    BNN_STATUS = 0x2U;
    return pred;
}

int main(void) {
    int16_t sample_epoch[24] = {0};
    uint32_t cycles = 0;
    uint32_t stage = bnn_hw_infer(sample_epoch, &cycles);
    uart_puts("[Sleep-BNN SoC] Stage=");
    uart_puts(stage < 5 ? STAGE_NAMES[stage] : "?");
    uart_puts("\r\n");
    return (int)stage;
}
