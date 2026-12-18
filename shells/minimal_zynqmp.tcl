# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
#
# The minimal shell of a Zynq UltraScale+ board (MPSoC, Kria, RFSoC): the block design
# a design on such a board starts from, and nothing more. The processor on the board's
# preset, one kernel clock at a requested rate, and its reset:
#
#   zynq_ps (zynq_ultra_ps_e, board preset) ─► pl_clk0 ──────────────────► kernel clock
#                                           └► pl_resetn0 ─► rst_kernel ─► kernel reset
#
# The processor's AXI interfaces with the fabric are switched off, on every board alike:
# the managers HPM0 FPD, HPM1 FPD and HPM0 LPD, and the subordinates HPC0, HPC1, HP0 to
# HP3, LPD, ACP and ACE; so are its two interrupt inputs. Board presets differ in which
# of them they switch on; with all of them off, these interfaces are the same on every
# board. A design switches on the interfaces it attaches to, sizes them (ACP and ACE
# have one width, 128 bits; an interrupt input takes a number of lines), clocks them and
# adds its own interconnects. The board's preset is the starting point for the rest. The
# shell switches the processor's manual clock mode off, so that the requested rate takes
# effect; in automatic mode Vivado may change clocks other than the kernel clock, on a
# preset that selects manual mode. Otherwise the preset's settings stay: the memory
# controller's parameters and the address range they configure, the peripherals and the
# pins they use, MIO or EMIO.

# Returns the VLNV of the newest version of the IP named name that the IP integrator's
# catalog offers: the shell names no IP version, so that it builds on every Vivado
# release that offers the IP.
proc minimal_zynqmp_vlnv {name} {
    # UPGRADE_VERSIONS is empty on the newest version of an IP
    set defs [get_ipdefs -all -quiet \
        -filter {DESIGN_TOOL_CONTEXTS =~ *IPI* && UPGRADE_VERSIONS == ""} \
        "xilinx.com:ip:$name:*"]
    if {[llength $defs] == 0} {
        error "minimal_zynqmp: the IP integrator's catalog offers no $name"
    }
    if {[llength $defs] > 1} {
        error "minimal_zynqmp: the IP integrator's catalog offers [llength $defs] newest $name"
    }
    return [get_property VLNV $defs]
}

# Creates the minimal shell in the current block design, a fresh top-level design of a
# project created on board_part: it adds the cells zynq_ps and rst_kernel and the nets
# between them, and expects neither name in use. f_mhz is the rate requested of the
# kernel clock pl_clk0, in MHz, written as digits with an optional fraction, without a
# leading zero (100, 99.5; below 1 MHz, 0.5). Returns a
# dict: processor, the processor cell; clock, the kernel clock pin; reset, the kernel
# reset pin (active low, synchronous to the kernel clock); delivered_hz, the rate the
# processor delivers on the kernel clock for the request, in whole hertz, as its
# configuration states it when the procedure returns. It can differ from the request,
# by several percent on some presets; the procedure never substitutes another request.
#
# Refuses, before adding a cell: an empty board part, a project on another board part,
# a part without a Zynq UltraScale+ processor, and a rate that is not a positive number
# written as above. Refuses, after adding the processor: a board part whose preset is
# not shown applied to the processor, and a delivered rate that is not a positive whole
# number of hertz. After such a refusal the cells added so far stay in the design: the
# caller discards it.
proc minimal_zynqmp_create {board_part f_mhz} {
    if {$board_part eq ""} {
        error "minimal_zynqmp: no board part given"
    }
    set project_board [get_property BOARD_PART [current_project]]
    # board parts compare without case, as Vivado compares them
    if {[string tolower $project_board] ne [string tolower $board_part]} {
        error "minimal_zynqmp: the project is on board part '$project_board', not '$board_part'"
    }
    set part [get_property PART [current_project]]
    set arch [get_property ARCHITECTURE [get_parts $part]]
    if {$arch ni {zynquplus zynquplusRFSOC}} {
        error "minimal_zynqmp: part $part ($arch) has no Zynq UltraScale+ processor"
    }
    # digits and an optional fraction: no sign, exponent, NaN or infinity reaches the
    # processor, and no leading zero, which Tcl reads as octal
    if {![regexp {^(0|[1-9][0-9]*)(\.[0-9]+)?$} $f_mhz] || $f_mhz <= 0} {
        error "minimal_zynqmp: the kernel clock's rate is not a positive decimal in MHz: '$f_mhz'"
    }

    set ps [create_bd_cell -type ip -vlnv [minimal_zynqmp_vlnv zynq_ultra_ps_e] zynq_ps]
    apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e \
        -config {apply_board_preset "1"} $ps
    # without its preset the processor keeps the IP's defaults, which match no board
    if {[get_property CONFIG.PSU__PRESET_APPLIED $ps] ne "1"} {
        error "minimal_zynqmp: no preset of board part '$board_part' is shown applied"
    }

    # Off: the managers HPM0 FPD, HPM1 FPD, HPM0 LPD (M_AXI_GP0..2), the subordinates
    # HPC0, HPC1, HP0..HP3, LPD (S_AXI_GP0..6), ACP, ACE, and both interrupt inputs.
    # On: pl_clk0 alone of the fabric clocks, with one fabric reset.
    set settings {}
    foreach use {M_AXI_GP0 M_AXI_GP1 M_AXI_GP2 S_AXI_GP0 S_AXI_GP1 S_AXI_GP2 S_AXI_GP3
            S_AXI_GP4 S_AXI_GP5 S_AXI_GP6 S_AXI_ACP S_AXI_ACE IRQ0 IRQ1} {
        lappend settings CONFIG.PSU__USE__$use 0
    }
    lappend settings CONFIG.PSU__FPGA_PL0_ENABLE 1 CONFIG.PSU__FPGA_PL1_ENABLE 0 \
        CONFIG.PSU__FPGA_PL2_ENABLE 0 CONFIG.PSU__FPGA_PL3_ENABLE 0 \
        CONFIG.PSU__USE__FABRIC__RST 1 CONFIG.PSU__NUM_FABRIC_RESETS 1 \
        CONFIG.PSU__OVERRIDE__BASIC_CLOCK 0
    set_property -dict $settings $ps
    # the requested rate takes effect only with manual clock mode off (above), which the
    # presets of some boards switch on; in automatic mode Vivado may change the
    # processor's other clocks too
    set_property CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ $f_mhz $ps
    # what the processor's clock dividers make of the request
    set stated [get_property CONFIG.FREQ_HZ [get_bd_pins $ps/pl_clk0]]
    if {![regexp {^([1-9][0-9]*)(\.0+)?$} $stated -> delivered_hz]} {
        error "minimal_zynqmp: pl_clk0 has no positive whole rate in hertz: '$stated'"
    }

    # the kernel reset: the processor's fabric reset, asynchronous to the kernel clock,
    # synchronised to it
    set rst [create_bd_cell -type ip -vlnv [minimal_zynqmp_vlnv proc_sys_reset] rst_kernel]
    connect_bd_net [get_bd_pins $ps/pl_clk0] [get_bd_pins $rst/slowest_sync_clk]
    connect_bd_net [get_bd_pins $ps/pl_resetn0] [get_bd_pins $rst/ext_reset_in]

    return [dict create processor zynq_ps clock zynq_ps/pl_clk0 \
        reset rst_kernel/peripheral_aresetn delivered_hz $delivered_hz]
}
