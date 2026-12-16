`timescale 1ns / 1ps
// ============================================================================
// bnn_core_top.v (Ultra-Compact Area-Optimized Sync-BRAM Edition)
// Hardware Inference Core for 8-Feature 5-Class Sleep Staging
// Architecture: Temp3W_Res_STE_BN_BNN (1 DSP48E1, 1 Unified Sync BRAM, ~393 cyc)
//
// Area Optimization:
//   - 1 unified 256x64-bit synchronous BRAM (res1 + res2 + out) -> infers RAMB!
//   - 1 shared 0-DSP bnn_xnor_popcount64 lane (~165 LUTs) reused by Stage 3/4/6
//   - 1 shared 0-DSP 8-input Add/Sub lane for Stage 2 (in_bl)
//   - 1 shared DSP48E1 for Stage 1 (temp_conv)
//   - Pure combinational 64-bit OR-gate residual (h_out = h0 | h2), 0 cycles
//   - Latency: ~393 cycles (3.93 us @ 100 MHz) vs. 30,000,000 us sleep epoch!
// ============================================================================

module bnn_core_top #(
    parameter integer FEAT_DIM     = 8,
    parameter integer HIDDEN_DIM   = 64,
    parameter integer NUM_CLASSES  = 5,
    parameter integer Q_FRAC       = 10,
    parameter integer USE_ROM_INIT = 1,
    parameter         ROM_DIR      = "../sleep_bnn/hw_rom_mrmr8"
)(
    input  wire                        clk,
    input  wire                        rst_n,

    input  wire                        start,
    output reg                         busy,
    output reg                         done,

    // 3-window x FEAT_DIM Q6.10 signed INT16 input (index = t*FEAT_DIM + d)
    input  wire [3*FEAT_DIM*16-1:0]    x_in_flat,

    output reg  [2:0]                  pred_class,
    output reg  [15:0]                 perf_cycles,

    output reg  [HIDDEN_DIM-1:0]       dbg_h0,
    output reg  [HIDDEN_DIM-1:0]       dbg_h1,
    output reg  [HIDDEN_DIM-1:0]       dbg_h2,
    output wire [HIDDEN_DIM-1:0]       dbg_h_out
);

    // ========================================================================
    // Synchronous On-Chip Parameter ROMs (BRAM-Friendly 1-Cycle Registered Read)
    // ========================================================================
    (* rom_style = "block" *) reg signed [15:0] w_conv_rom    [0:255]; // 192 used
    reg signed [15:0] b_conv_rom    [0:FEAT_DIM-1];
    (* rom_style = "block" *) reg        [7:0]  w_in_rom      [0:63];
    (* rom_style = "block" *) reg signed [15:0] tau_in_rom    [0:63];
    (* rom_style = "block" *) reg        [63:0] w_bin_bram    [0:255]; // [0..63]res1, [64..127]res2, [128..132]out
    (* rom_style = "block" *) reg        [7:0]  t_bin_bram    [0:127]; // [0..63]res1, [64..127]res2
    reg signed [15:0] b_out_rom     [0:NUM_CLASSES-1];

    generate
        if (USE_ROM_INIT != 0) begin : gen_rom_init
            initial begin
                $readmemh({ROM_DIR, "/w_conv_q16.mem"},        w_conv_rom);
                $readmemh({ROM_DIR, "/b_conv_q16.mem"},        b_conv_rom);
                $readmemh({ROM_DIR, "/w_in_bin.mem"},          w_in_rom);
                $readmemh({ROM_DIR, "/tau_in_q16.mem"},        tau_in_rom);
                $readmemh({ROM_DIR, "/w_bin_unified_64b.mem"}, w_bin_bram);
                $readmemh({ROM_DIR, "/t_bin_unified_8b.mem"},  t_bin_bram);
                $readmemh({ROM_DIR, "/b_out_q16.mem"},         b_out_rom);
            end
        end
    endgenerate

    // ========================================================================
    // Unpack 3 x FEAT_DIM inputs
    // ========================================================================
    wire signed [15:0] x_in [0:3*FEAT_DIM-1];
    genvar gx;
    generate
        for (gx = 0; gx < 3*FEAT_DIM; gx = gx + 1) begin : gen_unpack
            assign x_in[gx] = x_in_flat[gx*16 +: 16];
        end
    endgenerate

    // ========================================================================
    // FSM States
    // ========================================================================
    localparam [3:0]
        S_IDLE      = 4'd0,
        S_CONV_PRE  = 4'd1,
        S_CONV      = 4'd2,
        S_INBL_PRE  = 4'd3,
        S_INBL      = 4'd4,
        S_RES1_PRE  = 4'd5,
        S_RES1      = 4'd6,
        S_RES2_PRE  = 4'd7,
        S_RES2      = 4'd8,
        S_OUT_PRE   = 4'd9,
        S_OUT       = 4'd10,
        S_DONE      = 4'd11;

    reg [3:0] state;

    // Stage 1: Conv1d registers & 1-cycle sync ROM read
    reg [3:0] conv_o, conv_d;
    reg [1:0] conv_t;
    reg [7:0] conv_rd_addr;
    reg signed [15:0] w_conv_q;
    reg signed [15:0] x_val_q;
    reg signed [39:0] conv_acc;
    reg signed [15:0] x_feat [0:FEAT_DIM-1];

    wire [5:0] x_in_idx = (conv_t * FEAT_DIM) + conv_d;
    wire signed [31:0] conv_prod     = x_val_q * w_conv_q;
    wire signed [39:0] conv_acc_next = conv_acc + {{8{conv_prod[31]}}, conv_prod};
    wire signed [39:0] conv_shifted  = conv_acc_next >>> Q_FRAC;
    wire signed [15:0] conv_result   = conv_shifted[15:0] + b_conv_rom[conv_o];

    // Stage 2: 1-lane Add/Sub with sync ROM read
    reg [5:0]  inbl_rd_addr;
    reg [5:0]  inbl_wr_idx;
    reg [7:0]  w_in_q;
    reg signed [15:0] tau_in_q;

    wire signed [19:0] s0 = w_in_q[0] ? {{4{x_feat[0][15]}}, x_feat[0]} : -{{4{x_feat[0][15]}}, x_feat[0]};
    wire signed [19:0] s1 = w_in_q[1] ? {{4{x_feat[1][15]}}, x_feat[1]} : -{{4{x_feat[1][15]}}, x_feat[1]};
    wire signed [19:0] s2 = w_in_q[2] ? {{4{x_feat[2][15]}}, x_feat[2]} : -{{4{x_feat[2][15]}}, x_feat[2]};
    wire signed [19:0] s3 = w_in_q[3] ? {{4{x_feat[3][15]}}, x_feat[3]} : -{{4{x_feat[3][15]}}, x_feat[3]};
    wire signed [19:0] s4 = w_in_q[4] ? {{4{x_feat[4][15]}}, x_feat[4]} : -{{4{x_feat[4][15]}}, x_feat[4]};
    wire signed [19:0] s5 = w_in_q[5] ? {{4{x_feat[5][15]}}, x_feat[5]} : -{{4{x_feat[5][15]}}, x_feat[5]};
    wire signed [19:0] s6 = w_in_q[6] ? {{4{x_feat[6][15]}}, x_feat[6]} : -{{4{x_feat[6][15]}}, x_feat[6]};
    wire signed [19:0] s7 = (FEAT_DIM >= 8) ? (w_in_q[7] ? {{4{x_feat[7][15]}}, x_feat[7]} : -{{4{x_feat[7][15]}}, x_feat[7]}) : 20'sd0;
    wire signed [19:0] z0 = s0 + s1 + s2 + s3 + s4 + s5 + s6 + s7;
    wire signed [19:0] tau_ext = {{4{tau_in_q[15]}}, tau_in_q};
    wire inbl_fire = (z0 >= tau_ext);

    // Activation registers & Stage 5 (0-cycle 64-bit OR residual)
    reg [63:0] h0_reg;
    reg [63:0] h1_reg;
    reg [63:0] h2_reg;
    wire [63:0] h_out_comb = h0_reg | h2_reg;
    assign dbg_h_out = h_out_comb;

    // Stage 3/4/6: Unified Synchronous BRAM + 1 Shared XNOR-Popcount64 Unit
    reg [7:0]  bin_rd_addr;
    reg [5:0]  bin_wr_idx;
    reg [63:0] w_bin_q;
    reg [7:0]  t_bin_q;

    reg [63:0] xp_in_a;
    always @(*) begin
        case (state)
            S_RES1:  xp_in_a = h0_reg;
            S_RES2:  xp_in_a = h1_reg;
            S_OUT:   xp_in_a = h_out_comb;
            default: xp_in_a = 64'd0;
        endcase
    end

    wire [6:0] xp_popcnt;
    bnn_xnor_popcount64 u_xp (
        .a      (xp_in_a),
        .w      (w_bin_q),
        .popcnt (xp_popcnt)
    );

    // Stage 6: Sequential 5-class Argmax
    reg [2:0]  out_idx;
    reg [2:0]  best_class;
    reg signed [16:0] best_score;
    wire signed [16:0] cur_score = $signed({2'b00, xp_popcnt, 8'd0})
                                 + $signed({b_out_rom[out_idx][15], b_out_rom[out_idx]});

    // Synchronous BRAM Read Processes (Explicit 1-cycle registered outputs)
    always @(posedge clk) begin
        w_conv_q <= w_conv_rom[conv_rd_addr];
        w_in_q   <= w_in_rom[inbl_rd_addr];
        tau_in_q <= tau_in_rom[inbl_rd_addr];
        w_bin_q  <= w_bin_bram[bin_rd_addr];
        t_bin_q  <= t_bin_bram[bin_rd_addr[6:0]];
    end

    // ========================================================================
    // Main FSM
    // ========================================================================
    integer m;
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state        <= S_IDLE;
            busy         <= 1'b0;
            done         <= 1'b0;
            pred_class   <= 3'd0;
            perf_cycles  <= 16'd0;
            conv_o       <= 4'd0;
            conv_d       <= 4'd0;
            conv_t       <= 2'd0;
            conv_rd_addr <= 8'd0;
            x_val_q      <= 16'sd0;
            conv_acc     <= 40'sd0;
            inbl_rd_addr <= 6'd0;
            inbl_wr_idx  <= 6'd0;
            bin_rd_addr  <= 8'd0;
            bin_wr_idx   <= 6'd0;
            out_idx      <= 3'd0;
            best_class   <= 3'd0;
            best_score   <= 17'sd0;
            h0_reg       <= 64'd0;
            h1_reg       <= 64'd0;
            h2_reg       <= 64'd0;
            dbg_h0       <= 64'd0;
            dbg_h1       <= 64'd0;
            dbg_h2       <= 64'd0;
            for (m = 0; m < FEAT_DIM; m = m + 1) x_feat[m] <= 16'sd0;
        end else begin
            done <= 1'b0;
            if (busy) perf_cycles <= perf_cycles + 16'd1;

            case (state)
                S_IDLE: begin
                    busy <= 1'b0;
                    if (start) begin
                        busy         <= 1'b1;
                        perf_cycles  <= 16'd0;
                        conv_o       <= 4'd0;
                        conv_d       <= 4'd0;
                        conv_t       <= 2'd0;
                        conv_rd_addr <= 8'd0;
                        conv_acc     <= 40'sd0;
                        state        <= S_CONV_PRE;
                    end
                end

                // Prefetch first conv weight & x_in[0]
                S_CONV_PRE: begin
                    x_val_q      <= x_in[0];
                    conv_rd_addr <= 8'd1;
                    state        <= S_CONV;
                end

                // Stage 1: 192 cycles (for D=8), 1 DSP48E1
                S_CONV: begin
                    // Prefetch next x_in while accumulating current
                    if (conv_t == 2'd2) begin
                        conv_t <= 2'd0;
                        if (conv_d == FEAT_DIM - 1) begin
                            conv_d         <= 4'd0;
                            x_feat[conv_o] <= conv_result;
                            conv_acc       <= 40'sd0;
                            if (conv_o == FEAT_DIM - 1) begin
                                conv_o       <= 4'd0;
                                inbl_rd_addr <= 6'd0;
                                inbl_wr_idx  <= 6'd0;
                                state        <= S_INBL_PRE;
                            end else begin
                                conv_o       <= conv_o + 4'd1;
                                conv_rd_addr <= conv_rd_addr + 8'd1;
                                x_val_q      <= x_in[0]; // next o starts at d=0, t=0
                            end
                        end else begin
                            conv_d       <= conv_d + 4'd1;
                            conv_rd_addr <= conv_rd_addr + 8'd1;
                            conv_acc     <= conv_acc_next;
                            x_val_q      <= x_in[conv_d + 4'd1]; // t=0, d+1
                        end
                    end else begin
                        conv_t       <= conv_t + 2'd1;
                        conv_rd_addr <= conv_rd_addr + 8'd1;
                        conv_acc     <= conv_acc_next;
                        x_val_q      <= x_in[((conv_t + 2'd1) * FEAT_DIM) + conv_d];
                    end
                end

                // Stage 2: Prefetch w_in[0], tau_in[0]
                S_INBL_PRE: begin
                    inbl_rd_addr <= 6'd1;
                    inbl_wr_idx  <= 6'd0;
                    state        <= S_INBL;
                end

                // Stage 2: 64 cycles (1 shared Add/Sub lane, 0 DSP)
                S_INBL: begin
                    h0_reg[inbl_wr_idx] <= inbl_fire;
                    if (inbl_wr_idx == 6'd63) begin
                        bin_rd_addr <= 8'd0;
                        bin_wr_idx  <= 6'd0;
                        state       <= S_RES1_PRE;
                    end else begin
                        inbl_wr_idx  <= inbl_wr_idx + 6'd1;
                        inbl_rd_addr <= inbl_rd_addr + 6'd1;
                    end
                end

                // Stage 3: Prefetch res1[0]
                S_RES1_PRE: begin
                    bin_rd_addr <= 8'd1;
                    bin_wr_idx  <= 6'd0;
                    state       <= S_RES1;
                end

                // Stage 3: 64 cycles (1 shared XNOR-Popcount64)
                S_RES1: begin
                    h1_reg[bin_wr_idx] <= ({1'b0, xp_popcnt} >= t_bin_q);
                    if (bin_wr_idx == 6'd63) begin
                        bin_rd_addr <= 8'd64;
                        bin_wr_idx  <= 6'd0;
                        state       <= S_RES2_PRE;
                    end else begin
                        bin_wr_idx  <= bin_wr_idx + 6'd1;
                        bin_rd_addr <= bin_rd_addr + 8'd1;
                    end
                end

                // Stage 4: Prefetch res2[0]
                S_RES2_PRE: begin
                    bin_rd_addr <= 8'd65;
                    bin_wr_idx  <= 6'd0;
                    state       <= S_RES2;
                end

                // Stage 4: 64 cycles (reused XNOR-Popcount64)
                S_RES2: begin
                    h2_reg[bin_wr_idx] <= ({1'b0, xp_popcnt} >= t_bin_q);
                    if (bin_wr_idx == 6'd63) begin
                        bin_rd_addr <= 8'd128;
                        out_idx     <= 3'd0;
                        state       <= S_OUT_PRE;
                    end else begin
                        bin_wr_idx  <= bin_wr_idx + 6'd1;
                        bin_rd_addr <= bin_rd_addr + 8'd1;
                    end
                end

                // Stage 6: Prefetch out[0]
                S_OUT_PRE: begin
                    bin_rd_addr <= 8'd129;
                    out_idx     <= 3'd0;
                    state       <= S_OUT;
                end

                // Stage 6: 5 cycles (reused XNOR-Popcount64 + sequential Argmax)
                S_OUT: begin
                    if (out_idx == 3'd0) begin
                        best_class <= 3'd0;
                        best_score <= cur_score;
                    end else if (cur_score > best_score) begin
                        best_class <= out_idx;
                        best_score <= cur_score;
                    end

                    if (out_idx == NUM_CLASSES - 1) begin
                        pred_class <= (out_idx != 3'd0 && cur_score > best_score) ? out_idx : best_class;
                        dbg_h0     <= h0_reg;
                        dbg_h1     <= h1_reg;
                        dbg_h2     <= h2_reg;
                        busy       <= 1'b0;
                        state      <= S_DONE;
                    end else begin
                        out_idx     <= out_idx + 3'd1;
                        bin_rd_addr <= bin_rd_addr + 8'd1;
                    end
                end

                S_DONE: begin
                    done  <= 1'b1;
                    state <= S_IDLE;
                end

                default: state <= S_IDLE;
            endcase
        end
    end

endmodule
