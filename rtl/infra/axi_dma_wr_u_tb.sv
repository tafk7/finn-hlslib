/****************************************************************************
 * Copyright Advanced Micro Devices, Inc.
 * SPDX-License-Identifier: MIT
 *
 * @brief	Testbench of axi_dma_wr_u: reset on the last beat of a burst.
 * @author	Thomas Keller <github@tafk.dev>
 *
 * @description
 *	With the last beat of each burst, the engine queues the burst to wait for
 *	its write response, and marks the last burst of a write. Each case starts
 *	with both queue pointers at zero and resets the engine and the memory at
 *	the clock edge that queues the first burst of a write, for one or two
 *	edges. The next write is one 4 KiB frame of two 2 KiB bursts. It must
 *	signal its completion once, after both responses. A burst that outlives
 *	the reset takes the response of a new one: the completion never comes
 *	where the interrupted write had a second burst, and comes after the first
 *	response where it had not.
 ***************************************************************************/

module axi_dma_wr_u_tb;
`default_nettype none

	localparam int unsigned  DATA_BITS = 256;
	localparam int unsigned  ADDR_BITS = 64;
	localparam int unsigned  LEN_BITS = 32;
	localparam int unsigned  ID_BITS = 2;
	localparam int unsigned  BURST_LEN = 64;	// beats: 2 KiB
	localparam int unsigned  FRAME_BURSTS = 2;	// 4 KiB
	localparam int unsigned  FRAME_LEN = FRAME_BURSTS*BURST_LEN;
	localparam logic [ADDR_BITS-1:0]  FRAME_ADDR = 64'h1000;
	localparam int unsigned  TIMEOUT = 4096;	// cycles
	typedef logic [DATA_BITS-1:0]  word_t;

	//=== Global Control ====================================================
	logic  clk = 0;
	always #5ns clk = !clk;
	logic  rst = 1;	// changes at falling edges, as the descriptor does

	//=== DUT ===============================================================
	// Write Descriptor and Completion
	logic [LEN_BITS-1:0]  desc_len = '0;
	logic  desc_vld = 0;
	uwire  desc_rdy;
	uwire  done;

	// Write Data
	word_t  wdat = 'x;
	logic   wlst = 'x;
	logic   wvld = 0;
	uwire   wrdy;

	// AXI Write Channels
	uwire [ID_BITS-1:0]  awid;
	uwire [ADDR_BITS-1:0]  awaddr;
	uwire [7:0]  awlen;
	uwire  awvalid;
	uwire  awready;
	uwire word_t  wdata;
	uwire [DATA_BITS/8-1:0]  wstrb;
	uwire  wlast;
	uwire  wvalid;
	uwire  wready;
	uwire [ID_BITS-1:0]  bid;
	uwire [1:0]  bresp;
	uwire  bvalid;
	uwire  bready;

	axi_dma_wr_u #(
		.AXI_DATA_WIDTH(DATA_BITS), .AXI_ADDR_WIDTH(ADDR_BITS),
		.AXI_MAX_BURST_LEN(BURST_LEN), .LEN_WIDTH(LEN_BITS), .AXI_ID_BITS(ID_BITS)
	) dut (
		.aclk(clk), .aresetn(!rst),
		.s_axis_write_desc_addr(FRAME_ADDR), .s_axis_write_desc_len(desc_len),
		.s_axis_write_desc_valid(desc_vld), .s_axis_write_desc_ready(desc_rdy),
		.m_axis_write_desc_status_valid(done),
		.s_axis_write_data_tdata(wdat), .s_axis_write_data_tkeep('1), .s_axis_write_data_tlast(wlst),
		.s_axis_write_data_tvalid(wvld), .s_axis_write_data_tready(wrdy),
		.m_axi_awid(awid), .m_axi_awaddr(awaddr), .m_axi_awlen(awlen),
		.m_axi_awsize(), .m_axi_awburst(), .m_axi_awlock(), .m_axi_awcache(),
		.m_axi_awvalid(awvalid), .m_axi_awready(awready),
		.m_axi_wdata(wdata), .m_axi_wstrb(wstrb), .m_axi_wlast(wlast),
		.m_axi_wvalid(wvalid), .m_axi_wready(wready),
		.m_axi_bid(bid), .m_axi_bresp(bresp),
		.m_axi_bvalid(bvalid), .m_axi_bready(bready)
	);

	//=== Memory ============================================================
	logic [4:0]  Rnd = '0;
	always_ff @(posedge clk) begin
		foreach(Rnd[i])  Rnd[i] <= $urandom()%4 != 0;
	end

	axi_mm_sim #(.ADDR_BITS(ADDR_BITS), .DATA_BITS(DATA_BITS), .ID_BITS(ID_BITS)) mem (
		.clk, .rst, .rnd(Rnd),
		.araddr('0), .arlen('0), .arid('0), .arvalid(1'b0), .arready(),
		.rdata(), .rid(), .rlast(), .rresp(), .rvalid(), .rready(1'b0),
		.awaddr, .awlen, .awid, .awvalid, .awready,
		.wdata, .wstrb, .wlast, .wvalid, .wready,
		.bid, .bresp, .bvalid, .bready
	);

	//=== Write Data ========================================================
	function automatic word_t frame_word(input int unsigned  frame, input int unsigned  beat);
		return  {(DATA_BITS/32){16'(frame), 16'(beat)}};
	endfunction : frame_word

	int unsigned  Frame = 0;	// number of the current write
	int unsigned  Len = 0;	// its length in beats
	int unsigned  Beat = 0;	// its beats transferred
	always_ff @(posedge clk) begin
		if(rst) begin
			Beat <= 0;
			wdat <= 'x;
			wlst <= 'x;
			wvld <= 0;
		end
		else begin
			automatic int unsigned  beat = Beat + (wvld && wrdy);
			Beat <= beat;
			if(!wvld || wrdy) begin
				wdat <= frame_word(Frame, beat);
				wlst <= beat+1 == Len;
				wvld <= (beat < Len) && ($urandom()%4 != 0);
			end
		end
	end

	//=== Monitor ===========================================================
	int unsigned  Responses = 0;
	int unsigned  Completions = 0;
	int unsigned  CompletedAt = 0;	// responses before the first completion
	always_ff @(posedge clk) begin
		if(rst) begin
			Responses   <= 0;
			Completions <= 0;
			CompletedAt <= 0;
		end
		else begin
			Responses   <= Responses + (bvalid && bready);
			Completions <= Completions + done;
			if(done && (Completions == 0))  CompletedAt <= Responses;
		end
	end

	//=== Test Cases ========================================================
	int unsigned  Cases = 0;
	int unsigned  Errors = 0;

	task automatic start_write(input int unsigned  bursts);
		Frame++;
		Len = bursts*BURST_LEN;
		desc_len = Len*(DATA_BITS/8);
		desc_vld = 1;
		while(!desc_rdy)  @(negedge clk);
		@(negedge clk);
		desc_vld = 0;
	endtask : start_write

	// Interrupts a write of `bursts` bursts by a reset of `edges` clock edges
	task automatic run_case(input int unsigned  bursts, input int unsigned  edges);
		automatic int unsigned  wrong = 0;
		$display("CHECK top=axi_dma_wr_u_tb stage=sim case=%0d interrupted_bursts=%0d reset_edges=%0d", Cases, bursts, edges);

		rst = 1;
		repeat(4) @(negedge clk);
		rst = 0;

		// The next rising edge transfers the last beat of the first burst
		start_write(bursts);
		while(!(wvld && wrdy && (Beat == BURST_LEN-1)))  @(negedge clk);
		assert(dut.status_fifo_we && (dut.status_fifo_wr_ptr_reg == 0) && (dut.status_fifo_rd_ptr_reg == 0)) else begin
			$error("Case #%0d: the reset misses the edge that queues the first burst.", Cases);
			Errors++;
		end
		rst = 1;
		repeat(edges) @(negedge clk);
		rst = 0;
		assert((dut.status_fifo_wr_ptr_reg == 0) && (dut.status_fifo_rd_ptr_reg == 0)) else begin
			$error("Case #%0d: queue pointers write %0d, read %0d after a reset of %0d edges.", Cases, dut.status_fifo_wr_ptr_reg, dut.status_fifo_rd_ptr_reg, edges);
			Errors++;
		end

		// The next write, with time for a surplus completion
		start_write(FRAME_BURSTS);
		for(int unsigned  i = 0; (i < TIMEOUT) && ((Responses < FRAME_BURSTS) || (Completions == 0)); i++)  @(negedge clk);
		repeat(16) @(negedge clk);
		assert(Responses == FRAME_BURSTS) else begin
			$error("Case #%0d: %0d write responses instead of %0d.", Cases, Responses, FRAME_BURSTS);
			Errors++;
		end
		assert(Completions == 1) else begin
			$error("Case #%0d: %0d completions instead of 1.", Cases, Completions);
			Errors++;
		end
		assert((Completions == 0) || (CompletedAt == FRAME_BURSTS)) else begin
			$error("Case #%0d: completion after %0d of %0d write responses.", Cases, CompletedAt, FRAME_BURSTS);
			Errors++;
		end
		for(int unsigned  i = 0; i < FRAME_LEN; i++) begin
			if(mem.Mem[FRAME_ADDR/(DATA_BITS/8) + i] !== frame_word(Frame, i))  wrong++;
		end
		assert(wrong == 0) else begin
			$error("Case #%0d: %0d of %0d words in memory are not the frame's.", Cases, wrong, FRAME_LEN);
			Errors++;
		end
		Cases++;
	endtask : run_case

	initial begin
		@(negedge clk);
		for(int unsigned  edges = 2; edges > 0; edges--) begin
			for(int unsigned  bursts = 2; bursts > 0; bursts--)  run_case(bursts, edges);
		end
		$display("RESULT %s top=axi_dma_wr_u_tb stage=sim cases=%0d errors=%0d", (Errors == 0)? "PASS" : "FAIL", Cases, Errors);
		$finish;
	end

`default_nettype wire
endmodule : axi_dma_wr_u_tb
