`timescale 1ns / 1ps
// ============================================================================
// tb_bnn_core.sv
// Self-checking SystemVerilog Testbench for 5-Class Sleep Staging BNN Core.
// Verifies bit-exact equivalence of h0, h1, h2, h_out (OR residual), and
// 5-class pred_class against an independent Golden Behavioral Reference.
// ============================================================================

module tb_bnn_core;

    localparam int FEAT_DIM    = 7;
    localparam int HIDDEN_DIM  = 64;
    localparam int NUM_CLASSES = 5;
    localparam int Q_FRAC      = 10;
    localparam int NUM_TESTS   = 50;

    logic clk = 1'b0;
    logic rst_n = 1'b0;
    logic start = 1'b0;
    logic busy;
    logic done;
    logic [3*FEAT_DIM*16-1:0] x_in_flat;
    logic [2:0]  pred_class;
    logic [15:0] perf_cycles;
    logic [63:0] dbg_h0, dbg_h1, dbg_h2, dbg_h_out;

    // 100 MHz clock (10 ns period)
    always #5 clk = ~clk;

    // Instantiate DUT (USE_ROM_INIT=0 for standalone self-contained test;
    // set USE_ROM_INIT=1 once export_sleep_bnn_hw.py generates hw_rom/*.mem)
    bnn_core_top #(
        .FEAT_DIM     (FEAT_DIM),
        .HIDDEN_DIM   (HIDDEN_DIM),
        .NUM_CLASSES  (NUM_CLASSES),
        .Q_FRAC       (Q_FRAC),
        .USE_ROM_INIT (0)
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

    // Popcount helper for golden model
    function automatic int golden_popcnt64(input logic [63:0] a, input logic [63:0] w);
        int cnt = 0;
        logic [63:0] x = ~(a ^ w);
        for (int b = 0; b < 64; b++) cnt += x[b];
        return cnt;
    endfunction

    // Independent Golden Reference (exact match to Python Q6.10 folded model)
    task automatic run_golden(
        input  logic [3*FEAT_DIM*16-1:0] x_flat,
        output logic [63:0] g_h0,
        output logic [63:0] g_h1,
        output logic [63:0] g_h2,
        output logic [63:0] g_hout,
        output logic [2:0]  g_pred
    );
        logic signed [15:0] x_arr [0:3*FEAT_DIM-1];
        logic signed [15:0] x_f   [0:FEAT_DIM-1];
        longint acc;
        int z0, p, best_c, best_s, sc;

        for (int i = 0; i < 3*FEAT_DIM; i++)
            x_arr[i] = x_flat[i*16 +: 16];

        // Stage 1: Conv1d
        for (int o = 0; o < FEAT_DIM; o++) begin
            acc = 0;
            for (int d = 0; d < FEAT_DIM; d++) begin
                for (int t = 0; t < 3; t++) begin
                    acc += longint'(x_arr[t*FEAT_DIM + d]) * longint'(dut.w_conv_rom[o*21 + d*3 + t]);
                end
            end
            x_f[o] = 16'(acc >>> Q_FRAC) + dut.b_conv_rom[o];
        end

        // Stage 2: in_bl
        for (int j = 0; j < HIDDEN_DIM; j++) begin
            z0 = 0;
            for (int d = 0; d < FEAT_DIM; d++) begin
                z0 += dut.w_in_rom[j][d] ? int'(x_f[d]) : -int'(x_f[d]);
            end
            g_h0[j] = (z0 >= int'(dut.tau_in_rom[j])) ? 1'b1 : 1'b0;
        end

        // Stage 3: res_bl1
        for (int j = 0; j < HIDDEN_DIM; j++) begin
            p = golden_popcnt64(g_h0, dut.w_res1_rom[j]);
            g_h1[j] = (p >= int'(dut.t_res1_rom[j])) ? 1'b1 : 1'b0;
        end

        // Stage 4: res_bl2
        for (int j = 0; j < HIDDEN_DIM; j++) begin
            p = golden_popcnt64(g_h1, dut.w_res2_rom[j]);
            g_h2[j] = (p >= int'(dut.t_res2_rom[j])) ? 1'b1 : 1'b0;
        end

        // Stage 5: 64-bit OR residual
        g_hout = g_h0 | g_h2;

        // Stage 6: 5-class output + Argmax
        best_c = 0;
        best_s = (golden_popcnt64(g_hout, dut.w_out_rom[0]) << 8) + int'(dut.b_out_rom[0]);
        for (int c = 1; c < NUM_CLASSES; c++) begin
            sc = (golden_popcnt64(g_hout, dut.w_out_rom[c]) << 8) + int'(dut.b_out_rom[c]);
            if (sc > best_s) begin
                best_s = sc;
                best_c = c;
            end
        end
        g_pred = best_c[2:0];
    endtask

    int pass_cnt = 0;
    int fail_cnt = 0;

    initial begin
        // Populate DUT ROMs with deterministic pseudo-random weights/thresholds
        for (int i = 0; i < 147; i++) dut.w_conv_rom[i] = 16'($signed($urandom_range(0, 2048) - 1024));
        for (int i = 0; i < 7;   i++) dut.b_conv_rom[i] = 16'($signed($urandom_range(0, 512) - 256));
        for (int i = 0; i < 64;  i++) begin
            dut.w_in_rom[i]   = 8'($urandom());
            dut.tau_in_rom[i] = 16'($signed($urandom_range(0, 2048) - 1024));
            dut.w_res1_rom[i] = {$urandom(), $urandom()};
            dut.t_res1_rom[i] = 8'($urandom_range(26, 38));
            dut.w_res2_rom[i] = {$urandom(), $urandom()};
            dut.t_res2_rom[i] = 8'($urandom_range(26, 38));
        end
        for (int c = 0; c < NUM_CLASSES; c++) begin
            dut.w_out_rom[c] = {$urandom(), $urandom()};
            dut.b_out_rom[c] = 16'($signed($urandom_range(0, 512) - 256));
        end

        // Reset pulse
        rst_n = 1'b0;
        repeat (5) @(posedge clk);
        rst_n = 1'b1;
        repeat (2) @(posedge clk);

        for (int t = 0; t < NUM_TESTS; t++) begin
            logic [63:0] g_h0, g_h1, g_h2, g_hout;
            logic [2:0]  g_pred;

            // Generate random Q6.10 standardized EEG features in [-3.0, +3.0]
            for (int k = 0; k < 3*FEAT_DIM; k++) begin
                x_in_flat[k*16 +: 16] = 16'($signed($urandom_range(0, 6144) - 3072));
            end

            run_golden(x_in_flat, g_h0, g_h1, g_h2, g_hout, g_pred);

            // Launch DUT cleanly on negedge
            @(negedge clk);
            start = 1'b1;
            @(negedge clk);
            start = 1'b0;

            wait (done === 1'b1);
            @(posedge clk);

            if (dbg_h0 === g_h0 && dbg_h1 === g_h1 && dbg_h2 === g_h2 &&
                dbg_h_out === g_hout && pred_class === g_pred) begin
                pass_cnt++;
            end else begin
                fail_cnt++;
                $display("[FAIL] Test %0d: pred=%0d (exp %0d) | h0=%h (exp %h) | hout=%h (exp %h)",
                         t, pred_class, g_pred, dbg_h0, g_h0, dbg_h_out, g_hout);
            end
        end

        $display("============================================================");
        $display("BNN Core Self-Test Complete: %0d / %0d PASSED (%0d FAILED)", pass_cnt, NUM_TESTS, fail_cnt);
        $display("Measured Inference Latency : %0d clock cycles (%.2f us @ 100 MHz)", perf_cycles, perf_cycles * 0.01);
        $display("============================================================");
        if (fail_cnt == 0) $display("STATUS: ALL BIT-EXACT CHECKS PASSED!");
        else               $fatal(1, "STATUS: VERIFICATION FAILED!");
        $finish;
    end

endmodule
