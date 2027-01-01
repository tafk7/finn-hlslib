#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of hbc_interface.py: what it reads of the compiler's and the tool's outputs, and that an
interface or a case which says otherwise than they do fails the check. Vitis HLS is a script here that
answers with a report written for a case. The cases that compile need g++ and the Vitis HLS
headers (HLS_INCLUDE, or include/ beside vitis-run) and are skipped without them.

Usage: python3 hls/hbc_interface_test.py [-v]
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))

import hbc_interface as check  # noqa: E402
from hbc_reader_test import plant  # noqa: E402


def _headers() -> str | None:
    given = os.environ.get("HLS_INCLUDE")
    tool = shutil.which("vitis-run")
    if given is None and tool is not None:
        given = str(Path(tool).resolve().parents[1] / "include")
    return (
        given if given and shutil.which("g++") and Path(given, "hls_stream.h").is_file() else None
    )


HEADERS = _headers()


class Resolved(unittest.TestCase):
    """The overload a function the compiler resolved is, by its demangled name."""

    def test_each_form_of_operand(self) -> None:
        beats = "hls::stream<tensor<ap_int<8>, 2u>, 0>&"
        for name, found in [
            (
                f"void finn::Move::execute<tensor<ap_int<8>, 2u> >({beats}, {beats})",
                ("Move", "move"),
            ),
            (
                "void finn::Concat<3u, 1u>::execute<ap_uint<8>, ap_uint<8> >"
                "(hls::stream<ap_uint<8>, 0>&, hls::stream<ap_uint<8>, 0> (&) [2])",
                ("Concat", "array"),
            ),
            (
                "void finn::Concat<3u, 1u>::execute<ap_uint<8>, ap_uint<8>, ap_int<4> >"
                "(hls::stream<ap_uint<8>, 0>&, hls::stream<ap_uint<8>, 0>&, hls::stream<ap_int<4>, 0>&)",
                ("Concat", "sources"),
            ),
            (
                "finn::LookupExt<4u, 2u, ap_uint<8>, ap_uint<32> >::execute"
                "(hls::stream<ap_uint<8>, 0>&, hls::stream<ap_uint<32>, 0>&, ap_uint<32> const*,"
                " unsigned int, unsigned int&, bool&)",
                ("LookupExt", "external"),
            ),
            (
                "void finn::Thresholding<1u, 2u, 1u, ap_int<8>, true, 0, 1u, 512u, 0u>::execute"
                "<ap_int<8>, ap_uint<1> >(hls::stream<tensor<ap_int<8>, 1u>, 0>&,"
                " hls::stream<tensor<ap_uint<1>, 1u>, 0>&,"
                " hls::stream<finn::thresholding_cfg_t<ap_int<8>, 1u>, 0>&,"
                " hls::stream<ap_int<8>, 0>&)",
                ("Thresholding", "writable"),
            ),
        ]:
            with self.subTest(found):
                self.assertEqual(check.called(name), found)

    def test_the_four_of_a_dot_product(self) -> None:
        kernel = "void finn::Dotp<2u, 3u, 4u, ap_int<16>, ap_resource_dflt>::execute"
        sums = "hls::stream<tensor<ap_int<16>, 2u>, 0>&"
        for weights, own in [
            ("hls::stream<tensor<ap_int<4>, 2u, 3u>, 0>&", "streamed"),
            ("ap_int<4> const (&) [4][2][3]", "embedded"),
            ("Weights const&", "embedded"),
        ]:
            for beat, lanes in [("3u", "dense"), ("3u, 2u", "depthwise")]:
                source = f"hls::stream<flit_t<tensor<ap_int<8>, {beat}> >, 0>&"
                with self.subTest(weights=weights, beat=beat):
                    name = f"{kernel}<ap_int<4>, ap_int<8> >({weights}, {source}, {sums})"
                    self.assertEqual(check.called(name), ("Dotp", f"{own}_{lanes}"))

    def test_a_class_no_interface_describes(self) -> None:
        self.assertIsNone(check.called("finn::DWC<int, 1u, 2u>::execute(hls::stream<int, 0>&)"))

    def test_an_overload_the_interface_has_not(self) -> None:
        with self.assertRaisesRegex(ValueError, "is 0 of finn::Move's overloads"):
            check.called("void finn::Move::execute<int>(hls::stream<int, 0>&, int)")


REPORT = """\
* Top Function Arguments
+----------+-----------+------------------------------------+
| Argument | Direction | Datatype                           |
+----------+-----------+------------------------------------+
| src      | in        | stream<ap_uint<8>, 0>&             |
| dst      | out       | stream<ap_uint<8>, 0>&             |
+----------+-----------+------------------------------------+

* SW-to-HW Mapping
+----------+--------------+-----------+----------+
| Argument | HW Interface | HW Type   | HW Usage |
+----------+--------------+-----------+----------+
| src      | src          | interface |          |
| dst      | dst          | interface |          |
+----------+--------------+-----------+----------+

"""
PORTS = """\
<profile><RtlPorts><name>src_TDATA</name><Dir>in</Dir></RtlPorts>
<RtlPorts><name>src_TREADY</name><Dir>out</Dir></RtlPorts>
<RtlPorts><name>dst_TDATA</name><Dir>out</Dir></RtlPorts></profile>
"""


class Reports(unittest.TestCase):
    """The interface Vitis HLS reports of a top."""

    def test_the_arguments(self) -> None:
        self.assertEqual(check.arguments(REPORT), {"src": "in", "dst": "out"})

    def test_the_interfaces(self) -> None:
        """An argument the tool renames, an array's two, and a register, which is none."""
        rows = "| src      | src_r        | interface |          |\n" + "".join(
            f"| words    | {name} | {kind} |          |\n"
            for name, kind in [
                ("words_0", "interface"),
                ("words_1", "interface"),
                ("w", "register"),
            ]
        )
        report = REPORT.replace("| src      | src          | interface |          |\n", rows)
        self.assertEqual(
            check.interfaces(report),
            {"src": ["src_r"], "words": ["words_0", "words_1"], "dst": ["dst"]},
        )

    def test_the_ports(self) -> None:
        self.assertEqual(check.tdata(PORTS), {"src_TDATA": "in", "dst_TDATA": "out"})


HEADER = """\
#include <hls_stream.h>
#include "utils.hpp"
namespace finn {
template<typename  T, unsigned  N>
class Kern {
	static_assert(N > 1, "N is above one.");
public:
	struct { unsigned  n = 0; }  rst;
	void execute(hls::stream<T> &src, hls::stream<T> &dst) { if(rst.n++ < N)  dst.write(src.read()); }
	void execute(T const *src, hls::stream<T> &dst) { dst.write(src[0]); }
};
}
"""
TEXT = """\
class Kern {a kernel}
	reset {n}
	execute stream -reads src -writes dst -where {src {hls::stream<T>}} {}
	execute memory -reads src -writes dst -where {src {T const*}} {}
	case beats -bind {T {ap_uint<8>} N {3}} -calls stream {src {hls::stream<ap_uint<8>>} dst {hls::stream<ap_uint<8>>}}
	case words -bind {T {ap_uint<8>} N {3}} -calls memory {src {ap_uint<8> const*} dst {hls::stream<ap_uint<8>>}}
	case one -from beats -bind {N {1}} -refused {the header's own bound}
	case kind -from beats -bind {N {bool}} -refused {N is a number}
"""
KERN_TEST = {
    "kern.hbc": """\
source [file join [file dirname [info script]] ../hbc.tcl]
run_test kern
""",
    "kern_top.cpp": """\
#include "shape/kern.hpp"
static finn::Kern<ap_uint<8>, 3>  kern;
void kern_top(hls::stream<ap_uint<8>> &src, hls::stream<ap_uint<8>> &dst) { kern.execute(src, dst); }
void kern_top_reset() { finn::reset_csim(kern); }
""",
    "kern_tb.cpp": """\
#include "shape/kern.hpp"
void kern_top(hls::stream<ap_uint<8>> &src, hls::stream<ap_uint<8>> &dst);
void kern_top_reset();
static finn::Kern<ap_uint<8>, 3>  beside;
int main() {
	hls::stream<ap_uint<8>>  src, dst;
	ap_uint<8> const  words[1] = { 1 };
	kern_top(src, dst);
	kern_top_reset();
	beside.execute(words, dst);
}
""",
}


@unittest.skipIf(HEADERS is None, "no g++ or no Vitis HLS headers")
class Checked(unittest.TestCase):
    """The check of a small library's interface, and of one that says otherwise."""

    TOOL: ClassVar[str] = """\
#!/bin/bash
mkdir -p top.hls/sol1/syn/report
cp "$REPORTS/csynth.rpt" "$REPORTS/top_csynth.xml" top.hls/sol1/syn/report/
echo "RELEASE 2025.2"
"""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "hls" / "shape").mkdir(parents=True)
        (self.root / "rtl").mkdir()
        for name in ("hbc_reader.py", "hbc_interface.py", *(p.name for p in HERE.glob("*.hpp"))):
            shutil.copy(HERE / name, self.root / "hls")
        shutil.copy(HERE.parent / "rtl" / "abc_reader.py", self.root / "rtl")
        (self.root / "hls" / "shape" / "kern.hpp").write_text(HEADER)
        (self.root / "csynth.rpt").write_text(REPORT)
        (self.root / "top_csynth.xml").write_text(PORTS)
        tool = self.root / "bin" / "vitis-run"
        tool.parent.mkdir()
        tool.write_text(self.TOOL)
        tool.chmod(0o755)

    def run_check(self, text: str, *options: str) -> tuple[int, str]:
        plant(self.root / "hls" / "shape" / "kern.hpp", text)
        ran = subprocess.run(
            [sys.executable, "-B", str(self.root / "hls" / "hbc_interface.py"), "check", *options]
            + ["shape/kern", str(self.root / "work")],
            env={
                **os.environ,
                "HLS_INCLUDE": str(HEADERS),
                "REPORTS": str(self.root),
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
        )
        return ran.returncode, ran.stdout + ran.stderr

    def test_an_interface_that_holds(self) -> None:
        status, text = self.run_check(TEXT)
        self.assertEqual((status, "Error" in text), (0, False), text)
        self.assertIn("2 cases accepted and 2 refused, 1 of them by the reader", text)
        self.assertIn("2 of 2 overloads synthesized; 0 faults", text)
        record = json.loads((self.root / "work" / "record.json").read_text())
        self.assertEqual([t["release"] for t in record["tops"]], ["2025.2", "2025.2"])
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_planted_cases(self) -> None:
        for name, old, new, message in [
            (
                "a case of the other overload",
                "-calls stream {src {hls::stream<ap_uint<8>>}",
                "-calls stream {src {ap_uint<8> const*}",
                "the reader selects memory, the case names stream",
            ),
            (
                "an accepted case the compiler refuses",
                "case one -from beats -bind {N {1}} -refused {the header's own bound}",
                "case one -bind {T {ap_uint<8>} N {1}} -calls stream {src {hls::stream<ap_uint<8>>}"
                " dst {hls::stream<ap_uint<8>>}}",
                "it does not compile: static assertion failed: N is above one",
            ),
            (
                "a refused case the compiler accepts",
                "{N {1}}",
                "{N {2}}",
                "the compiler accepts it",
            ),
        ]:
            with self.subTest(name):
                self.assertIn(old, TEXT)
                status, text = self.run_check(TEXT.replace(old, new, 1), "--no-tool")
                self.assertEqual(status, 1, text)
                self.assertIn(message, text)

    def test_planted_directions(self) -> None:
        """The interface says the stream is read; the tool's report and its port say each of them
        otherwise in turn."""
        for file, old, new, message in [
            (
                "csynth.rpt",
                "| src      | in ",
                "| src      | out",
                "src: the interface says in, Vitis HLS",
            ),
            ("top_csynth.xml", "src_TDATA</name><Dir>in", "src_TDATA</name><Dir>out", "the ports"),
            ("top_csynth.xml", "src_TDATA", "arc_TDATA", "have no TDATA"),
        ]:
            with self.subTest(new):
                path = self.root / file
                whole = path.read_text()
                self.assertIn(old, whole)
                path.write_text(whole.replace(old, new))
                status, text = self.run_check(TEXT)
                path.write_text(whole)
                self.assertEqual(status, 1, text)
                self.assertIn(message, text)

    def test_a_port_the_tool_renames(self) -> None:
        """Vitis HLS renames an argument whose name an HDL reserves, as its report says: the port
        is found by the name it has there, and its direction is held as any other's."""
        (self.root / "csynth.rpt").write_text(
            REPORT.replace("| src      | src          |", "| src      | src_r        |")
        )
        for way, status, message in [
            ("in", 0, "2 of 2 overloads synthesized; 0 faults"),
            ("out", 1, "src: the interface says in, the ports {'src_r_TDATA': 'out'}"),
        ]:
            with self.subTest(way):
                (self.root / "top_csynth.xml").write_text(
                    PORTS.replace("src_TDATA</name><Dir>in", f"src_r_TDATA</name><Dir>{way}")
                )
                found, text = self.run_check(TEXT)
                self.assertEqual(found, status, text)
                self.assertIn(message, text)

    def test_the_report(self) -> None:
        """The top calls the overload with a stream, and the testbench runs the other beside it:
        the C simulation is a witness of both, the co-simulation of the top's alone. A stage
        that passed with other sources is none, and an overload no test calls is listed."""
        shape = self.root / "hls" / "shape"
        for name, text in KERN_TEST.items():
            (shape / name).write_text(text)
        shutil.copy(HERE / "hbc.tcl", self.root / "hls")
        build = self.root / "build" / "hls" / "shape"
        environment = {**os.environ, "HLS_INCLUDE": str(HEADERS), "MAX_WORKERS": "2"}

        def ask(command: str, *rest: str) -> str:
            return subprocess.run(
                [sys.executable, "-B", str(self.root / "hls" / "hbc_interface.py"), command, *rest],
                env=environment, capture_output=True, text=True, check=True,
            ).stdout  # fmt: skip

        def rows() -> tuple[str, dict[str, list[str]]]:
            first, *lines = ask("report", str(self.root / "work")).splitlines()
            cells = [re.split(r"\s{2,}", line) for line in lines]
            return first, {c[1]: c[2:] for c in cells if c[0] == "Kern"}

        plant(shape / "kern.hpp", TEXT)
        _, found = rows()
        nothing = ["untested", "untested"]
        self.assertEqual(
            found["stream"], [*nothing, "not run", "not run", "not run", "untested", "shape/kern"]
        )
        self.assertEqual(
            found["memory"], [*nothing, "not run", "untested", "not run", "untested", "shape/kern"]
        )

        self.run_check(TEXT)
        (build / "kern.interface").mkdir(parents=True)
        shutil.copy(self.root / "work" / "record.json", build / "kern.interface")
        passed = "".join(
            f"{stage} 2025.2 {ask('digest').strip()}\n" for stage in ("csim", "csynth", "cosim")
        )
        (build / "kern.passed").write_text(passed)
        first, found = rows()
        self.assertTrue(first.startswith("1 of 2 overloads of 1 kernels have every witness"), first)
        self.assertEqual(
            found["stream"],
            ["1, 2 refused", *["2025.2"] * 4, "untested", "shape/kern"],
        )
        self.assertEqual(
            found["memory"],
            ["1, 2 refused", "2025.2", "2025.2", "untested", "2025.2", "untested", "shape/kern"],
        )

        with (shape / "kern_top.cpp").open("a") as top:
            top.write("// changed\n")
        first, found = rows()
        self.assertTrue(first.startswith("0 of 2 overloads"), first)
        self.assertEqual(found["stream"][2:5], ["other sources", "other sources", "not run"])


if __name__ == "__main__":
    unittest.main()
