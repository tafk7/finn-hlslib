#############################################################################
# Copyright Accemic Technologies GmbH
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @brief	Custom Tcl for RTL dependency management.
# @author	Thomas B. Preußer <thomas.preusser@amd.com>
# @author	Matthias Gehre <matthias.gehre@amd.com>
# @author	Thomas Keller <github@tafk.dev>
#############################################################################

#############################################################################
# Global Commands

# Designated read for SystemVerilog sources
proc read_sv {args} {
	set files [read_verilog -sv {*}$args]
	abc::note_reads $args SystemVerilog
	return $files
}

# Designated read for plain Verilog sources
proc read_v {args} {
	set files [read_verilog {*}$args]
	abc::note_reads $args Verilog
	return $files
}

# VHDL sources are read as VHDL-2019, the library's only VHDL standard
rename read_vhdl _vivado_read_vhdl
proc read_vhdl {args} {
	set files [_vivado_read_vhdl -vhdl2019 $args]
	abc::note_reads $args {VHDL 2019}
	return $files
}

# Designated read for XDC constraints
rename read_xdc _vivado_read_xdc
proc read_xdc {args} {
	if { [lindex $args 0] eq "--" } {
		return [_vivado_read_xdc {*}[lrange $args 1 end]]
	}
	upvar ref ref view view
	if { [info exists view] && $view eq "simulation" } {
		error "abc: read_xdc: a simulation-only module reads no constraints"
	}
	set used "synthesis implementation"
	set reff "-ref $ref"
	set scope {}
	while {[llength $args] > 0} {
		switch -- [lindex $args 0] {
			-top -
			-ref {
				# The scope: the whole design, or a module other than the reading one
				if { $scope ne {} } {
					error "abc: read_xdc: $scope and [lindex $args 0] together"
				}
				set scope [lindex $args 0]
				if { $scope eq "-top" } {
					set args [lreplace $args 0 0]; set reff {}
				} else {
					set module [lindex $args 1]
					if { $module eq {} || [string match -* $module] } {
						error "abc: read_xdc: -ref takes a module"
					}
					set args [lreplace $args 0 1]; set reff [list -ref $module]
				}
			}
			impl  { set args [lreplace $args 0 0]; set used "implementation" }
			synth { set args [lreplace $args 0 0]; set used "synthesis" }
			default {
				set files [get_files [_vivado_read_xdc {*}[concat -unmanaged $reff $args]]]
				set_property USED_IN "$used" $files
				abc::note_reads $args
				if { "implementation" in $used } { lappend ::abc::constraints {*}$files }
				return
			}
		}
	}
}

#############################################################################
# Project Construction Context & Utilities

namespace eval abc {
	namespace export build

	variable  lvl 0	;# Tracking of import level
	variable  anchor [file normalize [file dirname [info script]]]
	variable  root	;# Original root directory of execution
	variable  top	;# Name of top-level import
	variable  mode	;# Target operation mode: gui, sim, synth, impl

	variable  top_setup {}	;# Setup code conditionally registered for top-level

	variable  configs [dict create]	;# Named test configurations: name -> generics
	variable  config {}	;# Selected configuration
	variable  part_decl {}	;# Part declared by the top-level module
	variable  generators {}	;# Queued `generate` steps: {dir command}
	variable  sim_opts [dict create]	;# xvlog/xelab/xsim -> extra options
	variable  require_result 0	;# Testbench must report RESULT PASS
	variable  constraints {}	;# Implementation constraints read by read_xdc
	variable  file_types [dict create]	;# Each HDL source -> the FILE_TYPE its read gives

	# Resolve import arguments, expanding @-prefixed paths against anchor
	proc resolve {args} {
		variable anchor
		set deps {}
		set prefix ""
		foreach dep $args {
			if { $dep == ":" } {
				set prefix [lindex $deps end]
				set deps [lrange $deps 0 end-1]
			} else {
				set pre $prefix
				if { [string first @ $dep] == 0 } {
					set pre $anchor
					set dep [string range $dep 1 end]
				}
				lappend deps [file normalize [file join $pre $dep]]
			}
		}
		return $deps
	}

	# Diagnostic for unresolvable imports
	proc import_resolution_error {resolved detail} {
		variable anchor
		set lines {}
		lappend lines "abc: cannot resolve import: $detail"
		lappend lines "  resolved to: $resolved"
		lappend lines "  @ anchored at: $anchor"
		return [join $lines "\n"]
	}

	# `import` Command for Dependency Traversal. `-option <name>` before the
	# dependencies: they serve only the instances that select the option, which
	# an instantiator names to the reader. A build takes every option.
	proc import {args} {
		if { [lindex $args 0] eq "-option" } {
			set name [lindex $args 1]
			if { [llength $args] < 3 || ![regexp {^[A-Za-z_][A-Za-z0-9_]*$} $name] } {
				error "abc: import -option takes a name, then modules"
			}
			set args [lrange $args 2 end]
			if { [llength [resolve {*}$args]] == 0 } {
				error "abc: import -option $name resolves no module"
			}
			puts "abc: option $name imports $args"
		}
		variable  lvl
		incr lvl

		if { $lvl == 1 } {
			variable  root
			set root [pwd]
			array set ::abc::seen {}
			array set ::abc::caps {}
		}

		foreach dep [resolve {*}$args] {
			# Only process genuinely new dependencies
			if {[llength [array get ::abc::seen $dep]] == 0} {

				# Log as seen
				set ::abc::seen($dep) 1

				# Validate paths
				set dir [file dirname $dep]
				if {![file isdirectory $dir]} {
					error [import_resolution_error $dep "directory does not exist: $dir"]
				}
				set abc_file [file join $dir [file tail [file rootname $dep]].abc]
				if {![file exists $abc_file]} {
					error [import_resolution_error $dep "file does not exist: $abc_file"]
				}

				# Import: the module's name (`ref`), its view and the files it reads
				set save_dir [pwd]
				set ref [file tail [file rootname $dep]]
				set view {}
				set reads {}
				cd $dir
				source [file tail $abc_file]
				cd $save_dir
			}
		}
		incr lvl -1
	}

	# Account for the files a module reads (`reads` in the frame of its import),
	# and keep them out of synthesis and implementation after `view simulation`.
	# Reads outside a module, of generated sources or a `setup_top`, have no frame.
	# An HDL read states the FILE_TYPE it gives each file, which `files` checks.
	proc note_reads {files {type {}}} {
		if { $type ne {} } {
			variable  file_types
			foreach f [concat {*}$files] {
				dict set file_types [file normalize $f] $type
			}
		}
		upvar 2 view view reads reads
		if { ![info exists reads] } { return }
		foreach f [concat {*}$files] {
			set f [file normalize $f]
			lappend reads $f
			if { $view eq "simulation" } {
				set_property USED_IN simulation [get_files $f]
			}
		}
	}

	# Declare the importing module simulation-only: the sources it reads after
	# this directive stay out of synthesis and implementation (USED_IN simulation).
	proc view {name} {
		if { $name ne "simulation" } { error "abc: unknown view $name" }
		upvar view view reads reads
		if { [llength $reads] } { error "abc: view $name follows the module's reads" }
		set view $name
	}

	# Declare a packaged IP of the importing module: the directory holds an
	# IP-XACT component.xml of the given VLNV, which an integrator instantiates
	# from its IP repositories. The project takes the directory as one, and its
	# catalog must then hold the VLNV.
	proc component {dir vlnv} {
		set dir [file normalize $dir]
		set repos [get_property ip_repo_paths [current_project]]
		if { $dir ni $repos } {
			set_property ip_repo_paths [concat $repos [list $dir]] [current_project]
			update_ip_catalog
		}
		if { [llength [get_ipdefs -quiet -all $vlnv]] == 0 } {
			puts "Error: component $vlnv is not in the IP catalog from $dir."
			exit 1
		}
		puts "abc: component $vlnv from $dir"
	}

	# Declare Tcl files of procedures with which an integrator builds the importing
	# module's surroundings (a block design). A build sources none of them; the
	# reader returns them.
	proc procedures {args} {
		if { [llength $args] == 0 } { error "abc: procedures takes files" }
		foreach f $args {
			set f [file normalize $f]
			if { ![file isfile $f] } {
				puts "Error: procedures $f does not exist."
				exit 1
			}
			puts "abc: procedures $f"
		}
	}

	# Declare that sources the importing module has read open data files by name
	# when they are elaborated, and where the tool finds a bare name: beside the
	# source (VHDL file I/O) or among the synthesis sources (listed, Verilog
	# $readmem). A build is unchanged; the files named must be the module's reads.
	proc opens {how args} {
		if { $how ni {beside listed} } { error "abc: opens $how: not beside or listed" }
		upvar reads reads
		foreach f $args {
			set f [file normalize $f]
			if { ![info exists reads] || $f ni $reads } {
				error "abc: opens $f, which the module does not read"
			}
			puts "abc: $f opens data files ($how)"
		}
	}

	# Identify top-level import
	proc is_top {} {
		variable  lvl
		return  [expr $lvl == 1]
	}

	# Management of setup capabilities
	proc add_cap {cap} {
		set ::abc::caps($cap) 1
	}
	proc assert_cap {cap} {
		if { [llength [array get ::abc::caps $cap]] == 0 } {
			puts "Error: $cap not configured for this module."
			exit  1
		}
	}

	# Provide a default recipe for setting up a top-level self-checking testbench
	proc setup_tb {tb {deps {}}} {
		if { [is_top] } {
			variable  top_setup
			set tb_path [file normalize $tb.sv]
			set dep_paths {}
			foreach d $deps { lappend dep_paths [file normalize $d] }
			set top_setup "$top_setup;[format {
				set simset [current_fileset -simset]
				add_files -fileset $simset %1$s %2$s
				set_property top %3$s $simset
				set_property xsim.simulate.runtime all $simset
			} $tb_path $dep_paths $tb]"

			add_cap sim
		}
	}

	# Register a testbench of the synthesized netlist: like setup_tb, but for the
	# postsim mode only (it instantiates the top without parameters)
	proc setup_netlist_tb {tb {deps {}}} {
		if { [is_top] } {
			setup_tb $tb $deps
			unset ::abc::caps(sim)
			add_cap netlist
		}
	}

	# Provide a default recipe for setting up a top-level synthesis validation
	proc setup_top {top} {
		if { [is_top] } {
			variable  top_setup
			set top_path [file normalize $top.sv]
			set top_setup "$top_setup;[format {
				if { [llength [get_files -quiet %1$s]] == 0 } { read_sv %1$s }
				set_property top %2$s [current_fileset]
			} $top_path $top]"

			add_cap synth
		}
	}

	# Declare a named test configuration of the top-level module:
	#   config <name> <tb generics> ?-top <top generics>? ?-part <part>?
	# Generics are `NAME=value` items: those of the testbench, and those of the
	# synthesis top for the synth, impl, time and postsim modes. `@gen@` in a value
	# stands for the directory of the generated files. A part given here overrides
	# the module's default part.
	proc config {name generics args} {
		if { [is_top] } {
			variable  configs
			set c [dict create tb $generics top {} part {}]
			foreach {key value} $args {
				switch -- $key {
					-top  { dict set c top $value }
					-part { dict set c part $value }
					default { error "abc: config $name: unknown option $key" }
				}
			}
			dict set configs $name $c
		}
	}

	# Declare the default part of the top-level module (overridden by a target's part).
	proc part {name} {
		if { [is_top] } {
			variable  part_decl
			set part_decl $name
		}
	}

	# Queue a generator command of the top-level module (those of imported modules
	# serve their own tests), run after all imports in the directory of the
	# generated files. In the command, `@src@` stands for the declaring module's
	# directory, `@gen@` for that of the generated files and `@python@` for the
	# caller's Python (ABC_PYTHON, else python3), run without Vivado's own Python
	# environment; ABC_GENERICS holds the selected configuration's generics. The
	# sources it writes join the project, *.sv as SystemVerilog and *.vhdl as
	# VHDL-2019; other files, such as data, reach the design through `@gen@` in the
	# generics.
	proc generate {args} {
		if { [is_top] } {
			variable  generators
			lappend generators [list [pwd] $args]
		}
	}

	# Extra options for one simulator step of the top-level module: xvlog, xelab or xsim.
	proc sim_option {tool args} {
		if { [is_top] } {
			if { [lsearch {xvlog xelab xsim} $tool] < 0 } {
				error "abc: sim_option for unknown tool $tool"
			}
			variable  sim_opts
			dict lappend sim_opts $tool {*}$args
		}
	}

	# Require the testbench of the top-level module to print a line `RESULT PASS`.
	proc require_result {} {
		if { [is_top] } {
			variable  require_result
			set require_result 1
		}
	}

	# Run the queued generators and add their HDL outputs to the project.
	proc run_generators {gendir generics} {
		variable  generators
		if { [llength $generators] == 0 } { return }
		file mkdir $gendir
		set save_dir [pwd]
		cd $gendir
		set ::env(ABC_GENERICS) $generics
		set python [expr {[info exists ::env(ABC_PYTHON)] ? $::env(ABC_PYTHON) : "python3"}]
		# Vivado points PYTHONHOME and PYTHONPATH at its bundled interpreter
		foreach v {PYTHON PYTHONHOME PYTHONPATH} {
			if { [info exists ::env($v)] } { unset ::env($v) }
		}
		foreach g $generators {
			lassign $g src cmd
			set cmd [string map [list @src@ $src @gen@ $gendir @python@ $python] $cmd]
			if { [catch {exec {*}$cmd 2>@1} out] } {
				puts $out
				puts "Error: generator failed: $cmd"
				exit 1
			}
			puts $out
		}
		cd $save_dir
		set sv [lsort [glob -nocomplain -directory $gendir *.sv]]
		set vhdl [lsort [glob -nocomplain -directory $gendir *.vhdl]]
		if { [llength $sv] } { read_sv $sv }
		if { [llength $vhdl] } { read_vhdl $vhdl }
	}

	# Build the specified target: <top-level module>{@<config>}{:<mode>}{:<part>}
	proc build {target} {
		variable  top
		variable  mode
		variable  part

		# Parse Target Descriptor
		set desc [split $target :]
		lassign [split [lindex $desc 0] @] target_path config_name
		set top  [file tail $target_path]
		set mode [lindex $desc 1]
		set part xcvc1902-vsva2197-2MP-e-S
		set part_given [expr {[llength $desc] == 3}]
		if { $part_given } {
			set part [lindex $desc 2]
		}

		# Setup Project in the repository's build/rtl/, replicating the source
		# hierarchy; the target path is relative to rtl/
		variable anchor
		set projname [lindex $desc 0]
		set projdir [file normalize [file join $anchor .. build rtl $projname.vivado]]
		file mkdir [file dirname $projdir]
		create_project -force $top $projdir -part $part
		import @$target_path

		# Select the configuration: its generics, with @gen@ resolved
		variable  configs
		variable  config
		set config $config_name
		set gendir [file join $projdir gen]
		set c [dict create tb {} top {} part {}]
		if { $config ne {} } {
			if { ![dict exists $configs $config] } {
				puts "Error: configuration $config not declared by $target_path."
				exit 1
			}
			set c [dict get $configs $config]
		}
		set generics [string map [list @gen@ $gendir] [dict get $c tb]]
		set top_generics [string map [list @gen@ $gendir] [dict get $c top]]

		# The part: the target's, else the configuration's, else the module's
		variable  part_decl
		if { !$part_given } {
			foreach p [list [dict get $c part] $part_decl] {
				if { $p ne {} } {
					set_property part $p [current_project]
					break
				}
			}
		}
		run_generators $gendir $generics

		# Execute According to Target Mode
		variable  top_setup
		namespace inscope :: $top_setup
		if { $generics ne {} } {
			set_property generic $generics [get_filesets -filter {FILESET_TYPE == SimulationSrcs}]
		}
		if { $top_generics ne {} } {
			set_property generic $top_generics [current_fileset]
		}
		variable  sim_opts
		dict for {tool opts} $sim_opts {
			set prop [dict get {
				xvlog xsim.compile.xvlog.more_options
				xelab xsim.elaborate.xelab.more_options
				xsim  xsim.simulate.xsim.more_options
			} $tool]
			set_property -name $prop -value $opts -objects [current_fileset -simset]
		}
		variable  require_result
		set check [list ::abc_check_result $require_result]
		switch $mode {
			dry {}
			files {
				# each file with Vivado's FILE_TYPE, which must be the one the read
				# that added it gives; a simulation-only file says so
				variable  file_types
				foreach f [get_files -of_objects [current_fileset]] {
					set path [file normalize $f]
					set type [get_property FILE_TYPE $f]
					set sim [expr {"synthesis" in [get_property USED_IN $f] ? {} : {simulation}}]
					puts "ABC_FILE [list $path $type {*}$sim]"
					if { [dict exists $file_types $path] && [dict get $file_types $path] ne $type } {
						puts "Error: $path is read as [dict get $file_types $path], but its FILE_TYPE is $type."
					}
				}
			}
			sim {
				assert_cap sim
				return "launch_simulation; close_sim; $check behav"
			}
			postsim {
				if { [llength [array get ::abc::caps netlist]] == 0 } { assert_cap sim }
				assert_cap synth
				# the netlist of the top alone, as instantiated by the testbench
				set_property -name {STEPS.SYNTH_DESIGN.ARGS.MORE OPTIONS} \
					-value {-mode out_of_context} -objects [get_runs synth_1]
				return "launch_runs synth_1 -jobs 11; wait_on_runs synth_1;\
					launch_simulation -mode post-synthesis -type functional; close_sim;\
					$check synth/func"
			}
			synth -
			impl {
				assert_cap synth
				set action "launch_runs ${mode}_1 -jobs 11; wait_on_runs ${mode}_1"
				if { $mode eq "impl" } {
					variable  constraints
					append action "; [list ::abc_check_constraints $constraints]"
				}
				return $action
			}
			time {
				assert_cap synth
				return {
					# Exploration Parameters
					set tm 1.0 ;    # Known failing timing
					set tt 10.0 ;   # Time to Test
					set ts 100.0 ;  # Known successful timing
					# Assertion: tm <= tt <= ts

					# Run Synthesis
					set pdir [get_property DIRECTORY [current_project]]
					launch_runs synth_1 -jobs 11; wait_on_runs synth_1
					set tmpxdc [file join $pdir tmp.xdc]
					close [open $tmpxdc w]
					set constr_set [current_fileset -constrset]
					add_files -fileset $constr_set $tmpxdc
					set_property target_constrs_file $tmpxdc $constr_set

					set timf [open [file join $pdir "timing.log"] w]
					while {[expr $ts - $tm] > 0.1} {
						close [open $tmpxdc w]
						open_run synth_1
						create_clock -name clk -period $tt [get_port clk]
						save_constraints -force
						close_design

						reset_run impl_1
						puts -nonewline $timf "# Impl for ($tm:) $tt (:$ts) ->"
						flush $timf
						launch_runs impl_1 -jobs 11; wait_on_runs impl_1
						open_run impl_1
						set wns [get_property SLACK [get_timing_paths]]
						close_design

						puts $timf " WNS = $wns"
						flush $timf
						if { $wns < 0 } {
							set tm $tt
						} else {
							set ts $tt
						}
						# Next attempt by splitting the interval [$tm:$ts] on the aggressive side
						# somewhere between 20% and 50% using $tt-$wns as guidance.
						set tt [expr {max((4*$tm+$ts)/5, min($tt-$wns, ($tm+$ts)/2))}]
					}

					puts $timf "Successful timing closure @ $ts"
					close $timf
				}
			}
			gui -
			{} { return  start_gui }
		}
	}

}

#############################################################################
# Result Check

# Scan the simulation log for the testbench's verdict: any `RESULT FAIL` line is an
# error, and so is a missing `RESULT PASS` where the module requires one.
proc abc_check_result {required kind} {
	set log [file join [get_property DIRECTORY [current_project]] \
		[current_project].sim sim_1 $kind xsim simulate.log]
	set text {}
	if { [file exists $log] } {
		set f [open $log]
		set text [read $f]
		close $f
	}
	if { [regexp -line {^RESULT FAIL.*$} $text line] } {
		puts "Error: testbench reported $line"
	} elseif { $required && ![regexp -line {^RESULT PASS} $text] } {
		puts "Error: testbench reported no RESULT PASS"
	}
}

# Check that the implementation run sourced each implementation constraint read
# by read_xdc, for the cells of the module it is scoped to or for the whole
# design: a constraint scoped to a module the design lacks is skipped with no
# more than a critical warning. (A constraint that matches no object reports its
# own error.)
proc abc_check_constraints {constraints} {
	set log [file join [get_property DIRECTORY [get_runs impl_1]] runme.log]
	set text {}
	if { [file exists $log] } {
		set f [open $log]
		set text [read $f]
		close $f
	}
	foreach xdc $constraints {
		set sourced "Sourcing Tcl File \[$xdc\]"
		set n 0
		foreach line [split $text \n] {
			if { [string first $sourced $line] == 0 } {
				puts "abc: constraint $xdc sourced[string range $line [string length $sourced] end]"
				incr n
			}
		}
		if { $n == 0 } {
			puts "Error: implementation sourced the constraint $xdc for no cell."
		}
	}
}

#############################################################################
# Actual Execution

# Check for Target Descriptor Argument
if { $::argc != 1 } {
	puts "Specify one top-level target."
	exit 1
}
set action [abc::build [lindex $::argv 0]]
namespace delete abc
eval $action
return
