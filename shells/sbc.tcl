# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
#
# The shells' build Tcl (the SBC flow), as rtl/abc.tcl is the kernels': run_tests.sh
# runs it in Vivado batch mode in a test's own directory,
#
#   vivado -mode batch -source sbc.tcl -tclargs <spec>.sbc <board> <bd|impl> <release>
#
# An .sbc file is processed as Tcl:
#
#   script <file> <procedure>             the shell script beside the .sbc, its procedure
#   processor <ip>                        the processor the shell is built around, a row of
#                                         the table below
#   rates <MHz> ...                       the kernel clock's rates a board is validated at
#   enable <board> <interface> <bits>     on <board>, a design switching the processor's
#                                         interface <interface> back on, by the name its
#                                         setting has (M_AXI_GP0)
#   inexact <board> <MHz>                 on <board>, a design at a rate its preset's
#                                         clock source cannot deliver within 1 %
#   board <name> <board part> -memory <n>G|<n>M [-impl]
#                                         a board, the memory it has, -impl: built in impl
#
# bd makes per rate a fresh project and block design on the board part, calls the
# procedure and validates the design, then the inexact and enable designs where the
# board has them. impl builds the shell at the first rate with a loop-back through the
# library's DMA kernels (movers.tcl) to a bitstream. Each design checks what Vivado
# reads back and writes facts.json in its own directory (the rate, inexact, enable or
# impl). A failed check prints a line starting "Error:" and the test goes on to its
# next check. Lines starting "Warning:" fail nothing: "Warning: memory range" where the
# board's preset configures more memory than the board has, "Warning: preset memory" where
# Vivado restates a timing of the preset's memory, "Warning: preset clocks" where a clock
# reads back differently from the preset's. A design that attaches to the
# shell regenerates its products after attaching. Board files are looked up in the
# directories of BOARD_REPO_PATHS (colon-separated) besides Vivado's own.

set sbc_root [file dirname [file normalize [info script]]]
if {[llength $argv] != 4} {
    error "sbc: usage: sbc.tcl <spec>.sbc <board> <bd|impl> <release>"
}
lassign $argv sbc_file sbc_board sbc_mode sbc_release
set sbc_file [file normalize $sbc_file]
set sbc_test "[file rootname [file tail $sbc_file]]@$sbc_board"
set sbc_errors {}

# A failed check: counted by the runner, kept in the design's facts
proc fail {what} {
    puts "Error: $::sbc_test: $what"
    lappend ::sbc_errors $what
}

#----------------------------------------------------------------------------
# JSON for facts.json: each procedure returns the JSON text of its value

proc js {s} {
    set map {\\ \\\\ \" \\\" \n \\n \r \\r \t \\t}
    return "\"[string map $map $s]\""
}
# A number where the text is a decimal one, else a string
proc jn {s} {
    if {[regexp {^-?(0|[1-9][0-9]*)(\.[0-9]+)?$} $s]} { return $s }
    return [js $s]
}
proc jb {b} { return [expr {$b ? "true" : "false"}] }
# An object of key and JSON value pairs
proc jo {args} {
    if {[llength $args] == 1} { set args [lindex $args 0] }
    set items {}
    foreach {k v} $args { lappend items "[js $k]: $v" }
    return "\{[join $items {, }]\}"
}
proc ja {items} { return "\[[join $items {, }]\]" }
# An object of strings from a dict
proc jstrings {d} {
    set items {}
    dict for {k v} $d { lappend items $k [js $v] }
    return [jo $items]
}

#----------------------------------------------------------------------------
# Reading back

# A property of an object, or a failure if the object does not have it
proc prop {obj name} {
    if {$obj eq "" || [lsearch -exact [list_property $obj] $name] < 0} {
        fail "$obj has no property $name"
        return ""
    }
    return [get_property $name $obj]
}

proc sha256 {file} {
    return [lindex [exec sha256sum $file] 0]
}

# A file's text
proc file_text {file} {
    set f [open $file]
    set text [read $f]
    close $f
    return $text
}

#----------------------------------------------------------------------------
# The .sbc

namespace eval ::sbc::spec {
    variable script {} procedure {} processor {} rates {} enables {} inexacts {} boards {}
    proc script {file procedure} {
        set ::sbc::spec::script $file
        set ::sbc::spec::procedure $procedure
    }
    proc processor {ip} { set ::sbc::spec::processor $ip }
    proc rates {args} { set ::sbc::spec::rates $args }
    proc enable {board use width} { dict set ::sbc::spec::enables $board [list $use $width] }
    proc inexact {board rate} { dict set ::sbc::spec::inexacts $board $rate }
    proc board {name board_part args} {
        set memory {}
        set impl 0
        while {[llength $args]} {
            set args [lassign $args opt]
            switch -- $opt {
                -memory {
                    set args [lassign $args value]
                    if {![regexp {^([1-9][0-9]*)([MG])$} $value -> n unit]} {
                        error "sbc: board $name: -memory takes <n>G or <n>M, not '$value'"
                    }
                    set memory [expr {$n * ($unit eq "G" ? 1 << 30 : 1 << 20)}]
                }
                -impl { set impl 1 }
                default { error "sbc: board $name: unknown option '$opt'" }
            }
        }
        if {$memory eq {}} { error "sbc: board $name: no -memory" }
        dict set ::sbc::spec::boards $name [dict create board_part $board_part memory $memory impl $impl]
    }
}
namespace eval ::sbc::spec [list source $sbc_file]
set spec_dir [file dirname $sbc_file]
set script_file [file join $spec_dir $::sbc::spec::script]
set shell_proc $::sbc::spec::procedure
set rates $::sbc::spec::rates

# Held to the runner's membership when called without it
if {$sbc_mode ni {bd impl}} {
    error "sbc: unknown mode '$sbc_mode'"
}
if {![dict exists $::sbc::spec::boards $sbc_board]} {
    error "sbc: $sbc_board is not a board of [file tail $sbc_file]"
}
set board [dict get $::sbc::spec::boards $sbc_board]
if {$sbc_mode eq "impl" && ![dict get $board impl]} {
    error "sbc: $sbc_board is not marked -impl in [file tail $sbc_file]"
}
if {![regexp {^([0-9]+\.[0-9]+)} [version -short] -> tool_release] || $tool_release ne $sbc_release} {
    error "sbc: Vivado [version -short] is not the release $sbc_release the runner reads"
}
if {[llength $rates] == 0} {
    error "sbc: [file tail $sbc_file] names no rates"
}

#----------------------------------------------------------------------------
# The processor

# What each processor calls the settings and pins the checks read, by its IP:
#   use           what the setting that switches an interface on starts with
#   off           the interfaces the shell switches off, by the rest of that setting's name
#   settings      the other settings the shell writes, each with its value
#   rate          the kernel clock's requested rate
#   source actual dividers    what the kernel clock is made of: its source, its rate in MHz
#                 and the two dividers
#   pll           the two settings whose product is the source's rate in MHz, where the shell
#                 works the delivered rate out of them and the dividers, and requests another
#                 where Vivado answers above the request; none where the clock pin states it
#   divider_max   the largest value of either divider, where the shell works the rate out: it
#                 owes the highest they give at or below the request
#   clock reset   the pins of the kernel clock and of the fabric reset
#   widths        an interface's pattern and its width setting's name, a pair for each kind;
#                 an interface of none of them has one width, or is an interrupt input
#   beside        an interface's pattern and the name of the one other interface that comes
#                 with it when it is switched on, a pair for each kind
#   mode          the manual clock mode
#   clocks        the patterns of the preset's clock settings, and of those among them that
#                 the shell sets: the fabric clocks', and an interface's clock rate
#   ddr           what the memory controller's settings start with
#   geometry      the ends of those that say how much memory they configure
#   restated      the ends of those Vivado works out from the memory's part number, whatever
#                 the preset says of them
#   high          the last address of the memory
#   low           the setting of the memory's first address, and that address; none where the
#                 processor states the memory's extent alone
#   ddr_clock     the memory controller's clock in MHz
#   memory control    the interface the loop-back's memory managers are attached to, and the
#                 one its control is reached through, each with the width it is set to
#   segments      the pattern of the memory segments the first offers
#   starts        each of those segments' name and first address, which the processor fixes
#   address_bits  the bits of its address
#   aperture      where the second places the control windows: from, and up to
set processors [dict create zynq_ultra_ps_e {
    use          CONFIG.PSU__USE__
    off          {M_AXI_GP0 M_AXI_GP1 M_AXI_GP2 S_AXI_GP0 S_AXI_GP1 S_AXI_GP2 S_AXI_GP3
                  S_AXI_GP4 S_AXI_GP5 S_AXI_GP6 S_AXI_ACP S_AXI_ACE IRQ0 IRQ1}
    settings     {CONFIG.PSU__FPGA_PL0_ENABLE 1 CONFIG.PSU__FPGA_PL1_ENABLE 0
                  CONFIG.PSU__FPGA_PL2_ENABLE 0 CONFIG.PSU__FPGA_PL3_ENABLE 0
                  CONFIG.PSU__USE__FABRIC__RST 1 CONFIG.PSU__NUM_FABRIC_RESETS 1
                  CONFIG.PSU__OVERRIDE__BASIC_CLOCK 0}
    rate         CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ
    source       CONFIG.PSU__CRL_APB__PL0_REF_CTRL__SRCSEL
    actual       CONFIG.PSU__CRL_APB__PL0_REF_CTRL__ACT_FREQMHZ
    dividers     {CONFIG.PSU__CRL_APB__PL0_REF_CTRL__DIVISOR0
                  CONFIG.PSU__CRL_APB__PL0_REF_CTRL__DIVISOR1}
    pll          {}
    divider_max  {}
    clock        pl_clk0
    reset        pl_resetn0
    widths       {{^M_AXI_GP([0-9])$} CONFIG.PSU__MAXIGP%s__DATA_WIDTH
                  {^S_AXI_GP([0-9])$} CONFIG.PSU__SAXIGP%s__DATA_WIDTH}
    beside       {}
    mode         CONFIG.PSU__OVERRIDE__BASIC_CLOCK
    clocks       {{^CONFIG\.PSU__CR[FL]_APB__} {__PL[0-3]_REF_CTRL__}}
    ddr          CONFIG.PSU__DDRC__
    geometry     {MEMORY_TYPE BUS_WIDTH DRAM_WIDTH DEVICE_CAPACITY RANK_ADDR_COUNT ECC}
    restated     {}
    high         CONFIG.PSU_DDR_RAM_HIGHADDR
    low          {}
    ddr_clock    CONFIG.PSU__CRF_APB__DDR_CTRL__ACT_FREQMHZ
    memory       {S_AXI_GP2 128}
    control      {M_AXI_GP0 128}
    segments     */SAXIGP2/*DDR*
    starts       {HP0_DDR_LOW 0x0 HP0_DDR_HIGH 0x800000000}
    address_bits 49
    aperture     {0xA0000000 0xB0000000}
} processing_system7 {
    use          CONFIG.PCW_USE_
    off          {M_AXI_GP0 M_AXI_GP1 S_AXI_GP0 S_AXI_GP1 S_AXI_ACP S_AXI_HP0 S_AXI_HP1
                  S_AXI_HP2 S_AXI_HP3 FABRIC_INTERRUPT DMA0 DMA1 DMA2 DMA3}
    settings     {CONFIG.PCW_EN_CLK0_PORT 1 CONFIG.PCW_EN_CLK1_PORT 0
                  CONFIG.PCW_EN_CLK2_PORT 0 CONFIG.PCW_EN_CLK3_PORT 0
                  CONFIG.PCW_EN_RST0_PORT 1 CONFIG.PCW_EN_RST1_PORT 0
                  CONFIG.PCW_EN_RST2_PORT 0 CONFIG.PCW_EN_RST3_PORT 0
                  CONFIG.PCW_OVERRIDE_BASIC_CLOCK 0 CONFIG.PCW_FCLK0_PERIPHERAL_CLKSRC {IO PLL}}
    rate         CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ
    source       CONFIG.PCW_FCLK0_PERIPHERAL_CLKSRC
    actual       CONFIG.PCW_ACT_FPGA0_PERIPHERAL_FREQMHZ
    dividers     {CONFIG.PCW_FCLK0_PERIPHERAL_DIVISOR0 CONFIG.PCW_FCLK0_PERIPHERAL_DIVISOR1}
    pll          {CONFIG.PCW_CRYSTAL_PERIPHERAL_FREQMHZ CONFIG.PCW_IOPLL_CTRL_FBDIV}
    divider_max  63
    clock        FCLK_CLK0
    reset        FCLK_RESET0_N
    widths       {{^S_AXI_HP([0-3])$} CONFIG.PCW_S_AXI_HP%s_DATA_WIDTH}
    beside       {{^S_AXI_HP([0-3])$} S_AXI_HP%s_FIFO_CTRL}
    mode         CONFIG.PCW_OVERRIDE_BASIC_CLOCK
    clocks       {{^CONFIG\.PCW_.*(_FREQMHZ|_CLKSRC|_DIVISOR[01]|_FBDIV)$}
                  {_(FCLK|FPGA)[0-3]_|_AXI_(GP|HP|ACP)[0-3]?_FREQMHZ$}}
    ddr          CONFIG.PCW_UIPARAM_DDR_
    geometry     {MEMORY_TYPE BUS_WIDTH DRAM_WIDTH DEVICE_CAPACITY ECC}
    restated     {T_RC T_RCD T_RP}
    high         CONFIG.PCW_DDR_RAM_HIGHADDR
    low          {CONFIG.PCW_DDR_RAM_BASEADDR 0x00100000}
    ddr_clock    CONFIG.PCW_UIPARAM_DDR_FREQ_MHZ
    memory       {S_AXI_HP0 64}
    control      {M_AXI_GP0 32}
    segments     */S_AXI_HP0/*DDR*
    starts       {HP0_DDR_LOWOCM 0x0}
    address_bits 32
    aperture     {0x40000000 0x80000000}
}]
set processor_ip $::sbc::spec::processor
if {![dict exists $processors $processor_ip]} {
    error "sbc: [file tail $sbc_file]'s processor '$processor_ip' is not one of [dict keys $processors]"
}
# What the .sbc's processor calls it
proc ps_name {what} {
    return [dict get $::processors $::processor_ip $what]
}

#----------------------------------------------------------------------------
# The board's files, before any project

set repos {}
if {[info exists ::env(BOARD_REPO_PATHS)]} {
    foreach p [split $::env(BOARD_REPO_PATHS) :] {
        if {$p ne ""} { lappend repos [file normalize $p] }
    }
}
if {[llength $repos]} {
    set_param board.repoPaths [concat [get_param board.repoPaths] $repos]
}
set board_part [dict get $board board_part]
set bps [get_board_parts -quiet $board_part]
if {[llength $bps] != 1} {
    error "sbc: [llength $bps] board parts match $board_part"
}
set board_xml [get_property FILE_NAME $bps]
set part [get_property PART_NAME $bps]
# The board's preset file and, in it, the processor's preset: the one board.xml names
# for the processor's interface, else the one preset of the processor in the file
set text [file_text $board_xml]
if {![regexp {<board\s[^>]*\spreset_file="([^"]+)"} $text -> preset_name]} {
    error "sbc: $board_xml names no preset file"
}
set preset_xml [file join [file dirname $board_xml] $preset_name]
set preset_proc {}
foreach intf [regexp -all -inline {<interface\s[^>]*>} $text] {
    if {[string match "*type=\"xilinx.com:$processor_ip:*" $intf]} {
        regexp {preset_proc="([^"]+)"} $intf -> preset_proc
    }
}
proc xml_unescape {s} {
    return [string map {&lt; < &gt; > &quot; \" &apos; ' &amp; &} $s]
}
# The text between the end of the first match of start_re at or after from and the next
# end; or empty, with to set to -1, where either is missing
proc element {text start_re end from {to_var {}}} {
    if {$to_var ne ""} { upvar 1 $to_var to }
    set to -1
    if {![regexp -indices -start $from $start_re $text tag]} { return {} }
    set to [string first $end $text [lindex $tag 1]]
    if {$to < 0} { return {} }
    return [string range $text [expr {[lindex $tag 1] + 1}] [expr {$to - 1}]]
}
set ip_presets {}
set text [file_text $preset_xml]
set at 0
while {[regexp -indices -start $at {<ip_preset\s[^>]*>} $text tag]} {
    set body [element $text {<ip_preset\s[^>]*>} </ip_preset> $at at]
    if {$at < 0} { break }
    regexp {preset_proc_name="([^"]+)"} [string range $text {*}$tag] -> name
    set params [element $body "<ip\\s\[^>\]*name=\"$processor_ip\"\[^>\]*>" </ip> 0 end]
    if {$end >= 0} { dict set ip_presets $name $params }
}
if {$preset_proc eq "" && [dict size $ip_presets] == 1} {
    set preset_proc [lindex [dict keys $ip_presets] 0]
}
if {![dict exists $ip_presets $preset_proc]} {
    error "sbc: $preset_xml holds no single preset of $processor_ip"
}
set preset {}
foreach {all name value} [regexp -all -inline \
        {<user_parameter\s+name="([^"]+)"\s+value="([^"]*)"} [dict get $ip_presets $preset_proc]] {
    dict set preset $name [xml_unescape $value]
}

# The library's commit where its tree is a Git checkout of its own, with its changes;
# elsewhere (a copy, an archive) the facts name no commit
set library_commit {}
set library_root [file dirname $sbc_root]
catch {
    if {[file normalize [exec git -C $library_root rev-parse --show-toplevel 2>/dev/null]] eq $library_root} {
        set library_commit [exec git -C $library_root rev-parse HEAD 2>/dev/null]
        if {[exec git -C $library_root status --porcelain 2>/dev/null] ne ""} {
            append library_commit "+changes"
        }
    }
}
set facts_sources [list \
    script [js [file tail $script_file]] script_sha256 [js [sha256 $script_file]] \
    sbc [js [file tail $sbc_file]] sbc_sha256 [js [sha256 $sbc_file]]]
if {$library_commit ne ""} { lappend facts_sources library_commit [js $library_commit] }
set facts_sources [jo $facts_sources]
set facts_board [jo \
    name [js $sbc_board] board_part [js $board_part] part [js $part] \
    files [js [file dirname $board_xml]] repository [js [get_property REPOSITORY $bps]] \
    file_version [js [get_property BOARD_PART_FILE_VERSION $bps]] \
    board_xml_sha256 [js [sha256 $board_xml]] \
    preset_file [js $preset_name] preset_sha256 [js [sha256 $preset_xml]] \
    preset_proc [js $preset_proc]]

#----------------------------------------------------------------------------
# The shell and its checks

# The settings the shell writes: the interfaces it switches off, and the rest
set shell_settings {}
foreach use [ps_name off] { dict set shell_settings [ps_name use]$use 0 }
dict for {name value} [ps_name settings] { dict set shell_settings $name $value }
set rate_param [ps_name rate]

# The name a row of patterns gives a processor interface, or none
proc by_interface {row use} {
    foreach {pattern name} [ps_name $row] {
        if {[regexp $pattern $use -> n]} { return [format $name $n] }
    }
    return {}
}

# The width parameter of a processor interface, or none (one of one width, an interrupt)
proc width_param {use} {
    return [by_interface widths $use]
}

# The smallest product of two dividers, each a whole number up to largest, that divides
# pll_mhz to a rate at or below asked_hz; or none where none does. Every product is tried.
proc smallest_divisor {pll_mhz largest asked_hz} {
    set found {}
    for {set a 1} {$a <= $largest} {incr a} {
        for {set b $a} {$b <= $largest} {incr b} {
            set product [expr {$a * $b}]
            if {round(1e6 * $pll_mhz / $product) <= $asked_hz &&
                    ($found eq "" || $product < $found)} {
                set found $product
            }
        }
    }
    return $found
}

# A fresh project and block design on the board part in dir, with the shell made at
# rate; returns the procedure's dict
proc make_shell {dir rate} {
    create_project -force shell $dir -part $::part
    set_property BOARD_PART_REPO_PATHS [get_param board.repoPaths] [current_project]
    set_property BOARD_PART $::board_part [current_project]
    create_bd_design shell
    source $::script_file
    return [$::shell_proc $::board_part $rate]
}

# The processor's settings as read back: those the shell writes, the rate, and the
# given width parameters
proc read_settings {ps {extra {}}} {
    set d {}
    foreach name [concat [dict keys $::shell_settings] [list $::rate_param] $extra] {
        dict set d $name [prop $ps $name]
    }
    return $d
}

# Checks 1 to 5 of the shell as made at rate, after validation; returns its facts. An
# inexact design expects the delivered rate more than 1 % from the request.
proc check_shell {shell rate {inexact 0}} {
    set ps [get_bd_cells [dict get $shell processor]]
    set rst [get_bd_cells rst_kernel]
    set facts {}

    # 1. Settings: as the shell wrote them, and the rate as requested
    set settings [read_settings $ps]
    dict for {name value} $::shell_settings {
        if {[dict get $settings $name] ne $value} {
            fail "$name reads '[dict get $settings $name]', the shell sets $value"
        }
    }
    set delivered [dict get $shell delivered_hz]
    set read_rate [dict get $settings $::rate_param]
    # the request, or the lower one a shell that works out the rate made in its place
    set again [expr {[ps_name pll] ne "" && [string is double -strict $read_rate] &&
        $read_rate < $rate && abs($read_rate * 1e6 - $delivered) <= 1}]
    if {![string is double -strict $read_rate] || ($read_rate != $rate && !$again)} {
        fail "$::rate_param reads '$read_rate', requested $rate"
    }
    dict set facts settings [jstrings $settings]

    # 2. Delivered rate: the pin after validation, as the procedure returned it, and
    # within 1 % of the request (an inexact design: further from it)
    set pin_hz [prop [get_bd_pins [dict get $shell clock]] CONFIG.FREQ_HZ]
    # a shell that works the rate out is compared with it below; the pin states that rate in
    # single precision
    set rounding [expr {[ps_name pll] eq "" ? 0 : $delivered / double(1 << 23)}]
    if {![regexp {^[1-9][0-9]*$} $delivered]} {
        fail "delivered_hz '$delivered' is not a positive whole number of hertz"
    } elseif {![string is double -strict $pin_hz] || abs($pin_hz - $delivered) > $rounding} {
        fail "[dict get $shell clock] is at '$pin_hz' Hz after validation, delivered_hz $delivered"
    } elseif {!$inexact && abs($delivered - $rate * 1e6) > $rate * 1e4} {
        fail "delivered $delivered Hz is not within 1 % of $rate MHz"
    } elseif {$inexact && abs($delivered - $rate * 1e6) <= $rate * 1e4} {
        fail "delivered $delivered Hz is within 1 % of $rate MHz: the inexact design shows nothing"
    }
    # the source PLL's rate, as the kernel clock's dividers divide it
    set source [prop $ps [ps_name source]]
    set act [prop $ps [ps_name actual]]
    lassign [lmap name [ps_name dividers] {prop $ps $name}] d0 d1
    set pll {}
    if {[string is double -strict $act] && [string is integer -strict $d0] &&
            [string is integer -strict $d1]} {
        set pll [format %.6f [expr {$act * $d0 * $d1}]]
    } else {
        fail "the kernel clock's source rate cannot be read: $act MHz, dividers $d0 and $d1"
    }
    if {[ps_name pll] ne "" && $pll ne ""} {
        lassign [lmap name [ps_name pll] {prop $ps $name}] crystal multiplier
        set pll [format %.6f [expr {double($crystal) * $multiplier}]]
        set quotient [expr {round(1e6 * $pll / ($d0 * $d1))}]
        if {$quotient != $delivered} {
            fail "delivered_hz is $delivered, the source's $pll MHz over $d0 and $d1 is $quotient"
        }
        set asked [expr {round($rate * 1e6)}]
        # the highest the dividers give at or below the request
        set best [smallest_divisor $pll [ps_name divider_max] $asked]
        if {$delivered > $asked} {
            fail "delivered $delivered Hz is above the $rate MHz requested"
        } elseif {$d0 * $d1 != $best} {
            fail "delivered $delivered Hz is the source over [expr {$d0 * $d1}]; over $best it is\
                [expr {round(1e6 * $pll / $best)}] Hz, still not above the $rate MHz requested"
        }
    }
    dict set facts clock [jo requested_mhz [jn $rate] delivered_hz [jn $delivered] \
        freq_hz_validated [jn $pin_hz] inexact [jb $inexact] source [js $source] \
        source_mhz [jn $pll] divisors [ja [list [jn $d0] [jn $d1]]] act_freq_mhz [jn $act]]

    # 3. Reset: the returned clock is the processor's own and the returned reset
    # rst_kernel's peripheral_aresetn, active low; rst_kernel's clock on the returned
    # clock's net and its external reset on the processor's fabric reset, polarities
    # matching; its unused inputs tied inactive in the generated HDL
    set fabric_reset [ps_name reset]
    set clock_pin [get_bd_pins [dict get $shell clock]]
    if {$clock_pin eq "" || $clock_pin ne [get_bd_pins $ps/[ps_name clock]]} {
        fail "the returned clock '[dict get $shell clock]' is not the processor's [ps_name clock]"
    }
    set reset_polarity {}
    if {![dict exists $shell reset]} {
        fail "the procedure returns no reset"
    } else {
        set reset_pin [get_bd_pins [dict get $shell reset]]
        if {$reset_pin eq "" || $reset_pin ne [get_bd_pins $rst/peripheral_aresetn]} {
            fail "the returned reset '[dict get $shell reset]' is not rst_kernel's peripheral_aresetn"
        } else {
            set reset_polarity [prop $reset_pin CONFIG.POLARITY]
            if {$reset_polarity ne "ACTIVE_LOW"} {
                fail "the returned reset $reset_pin is '$reset_polarity', not ACTIVE_LOW"
            }
        }
    }
    set nets {}
    foreach {rpin ppin} [list slowest_sync_clk $clock_pin ext_reset_in $ps/$fabric_reset] {
        set rnet [get_bd_nets -quiet -of_objects [get_bd_pins $rst/$rpin]]
        set pnet [get_bd_nets -quiet -of_objects [get_bd_pins $ppin]]
        if {$rnet eq "" || $rnet ne $pnet} {
            fail "rst_kernel/$rpin is on net '$rnet', $ppin on '$pnet'"
        }
        dict set nets $rpin $rnet
    }
    set ext_high [prop $rst CONFIG.C_EXT_RESET_HIGH]
    set aux_high [prop $rst CONFIG.C_AUX_RESET_HIGH]
    set polarity [prop [get_bd_pins $ps/$fabric_reset] CONFIG.POLARITY]
    if {$polarity ne "ACTIVE_LOW" || $ext_high ne "0"} {
        fail "$fabric_reset is $polarity, rst_kernel's C_EXT_RESET_HIGH $ext_high"
    }
    set ties [reset_ties]
    set inactive [dict create dcm_locked "1'b1" mb_debug_sys_rst "1'b0" \
        aux_reset_in [expr {$aux_high eq "1" ? "1'b0" : "1'b1"}]]
    dict for {pin want} $inactive {
        if {![dict exists $ties $pin]} {
            fail "the generated HDL does not connect rst_kernel's $pin"
        } elseif {[dict get $ties $pin] ne $want} {
            fail "rst_kernel's $pin is tied to [dict get $ties $pin], inactive is $want"
        }
    }
    set returned [expr {[dict exists $shell reset] ? [dict get $shell reset] : ""}]
    dict set facts reset [jo returned [js $returned] \
        returned_polarity [js $reset_polarity] nets [jstrings $nets] ${fabric_reset}_polarity [js $polarity] \
        C_EXT_RESET_HIGH [js $ext_high] C_AUX_RESET_HIGH [js $aux_high] ties [jstrings $ties]]

    # 4. Preset: the processor's memory settings as the board's preset sets them
    set ddrc {}
    set restated {}
    dict for {name value} $::preset {
        if {[string match [ps_name ddr]* $name]} {
            set read [prop $ps $name]
            dict set ddrc $name [jo preset [js $value] read [js $read]]
            if {$read eq $value} { continue }
            if {[string range $name [string length [ps_name ddr]] end] in [ps_name restated]} {
                lappend restated "$name $value as $read"
            } else {
                fail "$name reads '$read', the board's preset sets '$value'"
            }
        }
    }
    if {[llength $ddrc] == 0} {
        fail "the board's preset sets no [ps_name ddr] parameter"
    }
    if {[llength $restated]} {
        puts "Warning: preset memory: $::sbc_board: Vivado restates [join $restated {, }]"
    }

    # 5. Memory range: what the processor configures against what the board has
    set geometry {}
    foreach name [ps_name geometry] {
        dict set geometry $name [prop $ps [ps_name ddr]$name]
    }
    # a controller with no setting of the ranks has one
    set rank_bits [expr {[dict exists $geometry RANK_ADDR_COUNT] ?
        [dict get $geometry RANK_ADDR_COUNT] : 0}]
    set configured {}
    if {[regexp {^([0-9]+) Bit} [dict get $geometry BUS_WIDTH] -> bus] &&
            [regexp {^([0-9]+) Bits} [dict get $geometry DRAM_WIDTH] -> dram] &&
            [regexp {^([0-9]+) MBits} [dict get $geometry DEVICE_CAPACITY] -> mbits] &&
            [regexp {^[0-9]+$} $rank_bits]} {
        set ranks [expr {1 << $rank_bits}]
        set configured [expr {$bus / $dram * $mbits * $ranks * (1 << 17)}]
    } else {
        fail "the processor's DDR geometry cannot be read: $geometry"
    }
    set high [prop $ps [ps_name high]]
    set range {}
    if {[string is wideinteger -strict $high]} {
        set range [expr {$high + 1}]
    } else {
        fail "[ps_name high] reads '$high'"
    }
    # where the processor states the memory's first address: that one, and both addresses as
    # the preset has them
    set low {}
    if {[ps_name low] ne ""} {
        lassign [ps_name low] low_name first
        set low [prop $ps $low_name]
        if {![same_value $low $first]} {
            fail "$low_name reads '$low', the memory answers from $first"
        }
        foreach {name read} [list $low_name $low [ps_name high] $high] {
            if {[dict exists $::preset $name] && ![same_value [dict get $::preset $name] $read]} {
                fail "$name reads '$read', the board's preset sets '[dict get $::preset $name]'"
            }
        }
    }
    set memory [dict get $::board memory]
    set warned 0
    if {$configured ne "" && $range ne ""} {
        if {$configured != $range} {
            fail "the DDR geometry configures $configured bytes, the address range is $range"
        }
        if {$range > $memory} {
            puts "Warning: memory range: $::sbc_board: the processor configures $range bytes,\
                the board has $memory"
            set warned 1
        }
    }
    dict set facts memory [jo geometry [jstrings $geometry] \
        configured_bytes [jn $configured] address_range_bytes [jn $range] \
        board_bytes [jn $memory] warning [jb $warned] preset_ddrc [jo $ddrc]]
    if {$low ne ""} {
        dict set facts ddr_window [jo first [js $low] last [js $high] \
            bytes [jn [expr {$range ne "" && [string is wideinteger -strict $low] ? $range - $low : ""}]]]
    }

    # The processor's interface settings that read on (its pins: pin_inventory)
    set uses {}
    foreach name [list_property $ps] {
        if {[string match [ps_name use]* $name] && [get_property $name $ps] eq "1"} {
            lappend uses [js $name]
        }
    }
    dict set facts uses_on [ja $uses]
    dict set facts ip [jo zynq_ps [js [prop $ps VLNV]] rst_kernel [js [prop $rst VLNV]]]
    return $facts
}

# The connections of rst_kernel's inputs in the block design's generated HDL
proc reset_ties {} {
    set bd [get_files shell.bd]
    generate_target synthesis $bd
    set dir [get_property DIRECTORY [current_project]]
    set hdl [glob -nocomplain [file join $dir *.gen sources_1 bd shell synth shell.v]]
    set ties {}
    if {[llength $hdl] != 1} {
        fail "no generated HDL of the block design in $dir"
        return $ties
    }
    set ports [element [file_text $hdl] {\srst_kernel\s*\(} ");" 0 end]
    if {$end < 0} {
        fail "no instance rst_kernel in $hdl"
        return $ties
    }
    foreach {all pin expr} [regexp -all -inline {\.(\w+)\(([^()]*)\)} $ports] {
        dict set ties $pin [string trim $expr]
    }
    return $ties
}

# A value of the board's preset, or empty where the preset does not set it
proc preset_value {name} {
    return [expr {[dict exists $::preset $name] ? [dict get $::preset $name] : ""}]
}

# Two settings' values the same: as numbers where both are, else as text
proc same_value {a b} {
    if {[string is double -strict $a] && [string is double -strict $b]} { return [expr {$a == $b}] }
    return [expr {$a eq $b}]
}

# The processor's clocks against the board's preset. The shell switches manual clock
# mode off, and in automatic mode Vivado may change clocks other than the kernel clock.
# Records the clock mode, the preset's and as read back, the memory controller's clock,
# and every clock setting the preset makes (the fabric clocks aside, which the shell
# sets) that reads back differently. Any such
# difference prints a line starting "Warning: preset clocks", which fails nothing.
# Returns the clocks' facts.
proc check_clocks {ps} {
    set props [list_property $ps]
    set mode [ps_name mode]
    set ddr [ps_name ddr_clock]
    lassign [ps_name clocks] clock_settings fabric_clocks
    set compared 0
    set differ {}
    set rates 0
    dict for {name value} $::preset {
        if {![regexp $clock_settings $name] || [regexp $fabric_clocks $name]} {
            continue
        }
        incr compared
        set read [expr {$name in $props ? [get_property $name $ps] : "(none)"}]
        if {![same_value $value $read]} {
            dict set differ $name [jo preset [js $value] read [js $read]]
            if {[string match *_ACT_*FREQMHZ $name]} { incr rates }
        }
    }
    set ddr_preset [preset_value $ddr]
    set ddr_read [prop $ps $ddr]
    set warned [expr {[dict size $differ] > 0}]
    if {$warned} {
        puts "Warning: preset clocks: $::sbc_board: clock mode [preset_value $mode] in the preset,\
            [prop $ps $mode] in the shell; [dict size $differ] of the preset's $compared clock\
            settings read back differently, $rates of them actual rates; the memory\
            controller's clock $ddr_preset MHz in the preset, $ddr_read MHz in the shell\
            (facts.json lists them)"
    }
    return [jo clock_mode [jo preset [js [preset_value $mode]] shell [js [prop $ps $mode]]] \
        ddr_ctrl_mhz [jo preset [jn $ddr_preset] read [jn $ddr_read]] \
        compared [jn $compared] differ_from_preset [jo $differ] warning [jb $warned]]
}

# A pin's width in bits
proc pin_width {pin} {
    set left [get_property -quiet LEFT $pin]
    set right [get_property -quiet RIGHT $pin]
    if {[string is integer -strict $left] && [string is integer -strict $right]} {
        return [expr {abs($left - $right) + 1}]
    }
    return 1
}

# What the processor offers the fabric, read from its pins: each interface pin with its
# interface type, mode and member pins' widths (EMIO GPIO's among them), and each other
# pin with its direction, type and width; returns them as facts
proc pin_inventory {ps} {
    set intfs {}
    foreach intf [get_bd_intf_pins -of_objects $ps] {
        set widths {}
        foreach m [get_bd_pins -quiet -of_objects $intf] {
            lappend widths [get_property NAME $m] [jn [pin_width $m]]
        }
        lappend intfs [get_property NAME $intf] [jo vlnv [js [get_property VLNV $intf]] \
            mode [js [get_property MODE $intf]] widths [jo $widths]]
    }
    set pins {}
    foreach pin [get_bd_pins -of_objects $ps] {
        if {[get_property INTF $pin] eq "TRUE"} { continue }
        lappend pins [get_property NAME $pin] [jo dir [js [get_property DIR $pin]] \
            type [js [get_property TYPE $pin]] width [jn [pin_width $pin]]]
    }
    return [jo interfaces [jo $intfs] pins [jo $pins]]
}

# The shell as made at rate: check_shell's checks, then its clocks against the preset
# and the processor's pins as the shell leaves them; returns its facts
proc check_made {shell rate {inexact 0}} {
    set facts [check_shell $shell $rate $inexact]
    set ps [get_bd_cells [dict get $shell processor]]
    dict set facts clocks [check_clocks $ps]
    dict set facts pins_created [pin_inventory $ps]
    return $facts
}

# After a design attached to the shell: its block design saved and its products
# generated again, so that the HDL and hardware handoff kept are the attached design's;
# returns the reset's ties read from them, which must still be inactive
proc regenerate_attached {} {
    save_bd_design
    set ties [reset_ties]
    dict for {pin want} {dcm_locked 1'b1 mb_debug_sys_rst 1'b0} {
        if {[dict exists $ties $pin] && [dict get $ties $pin] ne $want} {
            fail "after attaching, rst_kernel's $pin is tied to [dict get $ties $pin]"
        }
    }
    return [jo products [js "generated after attaching"] reset_ties [jstrings $ties]]
}

# Every pin of sinks on the net of pin; returns the net
proc check_on_net {pin sinks what} {
    set net [get_bd_nets -quiet -of_objects $pin]
    if {$net eq ""} {
        fail "$pin, the $what, is on no net"
    }
    foreach sink $sinks {
        set got [get_bd_nets -quiet -of_objects [get_bd_pins $sink]]
        if {$net eq "" || $got ne $net} {
            fail "$sink is on net '$got', not the $what's '$net'"
        }
    }
    return $net
}

# Switches on the processor interface use at width bits; returns the new interface pin and
# the clock pin the processor associates with it. Nothing else may come with it but the
# interface the processor's row names beside it (a Zynq-7000's HP port brings the counts of
# its FIFOs), which a design may leave open.
proc switch_on {ps use width} {
    set beside [by_interface beside $use]
    set before [get_bd_intf_pins -of_objects $ps]
    set settings [list [ps_name use]$use 1]
    if {[width_param $use] ne ""} { lappend settings [width_param $use] $width }
    set_property -dict $settings $ps
    set new {}
    foreach intf [get_bd_intf_pins -of_objects $ps] {
        if {$intf in $before} { continue }
        # by name: a comparison leaves the list's elements as text
        if {$beside ne "" && [get_property NAME [get_bd_intf_pins $intf]] eq $beside} { continue }
        lappend new $intf
    }
    if {[llength $new] != 1} {
        error "sbc: switching on $use gave [llength $new] new interfaces: $new"
    }
    set new [get_bd_intf_pins $new]
    set name [get_property NAME $new]
    set clk {}
    foreach pin [get_bd_pins -of_objects $ps -filter {TYPE == clk && DIR == I}] {
        if {$name in [split [get_property CONFIG.ASSOCIATED_BUSIF $pin] :]} { lappend clk $pin }
    }
    if {[llength $clk] != 1} {
        error "sbc: $name has [llength $clk] associated clock pins"
    }
    return [list $new [get_bd_pins $clk]]
}

# The shell's settings beside those read back after a design attached, failing on any
# difference but the expected ones
proc check_attached {before after expected} {
    dict for {name value} $after {
        if {[dict exists $expected $name]} {
            if {$value ne [dict get $expected $name]} {
                fail "$name reads '$value' after attaching, the design sets [dict get $expected $name]"
            }
        } elseif {$value ne [dict get $before $name]} {
            fail "$name changed from '[dict get $before $name]' to '$value' after attaching"
        }
    }
}

proc write_facts {dir design facts} {
    set all [list test [js $::sbc_test] design [js $design] mode [js $::sbc_mode] \
        release [js [version -short]] sources $::facts_sources board $::facts_board]
    dict for {k v} $facts { lappend all $k $v }
    lappend all verdict [js [expr {[llength $::sbc_errors] ? "fail" : "pass"}]]
    lappend all errors [ja [lmap e $::sbc_errors {js $e}]]
    set f [open [file join $dir facts.json] w]
    puts $f [jo $all]
    close $f
}

# Runs one design in its own directory: body makes and checks it, filling facts;
# a refusal or any other error fails the design, which is closed and kept as it is.
# The error's Tcl frames follow its line in the log, indented, and are kept in the
# facts as error_trace.
proc design {name body} {
    set ::sbc_errors {}
    set dir [file normalize $name]
    file delete -force $dir
    file mkdir $dir
    set ::facts {}
    if {[catch {uplevel 1 [list apply [list {dir} $body] $dir]} msg opts]} {
        fail "design $name: $msg"
        set trace [dict get $opts -errorinfo]
        foreach line [split $trace \n] { puts "    $line" }
        dict set ::facts error_trace [js $trace]
    }
    write_facts $dir $name $::facts
    if {[current_project -quiet] ne ""} { close_project }
    lappend ::sbc_failed {*}[lmap e $::sbc_errors {list $name $e}]
    puts "SBC $::sbc_test $name: [expr {[llength $::sbc_errors] ? "FAIL" : "PASS"}]"
}
set sbc_failed {}

#----------------------------------------------------------------------------
# impl: the loop-back through the library's DMA kernels, to a bitstream

# Exports a DMA kernel of hls/infra/dma_top.cpp for the part with Vitis HLS (movers.tcl)
# in dir/<top>; returns the IP's directory
proc export_mover {dir top period} {
    set work [file join $dir hls]
    file mkdir $work
    set ::env(SBC_HLS) [file normalize [file join $::sbc_root .. hls]]
    set ::env(SBC_TOP) $top
    set ::env(SBC_PART) $::part
    set ::env(SBC_CLOCK) $period
    set movers [file join $::sbc_root movers.tcl]
    # vitis-run from 2025.1, vitis_hls before
    if {[package vcompare $::sbc_release 2025.1] >= 0} {
        set cmd [list vitis-run --mode hls --tcl $movers]
    } else {
        set cmd [list vitis_hls -f $movers]
    }
    set log [file join $work $top.log]
    set here [pwd]
    cd $work
    set code [catch {exec {*}$cmd >& $log} msg]
    cd $here
    set errors [regexp -all -line {^ERROR:.*$} [file_text $log]]
    if {$code || $errors} {
        error "Vitis HLS exported no $top ($errors ERROR lines, see $log)"
    }
    set ip [file join $work $top sol1 impl ip]
    if {![file exists [file join $ip component.xml]]} {
        error "Vitis HLS left no IP in $ip"
    }
    return $ip
}

# The VLNV of the newest version of the IP integrator's IP named name
proc newest_vlnv {name} {
    set defs [get_ipdefs -all -quiet \
        -filter {DESIGN_TOOL_CONTEXTS =~ *IPI* && UPGRADE_VERSIONS == ""} "xilinx.com:ip:$name:*"]
    if {[llength $defs] != 1} {
        error "sbc: the IP integrator's catalog offers [llength $defs] newest $name"
    }
    return [get_property VLNV $defs]
}

# The one interface pin of cell matching filter
proc intf_of {cell filter} {
    set pins [get_bd_intf_pins -of_objects $cell -filter $filter]
    if {[llength $pins] != 1} {
        error "sbc: $cell has [llength $pins] interfaces matching $filter"
    }
    return $pins
}

# The kernels' control windows in the processor's data space and their memory
# mappings through HP0; returns the addresses' facts
proc check_addresses {ps kernels} {
    set facts {}
    set windows {}
    foreach seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces $ps/Data]] {
        set slave [get_bd_addr_segs -of_objects $seg]
        set kernel [lindex [split [string trimleft $slave /] /] 0]
        set offset [get_property OFFSET $seg]
        set range [get_property RANGE $seg]
        dict set windows $kernel [list $offset $range]
        dict set facts control $kernel [jo segment [js $seg] slave [js $slave] \
            offset [js $offset] range [jn $range]]
    }
    set spans {}
    foreach k $kernels {
        set name [get_property NAME $k]
        if {![dict exists $windows $name]} {
            fail "$name's control is not mapped in [get_property NAME $ps]/Data"
            continue
        }
        lassign [dict get $windows $name] offset range
        # inside the control interface's first aperture
        lassign [ps_name aperture] first last
        if {$offset < $first || $offset + $range > $last || $range < 4096} {
            fail "$name's control window $offset+$range is not inside $first to $last or below 4 KiB"
        }
        foreach s $spans {
            lassign $s o r
            if {$offset < $o + $r && $o < $offset + $range} {
                fail "$name's control window $offset+$range overlaps another at $o+$r"
            }
        }
        lappend spans [list $offset $range]
    }
    # every DDR segment HP0 offers, mapped whole and where it is in each kernel's memory
    # manager's space. Of a segment the processor offers Vivado states the range alone (its
    # OFFSET is empty), so the first address is taken from the processor's row
    set ddr {}
    set offered {}
    foreach seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces -of_objects $ps]] {
        if {![string match [ps_name segments] $seg]} { continue }
        lappend ddr $seg
        # by name: the list's elements are text
        set range [prop [get_bd_addr_segs $seg] RANGE]
        set name [lindex [split $seg /] end]
        if {![dict exists [ps_name starts] $name]} {
            fail "HP0 offers $seg, whose first address the processor's row does not state"
        } elseif {![string is wideinteger -strict $range] || $range <= 0} {
            fail "HP0 offers $seg with a range of '$range'"
        } else {
            dict set offered $seg [list [dict get [ps_name starts] $name] $range]
        }
    }
    if {[llength $ddr] == 0} {
        fail "HP0 offers no DDR segment"
    }
    # where the processor states the memory's first and last address, they hold all of it
    if {[ps_name low] ne ""} {
        set next [prop $ps [lindex [ps_name low] 0]]
        set last [prop $ps [ps_name high]]
        foreach window [lsort -integer -index 0 [dict values $offered]] {
            lassign $window offset range
            if {$offset <= $next && $offset + $range > $next} { set next [expr {$offset + $range}] }
        }
        if {$next <= $last} {
            fail "HP0's DDR segments leave out the memory from [format 0x%X $next] to $last"
        }
    }
    foreach k $kernels {
        set name [get_property NAME $k]
        set m [intf_of $k {VLNV =~ *aximm* && MODE == Master}]
        set width [prop $m CONFIG.ADDR_WIDTH]
        if {![string is integer -strict $width] || $width < [ps_name address_bits]} {
            fail "$m's address is '$width' bits, HP0's is [ps_name address_bits]"
        }
        set mapped {}
        set space [get_bd_addr_spaces -of_objects $m]
        set windows {}
        foreach seg [get_bd_addr_segs -of_objects $space] {
            set slave [get_bd_addr_segs -of_objects $seg]
            set offset [get_property OFFSET $seg]
            set range [get_property RANGE $seg]
            dict set windows $slave [list $offset $range]
            dict set mapped $slave [jo segment [js $seg] offset [js $offset] range [jn $range]]
        }
        foreach seg $ddr {
            if {![dict exists $windows $seg]} {
                fail "$name's memory manager does not map $seg"
                continue
            }
            # one whose window is not known has failed above
            if {![dict exists $offered $seg]} { continue }
            lassign [dict get $windows $seg] offset range
            lassign [dict get $offered $seg] want_offset want_range
            if {![same_value $offset $want_offset] || ![same_value $range $want_range]} {
                fail "$name's memory manager maps $seg at $offset+$range, HP0 has it at\
                    $want_offset+$want_range"
            }
        }
        dict set facts memory $name [jo address_width [jn $width] space [js $space] \
            mapped [jo $mapped]]
    }
    set out {}
    foreach key {control memory} {
        if {[dict exists $facts $key]} {
            set obj {}
            dict for {k v} [dict get $facts $key] { lappend obj $k $v }
            lappend out $key [jo $obj]
        }
    }
    lappend out hp0_ddr [ja [lmap s $ddr {js $s}]]
    return [jo $out]
}

# The routed design: each kernel's ap_clk timed at one clock, the same for both, at
# the delivered rate to the picosecond; finite, non-negative worst setup and hold
# slack; and the timing summary's verdict, which takes in pulse width too, that every
# constraint is met. Returns the timing facts.
proc check_routed {dir delivered_hz bit} {
    set pins [get_pins -hierarchical -filter {NAME =~ */m2s/ap_clk || NAME =~ */s2m/ap_clk}]
    set clocks {}
    if {[llength $pins] != 2} {
        fail "the kernels have [llength $pins] ap_clk pins, not two"
    }
    foreach pin $pins {
        set c [get_clocks -quiet -of_objects $pin]
        if {[llength $c] != 1} {
            fail "$pin is timed at [llength $c] clocks"
        }
        lappend clocks {*}$c
    }
    set clocks [lsort -unique $clocks]
    set period {}
    if {[llength $clocks] != 1} {
        fail "the kernels' ap_clk pins are timed at [llength $clocks] clocks: $clocks"
    } else {
        # by name: the list's elements are text
        set period [get_property PERIOD [get_clocks $clocks]]
        set want_ps [expr {round(1e12 / $delivered_hz)}]
        if {![regexp {^[0-9]+(\.[0-9]+)?$} $period] || round($period * 1000) != $want_ps} {
            fail "the kernels are timed at a period of '$period' ns, delivered_hz $delivered_hz\
                gives $want_ps ps"
        }
    }
    set slack {}
    foreach kind {setup hold} {
        set path [get_timing_paths -quiet -$kind -max_paths 1 -nworst 1]
        set s [expr {$path eq "" ? "" : [get_property SLACK $path]}]
        # a decimal: no infinity, NaN or empty slack passes
        if {![regexp {^-?[0-9]+(\.[0-9]+)?$} $s] || $s < 0} {
            fail "worst $kind slack is '$s'"
        }
        dict set slack $kind $s
    }
    set summary [report_timing_summary -return_string]
    set f [open [file join $dir timing_summary.rpt] w]
    puts $f $summary
    close $f
    set met [string match "*All user specified timing constraints are met.*" $summary]
    if {!$met} {
        fail "the timing summary does not say every constraint is met (setup, hold and pulse width)"
    }
    # the design's worst pulse width slack, from the summary's table where it has one
    set wpws {}
    set lines [split $summary \n]
    set at [lsearch -regexp $lines {WPWS\(ns\)}]
    if {$at >= 0} {
        foreach line [lrange $lines [expr {$at + 1}] end] {
            if {[llength $line] == 12 && [string is double -strict [lindex $line 8]]} {
                set wpws [lindex $line 8]
                break
            }
        }
        if {$wpws ne "" && $wpws < 0} {
            fail "worst pulse width slack is '$wpws'"
        }
    }
    set util {}
    foreach line [split [report_utilization -return_string] \n] {
        if {[regexp {^\|\s*(CLB LUTs|CLB Registers|Slice LUTs|Slice Registers|Block RAM Tile|URAM|DSPs)\*?\s*\|\s*([0-9.]+)\s*\|} \
                $line -> name used]} {
            if {![dict exists $util $name]} { dict set util $name $used }
        }
    }
    report_utilization -file [file join $dir utilization.rpt]
    return [jo clock [js $clocks] period_ns [jn $period] delivered_hz [jn $delivered_hz] \
        setup_slack_ns [jn [dict get $slack setup]] hold_slack_ns [jn [dict get $slack hold]] \
        pulse_width_slack_ns [jn $wpws] constraints_met [jb $met] \
        bitstream [js $bit] bitstream_sha256 [js [sha256 $bit]] \
        utilisation [jstrings $util]]
}

#----------------------------------------------------------------------------
# bd: the shell alone at each rate, then the inexact and enable designs

if {$sbc_mode eq "bd"} {
    set delivered {}
    foreach rate $rates {
        design $rate {
            set shell [make_shell $dir $::rate]
            validate_bd_design
            set ::facts [check_made $shell $::rate]
            lappend ::delivered [dict get $shell delivered_hz]
        }
    }
    if {[llength [lsort -unique $delivered]] != [llength $rates]} {
        fail "the rates $rates delivered $delivered, not one each"
        lappend sbc_failed [list rates "delivered $delivered"]
    }

    if {[dict exists $::sbc::spec::inexacts $sbc_board]} {
        design inexact {
            set rate [dict get $::sbc::spec::inexacts $::sbc_board]
            set shell [make_shell $dir $rate]
            validate_bd_design
            set ::facts [check_made $shell $rate 1]
        }
    }

    if {[dict exists $::sbc::spec::enables $sbc_board]} {
        lassign [dict get $::sbc::spec::enables $sbc_board] use width
        design enable {
            set rate [lindex $::rates 0]
            set shell [make_shell $dir $rate]
            validate_bd_design
            set ::facts [check_made $shell $rate]
            set ps [get_bd_cells [dict get $shell processor]]
            set wp [width_param $::use]
            set before [read_settings $ps $wp]
            lassign [switch_on $ps $::use $::width] intf clk
            connect_bd_net [get_bd_pins [dict get $shell clock]] $clk
            # the interface leaves the design on a port clocked by the kernel clock
            set ports [get_bd_intf_ports -quiet]
            make_bd_intf_pins_external $intf
            set port {}
            foreach p [get_bd_intf_ports] {
                if {$p ni $ports} { lappend port $p }
            }
            if {[llength $port] != 1} {
                error "sbc: making $intf external gave [llength $port] interface ports"
            }
            # by name: a comparison leaves the list's elements as text
            set port [get_bd_intf_ports $port]
            set port_clk [create_bd_port -dir O -type clk [get_property NAME $port]_aclk]
            set_property CONFIG.ASSOCIATED_BUSIF [get_property NAME $port] $port_clk
            connect_bd_net [get_bd_pins [dict get $shell clock]] $port_clk
            assign_bd_address
            validate_bd_design
            set expected [dict create [ps_name use]$::use 1]
            if {$wp ne ""} { dict set expected $wp $::width }
            set after [read_settings $ps $wp]
            check_attached $before $after $expected
            # the interface and its port on the kernel clock, at the delivered rate
            set kernel_net [get_bd_nets -of_objects [get_bd_pins [dict get $shell clock]]]
            if {[get_bd_nets -of_objects $clk] ne $kernel_net} {
                fail "$clk is not on the kernel clock's net $kernel_net"
            }
            set port_hz [prop $port CONFIG.FREQ_HZ]
            if {$port_hz ne [dict get $shell delivered_hz]} {
                fail "$port is at '$port_hz' Hz, delivered_hz [dict get $shell delivered_hz]"
            }
            dict set ::facts settings [jo shell [dict get $::facts settings] \
                attached [jstrings $after]]
            dict set ::facts enabled [jo use [js $::use] width [jn $::width] \
                preset_use [js [preset_value [ps_name use]$::use]] \
                interface [js $intf] clock [js $clk] port [js $port] port_freq_hz [jn $port_hz]]
            dict set ::facts pins_attached [pin_inventory $ps]
            dict set ::facts attached [regenerate_attached]
        }
    }
}

#----------------------------------------------------------------------------
# impl: the loop-back through the library's DMA kernels, to a bitstream

if {$sbc_mode eq "impl"} {
    design impl {
        set rate [lindex $::rates 0]
        set period [format %.3f [expr {1000.0 / $rate}]]
        set ips {}
        foreach top {mem2stream_top stream2mem_top} {
            lappend ips [export_mover $dir $top $period]
        }
        set shell [make_shell $dir $rate]
        validate_bd_design
        set ::facts [check_made $shell $rate]
        set ps [get_bd_cells [dict get $shell processor]]
        set clock [get_bd_pins [dict get $shell clock]]
        set reset [get_bd_pins [dict get $shell reset]]
        lassign [ps_name memory] memory_use memory_bits
        lassign [ps_name control] control_use control_bits
        set attached_settings {}
        set extra {}
        foreach {use bits} [list $memory_use $memory_bits $control_use $control_bits] {
            dict set attached_settings [ps_name use]$use 1
            if {[width_param $use] ne ""} {
                dict set attached_settings [width_param $use] $bits
                lappend extra [width_param $use]
            }
        }
        set before [read_settings $ps $extra]

        # the memory managers' interface, and the one control is reached through
        lassign [switch_on $ps $memory_use $memory_bits] mem mem_clk
        lassign [switch_on $ps $control_use $control_bits] ctl ctl_clk
        set_property ip_repo_paths $ips [current_project]
        update_ip_catalog
        set m2s [create_bd_cell -type ip -vlnv [get_property VLNV \
            [get_ipdefs -all xilinx.com:hls:mem2stream_top:*]] m2s]
        set s2m [create_bd_cell -type ip -vlnv [get_property VLNV \
            [get_ipdefs -all xilinx.com:hls:stream2mem_top:*]] s2m]
        set sc_mem [create_bd_cell -type ip -vlnv [newest_vlnv smartconnect] sc_mem]
        set sc_ctl [create_bd_cell -type ip -vlnv [newest_vlnv smartconnect] sc_ctl]
        set_property -dict {CONFIG.NUM_SI 2 CONFIG.NUM_MI 1} $sc_mem
        set_property -dict {CONFIG.NUM_SI 1 CONFIG.NUM_MI 2} $sc_ctl
        connect_bd_intf_net [intf_of $m2s {VLNV =~ *axis* && MODE == Master}] \
            [intf_of $s2m {VLNV =~ *axis* && MODE == Slave}]
        connect_bd_intf_net [intf_of $m2s {VLNV =~ *aximm* && MODE == Master}] \
            [get_bd_intf_pins $sc_mem/S00_AXI]
        connect_bd_intf_net [intf_of $s2m {VLNV =~ *aximm* && MODE == Master}] \
            [get_bd_intf_pins $sc_mem/S01_AXI]
        connect_bd_intf_net [get_bd_intf_pins $sc_mem/M00_AXI] $mem
        connect_bd_intf_net $ctl [get_bd_intf_pins $sc_ctl/S00_AXI]
        connect_bd_intf_net [get_bd_intf_pins $sc_ctl/M00_AXI] \
            [intf_of $m2s {VLNV =~ *aximm* && MODE == Slave}]
        connect_bd_intf_net [get_bd_intf_pins $sc_ctl/M01_AXI] \
            [intf_of $s2m {VLNV =~ *aximm* && MODE == Slave}]
        connect_bd_net $clock $mem_clk $ctl_clk [get_bd_pins $m2s/ap_clk] \
            [get_bd_pins $s2m/ap_clk] [get_bd_pins $sc_mem/aclk] [get_bd_pins $sc_ctl/aclk]
        connect_bd_net $reset [get_bd_pins $m2s/ap_rst_n] [get_bd_pins $s2m/ap_rst_n] \
            [get_bd_pins $sc_mem/aresetn] [get_bd_pins $sc_ctl/aresetn]
        assign_bd_address
        validate_bd_design

        set after [read_settings $ps $extra]
        check_attached $before $after $attached_settings
        dict set ::facts settings [jo shell [dict get $::facts settings] \
            attached [jstrings $after]]
        # every clock and reset input of the loop-back on the kernel clock's and reset's nets
        set clock_net [check_on_net $clock [list $mem_clk $ctl_clk m2s/ap_clk s2m/ap_clk \
            sc_mem/aclk sc_ctl/aclk] "kernel clock"]
        set reset_net [check_on_net $reset {m2s/ap_rst_n s2m/ap_rst_n sc_mem/aresetn \
            sc_ctl/aresetn} "kernel reset"]
        dict set ::facts pins_attached [pin_inventory $ps]
        dict set ::facts attached [jo clock_net [js $clock_net] reset_net [js $reset_net] \
            preset_use [jo $memory_use [js [preset_value [ps_name use]$memory_use]] \
                $control_use [js [preset_value [ps_name use]$control_use]]] \
            regenerated [regenerate_attached]]
        dict set ::facts ip [jo zynq_ps [js [get_property VLNV $ps]] \
            rst_kernel [js [get_property VLNV [get_bd_cells rst_kernel]]] \
            sc_mem [js [get_property VLNV $sc_mem]] sc_ctl [js [get_property VLNV $sc_ctl]] \
            m2s [js [get_property VLNV $m2s]] s2m [js [get_property VLNV $s2m]]]
        dict set ::facts addresses [check_addresses $ps [list $m2s $s2m]]

        # The bitstream, and the routed design's clock and timing
        make_wrapper -files [get_files shell.bd] -top -import
        set_property top shell_wrapper [current_fileset]
        set jobs 4
        if {[info exists ::env(SBC_JOBS)]} { set jobs $::env(SBC_JOBS) }
        launch_runs impl_1 -to_step write_bitstream -jobs $jobs
        wait_on_run impl_1
        set run [get_runs impl_1]
        set bit [file join [get_property DIRECTORY $run] shell_wrapper.bit]
        if {[get_property PROGRESS $run] ne "100%" || ![file exists $bit]} {
            error "impl_1 ended at [get_property PROGRESS $run] ([get_property STATUS $run]),\
                bitstream [expr {[file exists $bit] ? "written" : "missing"}]"
        }
        open_run impl_1
        dict set ::facts timing [check_routed $dir [dict get $shell delivered_hz] $bit]
    }
}

puts "SBC $sbc_test: [expr {[llength $sbc_failed] ? "FAIL ([llength $sbc_failed] errors)" : "PASS"}]"
