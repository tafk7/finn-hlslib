#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""Generator of the schedule caches a dotprod binding names.

Run by a case's ``-generate`` in ``dotprod.facts``: it reads the binding from
ABC_GENERICS, each parameter as ``NAME=<SystemVerilog literal>``, and writes
the caches its CACHE and FABRIC_CACHE name:

- with COMPRESSOR set and a CACHE, the compressor trees' cache
  (``compressor_sched.write_cache``) of the lane-sliced core's reductions, for
  the family beside the DSP slice (``dotp_pkg::fabric_family``): the SIMD
  addends of every width up to the slice's accumulation path, unsigned, and
  the 2-bit signed ones of the high parts;
- with FABRIC set and a FABRIC_CACHE, the fabric dot product's cache
  (``compressor_dotp.write_dotp_cache``) of the one key the binding gives
  compress_dotp in dotp_axi (dense or per channel).

A cache whose generic is missing or empty is not written.
"""

import os
import re
import sys
from pathlib import Path

ARITH = Path(__file__).resolve().parent.parent / "arith"
sys.path.insert(0, str(ARITH))

import compressor_dotp  # noqa: E402
import compressor_sched  # noqa: E402

#: the start of each NAME= in ABC_GENERICS, whose values may hold blanks ('{1, 2})
_NAME = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=")


def generics(text: str) -> dict[str, str]:
    """The binding of ABC_GENERICS: each name and its literal's text."""
    starts = list(_NAME.finditer(text))
    ends = [m.start() for m in starts[1:]] + [len(text)]
    return {m.group(1): text[m.end() : end].strip() for m, end in zip(starts, ends)}


def main() -> None:
    g = generics(os.environ.get("ABC_GENERICS", ""))

    def num(name: str, default: int) -> int:
        return int(g.get(name, default))

    def path(name: str) -> str:
        text = g.get(name, '""')
        if not (len(text) >= 2 and text[0] == text[-1] == '"'):
            raise ValueError(f"dotprod_cache: {name}={text} is no string literal")
        return text[1:-1]

    version, simd, pumped = num("VERSION", 1), num("SIMD", 0), num("PUMPED_COMPUTE", 0)
    dsp_simd = (simd + pumped) // (1 + pumped)
    families = list(compressor_sched.FAMILIES)
    written: list[Path] = []

    cache = path("CACHE")
    if num("COMPRESSOR", 0) and cache:
        family = families[1 if version == 3 else 2 if version == 2 else 0]
        p_width = 58 if version == 3 else 48
        schedules = [
            compressor_sched.schedule_add(family, dsp_simd, w, False) for w in range(1, p_width + 1)
        ]
        schedules.append(compressor_sched.schedule_add(family, dsp_simd, 2, True))
        written += compressor_sched.write_cache(cache, schedules)

    fabric_cache = path("FABRIC_CACHE")
    if num("FABRIC", 0) and fabric_cache:
        bipolar = bool(num("FABRIC_BIPOLAR", 0))
        signed_acts = bool(num("SIGNED_ACTIVATIONS", 0))
        ww, aw = num("WEIGHT_WIDTH", 0), num("ACTIVATION_WIDTH", 0)
        dense = not num("DEPTHWISE", 0)
        key = compressor_dotp.DotpKey(
            families[num("FABRIC_FAMILY", 1)],
            dsp_simd,
            ww if dense else aw,
            aw if dense else ww,
            not bipolar if dense else signed_acts,
            signed_acts if dense else not bipolar,
            num("ACCU_WIDTH", 0),
            num("FABRIC_COMB_DEPTH", 0),
            num("FABRIC_ACC_KIND", 0),
            bool(num("FABRIC_BOOTH", 0)),
            True,
            num("FABRIC_PRELOAD", 0),
            bipolar,
        )
        written += compressor_dotp.write_dotp_cache(
            fabric_cache, [(key, compressor_dotp.schedule_for(key))]
        )

    print("dotprod_cache: wrote " + (" ".join(str(f) for f in written) or "nothing"))


if __name__ == "__main__":
    main()
