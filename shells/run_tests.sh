#!/bin/bash
#############################################################################
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @brief	Parallel test runner for the shells' validation (.sbc files).
# @author	Thomas Keller <github@tafk.dev>
#############################################################################
# shellcheck disable=SC1091,SC2034
shopt -s nullglob globstar

# If asserted, logs are kept beside the results in build/shells/.
((${KEEP_LOG:=0}))
# Limit the number of parallel worker processes.
((${MAX_WORKERS:=4}))

# bd: validated block designs on every listed board; impl: bitstreams on the
# boards marked -impl
mode=bd
case "$1" in
bd|impl)
	mode="$1"
	shift
	;;
esac

# Change into script location
if ! cd "$(dirname -- "${BASH_SOURCE[0]}")"; then
	echo 1>&2 "Cannot change into test directory."
	exit 2
fi

# Check for Vivado in PATH
if ! which vivado >/dev/null; then
	echo >&2 "Vivado not found in PATH."
	exit 1
fi

# Load shared facilities
source ../scripts/run_tests.sh

# Vivado runs in the build tree; results are kept by release, mode and test
src=$(pwd)
release=$(vivado -version | sed -nE 's/^[Vv]ivado v([0-9]+\.[0-9]+).*/\1/p' | head -n 1)
if [ -z "$release" ]; then
	echo >&2 "Cannot read the Vivado release."
	exit 1
fi
bld=$(realpath -m ../build/shells/"$release"/"$mode")
export  BOARD_REPO_PATHS

# The boards of an .sbc file: every one in bd mode, those marked -impl in impl mode
function list_configs {
	if [ "$mode" = impl ]; then
		sed -nE '/[[:space:]]-impl([[:space:]]|$)/s/^[[:space:]]*board[[:space:]]+([^[:space:]]+).*/\1/p' "$1"
	else
		sed -nE 's/^[[:space:]]*board[[:space:]]+([^[:space:]]+).*/\1/p' "$1"
	fi
}

# Test Execution Recipe invoking Vivado on <spec>@<board>, in a directory of its
# own. A test holds a lock on its directory while Vivado runs, so that a second run of
# the same test, from another invocation, is refused rather than deleting the first's
# project. Every "Warning:" line is printed with the test's name and, for a failed
# test, every "Error:" and "Fatal:" line; the test fails on any such line or on a
# non-zero exit of Vivado.
function run_test {
	local  dir="$bld/$1" log=(-nolog) lock out code errors
	if [ "$KEEP_LOG" -gt 0 ]; then log=(-log "$dir/vivado.log"); fi
	mkdir -p "$dir"
	exec {lock}>>"$dir/.lock"
	if ! flock -n "$lock"; then
		echo "  $1: Error: another run holds $dir"
		exit 1
	fi
	out=$(mktemp "$dir/.output.XXXXXX")
	(cd "$dir" && vivado "${log[@]}" -nojournal -mode batch -source "$src/sbc.tcl" \
		-tclargs "$src/${1%%@*}.sbc" "${1#*@}" "$mode" "$release") {lock}>&- >"$out" 2>&1
	code=$?
	errors=$(grep -icE '^(Error|Fatal): ' "$out")
	grep -E '^Warning: ' "$out" | sed "s|^|  $1: |"
	if [ "$code" -ne 0 ] || [ "$errors" -gt 0 ]; then
		grep -iE '^(Error|Fatal): ' "$out" | sed "s|^|  $1: |"
		echo "  $1: $errors Error or Fatal lines, Vivado exit $code"
		rm -f "$out"
		exit 1
	fi
	rm -f "$out"
	exit 0
}

# A spec's canonical name: its path relative to this directory, without .sbc; one
# outside this directory has none
function canonical_spec {
	local  rel
	rel=$(realpath -m -s --relative-to=. -- "$1.sbc") || return 1
	case "$rel" in
	../*|/*) return 1 ;;
	esac
	printf '%s\n' "${rel%.sbc}"
}

# The tests: each board of each .sbc file, or those the arguments select, <spec>
# for its boards and <spec>@<board> for one. A test is named by its canonical spec
# and its board, for its selection and its directory alike; a test selected twice,
# under any spelling, or a board not in its file for the mode, is refused before
# any test runs.
declare -a tests=()
declare -A selected=()
function select_test {
	if [ -n "${selected[$1]}" ]; then
		echo >&2 "$1 is selected twice."
		exit 2
	fi
	selected[$1]=1
	tests+=("$1")
}
if [ $# -eq 0 ]; then set -- **/*.sbc; fi
for arg in "$@"; do
	given=${arg%%@*}
	given=${given%.sbc}
	if ! spec=$(canonical_spec "$given") || [ ! -f "$spec.sbc" ]; then
		echo >&2 "There is no $given.sbc."
		exit 2
	fi
	mapfile -t boards < <(list_configs "$spec.sbc")
	if [ "$arg" = "${arg%%@*}" ]; then
		for board in "${boards[@]}"; do select_test "$spec@$board"; done
	elif printf '%s\n' "${boards[@]}" | grep -qxF -- "${arg#*@}"; then
		select_test "$spec@${arg#*@}"
	else
		echo >&2 "${arg#*@} is not a board of $spec.sbc in $mode mode."
		exit 2
	fi
done
run_tests "${tests[@]}"
