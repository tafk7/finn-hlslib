/****************************************************************************
 * Copyright (C) Advanced Micro Devices, Inc.
 * SPDX-License-Identifier: MIT
 *
 * @author	Thomas Keller <github@tafk.dev>
 ****************************************************************************/
#ifndef POOL_GLOBAL_TOP_HPP
#define POOL_GLOBAL_TOP_HPP

#include <hls_stream.h>
#include <ap_int.h>

#include "tensor.hpp"

constexpr unsigned  C  = 10;	// Channels
constexpr unsigned  PE = 2;	// Parallelism
constexpr unsigned  PIXELS = 4*5;	// Spatial positions of a frame

static_assert(C%PE == 0, "PE must divide channel count.");
constexpr unsigned  CF = C/PE;

using  val_t = ap_int<8>;
using  sum_t = ap_int<13>;	// PIXELS elements of 8 bits
using  vec_t = tensor<val_t, PE>;
using  out_t = tensor<sum_t, PE>;

void pool_global_top(
	hls::stream<vec_t> &src,
	hls::stream<out_t> &dst
);

#ifndef __SYNTHESIS__
// C simulation: reset the kernel object of the top (finn::reset_csim)
void pool_global_top_reset();
#endif

#endif
