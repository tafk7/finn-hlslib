#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of abc_facts.py without the tools: its readings of the tools' texts (as
XSim and Vivado 2024.2 and 2026.1 print them), the outcomes it types from them, the
canonical pins, the type table, the comparison of readings with a facts file, and
the check run whole on tools that answer from a model (abc_facts_fake.py), one case
each of what a side's status must be.

Usage: python3 rtl/abc_facts_test.py [-v]
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("abc_facts", HERE / "abc_facts.py")
abc_facts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(abc_facts)
reader = abc_facts.reader


class Texts(unittest.TestCase):
    """The tools' texts, as XSim and Vivado 2024.2 print them."""

    def test_described(self):
        parse = abc_facts.parse_described
        self.assertEqual(parse("    Port(IN): {a[3:0]}"), ("a", "in", ((3, 0),)))
        self.assertEqual(parse("    Port(OUT): {b}"), ("b", "out", ()))
        self.assertEqual(parse("    Parameter: {U[31:0]}"), ("U", None, ((31, 0),)))
        self.assertEqual(parse("    Parameter: {M[0:3][7:0]}"), ("M", None, ((0, 3), (7, 0))))
        with self.assertRaises(ValueError):
            parse("    Variable: {Mem[0:3][7:0]}")

    def test_values(self):
        self.assertEqual(abc_facts.split_value("'{1,2},'{3,4}"), (("1", "2"), ("3", "4")))
        self.assertEqual(abc_facts.split_value("01011010"), "01011010")
        self.assertEqual(abc_facts.string_of("3:616263"), "abc")
        self.assertEqual(abc_facts.string_of("0:00"), "")
        self.assertEqual(abc_facts.untyped_of("32'h6175746f", "auto"), "auto")
        self.assertEqual(abc_facts.untyped_of("8'h00", " "), "")
        self.assertEqual(abc_facts.untyped_of("8'h20", " "), " ")
        self.assertEqual(abc_facts.untyped_of("32'h00000003", "3"), 3)
        self.assertEqual(abc_facts.untyped_of("32'hffffffff", "-1"), -1)

    def test_vivado_rows(self):
        rows = "OWN\tNAME\t<r>\nOWN\tRAM_STYLE\t<>\nTYPE\td\tProperty  Type    Read-only  Value\nTYPE\td\tNAME      string  true       c\nTYPE\td\tRAM_STYLE string  false      auto\nVALUE\td\tRAM_STYLE\t<auto>\nTYPE\td\tU         string  false      32'b00000000000000000000000000000100\nTYPE\td\tY         int     false      3\nVALUE\td\tNAME\t<c>\nVALUE\td\tU\t<32'b00000000000000000000000000000100>\nVALUE\td\tY\t<3>\nPIN\td\tclk\tIN\t\t1\nPIN\td\tdat[0]\tOUT\tdat\t2\nPIN\td\tdat[1]\tOUT\tdat\t2"
        properties, pins = abc_facts.vivado_rows(rows, ["d"])["d"]
        self.assertEqual(
            properties, {"U": ("string", "32'b00000000000000000000000000000100"), "Y": ("int", "3")}
        )
        properties, _ = abc_facts.vivado_rows(rows, ["d"], ["U", "RAM_STYLE"])["d"]
        self.assertEqual(properties["RAM_STYLE"], ("string", "auto"))
        self.assertEqual(pins["clk"], abc_facts.Pin("clk", "in", ()))
        self.assertEqual(pins["dat"].width, 2)

    def test_messages_by_design(self):
        log = "Command: synth_design -rtl -top a -part p\nCRITICAL WARNING: [Synth 8-4445] could not open $readmem data file 'x_threshs_0_0.dat'; please make sure the file is added\nCommand: synth_design -rtl -top b -part p\nERROR: [Synth 8-6058] Synth Error: refused [f.sv:3]"
        found = abc_facts.designs_of(log)
        self.assertEqual(
            abc_facts.unopened_in(found["a"][0]), [("Synth 8-4445", "x_threshs_0_0.dat")]
        )
        self.assertTrue(abc_facts.SEVERE.match(found["b"][0]))


class Outcomes(unittest.TestCase):
    """What one elaboration came to, typed from the tools' texts as Vivado and XSim
    2024.2 and 2026.1 print them: a design's error refuses it; a unit not found is a
    missing unit; anything else, an abort or an error off the list, decides nothing."""

    FILES: ClassVar[set[str]] = {"/r/sv_error.sv", "/r/sv_fatal.sv"}
    CHECKS: ClassVar[list[tuple[str, str | None]]] = [
        (
            "ERROR: [Synth 8-6058] Synth Error: sv_error: A of 2 is above 1  [/r/sv_error.sv:3]",
            "sv_error: A of 2 is above 1",
        ),
        (
            "ERROR: [XSIM 43-4462] File /r/sv_error.sv, line 3: $error : %m A of %0d is above 1",
            " A of %0d is above 1",
        ),
        (
            (
                "ERROR: [VRFC 10-8279] $fatal : abc_facts_e0001.dut.u: A of 2 is above 1"
                " [/r/sv_fatal.sv:3]"
            ),
            ": A of 2 is above 1",
        ),
        # a file outside the closure: no payload
        ("ERROR: [Synth 8-6058] Synth Error: A of 2 is above 1  [/elsewhere.sv:3]", None),
    ]
    MISSING: ClassVar[list[str]] = [
        "ERROR: [Synth 8-439] module 'nowhere' not found [/r/sv_missing.sv:3]",
        "ERROR: [Synth 8-5826] no such design unit 'nowhere' in library 'work' [/r/m.vhdl:10]",
        (
            "ERROR: [VRFC 10-2063] Module <nowhere> not found while processing module instance"
            " <bad.u> [/r/sv_missing.sv:3]"
        ),
        "ERROR: [VRFC 10-2987] 'nowhere' is not compiled in library 'work' [/r/m.vhdl:10]",
    ]

    def test_events_and_payloads(self):
        for line, payload in self.CHECKS:
            with self.subTest(line=line):
                (event,) = abc_facts.elaboration_events(line, self.FILES, True)
                self.assertEqual(event.payload, payload)
                (event,) = abc_facts.elaboration_events(line, self.FILES, False)
                self.assertIsNone(event.payload)
        step = (
            "Error: abc_facts_e0001.dut: A of 2 is above 1\n"
            "Time: 0 ps  Iteration: 0  Process: /abc_facts_e0001/dut/Initial10_0  Scope:"
            " abc_facts_e0001.dut  File: /r/sv_error.sv Line: 13\n"
            "Error: P diagnostic reporting is enabled.\n"
            "Fatal: elsewhere\n"
            "Time: 0 ps  Iteration: 0  Process: /x  Scope: x  File: /other.sv Line: 1\n"
        )
        events = abc_facts.step_events(step, self.FILES, True)
        self.assertEqual([(e.form, e.payload) for e in events], [("Error:", ": A of 2 is above 1")])
        # a VHDL assertion's report line names neither scope nor line (2024.2, 2026.1)
        vhdl = (
            "Failure: add_multi_comp: no schedule in the strict index\n"
            "Time: 0 ps  Iteration: 0  Process: /abc_facts_e0001/dut/u/line__136  File:"
            " /r/sv_error.sv\n"
            "Note: Error: a note\n"
            "Time: 0 ps  Iteration: 0  Process: /w/dut/line__30  File: /r/sv_error.sv\n"
        )
        events = abc_facts.step_events(vhdl, self.FILES, True)
        self.assertEqual(
            [(e.form, e.payload) for e in events],
            [("Failure:", "add_multi_comp: no schedule in the strict index")],
        )

    def test_judged(self):
        failed = "ERROR: [Synth 8-6156] failed synthesizing module 'top' [/r/top.sv:1]"
        for line, _ in self.CHECKS:
            with self.subTest(line=line):
                errors = abc_facts.error_lines(f"{failed}\n{line}\n")
                self.assertEqual(abc_facts.judged(errors)[0], "refused")
        for line in self.MISSING:
            with self.subTest(line=line):
                kind, _, units = abc_facts.judged(abc_facts.error_lines(line))
                self.assertEqual((kind, units), ("missing", frozenset({"nowhere"})))
        for text in (
            self.CHECKS[0][0] + "\nFATAL_ERROR: Vivado crashed",
            self.CHECKS[0][0] + "\nERROR: [Common 17-345] A valid license was not found",
            "ERROR: [XSIM 43-3316] Signal SIGSEGV received.",
            failed,
            self.MISSING[0] + "\n" + self.CHECKS[0][0],
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(abc_facts.judged(abc_facts.error_lines(text))[0], "incomplete")

    def test_errors_that_follow(self):
        # Vivado's transcripts of the dot product: a missing index (8-3302) and a
        # withheld unit (8-439) fail their VHDL parent (8-285) and leave the
        # grandparent's conditions unresolved (8-196); a range of no width (8-2908)
        # leaves its type unresolved (8-660). Each counts only beside its cause.
        site = " [/r/dotp.sv:967]"
        follow = (
            "ERROR: [Synth 8-285] failed synthesizing module 'add_multi_comp' [/r/a.vhdl:45]\n"
            "ERROR: [Synth 8-196] conditional expression could not be resolved to a constant" + site
        )
        missing = (
            "ERROR: [Synth 8-3302] unable to open file '/g/add_multi.idx' in 'r' mode [/r/s.vhdl:1]"
        )
        withheld = "ERROR: [Synth 8-439] module 'add_multi_comp' not found [/r/d.sv:83]"
        width = "ERROR: [Synth 8-2908] range width must be a positive integer [/r/i.sv:201]"
        unresolved = "ERROR: [Synth 8-660] unable to resolve 'ofs_arr_t' [/r/i.sv:201]"
        for text, kind in (
            (f"{missing}\n{follow}", "refused"),
            (f"{withheld}\n{follow}", "missing"),
            (f"{width}\n{unresolved}", "refused"),
            (follow, "incomplete"),
            (unresolved, "incomplete"),
        ):
            with self.subTest(text=text):
                self.assertEqual(abc_facts.judged(abc_facts.error_lines(text))[0], kind)

    def test_census_of_a_bit_select(self):
        # int_to_fp32's variable bit select, a cell of the group RTL_SPECIAL
        rows = "CENSUS\tCELL\tdut/man_i\tRTL_BSEL\tRTL_SPECIAL\t0\n"
        c = abc_facts.census_of(rows + "CENSUS\tCELL\tdut/x_i\tRTL_XYZ\tRTL_SPECIAL\t0\n")
        self.assertEqual(c.combinational, ["dut/man_i (RTL_BSEL, RTL_SPECIAL)"])
        self.assertEqual(c.unclassified, ["dut/x_i (RTL_XYZ, RTL_SPECIAL)"])

    def test_mentioned(self):
        self.assertTrue(abc_facts.mentioned("P", "Q is zero (P selects this component)."))
        self.assertFalse(abc_facts.mentioned("P", "Payload is invalid."))
        self.assertFalse(abc_facts.mentioned("D", "WIN_D of 3"))
        self.assertFalse(abc_facts.mentioned("WIN_D", "D of 3 is below 4."))

    def test_release(self):
        self.assertEqual(abc_facts.release_of("****** Vivado v2026.1 (64-bit)"), "2026.1")
        self.assertEqual(abc_facts.release_of("Vivado Simulator v2024.2.0"), "2024.2")
        self.assertIsNone(abc_facts.release_of("nothing"))

    def test_declared_units(self):
        with tempfile.TemporaryDirectory() as d:
            sv, vhdl = Path(d) / "a.sv", Path(d) / "b.vhdl"
            sv.write_text("package p;\nendpackage\nmodule fifo_gauge #(int W)();\nendmodule\n")
            vhdl.write_text("entity Gauge_E is\nend entity;\n")
            self.assertEqual(abc_facts.declared_units(sv), {"p", "fifo_gauge"})
            self.assertEqual(abc_facts.declared_units(vhdl), {"gauge_e"})


class Pins(unittest.TestCase):
    """Each line of the facts expands to the pins its protocol names."""

    def declared(self, text: str) -> dict:
        with Tree(text + "case\tbase\t{}\n") as root:
            return abc_facts.declared_pins(reader.facts("g/top")), root

    def test_expansion(self):
        got, _ = self.declared(
            textwrap.dedent(
                """\
                clock ap_clk
                reset ap_rst_n
                stream s_axis_params receiver -with {tkeep}
                stream m_axis transmitter -with {tlast}
                axilite -prefix s_axi -absent {AWPROT ARPROT}
                aximm ddr -read -absent {ARID RID}
                pin count out
                """
            )
        )
        flat = {n: (e.direction, e.width, e.bytes_of, e.key) for n, e in got.items()}
        self.assertEqual(flat["ap_clk"], ("in", 1, None, ("clock", "ap_clk")))
        self.assertEqual(flat["ap_rst_n"], ("in", 1, None, ("reset", "ap_rst_n")))
        self.assertEqual(
            {n: v[:3] for n, v in flat.items() if n.startswith("s_axis_params")},
            {
                "s_axis_params_tdata": ("in", None, None),
                "s_axis_params_tvalid": ("in", 1, None),
                "s_axis_params_tready": ("out", 1, None),
                "s_axis_params_tkeep": ("in", None, "s_axis_params_tdata"),
            },
        )
        self.assertEqual(
            {n: v[:2] for n, v in flat.items() if n.startswith("m_axis")},
            {
                "m_axis_tdata": ("out", None),
                "m_axis_tvalid": ("out", 1),
                "m_axis_tready": ("in", 1),
                "m_axis_tlast": ("out", 1),
            },
        )
        lite = {n[len("s_axi_") :]: v for n, v in flat.items() if n.startswith("s_axi_")}
        self.assertEqual(len(lite), 17)
        self.assertEqual(lite["AWADDR"][:2], ("in", None))
        self.assertEqual(lite["AWREADY"][:2], ("out", 1))
        self.assertEqual(lite["BRESP"][:2], ("out", 2))
        self.assertEqual(lite["WSTRB"][:3], ("in", None, "s_axi_WDATA"))
        ddr = {n[len("m_axi_ddr_") :]: v for n, v in flat.items() if n.startswith("m_axi_ddr_")}
        self.assertEqual(
            sorted(ddr),
            sorted(
                ["ARADDR", "ARLEN", "ARSIZE", "ARBURST", "ARLOCK", "ARCACHE", "ARPROT"]
                + ["ARVALID", "ARREADY", "RDATA", "RRESP", "RLAST", "RVALID", "RREADY"]
            ),
        )
        self.assertEqual((ddr["ARLEN"][:2], ddr["RDATA"][:2]), (("out", 8), ("in", None)))
        self.assertEqual(flat["count"], ("out", None, None, ("pin", "count")))

    def test_full_buses(self):
        got, _ = self.declared("clock ap_clk\naxilite\naximm gmem\n")
        self.assertEqual(len([n for n in got if n.startswith("s_axilite_")]), 19)
        self.assertEqual(len([n for n in got if n.startswith("m_axi_gmem_")]), 35)

    def test_refused(self):
        for text, message in [
            ("clock ap_clk\naxilite -absent {FOO}\n", ":2: axilite s_axilite: -absent FOO, which"),
            ("clock ap_clk\naximm m -write -absent {RDATA}\n", ":2: aximm m: -absent RDATA,"),
            (
                "clock ap_clk\nstream s_axis receiver\npin s_axis_tdata in\n",
                ":3: pin s_axis_tdata: declares s_axis_tdata, which stream s_axis at line 2",
            ),
        ]:
            with self.subTest(text=text), self.assertRaises(ValueError) as caught:
                self.declared(text)
            self.assertIn(message, str(caught.exception))


class Types(unittest.TestCase):
    """Each parameter's readings leave one type: XSim 2024.2's $typename names an int
    unsigned `int`, and its signedness tells the two apart."""

    def readings(self, typename, signed, listed, packed, text, vivado, vivado_type, scalar=True):
        return {
            "typename": typename,
            "signed": signed,
            "listed": listed,
            "packed": packed,
            "text": text,
            "vivado": vivado,
            "vivado_type": vivado_type,
            "scalar": scalar,
        }

    def candidates(self, r):
        out = []
        for t in reader.TYPES:
            w = abc_facts.element_type(r["typename"])[1] if t in ("bit", "logic") else ()
            if abc_facts.typed(t, w, r):
                out.append(t)
        return out

    def test_one_type_each(self):
        word = ((31, 0),)
        for want, r in [
            ("int unsigned", self.readings("int", False, True, word, "4", "32'b100", "string")),
            ("int", self.readings("int", True, True, word, "-1", "-1", "string")),
            ("bit", self.readings("bit", False, True, (), "0", "1'b0", "string")),
            (
                "logic",
                self.readings(
                    "logic[7:0]", False, True, ((7, 0),), "01011010", "8'b01011010", "string"
                ),
            ),
            ("untyped", self.readings("", False, True, word, "auto", "auto", "string")),
            ("untyped", self.readings("", False, True, word, "3", "3", "int")),
            ("string", self.readings("string", None, False, (), "", "abc", "string")),
            ("shortreal", self.readings("shortreal", True, True, (), "1.5", "1.500000", "string")),
        ]:
            with self.subTest(want=want, typename=r["typename"]):
                self.assertEqual(self.candidates(r), [want])

    def test_untyped_digits(self):
        # an untyped parameter given the string "1": XSim lists its text 1, Vivado a string
        r = self.readings("", False, True, ((7, 0),), "1", "1", "string")
        self.assertEqual(self.candidates(r), ["untyped"])

    def test_bit_vector_read_as_an_int(self):
        # a bit [31:0] parameter given 32'h4b45_524e: Vivado 2024.2's RTL elaboration
        # reads it as an int, in decimal
        bits = "01001011010001010101001001001110"
        r = self.readings("bit[31:0]", False, True, ((31, 0),), bits, "1262834254", "int")
        self.assertEqual(self.candidates(r), ["bit"])
        self.assertEqual(
            self.candidates({**r, "vivado": "32'b" + bits, "vivado_type": "string"}), ["bit"]
        )
        # an int is no bit vector, and a scalar bit is never read as an int
        self.assertEqual(self.candidates({**r, "vivado": "4b45524e"}), [])
        scalar = self.readings("bit", False, True, (), "1", "1", "int")
        self.assertEqual(self.candidates(scalar), [])

    def test_bit_vector_with_its_top_bit_set(self):
        # an int's top bit is its sign: Vivado's -2 is the bit [31:0] value 32'hffff_fffe
        p = reader.Param("V", "bit", 1, packed=("32",))
        c = abc_facts.Constant("V", "1" * 31 + "0", ((31, 0),), "-2", "int", True, None, 0xFFFFFFFE)
        self.assertEqual(abc_facts.vivado_elements(p, c), [0xFFFFFFFE])
        self.assertEqual(
            abc_facts.vivado_elements(p, replace(c, vivado="4294967294")), [0xFFFFFFFE]
        )

    def test_bit_vector_int_it_cannot_hold(self):
        # a decimal the vector cannot hold is no value of it, not one taken modulo
        # its width: 16 and -18 are no bit [3:0] value, -2 is 4'b1110
        p = reader.Param("V", "bit", 1, packed=("4",))
        c = abc_facts.Constant("V", "0000", ((3, 0),), "16", "int", True, None, 0)
        self.assertIsNone(abc_facts.vivado_elements(p, c))
        self.assertIsNone(abc_facts.vivado_elements(p, replace(c, vivado="-18")))
        self.assertEqual(abc_facts.vivado_elements(p, replace(c, vivado="-2")), [14])
        # a 1-element array of scalar bits has no packed range: 2 stays 2, which no
        # element reads
        a = reader.Param("A", "bit", 1, dims=("1",))
        c = abc_facts.Constant("A", "0", ((0, 0),), "2", "int", True, None, (0,))
        self.assertEqual(abc_facts.vivado_elements(a, c), [2])


class Tree:
    """A temporary rtl/ tree with a top's .abc and .facts, as the reader's root, and
    other files of the group `g` as given."""

    def __init__(self, facts: str, abc: str = "read_sv top.sv\n", **files: str):
        self.facts = facts
        self.abc = abc
        self.files = files

    def __enter__(self) -> Path:
        self._dir = tempfile.TemporaryDirectory()
        root = Path(self._dir.name).resolve()
        (root / "g").mkdir()
        (root / "g/top.abc").write_text(self.abc)
        (root / "g/top.sv").write_text("")
        (root / "g/top.facts").write_text(textwrap.dedent(self.facts))
        for name, text in self.files.items():
            (root / "g" / name.replace("_", ".", 1)).write_text(text)
        self._root = mock.patch.object(reader, "ROOT", root)
        self._root.start()
        return root

    def __exit__(self, *exc) -> None:
        self._root.stop()
        self._dir.cleanup()


FACTS = """\
param\tW\t{int unsigned}
param\tS\tuntyped\t-default
clock\tap_clk
stream\ts_axis\treceiver
pin\tcount\tout
case\tbase\t{W {8}}\t-widths {s_axis_tdata {8}}
"""


def inventory(case: str, view: str, w: int = 8, value: int = 8, **change) -> "abc_facts.Inventory":
    """The readings of a top `top #(int unsigned W, parameter S = "")` with ports
    ap_clk, s_axis_tdata[W-1:0], s_axis_tvalid, s_axis_tready, count[31:0]."""
    Pin, Constant = abc_facts.Pin, abc_facts.Constant
    pins = {
        "ap_clk": Pin("ap_clk", "in", ()),
        "s_axis_tdata": Pin("s_axis_tdata", "in", ((w - 1, 0),)),
        "s_axis_tvalid": Pin("s_axis_tvalid", "in", ()),
        "s_axis_tready": Pin("s_axis_tready", "out", ()),
        "count": Pin("count", "out", ((31, 0),)),
    }
    pins.update(change.pop("pins", {}))
    pins = {n: p for n, p in pins.items() if p is not None}
    inv = abc_facts.Inventory(case, view, view, pins=pins)
    inv.constants = {
        "W": Constant("W", str(value), ((31, 0),), given=True, value=value),
        "S": Constant("S", " ", ((7, 0),), exact="8'h00", value=""),
    }
    inv.constants.update(change.pop("constants", {}))
    inv.typenames = {"W": "int", "S": ""}
    inv.signed = {"W": False, "S": False}
    if view == "synthesis":
        inv.vivado_pins = dict(pins)
        inv.constants["W"].vivado, inv.constants["W"].vivado_type = f"32'b{value:032b}", "string"
        inv.constants["S"].vivado, inv.constants["S"].vivado_type = "", "string"
    assert not change, change
    return inv


class Compare(unittest.TestCase):
    """The readings against the facts, both ways: one Error line per contradicted fact,
    whatever the number of cases and views that show it."""

    def check(self, facts: str, **change) -> list[str]:
        with Tree(facts) as root:
            check = abc_facts.Check("g/top", root / "work")
            groups = {}
            for view in ("synthesis", "simulation"):
                cases = list(check.facts.cases)
                groups[view] = cases
                check.inventories[view] = {c.name: inventory(c.name, view, **change) for c in cases}
            check.compare(groups)
            check.check_types()
            return check.faults.report(check.facts)

    def test_clean(self):
        self.assertEqual(self.check(FACTS), [])

    def test_summary(self):
        with Tree(FACTS) as root:
            check = abc_facts.Check("g/top", root / "work")
            check.inventories = {"synthesis": {"base": inventory("base", "synthesis")}}
            check.faults.add(("param", "W"), "x", 1)
            check.statements.append(abc_facts.Statement("param", "param W", 1))
            check.evaluate()
            report = check.finish()
            log = (root / "work" / "facts.log").read_text().splitlines()
        self.assertEqual(
            report[-1],
            "abc: facts top: part xcvc1902-vsva2197-2MP-e-S, 5 pins and 2 parameters compared in"
            " 1 reading of 1 case (synthesis and simulation), 0 elaborations: 1 side,"
            " 1 contradicted",
        )
        self.assertEqual(log, report)

    def test_pin_direction(self):
        errors = self.check(FACTS.replace("count\tout", "count\tin"))
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(
            errors[0],
            r"^Error: g/top.facts:5: top pin count: count is an output in .*, not an input",
        )

    def test_pin_undeclared(self):
        errors = self.check(FACTS.replace("pin\tcount\tout\n", ""))
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(
            errors[0], r"^Error: g/top.facts: top pin count: a pin of the top in .* that no"
        )

    def test_pin_absent(self):
        errors = self.check(FACTS, pins={"count": None})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(
            "g/top.facts:5: top pin count: declares count, which the top lacks", errors[0]
        )

    def test_canonical_pins_added(self):
        # pins in the convention's names are declared like any other
        Pin = abc_facts.Pin
        added = {
            "ap_clk2x": Pin("ap_clk2x", "in", ()),
            "s_axis_bogus_tdata": Pin("s_axis_bogus_tdata", "in", ((7, 0),)),
            "s_axis_bogus_tvalid": Pin("s_axis_bogus_tvalid", "in", ()),
            "s_axis_bogus_tready": Pin("s_axis_bogus_tready", "out", ()),
            "s_axilite_AWPROT": Pin("s_axilite_AWPROT", "in", ((2, 0),)),
        }
        errors = self.check(FACTS, pins=added)
        self.assertEqual(
            sorted(e.split(": a pin of the top")[0] for e in errors),
            [f"Error: g/top.facts: top pin {n}" for n in sorted(added)],
        )

    def test_canonical_pins_dropped_or_renamed(self):
        Pin = abc_facts.Pin
        errors = self.check(
            FACTS.replace("clock\tap_clk\n", "clock\tap_clk\nreset\tap_rst_n\n"),
            pins={
                "s_axis_tdata": None,
                "s_axis_tvalid": None,
                "s_axis_tready": None,
                "s_axis_renamed_tdata": Pin("s_axis_renamed_tdata", "in", ((7, 0),)),
            },
        )
        self.assertEqual(len(errors), 3, errors)
        renamed, reset, stream = sorted(errors, key=lambda e: e.split(": ")[2])
        self.assertIn("g/top.facts: top pin s_axis_renamed_tdata: a pin of the top", renamed)
        self.assertIn("g/top.facts:4: top reset ap_rst_n: declares ap_rst_n, which", reset)
        self.assertIn("g/top.facts:5: top stream s_axis: declares s_axis_tdata, which", stream)
        self.assertIn("; declares s_axis_tvalid, which", stream)

    def test_stream_every_pin(self):
        errors = self.check(FACTS, pins={"s_axis_tdata": None, "s_axis_tready": None})
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(
            errors[0],
            r"g/top.facts:4: top stream s_axis: declares s_axis_tdata, which the top lacks .*;"
            r" declares s_axis_tready, which the top lacks",
        )

    def test_stream_direction(self):
        errors = self.check(FACTS.replace("s_axis\treceiver", "s_axis\ttransmitter"))
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top stream s_axis: s_axis_tdata is an input", errors[0])

    def test_bus_prefix(self):
        Pin = abc_facts.Pin
        lite = {
            f"s_axi_{s}": Pin(f"s_axi_{s}", d, ((4, 0),) if s.endswith("ADDR") else ())
            for s, d in abc_facts.AXILITE.items()
            if s not in ("AWPROT", "ARPROT", "WDATA", "WSTRB", "RDATA", "BRESP", "RRESP")
        }
        lite["s_axi_WDATA"] = Pin("s_axi_WDATA", "in", ((31, 0),))
        lite["s_axi_RDATA"] = Pin("s_axi_RDATA", "out", ((31, 0),))
        lite["s_axi_WSTRB"] = Pin("s_axi_WSTRB", "in", ((3, 0),))
        lite["s_axi_BRESP"] = Pin("s_axi_BRESP", "out", ((1, 0),))
        lite["s_axi_RRESP"] = Pin("s_axi_RRESP", "out", ((1, 0),))
        stated = FACTS.replace(
            "pin\tcount", "axilite\t-prefix s_axi\t-absent {AWPROT ARPROT}\npin\tcount"
        )
        self.assertEqual(self.check(stated, pins=lite), [])
        errors = self.check(FACTS, pins=lite)
        self.assertEqual(len(errors), 17, errors)
        narrow = dict(lite, s_axi_WSTRB=Pin("s_axi_WSTRB", "in", ((1, 0),)))
        errors = self.check(stated, pins=narrow)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top axilite s_axi: s_axi_WSTRB is 2 bits", errors[0])

    def test_protocol_width(self):
        wide = abc_facts.Pin("s_axis_tvalid", "in", ((1, 0),))
        errors = self.check(FACTS, pins={"s_axis_tvalid": wide})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top stream s_axis: s_axis_tvalid is 2 bits wide", errors[0])

    def test_case_width(self):
        errors = self.check(FACTS.replace("s_axis_tdata {8}", "s_axis_tdata {16}"))
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(errors[0], r"g/top.facts:6: top case base: s_axis_tdata is 8 bits wide")

    def test_tie(self):
        go = {"go": abc_facts.Pin("go", "in", ((1, 0),))}
        stated = FACTS + "pin\tgo\tin\t-tie {3}\n"
        self.assertEqual(self.check(stated, pins=go), [])
        errors = self.check(stated.replace("{3}", "{4}"), pins=go)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("g/top.facts:7: top pin go: its tie 4 does not fit its 2 bits", errors[0])

    def test_type(self):
        errors = self.check(FACTS.replace("W\t{int unsigned}", "W\tint"))
        self.assertEqual(len(errors), 1, errors)
        self.assertRegex(
            errors[0],
            r"g/top.facts:1: top param W: stated int, but the tools' readings leave int unsigned",
        )

    def test_parameter_absent(self):
        errors = self.check(
            FACTS.replace(
                "param\tS\tuntyped\t-default\n",
                "param\tS\tuntyped\t-default\nparam\tV\tbit\t-default\n",
            )
        )
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top param V: no parameter of the top", errors[0])

    def test_value_read_back(self):
        errors = self.check(FACTS, value=9)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top case base: W reads 9", errors[0])

    def test_vivado_against_xsim(self):
        with Tree(FACTS) as root:
            check = abc_facts.Check("g/top", root / "work")
            inv = inventory("base", "synthesis")
            inv.constants["W"].vivado = "32'b00000000000000000000000000001001"
            check.inventories = {"synthesis": {"base": inv}}
            check.compare({"synthesis": list(check.facts.cases)})
            errors = check.faults.report(check.facts)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top param W: Vivado reads", errors[0])


#: a top with a logic array C of K + 1 rows of two 4-bit elements, and the case's value
ARRAY = FACTS.replace(
    "pin\tcount\tout\n",
    "pin\tcount\tout\nparam\tK\t{int unsigned}\t-default\n"
    "param\tC\tlogic\t-packed {4}\t-dims {{1 + K} 2}\n",
).replace("{W {8}}", "{W {8} K {1} C {'{'{4'h3, 4'h5}, '{4'h0, 4'hf}}}}")
#: XSim's readings of C: its listing in decimal, the readout's rows in binary
C_LISTED = "'{3,5},'{0,15}"
C_ROWS = [
    ["BITS", "C", "0,0", "0011"],
    ["BITS", "C", "0,1", "0101"],
    ["BITS", "C", "1,0", "0000"],
    ["BITS", "C", "1,1", "1111"],
]


class Arrays(unittest.TestCase):
    """A bit or logic array read element by element: XSim's listing prints its elements in
    decimal, the simulation's readout in binary, and Vivado reads it as one sized binary,
    its first element first; each element and each extent is compared in both tools."""

    def inventory(self, case: str, view: str, vivado: str) -> "abc_facts.Inventory":
        inv = inventory(case, view)
        Constant = abc_facts.Constant
        inv.constants["K"] = Constant("K", "1", ((31, 0),), given=True, value=1)
        ranges = ((0, 1), (0, 1), (3, 0))
        exact = (("0011", "0101"), ("0000", "1111"))
        p = reader.Param("C", "logic", 4, packed=("4",), dims=("1 + K", "2"))
        value = abc_facts.shaped(abc_facts.typed_value(p, C_LISTED, exact), ranges[:2])
        inv.constants["C"] = Constant("C", C_LISTED, ranges, given=True, exact=exact, value=value)
        inv.typenames.update({"K": "int", "C": "logic[3:0]$[0:1][0:1]"})
        inv.signed.update({"K": False, "C": False})
        inv.evaluated["1 + K"] = 2
        if view == "synthesis":
            inv.constants["K"].vivado, inv.constants["K"].vivado_type = f"32'b{1:032b}", "string"
            inv.constants["C"].vivado, inv.constants["C"].vivado_type = vivado, "string"
        return inv

    def check(self, facts: str = ARRAY, vivado: str = "16'b0011010100001111") -> list[str]:
        with Tree(facts) as root:
            check = abc_facts.Check("g/top", root / "work")
            groups = {view: list(check.facts.cases) for view in ("synthesis", "simulation")}
            check.inventories = {
                view: {c.name: self.inventory(c.name, view, vivado) for c in cases}
                for view, cases in groups.items()
            }
            check.compare(groups)
            check.check_types()
            return check.faults.report(check.facts)

    def test_read_out_in_binary(self):
        with Tree(ARRAY) as root:
            facts = abc_facts.Check("g/top", root / "work").facts
        body = "\n".join(abc_facts.readout(facts))
        self.assertIn(
            'foreach (dut.C[i0, i1]) $display("READ\\tBITS\\tC\\t%0d,%0d\\t%b"'
            ", i0, i1, dut.C[i0][i1]);",
            body,
        )

    def test_readings_by_element(self):
        with Tree(ARRAY) as root:
            facts = abc_facts.Check("g/top", root / "work").facts
        inv = abc_facts.Inventory("base", "simulation", "simulation")
        rows = C_ROWS + [["TYPENAME", n, "<>"] for n in ("W", "S", "K", "C")]
        self.assertIsNone(abc_facts.readings(facts, rows, inv))
        read = inv.constants.get("C", abc_facts.Constant("C"))
        self.assertEqual(read.exact, (("0011", "0101"), ("0000", "1111")))

    def test_value_from_the_bits(self):
        p = reader.Param("C", "logic", 4, packed=("4",), dims=("1 + K", "2"))
        exact = (("0011", "0101"), ("0000", "1x1z"))
        self.assertEqual(abc_facts.typed_value(p, "'{3,5},'{0,10}", exact), ((3, 5), (0, "1x1z")))

    def test_clean(self):
        self.assertEqual(self.check(), [])

    def test_a_wrong_element(self):
        errors = self.check(ARRAY.replace("4'hf}}}", "4'he}}}"))
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top case base: C reads ((3, 5), (0, 15)) in s", errors[0])
        self.assertIn("the case gives ((3, 5), (0, 14))", errors[0])

    def test_a_wrong_extent(self):
        errors = self.check(ARRAY.replace("-dims {{1 + K} 2}", "-dims {{1 + K} 3}"))
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top param C: XSim reads ranges [(0, 1), (0, 1), (3, 0)]", errors[0])
        self.assertIn("the facts say [(0, 1), (0, 2)]", errors[0])

    def test_vivado_extent(self):
        errors = self.check(vivado="12'b001101010000")
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(
            "top param C: Vivado reads 12 bits in synthesis case base, where XSim reads 4 "
            "elements of 4 bits",
            errors[0],
        )

    def test_vivado_element(self):
        errors = self.check(vivado="16'b0011010100001110")
        self.assertEqual(len(errors), 1, errors)
        self.assertIn('top param C: Vivado reads "16\'b0011010100001110", XSim', errors[0])


CLOCKLESS = """\
param\tW\t{int unsigned}
stream\ts_axis\treceiver
stream\tm_axis\ttransmitter
pin\tlen\tin\t-tie {0}
case\tbase\t{W {8}}\t-widths {s_axis_tdata {8}}
"""


class Clockless(unittest.TestCase):
    """A clockless top's pins are compared as any other's: each pin the tools list
    belongs to a line, and a clock pin is none of a clockless top's."""

    def check(self, pins: dict) -> list[str]:
        Pin = abc_facts.Pin
        listed = {
            "s_axis_tdata": Pin("s_axis_tdata", "in", ((7, 0),)),
            "s_axis_tvalid": Pin("s_axis_tvalid", "in", ()),
            "s_axis_tready": Pin("s_axis_tready", "out", ()),
            "m_axis_tdata": Pin("m_axis_tdata", "out", ((7, 0),)),
            "m_axis_tvalid": Pin("m_axis_tvalid", "out", ()),
            "m_axis_tready": Pin("m_axis_tready", "in", ()),
            "len": Pin("len", "in", ((3, 0),)),
        } | pins
        with Tree(CLOCKLESS) as root:
            try:
                check = abc_facts.Check("g/top", root / "work")
            except reader.Refusal as refusal:
                return [f"Error: {refusal}"]
            for view in ("synthesis", "simulation"):
                inv = inventory("base", view, pins={n: None for n in ("ap_clk", "count")})
                inv.pins = {n: p for n, p in listed.items() if p is not None}
                inv.constants.pop("S")
                if inv.vivado_pins is not None:
                    inv.vivado_pins = dict(inv.pins)
                check.inventories[view] = {"base": inv}
            check.compare({v: list(check.facts.cases) for v in check.inventories})
            return check.faults.report(check.facts)

    def test_clean(self):
        self.assertEqual(self.check({}), [])

    def test_a_clock_pin_belongs_to_no_line(self):
        errors = self.check({"ap_clk": abc_facts.Pin("ap_clk", "in", ())})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top pin ap_clk: a pin of the top in", errors[0])


class Main(unittest.TestCase):
    def test_incomplete(self):
        # a tool that cannot be started leaves the check incomplete: no Error line, and
        # an exit status that is not 0
        with Tree(FACTS) as root:
            out = io.StringIO()
            with (
                mock.patch.object(
                    abc_facts.subprocess, "run", side_effect=FileNotFoundError("xvlog")
                ),
                contextlib.redirect_stdout(out),
            ):
                status = abc_facts.main(["check", "g/top", str(root / "work")])
            log = (root / "work" / "facts.log").read_text().splitlines()
        self.assertEqual(status, 1)
        self.assertNotRegex(out.getvalue(), r"(?mi)^(error|fatal): ")
        self.assertIn("abc: facts top: the check did not complete: ", out.getvalue())
        self.assertTrue(log[-1].startswith("abc: facts top: the check did not complete: "))

    def test_refused_file_kept_in_its_log(self):
        # a facts file the reader refuses: its one Error line, naming the file and line,
        # goes to the output the runner counts and to facts.log, where it is kept
        with Tree(FACTS.replace("{W {8}}", "{W=8}")) as root:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = abc_facts.main(["check", "g/top", str(root / "work")])
            log = root / "work" / "facts.log"
            kept = log.read_text().splitlines() if log.is_file() else []
        self.assertEqual(status, 0)
        printed = out.getvalue().splitlines()
        self.assertEqual(len(printed), 1)
        self.assertRegex(
            printed[0], r"^Error: facts of g/top: .*top\.facts:\d+: case base: \{W=8\}"
        )
        self.assertEqual(kept, printed)

    def test_an_unexpected_error_keeps_its_traceback(self):
        # only the reader's refusals of a facts file are printed alone
        with Tree(FACTS) as root:
            unexpected = ValueError("from a helper")
            with (
                mock.patch.object(reader, "facts", side_effect=unexpected),
                self.assertRaises(ValueError) as raised,
            ):
                abc_facts.main(["check", "g/top", str(root / "work")])
        self.assertIs(raised.exception, unexpected)

    def test_one_line_per_fact(self):
        faults = abc_facts.Faults()
        faults.add(("param", "R"), "a", 3)
        faults.add(("param", "R"), "b")
        faults.add(("param", "R"), "a")
        faults.add(("pin", "x"), "c")
        facts = reader.Facts("t", Path("/x/t.facts"), (), (), (), ())
        self.assertEqual(
            faults.report(facts),
            ["Error: /x/t.facts:3: t param R: a; b", "Error: /x/t.facts: t pin x: c"],
        )


# ---------------------------------------------------------------------------
# The check run whole, the tools replaced by abc_facts_fake.py

FAKE = HERE / "abc_facts_fake.py"

#: a model's common part: a top with a clock and one output, its source `top.sv`
MODEL = """\
FILE = "top.sv"


def pins(p):
    return {"ap_clk": ("in", []), "y": ("out", [])}


def census(p):
    return ([("y_i", "RTL_GATE", "RTL_GATE", "0")], 0, [])


"""
#: the facts of those pins
PINS = "clock\tap_clk\npin\ty\tout\n"


@dataclass
class Result:
    """A check's run: its exit status, what it printed, its records, its tools' logs."""

    status: int
    printed: list[str]
    statements: dict | None
    manifest: dict | None
    logs: dict[str, str]

    @property
    def errors(self) -> list[str]:
        return [line for line in self.printed if line.startswith("Error:")]

    def side(self, subject: str, name: str) -> dict:
        """A side of a statement, by the statement's subject and the side's name."""
        for s in (self.statements or {}).get("statements", []):
            for side in s["sides"]:
                if s["subject"] == subject and side["name"] == name:
                    return side
        found = [
            f"{s['subject']}: {side['name']}"
            for s in (self.statements or {}).get("statements", [])
            for side in s["sides"]
        ]
        raise LookupError(f"no side {subject}: {name} among {found}")

    def status_of(self, subject: str, name: str) -> str:
        return self.side(subject, name)["status"]

    def bound(self, name: str) -> set[str]:
        """Every text a point bound the parameter to."""
        return {
            e["point"]["binding"][name]
            for e in (self.statements or {}).get("elaborations", {}).values()
            if name in e["point"]["binding"]
        }

    def outcomes(self, subject: str, name: str) -> list[str]:
        """The outcome of each witness of a side, by its point."""
        found = (self.statements or {}).get("elaborations", {})
        return [found[w["point"]]["outcome"]["kind"] for w in self.side(subject, name)["witnesses"]]


class Fake:
    """Tools that answer from a model (abc_facts_fake.py): a temporary rtl/ tree with a
    top's .abc, sources and .facts as the reader's root, the tools on PATH."""

    def __init__(
        self,
        facts: str,
        model: str,
        abc: str = "read_sv top.sv\n",
        release: str = "2024.2",
        **files: str,
    ):
        self.facts, self.model, self.abc, self.release, self.files = (
            facts,
            model,
            abc,
            release,
            files,
        )

    def run(self) -> Result:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve() / "rtl"
            (root / "g").mkdir(parents=True)
            tools = Path(d).resolve() / "bin"
            tools.mkdir()
            for tool in ("xvlog", "xvhdl", "xelab", "xsim", "vivado"):
                path = tools / tool
                path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" {tool} "$@"\n')
                path.chmod(0o755)
            (root / "g/top.abc").write_text(self.abc)
            (root / "g/top.sv").write_text("module top;\nendmodule\n")
            (root / "g/top.facts").write_text(textwrap.dedent(self.facts))
            for name, text in self.files.items():
                path = root / "g" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(text))
            model = Path(d).resolve() / "model.py"
            model.write_text(MODEL + textwrap.dedent(self.model))
            env = {
                "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}",
                "ABC_FAKE_MODEL": str(model),
                "ABC_FAKE_RELEASE": self.release,
                "ABC_FACTS_JOBS": "4",
            }
            work = root / "work"
            out = io.StringIO()
            with (
                mock.patch.object(reader, "ROOT", root),
                mock.patch.dict(os.environ, env),
                contextlib.redirect_stdout(out),
            ):
                status = abc_facts.main(["check", "g/top", str(work)])

            def load(name: str) -> dict | None:
                path = work / name
                return json.loads(path.read_text()) if path.is_file() else None

            logs = {p.name: p.read_text() for p in sorted((work / "logs").glob("*.log"))}
            return Result(
                status,
                out.getvalue().splitlines(),
                load("statements.json"),
                load("manifest.json"),
                logs,
            )


def check(facts: str, model: str, **kw) -> Result:
    return Fake(facts, model, **kw).run()


#: a top that accepts W of 2, 4 and 8 alone
PAIR = """\
PARAMS = {"W": ("int unsigned", None)}


def check(p, tool, view, units, sources):
    return [] if p["W"] in (2, 4, 8) else [("error", "W is not supported.")]
"""


def accepting(low: int, high: int) -> str:
    """A model of a top that accepts W from low to high."""
    return f"""\
PARAMS = {{"W": ("int unsigned", None)}}


def check(p, tool, view, units, sources):
    return [] if {low} <= p["W"] <= {high} else [("error", "W is out of its range.")]
"""


class Domains(unittest.TestCase):
    """A stated domain, both ways: each bound accepted at its value and refused just
    beyond it, each against its control, the anchor normalised as the point is."""

    def test_a_pair_witnessed_with_a_hole_inside(self):
        # 2 and 4 accepted, 1 and 5 refused: both sides witnessed, and nothing about 3
        r = check(PINS + "param\tW\t{int unsigned}\t-min 2 -max 4\ncase\tbase\t{W {2}}\n", PAIR)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("param W", "-min 2"), "witnessed")
        self.assertEqual(r.status_of("param W", "-max 4"), "witnessed")
        self.assertEqual(
            [w["role"] for w in r.side("param W", "-max 4")["witnesses"]],
            ["at 4", "at 4", "above, at 5", "above, at 5"],
        )
        self.assertEqual(r.bound("W"), {"1", "2", "4", "5"})

    def test_too_wide(self):
        # the module refuses 1: the stated -min 1 is contradicted, its control accepted
        r = check(PINS + "param\tW\t{int unsigned}\t-min 1 -max 4\ncase\tbase\t{W {2}}\n", PAIR)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param W", "-min 1"), "contradicted")
        self.assertEqual(r.status_of("param W", "-max 4"), "witnessed")

    def test_too_narrow(self):
        # the module accepts 5: the stated -max 4 is contradicted
        r = check(
            PINS + "param\tW\t{int unsigned}\t-min 2 -max 4\ncase\tbase\t{W {2}}\n",
            accepting(2, 8),
        )
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param W", "-max 4"), "contradicted")
        self.assertEqual(r.status_of("param W", "-min 2"), "witnessed")

    def test_a_hole_stated(self):
        # -values and -pow2 state the hole the module has
        r = check(PINS + "param\tW\t{int unsigned}\t-values {2 4 8}\ncase\tbase\t{W {2}}\n", PAIR)
        self.assertEqual(r.errors, [])
        for side in ("member 2", "member 4", "member 8", "outside -values"):
            self.assertEqual(r.status_of("param W", side), "witnessed", side)
        r = check(
            PINS + "param\tW\t{int unsigned}\t-pow2 -min 2 -max 8\ncase\tbase\t{W {2}}\n", PAIR
        )
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("param W", "no power of two"), "witnessed")
        self.assertTrue({"3", "5", "9"} <= r.bound("W"), r.bound("W"))

    def test_a_member_refused(self):
        # a set stated with the hole inside it: its member 3 is refused
        r = check(PINS + "param\tW\t{int unsigned}\t-values {2 3 4 8}\ncase\tbase\t{W {2}}\n", PAIR)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param W", "member 3"), "contradicted")

    def test_a_power_of_two_the_module_does_not_need(self):
        r = check(
            PINS + "param\tW\t{int unsigned}\t-pow2 -min 2 -max 8\ncase\tbase\t{W {2}}\n",
            accepting(2, 8),
        )
        self.assertEqual(r.status_of("param W", "no power of two"), "contradicted")

    def test_a_key_generated_per_point(self):
        # a generated key: the top accepts W where it equals the key its -generate
        # writes; each point generates its own key, so 1 and 3 are accepted
        gen = """\
            import os, pathlib
            w = dict(f.split("=", 1) for f in os.environ["ABC_GENERICS"].split())["W"]
            pathlib.Path("key.sv").write_text(f"package key;\\n// KEY={w}\\nendpackage\\n")
            """
        model = """\
            import re
            from pathlib import Path
            PARAMS = {"W": ("int unsigned", None)}


            def check(p, tool, view, units, sources):
                key = [s for s in sources if s.endswith("/key.sv")]
                found = re.search(r"KEY=(\\d+)", Path(key[0]).read_text()) if key else None
                if found is None or int(found.group(1)) != p["W"]:
                    return [("error", "W does not match the generated key.")]
                return []
            """
        facts = (
            PINS + "param\tW\t{int unsigned}\t-min 2 -max 2\n"
            "case\tbase\t{W {2}}\t-generate {@python@ @src@/gen.py}\n"
        )
        r = check(facts, model, **{"gen.py": gen})
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param W", "-min 2"), "contradicted")
        self.assertEqual(r.status_of("param W", "-max 2"), "contradicted")

    def test_a_default_that_follows_another(self):
        # Q defaults to P; the module refuses Q above 2, not P: bound explicitly at the
        # anchor's value, Q stays 2 where P moves to 3, and P's -max 2 is contradicted
        model = """\
            PARAMS = {"P": ("int unsigned", None), "Q": ("int unsigned", lambda v: v["P"])}


            def check(p, tool, view, units, sources):
                return [("error", "Q is above 2.")] if p["Q"] > 2 else []
            """
        facts = (
            PINS + "param\tP\t{int unsigned}\t-max 2\nparam\tQ\t{int unsigned}\t-default\n"
            "case\tbase\t{P {2}}\n"
        )
        r = check(facts, model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param P", "-max 2"), "contradicted")
        self.assertEqual(r.bound("Q"), {"2"})

    def test_a_filled_array_its_control_refuses(self):
        # A's entries must differ; the fill moving D makes them equal, in the witness and
        # its control alike: the control refused, the side decides nothing
        model = """\
            PARAMS = {
                "D": ("int unsigned", None),
                "A": ("int unsigned", None, lambda v: v["D"]),
            }


            def check(p, tool, view, units, sources):
                a = p["A"]
                if len(a) != p["D"]:
                    return [("id", "VRFC 10-9564", "an assignment pattern of the wrong size")]
                return [] if len(set(a)) == len(a) else [("error", "A has equal entries.")]
            """
        facts = (
            PINS + "param\tD\t{int unsigned}\t-max 2\nparam\tA\t{int unsigned}\t-dims {D}\n"
            "case\tbase\t{D {2} A {'{1, 2}}}\n"
        )
        r = check(facts, model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param D", "-max 2"), "incomplete")
        self.assertIn("'{default: 1}", r.bound("A"))

    def test_a_missing_unit_decides_no_domain(self):
        model = """\
            PARAMS = {"W": ("int unsigned", None)}


            def units(p):
                return ["nowhere"] if p["W"] < 2 else []


            def check(p, tool, view, units, sources):
                return []
            """
        r = check(PINS + "param\tW\t{int unsigned}\t-min 2\ncase\tbase\t{W {2}}\n", model)
        self.assertEqual(r.status_of("param W", "-min 2"), "incomplete")
        self.assertEqual(r.outcomes("param W", "-min 2")[-1], "missing")

    def test_a_crash_decides_nothing(self):
        # XSim crashes on VERSION 4 (as 2024.2 did before the dot product's cast)
        model = """\
            PARAMS = {"V": ("int unsigned", None)}


            def check(p, tool, view, units, sources):
                if p["V"] in (1, 2, 3):
                    return []
                if tool == "xsim":
                    return [("id", "XSIM 43-3316", "Signal SIGSEGV received.")]
                return [("error", "V is no version.")]
            """
        r = check(PINS + "param\tV\t{int unsigned}\t-values {1 2 3}\ncase\tbase\t{V {1}}\n", model)
        self.assertEqual(r.status_of("param V", "outside -values"), "incomplete")
        self.assertTrue(r.errors)

    def test_a_licence_or_capacity_failure_decides_nothing(self):
        for line in (
            ("Common 17-345", "A valid license was not found for feature 'Synthesis'."),
            ("Synth 8-9999", "out of memory"),
        ):
            with self.subTest(line=line):
                model = f"""\
                    PARAMS = {{"W": ("int unsigned", None)}}


                    def check(p, tool, view, units, sources):
                        if p["W"] < 2:
                            return [("error", "W is below 2."), ("id", *{line!r})]
                        return []
                    """
                r = check(PINS + "param\tW\t{int unsigned}\t-min 2\ncase\tbase\t{W {2}}\n", model)
                self.assertTrue(r.errors)
                self.assertEqual(r.status_of("param W", "-min 2"), "incomplete")

    def test_an_abort_after_an_event_decides_nothing(self):
        # XSim aborts after the event; Vivado refuses
        model = """\
            PARAMS = {"W": ("int unsigned", None)}


            def check(p, tool, view, units, sources):
                if p["W"] >= 2:
                    return []
                if tool == "xsim":
                    return [("error", "W is below 2."), ("abort", "crash")]
                return [("error", "W is below 2.")]
            """
        r = check(PINS + "param\tW\t{int unsigned}\t-min 2\ncase\tbase\t{W {2}}\n", model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param W", "-min 2"), "incomplete")


#: a top that accepts P 1 only beside Q 1, in both views
EITHER = """\
PARAMS = {"P": ("bit", 0), "Q": ("bit", 0)}


def check(p, tool, view, units, sources):
    return [] if not p["P"] or p["Q"] else [("error", "P needs Q.")]
"""


class Defaults(unittest.TestCase):
    """-synthesis, a default and its absence."""

    def test_synthesis_value_refused_in_simulation_too(self):
        facts = (
            PINS + "param\tP\tbit\t-default -synthesis {0}\nparam\tQ\tbit\t-default\n"
            "case\tbase\t{P {0} Q {0}}\n"
        )
        r = check(facts, EITHER)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("param P", "-synthesis {0}"), "contradicted")

    def test_simulation_only_value(self):
        model = """\
            PARAMS = {"G": ("bit", 0)}


            def check(p, tool, view, units, sources):
                return [("error", "G is a simulation model.")] if p["G"] and tool == "vivado" else []
            """
        r = check(PINS + "param\tG\tbit\t-default -synthesis {0}\ncase\tbase\t{G {0}}\n", model)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("param G", "-synthesis {0}"), "witnessed")

    def test_a_default_its_own_check_refuses(self):
        model = """\
            PARAMS = {"P": ("bit", 1)}


            def check(p, tool, view, units, sources):
                return [("error", "P is 1.")] if p["P"] else []
            """
        r = check(PINS + "param\tP\tbit\t-default\ncase\tbase\t{P {0}}\n", model)
        self.assertEqual(r.status_of("param P", "-default"), "incomplete")

    def test_no_default(self):
        r = check(PINS + "param\tW\t{int unsigned}\ncase\tbase\t{W {2}}\n", PAIR)
        self.assertEqual(r.status_of("param W", "no default"), "witnessed")
        r = check(PINS + "param\tP\tbit\ncase\tbase\t{P {0}}\n", EITHER.replace("Q", "R"))
        self.assertEqual(r.status_of("param P", "no default"), "contradicted")


#: a top whose C must be a multiple of PE (thresholding's guard)
MULTIPLE = """\
PARAMS = {"C": ("int unsigned", None), "PE": ("int unsigned", None), "R": ("string", "a")}


def check(p, tool, view, units, sources):
    return [] if p["C"] % p["PE"] == 0 else [("error", "C is no multiple of PE.")]
"""
TIE_FACTS = (
    PINS
    + "param\tC\t{int unsigned}\nparam\tPE\t{int unsigned}\nparam\tR\tstring\t-default\n"
    + "case\tbase\t{C {8} PE {4}}\n"
)


class Ties(unittest.TestCase):
    """A tie from its anchor: together accepted, alone refused, each partner needed."""

    def test_a_true_tie(self):
        r = check(TIE_FACTS + "tie\tC\t{6}\t-with {PE {3}}\t-from base\n", MULTIPLE)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("tie C {6}", "together"), "witnessed")
        self.assertEqual(r.status_of("tie C {6}", "alone"), "witnessed")

    def test_alone_accepted(self):
        # thresholding's C 16 with PE 8: C 16 is a multiple of PE 4 as well
        r = check(TIE_FACTS + "tie\tC\t{16}\t-with {PE {8}}\t-from base\n", MULTIPLE)
        self.assertEqual(r.status_of("tie C {16}", "alone"), "contradicted")

    def test_a_wrong_partner(self):
        r = check(TIE_FACTS + 'tie\tC\t{6}\t-with {R {"b"}}\t-from base\n', MULTIPLE)
        self.assertEqual(r.status_of("tie C {6}", "together"), "contradicted")

    def test_a_partner_not_needed(self):
        r = check(TIE_FACTS + 'tie\tC\t{6}\t-with {PE {3} R {"b"}}\t-from base\n', MULTIPLE)
        self.assertEqual(r.status_of("tie C {6}", "together"), "witnessed")
        self.assertEqual(r.status_of("tie C {6}", "single omissions"), "contradicted")


#: a top that refuses V 1 with the message `message`, a $fatal in a generate scope
#: of an instance named W, in a file named W.sv
def refusing(message: str, form: str = "fatal", name: str = "V") -> str:
    return f"""\
FILE = "W.sv"
SCOPE = ".W"
PARAMS = {{"{name}": ("int unsigned", 0), "W": ("int unsigned", 0)}}


def check(p, tool, view, units, sources):
    return [({form!r}, {message!r})] if p["{name}"] == 1 else []
"""


def refused_facts(name: str = "V", mentions: str = "") -> str:
    return (
        PINS + f"param\t{name}\t{{int unsigned}}\t-default\nparam\tW\t{{int unsigned}}\t-default\n"
        f"case\tok\t{{{name} {{0}}}}\n"
        f"case\tbad\t{{{name} {{1}}}}\t-from ok\t-refused"
        + (f"\t-mentions {mentions}" if mentions else "")
        + "\n"
    )


class Mentions(unittest.TestCase):
    """A refusal-only case, and the weakened diagnostic claim: its message mentions the
    parameter, read from the payload alone."""

    ABC = "read_sv top.sv\nread_sv W.sv\n"

    def run_check(self, facts: str, model: str, **files: str) -> Result:
        files = {"W.sv": "module W;\nendmodule\n", "P.sv": "module P;\nendmodule\n"} | files
        abc = "read_sv top.sv\nread_sv W.sv\nread_sv P.sv\n"
        return check(facts, model, abc=abc, **files)

    def test_the_parameter_named(self):
        r = self.run_check(refused_facts(mentions="V"), refusing("%m: V must be zero."))
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case bad", "V {1} refused"), "witnessed")
        self.assertEqual(r.status_of("case bad", "mentions V"), "witnessed")

    def test_another_parameter_named_by_the_file_and_the_instance(self):
        r = self.run_check(refused_facts(mentions="W"), refusing("%m: V must be zero."))
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case bad", "V {1} refused"), "witnessed")
        self.assertEqual(r.status_of("case bad", "mentions W"), "contradicted")

    def test_a_name_inside_a_word_or_a_location(self):
        # a location only: XSim's `File .../P.sv, line 4: $error : Payload is invalid.`
        model = refusing("Payload is invalid.", "error", "P").replace("W.sv", "P.sv")
        r = self.run_check(refused_facts("P", mentions="P"), model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case bad", "P {1} refused"), "witnessed")
        self.assertEqual(r.status_of("case bad", "mentions P"), "contradicted")

    def test_a_display_line_is_no_refusal(self):
        # a display line: a line printed at the step that begins `Error:` is no event
        model = refusing("Error: P diagnostic reporting is enabled.", "display", "P")
        r = self.run_check(refused_facts("P"), model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case bad", "P {1} refused"), "contradicted")

    def test_a_childs_message_that_mentions_it(self):
        model = refusing("Q is zero (P selects this component).", "error", "P")
        r = self.run_check(refused_facts("P", mentions="P"), model)
        self.assertEqual(r.status_of("case bad", "mentions P"), "witnessed")

    def test_the_childs_own_parameter(self):
        # the column buffer's depth: the child names its D, not WIN_D
        model = refusing("colbuf_window: D of 3 is below 4.", "error", "WIN_D")
        r = self.run_check(refused_facts("WIN_D", mentions="WIN_D"), model)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case bad", "mentions WIN_D"), "contradicted")
        r = self.run_check(refused_facts("WIN_D"), model)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case bad", "WIN_D {1} refused"), "witnessed")

    def test_an_initial_check_at_the_step(self):
        r = self.run_check(refused_facts(mentions="V"), refusing("%m: V must be zero.", "initial"))
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case bad", "mentions V"), "witnessed")

    def test_an_unknown_release_separates_no_payload(self):
        r = Fake(
            refused_facts(mentions="V"),
            refusing("V must be zero."),
            abc="read_sv top.sv\nread_sv W.sv\n",
            release="2027.1",
            **{"W.sv": "module W;\nendmodule\n"},
        ).run()
        self.assertEqual(r.status_of("case bad", "V {1} refused"), "witnessed")
        self.assertEqual(r.status_of("case bad", "mentions V"), "incomplete")


#: a top with an option `comp` whose leaf `add_multi_comp` it instantiates
LACKS_ABC = "import -option comp comp\nread_sv top.sv\n"
LACKS_FILES = {"comp.abc": "read_sv comp.sv\n", "comp.sv": "module add_multi_comp;\nendmodule\n"}


def lacking(also: str = "") -> str:
    return f"""\
PARAMS = {{"W": ("int unsigned", 1)}}


def units(p):
    return ["add_multi_comp"]


def check(p, tool, view, units, sources):
    return {also or "[]"} if "add_multi_comp" not in units else []
"""


class VhdlAssertions(unittest.TestCase):
    """A VHDL assertion of error or failure severity refuses at XSim's step; Vivado's RTL
    elaboration reports none (2024.2 and 2026.1)."""

    def model(self, severity: str) -> str:
        return f"""\
PARAMS = {{"V": ("int unsigned", 0)}}


def check(p, tool, view, units, sources):
    return [("vhdl", {severity!r}, "add_multi_comp: no schedule of V in the strict index")] if p["V"] else []
"""

    def test_refused_at_the_step(self):
        for severity in ("failure", "error"):
            with self.subTest(severity=severity):
                facts = (
                    PINS + "param\tV\t{int unsigned}\t-default\ncase\tok\t{V {0}}\n"
                    "case\tmiss\t{V {1}}\t-from ok\t-refused\t-mentions V\t-tools {xsim}\n"
                )
                r = check(facts, self.model(severity))
                self.assertEqual(r.errors, [])
                self.assertEqual(r.status_of("case miss", "mentions V"), "witnessed")

    def test_a_strict_index_missed(self):
        # a case that claims its cache, the index emptied: XSim refuses it
        facts = PINS + "param\tV\t{int unsigned}\t-default\ncase\tcached\t{V {1}}\n"
        r = check(facts, self.model("failure"))
        self.assertTrue(r.errors)
        self.assertEqual(
            r.status_of("case cached", "accepted by XSim in simulation"), "contradicted"
        )
        self.assertEqual(r.status_of("case cached", "accepted by Vivado in synthesis"), "witnessed")


class Lacks(unittest.TestCase):
    """-lacks: at the parent's binding, the parent accepted with the option and the case
    without it missing exactly the units named."""

    def facts(self, units: str) -> str:
        return (
            PINS + "param\tW\t{int unsigned}\t-default\ncase\tbase\t{W {1}}\t-options {comp}\n"
            f"case\twithheld\t{{}}\t-from base\t-options {{}}\t-lacks {{{units}}}"
            "\t-tools {vivado}\n"
        )

    def test_the_unit_named(self):
        r = check(self.facts("add_multi_comp"), lacking(), abc=LACKS_ABC, **LACKS_FILES)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case withheld", "lacks add_multi_comp"), "witnessed")

    def test_another_unit_named(self):
        # compressor_withheld stated -lacks {compress_dotp}, missing add_multi_comp
        r = check(self.facts("compress_dotp"), lacking(), abc=LACKS_ABC, **LACKS_FILES)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case withheld", "lacks compress_dotp"), "contradicted")

    def test_another_unit_of_the_option_named(self):
        # the option also declares compress_dotp, which the design does not instantiate:
        # stated -lacks {compress_dotp}, the case lacks add_multi_comp alone
        files = {
            **LACKS_FILES,
            "comp.sv": "module add_multi_comp;\nendmodule\nmodule compress_dotp;\nendmodule\n",
        }
        r = check(self.facts("compress_dotp"), lacking(), abc=LACKS_ABC, **files)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case withheld", "lacks compress_dotp"), "contradicted")

    def test_a_unit_named_that_is_not_reported(self):
        # stated -lacks {add_multi_comp compress_dotp}, the case lacks add_multi_comp alone:
        # the other may not have been reached
        files = {
            **LACKS_FILES,
            "comp.sv": "module add_multi_comp;\nendmodule\nmodule compress_dotp;\nendmodule\n",
        }
        r = check(self.facts("add_multi_comp compress_dotp"), lacking(), abc=LACKS_ABC, **files)
        self.assertTrue(r.errors)
        self.assertEqual(
            r.status_of("case withheld", "lacks add_multi_comp compress_dotp"), "incomplete"
        )

    def test_another_error_beside_the_missing_unit(self):
        also = '[("id", "VRFC 10-2865", "an unbound port")]'
        r = check(self.facts("add_multi_comp"), lacking(also), abc=LACKS_ABC, **LACKS_FILES)
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case withheld", "lacks add_multi_comp"), "incomplete")


CLOCKLESS_FACTS = (
    "pin\ta\tin\npin\ty\tout\nparam\tW\t{int unsigned}\t-default\ncase\tbase\t{W {1}}\n"
)


def clockless(cells: str, loops: str = "[]", blackboxes: int = 0) -> str:
    return f"""\
PARAMS = {{"W": ("int unsigned", 1)}}


def pins(p):
    return {{"a": ("in", []), "y": ("out", [])}}


def check(p, tool, view, units, sources):
    return []


def census(p):
    return ({cells}, {blackboxes}, {loops})
"""


class Census(unittest.TestCase):
    """A top declared clockless: its synthesis cases' designs hold no state element and
    no combinational loop."""

    def test_wires_and_gates(self):
        r = check(CLOCKLESS_FACTS, clockless('[("y_i", "RTL_GATE", "RTL_GATE", "0")]'))
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("no clock line", "census of case base"), "witnessed")

    def test_a_register(self):
        # passthru_axi registered on an input it calls ap_clk
        r = check(CLOCKLESS_FACTS, clockless('[("q_reg", "RTL_REG", "RTL_REGISTER", "1")]'))
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("no clock line", "census of case base"), "contradicted")

    def test_a_latch_of_cross_coupled_gates(self):
        cells = '[("n1", "RTL_NOR", "RTL_GATE", "0"), ("n2", "RTL_NOR", "RTL_GATE", "0")]'
        r = check(CLOCKLESS_FACTS, clockless(cells, '["n1", "n2"]'))
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("no clock line", "census of case base"), "contradicted")

    def test_a_black_box(self):
        r = check(CLOCKLESS_FACTS, clockless("[]", blackboxes=1))
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("no clock line", "census of case base"), "incomplete")


#: a top with a stream in and out, its reset active high (a FIFO's `rst`)
RESET_FACTS = """\
clock\tap_clk
reset\tap_rst\t-active {}
stream\ts_axis\treceiver
stream\tm_axis\ttransmitter
param\tW\t{{int unsigned}}\t-default
case\tbase\t{{W {{8}}}}
"""
RESET_MODEL = """\
PARAMS = {"W": ("int unsigned", 8)}


def pins(p):
    return {
        "ap_clk": ("in", []),
        "ap_rst": ("in", []),
        "s_axis_tdata": ("in", [(7, 0)]),
        "s_axis_tvalid": ("in", []),
        "s_axis_tready": ("out", []),
        "m_axis_tdata": ("out", [(7, 0)]),
        "m_axis_tvalid": ("out", []),
        "m_axis_tready": ("in", []),
    }


def check(p, tool, view, units, sources):
    return []


def bench(active):
    # the top's reset is active high: asserted at 0, its outputs never clear
    if active == "1'b1":
        return "ABC_RESET\\tmoved\\t1\\t1\\t1"
    return "ABC_RESET\\tmoved\\t0\\t0\\t1"
"""


class Wiring(unittest.TestCase):
    """Stated wiring is reported unverified; a reset's level is attested by a bench."""

    def test_the_level_stated(self):
        r = check(RESET_FACTS.format("high"), RESET_MODEL)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("reset ap_rst", "-active high"), "witnessed")
        self.assertEqual(r.status_of("stream s_axis", "wiring"), "unverified")
        self.assertEqual(r.status_of("stream s_axis", "pin shape"), "witnessed")

    def test_the_other_level(self):
        r = check(RESET_FACTS.format("low"), RESET_MODEL)
        self.assertEqual(r.status_of("reset ap_rst", "-active low"), "contradicted")

    def test_ready_pins_swapped(self):
        # two receivers' ready pins swapped keep every width and direction
        facts = RESET_FACTS.format("high").replace(
            "stream\ts_axis\treceiver",
            "stream\ts_axis\treceiver\t-pins {tdata s_axis_tdata tvalid s_axis_tvalid "
            "tready s_axis_tready}",
        )
        r = check(facts, RESET_MODEL)
        self.assertEqual(r.status_of("stream s_axis", "pin shape"), "witnessed")
        self.assertEqual(r.status_of("stream s_axis", "wiring"), "unverified")


class Generated(unittest.TestCase):
    """A case's -generate run per point: its refusal of a binding is the design's."""

    GEN = """\
        import os, sys
        g = dict(f.split("=", 1) for f in os.environ["ABC_GENERICS"].split())
        if int(g.get("DEPTH", "4")) < 4:
            print(f"ABC_GENERATE_REFUSED: gen: the schedule has 4 stages, DEPTH is {g['DEPTH']}")
            sys.exit(1)
        """
    MODEL = """\
        PARAMS = {"DEPTH": ("int unsigned", None)}


        def check(p, tool, view, units, sources):
            return []
        """

    def test_the_positive_case_refused(self):
        facts = (
            PINS
            + "param\tDEPTH\t{int unsigned}\ncase\tfabric\t{DEPTH {1}}\t-generate {@python@ @src@/gen.py}\n"
        )
        r = check(facts, self.MODEL, **{"gen.py": self.GEN})
        self.assertTrue(r.errors)
        self.assertEqual(
            r.status_of("case fabric", "accepted by XSim in synthesis"), "contradicted"
        )

    def test_a_refusal_mentions_it(self):
        facts = (
            PINS + "param\tDEPTH\t{int unsigned}\n"
            "case\tfabric\t{DEPTH {4}}\t-generate {@python@ @src@/gen.py}\n"
            "case\tshallow\t{DEPTH {1}}\t-from fabric\t-refused\t-mentions DEPTH\n"
        )
        r = check(facts, self.MODEL, **{"gen.py": self.GEN})
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case shallow", "mentions DEPTH"), "witnessed")

    def test_a_crash_of_the_generator(self):
        facts = (
            PINS + "param\tDEPTH\t{int unsigned}\n"
            "case\tfabric\t{DEPTH {4}}\t-generate {@python@ -c {raise SystemExit(3)}}\n"
        )
        r = check(facts, self.MODEL)
        self.assertEqual(r.status_of("case fabric", "accepted by XSim in synthesis"), "incomplete")


class Strict(unittest.TestCase):
    """A strict index records the binding it was generated for: the point's own."""

    MODEL = Generated.MODEL
    FACTS = PINS + (
        "param\tDEPTH\t{int unsigned}\n"
        "case\tfabric\t{DEPTH {8}}\t-generate {@python@ @src@/gen.py}\n"
    )

    def gen(self, record: str) -> str:
        return (
            "import os\n"
            'g = dict(f.split("=", 1) for f in os.environ["ABC_GENERICS"].split())\n'
            f"open('x.idx', 'w').write('index\\n0\\nrecord ' + {record} + '\\n')\n"
        )

    def test_its_own_binding(self):
        r = check(
            self.FACTS,
            self.MODEL,
            **{"gen.py": self.gen("' '.join(f'{k}={v}' for k, v in sorted(g.items()))")},
        )
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("case fabric", "accepted by XSim in synthesis"), "witnessed")
        point = r.side("case fabric", "accepted by XSim in synthesis")["witnesses"][0]["point"]
        self.assertEqual(r.statements["elaborations"][point]["recorded"], {"x.idx": "DEPTH=8"})

    def test_an_index_frozen_at_another_binding(self):
        r = check(self.FACTS, self.MODEL, **{"gen.py": self.gen("'DEPTH=4'")})
        self.assertTrue(r.errors)
        self.assertEqual(r.status_of("case fabric", "accepted by XSim in synthesis"), "incomplete")


class Unstated(unittest.TestCase):
    """A guard the format cannot state, listed with the lines that enforce it."""

    def test_listed(self):
        facts = TIE_FACTS + "unstated\trelation\t{C PE}\t{top.sv:1}\t{C is a multiple of PE}\n"
        r = check(facts, MULTIPLE)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.status_of("unstated relation C PE", "listed"), "unstated")

    def test_a_site_that_is_none(self):
        facts = TIE_FACTS + "unstated\trelation\t{C PE}\t{top.sv:9 other.sv:1}\t{C by PE}\n"
        r = check(facts, MULTIPLE)
        self.assertEqual(r.status_of("unstated relation C PE", "listed"), "contradicted")


class Records(unittest.TestCase):
    """The records: each side's witnesses with their points, the manifest's counts."""

    def test_every_point_recorded(self):
        r = check(PINS + "param\tW\t{int unsigned}\t-min 2 -max 4\ncase\tbase\t{W {2}}\n", PAIR)
        elaborations = r.statements["elaborations"]
        for s in r.statements["statements"]:
            for side in s["sides"]:
                for w in side["witnesses"]:
                    self.assertIn(w["point"], elaborations, side)
        self.assertEqual(r.manifest["counts"]["elaborations"], len(elaborations))
        self.assertEqual(r.statements["releases"], ["2024.2"])
        point = elaborations[r.side("param W", "-min 2")["witnesses"][0]["point"]]["point"]
        self.assertEqual(
            sorted(point),
            ["absent", "bench", "binding", "generate", "options", "part", "tool", "view"],
        )

    def test_every_decided_side_names_its_points(self):
        # a side decided by the readings (a case's readings, a declaration, a pin shape)
        # names the readings it stands on, as every other decided side names its points
        r = check(PINS + "param\tW\t{int unsigned}\t-min 2 -max 4\ncase\tbase\t{W {2}}\n", PAIR)
        bare = [
            f"{s['subject']}: {side['name']}"
            for s in r.statements["statements"]
            for side in s["sides"]
            if side["status"] in ("witnessed", "contradicted") and not side["witnesses"]
        ]
        self.assertEqual(bare, [])
        readings = {w["point"] for w in r.side("case base", "readings")["witnesses"]}
        self.assertEqual(
            readings, {w["point"] for w in r.side("param W", "declaration")["witnesses"]}
        )
        self.assertEqual(len(readings), 3)

    def test_merged_worst_status(self):
        one = {
            "releases": ["2024.2"],
            "statements": [
                {
                    "subject": "s",
                    "kind": "domain",
                    "line": 1,
                    "sides": [{"name": "x", "status": "witnessed", "reason": ""}],
                }
            ],
        }
        two = {
            "releases": ["2026.1"],
            "statements": [
                {
                    "subject": "s",
                    "kind": "domain",
                    "line": 1,
                    "sides": [{"name": "x", "status": "incomplete", "reason": "r"}],
                }
            ],
        }
        merged = abc_facts.merge([one, two])
        self.assertEqual(merged["sides"][0]["status"], "incomplete")


if __name__ == "__main__":
    unittest.main()
