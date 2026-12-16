`timescale 1ns / 1ps
// ============================================================================
// tb_bnn_axi_soc.sv
// End-to-End AXI4-Lite Bus Verification of bnn_axi_lite_wrapper + bnn_core_top
// Emulates the exact RV32I firmware (sleep_bnn_fw.c) AXI4-Lite transactions
// on 100 REAL Sleep-EDF-20 human sleep epochs!
// ============================================================================

module tb_bnn_axi_soc;

    localparam int NUM_TESTS = 100;
    localparam int FEAT_DIM  = 8;

    logic        aclk = 1'b0;
    logic        aresetn = 1'b0;
    logic [7:0]  awaddr = 8'd0;
    logic        awvalid = 1'b0;
    logic        awready;
    logic [31:0] wdata = 32'd0;
    logic [3:0]  wstrb = 4'hF;
    logic        wvalid = 1'b0;
    logic        wready;
    logic [1:0]  bresp;
    logic        bvalid;
    logic        bready = 1'b0;
    logic [7:0]  araddr = 8'd0;
    logic        arvalid = 1'b0;
    logic        arready;
    logic [31:0] rdata;
    logic [1:0]  rresp;
    logic        rvalid;
    logic        rready = 1'b0;
    logic        irq_done;

    always #5 aclk = ~aclk; // 100 MHz

    bnn_axi_lite_wrapper #(
        .FEAT_DIM     (FEAT_DIM),
        .NUM_CLASSES  (5),
        .Q_FRAC       (10),
        .USE_ROM_INIT (1),
        .ROM_DIR      ("hw_rom_mrmr8")
    ) dut (
        .aclk          (aclk),
        .aresetn       (aresetn),
        .s_axi_awaddr  (awaddr),
        .s_axi_awvalid (awvalid),
        .s_axi_awready (awready),
        .s_axi_wdata   (wdata),
        .s_axi_wstrb   (wstrb),
        .s_axi_wvalid  (wvalid),
        .s_axi_wready  (wready),
        .s_axi_bresp   (bresp),
        .s_axi_bvalid  (bvalid),
        .s_axi_bready  (bready),
        .s_axi_araddr  (araddr),
        .s_axi_arvalid (arvalid),
        .s_axi_arready (arready),
        .s_axi_rdata   (rdata),
        .s_axi_rresp   (rresp),
        .s_axi_rvalid  (rvalid),
        .s_axi_rready  (rready),
        .irq_done      (irq_done)
    );

    // AXI4-Lite Write Task
    task automatic axi_write(input logic [7:0] addr, input logic [31:0] data);
        @(negedge aclk);
        awaddr  = addr;
        awvalid = 1'b1;
        wdata   = data;
        wvalid  = 1'b1;
        bready  = 1'b1;
        fork
            begin
                @(posedge aclk);
                while (!awready) @(posedge aclk);
                @(negedge aclk);
                awvalid = 1'b0;
            end
            begin
                @(posedge aclk);
                while (!wready) @(posedge aclk);
                @(negedge aclk);
                wvalid = 1'b0;
            end
        join
        @(posedge aclk);
        while (!bvalid) @(posedge aclk);
        @(negedge aclk);
        bready = 1'b0;
    endtask

    // AXI4-Lite Read Task (handles same-cycle arready + rvalid cleanly)
    task automatic axi_read(input logic [7:0] addr, output logic [31:0] data);
        @(negedge aclk);
        araddr  = addr;
        arvalid = 1'b1;
        rready  = 1'b0;
        @(posedge aclk);
        while (!arready) @(posedge aclk);
        @(negedge aclk);
        arvalid = 1'b0;
        rready  = 1'b1;
        @(posedge aclk);
        while (!rvalid) @(posedge aclk);
        data = rdata;
        @(negedge aclk);
        rready = 1'b0;
    endtask

    logic [15:0] test_x_mem   [0:NUM_TESTS*3*FEAT_DIM-1];
    logic [3:0]  test_pt_mem  [0:NUM_TESTS-1];
    logic [3:0]  test_lbl_mem [0:NUM_TESTS-1];

    int match_pt = 0;
    int correct_lbl = 0;
    logic [31:0] status_val, res_val, cyc_val;

    initial begin
        $readmemh("hw_rom_mrmr8/test_x_q16.mem",   test_x_mem);
        $readmemh("hw_rom_mrmr8/test_pred_pt.mem", test_pt_mem);
        $readmemh("hw_rom_mrmr8/test_label.mem",   test_lbl_mem);

        aresetn = 1'b0;
        repeat (5) @(posedge aclk);
        aresetn = 1'b1;
        repeat (2) @(posedge aclk);

        for (int n = 0; n < NUM_TESTS; n++) begin
            // 1. Write 12 x 32-bit packed features (0x40..0x6C)
            for (int k = 0; k < 12; k++) begin
                logic [31:0] word;
                word = {test_x_mem[n*24 + 2*k + 1], test_x_mem[n*24 + 2*k]};
                axi_write(8'h40 + 8'(k * 4), word);
            end

            // 2. Trigger CTRL.start (0x00)
            axi_write(8'h00, 32'h1);

            // 3. Wait for IRQ / poll STATUS.done_sticky (0x04)
            wait (irq_done === 1'b1);
            axi_read(8'h04, status_val);
            if (!status_val[1]) $fatal(1, "Expected STATUS.done_sticky == 1!");

            // 4. Read RESULT (0x08) & PERF_CYCLES (0x0C)
            axi_read(8'h08, res_val);
            axi_read(8'h0C, cyc_val);

            // 5. Clear sticky done (W1C)
            axi_write(8'h04, 32'h2);

            if (res_val[2:0] === test_pt_mem[n][2:0])  match_pt++;
            if (res_val[2:0] === test_lbl_mem[n][2:0]) correct_lbl++;
        end

        $display("================================================================");
        $display("AXI4-Lite SoC Verification (100 REAL Sleep-EDF-20 Human Epochs)");
        $display("  AXI-Lite vs. PyTorch FP32 Match : %0d / %0d (%.1f%%)", match_pt, NUM_TESTS, match_pt * 100.0 / NUM_TESTS);
        $display("  AXI-Lite Real Sleep Staging Acc : %0d / %0d (%.1f%%)", correct_lbl, NUM_TESTS, correct_lbl * 100.0 / NUM_TESTS);
        $display("  Measured Core Inference Latency : %0d cycles (%.2f us @ 100 MHz)", cyc_val[15:0], cyc_val[15:0] * 0.01);
        $display("================================================================");
        $finish;
    end

endmodule
