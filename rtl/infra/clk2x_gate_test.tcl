#############################################################################
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @brief Standalone block-design regression of clk2x_domain's procedures.
# @author Thomas Keller <github@tafk.dev>
#
# Run from a writable build directory:
# vivado -mode batch -source <rtl>/infra/clk2x_gate_test.tcl
# An optional first Tcl argument selects the part.
#
# The procedures come from the reader, as an integrator takes them: the files
# `abc_reader.py procedures infra/clk2x_domain` lists, sourced in this session,
# must define clk2x_gen_create and clk2x_gate. The test creates the clock
# generator with them, gates streams through hierarchy pins and checks a
# refusal; its last line, after every call, is RESULT PASS or RESULT FAIL. The
# reader runs in the caller's Python: ABC_PYTHON, else the first python3 of
# 3.10 or later on PATH (Vivado puts its own, older one first).
#############################################################################

# Sourced from within itself (a procedures declaration that names this test):
# return, so that the run that sourced it finds no entry points and says so
if {[info exists ::clk2x_gate_test]} { return }
set ::clk2x_gate_test 1

set rtl_dir [file dirname [file dirname [file normalize [info script]]]]

proc gate_test_python {} {
    if {[info exists ::env(ABC_PYTHON)]} { return $::env(ABC_PYTHON) }
    foreach d [split $::env(PATH) :] {
        set p [file join $d python3]
        if {[file executable $p]
            && ![catch {exec $p -I -c {import sys; sys.exit(sys.version_info < (3, 10))}}]} {
            return $p
        }
    }
    error "no python3 of 3.10 or later on PATH; set ABC_PYTHON"
}

# What the reader states of infra/clk2x_domain: a line per file
proc gate_test_reader {rtl_dir args} {
    set python [gate_test_python]
    if {[catch {exec $python -I -B $rtl_dir/abc_reader.py {*}$args infra/clk2x_domain} out]} {
        error "the reader refused infra/clk2x_domain: $out"
    }
    return [split [string trim $out] \n]
}

proc gate_test_hierarchy {path} {
    create_bd_cell -type hier $path
    create_bd_intf_pin -mode Slave -vlnv xilinx.com:interface:axis_rtl:1.0 $path/s_axis_input
    create_bd_intf_pin -mode Master -vlnv xilinx.com:interface:axis_rtl:1.0 $path/m_axis_output
}

proc gate_test_run {rtl_dir part} {
    # The procedures, from the reader, sourced as an integrator sources them
    set procedures [gate_test_reader $rtl_dir procedures]
    if {[llength $procedures] == 0} {
        error "infra/clk2x_domain declares no procedures"
    }
    foreach f $procedures {
        uplevel #0 [list source $f]
    }
    foreach entry {clk2x_gen_create clk2x_gate} {
        if {[info procs ::$entry] eq ""} {
            error "the procedures of infra/clk2x_domain ([join $procedures {, }]) define no $entry"
        }
    }
    puts "PROCEDURES PASS [join $procedures { }]"

    # An on-disk project lets Vivado resolve module references automatically.
    set out [file normalize clk2x_gate_test]
    file mkdir $out
    set fp [open $out/leaf.v w]
    puts $fp {
module leaf (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 clk CLK" *)
    (* X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF s_axis_input:m_axis_output" *)
    input clk,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 s_axis_input TDATA" *)
    input [31:0] s_axis_input_tdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 s_axis_input TVALID" *)
    input s_axis_input_tvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 s_axis_input TREADY" *)
    output s_axis_input_tready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 m_axis_output TDATA" *)
    output [31:0] m_axis_output_tdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 m_axis_output TVALID" *)
    output m_axis_output_tvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:axis:1.0 m_axis_output TREADY" *)
    input m_axis_output_tready
);
    assign m_axis_output_tdata = s_axis_input_tdata;
    assign m_axis_output_tvalid = s_axis_input_tvalid;
    assign s_axis_input_tready = m_axis_output_tready;
endmodule
}
    close $fp
    create_project -force gated $out/project -part $part
    add_files -norecurse $out/leaf.v
    # The generator's HDL, from the reader
    set hdl [lsearch -all -inline -not [gate_test_reader $rtl_dir files] *.xdc]
    add_files -norecurse $hdl
    create_bd_design gated

    # Creation: the clock generator and its ports, at 100 MHz
    clk2x_gen_create 100.0 $out/clk2x.json
    set dom [get_bd_cells -quiet clk2x_domain]
    if {$dom eq ""} {
        error "clk2x_gen_create made no cell clk2x_domain"
    }
    set fp [open $out/clk2x.json]
    set json [read $fp]
    close $fp
    set p [clk2x_mmcm_params $part 100.0]
    foreach key {M D O1 O2} {
        set stated [get_property CONFIG.$key $dom]
        if {$stated != [dict get $p $key] || ![regexp "\"$key\": $stated\\M" $json]} {
            error "clk2x_domain's $key is $stated; the MMCM settings give [dict get $p $key]: $json"
        }
    }
    set family [get_property CONFIG.FAMILY $dom]
    if {$family ne [clk2x_mmcm_family $part]} {
        error "clk2x_domain's FAMILY is $family on $part"
    }
    foreach port {ap_clk ap_rst_n} {
        if {[get_bd_ports $port] eq ""} { error "clk2x_gen_create made no port $port" }
    }
    puts "CREATE PASS [get_property VLNV $dom] FAMILY=$family\
        [join [lmap k {M D O1 O2} {string cat $k= [dict get $p $k]}] { }]"

    # Gating: streams through one and two levels of hierarchy
    gate_test_hierarchy one
    create_bd_cell -type module -reference leaf one/leaf
    gate_test_hierarchy two
    gate_test_hierarchy two/inner
    create_bd_cell -type module -reference leaf two/inner/leaf
    foreach path {one two/inner} {
        foreach name {s_axis_input m_axis_output} {
            connect_bd_intf_net [get_bd_intf_pins $path/$name] \
                [get_bd_intf_pins $path/leaf/$name]
        }
    }
    foreach name {s_axis_input m_axis_output} {
        connect_bd_intf_net [get_bd_intf_pins two/$name] \
            [get_bd_intf_pins two/inner/$name]
    }

    foreach {pin port} {one/s_axis_input s_axis_0 one/m_axis_output m_axis_0 \
                        two/s_axis_input s_axis_1 two/m_axis_output m_axis_1} {
        set gate [clk2x_gate [get_bd_intf_pins $pin] $port $out]
        set widths [dict create]
        foreach p [get_bd_pins -of_objects [get_bd_intf_pins $gate/outer]] {
            set left [get_property LEFT $p]
            set width [expr {$left eq "" ? 1 : abs($left - [get_property RIGHT $p]) + 1}]
            dict set widths [get_property NAME $p] $width
        }
        foreach {signal expected} {outer_tdata 32 outer_tvalid 1 outer_tready 1} {
            if {![dict exists $widths $signal] || [dict get $widths $signal] != $expected} {
                error "gate width: $pin/$signal must be $expected bits; got $widths"
            }
        }
        foreach {gpin source} {clk clk2x_domain/clk rst_n clk2x_domain/rst_n} {
            set net [get_bd_nets -of_objects [get_bd_pins $gate/$gpin]]
            if {[lsearch [get_bd_pins -of_objects $net] [get_bd_pins $source]] < 0} {
                error "gate $gate: $gpin is not driven by $source"
            }
        }
        puts "GATE PASS $pin $widths"
    }

    gate_test_hierarchy empty
    if {![catch {clk2x_gate [get_bd_intf_pins empty/s_axis_input] unused $out} msg] \
        || ![string match {*empty/s_axis_input connects to no cell pin inside its hierarchy*} $msg]} {
        error "empty hierarchy must be refused by name; got $msg"
    }
    puts "REFUSAL PASS $msg"
    close_project
    return [llength $procedures]
}

set part xczu3eg-sbva484-1-e
if {[llength $argv] > 0} { set part [lindex $argv 0] }
if {[catch {gate_test_run $rtl_dir $part} found options]} {
    puts "RESULT FAIL $found"
    puts [dict get $options -errorinfo]
    exit 1
}
puts "RESULT PASS top=clk2x_gate_test stage=block_design part=$part procedures=$found\
    created=1 gates=4 signals=12 data_width_checks=4 refusals=1"
exit 0
