/****************************************************************************
 * Copyright (C) Advanced Micro Devices, Inc.
 * SPDX-License-Identifier: MIT
 *
 * @author	Thomas Keller <github@tafk.dev>
 * @brief	Global pooling top as FINN's GlobalAccPool_hls generates it: the sums of
 *		each channel over a frame.
 ****************************************************************************/
#include "pool_global_top.hpp"
#include "utils.hpp"
#include "nonlin/pool.hpp"

static finn::PoolGlobal<finn::SumPool<out_t>, CF, PIXELS>  pooling;

void pool_global_top(
	hls::stream<vec_t> &src,
	hls::stream<out_t> &dst
) {
#pragma HLS interface AXIS port=src
#pragma HLS interface AXIS port=dst
#pragma HLS aggregate variable=src compact=bit
#pragma HLS aggregate variable=dst compact=bit

#pragma HLS interface ap_ctrl_none port=return
#pragma HLS dataflow disable_start_propagation
FINN_RESET(pooling)
	pooling.execute(src, dst);
}

#ifndef __SYNTHESIS__
void pool_global_top_reset() { finn::reset_csim(pooling); }
#endif
