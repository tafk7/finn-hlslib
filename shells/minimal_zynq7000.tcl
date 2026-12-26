# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
#
# The minimal shell of a Zynq-7000 board: the block design a design on such a board starts
# from, and nothing more. The processor on the board's preset, one kernel clock at a
# requested rate, and its reset:
#
#   zynq_ps (processing_system7, board preset) ─► FCLK_CLK0 ───────────────────► kernel clock
#                                              └► FCLK_RESET0_N ─► rst_kernel ─► kernel reset
#
# The processor's AXI interfaces with the fabric are switched off, on every board alike: the
# managers M_AXI_GP0 and M_AXI_GP1, and the subordinates S_AXI_GP0, S_AXI_GP1, S_AXI_ACP and
# S_AXI_HP0 to S_AXI_HP3; so are its interrupt inputs from the fabric and its four DMA request
# interfaces. A design switches on the interfaces it attaches to, sizes them (S_AXI_HP0 to
# S_AXI_HP3 take 32 or 64 bits; the others have one width), clocks them and adds its own
# interconnects. The processor's pins to its memory and its other peripherals leave the design
# on the external interfaces DDR and FIXED_IO. The board's preset is the starting point for the
# rest, and its other settings stay: the memory controller's parameters and the address range
# they configure, the peripherals and the pins they use, MIO or EMIO.

# Returns the VLNV of the newest version of the IP named name that the IP integrator's
# catalog offers: the shell names no IP version, so that it builds on every Vivado
# release that offers the IP.
proc minimal_zynq7000_vlnv {name} {
    # UPGRADE_VERSIONS is empty on the newest version of an IP
    set defs [get_ipdefs -all -quiet \
        -filter {DESIGN_TOOL_CONTEXTS =~ *IPI* && UPGRADE_VERSIONS == ""} \
        "xilinx.com:ip:$name:*"]
    if {[llength $defs] == 0} {
        error "minimal_zynq7000: the IP integrator's catalog offers no $name"
    }
    if {[llength $defs] > 1} {
        error "minimal_zynq7000: the IP integrator's catalog offers [llength $defs] newest $name"
    }
    return [get_property VLNV $defs]
}

# Returns the rate in MHz of the I/O PLL and what the two dividers of FCLK_CLK0 divide it by,
# as the processor ps is configured: the kernel clock is the one over the other. The rate
# Vivado states of the clock (CONFIG.FREQ_HZ) is this quotient in single precision, some hertz
# off it. Refuses a kernel clock made of another PLL.
proc minimal_zynq7000_rate {ps} {
    set source [get_property CONFIG.PCW_FCLK0_PERIPHERAL_CLKSRC $ps]
    if {$source ne "IO PLL"} {
        error "minimal_zynq7000: the kernel clock's source is '$source', not the I/O PLL"
    }
    set crystal [get_property CONFIG.PCW_CRYSTAL_PERIPHERAL_FREQMHZ $ps]
    set multiplier [get_property CONFIG.PCW_IOPLL_CTRL_FBDIV $ps]
    set first [get_property CONFIG.PCW_FCLK0_PERIPHERAL_DIVISOR0 $ps]
    set second [get_property CONFIG.PCW_FCLK0_PERIPHERAL_DIVISOR1 $ps]
    return [list [expr {double($crystal) * $multiplier}] [expr {$first * $second}]]
}

# Returns the memory controller's settings of the processor ps, as names and values.
proc minimal_zynq7000_memory {ps} {
    set settings {}
    foreach name [lsort [list_property $ps]] {
        if {[string match CONFIG.PCW_UIPARAM_DDR_* $name]} {
            lappend settings $name [get_property $name $ps]
        }
    }
    return $settings
}

# Creates the minimal shell in the current block design, a fresh top-level design of a
# project created on board_part: it adds the cells zynq_ps and rst_kernel, the nets between
# them and the external interfaces DDR and FIXED_IO, and expects none of the names in use.
# f_mhz is the rate requested of the kernel clock FCLK_CLK0, in MHz, written as digits with an
# optional fraction, without a leading zero (100, 99.5; below 1 MHz, 0.5). Returns a dict:
# processor, the processor cell; clock, the kernel clock pin; reset, the kernel reset pin
# (active low, synchronous to the kernel clock); delivered_hz, the rate the processor delivers
# on the kernel clock, in whole hertz.
#
# The kernel clock is the I/O PLL's rate over a whole number, and never above the request: the
# highest such rate at or below it. Vivado answers a request with the rate nearest it, which
# can be above; the procedure then requests the next rate below, until one is not.
#
# Refuses, before adding a cell: an empty board part, a project on another board part, a part
# without a Zynq-7000 processor, and a rate that is not a positive number written as above.
# Refuses, after adding the processor: a board part whose preset is not shown applied to the
# processor, a kernel clock made of another PLL than the I/O PLL, and a request below what the
# dividers reach. After such a refusal the cells added so far stay in the design: the caller
# discards it.
proc minimal_zynq7000_create {board_part f_mhz} {
    if {$board_part eq ""} {
        error "minimal_zynq7000: no board part given"
    }
    set project_board [get_property BOARD_PART [current_project]]
    # board parts compare without case, as Vivado compares them
    if {[string tolower $project_board] ne [string tolower $board_part]} {
        error "minimal_zynq7000: the project is on board part '$project_board', not '$board_part'"
    }
    set part [get_property PART [current_project]]
    set arch [get_property ARCHITECTURE [get_parts $part]]
    if {$arch ne "zynq"} {
        error "minimal_zynq7000: part $part ($arch) has no Zynq-7000 processor"
    }
    # digits and an optional fraction: no sign, exponent, NaN or infinity reaches the
    # processor, and no leading zero, which Tcl reads as octal
    if {![regexp {^(0|[1-9][0-9]*)(\.[0-9]+)?$} $f_mhz] || $f_mhz <= 0} {
        error "minimal_zynq7000: the kernel clock's rate is not a positive decimal in MHz: '$f_mhz'"
    }

    set ps [create_bd_cell -type ip -vlnv [minimal_zynq7000_vlnv processing_system7] zynq_ps]
    set defaults [minimal_zynq7000_memory $ps]
    apply_bd_automation -rule xilinx.com:bd_rule:processing_system7 -config {
        make_external "FIXED_IO, DDR" apply_board_preset "1" Master "Disable" Slave "Disable"
    } $ps
    # without its preset the processor keeps the IP's defaults. It has no property that says a
    # preset was applied, and the automation does not say that a board part has none: what
    # shows one is that it changed the memory controller's settings
    if {[minimal_zynq7000_memory $ps] eq $defaults} {
        error "minimal_zynq7000: no preset of board part '$board_part' is shown applied"
    }

    # Off: the managers M_AXI_GP0 and M_AXI_GP1, the subordinates S_AXI_GP0, S_AXI_GP1,
    # S_AXI_ACP and S_AXI_HP0..3, the interrupt inputs and the DMA request interfaces.
    # On: FCLK_CLK0 alone of the fabric clocks, from the I/O PLL, with one fabric reset.
    set settings {}
    foreach use {M_AXI_GP0 M_AXI_GP1 S_AXI_GP0 S_AXI_GP1 S_AXI_ACP S_AXI_HP0 S_AXI_HP1
            S_AXI_HP2 S_AXI_HP3 FABRIC_INTERRUPT DMA0 DMA1 DMA2 DMA3} {
        lappend settings CONFIG.PCW_USE_$use 0
    }
    lappend settings CONFIG.PCW_EN_CLK0_PORT 1 CONFIG.PCW_EN_CLK1_PORT 0 \
        CONFIG.PCW_EN_CLK2_PORT 0 CONFIG.PCW_EN_CLK3_PORT 0 \
        CONFIG.PCW_EN_RST0_PORT 1 CONFIG.PCW_EN_RST1_PORT 0 \
        CONFIG.PCW_EN_RST2_PORT 0 CONFIG.PCW_EN_RST3_PORT 0 \
        CONFIG.PCW_OVERRIDE_BASIC_CLOCK 0 CONFIG.PCW_FCLK0_PERIPHERAL_CLKSRC {IO PLL}
    set_property -dict $settings $ps

    set asked_hz [expr {round($f_mhz * 1e6)}]
    set_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ $f_mhz $ps
    lassign [minimal_zynq7000_rate $ps] pll_mhz over
    # not every whole number is a product of the two dividers, so Vivado can answer the rate
    # over the next one with the same rate again: the number asked for goes up each time
    for {set n $over} {round(1e6 * $pll_mhz / $over) > $asked_hz} {} {
        if {[incr n] > $over + 64} {
            error "minimal_zynq7000: the processor's dividers give no rate at or below $f_mhz MHz"
        }
        set_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ [format %.6f [expr {$pll_mhz / $n}]] $ps
        lassign [minimal_zynq7000_rate $ps] pll_mhz over
    }
    set delivered_hz [expr {round(1e6 * $pll_mhz / $over)}]

    # the kernel reset: the processor's fabric reset, asynchronous to the kernel clock,
    # synchronised to it
    set rst [create_bd_cell -type ip -vlnv [minimal_zynq7000_vlnv proc_sys_reset] rst_kernel]
    connect_bd_net [get_bd_pins $ps/FCLK_CLK0] [get_bd_pins $rst/slowest_sync_clk]
    connect_bd_net [get_bd_pins $ps/FCLK_RESET0_N] [get_bd_pins $rst/ext_reset_in]

    return [dict create processor zynq_ps clock zynq_ps/FCLK_CLK0 \
        reset rst_kernel/peripheral_aresetn delivered_hz $delivered_hz]
}
