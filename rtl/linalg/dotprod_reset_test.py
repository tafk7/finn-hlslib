#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""Unit checks of ``dotprod_reset``: run ``python3 dotprod_reset_test.py``.

- The lane-sliced core is held for the depth of its stages: four of the DSP slice, the
  reduction of its products and the resolution of its lanes; half as many edges where
  pumped, rounded up, for half the products; one more where tiled.
- The fabric dot products and the INT8 core need one edge, and each is selected where
  dotp_axi.sv selects it, on both sides of each of its conditions.
- The defaults of the parameters a binding may leave out are those of dotprod.sv.
- The interface names the rule, and the reader gives its answers.
"""

import re
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC.parent))
sys.path.insert(0, str(SRC))

import abc_reader  # noqa: E402
import dotprod_reset as dr  # noqa: E402

#: eight products of 4 by 4 bits on a DSP48E2: the lane-sliced core
LANES = {
    "VERSION": 2,
    "PE": 2,
    "SIMD": 8,
    "ACTIVATION_WIDTH": 4,
    "WEIGHT_WIDTH": 4,
    "ACCU_WIDTH": 16,
    "SIGNED_ACTIVATIONS": 1,
}
#: eight of 8 by 8 bits on a DSP58: three lanes fit a slice, so its INT8 core
INT8 = {**LANES, "VERSION": 3, "ACTIVATION_WIDTH": 8, "WEIGHT_WIDTH": 8}


class Depth(unittest.TestCase):
    def test_lane_sliced(self):
        for simd, edges in [
            (1, 6),
            (2, 6),
            (3, 7),
            (4, 7),
            (5, 8),
            (8, 8),
            (9, 9),
            (288, 14),
            (2048, 16),
            (4096, 17),
        ]:
            with self.subTest(simd=simd):
                given = {**LANES, "SIMD": simd}
                self.assertEqual(dr.reset_edges(given)[:2], (edges, "library"))
                self.assertEqual(dr.reset_edges({**given, "COMPRESSOR": 1})[0], edges)
                self.assertEqual(dr.reset_edges({**given, "TH": 3})[0], edges + 1)
                pumped = {**given, "SIMD": 2 * simd, "PUMPED_COMPUTE": 1}
                self.assertEqual(dr.reset_edges(pumped)[:2], ((edges + 1) // 2, "library"))
                self.assertEqual(dr.reset_edges({**pumped, "TH": 2})[0], (edges + 1) // 2 + 1)
        # an odd number of products, pumped, has the core of half as many, rounded up
        odd = {**LANES, "SIMD": 17, "PUMPED_COMPUTE": 1}
        self.assertEqual(dr.core(odd), ("lanes", 9))
        self.assertEqual(dr.reset_edges(odd)[0], 5)


class Core(unittest.TestCase):
    def test_selection(self):
        dw = {**INT8, "DEPTHWISE": 1}
        for binding, core in [
            (LANES, "lanes"),
            ({**LANES, "FABRIC": 1}, "fabric"),
            ({**INT8, "FABRIC": 1}, "fabric"),
            (INT8, "int8"),
            ({**INT8, "PUMPED_COMPUTE": 1}, "int8"),
            ({**INT8, "TH": 2}, "int8"),
            # another slice, a wider weight, a wider activation: 9 bits unsigned need 10
            ({**INT8, "VERSION": 2}, "lanes"),
            ({**INT8, "WEIGHT_WIDTH": 9}, "lanes"),
            ({**INT8, "ACTIVATION_WIDTH": 9}, "int8"),
            ({**INT8, "ACTIVATION_WIDTH": 10}, "lanes"),
            ({**INT8, "SIGNED_ACTIVATIONS": 0}, "int8"),
            ({**INT8, "SIGNED_ACTIVATIONS": 0, "ACTIVATION_WIDTH": 9}, "lanes"),
            # four lanes to a slice: 27 bits hold a weight of 4 and three products of 7
            ({**INT8, "ACTIVATION_WIDTH": 4, "WEIGHT_WIDTH": 4}, "lanes"),
            # per channel: a lane more than a slice holds, at one product and at three
            ({**dw, "SIMD": 1, "LANES": 1}, "int8"),
            ({**dw, "SIMD": 1, "LANES": 2}, "lanes"),
            ({**dw, "SIMD": 3, "LANES": 2}, "int8"),
        ]:
            with self.subTest(binding=binding):
                self.assertEqual(dr.core(binding)[0], core)
                edges, known, _ = dr.reset_edges(binding)
                self.assertEqual((edges, known) == (1, "read"), core != "lanes")

    def test_defaults(self):
        text = (SRC / "dotprod.sv").read_text()
        for name, value in dr.DEFAULTS.items():
            with self.subTest(name=name):
                found = re.findall(rf"^\t(?:bit|int unsigned)  {name} = (\d+),", text, re.M)
                self.assertEqual(found, [str(value)])


class TheInterface(unittest.TestCase):
    def test_the_reader_gives_the_rules_answer(self):
        self.assertEqual(abc_reader.interface("linalg/dotprod").reset_edges.rule, Path(dr.__file__))
        needed = {"C": 8, "E": 8, "IH": 1, "IW": 1}
        found = abc_reader.reset_edges("linalg/dotprod", {**LANES, **needed})
        self.assertEqual(
            (found.edges, found.known, found.why),
            (8, "library", "linalg/dotp.sv: dotp_depth(8) = 8 enabled edges flush its trees"),
        )


if __name__ == "__main__":
    unittest.main()
