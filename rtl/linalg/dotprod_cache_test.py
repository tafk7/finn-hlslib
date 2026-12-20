#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
#
# @author	Thomas Keller <github@tafk.dev>
"""Unit checks of ``dotprod_cache``: run ``python3 dotprod_cache_test.py``.

- ABC_GENERICS is read as a binding of literals, an array's blanks included, a
  string's blanks and a NAME= inside it included; each value is decoded as the
  facts reader decodes a literal, so a based literal stages what its decimal does.
- The compressor trees' cache holds the lane-sliced core's reductions for the
  family beside the DSP slice: the SIMD (halved where pumped) addends of each
  width up to the slice's accumulation path, unsigned, and the 2-bit signed ones;
  its index records the binding it was generated for, which makes it strict.
- The fabric cache holds the one key dotp_axi gives compress_dotp, dense or per
  channel; its index records the binding it was generated for.
- Without its option or with an empty name, a cache is not written.
- A fabric key compress_dotp does not take (an XNOR popcount of operands wider
  than 1 bit), or a fabric schedule deeper than the binding's FABRIC_DEPTH (1
  where omitted), is refused before anything is written, the refusal saying why.
"""

import contextlib
import io
import os
import subprocess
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

    def test_a_name_inside_a_string(self):
        self.assertEqual(
            dc.generics('CACHE="/x/a B=2.idx" C=1 S="q\\" D=3"'),
            {"CACHE": '"/x/a B=2.idx"', "C": "1", "S": '"q\\" D=3"'},
        )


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
                depth = cd.schedule_for(key).pipeline_stages
                gen, _ = self.written(f"{binding} FABRIC_DEPTH={depth}")
                self.assertEqual(set(cd.read_dotp_cache(gen / "d.idx")), {key})

    def test_the_compressor_index_records_its_binding(self):
        # the binding without its strings is the index's record: a strict index, which
        # add_multi_comp fails on a key it lacks
        gen, _ = self.written('VERSION=32\'h1 SIMD=4 COMPRESSOR=1 CACHE="@gen@/add_multi.idx"')
        last = (gen / "add_multi.idx").read_text().splitlines()[-1]
        self.assertEqual(last, "record COMPRESSOR=1 SIMD=4 VERSION=1")
        self.assertEqual(cs.cache_record(gen / "add_multi.idx"), "COMPRESSOR=1 SIMD=4 VERSION=1")
        self.assertEqual(len(cs.read_cache(gen / "add_multi.idx")), 49)
        # written without a record, an index is not strict; a record is one line
        schedules = [cs.schedule_add("7series", 4, 8, False)]
        self.assertIsNone(cs.cache_record(cs.write_cache(gen / "b.idx", schedules)[0]))
        with self.assertRaises(ValueError):
            cs.write_cache(gen / "c.idx", schedules, "A=1\nB=2")

    def test_the_fabric_index_records_its_binding(self):
        # the binding without its strings, after the entries compress_dotp reads
        binding = (
            "VERSION=2 SIMD=4 WEIGHT_WIDTH=3 ACTIVATION_WIDTH=2 ACCU_WIDTH=8 FABRIC=1"
            ' FABRIC_FAMILY=2 FABRIC_COMB_DEPTH=1 FABRIC_PRELOAD=176 FABRIC_CACHE="@gen@/d.idx"'
        )
        key = cd.DotpKey("ultrascale", 4, 3, 2, True, False, 8, 1, 0, False, True, 176)
        depth = cd.schedule_for(key).pipeline_stages
        gen, _ = self.written(f"{binding} FABRIC_DEPTH={depth}")
        lines = (gen / "d.idx").read_text().splitlines()
        self.assertEqual(
            lines[-1],
            "record ACCU_WIDTH=8 ACTIVATION_WIDTH=2 FABRIC=1 FABRIC_COMB_DEPTH=1"
            f" FABRIC_DEPTH={depth} FABRIC_FAMILY=2 FABRIC_PRELOAD=176 SIMD=4 VERSION=2"
            " WEIGHT_WIDTH=3",
        )
        self.assertEqual(len(lines), 2 + int(lines[1]) + 1)
        self.assertEqual(set(cd.read_dotp_cache(gen / "d.idx")), {key})
        with self.assertRaises(ValueError):
            cd.write_dotp_cache(gen / "e.idx", [], "A=1\nB=2")

    def test_none(self):
        for binding in [
            'VERSION=1 SIMD=4 CACHE="@gen@/a.idx" FABRIC_CACHE="@gen@/d.idx"',
            'VERSION=1 SIMD=4 COMPRESSOR=1 CACHE="" FABRIC=1 FABRIC_CACHE=""',
            "VERSION=1 SIMD=4 COMPRESSOR=1 FABRIC=1",
        ]:
            with self.subTest(binding=binding):
                self.assertEqual(self.written(binding)[1], [])

    def test_based_literals(self):
        # run as a case's -generate runs it: a binding spelled with based literals
        # stages the caches its decimal spelling does
        staged = []
        for spelling in [
            'VERSION=1 SIMD=4 COMPRESSOR=1 CACHE="@gen@/a.idx"',
            "VERSION=32'h1 SIMD=32'd4 COMPRESSOR=1'b1 CACHE=\"@gen@/a.idx\"",
        ]:
            temporary = tempfile.TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            gen = Path(temporary.name)
            env = {**os.environ, "ABC_GENERICS": spelling.replace("@gen@", str(gen))}
            done = subprocess.run(
                [sys.executable, str(SRC / "dotprod_cache.py")],
                cwd=gen,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(done.returncode, 0, f"{spelling}: {done.stderr.strip()}")
            staged.append({p.name: p.read_bytes() for p in sorted(gen.iterdir())})
        self.assertTrue(staged[0])
        self.assertEqual(staged[1], staged[0])

    def test_a_schedule_deeper_than_its_depth(self):
        # run as a case's -generate runs it: the binding's FABRIC_DEPTH (dotp_axi's
        # default 1 where omitted) against the schedule's pipeline stages
        dense = (
            "VERSION=2 SIMD=4 WEIGHT_WIDTH=3 ACTIVATION_WIDTH=2 ACCU_WIDTH=8 SIGNED_ACTIVATIONS=0"
            " FABRIC=1 FABRIC_FAMILY=2 FABRIC_COMB_DEPTH=1 FABRIC_PRELOAD=176"
            ' FABRIC_CACHE="@gen@/d.idx" COMPRESSOR=1 CACHE="@gen@/a.idx"'
        )
        key = cd.DotpKey("ultrascale", 4, 3, 2, True, False, 8, 1, 0, False, True, 176)
        stages = cd.schedule_for(key).pipeline_stages
        self.assertGreater(stages, 1)
        for depth, refused in [
            (stages, False),
            (stages + 1, False),
            (stages - 1, True),
            (None, True),
        ]:
            with self.subTest(depth=depth):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                gen = Path(temporary.name)
                binding = dense if depth is None else f"{dense} FABRIC_DEPTH={depth}"
                env = {**os.environ, "ABC_GENERICS": binding.replace("@gen@", str(gen))}
                done = subprocess.run(
                    [sys.executable, str(SRC / "dotprod_cache.py")],
                    cwd=gen,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                written = sorted(p.name for p in gen.iterdir())
                if not refused:
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("d.idx", written)
                    continue
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertEqual(written, [])
                self.assertIn(
                    f"ABC_GENERATE_REFUSED: dotprod_cache: the fabric schedule has {stages}"
                    f" pipeline stages, deeper than FABRIC_DEPTH {depth or 1}",
                    done.stdout,
                )

    def test_a_bipolar_key_of_wider_operands(self):
        # an XNOR popcount takes 1-bit operands: a bipolar binding of wider ones is
        # refused before anything is written, where a key of 1-bit ones is written
        for widths, refused in [((1, 1), False), ((3, 3), True), ((1, 3), True), ((3, 1), True)]:
            with self.subTest(widths=widths):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                gen = Path(temporary.name)
                binding = (
                    f"VERSION=2 SIMD=4 WEIGHT_WIDTH={widths[0]} ACTIVATION_WIDTH={widths[1]}"
                    " ACCU_WIDTH=8 FABRIC=1 FABRIC_FAMILY=2 FABRIC_COMB_DEPTH=1 FABRIC_BIPOLAR=1"
                    f' FABRIC_DEPTH=8 FABRIC_CACHE="{gen}/d.idx"'
                )
                done = subprocess.run(
                    [sys.executable, str(SRC / "dotprod_cache.py")],
                    cwd=gen,
                    env={**os.environ, "ABC_GENERICS": binding},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                written = sorted(p.name for p in gen.iterdir())
                if not refused:
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("d.idx", written)
                    continue
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertEqual(written, [])
                self.assertIn(
                    "ABC_GENERATE_REFUSED: dotprod_cache: DotpKey: an XNOR popcount takes 1-bit"
                    " operands",
                    done.stdout,
                )

    def test_a_cache_that_is_no_string(self):
        with self.assertRaises(ValueError):
            self.written("VERSION=1 SIMD=4 COMPRESSOR=1 CACHE=a.idx")


if __name__ == "__main__":
    unittest.main()
