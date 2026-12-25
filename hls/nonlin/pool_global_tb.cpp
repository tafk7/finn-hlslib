/****************************************************************************
 * Copyright (C) Advanced Micro Devices, Inc.
 * SPDX-License-Identifier: MIT
 *
 * @author	Thomas Keller <github@tafk.dev>
 * @brief	Two frames back to back with idle calls between their beats, then resets inside a
 *		frame, each followed by a whole one, against the sums the testbench takes.
 ****************************************************************************/
#include "pool_global_top.hpp"
#include <iostream>
#include <string>

// Channel c of pixel p of frame f: over a frame, sums of either sign
static int element(unsigned const  f, unsigned const  p, unsigned const  c) {
	return  int(((f*7 + p*13 + c*31) * 37) % 256) - 128 + (c%3? 0 : (p%2? 1 : -1));
}
static int clipped(int const  v) { return  v < -128? -128 : v > 127? 127 : v; }

// Streams the first n beats of frame f, calling the top with an empty input now and then
static void feed(unsigned const  f, unsigned  n, hls::stream<vec_t> &src, hls::stream<out_t> &dst) {
	for(unsigned  p = 0; p < PIXELS; p++) {
		for(unsigned  cf = 0; cf < CF; cf++) {
			if(n == 0)  return;
			n--;
			vec_t  x;
			for(unsigned  pe = 0; pe < PE; pe++)  x[pe] = clipped(element(f, p, cf*PE + pe));
			src.write(x);
			pool_global_top(src, dst);
			if((p + cf)%4 == 0)  pool_global_top(src, dst);
		}
	}
}

// Holds the output to the sums of frame f
static unsigned check(unsigned const  f, hls::stream<out_t> &dst, std::string const &phase) {
	unsigned  errors = 0;
	for(unsigned  cf = 0; cf < CF; cf++) {
		if(dst.empty()) {
			std::cerr << phase << ": missing output." << std::endl;
			return  errors + 1;
		}
		auto const  y = dst.read();
		for(unsigned  pe = 0; pe < PE; pe++) {
			int  sum = 0;
			for(unsigned  p = 0; p < PIXELS; p++)  sum += clipped(element(f, p, cf*PE + pe));
			if(y[pe] != sum) {
				std::cerr << phase << ": channel " << cf*PE + pe << " sums to " << y[pe]
					<< " instead of " << sum << std::endl;
				errors++;
			}
		}
	}
	return  errors;
}

int main() {
	hls::stream<vec_t>  src;
	hls::stream<out_t>  dst;
	unsigned  errors = 0;
	constexpr unsigned  IN = PIXELS*CF;

	feed(0, IN, src, dst);
	feed(1, IN, src, dst);
	for(unsigned  i = 0; i < 100; i++)  pool_global_top(src, dst);
	errors += check(0, dst, "First frame");
	errors += check(1, dst, "Second frame");

#if FINN_CSIM_RESET
	// Mid-stream resets: part of a frame (one beat, about half and all but one), reset, then a
	// whole frame
	unsigned  f = 2;
	for(unsigned const  cut : { 1u, IN/2 + 1, IN - 1 }) {
		feed(f++, cut, src, dst);
		while(!dst.empty())  dst.read();
		pool_global_top_reset();
		feed(f, IN, src, dst);
		errors += check(f++, dst, "Frame after a reset " + std::to_string(cut) + " beats into a frame");
	}
#endif
	if(!src.empty() || !dst.empty()) {
		std::cerr << "Input not consumed or extra output." << std::endl;
		errors++;
	}
	if(errors == 0)  std::cout << "Test passed: two frames, then mid-stream resets." << std::endl;
	return  errors;
}
