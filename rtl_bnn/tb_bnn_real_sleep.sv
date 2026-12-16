`timescale 1ns / 1ps
// ============================================================================
// tb_bnn_real_sleep.sv
// Verifies bnn_core_top (FEAT_DIM=8, 5-class) using REAL exported Sleep-EDF-20
// mRMR Top-8 ROM weights and 100 REAL human sleep epochs!
// ============================================================================

module tb_bnn_real_sleep;

    localparam int FEAT_DIM    = 8;
    localparam int NUM_CLASSES = 5;
    localparam int Q_FRAC      = 10;
    localparam int NUM_TESTS   = 100;

    logic clk = 1'b0;
    logic rst_n = 1'b0;
    logic start = 1'b0;
    logic busy, done;
    logic [3*FEAT_DIM*16-1:0] x_in_flat;
    logic [2:0]  pred_class;
    logic [15:0] perf_cycles;
    logic [63:0] dbg_h0, dbg_h1, dbg_h2, dbg_h_out;

    always #5 clk = ~clk;

    bnn_core_top #(
        .FEAT_DIM     (FEAT_DIM),
        .HIDDEN_DIM   (64),
        .NUM_CLASSES  (NUM_CLASSES),
        .Q_FRAC       (Q_FRAC),
        .USE_ROM_INIT (1),
        .ROM_DIR      ("hw_rom_mrmr8")
    ) dut (
        .clk         (clk),
        .rst_n       (rst_n),
        .start       (start),
        .busy        (busy),
        .done        (done),
        .x_in_flat   (x_in_flat),
        .pred_class  (pred_class),
        .perf_cycles (perf_cycles),
        .dbg_h0      (dbg_h0),
        .dbg_h1      (dbg_h1),
        .dbg_h2      (dbg_h2),
        .dbg_h_out   (dbg_h_out)
    );

    logic [15:0] test_x_mem   [0:NUM_TESTS*3*FEAT_DIM-1];
    logic [3:0]  test_pt_mem  [0:NUM_TESTS-1];
    logic [3:0]  test_lbl_mem [0:NUM_TESTS-1];

    int match_pt = 0;
    int correct_lbl = 0;

    initial begin
        $readmemh("hw_rom_mrmr8/test_x_q16.mem",   test_x_mem);
        $readmemh("hw_rom_mrmr8/test_pred_pt.mem", test_pt_mem);
        $readmemh("hw_rom_mrmr8/test_label.mem",   test_lbl_mem);

        rst_n = 1'b0;
        repeat (5) @(posedge clk);
        rst_n = 1'b1;
        repeat (2) @(posedge clk);

        for (int n = 0; n < NUM_TESTS; n++) begin
            for (int k = 0; k < 3*FEAT_DIM; k++) begin
                x_in_flat[k*16 +: 16] = test_x_mem[n*3*FEAT_DIM + k];
            end

            @(negedge clk); start = 1'b1;
            @(negedge clk); start = 1'b0;

            wait (done === 1'b1);
            @(posedge clk);

            if (pred_class === test_pt_mem[n][2:0])  match_pt++;
            if (pred_class === test_lbl_mem[n][2:0]) correct_lbl++;
        end

        $display("================================================================");
        $display("REAL Sleep-EDF-20 Hardware Verification (100 Real Human Epochs)");
        $display("  RTL vs. PyTorch FP32 Match : %0d / %0d (%.1f%%)", match_pt, NUM_TESTS, match_pt * 100.0 / NUM_TESTS);
        $display("  RTL Real Sleep Staging Acc : %0d / %0d (%.1f%%)", correct_lbl, NUM_TESTS, correct_lbl * 100.0 / NUM_TESTS);
        $display("  Measured Inference Latency : %0d clock cycles (%.2f us @ 100 MHz)", perf_cycles, perf_cycles * 0.01);
        $display("================================================================");
        $finish;
    end

endmodule
