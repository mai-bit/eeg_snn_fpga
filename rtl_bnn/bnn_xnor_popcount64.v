`timescale 1ns / 1ps
// ============================================================================
// bnn_xnor_popcount64.v
// Pure 0-DSP 64-bit XNOR + Balanced Adder-Tree Popcount Unit
// Maps directly to FPGA LUT6 fabrics (1 cycle combinational, output 0..64).
// ============================================================================

module bnn_xnor_popcount64 (
    input  wire [63:0] a,
    input  wire [63:0] w,
    output wire [6:0]  popcnt
);
    wire [63:0] xnor_bits = ~(a ^ w);

    // Level 1: 16 groups of 4-bit popcount (each 0..4, 3 bits)
    wire [2:0] l1 [0:15];
    genvar i;
    generate
        for (i = 0; i < 16; i = i + 1) begin : gen_l1
            assign l1[i] = {2'b00, xnor_bits[4*i + 0]}
                         + {2'b00, xnor_bits[4*i + 1]}
                         + {2'b00, xnor_bits[4*i + 2]}
                         + {2'b00, xnor_bits[4*i + 3]};
        end
    endgenerate

    // Level 2: 8 groups of 4-bit sum (0..8)
    wire [3:0] l2 [0:7];
    generate
        for (i = 0; i < 8; i = i + 1) begin : gen_l2
            assign l2[i] = {1'b0, l1[2*i]} + {1'b0, l1[2*i + 1]};
        end
    endgenerate

    // Level 3: 4 groups of 5-bit sum (0..16)
    wire [4:0] l3 [0:3];
    generate
        for (i = 0; i < 4; i = i + 1) begin : gen_l3
            assign l3[i] = {1'b0, l2[2*i]} + {1'b0, l2[2*i + 1]};
        end
    endgenerate

    // Level 4: 2 groups of 6-bit sum (0..32)
    wire [5:0] l4 [0:1];
    assign l4[0] = {1'b0, l3[0]} + {1'b0, l3[1]};
    assign l4[1] = {1'b0, l3[2]} + {1'b0, l3[3]};

    // Level 5: Final 7-bit popcount (0..64)
    assign popcnt = {1'b0, l4[0]} + {1'b0, l4[1]};

endmodule
