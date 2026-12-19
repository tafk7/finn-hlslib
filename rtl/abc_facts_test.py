#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of abc_facts.py without the tools: its readings of the tools' texts (as
XSim and Vivado 2024.2 print them), the canonical pins, the type table, and the
comparison of readings with a facts file, one Error line per contradicted fact.

Usage: python3 rtl/abc_facts_test.py [-v]
"""

import contextlib
import importlib.util
import io
import tempfile
import textwrap
import unittest
from dataclasses import replace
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
        rows = "\n".join(
            [
                "OWN\tNAME\t<r>",
                "OWN\tRAM_STYLE\t<>",
                "TYPE\td\tProperty  Type    Read-only  Value",
                "TYPE\td\tNAME      string  true       c",
                "TYPE\td\tRAM_STYLE string  false      auto",
                "VALUE\td\tRAM_STYLE\t<auto>",
                "TYPE\td\tU         string  false      32'b00000000000000000000000000000100",
                "TYPE\td\tY         int     false      3",
                "VALUE\td\tNAME\t<c>",
                "VALUE\td\tU\t<32'b00000000000000000000000000000100>",
                "VALUE\td\tY\t<3>",
                "PIN\td\tclk\tIN\t\t1",
                "PIN\td\tdat[0]\tOUT\tdat\t2",
                "PIN\td\tdat[1]\tOUT\tdat\t2",
            ]
        )
        properties, pins = abc_facts.vivado_rows(rows, ["d"])["d"]
        self.assertEqual(
            properties, {"U": ("string", "32'b00000000000000000000000000000100"), "Y": ("int", "3")}
        )
        properties, _ = abc_facts.vivado_rows(rows, ["d"], ["U", "RAM_STYLE"])["d"]
        self.assertEqual(properties["RAM_STYLE"], ("string", "auto"))
        self.assertEqual(pins["clk"], abc_facts.Pin("clk", "in", ()))
        self.assertEqual(pins["dat"].width, 2)

    def test_messages_by_design(self):
        log = "\n".join(
            [
                "Command: synth_design -rtl -top a -part p",
                (
                    "CRITICAL WARNING: [Synth 8-4445] could not open $readmem data file"
                    " 'x_threshs_0_0.dat'; please make sure the file is added"
                ),
                "Command: synth_design -rtl -top b -part p",
                "ERROR: [Synth 8-6058] Synth Error: refused [f.sv:3]",
            ]
        )
        found = abc_facts.designs_of(log)
        self.assertEqual(
            abc_facts.unopened_in(found["a"][0]), [("Synth 8-4445", "x_threshs_0_0.dat")]
        )
        self.assertTrue(abc_facts.SEVERE.match(found["b"][0]))

    def test_refusals(self):
        text = "INFO: x\nError: p_init: P=1 refused\nTime: 0 ps\n"
        self.assertEqual(abc_facts.simulation_refusals(text), ["Error: p_init: P=1 refused"])
        warn = "WARNING: [VRFC 10-2861] module 'p' does not have a parameter named Q [w.sv:1]"
        self.assertIn("VRFC 10-2861", abc_facts.first_lines(warn))


class Refusals(unittest.TestCase):
    """What refused a probe, as Vivado and XSim 2024.2 and 2026.1 print it: a top's
    own check ($error or $fatal, at elaboration or in an initial block; a VHDL
    assertion), a unit not found (a Verilog module, a VHDL entity), or another error."""

    CHECKS: ClassVar[list[str]] = [
        "ERROR: [Synth 8-6058] Synth Error: sv_error: A of 2 is above 1  [sv_error.sv:3]",
        "ERROR: [XSIM 43-4462] File sv_error.sv, line 3: $error : sv_error: A of %0d is above 1",
        "ERROR: [VRFC 10-8279] $fatal : sv_fatal: A of 2 is above 1 [sv_fatal.sv:3]",
    ]
    MISSING: ClassVar[list[tuple[str, str]]] = [
        ("ERROR: [Synth 8-439] module 'nowhere' not found [sv_missing.sv:3]", "nowhere"),
        (
            (
                "ERROR: [Synth 8-5826] no such design unit 'nowhere' in library 'work'"
                " [vhd_missing.vhdl:10]"
            ),
            "nowhere",
        ),
        (
            (
                "ERROR: [VRFC 10-2063] Module <nowhere> not found while processing module"
                " instance <bad.u> [sv_missing.sv:3]"
            ),
            "nowhere",
        ),
        (
            (
                "ERROR: [VRFC 10-2987] 'nowhere' is not compiled in library 'work'"
                " [vhd_missing.vhdl:10]"
            ),
            "nowhere",
        ),
    ]

    def test_classified(self):
        for line in self.CHECKS:
            with self.subTest(line=line):
                failed = "ERROR: [Synth 8-6156] failed synthesizing module 'top' [top.sv:1]"
                self.assertEqual(abc_facts.refusal(f"{failed}\n{line}\n"), ("check", line))
        for line, unit in self.MISSING:
            with self.subTest(line=line):
                self.assertEqual(abc_facts.refusal(line + "\n"), ("unresolved", line))
                self.assertEqual(abc_facts.unresolved_units(line), {unit})
        other = "ERROR: [VRFC 10-1775] range must be bounded by constant expressions [top.sv:4]"
        self.assertEqual(abc_facts.refusal(other), ("other", other))

    def test_checks_at_the_step(self):
        printed = (
            "Error: sv_initial: A of 2 is above 1\n"
            "Fatal: sv_initial_fatal: A of 2 is above 1\n"
            "Failure: vhd_failure: A is above 1\n"
            "ERROR: [XSIM 43-3225] Cannot find design unit work.x\n"
        )
        self.assertEqual(len(abc_facts.checks_at_step(printed)), 3)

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
            check.probes = 4
            check.faults.add(("param", "W"), "x", 1)
            report = check.finish()
            log = (root / "work" / "facts.log").read_text().splitlines()
        self.assertEqual(
            report[-1],
            "abc: facts top: part xcvc1902-vsva2197-2MP-e-S, 5 pins and 2 parameters compared in"
            " 1 reading of 1 case (synthesis and simulation), 4 probes: 1 fact contradicted",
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
    ["BITS", "case_base", "C", "0,0", "0011"],
    ["BITS", "case_base", "C", "0,1", "0101"],
    ["BITS", "case_base", "C", "1,0", "0000"],
    ["BITS", "case_base", "C", "1,1", "1111"],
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
        body = "\n".join(abc_facts.readout(facts, ["case_base"]))
        self.assertIn(
            'foreach (case_base.C[i0, i1]) $display("READ\\tBITS\\tcase_base\\tC\\t%0d,%0d\\t%b"'
            ", i0, i1, case_base.C[i0][i1]);",
            body,
        )

    def test_readings_by_element(self):
        with Tree(ARRAY) as root:
            facts = abc_facts.Check("g/top", root / "work").facts
        inv = abc_facts.Inventory("base", "simulation", "simulation")
        rows = C_ROWS + [["TYPENAME", "case_base", n, "<>"] for n in ("W", "S", "K", "C")]
        self.assertIsNone(abc_facts.readings(facts, rows, {"base": inv}))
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


#: a top that imports `ext` under the option `extra`
OPTIONS = {
    "abc": "import -option extra ext\nread_sv top.sv\n",
    "ext_abc": "read_sv ext.sv\n",
    "ext_sv": "",
}


def names(found) -> list[str]:
    return [Path(p).name for p, _ in found]


class Options(unittest.TestCase):
    """A case's readings take its selection of options; every probe takes every option;
    XSim analyses one closure per view, generated case and selection, each in a
    directory of its own."""

    NARROWED = FACTS.replace(
        "param\tW\t{int unsigned}",
        "param\tW\t{int unsigned}\t-values {8 16}\t-tied {S}\t-alone {16}",
    ).replace(
        "case\tbase\t{W {8}}\t-widths {s_axis_tdata {8}}",
        "case\tplain\t{W {8}}\t-options {}\ncase\tfull\t{W {8}}\t-from plain\t-options {extra}",
    )

    def ready(self, root: Path) -> "abc_facts.Check":
        check = abc_facts.Check("g/top", root / "work")
        for c in check.facts.cases:
            check.prepared[c.name] = check.prepare(c)
        return check

    def test_readings_take_the_case_selection(self):
        with Tree(self.NARROWED, **OPTIONS) as root:
            check = self.ready(root)
            plain, full = check.facts.cases
            self.assertEqual((plain.options, full.options), ((), ("extra",)))
            for view in ("simulation", "synthesis"):
                self.assertEqual(names(check.analysis(view, plain).sources), ["top.sv"])
                self.assertEqual(names(check.analysis(view, full).sources), ["ext.sv", "top.sv"])
            self.assertEqual(names(check.synthesis_sources(plain)), ["top.sv"])
            self.assertEqual(names(check.synthesis_sources(full)), ["ext.sv", "top.sv"])
            self.assertEqual(
                names(check.synthesis_sources(plain, every=True)), ["ext.sv", "top.sv"]
            )

    def test_every_probe_takes_every_option(self):
        """The base case is narrowed: no probe may lack the option's unit, so a refusal
        for want of it can count for no domain or tie."""
        with Tree(self.NARROWED, **OPTIONS) as root:
            check = self.ready(root)
            plain, full = check.facts.cases
            groups = {"synthesis": [plain, full], "simulation": [plain, full]}
            check.inventories = {
                v: {c.name: inventory(c.name, v) for c in (plain, full)} for v in groups
            }
            vivado, xsim = [], []

            def design(tools, directory, label, sources, *rest):
                vivado.append((label, names(sources)))
                return abc_facts.Design(False, [CHECK_VIVADO], True), ""

            def elaborate(analysis, label, instances, body=(), debug="off"):
                xsim.append((label, names(analysis.sources)))
                return False, "", ""

            def simulate(analysis, label, parameters):
                xsim.append((label, names(analysis.sources)))
                return "check", CHECK_XSIM_RUN

            with (
                mock.patch.object(abc_facts, "vivado_design", side_effect=design),
                mock.patch.object(
                    abc_facts.Analysis, "elaborate", autospec=True, side_effect=elaborate
                ),
                mock.patch.object(
                    abc_facts.Analysis, "simulate", autospec=True, side_effect=simulate
                ),
            ):
                check.vivado_probes(groups)
                check.xsim_probes(groups)
            labels = {label.split("_")[0] for label, _ in xsim}
            self.assertTrue({"omit", "domain", "tie"} <= labels, xsim)
            self.assertTrue(vivado, "no Vivado probe ran")
            for label, found in vivado + xsim:
                self.assertEqual(found, ["ext.sv", "top.sv"], label)

    def test_full_then_empty_without_generated_hdl(self):
        facts = FACTS.replace(
            "case\tbase\t{W {8}}\t-widths {s_axis_tdata {8}}",
            "case\tfull\t{W {8}}\t-options {extra}\ncase\tnone\t{W {8}}\t-from full\t-options {}",
        )
        with Tree(facts, **OPTIONS) as root:
            check = self.ready(root)
            full, none = check.facts.cases
            a, b = check.analysis("simulation", full), check.analysis("simulation", none)
            self.assertIsNot(a, b)
            self.assertEqual((a.name, b.name), ("simulation", "simulation-options"))
            self.assertNotEqual(a.dir, b.dir)
            self.assertEqual(
                (names(a.sources), names(b.sources)), (["ext.sv", "top.sv"], ["top.sv"])
            )
            self.assertIs(check.analysis("simulation", none, every=True), a)

    def test_generated_packages_keep_their_analyses(self):
        def writer(text: str) -> str:
            return f"@python@ -c {{import pathlib; pathlib.Path('pkg.sv').write_text('{text}')}}"

        facts = FACTS.replace(
            "case\tbase\t{W {8}}\t-widths {s_axis_tdata {8}}",
            f"case\tone\t{{W {{8}}}}\t-options {{}}\t-generate {{{writer('// one')}}}\n"
            f"case\ttwo\t{{W {{8}}}}\t-options {{}}\t-generate {{{writer('// two')}}}",
        )
        with Tree(facts, **OPTIONS) as root:
            check = self.ready(root)
            one, two = check.facts.cases
            a, b = check.analysis("simulation", one), check.analysis("simulation", two)
            self.assertEqual((a.name, b.name), ("simulation-one-options", "simulation-two-options"))
            self.assertNotEqual(a.dir, b.dir)
            for analysis, text in ((a, "// one"), (b, "// two")):
                (pkg, _), *rest = analysis.sources
                self.assertEqual((pkg.read_text(), names(rest)), (text, ["top.sv"]))

    def test_a_top_without_options(self):
        with Tree(FACTS) as root:
            check = self.ready(root)
            (base,) = check.facts.cases
            self.assertEqual((check.every, base.options), ((), ()))
            self.assertIs(
                check.analysis("simulation", base), check.analysis("simulation", base, True)
            )
            self.assertEqual(check.analysis("simulation", base).name, "simulation")
            self.assertEqual(check.notes, [])


#: a top with no check of its own whose option needs a leaf only its later case generates
TWO_CASES = """\
param\tA\t{int unsigned}\t-default\t-max 1\t-tied {B}\t-alone {1}
param\tB\t{int unsigned}\t-default
clock\tap_clk
pin\ty\tout
case\tplain\t{A {0} B {0}}\t-options {}
case\toptions\t{A {1} B {1}}\t-options {extra}\t-generate {@python@ -c {import pathlib; pathlib.Path('leaf.sv').write_text('')}}
"""
#: XSim's and Vivado's refusals of a unit they do not find, of a top's own check, and another
NOT_FOUND_XSIM = (
    "ERROR: [VRFC 10-2063] Module <leaf> not found while processing module instance <u> [ext.sv:2]"
)
NOT_FOUND_VIVADO = "ERROR: [Synth 8-439] module 'leaf' not found [ext.sv:2]"
CHECK_VIVADO = "ERROR: [Synth 8-6058] Synth Error: A of 2 is above 1  [top.sv:3]"
CHECK_XSIM_ELABORATION = "ERROR: [XSIM 43-4462] File top.sv, line 3: $error : A of %0d is above 1"
CHECK_XSIM_RUN = "Error: A of 2 is above 1"
OTHER = "ERROR: [VRFC 10-1775] range must be bounded by constant expressions [top.sv:4]"


class ProbeEvidence(unittest.TestCase):
    """A probe's refusal shows a domain or a tie only where the top's own check makes
    it (or, for -synthesis, where synthesis lacks a simulation-only unit of the top's
    closure): a unit missing otherwise, or an analysis that failed, is incomplete
    evidence, and any other refusal is no check of the top; each is a fault."""

    def probes(self, facts: str, vivado: str, xsim, abc: str = OPTIONS["abc"], **files) -> str:
        """The faults of the Vivado and XSim probes of a tree's facts, where every
        Vivado probe is refused with the line `vivado` and `xsim(label)` gives what each
        XSim tool prints: (whether it exits with 0, its transcript)."""
        files = {k: v for k, v in OPTIONS.items() if k != "abc"} | files
        with Tree(facts, abc, **files) as root:
            check = abc_facts.Check("g/top", root / "work")
            for c in check.facts.cases:
                check.prepared[c.name] = check.prepare(c)
            groups = {v: list(check.facts.cases) for v in ("synthesis", "simulation")}
            check.inventories = {
                v: {c.name: inventory(c.name, v) for c in cases} for v, cases in groups.items()
            }

            def design(*args, **kwargs):
                return abc_facts.Design(False, [vivado], True), ""

            with (
                mock.patch.object(abc_facts, "vivado_design", side_effect=design),
                mock.patch.object(
                    check.tools, "run", side_effect=lambda label, *a, **k: xsim(label)
                ),
            ):
                check.vivado_probes(groups)
                check.xsim_probes(groups)
            return "\n".join(check.faults.report(check.facts))

    @staticmethod
    def refusing(step: str, text: str, ok: bool = False):
        """XSim's tools: a domain or tie probe answered with `text` at `step` (xvlog,
        xelab or xsim), every other call accepted."""

        def xsim(label: str) -> tuple[bool, str]:
            if f"-{step}-" in label and ("-domain_" in label or "-tie_" in label):
                return ok, text + "\n"
            return True, ""

        return xsim

    def test_a_unit_only_a_later_case_generates(self):
        """The first case takes no option and generates nothing; the probes, which take
        every option from it, lack the leaf only the later case generates: no evidence
        for the maximum or the tie, which the top does not check at all."""
        report = self.probes(TWO_CASES, NOT_FOUND_VIVADO, self.refusing("xelab", NOT_FOUND_XSIM))
        self.assertIn("A=2 above -max 1 in synthesis (Vivado): incomplete evidence", report)
        self.assertIn("A=2 above -max 1 in simulation (XSim): incomplete evidence", report)
        self.assertIn("A=1 alone, tied to B (XSim, simulation): incomplete evidence", report)
        self.assertIn("Module <leaf> not found", report)
        self.assertIn("module 'leaf' not found", report)

    def test_the_tops_own_check(self):
        for where, xsim in (
            ("at the simulation's step", self.refusing("xsim", CHECK_XSIM_RUN, ok=True)),
            ("at elaboration", self.refusing("xelab", CHECK_XSIM_ELABORATION)),
        ):
            with self.subTest(where=where):
                self.assertEqual(self.probes(TWO_CASES, CHECK_VIVADO, xsim), "")

    def test_another_refusal_is_no_check(self):
        report = self.probes(TWO_CASES, OTHER, self.refusing("xelab", OTHER))
        self.assertIn("in synthesis (Vivado): refused, but not by the top's own check", report)
        self.assertIn("in simulation (XSim): refused, but not by the top's own check", report)
        self.assertIn(
            "tied to B (XSim, simulation): refused, but not by the top's own check", report
        )

    def test_a_failed_analysis_is_incomplete(self):
        def xsim(label: str) -> tuple[bool, str]:
            if label.endswith("-xvlog"):
                return False, "ERROR: [VRFC 10-4982] syntax error near 'endmodule' [ext.sv:3]\n"
            return True, ""

        report = self.probes(TWO_CASES, CHECK_VIVADO, xsim)
        self.assertIn("A=2 above -max 1 in simulation (XSim): incomplete evidence", report)
        self.assertIn("the analysis of", report)

    def test_a_simulation_only_unit_shows_the_synthesis_restriction(self):
        """The gauge is simulation-only: synthesis, which lacks it, refuses its value
        outside -synthesis, as a build does; another unit missing shows nothing."""
        facts = "param\tG\tbit\t-default\t-synthesis {0}\nclock\tap_clk\ncase\tbase\t{G {0}}\n"
        abc = "import gauge\nread_sv top.sv\n"
        files = {
            "gauge_abc": "view simulation\nread_sv gauge.sv\n",
            "gauge_sv": "module top_gauge;\nendmodule\n",
        }
        missing = "ERROR: [Synth 8-439] module '{}' not found [top.sv:9]"
        report = self.probes(
            facts, missing.format("top_gauge"), self.refusing("xsim", ""), abc, **files
        )
        self.assertEqual(report, "")
        report = self.probes(
            facts, missing.format("elsewhere"), self.refusing("xsim", ""), abc, **files
        )
        self.assertIn(
            "G=1 outside -synthesis {0} in synthesis (Vivado): incomplete evidence", report
        )


#: a top whose arrays C and R are shaped by K, which its own check bounds and ties to L
SHAPED = """\
param\tK\t{int unsigned}\t-default\t-min 1\t-tied {L}\t-alone {2}
param\tL\t{int unsigned}\t-default
param\tG\tbit\t-default\t-synthesis {0}
param\tC\tlogic\t-packed {32}\t-dims {{1 + 2*K} 2}
param\tR\tshortreal\t-dims {K}
param\tD\t{int unsigned}\t-dims {2}
clock\tap_clk
case\tbase\t{K {1} L {1} G {0} C {'{'{1, 2}, '{3, 4}, '{5, 6}}} R {'{1.5}} D {'{7, 8}}}
"""


class Redimensioned(unittest.TestCase):
    """A probe that moves or leaves out a parameter that shapes an array the case gives
    binds the array `'{default: <zero>}`, which the tools shape to the probe's extents;
    the case's value at the case's extents is refused before the top's own check."""

    def bindings(self) -> dict[str, dict[str, str]]:
        """Each probe's binding by its label, every probe refused by the top's check."""
        with Tree(SHAPED) as root:
            check = abc_facts.Check("g/top", root / "work")
            for c in check.facts.cases:
                check.prepared[c.name] = check.prepare(c)
            groups = {v: list(check.facts.cases) for v in ("synthesis", "simulation")}
            check.inventories = {
                v: {c.name: inventory(c.name, v) for c in cases} for v, cases in groups.items()
            }
            bound: dict[str, dict[str, str]] = {}

            def design(tools, directory, label, sources, top, instance, parameters, *rest):
                bound[label] = dict(parameters)
                return abc_facts.Design(False, [CHECK_VIVADO], True), ""

            def simulate(analysis, label, parameters):
                bound[label] = dict(parameters)
                return "check", CHECK_XSIM_RUN

            def elaborate(analysis, label, instances, body=(), debug="off"):
                bound[label] = dict(instances["probe"])
                if label.startswith("omit_"):
                    return False, "", f"ERROR: [VRFC 10-3617] {label[5:]} has no value\n"
                return True, "", ""

            with (
                mock.patch.object(abc_facts, "vivado_design", side_effect=design),
                mock.patch.object(
                    abc_facts.Analysis, "simulate", autospec=True, side_effect=simulate
                ),
                mock.patch.object(
                    abc_facts.Analysis, "elaborate", autospec=True, side_effect=elaborate
                ),
            ):
                check.vivado_probes(groups)
                check.xsim_probes(groups)
            self.assertEqual(check.faults.report(check.facts), [])
            return bound

    def test_moved_and_left_out(self):
        bound = self.bindings()
        given = {"C": "'{'{1, 2}, '{3, 4}, '{5, 6}}", "R": "'{1.5}", "D": "'{7, 8}"}
        shaped = {"C": "'{default: '0}", "R": "'{default: 0.0}", "D": "'{7, 8}"}
        probes = {
            "probe_1_K": ("K", "0", shaped),
            "probe_2_G": ("G", "1", given),
            "domain_K_9": ("K", "0", shaped),
            "tie_K": ("K", "2", shaped),
            "default_K": ("K", None, shaped),
            "default_L": ("L", None, given),
        }
        for label, (name, value, arrays) in probes.items():
            with self.subTest(probe=label):
                self.assertIn(label, bound)
                self.assertEqual(bound[label].get(name), value)
                self.assertEqual({n: bound[label].get(n) for n in arrays}, arrays)


#: a top with a check of W and an option `extra` whose leaf `ext` a withheld case lacks
REFUSED = """\
param\tW\t{int unsigned}\t-min 1
param\tV\tbit\t-default
clock\tap_clk
stream\ts_axis\treceiver
pin\tcount\tout
case\tplain\t{W {8}}\t-options {}
case\tfull\t{W {8}}\t-options {extra}
case\tzero\t{W {0}}\t-from plain\t-refused W
case\twithheld\t{}\t-from full\t-options {}\t-lacks {ext}
"""
#: the tools' refusals of zero by the top's own check and of withheld for want of ext
ZERO_XSIM = "Error: abc_facts_refused_zero.probe: W is 0, a count needs at least one"
ZERO_VIVADO = "ERROR: [Synth 8-6058] Synth Error: : W is 0, a count needs at least one  [top.sv:3]"
EXT_XSIM = (
    "ERROR: [VRFC 10-2063] Module <ext> not found while processing module instance <u> [top.sv:5]"
)
EXT_VIVADO = "ERROR: [Synth 8-439] module 'ext' not found [top.sv:5]"
CHECK_W_ELABORATION = "ERROR: [XSIM 43-4462] File top.sv, line 3: $error : W is 0"


class Refused(unittest.TestCase):
    """A case the facts state the tools refuse: by each of its tools in each of its
    views, for its stated reason and no other, the top's own check naming the parameter
    or exactly the units it lacks missing, each named."""

    def check(self, facts: str, xsim, vivado, **files) -> tuple[list[str], list[str]]:
        """The notes and the Error lines of the refused cases of `facts`, where XSim's
        tool of each label answers `xsim(label)` and Vivado's design of each case answers
        `vivado(label)`, each (accepted, refused, lines); the reader's refusal of the
        facts is the one Error line."""
        files = {"ext_abc": "read_sv ext.sv\n", "ext_sv": "module ext;\nendmodule\n"} | files
        with Tree(facts, OPTIONS["abc"], **files) as root:
            try:
                check = abc_facts.Check("g/top", root / "work")
            except reader.Refusal as refusal:
                return [], [f"Error: {refusal}"]
            for c in check.facts.cases:
                check.prepared[c.name] = check.prepare(c)

            def design(tools, directory, label, sources, *rest):
                accepted, refused, lines = vivado(label)
                return abc_facts.Design(accepted, lines, refused), ""

            with (
                mock.patch.object(abc_facts, "vivado_design", side_effect=design),
                mock.patch.object(
                    check.tools, "run", side_effect=lambda label, *a, **k: xsim(label)
                ),
            ):
                check.refusals()
            return check.notes, check.faults.report(check.facts)

    @staticmethod
    def xsim(zero: tuple[bool, str, str], withheld: tuple[bool, str, str]):
        """XSim's tools: each refused case answered (exit status, transcript) at a step
        (xelab or xsim), zero's by `zero`, withheld's by `withheld`, each (step, status,
        transcript); every other call accepted."""

        def run(label: str) -> tuple[bool, str]:
            for case, (step, ok, text) in (("zero", zero), ("withheld", withheld)):
                if label.endswith(f"-{step}-refused_{case}"):
                    return ok, text + "\n"
            return True, ""

        return run

    @staticmethod
    def vivado(zero: tuple[bool, bool, list[str]], withheld: tuple[bool, bool, list[str]]):
        return lambda label: zero if label == "refused_zero" else withheld

    def test_refused_as_stated(self):
        notes, errors = self.check(
            REFUSED,
            self.xsim(("xsim", True, ZERO_XSIM), ("xelab", False, EXT_XSIM)),
            self.vivado((False, True, [ZERO_VIVADO]), (False, True, [EXT_VIVADO])),
        )
        self.assertEqual(errors, [])
        refused = [n for n in notes if ": refused case " in n]
        self.assertEqual(len(refused), 6, notes)
        self.assertIn(
            "abc: facts top: refused case zero in simulation (XSim): refused by the top's own"
            f" check naming W: {ZERO_XSIM}",
            notes,
        )
        self.assertIn(
            "abc: facts top: refused case zero in synthesis (Vivado): refused by the top's own"
            f" check naming W: {ZERO_VIVADO}",
            notes,
        )
        self.assertIn(
            f"abc: facts top: refused case withheld in simulation (XSim): refused for want of"
            f" ext: {EXT_XSIM}",
            notes,
        )

    def test_accepted(self):
        notes, errors = self.check(
            REFUSED,
            self.xsim(("xsim", True, ""), ("xsim", True, "")),
            self.vivado((True, False, []), (True, False, [])),
        )
        self.assertEqual(len(errors), 2, errors)
        zero, withheld = errors
        self.assertIn(
            "g/top.facts:8: top case zero: stated refused by the top's own check naming W in"
            " synthesis (XSim), but the tool accepts it",
            zero,
        )
        self.assertIn("naming W in synthesis (Vivado), but the tool accepts it", zero)
        self.assertIn("naming W in simulation (XSim), but the tool accepts it", zero)
        self.assertIn(
            "g/top.facts:9: top case withheld: stated refused for want of ext in synthesis"
            " (XSim), but the tool accepts it",
            withheld,
        )

    def test_refused_for_another_reason(self):
        other_check = "Error: abc_facts_refused_zero.probe: V is 1, which it refuses"
        notes, errors = self.check(
            REFUSED,
            self.xsim(("xsim", True, other_check), ("xelab", False, CHECK_XSIM_ELABORATION)),
            self.vivado((False, True, [OTHER]), (False, True, [NOT_FOUND_VIVADO])),
        )
        self.assertEqual(len(errors), 2, errors)
        zero, withheld = errors
        self.assertIn(
            f"in simulation (XSim), but a check's message does not name W: {other_check}", zero
        )
        self.assertIn(f"in synthesis (Vivado), but no check of the top refuses it: {OTHER}", zero)
        self.assertIn(
            f"in simulation (XSim), but the top's own check refuses it: {CHECK_XSIM_ELABORATION}",
            withheld,
        )
        self.assertIn("in synthesis (Vivado), but it lacks leaf", withheld)

    def test_a_check_naming_it_beside_a_unit_missing(self):
        notes, errors = self.check(
            REFUSED,
            self.xsim(
                ("xelab", False, CHECK_W_ELABORATION + "\n" + EXT_XSIM), ("xelab", False, EXT_XSIM)
            ),
            self.vivado((False, True, [ZERO_VIVADO, EXT_VIVADO]), (False, True, [EXT_VIVADO])),
        )
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("top case zero: stated refused by the top's own check naming W in", errors[0])
        self.assertIn("but it lacks the units ext", errors[0])

    def test_elaborated_from_its_selection_alone(self):
        """A withheld case is elaborated from its selection's sources alone: XSim's work
        library holds only the units they declare, and Vivado reads only them."""
        with Tree(REFUSED, OPTIONS["abc"], ext_abc="read_sv ext.sv\n", ext_sv="") as root:
            try:
                check = abc_facts.Check("g/top", root / "work")
            except reader.Refusal as refusal:
                self.fail(f"the reader refuses a refused case: {refusal}")
            for c in check.facts.cases:
                check.prepared[c.name] = check.prepare(c)
            withheld = check.facts.cases[3]
            mine, every = (
                check.analysis("simulation", withheld),
                check.analysis("simulation", withheld, every=True),
            )
            self.assertEqual(names(mine.sources), ["top.sv"])
            self.assertNotEqual(mine.dir, every.dir)
            self.assertEqual(names(check.synthesis_sources(withheld)), ["top.sv"])

    def test_a_unit_it_lacks_is_an_options(self):
        facts = REFUSED.replace("-options {}\t-lacks {ext}", "-lacks {ext}").replace(
            "case\tzero\t{W {0}}\t-from plain\t-refused W\n",
            "case\tzero\t{}\t-from plain\t-lacks {nowhere}\n",
        )
        notes, errors = self.check(
            facts,
            self.xsim(("xelab", False, EXT_XSIM), ("xelab", False, EXT_XSIM)),
            self.vivado((False, True, [EXT_VIVADO]), (False, True, [EXT_VIVADO])),
        )
        self.assertEqual(len(errors), 2, errors)
        zero, withheld = errors
        self.assertIn(
            "top case zero: lacks nowhere, which no source of the closure declares in synthesis,"
            " whatever the options",
            zero,
        )
        self.assertIn(
            "top case withheld: lacks ext, which a source its selection takes declares in"
            " synthesis",
            withheld,
        )

    def test_neither_read_nor_probed(self):
        """A refused case is no reading and no base of a probe, even where it comes first."""
        facts = REFUSED.replace(
            "case\tplain", "case\tfirst\t{W {0}}\t-options {}\t-refused W\ncase\tplain"
        )
        with Tree(facts, OPTIONS["abc"], ext_abc="read_sv ext.sv\n", ext_sv="") as root:
            try:
                check = abc_facts.Check("g/top", root / "work")
            except reader.Refusal as refusal:
                self.fail(f"the reader refuses a refused case: {refusal}")
            seen = {}

            def read(analysis, case, parameters):
                seen.setdefault("read", []).append(case)
                return None, inventory(case, analysis.view)

            def probes(groups):
                seen["probed"] = {v: [c.name for c in cs] for v, cs in groups.items()}

            with (
                mock.patch.object(abc_facts.Analysis, "read", autospec=True, side_effect=read),
                mock.patch.object(check, "read_vivado"),
                mock.patch.object(check, "vivado_probes", side_effect=probes),
                mock.patch.object(check, "xsim_probes"),
                mock.patch.object(check, "refusals") as refusals,
                mock.patch.object(check, "check_types"),
                mock.patch.object(check, "check_messages"),
            ):
                check.run()
            self.assertEqual(sorted(set(seen["read"])), ["full", "plain"])
            self.assertEqual(
                seen["probed"], {"synthesis": ["plain", "full"], "simulation": ["plain", "full"]}
            )
            refusals.assert_called_once_with()


#: a clockless top: two streams and a side-band pin, no clock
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


class Languages(unittest.TestCase):
    """Each kind of source is read by the tools as its read in the .abc states it:
    SystemVerilog, plain Verilog and VHDL-2019."""

    ABC = "read_sv a.sv\nread_v b.v\nread_vhdl c.vhdl\nread_sv top.sv\n"
    FILES: ClassVar[dict[str, str]] = {"a_sv": "", "b_v": "", "c_vhdl": ""}

    def test_vivado_reads(self):
        with Tree(FACTS, self.ABC, **self.FILES) as root:
            check = abc_facts.Check("g/top", root / "work")
            check.prepared["base"] = check.prepare(check.facts.cases[0])
            sources = check.synthesis_sources(check.facts.cases[0])
            self.assertEqual(
                [(p.name, kind) for p, kind in sources],
                [("a.sv", "sv"), ("b.v", "verilog"), ("c.vhdl", "vhdl2019"), ("top.sv", "sv")],
            )
            with mock.patch.object(check.tools, "run", return_value=(True, "ABC_FACTS_ACCEPTED\n")):
                abc_facts.vivado_design(
                    check.tools,
                    root / "v",
                    "x",
                    sources,
                    "top",
                    "case_base",
                    {"W": "8"},
                    "p",
                    False,
                )
            reads = [
                line for line in (root / "v/vivado.tcl").read_text().splitlines() if "read_" in line
            ]
            g = root / "g"
            self.assertEqual(
                reads,
                [
                    f"read_verilog -sv {{{g / 'a.sv'}}}",
                    f"read_verilog {{{g / 'b.v'}}}",
                    f"read_vhdl -vhdl2019 {{{g / 'c.vhdl'}}}",
                    f"read_verilog -sv {{{g / 'top.sv'}}}",
                    f"read_verilog -sv {{{root / 'v/abc_facts_x.sv'}}}",
                ],
            )

    def test_xsim_compiles(self):
        with Tree(FACTS, self.ABC, **self.FILES) as root:
            check = abc_facts.Check("g/top", root / "work")
            check.prepared["base"] = check.prepare(check.facts.cases[0])
            analysis = check.analysis("simulation", check.facts.cases[0])
            commands = []

            def run(label, command, cwd, env=None):
                commands.append([Path(c).name if "/" in c else c for c in command])
                return True, ""

            with (
                mock.patch.object(check.tools, "run", side_effect=run),
                mock.patch.dict(abc_facts.os.environ, {"XILINX_VIVADO": "/v"}),
            ):
                self.assertTrue(analysis.compile())
            self.assertEqual(
                commands,
                [
                    ["xvlog", "--sv", "--relax", "a.sv"],
                    ["xvlog", "--relax", "b.v"],
                    ["xvhdl", "--2019", "--relax", "c.vhdl"],
                    ["xvlog", "--sv", "--relax", "top.sv"],
                    ["xvlog", "--relax", "glbl.v"],
                ],
            )


class Probes(unittest.TestCase):
    def test_shortreal_array_given_by_no_case(self):
        # bound by name at the value the base case reads, element by element
        with Tree(FACTS + "param\tK\tshortreal\t-dims {2}\t-default\n") as root:
            check = abc_facts.Check("g/top", root / "work")
            case = check.facts.cases[0]
            check.prepared["base"] = check.prepare(case)
            inv = inventory("base", "simulation")
            inv.constants["K"] = abc_facts.Constant(
                "K", "1.0,2.0", ((0, 1),), value=("3f800000", "40000000")
            )
            check.inventories = {"simulation": {"base": inv}}
            bound = {}

            def elaborate(label, instances, body=(), debug="off"):
                bound[label] = instances["probe"]
                return True, "", ""

            with mock.patch.object(abc_facts.Analysis, "elaborate", side_effect=elaborate):
                try:
                    check.xsim_probes({"simulation": [case]})
                except TypeError as error:
                    self.fail(f"the probe of a shortreal array given by no case: {error}")
            self.assertEqual(bound["given_K"]["K"], "'{1.0, 2.0}")

    def test_vivado_acceptance_by_whole_line(self):
        # each design is a process of its own, accepted by a line of its own alone
        with Tree(FACTS) as root:
            check = abc_facts.Check("g/top", root / "work")
            for printed, outcome in [
                ("ABC_FACTS_ACCEPTED\n", (True, False)),
                ("ABC_FACTS_REFUSED\n", (False, True)),
                ("ABC_FACTS_ACCEPTED_LATER\nABC_FACTS_REFUSED_TOO\n", (False, False)),
            ]:
                with mock.patch.object(check.tools, "run", return_value=(True, printed)):
                    d, _ = abc_facts.vivado_design(
                        check.tools, root / "v", "x", [], "top", "probe", {"W": "8"}, "p", False
                    )
                self.assertEqual((d.accepted, d.refused), outcome, printed)
            self.assertIn("ERROR: Vivado did not complete", d.lines[-1])

    def test_refused_file_named_by_readmem(self):
        # Vivado refuses a missing $readmem image with Synth 8-4445, naming the file
        with Tree(
            'param\tF\tstring\t-default\t-opens file\t-missing refused\ncase\tbase\t{F {"a.dat"}}\n'
        ) as root:
            check = abc_facts.Check("g/top", root / "work")
            line = (
                "ERROR: [Synth 8-4445] could not open $readmem data file 'unstaged_a.dat';"
                " please make sure the file is added to project and has read permission"
            )
            check.refused_file("F", "unstaged_a.dat", abc_facts.Design(False, [line], True))
            self.assertEqual(check.faults.report(check.facts), [])
            check.refused_file("F", "unstaged_a.dat", abc_facts.Design(False, [line], False))
            self.assertIn("Vivado did not complete the probe", check.faults.report(check.facts)[0])

    def test_generate(self):
        # a case's -generate runs in the case's directory, its values in ABC_GENERICS;
        # the sources it writes join the case's, and @gen@ names its directory
        writer = (
            "import os, pathlib; g = os.environ['ABC_GENERICS'];"
            " pathlib.Path('pkg.sv').write_text('// ' + g + chr(10));"
            " pathlib.Path('data.dat').write_text('0')"
        )
        with Tree(
            FACTS.replace(
                "case\tbase\t{W {8}}",
                f'param\tF\tuntyped\t-default\ncase\tbase\t{{W {{8}} F {{"@gen@/data.dat"}}}}'
                f" -generate {{@python@ -c {{{writer}}}}}",
            )
        ) as root:
            check = abc_facts.Check("g/top", root / "work")
            p = check.prepared["base"] = check.prepare(check.facts.cases[0])
            gen = root / "work" / "cases" / "base"
            self.assertIsNone(p.failure)
            self.assertEqual(p.generated, [gen / "pkg.sv"])
            self.assertEqual(p.texts["F"], f'"{gen}/data.dat"')
            self.assertEqual(p.values["F"], f"{gen}/data.dat")
            self.assertEqual((gen / "pkg.sv").read_text(), f'// W=8 F="{gen}/data.dat"\n')
            self.assertEqual(
                check.synthesis_sources(check.facts.cases[0])[0], (gen / "pkg.sv", "sv")
            )

    def test_generate_fails(self):
        with Tree(
            FACTS.replace(
                "case\tbase\t{W {8}}",
                "case\tbase\t{W {8}} -generate {@python@ -c {raise SystemExit(3)}}",
            )
        ) as root:
            check = abc_facts.Check("g/top", root / "work")
            p = check.prepare(check.facts.cases[0])
            self.assertIn("its -generate failed", p.failure)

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

    def test_outside(self):
        p = reader.Param
        self.assertEqual(abc_facts.outside(p("R", "untyped", 1), ["auto", "block"]), "autoblock_")
        self.assertEqual(abc_facts.outside(p("G", "bit", 1), [0]), 1)
        self.assertEqual(abc_facts.outside(p("D", "int unsigned", 1), [4, 8]), 2)
        self.assertEqual(abc_facts.outside(p("D", "int unsigned", 1), [1, 2]), 3)

    def test_domains(self):
        with Tree(
            """\
            param\tR\tuntyped\t-default -values {"a" "b"}
            param\tD\t{int unsigned}\t-min 2 -max 9
            param\tG\tbit\t-default -synthesis {0}
            param\tU\t{int unsigned}\t-default -min 0
            case\tbase\t{D {4}}
            """
        ) as root:
            check = abc_facts.Check("g/top", root / "work")
            got = {p.name: check.domains(p) for p in check.facts.params}
        self.assertEqual([v for _, v, _ in got["R"]], ["ab_", "ab_"])
        self.assertEqual(
            [(view, v) for view, v, _ in got["D"]][::2], [("synthesis", 1), ("synthesis", 10)]
        )
        self.assertEqual([(view, v) for view, v, _ in got["G"]], [("synthesis", 1)])
        self.assertEqual(got["U"], [])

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


if __name__ == "__main__":
    unittest.main()
