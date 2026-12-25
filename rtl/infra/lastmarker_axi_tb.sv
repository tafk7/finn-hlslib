/****************************************************************************
 * Copyright (C) Advanced Micro Devices, Inc.
 * SPDX-License-Identifier: MIT
 *
 * @brief	Self-checking testbench of lastmarker_axi's output marker.
 * @author	Thomas Keller <github@tafk.dev>
 *
 * @description
 *	Drives markers of several frame lengths (DIRECTION_OUT, NUM_ITERS above
 *	1) with the same random stream and back-pressure. TLAST must mark every
 *	NUM_ITERS-th beat counted from the last reset. Between random stretches
 *	of traffic, a single rising edge sees the reset active: it must restart
 *	the count, so each marker must meet enough of them inside a frame.
 ***************************************************************************/

module lastmarker_axi_tb;
`default_nettype none

	localparam int unsigned  DATA_WIDTH = 8;
	localparam int unsigned  RESETS = 500;
	localparam int unsigned  MIN_INSIDE = 100;	// resets each marker must meet inside a frame

	localparam int unsigned  N_CFG = 4;
	localparam int unsigned  NUM_ITERS[N_CFG] = '{ 2, 3, 4, 9 };

	// Global Control
	logic  clk = 0;
	always #5ns clk = !clk;
	logic  rst_n = 0;

	// Stimulus
	logic  ivld = 0;
	logic [DATA_WIDTH-1:0]  idat = 0;
	logic  ordy = 0;

	int unsigned  Errors[N_CFG] = '{ default: 0 };
	int unsigned  Beats [N_CFG] = '{ default: 0 };
	int unsigned  Inside[N_CFG] = '{ default: 0 };
	for(genvar  i = 0; i < N_CFG; i++) begin : genDut
		uwire  irdy;
		uwire  ovld;
		uwire [DATA_WIDTH-1:0]  odat;
		uwire  olst;
		lastmarker_axi #(.DIRECTION_OUT(1), .NUM_ITERS(NUM_ITERS[i]), .DATA_WIDTH(DATA_WIDTH)) dut (
			.ap_clk(clk), .ap_rst_n(rst_n),
			.s_axis_tready(irdy), .s_axis_tvalid(ivld), .s_axis_tdata(idat), .s_axis_tlast('x),
			.m_axis_tready(ordy), .m_axis_tvalid(ovld), .m_axis_tdata(odat), .m_axis_tlast(olst)
		);

		int unsigned  Cnt = 0;	// beats of the open frame
		always_ff @(posedge clk) begin
			if(!rst_n) begin
				Inside[i] <= Inside[i] + int'(Cnt != 0);
				Cnt <= 0;
			end
			else if(ovld && ordy) begin
				automatic logic  exp = (Cnt == NUM_ITERS[i]-1);
				if((olst !== exp) || (odat !== idat) || (irdy !== 1)) begin
					if(Errors[i] < 10)  $error("NUM_ITERS=%0d: beat %0d has tlast %b, data %h for %h.", NUM_ITERS[i], Cnt, olst, odat, idat);
					Errors[i] <= Errors[i] + 1;
				end
				Beats[i] <= Beats[i] + 1;
				Cnt <= exp? 0 : Cnt + 1;
			end
		end
	end : genDut

	initial begin
		automatic bit  pass = 1;
		repeat(4) @(posedge clk);
		for(int unsigned  n = 0; n < RESETS; n++) begin
			// Traffic: a waiting beat holds its payload
			rst_n <= 1;
			repeat($urandom_range(1, 40)) begin
				if(!ivld || ordy) begin
					ivld <= ($urandom()%4 < 3);
					idat <= $urandom();
				end
				ordy <= ($urandom()%4 < 3);
				@(posedge clk);
			end
			// One edge under reset, without a beat
			rst_n <= 0;
			ivld <= 0;
			@(posedge clk);
		end
		rst_n <= 1;
		@(posedge clk);

		foreach(NUM_ITERS[i]) begin
			$display("NUM_ITERS=%0d: %0d errors, %0d beats, %0d resets inside a frame", NUM_ITERS[i], Errors[i], Beats[i], Inside[i]);
			if((Errors[i] != 0) || (Inside[i] < MIN_INSIDE))  pass = 0;
		end
		$display("RESULT %s", pass? "PASS" : "FAIL");
		$finish;
	end

`default_nettype wire
endmodule : lastmarker_axi_tb
