`timescale 1ns / 1ps
// ============================================================================
// bnn_axi_lite_wrapper.v
// Standard AXI4-Lite Slave Wrapper for bnn_core_top (FEAT_DIM=8, 5-Class)
// Designed for direct attachment to PL-embedded RISC-V (PicoRV32) or Zynq PS.
//
// Register Map (Base e.g. 0x1000_0000):
//   0x00 CTRL        [W]   bit[0]=start (auto-clears)
//   0x04 STATUS      [R/W] bit[0]=busy (RO), bit[1]=done_sticky (W1C)
//   0x08 RESULT      [R]   bits[2:0]=pred_class (0=W,1=N1,2=N2,3=N3,4=REM)
//   0x0C PERF_CYCLES [R]   bits[15:0]=measured inference clock cycles
//   0x40..0x6C X_IN[0..11] [R/W] 12 x 32-bit words = 24 x INT16 Q6.10 features
//                          word k packs {x_in[2k+1], x_in[2k]}
// ============================================================================

module bnn_axi_lite_wrapper #(
    parameter integer FEAT_DIM     = 8,
    parameter integer NUM_CLASSES  = 5,
    parameter integer Q_FRAC       = 10,
    parameter integer USE_ROM_INIT = 1,
    parameter         ROM_DIR      = "../sleep_bnn/hw_rom_mrmr8"
)(
    input  wire        aclk,
    input  wire        aresetn,

    // AXI4-Lite Write Address Channel
    input  wire [7:0]  s_axi_awaddr,
    input  wire        s_axi_awvalid,
    output reg         s_axi_awready,

    // AXI4-Lite Write Data Channel
    input  wire [31:0] s_axi_wdata,
    input  wire [3:0]  s_axi_wstrb,
    input  wire        s_axi_wvalid,
    output reg         s_axi_wready,

    // AXI4-Lite Write Response Channel
    output reg  [1:0]  s_axi_bresp,
    output reg         s_axi_bvalid,
    input  wire        s_axi_bready,

    // AXI4-Lite Read Address Channel
    input  wire [7:0]  s_axi_araddr,
    input  wire        s_axi_arvalid,
    output reg         s_axi_arready,

    // AXI4-Lite Read Data Channel
    output reg  [31:0] s_axi_rdata,
    output reg  [1:0]  s_axi_rresp,
    output reg         s_axi_rvalid,
    input  wire        s_axi_rready,

    // Interrupt output (active high when done_sticky is set)
    output wire        irq_done
);

    // ========================================================================
    // Internal CSR & Feature Input Buffer (12 x 32-bit = 384 bits = 24 x INT16)
    // ========================================================================
    reg         core_start;
    wire        core_busy;
    wire        core_done;
    wire [2:0]  core_pred;
    wire [15:0] core_cycles;
    wire [63:0] dbg_h0, dbg_h1, dbg_h2, dbg_h_out;

    reg         done_sticky;
    reg [31:0]  x_in_regs [0:11];

    wire [3*FEAT_DIM*16-1:0] x_in_flat;
    genvar g;
    generate
        for (g = 0; g < 12; g = g + 1) begin : gen_pack
            assign x_in_flat[g*32 +: 32] = x_in_regs[g];
        end
    endgenerate

    assign irq_done = done_sticky;

    bnn_core_top #(
        .FEAT_DIM     (FEAT_DIM),
        .HIDDEN_DIM   (64),
        .NUM_CLASSES  (NUM_CLASSES),
        .Q_FRAC       (Q_FRAC),
        .USE_ROM_INIT (USE_ROM_INIT),
        .ROM_DIR      (ROM_DIR)
    ) u_bnn_core (
        .clk         (aclk),
        .rst_n       (aresetn),
        .start       (core_start),
        .busy        (core_busy),
        .done        (core_done),
        .x_in_flat   (x_in_flat),
        .pred_class  (core_pred),
        .perf_cycles (core_cycles),
        .dbg_h0      (dbg_h0),
        .dbg_h1      (dbg_h1),
        .dbg_h2      (dbg_h2),
        .dbg_h_out   (dbg_h_out)
    );

    // ========================================================================
    // AXI4-Lite Write Logic
    // ========================================================================
    reg       aw_latched, w_latched;
    reg [7:0] aw_addr_reg;
    reg [31:0] w_data_reg;

    integer i;
    always @(posedge aclk or negedge aresetn) begin
        if (!aresetn) begin
            s_axi_awready <= 1'b0;
            s_axi_wready  <= 1'b0;
            s_axi_bvalid  <= 1'b0;
            s_axi_bresp   <= 2'b00;
            aw_latched    <= 1'b0;
            w_latched     <= 1'b0;
            aw_addr_reg   <= 8'd0;
            w_data_reg    <= 32'd0;
            core_start    <= 1'b0;
            done_sticky   <= 1'b0;
            for (i = 0; i < 12; i = i + 1) x_in_regs[i] <= 32'd0;
        end else begin
            core_start <= 1'b0;
            if (core_done) done_sticky <= 1'b1;

            // Accept AW
            if (!aw_latched && s_axi_awvalid && !s_axi_bvalid) begin
                s_axi_awready <= 1'b1;
                aw_latched    <= 1'b1;
                aw_addr_reg   <= s_axi_awaddr;
            end else begin
                s_axi_awready <= 1'b0;
            end

            // Accept W
            if (!w_latched && s_axi_wvalid && !s_axi_bvalid) begin
                s_axi_wready <= 1'b1;
                w_latched    <= 1'b1;
                w_data_reg   <= s_axi_wdata;
            end else begin
                s_axi_wready <= 1'b0;
            end

            // Execute write when both AW and W are latched
            if (aw_latched && w_latched && !s_axi_bvalid) begin
                aw_latched   <= 1'b0;
                w_latched    <= 1'b0;
                s_axi_bvalid <= 1'b1;
                s_axi_bresp  <= 2'b00; // OKAY

                if (aw_addr_reg == 8'h00) begin
                    if (w_data_reg[0] && !core_busy) begin
                        core_start  <= 1'b1;
                        done_sticky <= 1'b0;
                    end
                end else if (aw_addr_reg == 8'h04) begin
                    if (w_data_reg[1]) done_sticky <= 1'b0; // W1C
                end else if (aw_addr_reg >= 8'h40 && aw_addr_reg <= 8'h6C) begin
                    x_in_regs[(aw_addr_reg - 8'h40) >> 2] <= w_data_reg;
                end
            end else if (s_axi_bvalid && s_axi_bready) begin
                s_axi_bvalid <= 1'b0;
            end
        end
    end

    // ========================================================================
    // AXI4-Lite Read Logic
    // ========================================================================
    always @(posedge aclk or negedge aresetn) begin
        if (!aresetn) begin
            s_axi_arready <= 1'b0;
            s_axi_rvalid  <= 1'b0;
            s_axi_rresp   <= 2'b00;
            s_axi_rdata   <= 32'd0;
        end else begin
            if (!s_axi_rvalid && s_axi_arvalid && !s_axi_arready) begin
                s_axi_arready <= 1'b1;
                s_axi_rvalid  <= 1'b1;
                s_axi_rresp   <= 2'b00;

                if (s_axi_araddr == 8'h00)
                    s_axi_rdata <= 32'd0;
                else if (s_axi_araddr == 8'h04)
                    s_axi_rdata <= {30'd0, done_sticky, core_busy};
                else if (s_axi_araddr == 8'h08)
                    s_axi_rdata <= {29'd0, core_pred};
                else if (s_axi_araddr == 8'h0C)
                    s_axi_rdata <= {16'd0, core_cycles};
                else if (s_axi_araddr >= 8'h40 && s_axi_araddr <= 8'h6C)
                    s_axi_rdata <= x_in_regs[(s_axi_araddr - 8'h40) >> 2];
                else
                    s_axi_rdata <= 32'hDEAD_BEEF;
            end else begin
                s_axi_arready <= 1'b0;
                if (s_axi_rvalid && s_axi_rready)
                    s_axi_rvalid <= 1'b0;
            end
        end
    end

endmodule
