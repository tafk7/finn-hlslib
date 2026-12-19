#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""Generator of the schedule caches a dotprod binding names.

Run by a case's ``-generate`` in ``dotprod.facts``: it reads the binding from
ABC_GENERICS, each parameter as ``NAME=<SystemVerilog literal>``, decoded as the
facts reader decodes a literal (``abc_reader.literal``: ``4``, ``32'h4`` and
``1'b1`` alike), and writes the caches its CACHE and FABRIC_CACHE name:

- with COMPRESSOR set and a CACHE, the compressor trees' cache
  (``compressor_sched.write_cache``) of the lane-sliced core's reductions, for
  the family beside the DSP slice (``dotp_pkg::fabric_family``): the SIMD
  addends of every width up to the slice's accumulation path, unsigned, and
  the 2-bit signed ones of the high parts;
- with FABRIC set and a FABRIC_CACHE, the fabric dot product's cache
  (``compressor_dotp.write_dotp_cache``) of the one key the binding gives
  compress_dotp in dotp_axi (dense or per channel).

A cache whose generic is missing or empty is not written. Each index records the
binding it was generated for (``abc_reader.binding_record``), which the facts
checker requires to be the point's own. The compressor trees' record makes their
index strict: add_multi_comp fails on a key it lacks instead of computing the
schedule; compress_dotp fails on a key its index lacks, recorded or not.

A binding whose fabric key compress_dotp does not take (an XNOR popcount of
operands wider than 1 bit), or whose fabric schedule is deeper than its
FABRIC_DEPTH (1 where the binding omits it, as in dotp_axi), which sizes
dotp_axi's output queue, is refused before anything is written: the line
``ABC_GENERATE_REFUSED: <why>`` says why, and the exit status is 1.
"""

import os
import re
import sys
from pathlib import Path
from typing import NoReturn

RTL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RTL / "arith"))
sys.path.insert(0, str(RTL))

import abc_reader  # noqa: E402
import compressor_dotp  # noqa: E402
import compressor_sched  # noqa: E402

#: a NAME= that starts a binding in ABC_GENERICS
_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=")


def generics(text: str) -> dict[str, str]:
    """The binding of ABC_GENERICS: each name and its literal's text. Bindings are
    separated by blanks outside string literals and braces, so a value may hold
    blanks ('{1, 2}) and a string may hold blanks and a NAME= of its own."""
    out: dict[str, str] = {}
    i, n = 0, len(text)
    while True:
        while i < n and text[i].isspace():
            i += 1
        if i == n:
            return out
        name = _NAME.match(text, i)
        if name is None:
            raise ValueError(f"dotprod_cache: ABC_GENERICS: no NAME= at {text[i:]!r}")
        start = i = name.end()
        depth = 0
        while i < n and (depth or not text[i].isspace()):
            if text[i] == '"':
                i += 1
                while i < n and text[i] != '"':
                    i += 2 if text[i] == "\\" else 1
            elif text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        out[name.group(1)] = text[start:i]


def refuse(why: str) -> NoReturn:
    """Refuse the binding before anything is written, as a case's -generate does."""
    print(f"ABC_GENERATE_REFUSED: {why}")
    sys.exit(1)


def main() -> None:
    g = generics(os.environ.get("ABC_GENERICS", ""))

    def value(name: str, default: abc_reader.Value) -> abc_reader.Value:
        return abc_reader.literal(g[name]) if name in g else default

    def num(name: str, default: int) -> int:
        v = value(name, default)
        if not isinstance(v, int):
            raise ValueError(f"dotprod_cache: {name}={g[name]} is no integer")
        return v

    def path(name: str) -> str:
        v = value(name, "")
        if not isinstance(v, str):
            raise ValueError(f"dotprod_cache: {name}={g[name]} is no string literal")
        return v

    record = abc_reader.binding_record(g.items())
    version, simd, pumped = num("VERSION", 1), num("SIMD", 0), num("PUMPED_COMPUTE", 0)
    dsp_simd = (simd + pumped) // (1 + pumped)
    families = list(compressor_sched.FAMILIES)
    written: list[Path] = []

    fabric: tuple[compressor_dotp.DotpKey, compressor_dotp.DotpSchedule] | None = None
    fabric_cache = path("FABRIC_CACHE")
    if num("FABRIC", 0) and fabric_cache:
        bipolar = bool(num("FABRIC_BIPOLAR", 0))
        signed_acts = bool(num("SIGNED_ACTIVATIONS", 0))
        ww, aw = num("WEIGHT_WIDTH", 0), num("ACTIVATION_WIDTH", 0)
        dense = not num("DEPTHWISE", 0)
        try:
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
        except ValueError as e:
            # a key compress_dotp does not take (an XNOR popcount of wider operands)
            refuse(f"dotprod_cache: {e}")
        schedule = compressor_dotp.schedule_for(key)
        depth = num("FABRIC_DEPTH", 1)
        if schedule.pipeline_stages > depth:
            refuse(
                "dotprod_cache: the fabric schedule has"
                f" {schedule.pipeline_stages} pipeline stages, deeper than FABRIC_DEPTH {depth}"
            )
        fabric = (key, schedule)

    cache = path("CACHE")
    if num("COMPRESSOR", 0) and cache:
        family = families[1 if version == 3 else 2 if version == 2 else 0]
        p_width = 58 if version == 3 else 48
        schedules = [
            compressor_sched.schedule_add(family, dsp_simd, w, False) for w in range(1, p_width + 1)
        ]
        schedules.append(compressor_sched.schedule_add(family, dsp_simd, 2, True))
        written += compressor_sched.write_cache(cache, schedules, record)

    if fabric is not None:
        written += compressor_dotp.write_dotp_cache(fabric_cache, [fabric], record)

    print("dotprod_cache: wrote " + (" ".join(str(f) for f in written) or "nothing"))


if __name__ == "__main__":
    main()
