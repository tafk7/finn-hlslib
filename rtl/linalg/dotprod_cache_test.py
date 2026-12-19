#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""Unit checks of ``dotprod_cache``: run ``python3 dotprod_cache_test.py``.

- ABC_GENERICS is read as a binding of literals, an array's blanks included.
- The compressor trees' cache holds the lane-sliced core's reductions for the
  family beside the DSP slice: the SIMD (halved where pumped) addends of each
  width up to the slice's accumulation path, unsigned, and the 2-bit signed ones.
- The fabric cache holds the one key dotp_axi gives compress_dotp, dense or per
  channel.
- Without its option or with an empty name, a cache is not written.
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC))

import dotprod_cache as dc  # noqa: E402

cs, cd = dc.compressor_sched, dc.compressor_dotp


class Generics(unittest.TestCase):
    def test_binding(self):
        self.assertEqual(
            dc.generics('A=1 DIMS=\'{3, 3} CACHE="/x/a b.idx" B=2'),
            {"A": "1", "DIMS": "'{3, 3}", "CACHE": '"/x/a b.idx"', "B": "2"},
        )
        self.assertEqual(dc.generics(""), {})


class Caches(unittest.TestCase):
    def written(self, binding: str) -> tuple[Path, list[str]]:
        """Run the generator on `binding`, `@gen@` a new directory: the directory and
        the names of the files in it."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        gen = Path(temporary.name)
        env = {"ABC_GENERICS": binding.replace("@gen@", str(gen))}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            dc.main()
        return gen, sorted(p.name for p in gen.iterdir())

    def test_compressor(self):
        for binding, family, n, top in [
            ("VERSION=1 SIMD=4", "7series", 4, 48),
            ("VERSION=2 SIMD=4", "ultrascale", 4, 48),
            ("VERSION=3 SIMD=18 PUMPED_COMPUTE=1", "versal", 9, 58),
        ]:
            with self.subTest(binding=binding):
                gen, _ = self.written(
                    binding + ' DIMS=\'{3, 3} COMPRESSOR=1 CACHE="@gen@/add_multi.idx"'
                )
                expected = {(family, n, w, False) for w in range(1, top + 1)}
                expected.add((family, n, 2, True))
                self.assertEqual(set(cs.read_cache(gen / "add_multi.idx")), expected)

    def test_fabric(self):
        dense = (
            "VERSION=2 SIMD=4 WEIGHT_WIDTH=3 ACTIVATION_WIDTH=2 ACCU_WIDTH=8 SIGNED_ACTIVATIONS=0"
            ' FABRIC=1 FABRIC_FAMILY=2 FABRIC_COMB_DEPTH=1 FABRIC_PRELOAD=176 FABRIC_CACHE="@gen@/d.idx"'
        )
        for binding, key in [
            (dense, cd.DotpKey("ultrascale", 4, 3, 2, True, False, 8, 1, 0, False, True, 176)),
            (
                dense + " DEPTHWISE=1",
                cd.DotpKey("ultrascale", 4, 2, 3, False, True, 8, 1, 0, False, True, 176),
            ),
            (
                dense.replace(
                    "WEIGHT_WIDTH=3 ACTIVATION_WIDTH=2", "WEIGHT_WIDTH=1 ACTIVATION_WIDTH=1"
                )
                .replace("FABRIC_PRELOAD=176", "FABRIC_PRELOAD=0")
                .replace("FABRIC_FAMILY=2", "FABRIC_FAMILY=0")
                + " FABRIC_BIPOLAR=1",
                cd.DotpKey("7series", 4, 1, 1, False, False, 8, 1, 0, False, True, 0, True),
            ),
        ]:
            with self.subTest(binding=binding):
                gen, _ = self.written(binding)
                self.assertEqual(set(cd.read_dotp_cache(gen / "d.idx")), {key})

    def test_none(self):
        for binding in [
            'VERSION=1 SIMD=4 CACHE="@gen@/a.idx" FABRIC_CACHE="@gen@/d.idx"',
            'VERSION=1 SIMD=4 COMPRESSOR=1 CACHE="" FABRIC=1 FABRIC_CACHE=""',
            "VERSION=1 SIMD=4 COMPRESSOR=1 FABRIC=1",
        ]:
            with self.subTest(binding=binding):
                self.assertEqual(self.written(binding)[1], [])

    def test_a_cache_that_is_no_string(self):
        with self.assertRaises(ValueError):
            self.written("VERSION=1 SIMD=4 COMPRESSOR=1 CACHE=a.idx")


if __name__ == "__main__":
    unittest.main()
