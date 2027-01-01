#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of abc_reader.py: on the library's own .abc files, and on small trees
written for a case. Standard library only, no Vivado.

Usage: python3 rtl/abc_reader_test.py [-v]
"""

import importlib.util
import itertools
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent
SPIRIT = "http://www.spiritconsortium.org/XMLSchema/SPIRIT/1685-2009"
_spec = importlib.util.spec_from_file_location("abc_reader", HERE / "abc_reader.py")
abc_reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(abc_reader)


def names(srcs: list) -> list[str]:
    return [s.path.name for s in srcs]


#: the kind each suffix of a source is read as
SUFFIXES = {".v": "verilog", ".sv": "sv", ".vhdl": "vhdl2019", ".vhd": "vhdl2019", ".xdc": "xdc"}


def suffix_faults(modules: list[str]) -> list[str]:
    """Each read, in each module's closure, of a source as a kind that is not its
    suffix's, naming the module: every occurrence, so that one module's read of a
    file cannot hide another's."""
    faults = []
    for m in modules:
        for s in abc_reader.sources(m):
            if s.kind != SUFFIXES[s.path.suffix]:
                path = s.path.relative_to(abc_reader.ROOT)
                faults.append(f"{m} reads {path} as {s.kind}, not {SUFFIXES[s.path.suffix]}")
    return faults


def selections(module: str) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]], list[str]]:
    """Every selection of a module's options (every set of its names, in their order):
    those the reader reads, those it refuses because a name is reached on no import
    -option of the closure so selected (a name declared only beneath an option not
    taken), and the faults: a source read that does not exist, any other refusal."""
    declared = abc_reader.options(module)
    read, refused, faults = [], [], []
    for size in range(len(declared) + 1):
        for chosen in itertools.combinations(declared, size):
            try:
                found = abc_reader.sources(module, options=chosen)
            except ValueError as refusal:
                if not any(
                    f"option {o} is reached on no import -option" in str(refusal) for o in chosen
                ):
                    faults.append(f"{module} {chosen}: {refusal}")
                refused.append(chosen)
                continue
            read.append(chosen)
            faults += [
                f"{module} {chosen}: {s.path} does not exist" for s in found if not s.path.is_file()
            ]
    return read, refused, faults


class Tree:
    """A temporary rtl/ tree as the reader's root: .abc files with the given text,
    and an empty file for every other name given."""

    def __init__(self, files: dict[str, str]):
        self.files = files

    def __enter__(self) -> Path:
        self._dir = tempfile.TemporaryDirectory()
        root = Path(self._dir.name).resolve()
        for name, text in self.files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text))
        self._root = mock.patch.object(abc_reader, "ROOT", root)
        self._root.start()
        return root

    def __exit__(self, *exc) -> None:
        self._root.stop()
        self._dir.cleanup()


class Case(unittest.TestCase):
    def assertRefused(self, files: dict[str, str], module: str, message: str, **kw) -> None:
        """Reading `module` of a tree of `files` raises a ValueError whose message
        starts with `message`, `{root}` replaced by the tree's root."""
        with Tree(files) as root, self.assertRaises(ValueError) as caught:
            abc_reader.sources(module, **kw)
        self.assertTrue(
            str(caught.exception).startswith(message.format(root=root)), str(caught.exception)
        )


class LibraryTree(unittest.TestCase):
    """Every module of the library reads, and the constraints keep their qualifiers."""

    def test_every_module_reads(self):
        modules = sorted(p.relative_to(HERE).with_suffix("") for p in HERE.glob("**/*.abc"))
        self.assertGreater(len(modules), 0)
        for m in modules:
            with self.subTest(module=str(m)):
                srcs = abc_reader.sources(str(m))
                self.assertTrue(all(s.path.is_file() for s in srcs), names(srcs))
                abc_reader.configs(str(m))

    def test_views_of_every_module(self):
        for p in sorted(HERE.glob("**/*.abc")):
            m = str(p.relative_to(HERE).with_suffix(""))
            with self.subTest(module=m):
                every = abc_reader.sources(m)
                self.assertEqual(abc_reader.sources(m, view="simulation"), every)
                self.assertEqual(
                    abc_reader.sources(m, view="synthesis"),
                    [s for s in every if not s.simulation_only],
                )

    def test_gauge_is_simulation_only(self):
        every = abc_reader.sources("infra/fifo_axi")
        self.assertEqual(names(every), ["fifo.sv", "fifo_gauge.sv", "fifo_axi.sv"])
        self.assertEqual([s.simulation_only for s in every], [False, True, False])
        synthesis = abc_reader.sources("infra/fifo_axi", view="synthesis")
        self.assertEqual(names(synthesis), ["fifo.sv", "fifo_axi.sv"])

    def test_files_of_a_view(self):
        run = subprocess.run(
            [sys.executable, "-I", str(HERE / "abc_reader.py"), "files", "--view", "synthesis"]
            + ["infra/fifo_axi"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual([Path(p).name for p in run.stdout.split()], ["fifo.sv", "fifo_axi.sv"])

    def test_components_match_their_packages(self):
        """Each component directory holds a component.xml of the stated VLNV."""
        found = set()
        for p in sorted(HERE.glob("**/*.abc")):
            for directory, vlnv in abc_reader.components(str(p.relative_to(HERE).with_suffix(""))):
                with self.subTest(component=vlnv):
                    xml = ElementTree.parse(directory / "component.xml").getroot()
                    ns = {"spirit": SPIRIT}
                    tags = ("vendor", "library", "name", "version")
                    stated = ":".join(xml.find(f"spirit:{t}", ns).text for t in tags)
                    self.assertEqual(stated, vlnv)
                    found.add((directory.relative_to(HERE), vlnv))
        self.assertIn((Path("infra/axi_info"), "AMD:user:axi_info_top:1.0"), found)

    def test_data_openers(self):
        def opening(module: str) -> list[tuple[str, str]]:
            return [(s.path.name, s.opens) for s in abc_reader.sources(module) if s.opens]

        self.assertEqual(opening("infra/memstream_axi_ap"), [("memstream.sv", "listed")])
        self.assertEqual(opening("nonlin/thresholding_axi"), [("thresholding.sv", "listed")])
        self.assertEqual(opening("arith/add_multi_comp"), [("schedule_core.vhdl", "beside")])

    def test_constraint_steps_and_scope(self):
        xdc = [s for s in abc_reader.sources("infra/clk2x_domain") if s.kind == "xdc"]
        self.assertEqual(names(xdc), ["clk2x_domain.xdc"])
        self.assertEqual(xdc[0].steps, ("implementation",))
        self.assertEqual(xdc[0].ref, "clk2x_domain")

    def test_thresholding_stage_pointers(self):
        """thresholding's pointer constraint is a module of its own, scoped to
        thresholding, which an instantiator names where the pointers exist."""
        for m in ("nonlin/thresholding", "nonlin/thresholding_axi"):
            with self.subTest(module=m):
                self.assertEqual([s for s in abc_reader.sources(m) if s.kind == "xdc"], [])
        (s,) = abc_reader.sources("nonlin/thresholding_stage_pointers")
        self.assertEqual(
            (s.path, s.kind, s.steps, s.ref),
            (HERE / "nonlin/thresholding.xdc", "xdc", ("implementation",), "thresholding"),
        )
        xdc = [s for s in abc_reader.sources("nonlin/thresholding_impl") if s.kind == "xdc"]
        self.assertEqual(xdc, [s])

    def test_kind_is_the_suffix(self):
        """Each module reads each source of its closure as the suffix says: a .v file
        as plain Verilog (read_v), a .sv file as SystemVerilog, a .vhdl file as
        VHDL-2019; each read is checked where it stands, in each module."""
        modules = [str(p.relative_to(HERE).with_suffix("")) for p in sorted(HERE.glob("**/*.abc"))]
        self.assertEqual(suffix_faults(modules), [])
        kinds = {
            (s.path.relative_to(HERE).as_posix(), s.kind)
            for m in ("infra/clk2x_domain", "infra/sim_ctrl", "infra/fifo")
            for s in abc_reader.sources(m)
        }
        self.assertEqual(
            kinds,
            {
                ("infra/clk2x_domain.v", "verilog"),
                ("infra/clk2x_domain.xdc", "xdc"),
                ("infra/sim_ctrl.v", "verilog"),
                ("infra/fifo.sv", "sv"),
            },
        )

    def test_sources_carry_no_constraint_fields(self):
        for s in abc_reader.sources("infra/clk2x_domain"):
            if s.kind != "xdc":
                self.assertEqual((s.steps, s.ref), ((), None))


class DotProduct(unittest.TestCase):
    """The dot product's two options, on the library's own modules: the effective
    selection and the ordered sources of a plain, a compressor, a fabric and a full
    linalg/dotprod, file for file."""

    PLAIN: ClassVar[list[tuple[str, str]]] = [
        ("linalg/dotp_pkg.sv", "sv"),
        ("linalg/dotp_add_multi.sv", "sv"),
        ("linalg/dotp.sv", "sv"),
        ("linalg/dotp_8sx9_dsp58.sv", "sv"),
        ("infra/skid.sv", "sv"),
        ("linalg/dotp_weights_tile.sv", "sv"),
    ]
    COMPRESSOR: ClassVar[list[tuple[str, str]]] = [
        ("arith/compressor_pkg.sv", "sv"),
        ("arith/compressor_counters.sv", "sv"),
        ("arith/compressor.sv", "sv"),
        ("arith/schedule_core.vhdl", "vhdl2019"),
    ]
    TOP: ClassVar[list[tuple[str, str]]] = [
        ("linalg/dotp_axi.sv", "sv"),
        ("shape/input_gen.sv", "sv"),
        ("infra/delay_line.sv", "sv"),
        ("shape/window.sv", "sv"),
        ("shape/colbuf_window.sv", "sv"),
        ("shape/pad.sv", "sv"),
        ("shape/crop.sv", "sv"),
        ("linalg/dotprod.sv", "sv"),
    ]
    FABRIC: ClassVar[list[tuple[str, str]]] = [
        ("arith/mul_comp_map.sv", "sv"),
        ("arith/booth_comp_map.sv", "sv"),
        ("arith/compress_dotp_core.sv", "sv"),
        ("arith/compress_dotp.vhdl", "vhdl2019"),
    ]
    ADDER: ClassVar[list[tuple[str, str]]] = [("arith/add_multi_comp.vhdl", "vhdl2019")]

    def read(self, options) -> list[tuple[str, str]]:
        found = abc_reader.sources("linalg/dotprod", options=options)
        return [(str(s.path.relative_to(HERE)), s.kind) for s in found]

    def test_options(self):
        self.assertEqual(abc_reader.options("linalg/dotprod"), ("compressor", "fabric"))
        self.assertEqual(abc_reader.options("linalg/dotp_add_multi"), ("compressor",))
        self.assertEqual(abc_reader.options("linalg/dotp_axi"), ("compressor", "fabric"))
        self.assertEqual(abc_reader.options("arith/compress_dotp"), ())

    def test_plain(self):
        self.assertEqual(abc_reader.selection("linalg/dotprod", ()), ())
        found = self.read(())
        self.assertEqual(found, self.PLAIN + self.TOP)
        self.assertEqual(len(found), 14)
        self.assertEqual({kind for _, kind in found}, {"sv"})

    def test_compressor(self):
        self.assertEqual(abc_reader.selection("linalg/dotprod", ["compressor"]), ("compressor",))
        found = self.read(["compressor"])
        self.assertEqual(found, self.COMPRESSOR + self.ADDER + self.PLAIN + self.TOP)
        self.assertEqual(len(found), 19)

    def test_fabric(self):
        self.assertEqual(abc_reader.selection("linalg/dotprod", ["fabric"]), ("fabric",))
        found = self.read(["fabric"])
        self.assertEqual(found, self.PLAIN + self.COMPRESSOR + self.FABRIC + self.TOP)
        self.assertEqual(len(found), 22)

    def test_every_option(self):
        full = self.COMPRESSOR + self.ADDER + self.PLAIN + self.FABRIC + self.TOP
        self.assertEqual(abc_reader.selection("linalg/dotprod"), ("compressor", "fabric"))
        self.assertEqual(self.read(None), full)
        self.assertEqual(self.read(["fabric", "compressor"]), full)
        self.assertEqual(len(full), 23)

    def test_every_module_reads_under_each_selection(self):
        """Each module reads under every selection of its options an instantiator can
        name, none and all among them; a selection naming an option reached on no import
        -option of the closure so selected is refused, by name; the default is every
        option."""
        for p in sorted(HERE.glob("**/*.abc")):
            m = str(p.relative_to(HERE).with_suffix(""))
            declared = abc_reader.options(m)
            with self.subTest(module=m):
                self.assertEqual(abc_reader.sources(m), abc_reader.sources(m, options=declared))
                read, _, faults = selections(m)
                self.assertEqual(faults, [])
                self.assertIn((), read)
                self.assertIn(declared, read)


class Constraints(Case):
    """`read_xdc [synth|impl] [-top | -ref <module>] <file>...`, as abc.tcl reads it."""

    def read(self, line: str) -> list:
        """The constraints of a module reading `line`, which the reader must accept."""
        with Tree(
            {"g/m.abc": f"read_sv m.sv\n{line}\n", "g/m.sv": "", "g/a.xdc": "", "g/b.xdc": ""}
        ):
            try:
                srcs = abc_reader.sources("g/m")
            except ValueError as refusal:
                self.fail(f"{line!r} refused: {refusal}")
            return [s for s in srcs if s.kind == "xdc"]

    def test_default(self):
        (s,) = self.read("read_xdc a.xdc")
        self.assertEqual((s.steps, s.ref), (("synthesis", "implementation"), "m"))

    def test_qualified(self):
        self.assertEqual(self.read("read_xdc synth a.xdc")[0].steps, ("synthesis",))
        self.assertEqual(self.read("read_xdc impl a.xdc")[0].steps, ("implementation",))

    def test_top(self):
        (s,) = self.read("read_xdc impl -top a.xdc")
        self.assertEqual((s.steps, s.ref), (("implementation",), None))
        (s,) = self.read("read_xdc -top a.xdc")
        self.assertEqual((s.steps, s.ref), (("synthesis", "implementation"), None))

    def test_several_files(self):
        srcs = self.read("read_xdc impl a.xdc b.xdc")
        self.assertEqual(names(srcs), ["a.xdc", "b.xdc"])
        self.assertEqual({(s.steps, s.ref) for s in srcs}, {(("implementation",), "m")})

    def test_scope_is_the_reading_module(self):
        with Tree({"g/top.abc": "import m\n", "g/m.abc": "read_xdc a.xdc\n", "g/a.xdc": ""}):
            (s,) = abc_reader.sources("g/top")
            self.assertEqual(s.ref, "m")

    def test_scope_named(self):
        (s,) = self.read("read_xdc impl -ref core a.xdc")
        self.assertEqual((s.steps, s.ref), (("implementation",), "core"))
        (s,) = self.read("read_xdc -ref core synth a.xdc")
        self.assertEqual((s.steps, s.ref), (("synthesis",), "core"))
        srcs = self.read("read_xdc -ref core a.xdc b.xdc")
        self.assertEqual(names(srcs), ["a.xdc", "b.xdc"])
        self.assertEqual(
            {(s.steps, s.ref) for s in srcs}, {(("synthesis", "implementation"), "core")}
        )

    def test_two_scopes_refused(self):
        files = {"g/m.abc": "read_xdc -top -ref core a.xdc\n", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:1: read_xdc: -top and -ref together")
        files = {"g/m.abc": "\nread_xdc -ref core impl -ref m a.xdc\n", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:2: read_xdc: -ref and -ref together")

    def test_scope_without_module_refused(self):
        files = {"g/m.abc": "read_xdc -ref -top a.xdc\n", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:1: read_xdc: -ref takes a module")
        self.assertRefused(
            {"g/m.abc": "read_xdc impl -ref\n"}, "g/m", "{root}/g/m.abc:1: read_xdc: -ref"
        )

    def test_vivado_arguments_refused_with_file_and_line(self):
        text = "# header\nread_sv m.sv \\\n\tn.sv\nread_xdc -- -quiet a.xdc\n"
        files = {"g/m.abc": text, "g/m.sv": "", "g/n.sv": "", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:4: read_xdc --")

    def test_vivado_option_refused(self):
        files = {"g/m.abc": "\n\nread_xdc impl -quiet a.xdc\n", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:3: read_xdc -quiet")

    def test_unknown_directive_names_file_and_line(self):
        files = {"g/m.abc": "read_sv m.sv\nconfig c {A=1\n  B=2}\nbogus x\n", "g/m.sv": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:4: unknown directive bogus")


class View(Case):
    """`view simulation`: a module whose sources serve simulation only."""

    def test_reads_after_view(self):
        files = {
            "g/top.abc": "import sim\nread_sv top.sv\n",
            "g/sim.abc": "import lib\nview simulation\nread_sv a.sv b.sv\nread_vhdl c.vhdl\n",
            "g/lib.abc": "read_sv lib.sv\n",
        }
        files.update({f"g/{f}": "" for f in ("top.sv", "a.sv", "b.sv", "c.vhdl", "lib.sv")})
        with Tree(files):
            every = abc_reader.sources("g/top")
            self.assertEqual(names(every), ["lib.sv", "a.sv", "b.sv", "c.vhdl", "top.sv"])
            self.assertEqual([s.simulation_only for s in every], [False, True, True, True, False])
            synthesis = abc_reader.sources("g/top", view="synthesis")
            self.assertEqual(names(synthesis), ["lib.sv", "top.sv"])

    def test_view_after_a_read_refused(self):
        files = {"g/m.abc": "read_sv m.sv\nview simulation\n", "g/m.sv": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:2: view simulation follows")

    def test_unknown_view_refused(self):
        self.assertRefused({"g/m.abc": "view synthesis\n"}, "g/m", "{root}/g/m.abc:1: unknown view")

    def test_constraint_of_a_simulation_module_refused(self):
        files = {"g/m.abc": "view simulation\nread_xdc a.xdc\n", "g/a.xdc": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:2: read_xdc: a simulation-only")

    def test_unknown_view_requested(self):
        files = {"g/m.abc": "read_sv m.sv\n", "g/m.sv": ""}
        self.assertRefused(files, "g/m", "unknown view implementation", view="implementation")


class Component(Case):
    """`component <directory> <vlnv>`: a packaged IP."""

    def test_closure(self):
        files = {
            "g/top.abc": "import ip lib\nread_sv top.sv\n",
            "g/ip.abc": "component pkg v:l:ip:1.0\nread_sv pkg/ip.sv\n",
            "g/lib.abc": "import ip\n",
            "g/top.sv": "",
            "g/pkg/ip.sv": "",
        }
        with Tree(files) as root:
            self.assertEqual(abc_reader.components("g/top"), [(root / "g/pkg", "v:l:ip:1.0")])
            self.assertEqual(names(abc_reader.sources("g/top")), ["ip.sv", "top.sv"])

    def test_malformed_refused(self):
        self.assertRefused({"g/m.abc": "component pkg\n"}, "g/m", "{root}/g/m.abc:1: component")
        files = {"g/m.abc": "\ncomponent pkg ip:1.0\n"}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:2: component takes")


class Languages(Case):
    """`read_sv`, `read_v` and `read_vhdl`: the kind of each source is the read's."""

    def test_kinds(self):
        files = {
            "g/top.abc": "import sim\nread_sv a.sv\nread_v b.v\nread_vhdl c.vhdl\n",
            "g/sim.abc": "view simulation\nread_v s.v\nopens listed s.v\n",
        }
        with Tree(files):
            found = abc_reader.sources("g/top")
        self.assertEqual(
            [(s.path.name, s.kind, s.simulation_only, s.opens) for s in found],
            [
                ("s.v", "verilog", True, "listed"),
                ("a.sv", "sv", False, None),
                ("b.v", "verilog", False, None),
                ("c.vhdl", "vhdl2019", False, None),
            ],
        )

    def test_each_read_checked_where_it_stands(self):
        """A second module reading a .v file as SystemVerilog is named, whichever
        module the library lists first: no read of a file hides another's."""
        files = {
            "g/sim.abc": "read_v s.v\n",
            "g/clk.abc": "read_v c.v\nread_sv s.v\n",
            "g/s.v": "",
            "g/c.v": "",
        }
        with Tree(files):
            for order in (["g/clk", "g/sim"], ["g/sim", "g/clk"]):
                with self.subTest(order=order):
                    self.assertEqual(suffix_faults(order), ["g/clk reads g/s.v as sv, not verilog"])


class Procedures(Case):
    """`procedures <file>...`: Tcl files with which an integrator builds a module's
    surroundings."""

    def test_closure(self):
        files = {
            "g/top.abc": "import a b\nprocedures top.tcl\n",
            "g/a.abc": "import b\nprocedures a.tcl b.tcl\n",
            "g/b.abc": "procedures b.tcl\n",
            **{f"g/{f}.tcl": "" for f in ("top", "a", "b")},
        }
        with Tree(files) as root:
            found = abc_reader.procedures("g/top")
            self.assertEqual(found, [root / "g/b.tcl", root / "g/a.tcl", root / "g/top.tcl"])
            self.assertEqual(abc_reader.sources("g/top"), [])

    def test_dependencies_first_wherever_declared(self):
        """A module's procedures follow its imports' even where it declares them before
        an import: the namespace a dependency's file creates exists when the module's
        file, which defines a procedure in it, is sourced."""
        files = {
            "g/top.abc": "procedures top.tcl\nimport common\n",
            "g/common.abc": "procedures common.tcl\n",
            "g/common.tcl": "namespace eval clocks {}\n",
            "g/top.tcl": "proc clocks::configure {} { return configured }\n",
        }
        with Tree(files) as root:
            found = abc_reader.procedures("g/top")
            self.assertEqual(found, [root / "g/common.tcl", root / "g/top.tcl"])
            tclsh = shutil.which("tclsh")
            if tclsh is None:
                return
            script = "".join(f"source {{{f}}}\n" for f in found) + "puts [clocks::configure]\n"
            run = subprocess.run([tclsh], input=script, capture_output=True, text=True, check=False)
            self.assertEqual((run.returncode, run.stdout), (0, "configured\n"), run.stderr)

    def test_follows_the_selection(self):
        files = {
            "g/top.abc": "import -option x a\n",
            "g/a.abc": "procedures a.tcl\n",
            "g/a.tcl": "",
        }
        with Tree(files) as root:
            self.assertEqual(abc_reader.procedures("g/top"), [root / "g/a.tcl"])
            self.assertEqual(abc_reader.procedures("g/top", ()), [])

    def test_no_file_refused(self):
        self.assertRefused(
            {"g/m.abc": "\nprocedures\n"}, "g/m", "{root}/g/m.abc:2: procedures takes files"
        )

    def test_a_missing_file_refused(self):
        self.assertRefused(
            {"g/m.abc": "procedures gone.tcl\n"},
            "g/m",
            "{root}/g/m.abc:1: procedures gone.tcl: {root}/g/gone.tcl does not exist",
        )

    def test_clock_generator(self):
        """clk2x_domain states the generator's procedures; its test is not among them."""
        self.assertEqual(
            abc_reader.procedures("infra/clk2x_domain"), [HERE / "infra/clk2x_gen.tcl"]
        )
        run = subprocess.run(
            [sys.executable, "-I", str(HERE / "abc_reader.py"), "procedures", "infra/clk2x_domain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(run.stdout, f"{HERE / 'infra/clk2x_gen.tcl'}\n")


class Opens(Case):
    """`opens beside|listed <file>...`: sources that open data files by name."""

    def test_marks_the_module_sources(self):
        files = {
            "g/top.abc": "import m\nread_sv a.sv\n",
            "g/m.abc": "read_sv a.sv b.sv\nread_vhdl c.vhdl\nopens listed b.sv\nopens beside c.vhdl\n",
        }
        files.update({f"g/{f}": "" for f in ("a.sv", "b.sv", "c.vhdl")})
        with Tree(files):
            srcs = abc_reader.sources("g/top")
        self.assertEqual(names(srcs), ["a.sv", "b.sv", "c.vhdl", "a.sv"])
        self.assertEqual([s.opens for s in srcs], [None, "listed", "beside", None])

    def test_a_file_the_module_does_not_read_refused(self):
        files = {"g/top.abc": "import m\nread_sv a.sv\n", "g/m.abc": "opens listed a.sv\n"}
        self.assertRefused(files, "g/top", "{root}/g/m.abc:1: opens a.sv, which the module")

    def test_unknown_placement_refused(self):
        files = {"g/m.abc": "read_sv a.sv\nopens nearby a.sv\n", "g/a.sv": ""}
        self.assertRefused(files, "g/m", "{root}/g/m.abc:2: opens takes beside or listed")


class Options(Case):
    """`import -option <name> <dep>...`: modules only the instances selecting the option need."""

    FILES: ClassVar[dict[str, str]] = {
        "g/top.abc": "import -option x a\nimport b\nread_sv top.sv\n",
        "g/a.abc": "import -option y c\nread_sv a.sv\n",
        "g/b.abc": "read_sv b.sv\n",
        "g/c.abc": "read_sv c.sv\n",
        **{f"g/{f}.sv": "" for f in ("top", "a", "b", "c")},
    }

    def test_taken_where_selected(self):
        with Tree(self.FILES):
            every = names(abc_reader.sources("g/top"))
            self.assertEqual(every, ["c.sv", "a.sv", "b.sv", "top.sv"])
            self.assertEqual(names(abc_reader.sources("g/top", options=["x", "y"])), every)
            self.assertEqual(names(abc_reader.sources("g/top", options=())), ["b.sv", "top.sv"])
            self.assertEqual(
                names(abc_reader.sources("g/top", options={"x"})), ["a.sv", "b.sv", "top.sv"]
            )

    def test_options_and_selection(self):
        with Tree(self.FILES):
            self.assertEqual(abc_reader.options("g/top"), ("x", "y"))
            self.assertEqual(abc_reader.options("g/b"), ())
            self.assertEqual(abc_reader.selection("g/top"), ("x", "y"))
            self.assertEqual(abc_reader.selection("g/top", ["y", "x"]), ("x", "y"))
            self.assertEqual(abc_reader.selection("g/top", ["x"]), ("x",))
            self.assertEqual(abc_reader.selection("g/top", ()), ())
            self.assertEqual(abc_reader.selection("g/b", ()), ())

    def test_skipped_module_read_by_a_later_import(self):
        files = {
            "g/top.abc": "import -option x a\nimport b\nimport a\n",
            "g/a.abc": "read_sv a.sv\n",
            "g/b.abc": "read_sv b.sv\n",
        }
        with Tree(files):
            self.assertEqual(names(abc_reader.sources("g/top")), ["a.sv", "b.sv"])
            self.assertEqual(names(abc_reader.sources("g/top", options=())), ["b.sv", "a.sv"])

    def test_a_name_on_several_lines(self):
        files = {
            "g/top.abc": "import -option x a\nimport b\n",
            "g/a.abc": "read_sv a.sv\n",
            "g/b.abc": "import -option x c\nread_sv b.sv\n",
            "g/c.abc": "read_sv c.sv\n",
        }
        with Tree(files):
            self.assertEqual(abc_reader.options("g/top"), ("x",))
            self.assertEqual(names(abc_reader.sources("g/top", options=())), ["b.sv"])
            self.assertEqual(
                names(abc_reader.sources("g/top", options=["x"])), ["a.sv", "c.sv", "b.sv"]
            )

    def test_components_follow_the_selection(self):
        files = {
            "g/top.abc": "import -option x ip\n",
            "g/ip.abc": "component pkg v:l:ip:1.0\n",
        }
        with Tree(files) as root:
            self.assertEqual(abc_reader.components("g/top"), [(root / "g/pkg", "v:l:ip:1.0")])
            self.assertEqual(abc_reader.components("g/top", ()), [])

    def test_an_undeclared_name_refused(self):
        self.assertRefused(
            self.FILES,
            "g/top",
            "g/top: option z is reached on no import -option of its closure as selected;"
            " it declares x, y",
            options=["x", "z"],
        )

    def test_a_name_inside_an_option_not_taken_refused(self):
        """y is declared only in a, which only x imports."""
        self.assertRefused(self.FILES, "g/top", "g/top: option y is reached on no", options=["y"])
        with Tree(self.FILES), self.assertRaises(ValueError):
            abc_reader.selection("g/top", ["y"])

    def test_resolving_no_module_refused(self):
        files = {"g/top.abc": "\nimport -option fabric @g :\n"}
        self.assertRefused(files, "g/top", "{root}/g/top.abc:2: import -option fabric resolves")

    def test_malformed_refused(self):
        for line in (
            "import -option",
            "import -option x",
            "import -option 1x a",
            "import -option -x a",
        ):
            with self.subTest(line=line):
                files = {"g/top.abc": line + "\n", "g/a.abc": ""}
                self.assertRefused(files, "g/top", "{root}/g/top.abc:1: import -option takes")
        for line in ("import a -option x b", "import -opt x a"):
            with self.subTest(line=line):
                files = {"g/top.abc": line + "\n", "g/a.abc": "", "g/b.abc": ""}
                self.assertRefused(files, "g/top", "{root}/g/top.abc:1: import -")

    def test_a_nested_option(self):
        """y is declared only beneath x: the selections an instantiator can name read,
        y alone is refused, and nothing else is."""
        with Tree(self.FILES):
            read, refused, faults = selections("g/top")
        self.assertEqual(faults, [])
        self.assertEqual(read, [(), ("x",), ("x", "y")])
        self.assertEqual(refused, [("y",)])

    def test_a_string_is_no_selection(self):
        """Each entry point checks a selection before it converts it: a string's
        characters are no names, and every name is a string."""
        with Tree(self.FILES):
            for call in (
                lambda o: abc_reader.sources("g/top", options=o),
                lambda o: abc_reader.selection("g/top", o),
                lambda o: abc_reader.components("g/top", o),
                lambda o: abc_reader.procedures("g/top", o),
            ):
                for given in ("x", "xy", ["x", 1]):
                    with self.subTest(given=given), self.assertRaises(TypeError):
                        call(given)

    def test_command_line(self):
        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-I", str(HERE / "abc_reader.py"), *args],
                capture_output=True,
                text=True,
                check=False,
            )

        every = run("files", "infra/fifo_axi")
        self.assertEqual(every.returncode, 0)
        self.assertEqual(run("files", "--options", "", "infra/fifo_axi").stdout, every.stdout)
        found = run("options", "infra/fifo_axi")
        self.assertEqual((found.returncode, found.stdout), (0, ""))
        refused = run("files", "--options", "x", "infra/fifo_axi")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("infra/fifo_axi: option x is reached on no import -option", refused.stderr)
        self.assertEqual(run("options", "--view", "synthesis", "infra/fifo_axi").returncode, 2)

    def test_command_line_refusals_alone(self):
        """The command line prints the reader's own refusals alone, each naming what it
        refuses; any other exception keeps its traceback."""
        files = {"g/m.abc": 'read_sv a.sv\nread_sv "b.sv\n', "g/top.abc": "import gone\n"}
        with Tree(files) as root:
            with self.assertRaises(SystemExit) as caught:
                abc_reader._main(["files", "g/m"])
            self.assertEqual(
                str(caught.exception),
                f"abc_reader.py: {root}/g/m.abc: a quote from line 2 that no quote closes",
            )
            with self.assertRaises(SystemExit) as caught:
                abc_reader._main(["files", "g/top"])
            self.assertIn(f"{root}/g/gone.abc does not exist", str(caught.exception))
            for unexpected in (ValueError("from a helper"), FileNotFoundError("from a helper")):
                with (
                    self.subTest(unexpected=type(unexpected).__name__),
                    mock.patch.object(abc_reader, "_read", side_effect=unexpected),
                    self.assertRaises(type(unexpected)) as raised,
                ):
                    abc_reader._main(["files", "g/m"])
                self.assertIs(raised.exception, unexpected)


def planted(text: str) -> tuple[str, str]:
    """The .interface and the .cases of a text of both: each command in the file that has its
    directive, blank lines in its place in the other, so a line keeps its number. An
    interface that declares no pin gets one after its last line, unless it is a packaged
    IP's, of its reset_edges line alone."""
    interface, cases = [], []
    home, other, depth, going = interface, cases, 0, False
    for line in textwrap.dedent(text).split("\n"):
        if depth <= 0 and not going:
            of_cases = line.split()[:1] in (["case"], ["tie"], ["mismatch"])
            home, other = (cases, interface) if of_cases else (interface, cases)
            depth = 0
        home.append(line)
        other.append("")
        depth += line.count("{") - line.count("}")
        going = line.endswith("\\")
    directives = {line.split()[0] for line in interface if line.strip()}
    declaring = {"clock", "reset", "stream", "axilite", "aximm", "pin"}
    if not directives & declaring and directives != {"reset_edges"}:
        interface.append("pin unstated_by_the_text out")
    return "\n".join(interface) + "\n", "\n".join(cases) + "\n"


class TopFiles(unittest.TestCase):
    """Tests that plant a text of a top's interface and cases."""

    TOP: ClassVar[dict[str, str]] = {"g/top.abc": "read_sv top.sv\n"}

    def tree(self, text: str) -> Tree:
        interface, cases = planted(text)
        return Tree({**self.TOP, "g/top.interface": interface, "g/top.cases": cases})

    def read(self, text: str) -> tuple["abc_reader.Interface", "abc_reader.Cases"]:
        with self.tree(text):
            return abc_reader.interface("g/top"), abc_reader.cases("g/top")

    def assertReads(self, text: str) -> tuple["abc_reader.Interface", "abc_reader.Cases"]:
        """The interface and the cases of `text`, which the reader must not refuse."""
        try:
            return self.read(text)
        except abc_reader.Refusal as refusal:
            self.fail(f"the reader refuses them: {refusal}")

    def assertRefused(self, text: str, message: str) -> None:
        """Reading the files of `text` raises a ValueError whose message starts with
        `message`, `{path}` replaced by the path of the file that has the line named."""
        number = re.match(r"\{path\}:(\d+)", message)
        line = planted(text)[1].split("\n")[int(number[1]) - 1] if number else ""
        with self.tree(text) as root, self.assertRaises(ValueError) as caught:
            abc_reader.cases("g/top")
        expected = message.replace(
            "{path}", str(root / ("g/top.cases" if line else "g/top.interface"))
        )
        self.assertTrue(str(caught.exception).startswith(expected), str(caught.exception))


class TheTwoFiles(TopFiles):
    """`<top>.interface`, the parameters and pins of a canonical top, and `<top>.cases`, its
    cases, ties and mismatches."""

    def test_every_interface_reads_with_its_cases(self):
        for p in sorted(HERE.glob("**/*.interface")):
            with self.subTest(top=str(p.relative_to(HERE))):
                top = str(p.relative_to(HERE).with_suffix(""))
                self.assertTrue(abc_reader.cases(top).all or abc_reader.component(top))

    def test_no_file_stands_alone(self):
        # a file under a name no reader knows would be read by nothing and missed by no one
        def tops(suffix: str) -> list[str]:
            return sorted(
                str(p.relative_to(HERE).with_suffix("")) for p in HERE.glob(f"**/*{suffix}")
            )

        self.assertEqual(tops(".facts"), [], "the name before the file was split")
        packaged = [t for t in tops(".interface") if abc_reader.component(t) is not None]
        self.assertEqual(tops(".cases"), [t for t in tops(".interface") if t not in packaged])

    def test_a_directive_in_the_wrong_file(self):
        top = {**self.TOP, "g/top.interface": "pin y out\n", "g/top.cases": "case base {}\n"}
        for name, text, message in [
            ("interface", "pin y out\ncase base {}\n", "2: case is a directive of top.cases"),
            ("interface", "tie W {1}\n", "1: tie is a directive of top.cases, not of top.int"),
            ("interface", "mismatch m p {f.sv:1} {x}\n", "1: mismatch is a directive of top.c"),
            ("cases", "case base {}\npin z out\n", "2: pin is a directive of top.interface"),
            ("cases", "unstated relation {W} {f:1} {x}\n", "1: unstated is a directive of top.i"),
            ("cases", "config a {}\n", "1: config is a directive of top.abc, not of top.cases"),
            ("cases", "cases base {}\n", "1: unknown directive cases"),
        ]:
            with (
                self.subTest(name=name, text=text),
                Tree({**top, f"g/top.{name}": text}) as root,
                self.assertRaises(abc_reader.Refusal) as caught,
            ):
                abc_reader.cases("g/top")
            said = str(caught.exception)
            self.assertTrue(said.startswith(f"{root}/g/top.{name}:{message}"), said)

    def test_the_interface_is_read_without_the_cases(self):
        # whoever instantiates a top needs no case of its check, nor is stopped by one
        for cases in ({}, {"g/top.cases": "case base {W=8}\n"}):
            with Tree({**self.TOP, "g/top.interface": "pin y out\n", **cases}):
                self.assertEqual(
                    [d.named for d in abc_reader.interface("g/top").declarations], ["y"]
                )

    def test_an_interface_that_declares_no_pin(self):
        with (
            Tree({**self.TOP, "g/top.interface": "param W int\n"}) as root,
            self.assertRaises(abc_reader.Refusal) as caught,
        ):
            abc_reader.interface("g/top")
        self.assertEqual(str(caught.exception), f"{root}/g/top.interface: states no pin")

    def test_an_accepted_case_in_each_view(self):
        text = "param W int\ncase base {W {1}} -views {%s}\n"
        for view, lacks in (("simulation", "synthesis"), ("synthesis", "simulation")):
            with self.subTest(view=view):
                message = f"no accepted case in the {lacks} view, which the top has"
                with self.tree(text % view), self.assertRaisesRegex(abc_reader.Refusal, message):
                    abc_reader.cases("g/top")
        with self.assertRaisesRegex(abc_reader.Refusal, "no accepted case in the synthesis view"):
            self.read("param W int\n")
        # a simulation model has the simulation view alone
        self.assertEqual(abc_reader.views("infra/fifo_gauge"), ("simulation",))
        self.assertEqual(abc_reader.views("infra/fifo_axi"), abc_reader.VIEWS)
        self.TOP = {"g/top.abc": "view simulation\nread_sv top.sv\n"}
        self.assertReads(text % "simulation")

    def test_statements(self):
        f, cases = self.read(
            """\
            # a top
            param\tW\t{int unsigned}\t-min 1 -max 64
            param\tD\tlogic\t-packed {W} -dims {N {2 * N}} -default
            param\tN\t{int unsigned}\t-default -pow2 -max 8
            param\tS\tuntyped\t-default -values {"a" {"b c"} "1" 1} -synthesis {"a"}
            param\tF\tstring\t-default -opens prefix -missing ignored
            clock\tap_clk
            clock\tap_clk2x
            reset\tap_rst_n
            stream\ts_axis_params\treceiver
            stream\tm_axis\ttransmitter\t-with {tlast tkeep}\t-clock ap_clk2x
            axilite\t-prefix s_axi\t-absent {AWPROT ARPROT}
            aximm\tddr\t-read
            aximm\tout\t-prefix m_axi_o\t-absent {BID}
            pin\tcount\tout
            pin\tgo\tin\t-tie {0}
            case\tbase\t{W {8} S {"a"} D {'{'{1, 2}, '{3, 4}}}}\t-widths {count {4}} \\
            \t-generate {@python@ @src@/gen.py {a b}}
            case\tnarrow\t{W {4} S {"b c"}}\t-from base -omit {D} -views {simulation} -part xc7z020clg400-1
            mismatch\tm\tp\t{top.sv:10 top.sv:12}\t{truncated by design}
            tie\tW\t{2}\t-with {N {2} S {"1"}}\t-from narrow
            unstated\trelation\t{W N}\t{top.sv:3 top.sv:5}\t{W is a multiple of N}
            """
        )
        self.assertEqual(f.top, "top")
        self.assertEqual([p.name for p in f.params], ["W", "D", "N", "S", "F"])
        w, d, n, s, fp = f.params
        self.assertEqual(
            (w.type, w.minimum, w.maximum, w.default, w.line), ("int unsigned", 1, 64, False, 2)
        )
        self.assertEqual((d.packed, d.dims, d.default), (("W",), ("N", "2 * N"), True))
        self.assertEqual((n.pow2, n.maximum, n.minimum), (True, 8, None))
        self.assertEqual((s.type, s.values, s.synthesis), ("untyped", ("a", "b c", "1", 1), ("a",)))
        self.assertEqual((fp.opens, fp.missing), ("prefix", "ignored"))
        r = abc_reader
        self.assertEqual(
            f.declarations,
            (
                r.Clock("ap_clk", 7),
                r.Clock("ap_clk2x", 8),
                r.Reset("ap_rst_n", 9, "ap_clk"),
                r.Stream("s_axis_params", "receiver", 10),
                r.Stream("m_axis", "transmitter", 11, ("tlast", "tkeep"), "ap_clk2x"),
                r.AxiLite("s_axi", 12, ("AWPROT", "ARPROT")),
                r.AxiMM("ddr", "m_axi_ddr", 13, ("read",)),
                r.AxiMM("out", "m_axi_o", 14, ("read", "write"), ("BID",)),
                r.Pin("count", "out", 15),
                r.Pin("go", "in", 16, "ap_clk", 0),
            ),
        )
        base, narrow = cases.all
        self.assertEqual(base.parameters, {"W": 8, "S": "a", "D": ((1, 2), (3, 4))})
        self.assertEqual(base.texts, {"W": "8", "S": '"a"', "D": "'{'{1, 2}, '{3, 4}}"})
        self.assertEqual(
            (base.views, base.widths, base.part, base.generate, base.line),
            (
                ("synthesis", "simulation"),
                {"count": 4},
                None,
                ("@python@", "@src@/gen.py", "a b"),
                17,
            ),
        )
        self.assertEqual(narrow.parameters, {"W": 4, "S": "b c"})
        self.assertEqual(
            (narrow.views, narrow.widths, narrow.part, narrow.generate),
            (("simulation",), {}, "xc7z020clg400-1", base.generate),
        )
        self.assertEqual(cases.views, ("synthesis", "simulation"))
        (m,) = cases.mismatches
        self.assertEqual(
            (m.module, m.port, m.sites, m.reason, m.line),
            ("m", "p", (("top.sv", 10), ("top.sv", 12)), "truncated by design", 20),
        )
        (tie,) = cases.ties
        self.assertEqual(
            (tie.name, tie.value, tie.partners, tie.anchor, tie.line),
            ("W", 2, (("N", 2), ("S", "1")), "narrow", 21),
        )
        self.assertEqual(tie.texts, {"W": "2", "N": "2", "S": '"1"'})
        (u,) = f.unstated
        self.assertEqual(
            (u.kind, u.names, u.sites, u.text, u.line),
            ("relation", ("W", "N"), (("top.sv", 3), ("top.sv", 5)), "W is a multiple of N", 22),
        )

    def test_values_verbatim(self):
        # a quote is an ordinary character: a string's value keeps its quotes, and a
        # string of a blank or of a quote is written as the literal it is
        _, cases = self.read(
            """\
            param\tL\tuntyped\t-default
            param\tR\tshortreal\t-dims {2} -default
            case\tblank\t{L {" "}}
            case\tquote\t{L {"\\""} R {'{1.5, -2e3}}}
            case\tnumber\t{L {1}}
            case\tdigits\t{L {"1"}}
            case\tbased\t{L {8'hff}}
            """
        )
        got = {c.name: (c.texts["L"], c.parameters["L"]) for c in cases.all}
        self.assertEqual(
            got,
            {
                "blank": ('" "', " "),
                "quote": ('"\\""', '"'),
                "number": ("1", 1),
                "digits": ('"1"', "1"),
                "based": ("8'hff", 255),
            },
        )
        self.assertEqual(cases.all[1].parameters["R"], (1.5, -2000.0))

    def test_literals(self):
        for text, value in [
            ("0", 0),
            ("-17", -17),
            ("8'hff", 255),
            ("'b101", 5),
            ("4'd9", 9),
            ("1.5", 1.5),
            ("-2e3", -2000.0),
            ('"block"', "block"),
            ('" "', " "),
            ('""', ""),
            (r'"a\"b"', 'a"b'),
            (r'"a\\"', "a\\"),
            (r'"\n\t\101\x42"', "\n\tAB"),
            ("'{1, 2, 3}", (1, 2, 3)),
            ("'{'{1,2},'{3,4}}", ((1, 2), (3, 4))),
            ("""'{"a", "b,c"}""", ("a", "b,c")),
            ("""'{"a\\\\", "b"}""", ("a\\", "b")),
            ("""'{"}", "{"}""", ("}", "{")),
        ]:
            with self.subTest(text=text):
                self.assertEqual(abc_reader.literal(text), value)
        for value in (
            0,
            -3,
            1.5,
            "x",
            'a"b',
            "a\\",
            'a\\"',
            "\n\x01",
            (1, (2, 3)),
            ("a", "b"),
            ("a\\", "b"),
            ('a"b', "c"),
            ('a\\"', "b"),
        ):
            with self.subTest(value=value):
                self.assertEqual(abc_reader.literal(abc_reader.render(value)), value)
        for text in (
            "block",
            "1.",
            "'{1,",
            "0x10",
            '"a" "b"',
            '"" ""',
            '"a',
            '"a\\q"',
            "'{1, {2}",
            "'{1, 2}}",
            "'{}",
            "'{1,,2}",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                abc_reader.literal(text)

    def test_binding_record(self):
        # a binding's record: no strings, values decoded and sorted by name, so the
        # spelling of a literal and the products' directory do not change it
        for binding in (
            [("W", "8"), ("C", "'{1, 2}"), ("CACHE", '"/a/x.idx"'), ("B", "1'b1")],
            [("B", "1"), ("CACHE", '"/b/x.idx"'), ("W", "32'h8"), ("C", "'{1,2}")],
        ):
            with self.subTest(binding=binding):
                self.assertEqual(abc_reader.binding_record(binding), "B=1 C='{1, 2} W=8")
        self.assertEqual(abc_reader.binding_record([("N", '\'{"a", 1}')]), "")
        self.assertEqual(
            abc_reader.binding_record([("D", "'{default: 32'd2}"), ("E", "'{default:'{1,2}}")]),
            "D='{default: 2} E='{default: '{1, 2}}",
        )

    def test_unused_inputs(self):
        # what each line states of an input nothing drives
        text = textwrap.dedent(
            """\
            clock ap_clk
            reset ap_rst_n
            stream s_axis receiver -with {tlast tkeep}
            stream m_axis transmitter
            axilite -absent {AWPROT ARPROT}
            aximm ddr -read
            pin offset in -tie {5}
            pin mode in
            pin count out
            """
        )
        with Tree({**self.TOP, "g/top.interface": text}):
            interface = abc_reader.interface("g/top")
            got = abc_reader.unused(interface)
            declared = abc_reader.declared_pins(interface)
        self.assertEqual(
            {n: v for n, v in got.items() if v != 0},
            {"m_axis_tready": 1, "s_axilite_WSTRB": abc_reader.ONES, "offset": 5},
        )
        # every input but a clock, a reset and a pin whose line states none; no output
        inputs = {n for n, e in declared.items() if e.direction == "in"}
        self.assertEqual(inputs - set(got), {"ap_clk", "ap_rst_n", "mode"})
        self.assertEqual(set(got) - inputs, set())

    def test_a_missing_file(self):
        with Tree(self.TOP), self.assertRaisesRegex(FileNotFoundError, "no interface file"):
            abc_reader.cases("g/top")
        with (
            Tree({**self.TOP, "g/top.interface": "pin y out\n"}),
            self.assertRaisesRegex(FileNotFoundError, "no cases file"),
        ):
            abc_reader.cases("g/top")

    def test_refusals_name_file_and_line(self):
        case = "case\tbase\t{W {8}}\n"
        for text, message in [
            ("\nimport x\n", "{path}:2: import is a directive of top.abc, not of top.interface"),
            ("read_sv x.sv\n", "{path}:1: read_sv is a directive of top.abc, not of top.interface"),
            ("parameter W int\n", "{path}:1: unknown directive parameter"),
            ("{param} W int\n", "{path}:1: a braced word where a directive begins"),
            ("param W integer\n", "{path}:1: param W: type integer is none of"),
            (
                "param W int -packed {4}\n",
                "{path}:1: param W: -packed is for a bit or logic vector",
            ),
            (
                "param W string -min 1\n",
                "{path}:1: param W: -min, -max and -pow2 bound an integral type",
            ),
            (
                "param W string -pow2\n",
                "{path}:1: param W: -min, -max and -pow2 bound an integral type",
            ),
            (
                "param W int -dims {2} -min 1\n",
                "{path}:1: param W: -min, -max and -pow2 bound a scalar",
            ),
            ("param W int -pow2 -values {1 2}\n", "{path}:1: param W: -pow2 or -values, not both"),
            ("param W int -pow2 -min 3\n", "{path}:1: param W: -min 3 is no power of two"),
            ("param W int -pow2 -max 0\n", "{path}:1: param W: -max 0 is no power of two"),
            ("param W int -values {1 1}\n", "{path}:1: param W: -values names a value twice"),
            ("param W int -min abc -default\n", "{path}:1: param W: -min: abc: not a literal"),
            ("param W int -max 1.5\n", "{path}:1: param W: -max takes an integer"),
            ("param W int -min 10 -max 5\n", "{path}:1: param W: -min 10 lies above -max 5"),
            ("param W int -min 2 -values {1 2}\n", "{path}:1: param W: 1 lies outside -min"),
            (
                "param W {int unsigned} -values {-1}\n",
                "{path}:1: param W: -1 is no value of int unsigned",
            ),
            ('param S string -values {"unterminated}\n', '{path}:1: param S: "unterminated: a'),
            (
                "param W int -values {1 2} -synthesis {3}\n",
                "{path}:1: param W: -synthesis names values",
            ),
            ("param W int -tied {V}\n", "{path}:1: unknown option -tied"),
            ("param W string -opens file\n", "{path}:1: param W: -opens and -missing go together"),
            (
                "param W int -opens file -missing ignored\n",
                "{path}:1: param W: a parameter that names",
            ),
            ("param W int -default -sometimes\n", "{path}:1: unknown option -sometimes"),
            ("param W int -default -min\n", "{path}:1: -min takes a value"),
            ("param W int -default -default\n", "{path}:1: -default given twice"),
            (
                "param W {int unsigned} xdefault xmin 2\n",
                "{path}:1: xdefault is no option (an option begins with -)",
            ),
            ("param W {int unsigned} {-default}\n", "{path}:1: -default is no option"),
            ("param W int\nparam W int\n", "{path}:2: param W stated twice"),
            ("param W bit -packed {V}\n" + case, "{path}:1: param W: extent V names no stated"),
            (
                "param W int -pow2\ncase base {W {3}}\n",
                "{path}:2: case base: W {3} lies outside its stated domain",
            ),
            (
                "param W int\ncase base {W {8}} -from x\n",
                "{path}:2: case base: -from x, no case before",
            ),
            ("param W int\ncase base {W {8}} -omit {V}\n", "{path}:2: case base: -omit V, which"),
            ("param W int\ncase base {V {8}}\n", "{path}:2: case base: V is no stated parameter"),
            (
                "param W int\ncase base {W=8}\n",
                "{path}:2: case base: {W=8} is no list of name and braced-value pairs",
            ),
            (
                "param W int\ncase base {W 8}\n",
                "{path}:2: case base: W's value is braced, W {8}",
            ),
            (
                "param W int\ncase base {W {8} X}\n",
                "{path}:2: case base: {W {8} X} is no list of name and braced-value pairs",
            ),
            ("param W int\ncase base {W {8} W {9}}\n", "{path}:2: case base: W given twice"),
            (
                "param W int\ncase base {W {8}} -generate {echo hi}\ncase w {W=8}\n",
                "{path}:3: case w: {W=8} is no list",
            ),
            ("param W int\ncase base {W {8}} -generate {}\n", "{path}:2: case base: -generate"),
            (
                "param W int\ncase base {W {1.5}}\n",
                "{path}:2: case base: W {1.5} is no value of int",
            ),
            ("param W int -max 4\ncase base {W {8}}\n", "{path}:2: case base: W {8} lies outside"),
            (
                "param W bit -synthesis {0}\ncase base {W {1}}\n",
                "{path}:2: case base: W {1} lies outside",
            ),
            (
                "param W int\nparam V int\ncase base {W {1}}\n",
                "{path}:3: case base: omits V, which has no default",
            ),
            (
                "param W int\ncase base {W {1}} -views {hardware}\n",
                "{path}:2: case base: -views among",
            ),
            (
                "param W int\ncase base {W {1}} -widths {count {0}}\n",
                "{path}:2: case base: -widths count {0} is no number of bits",
            ),
            (
                "param W int\ncase base {W {1}} -widths {count=8}\n",
                "{path}:2: case base: -widths: {count=8} is no list of name",
            ),
            ("clock\n", "{path}:1: clock takes a pin"),
            ("clock ap_clk -clock ap_clk\n", "{path}:1: clock takes a pin"),
            ("clock ap_clk\nclock ap_clk\n", "{path}:2: clock ap_clk declared twice"),
            (
                "clock clk\nreset ap_rst_n\n" + case,
                "{path}:2: reset ap_rst_n: its clock ap_clk is declared by no clock line",
            ),
            (
                "clock ap_clk\nstream s_x receiver -clock no_such_clk\n",
                "{path}:2: stream s_x: its clock no_such_clk is declared by no clock line",
            ),
            ("clock ap_clk\npin go out -tie {0}\n", "{path}:2: pin go: -tie is an input's"),
            ("clock ap_clk\npin go in -tie {1.5}\n", "{path}:2: pin go: -tie takes an integer"),
            (
                "clock ap_clk\npin go in -tie 0\nparam W int\n" + case,
                "{path}:2: pin go: -tie's value is braced, -tie {0}",
            ),
            ("pin go sideways\n", "{path}:1: pin takes a name, in or out"),
            ("stream s_x source\n", "{path}:1: stream takes a prefix"),
            ("stream s_x receiver -with {tuser}\n", "{path}:1: stream s_x: -with takes tlast"),
            ("aximm m -read -write\n", "{path}:1: aximm m: -read or -write, not both"),
            ("axilite s_axi\n", "{path}:1: s_axi is no option"),
            ("mismatch m p {top.sv} {why}\n", "{path}:1: mismatch: top.sv is no file:line"),
            ("mismatch m p {top.sv:1}\n", "{path}:1: mismatch takes a module, a port"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(text, message)

    def test_malformed_braces_refused(self):
        # unbalanced and stray braces, wherever they stand, name the file and line
        head = "param W {int unsigned}\nparam S string -default\n"
        for text, message in [
            (head + 'case base {S {"{"}}\n', "{path}:3: a { that no } closes"),
            (head + "case base {W {8}} }\n", "{path}:3: a } that closes no {"),
            (head + "case base {W {8}}}\n", "{path}:3: '}' follows a closing }"),
            (
                head + "case base {W {8}}\nmismatch m p {f.sv:1} {reason with } brace}\n",
                "{path}:4: a } that closes no {",
            ),
            (head + "case base {W {8}} -omit {} x}\n", "{path}:3: a } that closes no {"),
            (head + "case base {W {8 }\n", "{path}:3: a { that no } closes"),
            (head + "case base {W {8}} -widths {} {\n\n", "{path}:3: a { that no } closes"),
            (head + "case base {W {8}} -views {} {}x\n", "{path}:3: 'x' follows a closing }"),
            (head + "param V bit -default -values '{1,\n", "{path}:3: '{1,: braces that"),
            (head + "case base {W {8}} -views {{} }}\n", "{path}:3: '}' follows a closing }"),
            (head + "case base {W {8 } -omit {S}\n", "{path}:3: a { that no } closes"),
            (head + "case base {W {8}} -omit {} {S}}\n", "{path}:3: '}' follows a closing }"),
            (head + 'case base {S {"x}"}}\n', "{path}:3: '}' follows a closing }"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(text, message)

    def test_an_interfaces_directive_in_an_abc_refused(self):
        with (
            Tree({"g/m.abc": "read_sv m.sv\nparam W int\n"}) as root,
            self.assertRaises(ValueError) as caught,
        ):
            abc_reader.sources("g/m")
        self.assertTrue(
            str(caught.exception).startswith(
                f"{root}/g/m.abc:2: param is a directive of m.interface, not of m.abc"
            ),
            str(caught.exception),
        )


class CaseOptions(TopFiles):
    """A case of a top whose closure declares options states its selection."""

    TOP: ClassVar[dict[str, str]] = {
        "g/top.abc": "import -option x a\nimport -option y b\nread_sv top.sv\n",
        "g/a.abc": "read_sv a.sv\n",
        "g/b.abc": "read_sv b.sv\n",
    }
    HEAD = "param\tW\t{int unsigned}\n"

    def test_explicit_and_inherited(self):
        _, cases = self.read(
            self.HEAD + "case\tnone\t{W {1}}\t-options {}\n"
            "case\tboth\t{W {1}}\t-options {y x}\n"
            "case\tkept\t{W {2}}\t-from both\n"
            "case\tdropped\t{W {2}}\t-from both\t-options {}\n"
            "case\tone\t{W {2}}\t-from none\t-options {y}\n"
        )
        self.assertEqual(
            {c.name: c.options for c in cases.all},
            {"none": (), "both": ("x", "y"), "kept": ("x", "y"), "dropped": (), "one": ("y",)},
        )

    def test_omitted_refused(self):
        self.assertRefused(
            self.HEAD + "case\tbase\t{W {1}}\n",
            "{path}:2: case base: g/top declares the options x y: -options {<name> ...}",
        )

    def test_unreached_name_refused(self):
        self.assertRefused(
            self.HEAD + "case\tbase\t{W {1}}\t-options {x z}\n",
            "{path}:2: case base: -options: g/top: option z is reached on no import -option",
        )

    def test_malformed_refused(self):
        self.assertRefused(
            self.HEAD + "case\tbase\t{W {1}}\t-options {x x}\n",
            "{path}:2: case base: -options: a name given twice",
        )


class CaseRefused(TopFiles):
    """A case the tools must refuse is one change from the accepted case `-from` names:
    one parameter moved (`-refused`, with `-mentions <NAME>` where its error message
    names a parameter), or an option withheld at the same values (`-lacks`); by each of
    its tools in each of its views that tool elaborates."""

    TOP: ClassVar[dict[str, str]] = {
        "g/top.abc": "import -option x a\nread_sv top.sv\n",
        "g/a.abc": "read_sv a.sv\n",
    }
    HEAD = (
        "param\tW\t{int unsigned}\t-min 1\nparam\tV\tbit\t-default\n"
        "case\tbase\t{W {8}}\t-options {x}\n"
    )

    def test_statements(self):
        _, cases = self.assertReads(
            self.HEAD + "case\tzero\t{W {0}}\t-from base\t-refused\t-mentions W\n"
            "case\tsim\t{V {1}}\t-from base\t-refused\t-tools {xsim}\n"
            "case\tunit\t{}\t-from base\t-options {}\t-lacks {leaf other}\t-tools {vivado}\n"
            "case\tafter\t{W {4}}\t-from zero\n"
        )
        base, zero, _sim, unit, after = cases.all
        self.assertEqual(
            [(c.refused, c.mentions, c.lacks, c.tools, c.parent, c.accepted) for c in cases.all],
            [
                (False, None, (), ("xsim", "vivado"), None, True),
                (True, "W", (), ("xsim", "vivado"), "base", False),
                (True, None, (), ("xsim",), "base", False),
                (False, None, ("leaf", "other"), ("vivado",), "base", False),
                (False, None, (), ("xsim", "vivado"), "zero", True),
            ],
        )
        # W 0 lies below -min 1: a case the tools refuse may lie outside a domain
        self.assertEqual(zero.parameters, {"W": 0})
        self.assertEqual((unit.options, unit.parameters), ((), {"W": 8}))
        self.assertEqual(
            [c.elaborations for c in cases.all],
            [
                (("synthesis", "xsim"), ("synthesis", "vivado"), ("simulation", "xsim")),
                (("synthesis", "xsim"), ("synthesis", "vivado"), ("simulation", "xsim")),
                (("synthesis", "xsim"), ("simulation", "xsim")),
                (("synthesis", "vivado"),),
                (("synthesis", "xsim"), ("synthesis", "vivado"), ("simulation", "xsim")),
            ],
        )
        self.assertEqual(cases.accepted, (base, after))

    def test_refusals(self):
        for text, message in [
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-lacks {leaf}\n",
                "{path}:4: case r: a case is refused for one reason, -refused or -lacks",
            ),
            ("case\tr\t{W {0}}\t-from base\t-refused W\n", "{path}:4: W is no option"),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-mentions X\n",
                "{path}:4: case r: -mentions X, which is no stated parameter",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-mentions W\n",
                "{path}:4: case r: -mentions names a parameter, with -refused",
            ),
            ("case\tr\t{}\t-from base\t-lacks {}\n", "{path}:4: case r: -lacks takes"),
            (
                "case\tr\t{}\t-from base\t-tools {xsim}\n",
                "{path}:4: case r: -tools names the tools that refuse a case",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-tools {modelsim}\n",
                "{path}:4: case r: -tools among xsim vivado",
            ),
            (
                (
                    "case\ts\t{W {2}}\t-from base\t-views {simulation}\n"
                    "case\tr\t{W {0}}\t-from s\t-refused\t-tools {vivado}\n"
                ),
                "{path}:5: case r: -tools {vivado} elaborates the synthesis view alone",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-widths {count {4}}\n",
                "{path}:4: case r: -widths: the tools read no pin of a case they refuse",
            ),
            (
                "case\tr\t{W {0}}\t-refused\t-options {x}\n",
                "{path}:4: case r: a refused case names the accepted case it changes, -from",
            ),
            (
                ("case\tz\t{W {0}}\t-from base\t-refused\ncase\tr\t{V {1}}\t-from z\t-refused\n"),
                "{path}:5: case r: a refused case names the accepted case it changes",
            ),
            (
                "case\tr\t{W {0} V {1}}\t-from base\t-refused\n",
                "{path}:4: case r: -refused moves one parameter of its parent, not V W",
            ),
            (
                "case\tr\t{W {8}}\t-from base\t-refused\n",
                "{path}:4: case r: -refused moves one parameter of its parent, not none",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-views {simulation}\n",
                "{path}:4: case r: -views: a refused case keeps its parent's values",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-part xc7z020clg400-1\n",
                "{path}:4: case r: -part: a refused case keeps",
            ),
            (
                "case\tr\t{V {1}}\t-from base\t-refused\t-omit {W}\n",
                "{path}:4: case r: -omit: a refused case keeps",
            ),
            (
                "case\tr\t{W {0}}\t-from base\t-refused\t-options {}\n",
                "{path}:4: case r: -options: a refused case keeps its parent's options",
            ),
            (
                "case\tr\t{W {2}}\t-from base\t-options {}\t-lacks {leaf}\n",
                "{path}:4: case r: -lacks withholds an option at its parent's values",
            ),
            (
                "case\tr\t{}\t-from base\t-lacks {leaf}\n",
                "{path}:4: case r: -lacks withholds an option its parent -from takes",
            ),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.HEAD + text, message)


class Ties(TopFiles):
    """A tie: from its anchor case, the parameter moved with its partners, alone, and
    with every partner but one."""

    HEAD = (
        "param\tC\t{int unsigned}\nparam\tPE\t{int unsigned}\t-default\n"
        "param\tM\tstring\t-default\nparam\tA\tint\t-dims {2}\t-default\n"
        "case\tbase\t{C {8} PE {4}}\ncase\tother\t{C {6} PE {2}}\n"
    )

    def test_statements(self):
        _, cases = self.assertReads(
            self.HEAD + "tie\tC\t{6}\t-with {PE {3}}\n"
            'tie\tPE\t{3}\t-with {C {9} M {"x"} A {\'{1, 2}}}\t-from other\n'
            "tie\tC\t{12}\t-with {PE {3}}\n"
        )
        a, b, c = cases.ties
        self.assertEqual(
            (a.name, a.value, a.partners, a.anchor, a.line), ("C", 6, (("PE", 3),), None, 7)
        )
        self.assertEqual(
            (b.partners, b.anchor, b.texts),
            (
                (("C", 9), ("M", "x"), ("A", (1, 2))),
                "other",
                {"PE": "3", "C": "9", "M": '"x"', "A": "'{1, 2}"},
            ),
        )
        self.assertEqual((c.name, c.value), ("C", 12))

    def test_refusals(self):
        for text, message in [
            ("tie\tC\n", "{path}:7: tie takes a name, its braced value and -with"),
            ("tie\tC\t6\t-with {PE {3}}\n", "{path}:7: tie takes a name, its braced value"),
            ("tie\tC\t{6}\n", "{path}:7: tie C: -with {<NAME> {<v>} ...} names its partners"),
            ("tie\tC\t{6}\t-with {}\n", "{path}:7: tie C: -with names one partner or more"),
            ("tie\tC\t{6}\t-with {C {7}}\n", "{path}:7: tie C: -with names one partner or more"),
            ("tie\tC\t{6}\t-with {PE 3}\n", "{path}:7: tie C: -with: PE's value is braced"),
            ("tie\tX\t{6}\t-with {PE {3}}\n", "{path}:7: tie X: X is no stated parameter"),
            ("tie\tC\t{6}\t-with {Q {3}}\n", "{path}:7: tie C: Q is no stated parameter"),
            ("tie\tC\t{-6}\t-with {PE {3}}\n", "{path}:7: tie C: C {-6} is no value of int"),
            ("tie\tC\t{6}\t-with {PE {3}}\t-from none\n", "{path}:7: tie C: -from none, which"),
            (
                "tie\tC\t{6}\t-with {PE {4}}\n",
                "{path}:7: tie C: PE {4} is case base's own value: a tie moves each",
            ),
            (
                "tie\tC\t{6}\t-with {PE {3}}\t-from other\n",
                "{path}:7: tie C: C {6} is case other's own value",
            ),
            (
                "case\tr\t{C {0}}\t-from base\t-refused\ntie\tC\t{6}\t-with {PE {3}}\t-from r\n",
                "{path}:8: tie C: -from r, which is no case the tools accept",
            ),
            ("tie\tC\t{6}\t-with {PE {3}}\t-alone {1}\n", "{path}:7: unknown option -alone"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.HEAD + text, message)


class Consistent(TopFiles):
    """What the reader refuses so that the check never witnesses another value than the
    file states, nor a contract the file contradicts: a literal keeps its width and
    signedness, a bound its type cannot hold, an explicit empty list, a pin two lines
    declare once expanded, a tie that moves a parameter outside its domain."""

    PINS = "clock\tap_clk\npin\ty\tout\n"

    def test_based_literals_keep_width_and_sign(self):
        self.assertEqual(abc_reader.literal("4'shf"), -1)
        self.assertEqual(abc_reader.literal("'shffffffff"), -1)
        self.assertEqual(abc_reader.literal("4'sb0111"), 7)
        self.assertEqual(abc_reader.literal("32'hBA7AD2CA"), 3128611530)
        for text, message in [
            ("2'd4", "2'd4: 4 does not fit its 2 bits"),
            ("1'b2", "1'b2: 2 is no digit of base 'b"),
            ("4'bx01z", "4'bx01z: x z is no digit of base 'b"),
            ("0'd0", "0'd0: a literal of no bits"),
            ("'h1_0000_0000", "'h1_0000_0000: 4294967296 does not fit 32 bits, unsized"),
        ]:
            with self.subTest(text=text), self.assertRaises(abc_reader.Refusal) as caught:
                abc_reader.literal(text)
            self.assertEqual(str(caught.exception), message)

    def test_a_malformed_literal_names_file_and_line(self):
        self.assertRefused(
            self.PINS + "param\tW\t{int unsigned}\ncase\tok\t{W {1'b2}}\n",
            "{path}:4: case ok: W: 1'b2: 2 is no digit of base 'b",
        )

    def test_bounds_and_values_its_type_holds(self):
        for text, message in [
            ("param\tW\t{int unsigned}\t-min -1", "{path}:3: param W: -min -1 is no value of int"),
            ("param\tW\tint\t-max 2147483648", "{path}:3: param W: -max 2147483648 is no value"),
            ("param\tW\tbit\t-max 2", "{path}:3: param W: -max 2 is no value of bit"),
            ("param\tW\tbit\t-packed {2}\t-values {0 4}", "{path}:3: param W: 4 is no value"),
            ("param\tW\t{int unsigned}\t-values {}", "{path}:3: param W: -values {} names no"),
            ("param\tW\tbit\t-synthesis {}", "{path}:3: param W: -synthesis {} names no"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.PINS + text + "\ncase\tok\t{W {1}}\n", message)
        f, _ = self.assertReads(
            self.PINS + "param\tW\tbit\t-packed {2}\t-values {0 1 2 3}\ncase\tok\t{W {1}}\n"
        )
        self.assertEqual(f.param("W").values, (0, 1, 2, 3))

    def test_a_pin_two_lines_declare(self):
        self.assertRefused(
            self.PINS + "pin\tap_clk\tin\nparam\tW\tbit\ncase\tok\t{W {1}}\n",
            "{path}:3: pin ap_clk: declares ap_clk, which clock ap_clk at line 1 declares",
        )
        self.assertRefused(
            self.PINS + "pin\ts_axis_tdata\tin\nstream\ts_axis\treceiver\n"
            "param\tW\tbit\ncase\tok\t{W {1}}\n",
            "{path}:4: stream s_axis: declares s_axis_tdata, which pin s_axis_tdata at line 3",
        )

    def test_a_tie_beyond_its_partners_domain(self):
        head = (
            self.PINS + "param\tW\t{int unsigned}\nparam\tQ\t{int unsigned}\t-default -max 1\n"
            "param\tS\tbit\t-default -synthesis {0}\ncase\tok\t{W {2}}\n"
        )
        self.assertRefused(
            head + "tie\tW\t{4}\t-with {Q {3}}\n",
            "{path}:7: tie W: Q {3} lies outside its stated domain",
        )
        self.assertRefused(
            head + "tie\tW\t{4}\t-with {S {1}}\n",
            "{path}:7: tie W: S {1} lies outside its stated domain",
        )
        self.assertReads(
            head + "case\tsim\t{}\t-from ok\t-views {simulation}\n"
            "tie\tW\t{4}\t-with {S {1}}\t-from sim\n"
        )

    def test_scoped_refused_sides(self):
        f, cases = self.assertReads(
            self.PINS + "param\tW\t{int unsigned}\t-min {3 simulation} -max {8 generator}\n"
            "param\tQ\t{int unsigned}\t-default\n"
            "case\tok\t{W {4}}\n"
            "case\tlow\t{W {1 generator}}\t-from ok\t-refused\n"
            "tie\tW\t{6 generator}\t-with {Q {2}}\n"
        )
        w = f.param("W")
        self.assertEqual(
            (w.minimum, w.min_scope, w.maximum, w.max_scope), (3, "simulation", 8, "generator")
        )
        self.assertEqual(
            (cases.case("low").texts["W"], cases.case("low").scope), ("1", "generator")
        )
        (tie,) = cases.ties
        self.assertEqual((tie.value, tie.texts["W"], tie.scope), (6, "6", "generator"))
        for text, message in [
            (
                "case\tx\t{W {5 simulation}}\t-from ok\n",
                "{path}:6: case x: a scope follows the value",
            ),
            (
                "case\tx\t{W {1} Q {2 simulation}}\t-from ok\t-refused\n",
                "{path}:6: case x: -refused moves one parameter",
            ),
            (
                "case\tx\t{W {1 generator}}\t-from ok\t-refused\t-mentions W\n",
                "{path}:6: case x: -mentions: a generator's refusal prints no message",
            ),
            (
                "case\tx\t{W {1 simulation}}\t-from ok\t-refused\t-tools {xsim}\n",
                "{path}:6: case x: -tools or a scope names who refuses it, not both",
            ),
            ("tie\tW\t{6}\t-with {Q {2 generator}}\n", "{path}:6: tie W: -with: a scope follows"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(
                    self.PINS + "param\tW\t{int unsigned}\nparam\tQ\t{int unsigned}\t-default\n"
                    "case\tok\t{W {4}}\n" + text,
                    message,
                )


class Wiring(TopFiles):
    """A reset's active level and a stream whose pins are not named after it."""

    HEAD = "param\tW\t{int unsigned}\ncase\tbase\t{W {8}}\nclock\tclk\n"

    def test_statements(self):
        f, _ = self.read(
            self.HEAD + "reset\trst\t-clock clk\t-active high\nreset\tap_rst_n\t-clock clk\n"
            "stream\tinput\treceiver\t-pins {tdata idat tvalid ivld tready irdy}\t-clock clk\n"
            "stream\tm_axis\ttransmitter\t-with {tlast}\t-clock clk\n"
        )
        rst, rst_n, s, m = f.declarations[1:]
        self.assertEqual((rst.active, rst_n.active), ("high", "low"))
        self.assertEqual(s.signals, {"tdata": "idat", "tvalid": "ivld", "tready": "irdy"})
        self.assertEqual(
            m.signals,
            {
                "tdata": "m_axis_tdata",
                "tvalid": "m_axis_tvalid",
                "tready": "m_axis_tready",
                "tlast": "m_axis_tlast",
            },
        )

    def test_refusals(self):
        for text, message in [
            ("reset\trst\t-clock clk\t-active rising\n", "{path}:4: reset rst: -active low|high"),
            (
                "stream\tx\treceiver\t-pins {tdata idat tvalid ivld}\t-clock clk\n",
                "{path}:4: stream x: -pins names the pin of each of its signals",
            ),
            (
                (
                    "stream\tx\treceiver\t-pins {tdata idat tvalid ivld tready irdy}"
                    "\t-with {tlast}\t-clock clk\n"
                ),
                "{path}:4: stream x: -pins names the pin of each of its signals, {tdata <pin>",
            ),
            (
                "stream\tx\treceiver\t-pins {tdata idat tvalid ivld tready}\t-clock clk\n",
                "{path}:4: stream x: -pins names the pin of each",
            ),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.HEAD + text, message)


class Unstated(TopFiles):
    """A guard the format cannot state, listed with its parameters and source lines."""

    HEAD = "param\tC\t{int unsigned}\nparam\tPE\t{int unsigned}\ncase\tbase\t{C {8} PE {4}}\n"

    def test_statements(self):
        f, _ = self.read(
            self.HEAD + "unstated\trelation\t{C PE}\t{top.sv:7}\t{C is a multiple of PE}\n"
            "unstated\telement\t{C}\t{a/b.sv:9 top.sv:2}\t{each element is above zero}\n"
        )
        self.assertEqual(
            [(u.kind, u.names, u.sites, u.text, u.line) for u in f.unstated],
            [
                ("relation", ("C", "PE"), (("top.sv", 7),), "C is a multiple of PE", 4),
                (
                    "element",
                    ("C",),
                    (("a/b.sv", 9), ("top.sv", 2)),
                    "each element is above zero",
                    5,
                ),
            ],
        )

    def test_refusals(self):
        for text, message in [
            ("unstated\tcondition\t{C}\t{top.sv:1}\t{x}\n", "{path}:4: unstated takes element"),
            ("unstated\trelation\t{C}\t{top.sv:1}\n", "{path}:4: unstated takes element"),
            ("unstated\trelation\t{}\t{top.sv:1}\t{x}\n", "{path}:4: unstated names the"),
            ("unstated\trelation\t{C}\t{top.sv}\t{x}\n", "{path}:4: unstated: top.sv is no"),
            ("unstated\trelation\t{C}\t{}\t{x}\n", "{path}:4: unstated names its sites"),
            ("unstated\trelation\t{C}\t{top.sv:1}\t{ }\n", "{path}:4: unstated names its sites"),
            ("unstated\trelation\t{X}\t{top.sv:1}\t{x}\n", "{path}:4: unstated: X is no stated"),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.HEAD + text, message)


class ResetEdges(TopFiles):
    """How long a top must be held in reset: its line, the rule it names and what
    `reset_edges()` answers for a binding."""

    HEAD = "param\tW\t{int unsigned}\nparam\tP\tbit\t-default\ncase\tbase\t{W {8}}\n"
    RULE = """\
        def reset_edges(binding):
            if binding["W"] == 7:
                raise ValueError("no W of 7")
            return binding["W"] + binding.get("P", 0), "library", f"top.sv: W is {binding['W']}"
    """
    IP = "component\ttop_ip\tv:l:top:1.0\n"

    def answer(self, text: str, binding: dict, rule: str = RULE) -> "abc_reader.ResetEdges":
        """What `reset_edges()` answers for a binding of the top whose interface is
        the head's and `text`, its rule `rule.py`; nothing is written beside it."""
        interface, _ = planted(self.HEAD + text)
        files = {**self.TOP, "g/top.interface": interface, "g/rule.py": rule}
        with Tree(files) as root:
            try:
                return abc_reader.reset_edges("g/top", binding)
            finally:
                self.assertEqual(
                    sorted(p.name for p in (root / "g").iterdir()),
                    ["rule.py", "top.abc", "top.interface"],
                )

    def test_statement(self):
        f, _ = self.read(self.HEAD + "reset_edges\t2\t-known measured\t{top.sv: two\n\tstages}\n")
        self.assertEqual(
            f.reset_edges, abc_reader.ResetEdges(2, "measured", "top.sv: two stages", 4)
        )
        self.assertIsNone(self.read(self.HEAD)[0].reset_edges)

    def test_a_number_answers_for_every_binding(self):
        found = self.answer("reset_edges 1 -known read {top.sv: x}\n", {"W": 3})
        self.assertEqual((found.edges, found.known, found.why), (1, "read", "top.sv: x"))

    def test_a_rule_answers_for_a_binding(self):
        line = "reset_edges -rule rule.py {top.sv: its stages}\n"
        found = self.answer(line, {"W": 3, "P": 1})
        self.assertEqual((found.edges, found.known, found.why), (4, "library", "top.sv: W is 3"))
        self.assertEqual((found.rule.name, found.line), ("rule.py", 4))
        self.assertEqual(self.answer(line, {"W": 3}).edges, 3)

    def test_an_answer_refused(self):
        line = "reset_edges -rule rule.py {x}\n"
        fixed = "def reset_edges(binding):\n    return %s\n"
        for binding, rule, message in [
            ({"W": 1, "V": 2}, self.RULE, "top.interface:4: reset_edges: V is no stated parameter"),
            ({"W": -1}, self.RULE, "reset_edges: W -1 is no value of int unsigned"),
            ({"P": 1}, self.RULE, "the binding omits W, which has no default"),
            ({"W": 7}, self.RULE, "reset_edges: rule.py: no W of 7"),
            ({"W": 1}, "x = 1\n", "a -rule script has a function reset_edges(binding)"),
            ({"W": 1}, fixed % "0, 'read', 'x'", "rule.py answers 0, 'read': a number of"),
            ({"W": 1}, fixed % "True, 'read', 'x'", "rule.py answers True, 'read': a number"),
            ({"W": 1}, fixed % "1, 'guessed', 'x'", "rule.py answers 1, 'guessed': a number"),
        ]:
            with self.subTest(message=message):
                with self.assertRaises(abc_reader.Refusal) as caught:
                    self.answer(line, binding, textwrap.dedent(rule))
                self.assertIn(message, str(caught.exception))

    def test_a_top_that_states_none_is_refused(self):
        with self.assertRaises(abc_reader.Refusal) as caught:
            self.answer("", {"W": 1})
        self.assertIn("top.interface: states no reset_edges", str(caught.exception))

    def test_refusals(self):
        for text, message in [
            ("reset_edges\n", "{path}:4: reset_edges ends in why, braced"),
            ("reset_edges 1 -known read why\n", "{path}:4: reset_edges ends in why, braced"),
            ("reset_edges 1 -known read { }\n", "{path}:4: reset_edges says why, not {}"),
            ("reset_edges {x}\n", "{path}:4: reset_edges takes a number of edges with -known"),
            ("reset_edges 0 -known read {x}\n", "{path}:4: reset_edges 0: a reset is seen by"),
            ("reset_edges two -known read {x}\n", "{path}:4: reset_edges: two: not a literal"),
            ("reset_edges 1 {x}\n", "{path}:4: reset_edges 1: -known measured|read|library"),
            ("reset_edges 1 -known guessed {x}\n", "{path}:4: reset_edges 1: -known measured|"),
            ("reset_edges 1 -rule r.py {x}\n", "{path}:4: unknown option -rule"),
            ("reset_edges -rule r.py -known read {x}\n", "{path}:4: unknown option -known"),
            ("reset_edges -rule ../r.py {x}\n", "{path}:4: reset_edges: -rule ../r.py is not"),
            ("reset_edges -rule r.tcl {x}\n", "{path}:4: reset_edges: -rule r.tcl is not"),
            (
                "reset_edges 1 -known read {x}\nreset_edges 2 -known read {x}\n",
                "{path}:5: reset_edges stated twice",
            ),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.HEAD + text, message)
        with self.assertRaises(abc_reader.NotFound) as caught:
            self.read(self.HEAD + "reset_edges -rule r.py {x}\n")
        self.assertIn("top.interface:4: reset_edges: -rule r.py: ", str(caught.exception))

    def test_a_packaged_ip_states_its_reset_alone(self):
        line = "reset_edges 1 -known read {x}\n"
        with Tree({"g/top.abc": self.IP, "g/top.interface": line}) as root:
            f, held = abc_reader.interface("g/top"), abc_reader.cases("g/top")
            self.assertEqual((f.params, f.declarations, f.clockless), ((), (), False))
            self.assertEqual((held.all, held.views), ((), ()))
            self.assertEqual(abc_reader.reset_edges("g/top", {"SIG": 1}).edges, 1)
            self.assertEqual(abc_reader.component("g/top"), (root / "g/top_ip", "v:l:top:1.0"))
            (root / "g/top.cases").write_text("case base {}\n")
            with self.assertRaisesRegex(abc_reader.Refusal, "top.cases: a packaged IP has no case"):
                abc_reader.cases("g/top")
        # another module's IP in its closure makes it none
        files = {"g/ip.abc": self.IP.replace(":top:", ":ip:"), "g/top.abc": "import ip\n"}
        with Tree({**files, "g/top.interface": line}) as root:
            self.assertIsNone(abc_reader.component("g/top"))
            with self.assertRaises(abc_reader.Refusal) as caught:
                abc_reader.interface("g/top")
            self.assertEqual(str(caught.exception), f"{root / 'g/top.interface'}: states no pin")

    def test_a_packaged_ip_that_states_more_is_refused(self):
        rule = {"g/rule.py": textwrap.dedent(self.RULE)}
        for text in (
            "clock ap_clk\nreset_edges 1 -known read {x}\n",
            "param W int\nreset_edges 1 -known read {x}\n",
            "reset_edges -rule rule.py {x}\n",
            "\n",
        ):
            with (
                self.subTest(text=text),
                Tree({"g/top.abc": self.IP, "g/top.interface": text, **rule}),
                self.assertRaises(abc_reader.Refusal) as caught,
            ):
                abc_reader.interface("g/top")
            self.assertIn("the interface of a packaged IP states a number", str(caught.exception))


class Clockless(TopFiles):
    """A top without a clock line is clockless: its streams and pins name no clock,
    and it declares no reset, no bus and no -clock."""

    CASE = "param\tW\t{int unsigned}\ncase\tbase\t{W {8}}\n"

    def test_streams_and_pins(self):
        f, _ = self.assertReads(
            self.CASE + "stream\ts_axis\treceiver\nstream\tm_axis\ttransmitter\n"
            "pin\tival\tin\t-tie {0}\npin\tfval\tout\n"
        )
        r = abc_reader
        self.assertEqual(
            f.declarations,
            (
                r.Stream("s_axis", "receiver", 3, (), None),
                r.Stream("m_axis", "transmitter", 4, (), None),
                r.Pin("ival", "in", 5, None, 0),
                r.Pin("fval", "out", 6, None),
            ),
        )
        self.assertTrue(f.clockless)
        self.assertFalse(self.read(self.CASE + "clock\tap_clk\n")[0].clockless)

    def test_a_clocked_top_defaults_its_lines_to_ap_clk(self):
        f, _ = self.read(self.CASE + "stream\ts_axis\treceiver\nclock\tap_clk\n")
        self.assertEqual(f.declarations[0].clock, "ap_clk")

    def test_registered_lines_refused(self):
        for text, message in [
            ("reset\tap_rst_n\n", "{path}:3: reset ap_rst_n: a reset, but no clock line"),
            ("axilite\n", "{path}:3: axilite s_axilite: a registered bus, but no clock line"),
            ("aximm\tddr\t-read\n", "{path}:3: aximm ddr: a registered bus, but no clock"),
            (
                "stream\ts_axis\treceiver\t-clock ap_clk\n",
                "{path}:3: stream s_axis: registered to the clock ap_clk, but no clock line",
            ),
            (
                "pin\tgo\tin\t-clock clk\n",
                "{path}:3: pin go: registered to the clock clk, but no clock line",
            ),
        ]:
            with self.subTest(text=text):
                self.assertRefused(self.CASE + text, message)


class CaseWithoutOptions(TopFiles):
    """A case of a top whose closure declares none states none."""

    def test_none(self):
        _, cases = self.read(
            "param\tW\t{int unsigned}\ncase\ta\t{W {1}}\ncase\tb\t{W {1}}\t-options {}\n"
        )
        self.assertEqual([c.options for c in cases.all], [(), ()])

    def test_a_name_refused(self):
        self.assertRefused(
            "param\tW\t{int unsigned}\ncase\ta\t{W {1}}\t-options {x}\n",
            "{path}:2: case a: -options: g/top: option x is reached on no import -option of"
            " its closure as selected; it declares none",
        )


if __name__ == "__main__":
    unittest.main()
