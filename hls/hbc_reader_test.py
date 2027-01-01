#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Tests of hbc_reader.py: on the library's own headers and interfaces, and on small ones written
for a case. Standard library only, no compiler (hbc_interface.py holds an interface to one).

Usage: python3 hls/hbc_reader_test.py [-v]
"""

import importlib.util
import re
import shutil
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

HERE = Path(__file__).resolve().parent


def load(root: Path) -> ModuleType:
    "The reader of the library at root, a module of its own."
    path = root / "hls" / "hbc_reader.py"
    name = "hbc_reader_%d" % len(sys.modules)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.dont_write_bytecode = True
reader = load(HERE.parent)

BYTES = "tensor<ap_int<8>, 2>"
BEATS = f"hls::stream<{BYTES}>"


class TheLibrary(unittest.TestCase):
    """The descriptions of the library's own headers."""

    def test_every_interface_is_read_with_its_cases(self) -> None:
        headers = reader.headers()
        self.assertEqual(len(headers), 19)
        kernels = [k.name for h in headers for k in reader.interface(h).kernels]
        self.assertEqual(len(kernels), len(set(kernels)))
        self.assertEqual(len(kernels), 27)
        self.assertEqual({c.kernel for h in headers for c in reader.cases(h)}, set(kernels))

    def test_no_file_stands_alone(self) -> None:
        "A file under a name no reader knows would be read by nothing and missed by no one."
        found = {
            suffix: sorted(
                str(p.relative_to(HERE).with_suffix("")) for p in HERE.rglob("*" + suffix)
            )
            for suffix in (".facts", ".interface", ".cases")
        }
        self.assertEqual(found[".facts"], [], "the name before the file was split")
        self.assertEqual(found[".cases"], found[".interface"])

    def test_the_template_parameters_are_the_headers(self) -> None:
        crop = reader.kernel("Crop")
        self.assertEqual(crop.header, "shape/crop.hpp")
        self.assertEqual(
            [(f.name, f.kind, f.default) for f in crop.formals],
            [
                ("T", "type", None),
                *[(n, "unsigned", None) for n in ("H", "W", "CF", "CROP_N")],
                ("CROP_E", "unsigned", "CROP_N"),
                ("CROP_S", "unsigned", "CROP_N"),
                ("CROP_W", "unsigned", "CROP_E"),
            ],
        )

    def test_the_overloads_in_the_headers_order_of_operands(self) -> None:
        found = {
            form.name: [(o.name, o.carried, o.reads, o.writes) for o in form.operands]
            for form in reader.kernel("LookupExt").overloads
        }
        self.assertEqual(
            found,
            {
                "external": [
                    ("in0", "stream", True, False),
                    ("out", "stream", False, True),
                    ("mem", "memory", True, False),
                    ("size", "value", False, False),
                    ("oob_count", "register", True, True),
                    ("oob_irq", "register", False, True),
                ]
            },
        )

    def test_what_a_reset_clears_and_what_is_initialized(self) -> None:
        self.assertIsNone(reader.kernel("Move").reset)
        self.assertIsNotNone(reader.kernel("SoftMax").reset)
        self.assertEqual(reader.kernel("Thresholding").initialized, "mem")
        self.assertIsNone(reader.kernel("Crop").initialized)

    def test_a_name_no_interface_describes(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "finn::DWC: no interface file describes it"):
            reader.kernel("DWC")


class Specializations(unittest.TestCase):
    """A kernel's type from values by name."""

    CROP: ClassVar[dict[str, str]] = {"T": BYTES, "H": "5", "W": "7", "CF": "2", "CROP_N": "1"}

    def refused(self, name: str, binding: dict[str, object], message: str) -> None:
        with self.assertRaisesRegex(ValueError, message):
            reader.specialization(reader.kernel(name), binding)

    def test_the_headers_order_whatever_the_callers(self) -> None:
        binding = dict(reversed(self.CROP.items()))
        self.assertEqual(
            reader.specialization(reader.kernel("Crop"), binding),
            f"finn::Crop<{BYTES}, 5, 7, 2, 1>",
        )

    def test_a_kernel_without_parameters(self) -> None:
        self.assertEqual(reader.specialization(reader.kernel("Move"), {}), "finn::Move")

    def test_names(self) -> None:
        self.refused("Crop", {**self.CROP, "CROP_X": "1"}, "has no parameter CROP_X")
        without = {k: v for k, v in self.CROP.items() if k != "W"}
        self.refused("Crop", without, "needs W")
        self.refused("Crop", {**self.CROP, "CROP_S": "1"}, "CROP_S is given and CROP_E before it")

    def test_kinds(self) -> None:
        self.refused("Crop", {**self.CROP, "T": "8"}, "T is a type; 8 is none")
        self.refused("Crop", {**self.CROP, "H": "ap_int<5>"}, "H is of type unsigned")
        self.refused("Crop", {**self.CROP, "H": "-5"}, "H is of type unsigned")
        self.refused("Crop", {**self.CROP, "H": "HEIGHT"}, "H is of type unsigned")
        pad = {"T": BYTES, "H": "4", "W": "5", "CF": "3", "PAD_N": "1", "PAD_E": "1"}
        pad.update(PAD_S="1", PAD_W="1", SY="1", SX="1")
        self.refused("Pad", {**pad, "EAGER": "1"}, "EAGER is true or false")
        self.assertIn(
            ", true>", reader.specialization(reader.kernel("Pad"), {**pad, "EAGER": "true"})
        )

    def test_a_value_of_an_enumeration(self) -> None:
        binding = {
            "T": "ap_int<8>",
            "SIMD": "1",
            "H": "6",
            "W": "7",
            "CF": "1",
            "KH": "3",
            "KW": "3",
        }
        binding.update(SH="1", SW="1", DH="1", DW="1", L="1", G="3", NF="1")
        window = reader.kernel("Window")
        binding["SELECT"] = "finn::window_select_e::SHIFT"
        self.assertTrue(
            reader.specialization(window, binding).endswith(", finn::window_select_e::SHIFT>")
        )
        self.refused(
            "Window", {**binding, "SELECT": "finn::window_select_e::NONE"}, "no value of it"
        )
        self.refused("Window", {**binding, "SELECT": "finn::window_ram_e::AUTO"}, "no value of it")

    def test_a_type_of_those_a_kernel_takes(self) -> None:
        self.refused("Pool", {"F": BYTES}, "F is one of MaxPool, SumPool, AvgPool, QuantAvgPool")

    def test_a_default_no_use_takes(self) -> None:
        self.refused("LookupExt", {"EmbeddingSize": "4", "EmbeddingAlign": "2"}, "needs T_SRC")

    def test_packs(self) -> None:
        nest = {"T": BYTES, "M": "-1", "V": ("24", ("3", "8"), ("8", "1"))}
        self.assertEqual(
            reader.specialization(reader.kernel("InputGen"), nest),
            f"finn::InputGen<{BYTES}, -1, 24, 3, 8, 8, 1>",
        )
        for value, message in [
            ("24", "is given as words"),
            (("24",), "is given as words"),
            (("24", "3", "8"), "a group of V is"),
            ((("3", "8"),), "is given as words"),
            (("24", ("3", "8", "1")), "a group of V is"),
            (("24", ("0", "8")), "count >= 1"),
        ]:
            with self.subTest(value):
                self.refused("InputGen", {**nest, "V": value}, message)
        self.refused("UpsampleNN", {"T": BYTES, "V": (("3", "2"),)}, "out >= in")
        self.refused("Concat", {"C": (("3",), ("0",))}, "beats >= 1")


class Overloads(unittest.TestCase):
    """The overload operands select."""

    DOTP: ClassVar[dict[str, str]] = {"PE": "2", "SIMD": "3", "WMEM": "4", "TA": "ap_int<16>"}
    ROWS: ClassVar[str] = "hls::stream<tensor<ap_int<4>, 2, 3>>"
    TABLE: ClassVar[str] = "ap_int<4> const[4][2][3]"
    DENSE: ClassVar[str] = "hls::stream<flit_t<tensor<ap_int<8>, 3>>>"
    LANES: ClassVar[str] = "hls::stream<flit_t<tensor<ap_int<8>, 3, 2>>>"
    SUMS: ClassVar[str] = "hls::stream<tensor<ap_int<16>, 2>>"

    def selected(self, name: str, binding: dict[str, object], operands: dict[str, object]) -> str:
        return str(reader.overload(reader.kernel(name), binding, operands).name)

    def refused(
        self, name: str, binding: dict[str, object], operands: dict[str, object], message: str
    ) -> None:
        with self.assertRaisesRegex(ValueError, message):
            self.selected(name, binding, operands)

    def test_operands_of_one_name_told_apart_by_their_types(self) -> None:
        for wgt, src, name in [
            (self.ROWS, self.DENSE, "streamed_dense"),
            (self.ROWS, self.LANES, "streamed_depthwise"),
            (self.TABLE, self.DENSE, "embedded_dense"),
            ("finn::Weights<4>", self.LANES, "embedded_depthwise"),
        ]:
            with self.subTest(name):
                operands = {"wgt": wgt, "src": src, "dst": self.SUMS}
                self.assertEqual(self.selected("Dotp", self.DOTP, operands), name)

    def test_a_type_no_overload_takes(self) -> None:
        operands = {"wgt": self.ROWS, "src": self.DENSE, "dst": self.SUMS}
        for name, given in [
            ("wgt", "hls::stream<tensor<ap_int<4>, 3, 2>>"),  # rows and columns swapped
            ("src", "hls::stream<tensor<ap_int<8>, 3>>"),  # no flits
            ("src", "tensor<ap_int<8>, 3>"),  # no stream
            ("dst", "hls::stream<tensor<ap_int<16>, 3>>"),  # not a sum per row
        ]:
            with self.subTest(given):
                self.refused("Dotp", self.DOTP, {**operands, name: given}, "select no overload")

    def test_names(self) -> None:
        operands = {"wgt": self.ROWS, "src": self.DENSE, "dst": self.SUMS}
        self.refused("Dotp", self.DOTP, {**operands, "cfg": self.ROWS}, "no operand cfg")
        del operands["src"]
        self.refused("Dotp", self.DOTP, operands, "it needs src")

    def test_a_stream_for_each_number_of_a_pack(self) -> None:
        binding = {"C": (("3",), ("1",))}
        wide = "hls::stream<tensor<ap_int<6>, 2>>"
        sources = {"dst": wide, "src": (wide, BEATS)}
        self.assertEqual(self.selected("Concat", binding, sources), "sources")
        self.assertEqual(
            self.selected("Concat", binding, {"dst": wide, "src": wide + "[2]"}), "array"
        )
        message = "src has 3 streams and C 2 groups"
        self.refused("Concat", binding, {"dst": wide, "src": (wide,) * 3}, message)
        self.refused("Concat", binding, {"dst": wide, "src": wide + "[3]"}, message)

    def test_a_streams_type_that_follows_a_parameter(self) -> None:
        nest = {"T": BYTES, "V": ("24", ("3", "8"), ("8", "1"))}
        flits = f"hls::stream<flit_t<{BYTES}>>"
        for marker, given, other in [("-1", BEATS, flits), ("0", flits, BEATS)]:
            with self.subTest(marker):
                binding = {**nest, "M": marker}
                self.assertEqual(
                    self.selected("InputGen", binding, {"src": BEATS, "dst": given}), "replay"
                )
                self.refused("InputGen", binding, {"src": BEATS, "dst": other}, "dst carries dst_t")

    def test_a_table_whose_extents_a_class_computes(self) -> None:
        binding = {"NumChannels": "8", "PE": "2", "MIN": "-8", "MAX": "7"}
        binding.update(TI="ap_int<8>", TO="ap_int<4>")
        operands = {"in": BEATS, "out": "hls::stream<tensor<ap_int<4>, 2>>"}
        ours, other = "finn::RequantParams<4, 2> const", "finn::RequantParams<2, 4> const"
        self.assertEqual(self.selected("Requant", binding, {**operands, "params": ours}), "requant")
        self.refused("Requant", binding, {**operands, "params": other}, "params carries")

    def test_one_type_for_one_parameter(self) -> None:
        self.refused("Move", {}, {"src": BEATS, "dst": "hls::stream<ap_uint<8>>"}, "dst carries T")

    def test_a_template_default_left_out_is_the_default_and_no_other(self) -> None:
        plain = "ap_fixed<8, 4>"
        for given, one in [
            ("ap_fixed<8, 4, AP_TRN, AP_WRAP, 0>", True),
            ("ap_fixed<8, 4, AP_TRN>", True),
            ("ap_fixed<8, 4, AP_RND>", False),
            ("ap_fixed<8, 4, AP_TRN, AP_SAT>", False),
            ("ap_ufixed<8, 4>", False),
        ]:
            for a, b in ((plain, given), (given, plain)):
                with self.subTest(src=a, dst=b):
                    operands = {"src": f"hls::stream<{a}>", "dst": f"hls::stream<{b}>"}
                    if one:
                        self.assertEqual(self.selected("Move", {}, operands), "move")
                    else:
                        self.refused(
                            "Move", {}, operands, "select no overload\n  move: dst carries T"
                        )

    def test_a_default_nothing_here_states_is_the_compilers_to_tell(self) -> None:
        operands = {"src": "hls::stream<word<8>>", "dst": "hls::stream<word<8, 1>>"}
        message = (
            "only the compiler can tell .*\n  move: whether word<8, 1> and word<8> are one type"
        )
        self.refused("Move", {}, operands, message)
        self.refused("Move", {}, {**operands, "dst": "hls::stream<word<9, 1>>"}, "dst carries T")

    def test_an_operand_with_a_default(self) -> None:
        binding = {"T": BYTES, "H": "4", "W": "5", "CF": "3", "PAD_N": "1"}
        operands = {"src": BEATS, "dst": BEATS}
        self.assertEqual(self.selected("Pad", binding, operands), "pad")
        self.assertEqual(self.selected("Pad", binding, {**operands, "pad_val": BYTES}), "pad")
        self.refused("Pad", binding, {**operands, "pad_val": BEATS}, "pad_val is a value")


class Includes(unittest.TestCase):
    """The headers one brings with it."""

    def test_a_headers_own_includes_and_theirs(self) -> None:
        self.assertEqual(reader.included("bipolar.hpp"), ("bipolar.hpp",))
        found = reader.included("nonlin/pool.hpp")
        self.assertEqual(found[0], "nonlin/pool.hpp")
        self.assertLessEqual({"tensor.hpp", "utils.hpp", "bipolar.hpp"}, set(found))
        self.assertNotIn("shape/pad.hpp", found)

    def test_a_header_the_library_has_not(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "infra/move.hpp: no header of the library"):
            reader.included("infra/move.hpp")


HEADER = """\
#include <hls_stream.h>
namespace finn {
/** execute(hls::stream<T> &no, hls::stream<T> &such) */
template<typename  T, unsigned  N, unsigned  M = N>
class Kern {
	T  kept;
	void execute(int  hidden);
public:
	struct { unsigned  n = 0; }  rst;
	void execute(hls::stream<T> &src, hls::stream<T> &dst) { if(N < 3)  dst.write(src.read()); }
};
}
"""
TEXT = """\
class Kern {a kernel}
	reset {n}
	execute run -reads src -writes dst {}
	case one -bind {T {ap_uint<8>} N {3}} -calls run {src {hls::stream<ap_uint<8>>} dst {hls::stream<ap_uint<8>>}}
	case two -from one -bind {T {3}} -refused {T is a type}
"""


def plant(header: Path, text: str) -> None:
    """The interface and the cases beside a header of one class, from a text of both: its case
    lines go to the cases, under the class, and every other line to the interface."""
    lines = text.splitlines(keepends=True)
    cases = [line for line in lines if line.split()[0] == "case"]
    named = [" ".join(line.split()[:2]) + "\n" for line in lines if line.startswith("class")]
    header.with_suffix(".interface").write_text("".join(n for n in lines if n not in cases))
    header.with_suffix(".cases").write_text("".join([*named[:1], *cases]))


class Refusals(unittest.TestCase):
    """An interface that does not fit its header or cases that do not fit it, or that state a
    thing twice or not at all."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "hls" / "shape").mkdir(parents=True)
        (self.root / "rtl").mkdir()
        shutil.copy(HERE / "hbc_reader.py", self.root / "hls")
        shutil.copy(HERE.parent / "rtl" / "abc_reader.py", self.root / "rtl")

    def read(self, text: str = TEXT, header: str = HEADER) -> tuple[Any, Any]:
        self.kern = self.root / "hls" / "shape" / "kern.hpp"
        self.kern.write_text(textwrap.dedent(header))
        plant(self.kern, text)
        found = load(self.root)
        return found.interface("shape/kern"), found.cases("shape/kern")

    def test_the_tree_these_cases_change(self) -> None:
        interface, cases = self.read()
        (kernel,) = interface.kernels
        self.assertEqual([o.name for o in kernel.overloads[0].operands], ["src", "dst"])
        self.assertEqual([c.refused for c in cases], [None, "T is a type"])
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_the_two_files(self) -> None:
        def without(line: str) -> str:
            return "".join(f"{text}\n" for text in TEXT.splitlines() if line not in text)

        def instead(old: str, new: str) -> Callable[[], str]:
            self.assertIn(old, TEXT)
            return lambda: TEXT.replace(old, new)

        for name, text, message in [
            (
                "a class of no such name",
                instead("class Kern", "class Kerr"),
                "declares no such name",
            ),
            ("a class twice", lambda: TEXT + "class Kern {again}\n", "stated twice"),
            ("a class as a type", lambda: "type Kern {a type}\n", "a class has a public execute"),
            ("no line of its state", lambda: without("reset"), "reset or stateless"),
            ("a state denied", instead("reset {n}", "stateless {n}"), "declares Kern::rst"),
            ("an operand left out", instead("-writes dst", ""), "has 0 overloads"),
            (
                "an operand of no such name",
                instead("-writes dst", "-writes out"),
                "has 0 overloads",
            ),
            ("a stream taken", instead("-writes dst", "-takes dst"), "read or written"),
            ("a stream both ways", instead("-reads src", "-reads {src dst}"), "one direction"),
            ("no overload", lambda: without("execute"), "declares 1 execute"),
            ("no case", lambda: without("case"), "every overload has a case"),
            ("a case of no such overload", instead("-calls run", "-calls walk"), "every overload"),
            (
                "two changes",
                instead("-bind {T {3}}", "-bind {T {3} N {4}}"),
                "one parameter changes",
            ),
            ("no reason", instead(" -refused {T is a type}", ""), "changes one thing"),
            ("a case twice", instead("case two", "case one"), "stated twice"),
            ("a directive of no such name", instead("reset {n}", "resets {n}"), "unknown"),
            (
                "a pack that is none",
                instead("reset {n}", "pack N -each n {}\n\treset {n}"),
                "no parameter pack",
            ),
        ]:
            with self.subTest(name), self.assertRaisesRegex((ValueError, OSError), message):
                self.read(text())

    def test_a_directive_in_the_wrong_file(self) -> None:
        self.read()
        interface, cases = (self.kern.with_suffix(s) for s in (".interface", ".cases"))
        for path, line, message in [
            (
                interface,
                "case three -from one",
                "case is a directive of kern.cases, not of kern.int",
            ),
            (interface, "cases three", "unknown directive cases"),
            (cases, "reset {n}", "reset is a directive of kern.interface, not of kern.cases"),
            (cases, "type Fmt", "type is a directive of kern.interface, not of kern.cases"),
        ]:
            whole = path.read_text()
            path.write_text(whole + line + "\n")
            at = f"{path}:{len(whole.splitlines()) + 1}: {message}"
            with self.subTest(line), self.assertRaisesRegex(ValueError, re.escape(at)):
                load(self.root).cases("shape/kern")
            path.write_text(whole)

    def test_the_cases_under_their_classes(self) -> None:
        self.read()
        cases = self.kern.with_suffix(".cases")
        whole = cases.read_text()
        for text, message in [
            (whole.replace("class Kern\n", ""), "case: before the first class"),
            (whole.replace("class Kern\n", "class Kern {a kernel}\n"), "class <Name>"),
            (whole.replace("class Kern", "class Kerr"), "kern.interface states no such class"),
            (whole + "class Kern\n", "class Kern: stated twice"),
            ("", "class Kern: every overload has a case"),
        ]:
            cases.write_text(text)
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                load(self.root).cases("shape/kern")

    def test_the_interface_is_read_without_the_cases(self) -> None:
        "Whoever writes C++ that uses a kernel needs no case of its check, nor is stopped by one."
        self.read()
        cases = self.kern.with_suffix(".cases")
        cases.write_text("case\n")
        self.assertEqual(load(self.root).kernel("Kern").name, "Kern")
        cases.unlink()
        self.assertEqual(load(self.root).kernel("Kern").name, "Kern")
        with self.assertRaisesRegex(FileNotFoundError, "no cases file"):
            load(self.root).cases("shape/kern")

    def test_what_comes_first_is_a_string_or_a_comment(self) -> None:
        for text, left in [
            ('char const *s = "//"; int  x;', 'char const *s = ""; int  x;'),
            ('char  c = \'"\'; int  x; // a "quote"', "char  c = ''; int  x;  "),
            ('int  x; /* "*/ int  y;', "int  x;   int  y;"),
        ]:
            with self.subTest(text):
                self.assertEqual(reader._uncommented(text), left)

    def test_a_default_of_the_librarys_own(self) -> None:
        "The defaults of a described class are its header's, one of them of another parameter."
        self.read(TEXT + "type Fmt {a type}\n", HEADER.replace("/** execute", """\
template<unsigned  N, unsigned  M = N, bool  B = false> struct Fmt { };
/** execute"""))  # fmt: skip
        found = load(self.root)
        kern = found.kernel("Kern")
        for given, fits in (("Fmt<3, 3>", True), ("Fmt<3, 3, false>", True), ("Fmt<3, 4>", False)):
            with self.subTest(given):
                operands = {"src": "hls::stream<Fmt<3>>", "dst": f"hls::stream<{given}>"}
                binding = {"T": "Fmt<3>", "N": "3"}
                if fits:
                    self.assertEqual(found.overload(kern, binding, operands).name, "run")
                else:
                    with self.assertRaisesRegex(ValueError, "dst carries T, not Fmt<3, 4>"):
                        found.overload(kern, binding, operands)

    def test_the_header(self) -> None:
        second = HEADER.replace(
            "};\n}", "};\nclass Other { public: void execute(hls::stream<int> &src) {} };\n}"
        )
        with self.assertRaisesRegex(ValueError, "describes no Other"):
            self.read(header=second)
        pack = HEADER.replace("unsigned  M = N>", "unsigned...  M>")
        with self.assertRaisesRegex(ValueError, "a pack line for each of M"):
            self.read(header=pack)
        two = HEADER.replace(
            "\tvoid execute(hls::stream<T> &src, ",
            "\tvoid execute(T &src, hls::stream<T> &dst);\n\tvoid execute(hls::stream<T> &src, ",
        )
        with self.assertRaisesRegex(ValueError, "has 2 overloads of these operands, which -where"):
            self.read(header=two)

    def test_a_missing_file(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "no interface file"):
            load(self.root).cases("shape/kern")


if __name__ == "__main__":
    unittest.main()
