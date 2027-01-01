#!/bin/bash
#############################################################################
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @brief	Parallel test runner for ABC-defined build targets.
# @author	Thomas B. Preußer <thomas.preusser@amd.com>
#############################################################################
# shellcheck disable=SC1091,SC2034
shopt -s nullglob globstar

#----------------------------------------------------------------------------
# Run Configuration: set defaults unless passed in from environment

# If asserted, logs are kept beside the projects in build/rtl/.
((${KEEP_LOG:=0}))
# Limit the number of parallel worker processes for simulation.
((${MAX_WORKERS:=6}))

# Choose between simulating testbench or synthesis validation, listing the
# project's files, or checking a top's interface
mode=sim
case "$1" in
sim|postsim|synth|impl|time|files|interface)
	mode="$1";
	shift
	;;
esac

#----------------------------------------------------------------------------
# Setup Execution Context

# Change into script location
if ! cd "$(dirname -- "${BASH_SOURCE[0]}")"; then
	echo 1>&2 "Cannot change into test directory."
	exit 2
fi

# Check for Vivado in PATH
if ! which vivado >/dev/null; then
	echo >&2 "Vivado not found in PATH."
	exit  1
fi

# Load shared facilities
source ../scripts/run_tests.sh

# Vivado runs in the build tree, so its by-products stay out of the sources
src=$(pwd)
bld=../build/rtl

# The Python of `generate` steps: the caller's, not Vivado's bundled one
ABC_PYTHON="${ABC_PYTHON:-$(command -v python3)}"
export  ABC_PYTHON

# Test Execution Recipe invoking Vivado
function run_test {
	local  log=(-nolog)
	if [ "$KEEP_LOG" -gt 0 ]; then log=(-log "${1}_$mode.log"); fi
	mkdir -p "$bld/$(dirname "$1")"

	if [ "$mode" = interface ]; then
		# Each tool runs in a process of its own, its transcript in the check's work
		# directory <group>/<top>.interface, the whole report in its interface.log.
		# The check's exit status is the test's (1 where a side is contradicted, a
		# file is refused or a tool did not start; an incomplete side is listed, not
		# failing), never a count of lines; its Error and Incomplete lines, anything
		# it did not print as a side or a note, and its summary reach this output
		(cd "$bld" && "$ABC_PYTHON" "$src/abc_interface.py" check "$1" "$1.interface") 2>&1 \
			| awk '!/^abc: interface / || /^abc: interface [^ ]+: (parts? |the check did not complete)/'
		exit "${PIPESTATUS[0]}"
	fi

	# Use "^Error: " and "^Fatal: " lines to determine the error count if Vivado
	# exits successfully
	(cd "$bld" && vivado "${log[@]}" -nojournal -mode batch -source "$src/abc.tcl" -tclargs "$1:$mode") 2>&1 \
		| exit "$(grep -icE '^(Error|Fatal): ')"
	exit $((PIPESTATUS[0] + PIPESTATUS[1]))
}

# Whether an .abc file is a test target of the mode: discovery skips modules that
# only provide sources for others (named explicitly, they still report the gap);
# every module has files, and a canonical top a .interface file beside its .abc
function accept_spec {
	case "$mode" in
	files)  true ;;
	interface)  [ -f "${1%.abc}.interface" ] ;;
	sim)  grep -qE '^[[:space:]]*setup_tb[[:space:]]' "$1" ;;
	postsim)  grep -qE '^[[:space:]]*setup_(netlist_)?tb[[:space:]]' "$1" && grep -qE '^[[:space:]]*setup_top[[:space:]]' "$1" ;;
	*)  grep -qE '^[[:space:]]*setup_top[[:space:]]' "$1" ;;
	esac
}

# Named configurations of an .abc file (an interface is checked at its .cases file's cases)
function list_configs {
	if [ "$mode" = interface ]; then return; fi
	sed -nE 's/^[[:space:]]*config[[:space:]]+([^[:space:]]+).*/\1/p' "$1"
}

# Discover and execute tests in this script's location
run_tests_by_extension abc "$@"
