#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""How long dotprod must be held in reset, the ``-rule`` of the ``reset_edges`` line of
``dotprod.interface``: it depends on the core dotp_axi.sv selects at the binding.

- The lane-sliced core (dotp.sv) asks for ``dotp_pkg::dotp_depth(SIMD)`` of its enabled
  edges under reset: its compressor trees have no reset and are flushed. Pumped, the
  core runs on ap_clk2x, two edges to one of ap_clk, on half the SIMD, always enabled.
  Tiled (TH above 1), it may find its enable low at the first edge, which clears the
  stall that held it.
- The fabric dot products (compress_dotp) and the INT8 core of DSP58 (dotp_8sx9_dsp58)
  mask what their reset does not clear: one edge.
"""

from collections.abc import Mapping
from typing import Any

#: the parameters the core and its depth depend on that the top gives a default, with it
DEFAULTS = {
    "VERSION": 1,
    "DEPTHWISE": 0,
    "LANES": 1,
    "TH": 1,
    "NARROW_WEIGHTS": 0,
    "SIGNED_ACTIVATIONS": 0,
    "PUMPED_COMPUTE": 0,
    "FABRIC": 0,
}


def lane_count(
    version: int, x_width: int, x_signed: bool, x_narrow: bool, y_width: int, y_signed: bool
) -> int:
    """The results the lane-sliced core packs into one DSP slice, as `lane_count()` of
    dotp_pkg.sv."""
    a_width = 25 + 2 * (version > 1)
    guard = int(not x_narrow) if x_signed else 1
    lane = x_width + y_width - int(x_signed or y_signed)
    return 1 if a_width < x_width + guard else 1 + (a_width - guard - x_width) // lane


def dotp_depth(simd: int) -> int:
    """The latency of the lane-sliced core, as `dotp_depth()` of dotp_pkg.sv."""
    return 4 + (simd - 1).bit_length() + (simd == 1) + 1


def core(binding: Mapping[str, Any]) -> tuple[str, int]:
    """The core dotp_axi.sv selects at a binding, `fabric`, `int8` or `lanes`, and the
    SIMD it has: half the binding's, rounded up, where pumped."""
    p = {**DEFAULTS, **binding}
    pumped = p["PUMPED_COMPUTE"]
    simd = (p["SIMD"] + pumped) // (1 + pumped)
    if p["FABRIC"]:
        return "fabric", simd
    act, weight = p["ACTIVATION_WIDTH"], p["WEIGHT_WIDTH"]
    signed = bool(p["SIGNED_ACTIVATIONS"])
    if p["VERSION"] != 3 or weight > 8 or act + (not signed) > 9:
        return "lanes", simd
    if p["DEPTHWISE"]:
        lanes = lane_count(3, act, signed, False, weight, True)
        slices = (p["LANES"] + lanes - 1) // lanes * simd
        fits = p["LANES"] * ((simd + 2) // 3) <= slices
    else:
        fits = lane_count(3, weight, True, bool(p["NARROW_WEIGHTS"]), act, signed) <= 3
    return ("int8" if fits else "lanes"), simd


def reset_edges(binding: Mapping[str, Any]) -> tuple[int, str, str]:
    """The rising edges of ap_clk in a row that must see ap_rst_n low at a binding, how
    the number is known and why, as `abc_reader.reset_edges()` gives them."""
    selected, simd = core(binding)
    if selected == "fabric":
        why = "arith/compress_dotp_core.sv: reset enters its trees as a zero last and restarts"
        return 1, "read", why + " the accumulator behind every stale beat"
    if selected == "int8":
        why = "linalg/dotp_8sx9_dsp58.sv: the flags that mask its unreset delays are reset"
        return 1, "read", why
    edges = depth = dotp_depth(simd)
    why = f"linalg/dotp.sv: dotp_depth({simd}) = {depth} enabled edges flush its trees"
    if binding.get("PUMPED_COMPUTE", 0):
        edges = (depth + 1) // 2
        why += ", two of ap_clk2x to one of ap_clk"
    if binding.get("TH", 1) > 1:
        edges += 1
        why += ", the first of a tiled layer's perhaps not enabled"
    return edges, "library", why
