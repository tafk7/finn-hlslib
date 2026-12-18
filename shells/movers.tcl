# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
#
# Exports one DMA kernel of hls/infra/dma_top.cpp as IP for a block design, for the
# loop-back of the shells' impl validation. sbc.tcl runs it in Vitis HLS
# (vitis-run --mode hls --tcl from 2025.1, vitis_hls -f before) in a working directory
# of its own, with the environment:
#
#   SBC_HLS    the library's hls/ directory, absolute
#   SBC_TOP    the top function: mem2stream_top or stream2mem_top
#   SBC_PART   the part
#   SBC_CLOCK  the clock period in ns
#
# The project is <SBC_TOP>/ in the working directory, the IP <SBC_TOP>/sol1/impl/ip/.
# Unlike hls/hbc.tcl, it exports without running a flow, into a directory per call.

foreach v {SBC_HLS SBC_TOP SBC_PART SBC_CLOCK} {
    if {![info exists ::env($v)] || $::env($v) eq ""} {
        error "movers: $v is not set"
    }
}
set hls $::env(SBC_HLS)
set top $::env(SBC_TOP)
if {$top ni {mem2stream_top stream2mem_top}} {
    error "movers: $top is not a loop-back kernel"
}

open_project -reset $top
add_files -cflags "-std=c++14 -I$hls" [file join $hls infra dma_top.cpp]
set_top $top
open_solution sol1 -reset
set_part $::env(SBC_PART)
create_clock -period $::env(SBC_CLOCK) -name default
csynth_design
export_design -rtl verilog -format ip_catalog
close_project
exit
