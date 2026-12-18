#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of abc_reader.py: on the library's own .abc files, and on small trees
written for a case. Standard library only, no Vivado.

Usage: python3 rtl/abc_reader_test.py [-v]
"""

import importlib.util
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent
SPIRIT = "http://www.spiritconsortium.org/XMLSchema/SPIRIT/1685-2009"
_spec = importlib.util.spec_from_file_location("abc_reader", HERE / "abc_reader.py")
abc_reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(abc_reader)


def names(srcs: list) -> list[str]:
    return [s.path.name for s in srcs]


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

    def test_sources_carry_no_constraint_fields(self):
        for s in abc_reader.sources("infra/clk2x_domain"):
            if s.kind != "xdc":
                self.assertEqual((s.steps, s.ref), ((), None))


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


if __name__ == "__main__":
    unittest.main()
