#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""The interface check: a canonical top's interface (`<top>.interface`, read by
abc_reader.interface()) witnessed by XSim and Vivado's RTL elaboration at the points its
cases name (`<top>.cases`, read by abc_reader.cases()).
`./run_tests.sh interface <group>/<top>` runs it in the build tree, its work directory
`<group>/<top>.interface`.

The check witnesses, it does not prove: each side of each statement of the two files gets
one status. A side is witnessed where every elaboration it requires exists and bears
it out, each cited with its point (the binding of every stated parameter, the tool,
the release, the view, the part, the selection of options and the digests of the
generated products); contradicted on a clean counterexample, an elaboration whose
outcome is the opposite of the side's while its normalised control is accepted; and
incomplete where a required elaboration is missing, could not decide (a timeout, a
tool limit, a licence, an error the check does not know as a design's) or is not
attributable to the statement. A verdict is drawn only from a complete evidence
record: the cell's own tool ran at the point, every phase's exit is known and its
severity lines typed, an acceptance read every bound parameter back equal in its tool,
every generated product is validated against the point's binding; a witness lacking a
part is incomplete with the part named. A side the files do not state is not claimed;
a bound's endpoint is always elaborated, and an outsider its type cannot hold is a type
limit. Stated wiring the tools do not check (which pins form a stream, the clock a pin
is synchronous to, the ties of an unused one) is unverified, and so is how long the top
must be held in reset (`reset_edges`): the line is reported as stated, a rule's answer at
each accepted case. A packaged IP, whose interface is that line alone, takes no tool: the
check reads its reset interface and the active level from its component file. A run passes when no side
is contradicted, both files are read and the check completes: no witness
contradicts them, not that every value in a stated interval is admissible. An
incomplete side does not fail it: the run could not decide the side, which is no
evidence against the files; it is counted and listed, and an instantiator reads it as
not stated. Under --strict an incomplete side fails the run too. A witnessed refusal
shows the tuple was refused at its point, not which check refused it.

Each elaboration has a typed outcome: accepted (the tool completed it with no error,
no unaccounted critical warning, and read back the binding's values), refused (every
error a design error on the check's list), missing units (every error a unit not
found), preparation refused (the case's -generate refused the binding before any tool
ran: no tool's verdict, and a witness of a refused side only where the side is scoped
to the generator) or incomplete (anything else). Its points: every stated parameter is bound
explicitly, at the anchor case's values; a statement moves its own parameters, an
array whose extents name one is filled with its first element (`'{default: e}`) in the
witness and its control alike; each point runs its case's -generate with its own
binding in a directory of its own. XSim analyses a view's sources once per selection
and per generated source, and per point elaborates a wrapper (`xelab --debug
typical`), lists its instance's pins and parameters, and runs a step that prints what
the listing does not state exactly and the marker `ABC_INTERFACE_STEP`. Vivado's RTL
elaboration reads a reference design with no parameters, then each point in a
process of its own: the cell's parameters and pins, and, for a top declared
clockless, a census of its leaf cells and a search for combinational loops.

It prints one `Error:` line per side contradicted, one `Incomplete:` line per side
incomplete (an `Error:` line under --strict), an `abc: interface` line per elaboration
and per side, and last a line counting the sides by status. It writes them to
`<work>/interface.log`, the readings to `<work>/readings.json`, every statement's sides
with their witnesses to `<work>/statements.json`, and the unique
elaborations with their tool invocations and the sides that read each to
`<work>/manifest.json`. `merge` joins the records of runs of one top, one interface,
one set of cases and one checker, each a distinct run of its own release, each side taking the worst
status. Both exit 1 where a side is contradicted, a file is refused, the
check did not complete (a tool could not be started) or the records cannot be joined,
2 on a usage error; an incomplete side makes either exit 1 only under --strict.

Usage: abc_interface.py check [--strict] <group>/<top> <work>
       abc_interface.py merge [--strict] <out.json> <statements.json> ...
"""

import concurrent.futures
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("abc_reader", HERE / "abc_reader.py")
reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reader)

#: the part of an elaboration where neither the case nor abc.tcl names one
PART = "xcvc1902-vsva2197-2MP-e-S"
#: an elaboration's deadline, in seconds
TIMEOUT = int(os.environ.get("ABC_INTERFACE_TIMEOUT", "1800"))
#: the prefix of the wrapper modules: no library module begins with it, so a name
#: rooted at a wrapper in a tool's message is the check's own
WRAPPER = "abc_interface"
#: the instance of the top in each wrapper
DUT = "dut"
#: a parameterless module elaborated beside the cases: its cell's properties are the tool's
REFERENCE = "abc_interface_reference"
#: the primitive libraries an XSim elaboration takes
PRIMITIVES = ("unisims_ver", "xpm")
#: the marker a completed step prints, and those of Vivado's elaboration
STEP = "ABC_INTERFACE_STEP"
ACCEPTED = "ABC_INTERFACE_ACCEPTED"
REFUSED = "ABC_INTERFACE_REFUSED"
#: the line a case's -generate prints, before it exits non-zero, where it refuses the
#: binding it was given (its message after the colon); any other failure of the
#: command leaves its points incomplete
GENERATE_REFUSED = re.compile(r"^ABC_GENERATE_REFUSED: (.*)$", re.MULTILINE)
#: the releases whose report forms the payload patterns below were taken from, by a
#: probe of each severity form in each tool: a payload on another release is not
#: separated
KNOWN_FORMS = ("2024.2", "2026.1")

#: XSim's refusal of an override of a localparam, of an omitted parameter without
#: default, and its warning of a parameter the module does not have
LOCALPARAM = "VRFC 10-2858"
NO_VALUE = "VRFC 10-3617"
UNKNOWN = "VRFC 10-2861"
#: Vivado's width mismatch on a port connection
MISMATCH = "Synth 8-689"
#: Vivado's messages of a file a design names but could not open: a $readmem image
#: and a file VHDL's file I/O opens; each pattern takes the whole name
UNOPENED = {
    "Synth 8-4445": re.compile(r"could not open \$readmem data file '(.*)'; please make sure"),
    "Synth 8-3302": re.compile(r"unable to open file '(.*)' in '[a-z+]+' mode"),
}
#: the ids of a design's error at elaboration: the HDL rejected. Each was seen
#: rejecting a library module's HDL on Vivado 2024.2 or 2026.1; an id not here makes
#: an elaboration incomplete, so a capacity limit, a licence or a tool's own failure is
#: never a refusal. The list grows by a reviewed change with the transcript that shows
#: the new id rejecting HDL.
DESIGN_ERRORS = {
    # the language's severity tasks at elaboration
    "Synth 8-6058": "a $error, $fatal or failed assertion at elaboration (Vivado)",
    "XSIM 43-4462": "a $error in a generate scope (XSim)",
    "VRFC 10-8279": "a $fatal in a generate scope (XSim)",
    # declarations
    "VRFC 10-3617": "a parameter with no actual or default value",
    "VRFC 10-2858": "a localparam overridden",
    # widths, ranges and constants the HDL cannot take
    "VRFC 10-1219": "an index out of its range",
    "Synth 8-523": "a part-select out of its range",
    "VRFC 10-9955": "a size cast to a zero or negative width",
    "VRFC 10-9382": "an unpacked array of no element",
    "Synth 8-2908": "a range of no positive width",
    "Synth 8-525": "a part-select width that is no constant",
    "Synth 8-280": "an expression that must be constant (a real conversion in synthesis)",
    "XSIM 43-3137": "an initialization that is no constant expression",
    "XSIM 43-3185": "a format string with more specifiers than arguments",
    "Synth 8-647": "too many elements in an assignment pattern",
    "VRFC 10-9564": "an assignment pattern of the wrong number of elements",
    "VRFC 10-666": "an expression of the wrong number of elements",
    "Synth 8-6038": "a hierarchical name that does not resolve",
    # a file the design opens at elaboration, not there
    "Synth 8-3302": "a file the design opens at elaboration that is not there",
}
#: ids that follow a design error and count only beside one: a module whose
#: elaboration failed (Vivado's SystemVerilog and VHDL forms), XSim's static elaboration
#: failed, a module ignored after errors; and Vivado's errors in a parent whose child
#: failed or in a declaration whose range failed: a conditional expression no longer
#: constant (8-196, after a child's 8-439 or 8-3302) and a type no longer resolved
#: (8-660, after the 8-2908 of its range)
CONSEQUENTIAL = {
    "Synth 8-6156",
    "Synth 8-285",
    "Synth 8-196",
    "Synth 8-660",
    "XSIM 43-3322",
    "VRFC 10-8530",
}
#: the ids of an error-severity event at elaboration
SEVERITY = ("Synth 8-6058", "XSIM 43-4462", "VRFC 10-8279")
#: XSim's crash and abort of an elaboration
ABORTS = ("XSIM 43-3316", "XSIM 43-3312")
#: the messages in which Vivado and XSim report a unit a design instantiates that
#: they do not find, a Verilog module or a VHDL entity, each pattern taking its name
UNRESOLVED = {
    "Synth 8-439": re.compile(r"module '([^']+)' not found"),
    "Synth 8-5826": re.compile(r"no such design unit '([^']+)'"),
    "VRFC 10-2063": re.compile(r"Module <([^>]+)> not found"),
    "VRFC 10-2987": re.compile(r"'([^']+)' is not compiled in library"),
}
#: Vivado's echo of an elaboration, naming its design
SYNTH_TOP = re.compile(r"Command: synth_design\b.*?-top (\S+)")
#: a Vivado line of critical-warning or error severity, with its message id
SEVERE = re.compile(r"^(CRITICAL WARNING|ERROR):\s*(?:\[([^\]]+)\])?")
#: a tool's banner, naming its release
_RELEASE = re.compile(r"(?:Vivado Simulator|\*{6} (?:Vivado|xsim)) v(\d{4}\.\d)")


# ---------------------------------------------------------------------------
# The tools' texts


@dataclass(frozen=True)
class Pin:
    """A pin as a tool reads it: direction (in, out, inout, inconsistent) and ranges."""

    name: str
    direction: str
    ranges: tuple[tuple[int, int], ...]

    @property
    def width(self) -> int:
        """Its bits: the product of its ranges' lengths."""
        return math.prod(abs(a - b) + 1 for a, b in self.ranges)


@dataclass
class Constant:
    """A constant of an instance's scope as the tools read it: XSim's listing (text,
    ranges), Vivado's property (text, type), whether the case gave it, the exact
    reading of its simulation, and its value typed by the interface."""

    name: str
    xsim: str | None = None
    ranges: tuple[tuple[int, int], ...] = ()
    vivado: str | None = None
    vivado_type: str | None = None
    given: bool = False
    exact: Any = None
    value: Any = None


@dataclass
class Inventory:
    """What the tools read of one case's instance in one selection."""

    case: str
    selection: str
    view: str
    constants: dict[str, Constant] = field(default_factory=dict)
    pins: dict[str, Pin] = field(default_factory=dict)
    vivado_pins: dict[str, Pin] | None = None
    evaluated: dict[str, int] = field(default_factory=dict)
    typenames: dict[str, str] = field(default_factory=dict)
    signed: dict[str, bool] = field(default_factory=dict)


_DESCRIBED = re.compile(r"^\s*(Port\((IN|OUT|INOUT)\)|Parameter):\s*\{([^}]*)\}")
_RANGE = re.compile(r"\[(-?\d+):(-?\d+)\]")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_PROPERTY_ROW = re.compile(r"^(\S+)\s+(\S+)\s+(true|false)\b")
_ELEMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_$]*)((?:\[\d+\])+)$")


def parse_described(text: str) -> tuple[str, str | None, tuple[tuple[int, int], ...]]:
    """The first line of XSim's `describe`: (name, direction or None for a parameter,
    ranges)."""
    match = _DESCRIBED.match(text)
    if match is None:
        raise ValueError(f"not a port or a parameter: {text!r}")
    named = match.group(3)
    name = named.split("[", 1)[0]
    ranges = tuple((int(a), int(b)) for a, b in _RANGE.findall(named[len(name) :]))
    return name, None if match.group(2) is None else match.group(2).lower(), ranges


def split_value(text: str) -> Any:
    """XSim's text of a value as nested tuples of element texts."""

    def items(s: str) -> list[str]:
        out, depth, start = [], 0, 0
        for i, ch in enumerate(s):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == "," and depth == 0:
                out.append(s[start:i])
                start = i + 1
        out.append(s[start:])
        return out

    def one(s: str) -> Any:
        s = s.strip()
        if s.startswith("'{") and s.endswith("}"):
            return tuple(one(x) for x in items(s[2:-1]))
        return s

    parts = items(text)
    return one(parts[0]) if len(parts) == 1 else tuple(one(p) for p in parts)


def string_of(exact: str) -> str:
    """A string from the simulation's `len:hex` reading."""
    length, digits = exact.split(":", 1)
    count = int(length)
    if count == 0:
        return ""
    return bytes.fromhex(digits.zfill(2 * count))[-count:].decode("latin-1")


def untyped_of(exact: str, text: str | None) -> Any:
    """An untyped parameter from the simulation's `bits'hhex` reading: the integer the
    listing states where the bits hold it, else the string the bits spell."""
    bits_text, digits = exact.split("'h", 1)
    bits, number = int(bits_text), int(digits, 16)
    if text is not None and re.fullmatch(r"-?\d+", text.strip()):
        stated = int(text)
        if stated == number or (bits and stated < 0 and stated + (1 << bits) == number):
            return stated
    data = bytes.fromhex(digits.zfill(2 * ((bits + 7) // 8)))
    return data.lstrip(b"\0").decode("latin-1")


def real_bits(value: float) -> str:
    """The 32 bits of a value made a shortreal, in hex as the simulation prints them."""
    return struct.pack(">f", value).hex()


def _walk(value: Any, atom: Any) -> Any:
    return tuple(_walk(v, atom) for v in value) if isinstance(value, tuple) else atom(value)


def _elements(value: Any) -> list[Any]:
    return [e for v in value for e in _elements(v)] if isinstance(value, tuple) else [value]


def typed_value(p: "reader.Param", xsim: str | None, exact: Any) -> Any:
    """A constant's effective value typed by the interface: integers for the integral types
    (a vector with an unknown bit stays its text), reals by their bits (as bits), strings
    and bit and logic arrays from the exact reading, nested tuples for arrays; None where
    no tool read it."""
    if p.type == "string":
        return None if exact is None else string_of(exact)
    if p.type == "untyped":
        return None if exact is None else untyped_of(exact, xsim)
    if p.type == "shortreal":
        return exact
    if xsim is None:
        return None

    def atom(text: str) -> Any:
        if p.type in ("int unsigned", "int"):
            return int(text) if re.fullmatch(r"-?\d+", text) else text
        return int(text, 2) if re.fullmatch(r"[01]+", text) else text

    if p.type in ("bit", "logic") and p.dims and exact is not None:
        return _walk(exact, atom)
    value = split_value(xsim)
    if p.type in ("bit", "logic") and not p.dims and isinstance(value, tuple):
        return atom("".join(_elements(value)))
    return _walk(value, atom)


def shaped(value: Any, ranges: Sequence[tuple[int, int]]) -> Any:
    """An array value nested by its unpacked ranges: XSim prints one row flat."""
    elements = _elements(value)
    extents = [abs(a - b) + 1 for a, b in ranges]
    if not extents or math.prod(extents) != len(elements):
        return value

    def nest(items: list[Any], extents: list[int]) -> Any:
        if len(extents) == 1:
            return tuple(items)
        step = len(items) // extents[0]
        return tuple(nest(items[i * step : (i + 1) * step], extents[1:]) for i in range(extents[0]))

    return nest(elements, extents)


def vivado_rows(
    text: str, designs: Sequence[str], stated: Iterable[str] = ()
) -> dict[str, tuple[dict[str, tuple[str, str]], dict[str, Pin]]]:
    """Vivado's printed rows (OWN, TYPE, VALUE, PIN, each tab-separated and naming its
    design) as each design's cell (properties less the tool's own, pins). A stated
    parameter that shares its name with a property of the tool's own (RAM_STYLE) is
    read where its value differs from the reference cell's. A pin listed bit by bit is
    grouped per element; one whose rows disagree reads `inconsistent`."""
    own: dict[str, str] = {}
    stated = set(stated)
    types: dict[str, dict[str, str]] = {}
    values: dict[str, dict[str, str]] = {}
    bits: dict[str, dict[str, list[tuple[str, str, int]]]] = {}
    plain: dict[str, dict[str, Pin]] = {}
    for line in text.splitlines():
        f = line.split("\t")
        if f[0] == "OWN" and len(f) >= 2:
            value = "\t".join(f[2:])
            own[f[1].strip()] = value[1:-1] if value.startswith("<") and value.endswith(">") else ""
        elif f[0] == "TYPE" and len(f) >= 3:
            row = _PROPERTY_ROW.match("\t".join(f[2:]))
            if row is not None and row.group(1) != "Property":
                types.setdefault(f[1], {})[row.group(1)] = row.group(2)
        elif f[0] == "VALUE" and len(f) >= 4:
            value = "\t".join(f[3:])
            if value.startswith("<") and value.endswith(">"):
                values.setdefault(f[1], {})[f[2]] = value[1:-1]
        elif f[0] == "PIN" and len(f) == 6:
            _, design, ref, direction, bus, width = f
            name = bus or ref
            if "[" in name:
                bits.setdefault(design, {}).setdefault(name, []).append(
                    (ref, direction.lower(), int(width))
                )
                continue
            ranges = ((int(width) - 1, 0),) if bus else ()
            plain.setdefault(design, {})[name] = Pin(name, direction.lower(), ranges)
    out = {}
    for design in designs:
        properties: dict[str, tuple[str, str]] = {}
        fields_of: dict[str, list[str]] = {}
        for name, kind in types.get(design, {}).items():
            value = values.get(design, {}).get(name, "")
            if name in own and (name not in stated or value == own[name]):
                continue
            if _IDENTIFIER.fullmatch(name):
                properties[name] = (kind, value)
            else:
                head = _IDENTIFIER.match(name)
                if head is not None:
                    fields_of.setdefault(head.group(0), []).append(f"{name}={value}")
        for root, rows in fields_of.items():
            properties.setdefault(root, ("fields", ";".join(sorted(rows))))
        pins = dict(plain.get(design, {}))
        groups: dict[str, dict[tuple[int, ...], list[tuple[str, str, int]]]] = {}
        for bus, rows in bits.get(design, {}).items():
            match = _ELEMENT.match(bus)
            if match is None:
                pins[bus] = Pin(bus, "inconsistent", ())
                continue
            index = tuple(int(i) for i in re.findall(r"\d+", match.group(2)))
            groups.setdefault(match.group(1), {})[index] = rows
        for root, elements in groups.items():
            if root in pins:
                continue
            directions = {d for rows in elements.values() for _, d, _ in rows}
            widths = {w for rows in elements.values() for _, _, w in rows}
            complete = all(
                len(rows) == rows[0][2] and len({r for r, _, _ in rows}) == len(rows)
                for rows in elements.values()
            )
            extents = [max(i[k] for i in elements) + 1 for k in range(len(next(iter(elements))))]
            if (
                len(directions) != 1
                or len(widths) != 1
                or not complete
                or len(elements) != math.prod(extents)
            ):
                pins[root] = Pin(root, "inconsistent", ())
            else:
                shape = tuple((e - 1, 0) for e in extents) + ((widths.pop() - 1, 0),)
                pins[root] = Pin(root, directions.pop(), shape)
        out[design] = (properties, pins)
    return out


def designs_of(log: str) -> dict[str, list[str]]:
    """The lines of a Vivado log by the design whose elaboration printed them."""
    out: dict[str, list[str]] = {}
    design = ""
    for line in log.splitlines():
        top = SYNTH_TOP.search(line)
        if top:
            design = top.group(1)
            continue
        out.setdefault(design, []).append(line)
    return out


def unopened_in(line: str) -> list[tuple[str, str | None]]:
    """The unopened-file messages of a Vivado line: (id, file, None where unparsed)."""
    out = []
    for message, pattern in UNOPENED.items():
        if f"[{message}]" in line:
            hit = pattern.search(line)
            out.append((message, hit.group(1) if hit else None))
    return out


def unresolved_units(transcript: str) -> set[str]:
    """The units a transcript reports as not found."""
    return {
        hit.group(1)
        for line in transcript.splitlines()
        for message, pattern in UNRESOLVED.items()
        if f"[{message}]" in line
        for hit in [pattern.search(line)]
        if hit
    }


#: the units a source declares: a module, interface, program or package, a VHDL entity
_UNIT = re.compile(
    r"^\s*(?:(?:macro)?module|interface|program|package)\s+(?:(?:automatic|static)\s+)?"
    r"([A-Za-z_][A-Za-z0-9_$]*)|^\s*entity\s+([A-Za-z_][A-Za-z0-9_]*)\s+is\b",
    re.MULTILINE | re.IGNORECASE,
)


def declared_units(path: Path) -> set[str]:
    """The units a source declares, lower case (VHDL's names know no case)."""
    text = path.read_text(errors="replace")
    return {(m.group(1) or m.group(2)).lower() for m in _UNIT.finditer(text)}


def first_lines(transcript: str, count: int = 1) -> str:
    """The first error lines of a transcript, for a report: its ERROR and FATAL_ERROR
    lines, else its error events at a step, else XSim's warnings."""
    lines = [
        line.strip()
        for line in transcript.splitlines()
        if re.match(r"\s*(ERROR|FATAL_ERROR|Error|Fatal|Failure)\b", line)
    ] or [line.strip() for line in transcript.splitlines() if "WARNING: [VRFC" in line]
    return " | ".join(lines[:count]) if lines else "(no error line)"


# ---------------------------------------------------------------------------
# Type readings: each type in use and what it makes of a parameter's readings

_VECTOR = re.compile(r"(bit|logic)((?:\[-?\d+:-?\d+\])*)$")
_DECIMAL = re.compile(r"-?\d+$")
_BINARY = re.compile(r"[01xXzZ]+$")
_SIZED = re.compile(r"(\d+)'b([01]+)$")
_SIZED_ANY = re.compile(r"\d+'b[01xXzZ]+$")
_REALTEXT = re.compile(r"-?\d+(\.\d+)?([eE][-+]?\d+)?$")


def element_type(typename: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    """A $typename as (element type, packed ranges), its unpacked dimensions dropped;
    an untyped parameter's is blank."""
    element = typename.split("$", 1)[0].strip()
    if not element:
        return "untyped", ()
    match = _VECTOR.match(element.replace(" ", ""))
    if match is not None:
        return match.group(1), tuple((int(a), int(b)) for a, b in _RANGE.findall(match.group(2)))
    return element, ()


def typed(kind: str, width: tuple[tuple[int, int], ...], r: Mapping[str, Any]) -> bool:
    """Whether a parameter of type kind (packed ranges width, for a vector) gives the
    readings r: typename, signed, listed (by XSim), packed (XSim's ranges past the
    unpacked ones), text (XSim's first element), vivado, vivado_type, scalar."""
    element, packed_name = element_type(r["typename"])
    if kind in ("int unsigned", "int"):
        # XSim 2024.2 names an int unsigned `int`; its signedness tells them apart
        if element not in ("int", "int unsigned") or (element, kind) == ("int unsigned", "int"):
            return False
    elif (element, packed_name) != (kind, width):
        return False
    listed, packed, text = r["listed"], r["packed"], r["text"]
    vivado, vivado_type, signed = r["vivado"], r["vivado_type"], r["signed"]
    if kind == "string":
        return not listed and vivado_type in (None, "string") and signed is None
    if not listed:
        return False
    if kind == "untyped":
        # only a parameter declared without a type has a blank $typename; its value
        # may be any, a string of digits as well as a number
        return True
    if kind in ("bit", "logic"):
        if packed != width or signed:
            return False
        if not (_BINARY.match(text) if packed else text in ("0", "1")):
            return False
        if vivado is None:
            return True
        # Vivado 2024.2's RTL elaboration reads a bit [31:0] parameter as an int, in
        # decimal, and a 1-bit one as a sized binary string
        if vivado_type == "int":
            return bool(packed) and bool(_DECIMAL.match(vivado))
        return vivado_type in (None, "string") and bool(_SIZED_ANY.match(vivado))
    if vivado_type not in (None, "string"):
        return False
    if kind in ("int unsigned", "int"):
        if packed != ((31, 0),) or not _DECIMAL.match(text) or signed != (kind == "int"):
            return False
        if vivado is not None and r["scalar"]:
            return bool(
                _SIZED_ANY.match(vivado) if kind == "int unsigned" else _DECIMAL.match(vivado)
            )
        return True
    if kind == "shortreal":
        if packed != () or not _REALTEXT.match(text):
            return False
        return vivado is None or not r["scalar"] or bool(_REALTEXT.match(vivado))
    return False


def vivado_elements(p: "reader.Param", c: Constant) -> list[Any] | None:
    """Vivado's property as the parameter's elements, or None where its text is no
    value of the type: a sized binary cut into equal elements (a shortreal element is
    64 bits, a double), a decimal or a real one element, a string its text."""
    text = c.vivado
    if text is None:
        return None
    if p.type == "string" or (p.type == "untyped" and isinstance(c.value, str)):
        return [text]
    count = math.prod(abs(a - b) + 1 for a, b in c.ranges[: len(p.dims)]) if p.dims else 1
    sized = _SIZED.match(text)
    if sized is not None:
        digits = sized.group(2)
        if int(sized.group(1)) != len(digits) or len(digits) % count:
            return None
        step = len(digits) // count
        chunks = [digits[i * step : (i + 1) * step] for i in range(count)]
        if p.type == "shortreal":
            if step not in (32, 64):
                return None
            fmt = ">f" if step == 32 else ">d"
            return [
                real_bits(struct.unpack(fmt, int(b, 2).to_bytes(step // 8, "big"))[0])
                for b in chunks
            ]
        out = [int(b, 2) for b in chunks]
        if p.type == "int":
            out = [v - (1 << step) if v >> (step - 1) else v for v in out]
        return out
    if count == 1 and _DECIMAL.match(text) and p.type != "shortreal":
        value = int(text)
        packed = c.ranges[len(p.dims) :]
        if p.type in ("bit", "logic") and packed:
            # a vector read as an int: its top bit is the int's sign; a decimal the
            # vector cannot hold is no value of it
            bits = math.prod(abs(a - b) + 1 for a, b in packed)
            if -(1 << (bits - 1)) <= value < 0:
                value += 1 << bits
            if not 0 <= value < 1 << bits:
                return None
        return [value]
    if count == 1 and _REALTEXT.match(text) and p.type == "shortreal":
        return [real_bits(float(text))]
    return None


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Outcomes: what one elaboration came to, typed from the tools' texts


@dataclass(frozen=True)
class Event:
    """An event of error severity: a `$error`, a `$fatal` or a failed assertion, as a
    tool reports it (`form`: its message id at elaboration, `Error:` or `Fatal:` at
    XSim's step), its line, and its payload, the message the task was given separated
    from the tool's report (file names, locations, the task's name, every name rooted
    at the check's wrapper), None where the line is not of its form exactly. XSim
    prints a generate scope's `$error` with its format string unexpanded
    (`unformatted`)."""

    form: str
    line: str
    payload: str | None
    unformatted: bool = False

    @property
    def specifiers(self) -> bool:
        """Whether an unformatted payload holds a format specifier other than %m: an
        argument may then carry a name its text does not."""
        return self.unformatted and any(
            m.group(1) not in "m%" for m in _SPECIFIER.finditer(self.payload or "")
        )


@dataclass
class Outcome:
    """The typed outcome of one elaboration: `accepted`, `refused` (every error a
    design's, on the check's list), `missing` (every error a unit not found, `units`
    those named) or `incomplete` (the reason why it decides nothing). `errors` holds
    the tool's error lines with their ids, `events` the error-severity events and
    their payloads, `release` the tool's release where its banner names it."""

    kind: str
    reason: str = ""
    errors: list[tuple[str | None, str]] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    units: frozenset[str] = frozenset()
    release: str | None = None

    def text(self) -> str:
        """The outcome in words, for a report."""
        if self.kind == "accepted":
            return "accepted"
        if self.kind == "missing":
            return f"missing units {' '.join(sorted(self.units))}"
        return f"{self.kind}: {self.reason}"

    def record(self) -> dict[str, Any]:
        """The outcome as the records keep it."""
        return {
            "kind": self.kind,
            "reason": self.reason,
            "errors": [[i, line] for i, line in self.errors],
            "events": [
                {"form": e.form, "line": e.line, "payload": e.payload, "unformatted": e.unformatted}
                for e in self.events
            ],
            "units": sorted(self.units),
            "release": self.release,
        }


_SPECIFIER = re.compile(r"%[-+ 0#]*\d*(?:\.\d+)?([a-zA-Z%])")
#: a name rooted at the check's wrapper: `%m`'s expansion and any other hierarchical
#: name the tools print under it
_ROOTED = re.compile(rf"\b{WRAPPER}_[A-Za-z0-9_$]*(?:\.[A-Za-z0-9_$]+(?:\[\d+\])*)*")
_VIVADO_EVENT = re.compile(r"^ERROR: \[Synth 8-6058\] Synth Error: (.*)  \[(.+):(\d+)\]$")
_XSIM_FATAL = re.compile(r"^ERROR: \[VRFC 10-8279\] \$fatal : (.*) \[(.+):(\d+)\]$")
_XSIM_ERROR = re.compile(r"^ERROR: \[XSIM 43-4462\] File (.+), line (\d+): \$error : (.*)$")
_STEP_EVENT = re.compile(r"^(Error|Fatal|Failure): (.*)$")
#: XSim's report line after an event at the step: a SystemVerilog task's names its
#: scope and line, a VHDL assertion's neither
_STEP_REPORT = re.compile(
    r"^Time: .*  Iteration: .*  Process: .*?(?:  Scope: .*)?  File: (.+?)(?: Line: (\d+))?$"
)


def release_of(*texts: str) -> str | None:
    """The release a tool's banner names in its transcripts."""
    for text in texts:
        hit = _RELEASE.search(text)
        if hit:
            return hit.group(1)
    return None


def _of_closure(file: str, files: Collection[str]) -> bool:
    return file in files or os.path.realpath(file) in files


def unrooted(text: str) -> str:
    """A message with every name rooted at the check's wrapper removed."""
    return _ROOTED.sub("", text)


def elaboration_events(text: str, files: Collection[str], known: bool) -> list[Event]:
    """The error-severity events of an elaboration's transcript, Vivado's or XSim's
    xelab: each line of a severity id, its payload separated where the line is of its
    tool's form exactly, names a file of the closure (`files`) and the release's forms
    are known."""
    out = []
    for raw in text.splitlines():
        line = raw.rstrip()
        form = next((i for i in SEVERITY if line.startswith(f"ERROR: [{i}]")), None)
        if form is None:
            continue
        payload, unformatted = None, False
        if form == "Synth 8-6058":
            hit = _VIVADO_EVENT.match(line)
            if hit and _of_closure(hit.group(2), files):
                payload = unrooted(hit.group(1))
        elif form == "VRFC 10-8279":
            hit = _XSIM_FATAL.match(line)
            if hit and _of_closure(hit.group(2), files):
                payload = unrooted(hit.group(1))
        else:
            hit = _XSIM_ERROR.match(line)
            if hit and _of_closure(hit.group(1), files):
                payload, unformatted = hit.group(3).replace("%m", ""), True
        out.append(Event(form, line, payload if known else None, unformatted))
    return out


def step_events(text: str, files: Collection[str], known: bool) -> list[Event]:
    """The error-severity events of XSim's step: a line `Error: <message>`, `Fatal:
    <message>` (a SystemVerilog task) or `Failure: <message>` (a VHDL assertion of that
    severity, which also stops the step) immediately followed by XSim's report line,
    whose file is one of the closure. A display that prints `Error:` is followed by no
    report line, and is no
    event."""
    lines = [line.rstrip() for line in text.splitlines()]
    out = []
    for i, line in enumerate(lines):
        hit = _STEP_EVENT.match(line)
        if hit is None or i + 1 == len(lines):
            continue
        report = _STEP_REPORT.match(lines[i + 1])
        if report is None or not _of_closure(report.group(1), files):
            continue
        out.append(Event(f"{hit.group(1)}:", line, unrooted(hit.group(2)) if known else None))
    return out


def error_lines(text: str) -> list[tuple[str | None, str]]:
    """A transcript's ERROR and FATAL_ERROR lines, each with its bracketed id."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        hit = re.match(r"(ERROR|FATAL_ERROR):\s*(?:\[([^\]]+)\])?", line)
        if hit:
            out.append((hit.group(2), line))
    return out


def judged(errors: Sequence[tuple[str | None, str]]) -> tuple[str, str, frozenset[str]]:
    """What a failed elaboration's error lines make of it: (kind, reason, units)."""
    if not errors:
        return "incomplete", "the tool failed without an error line", frozenset()
    for i, line in errors:
        if line.startswith("FATAL_ERROR") or i in ABORTS:
            return "incomplete", f"the tool aborted: {line}", frozenset()
    primary = [(i, line) for i, line in errors if i not in CONSEQUENTIAL]
    if not primary:
        return "incomplete", f"only errors that follow another: {errors[0][1]}", frozenset()
    unlisted = [line for i, line in primary if i not in DESIGN_ERRORS and i not in UNRESOLVED]
    if unlisted:
        return "incomplete", f"an error no design's: {unlisted[0]}", frozenset()
    units = [line for i, line in primary if i in UNRESOLVED]
    if units and len(units) < len(primary):
        design = next(line for i, line in primary if i in DESIGN_ERRORS)
        return (
            "incomplete",
            f"a unit missing beside a design error: {design} | {units[0]}",
            frozenset(),
        )
    if units:
        unnamed = [line for line in units if not unresolved_units(line)]
        if unnamed:
            return "incomplete", f"a unit missing, its name not read: {unnamed[0]}", frozenset()
        found = frozenset(u.lower() for u in unresolved_units("\n".join(units)))
        return "missing", units[0], found
    return "refused", primary[0][1], frozenset()


def _critical(text: str) -> list[str]:
    """A transcript's lines of critical-warning severity."""
    return [line for level, _, line in severities(text) if level == "CRITICAL WARNING"]


def classify_xsim(
    analysis: tuple[bool, str],
    wrapper: tuple[bool, str] | None,
    elaboration: tuple[bool, str] | None,
    step: tuple[bool, str] | None,
    files: Collection[str],
) -> Outcome:
    """The outcome of an XSim elaboration from its phases' (exit 0, transcript): the
    sources' analysis, the wrapper's, `xelab`'s, and the step's. Each phase's inventory
    is read before a verdict is drawn: an analysis or a wrapper that failed or reported
    an error or a critical warning, a phase ended by a signal or its deadline (its
    `FATAL_ERROR:` line), a critical warning in any phase, an error line in a phase that
    exited 0, and an error line of the tool beside a step's event leave it incomplete.
    Past those, a refusal at `xelab` is its errors' (`judged`); a step that raised an
    error-severity event refused it; a step that printed the marker and raised none
    accepted it; anything else is incomplete."""
    texts = [x[1] for x in (analysis, wrapper, elaboration, step) if x is not None]
    release = release_of(*texts)
    known = release in KNOWN_FORMS
    if not analysis[0]:
        return Outcome(
            "incomplete", f"the analysis failed: {first_lines(analysis[1])}", release=release
        )
    for name, phase in (("the analysis", analysis), ("the wrapper's analysis", wrapper)):
        if phase is not None and phase[0] and severities(phase[1]):
            line = severities(phase[1])[0][2]
            return Outcome("incomplete", f"{name} reported: {line}", release=release)
    if wrapper is None or not wrapper[0]:
        text = "" if wrapper is None else first_lines(wrapper[1])
        return Outcome("incomplete", f"the wrapper's analysis failed: {text}", release=release)
    ok, text = elaboration
    events = elaboration_events(text, files, known)
    errors = error_lines(text)
    unknown = [line.strip() for line in text.splitlines() if f"[{UNKNOWN}]" in line]
    if unknown:
        return Outcome(
            "incomplete",
            f"a parameter the top lacks: {unknown[0]}",
            errors,
            events,
            release=release,
        )
    critical = _critical(text)
    if critical:
        return Outcome(
            "incomplete",
            f"a critical warning at xelab: {critical[0]}",
            errors,
            events,
            release=release,
        )
    if not ok:
        kind, reason, units = judged(errors)
        return Outcome(kind, reason, errors, events, units, release)
    if errors:
        return Outcome(
            "incomplete",
            f"an error in an elaboration that completed: {errors[0][1]}",
            errors,
            events,
            release=release,
        )
    if step is None:
        return Outcome("incomplete", "the step did not run", errors, events, release=release)
    ok, text = step
    more = error_lines(text)
    events += step_events(text, files, known)
    errors += more
    aborted = [line for i, line in more if line.startswith("FATAL_ERROR") or i in ABORTS]
    if aborted:
        return Outcome(
            "incomplete", f"the step aborted: {aborted[0]}", errors, events, release=release
        )
    if not ok:
        return Outcome(
            "incomplete",
            f"the step exited non-zero: {first_lines(text)}",
            errors,
            events,
            release=release,
        )
    critical = _critical(text)
    if critical:
        return Outcome(
            "incomplete",
            f"a critical warning at the step: {critical[0]}",
            errors,
            events,
            release=release,
        )
    if more:
        return Outcome(
            "incomplete", f"an error at the step: {more[0][1]}", errors, events, release=release
        )
    if events:
        return Outcome("refused", events[0].line, errors, events, release=release)
    if STEP not in {line.strip() for line in text.splitlines()}:
        return Outcome(
            "incomplete",
            "the step printed neither its marker nor an event",
            errors,
            events,
            release=release,
        )
    return Outcome("accepted", "", errors, events, release=release)


def classify_vivado(
    ok: bool, printed: str, lines: Sequence[str], files: Collection[str]
) -> Outcome:
    """The outcome of a Vivado elaboration from its exit, its printed text (the
    markers) and its log's lines: refused where the elaboration raised and its errors
    are a design's (`judged`), accepted where it printed the accepted marker and
    exited 0 with no error line, else incomplete."""
    text = "\n".join(lines)
    release = release_of(printed, text)
    events = elaboration_events(text, files, release in KNOWN_FORMS)
    errors = error_lines(text)
    marks = {line.strip() for line in printed.splitlines()}
    ended = [line for i, line in error_lines(printed) if line.startswith("FATAL_ERROR")]
    if ended or not ok:
        return Outcome(
            "incomplete",
            f"Vivado did not complete: {ended[0] if ended else first_lines(printed)}",
            errors,
            events,
            release=release,
        )
    if REFUSED in marks:
        kind, reason, units = judged(errors)
        return Outcome(kind, reason, errors, events, units, release)
    if ACCEPTED in marks:
        if errors:
            return Outcome(
                "incomplete",
                f"an error in an accepted elaboration: {errors[0][1]}",
                errors,
                events,
                release=release,
            )
        return Outcome("accepted", "", errors, events, release=release)
    return Outcome(
        "incomplete",
        f"Vivado did not complete the elaboration: {first_lines(printed)}",
        errors,
        events,
        release=release,
    )


def mentioned(name: str, payload: str) -> bool:
    """Whether a payload mentions a parameter as a whole identifier."""
    return re.search(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])", payload) is not None


def mention(outcome: Outcome, name: str) -> tuple[str, str]:
    """Whether a refusal's error message mentions a parameter: witnessed where an error
    event's payload does; incomplete where a payload could not be separated, or an
    unformatted one's arguments may carry the name; contradicted where every payload
    was separated and none mentions it."""
    found = [e for e in outcome.events if e.payload is not None and mentioned(name, e.payload)]
    if found:
        return "witnessed", f"{found[0].form} {found[0].payload!r}"
    unseparated = [e for e in outcome.events if e.payload is None]
    if unseparated:
        return "incomplete", f"a payload not separated from its report: {unseparated[0].line}"
    open_ = [e for e in outcome.events if e.specifiers]
    if open_:
        return "incomplete", f"an unformatted message whose arguments may name it: {open_[0].line}"
    shown = "; ".join(repr(e.payload) for e in outcome.events) or "no error message"
    return "contradicted", f"no error message mentions {name}: {shown}"


# ---------------------------------------------------------------------------
# The tools: each run in a process of its own, its transcript kept


#: a line of error, fatal or critical-warning severity in a tool's transcript, with
#: its bracketed id
_SEVERITY_LINE = re.compile(r"^\s*(ERROR|FATAL_ERROR|CRITICAL WARNING):\s*(?:\[([^\]]+)\])?")


def severities(text: str) -> list[list[str | None]]:
    """A transcript's severity inventory: each line of error, fatal or critical-warning
    severity as [level, id, line], in order; empty for a clean transcript."""
    out = []
    for raw in text.splitlines():
        hit = _SEVERITY_LINE.match(raw)
        if hit:
            out.append([hit.group(1), hit.group(2), raw.strip()])
    return out


class Run(tuple):
    """A tool's run as (exited with 0, its transcript), and what its evidence record
    keeps of it: its log's name, the tool, its exit status, the signal that ended it,
    whether it passed its deadline. A run ended by a signal or its deadline ends its
    transcript with a `FATAL_ERROR:` line saying so, so no outcome takes it for a
    tool's own exit."""

    def __new__(cls, ok: bool, text: str, **fields: Any) -> "Run":
        run = super().__new__(cls, (ok, text))
        run.log = fields.get("log", "")
        run.tool = fields.get("tool", "")
        run.code = fields.get("code")
        run.signal = fields.get("signal")
        run.timeout = fields.get("timeout", False)
        return run

    def record(self) -> dict[str, Any]:
        """The run as an evidence record keeps it."""
        return {
            "log": self.log,
            "tool": self.tool,
            "exit": self.code,
            "signal": self.signal,
            "timeout": self.timeout,
            "severities": severities(self[1]),
        }


class Tools:
    """Runs the tools, each in a process of its own, each transcript kept under logs,
    numbered and labelled, its exit status, signal or deadline at its end. A tool that
    could not be started leaves the check incomplete; one that passed its deadline or
    was ended by a signal leaves its elaboration incomplete."""

    def __init__(self, work: Path):
        self.work = work
        self.logs = work / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.count = 0
        self.incomplete: list[str] = []
        #: every run, by its log's name
        self.runs: dict[str, Run] = {}
        self._lock = threading.Lock()

    def run(
        self,
        label: str,
        command: Sequence[str],
        cwd: Path,
        env: Mapping[str, str] | None = None,
        record: list[str] | None = None,
    ) -> Run:
        """Run a tool in `cwd`, its transcript kept under logs (its name appended to
        `record`): (whether it exited with 0, the transcript), with its exit status."""
        with self._lock:
            self.count += 1
            log = self.logs / f"{self.count:04d}-{label}.log"
        tool = Path(command[0]).name if command else ""
        code, stopped, late = None, None, False
        try:
            done = subprocess.run(
                list(command),
                cwd=cwd,
                env=None if env is None else dict(env),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=TIMEOUT,
                check=False,
            )
            code, text = done.returncode, done.stdout
            if code < 0:
                try:
                    stopped = signal.Signals(-code).name
                except ValueError:
                    stopped = f"signal {-code}"
                text += f"\nFATAL_ERROR: {tool}: ended by {stopped}\n"
        except subprocess.TimeoutExpired:
            late = True
            text = f"FATAL_ERROR: {tool}: passed its deadline of {TIMEOUT} s"
        except OSError as error:
            text = f"FATAL_ERROR: {tool}: {error}"
            with self._lock:
                self.incomplete.append(f"{label}: {error}")
        state = (
            f"exit {code}" if stopped is None and code is not None else stopped or "not completed"
        )
        log.write_text(f"# {' '.join(command)}\n# in {cwd}\n{text}\n# {state}\n")
        run = Run(code == 0, text, log=log.name, tool=tool, code=code, signal=stopped, timeout=late)
        with self._lock:
            self.runs[log.name] = run
        if record is not None:
            record.append(log.name)
        return run


def write_wrapper(
    directory: Path,
    top: str,
    label: str,
    parameters: Mapping[str, str],
    body: Sequence[str] = (),
    ports: Mapping[str, str] | None = None,
    head: Sequence[str] = (),
    declarations: Sequence[str] = (),
) -> str:
    """A module instantiating the top once, as `dut`, at its parameters (each a
    literal's text), its pins open or connected to `ports`' signals (declared by
    `declarations`), and the body's lines after it, written in the directory after the
    lines of `head`; its name."""
    name = f"{WRAPPER}_{label}"
    association = ", ".join(f".{k}({v})" for k, v in parameters.items())
    pins = "" if ports is None else ", ".join(f".{p}({s})" for p, s in ports.items())
    lines = [*head, f"module {name};", *declarations]
    lines.append(f"\t{top} #({association}) {DUT} ({pins});")
    lines += list(body)
    (directory / f"{name}.sv").write_text("\n".join(lines + ["endmodule"]) + "\n")
    return name


def _kind(path: Path) -> str:
    return "vhdl2019" if path.suffix in (".vhd", ".vhdl") else "sv"


class Analysis:
    """The top's sources in one view, under one selection of options, with the
    sources a point's -generate wrote ahead of them, analysed once by XSim in a
    directory of its own; each point's wrapper is analysed, elaborated and stepped
    there, one at a time."""

    def __init__(
        self,
        check: "Check",
        view: str,
        name: str,
        generated: Sequence[Path],
        options: Sequence[str],
    ):
        self.check = check
        self.view = view
        self.name = name
        self.dir = check.work / "xsim" / name
        self.dir.mkdir(parents=True, exist_ok=True)
        found = reader.sources(check.module, view, options)
        self.sources = [(Path(g), _kind(Path(g))) for g in generated] + [
            (s.path, s.kind) for s in found if s.kind != "xdc"
        ]
        self.files = {str(p) for p, _ in self.sources} | {
            os.path.realpath(p) for p, _ in self.sources
        }
        self.compiled: bool | None = None
        self.compile_text = ""
        self.invocations: list[str] = []
        self.lock = threading.Lock()

    def records(self) -> list[dict[str, Any]]:
        """The analysis's runs, as each point's evidence record keeps them."""
        runs = self.check.tools.runs
        return [runs[n].record() for n in self.invocations if n in runs]

    def compile(self) -> bool:
        """Analyse the sources and the simulator's global module, once."""
        if self.compiled is None:
            glbl = Path(os.environ.get("XILINX_VIVADO", "")) / "data/verilog/src/glbl.v"
            groups: list[tuple[str, list[str]]] = []
            for path, kind in self.sources + [(glbl, "verilog")]:
                if groups and groups[-1][0] == kind:
                    groups[-1][1].append(str(path))
                else:
                    groups.append((kind, [str(path)]))
            self.compiled = True
            for kind, paths in groups:
                command = {
                    "sv": ["xvlog", "--sv", "--relax"],
                    "verilog": ["xvlog", "--relax"],
                    "vhdl2019": ["xvhdl", "--2019", "--relax"],
                }[kind]
                ok, text = self.check.tools.run(
                    f"{self.name}-{command[0]}", command + paths, self.dir, record=self.invocations
                )
                self.compile_text += text
                self.compiled = self.compiled and ok
        return self.compiled

    def elaborate(
        self,
        label: str,
        parameters: Mapping[str, str],
        record: list[str],
        bench: Sequence[str] | None = None,
        ports: Mapping[str, str] | None = None,
        declarations: Sequence[str] = (),
    ) -> tuple[Outcome, str]:
        """One point: its wrapper analysed and elaborated (`xelab --debug typical`),
        then, where `bench` is None, its instance's pins and parameters listed and its
        step run, which prints the readout (`readout()`) and the marker; with `bench`,
        the bench's lines are the wrapper's body and the step runs them. The outcome and
        the step's transcript."""
        with self.lock:
            if not self.compile():
                return classify_xsim((False, self.compile_text), None, None, None, self.files), ""
            stated = self.check.interface
            body = list(bench) if bench is not None else readout(stated)
            head = ["`timescale 1ns/1ps"] if bench is not None else []
            name = write_wrapper(
                self.dir, stated.top, label, parameters, body, ports, head, declarations
            )
            tools = self.check.tools
            wrapper = tools.run(
                f"{self.name}-xvlog-{label}",
                ["xvlog", "--sv", "--relax", f"{name}.sv"],
                self.dir,
                record=record,
            )
            if not wrapper[0]:
                return classify_xsim((True, ""), wrapper, None, None, self.files), ""
            libraries = [a for lib in PRIMITIVES for a in ("-L", lib)]
            command = ["xelab", "--relax", "--debug", "typical", "--mt", "off", *libraries]
            command += [f"work.{name}", "work.glbl", "-s", f"snap_{name}"]
            elaboration = tools.run(f"{self.name}-xelab-{label}", command, self.dir, record=record)
            if not elaboration[0] or f"[{UNKNOWN}]" in elaboration[1]:
                return classify_xsim((True, ""), wrapper, elaboration, None, self.files), ""
            if bench is not None:
                step = tools.run(
                    f"{self.name}-xsim-{label}",
                    ["xsim", f"snap_{name}", "-R"],
                    self.dir,
                    record=record,
                )
            else:
                script = self.dir / f"read_{name}.tcl"
                script.write_text(
                    "\n".join(
                        [
                            f"foreach o [get_objects /{name}/{DUT}/*] {{",
                            '  set d [lindex [split [describe $o] "\\n"] 0]',
                            '  if {[string match "*Port(*" $d]} { puts "FACT\\t$d\\t" }',
                            (
                                '  if {[string match "*Parameter:*" $d]} '
                                '{ puts "FACT\\t$d\\t[get_value $o]" }'
                            ),
                            "}",
                            "run all",
                            "quit",
                        ]
                    )
                    + "\n"
                )
                step = tools.run(
                    f"{self.name}-xsim-{label}",
                    ["xsim", f"snap_{name}", "-tclbatch", script.name],
                    self.dir,
                    record=record,
                )
            outcome = classify_xsim((True, ""), wrapper, elaboration, step, self.files)
            return outcome, step[1]


def inventory_of(
    stated: "reader.Interface", view: str, text: str
) -> tuple[str | None, "Inventory"]:
    """What XSim's listing and readout of a point's instance read, from its step's
    transcript: (a failure where a reading is missing, the inventory)."""
    inv = Inventory("", view, view)
    rows: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("READ\t"):
            rows.append(line.split("\t")[1:])
        elif line.startswith("FACT\t"):
            _, described, value = (line.split("\t", 2) + [""])[:3]
            pname, direction, ranges = parse_described(described)
            if not _IDENTIFIER.fullmatch(pname):
                continue
            if direction is None:
                inv.constants[pname] = Constant(pname, value, ranges)
            else:
                inv.pins[pname] = Pin(pname, direction, ranges)
    failure = readings(stated, rows, inv)
    for name, const in inv.constants.items():
        p = stated.param(name)
        if p is not None:
            const.value = typed_value(p, const.xsim, const.exact)
            if p.dims and const.value is not None:
                const.value = shaped(const.value, const.ranges[: len(p.dims)])
    return failure, inv


def _in_instance(expression: str, instance: str, names: set[str]) -> str:
    """An expression with each parameter it names referred to in the instance."""
    return _IDENTIFIER.sub(
        lambda m: f"{instance}.{m.group(0)}" if m.group(0) in names else m.group(0), expression
    )


def bound_texts(stated: "reader.Interface") -> list[str]:
    """Every extent expression the interface states (a number or a name needs no evaluation)."""
    texts: list[str] = []
    for p in stated.params:
        for b in p.packed + p.dims:
            if not re.fullmatch(r"\d+", b) and not _IDENTIFIER.fullmatch(b) and b not in texts:
                texts.append(b)
    return texts


def readout(stated: "reader.Interface") -> list[str]:
    """The wrapper's step, reading from the instance what XSim's listing does not
    state exactly, a `READ` row each: a string's length and bytes, an untyped
    parameter's width and bits, a shortreal's bits, a bit or logic array's elements in
    binary (the listing prints them in decimal), each extent expression, each
    parameter's $typename and signedness. One step, so that time 0's checks run, then
    the marker."""
    names = {p.name for p in stated.params}
    texts = bound_texts(stated)
    inst = DUT
    body = ["\tinitial begin"]
    for p in stated.params:
        ref = f"{inst}.{p.name}"
        body.append(f'\t\t$display("READ\\tTYPENAME\\t{p.name}\\t<%s>", $typename({ref}));')
        if p.type == "string":
            body.append(f'\t\t$display("READ\\tSTRING\\t{p.name}\\t%0d:%h", {ref}.len(), {ref});')
            continue
        element = ref + "[0]" * len(p.dims)
        body.append(
            f'\t\t$display("READ\\tSIGNED\\t{p.name}\\t%0d", (({element} - {element}) - 1) < 0);'
        )
        if p.type == "untyped":
            body.append(
                f'\t\t$display("READ\\tUNTYPED\\t{p.name}\\t%0d\'h%h", $bits({ref}), {ref});'
            )
        elif p.dims and p.type in ("shortreal", "bit", "logic"):
            index = [f"i{k}" for k in range(len(p.dims))]
            fmt = ",".join(["%0d"] * len(index))
            at = "".join(f"[{i}]" for i in index)
            kind, shown, element = (
                ("REAL", "%h", f"$shortrealtobits({ref}{at})")
                if p.type == "shortreal"
                else ("BITS", "%b", f"{ref}{at}")
            )
            body.append(
                f"\t\tforeach ({ref}[{', '.join(index)}]) "
                f'$display("READ\\t{kind}\\t{p.name}\\t{fmt}\\t{shown}",'
                f" {', '.join(index)}, {element});"
            )
        elif p.type == "shortreal":
            body.append(f'\t\t$display("READ\\tREAL\\t{p.name}\\t\\t%h", $shortrealtobits({ref}));')
    for k, text in enumerate(texts):
        body.append(f'\t\t$display("READ\\tBOUND\\t{k}\\t%0d", {_in_instance(text, inst, names)});')
    body += [f'\t\t#1 $display("{STEP}");', "\t\t$finish;", "\tend"]
    return body


def _nest(
    elements: Mapping[tuple[int, ...], str], extents: Sequence[int], prefix: tuple[int, ...]
) -> Any:
    """Elements by index as nested tuples of the extents."""
    if len(prefix) == len(extents):
        return elements.get(prefix)
    return tuple(_nest(elements, extents, (*prefix, i)) for i in range(extents[len(prefix)]))


def readings(
    stated: "reader.Interface", rows: Sequence[Sequence[str]], inv: "Inventory"
) -> str | None:
    """Fill an inventory from the readout's rows; a failure where a reading is missing."""
    texts = bound_texts(stated)
    arrays: dict[str, dict[tuple[int, ...], str]] = {}
    for row in rows:
        kind = row[0]
        if kind == "TYPENAME" and len(row) == 3:
            inv.typenames[row[1]] = row[2][1:-1].strip()
        elif kind == "SIGNED" and len(row) == 3:
            inv.signed[row[1]] = row[2].strip() == "1"
        elif kind in ("STRING", "UNTYPED") and len(row) == 3:
            inv.constants.setdefault(row[1], Constant(row[1])).exact = row[2]
        elif kind in ("REAL", "BITS") and len(row) == 4:
            index = tuple(int(i) for i in row[2].split(",")) if row[2] else ()
            arrays.setdefault(row[1], {})[index] = row[3]
        elif kind == "BOUND" and len(row) == 3:
            inv.evaluated[texts[int(row[1])]] = int(row[2])
    for name, elements in arrays.items():
        c = inv.constants.setdefault(name, Constant(name))
        if () in elements:
            c.exact = elements[()]
            continue
        extents = [max(i[k] for i in elements) + 1 for k in range(len(next(iter(elements))))]
        c.exact = _nest(elements, extents, ())
    missing = [p.name for p in stated.params if p.name not in inv.typenames]
    if missing:
        return f"the step printed no reading of {', '.join(missing[:5])}"
    return None


# ---------------------------------------------------------------------------
# Vivado: each point a design in a process of its own

#: the census of a design's leaf cells, a black-box count and a search for
#: combinational loops through the leaves' nets, each row printed
CENSUS = """\
set leaves [get_cells -quiet -hierarchical -filter {IS_PRIMITIVE}]
foreach c $leaves {
\tset row [list [get_property NAME $c] [get_property REF_NAME $c]]
\tforeach p {PRIMITIVE_GROUP IS_SEQUENTIAL} {
\t\tif {[catch {lappend row [get_property $p $c]}]} { lappend row ? }
\t}
\tputs "CENSUS\\tCELL\\t[join $row \\t]"
}
if {[catch {puts "CENSUS\\tBLACKBOX\\t[llength [get_cells -quiet -hierarchical -filter {IS_BLACKBOX}]]"}]} {
\tputs "CENSUS\\tBLACKBOX\\t?"
}
set succ [dict create]
foreach c $leaves {
\tset next {}
\tforeach op [get_pins -quiet -of $c -filter {DIRECTION == OUT}] {
\t\tforeach n [get_nets -quiet -of $op] {
\t\t\tforeach ip [get_pins -quiet -leaf -of $n -filter {DIRECTION == IN}] {
\t\t\t\tlappend next [get_property NAME [get_cells -of $ip]]
\t\t\t}
\t\t}
\t}
\tdict set succ [get_property NAME $c] [lsort -unique $next]
}
foreach c [dict keys $succ] {
\tset seen [dict create]
\tset todo [dict get $succ $c]
\twhile {[llength $todo]} {
\t\tset x [lindex $todo 0]
\t\tset todo [lrange $todo 1 end]
\t\tif {$x eq $c} { puts "CENSUS\\tLOOP\\t$c"; break }
\t\tif {[dict exists $seen $x]} continue
\t\tdict set seen $x 1
\t\tif {[dict exists $succ $x]} { lappend todo {*}[dict get $succ $x] }
\t}
}
puts "CENSUS\\tDONE"
"""


def vivado_design(
    tools: Tools,
    directory: Path,
    label: str,
    sources: Sequence[tuple[Path, str]],
    top: str,
    parameters: Mapping[str, str] | None,
    part: str,
    record: list[str],
    census: bool = False,
) -> tuple[bool, str, list[str]]:
    """One design elaborated by Vivado's RTL elaboration (`synth_design -rtl`) in a
    process of its own, in a directory of its own: a wrapper holding the top once, as
    `dut`, at the parameters (each a literal's text), or, without parameters, the
    reference, a parameterless module whose cell's properties are the tool's own. The
    cell's properties and pins are printed, a row each, and with `census` the census
    of its leaf cells. (Exit 0, the printed text, the log's lines of the design.)"""
    directory.mkdir(parents=True, exist_ok=True)
    if parameters is None:
        name = f"{REFERENCE}_top"
        files = [(directory / f"{REFERENCE}.sv", "sv")]
        files[0][0].write_text(
            f"module {name};\n\t{REFERENCE} {DUT} (.a(1'b0), .b());\nendmodule\n"
            f"module {REFERENCE} (input logic a, output logic b);\n\tassign b = a;\nendmodule\n"
        )
    else:
        name = write_wrapper(directory, top, label, parameters)
        files = list(sources) + [(directory / f"{name}.sv", "sv")]
    reads = {"vhdl2019": "read_vhdl -vhdl2019", "verilog": "read_verilog", "sv": "read_verilog -sv"}
    lines = [f"{reads[kind]} {{{path}}}" for path, kind in files]
    lines += [
        f"if {{[catch {{synth_design -rtl -top {name} -part {part} -mode out_of_context}}]}} {{",
        f'\tputs "{REFUSED}"',
        "\texit 0",
        "}",
    ]
    if parameters is None:
        lines += [
            f"set c [get_cells {DUT}]",
            'foreach p [list_property $c] { puts "OWN\\t$p\\t<[get_property $p $c]>" }',
        ]
    else:
        lines += [
            f"set c [get_cells {DUT}]",
            'foreach line [split [report_property -return_string $c] "\\n"] {',
            f'\tputs "TYPE\\t{name}\\t$line"',
            "}",
            "foreach p [list_property $c] {",
            f'\tputs "VALUE\\t{name}\\t$p\\t<[get_property $p $c]>"',
            "}",
            "foreach p [get_pins -of $c] {",
            "\tset f [list [get_property REF_PIN_NAME $p] [get_property DIRECTION $p]]",
            "\tlappend f [get_property BUS_NAME $p] [get_property BUS_WIDTH $p]",
            f'\tputs "PIN\\t{name}\\t[join $f \\t]"',
            "}",
        ]
        if census:
            lines.append(CENSUS)
    lines.append(f'puts "{ACCEPTED}"')
    script = directory / "vivado.tcl"
    script.write_text("\n".join(lines) + "\n")
    log = directory / "vivado.log"
    ok, text = tools.run(
        f"vivado-{label}",
        ["vivado", "-mode", "batch", "-nojournal", "-log", str(log), "-source", str(script)],
        directory,
        record=record,
    )
    full = log.read_text(errors="replace") if log.is_file() else text
    found = designs_of(full).get(name)
    if found is None:
        found = full.splitlines()
    return ok, text, found


@dataclass
class Census:
    """A design's census: its leaf cells by class, its black boxes and the leaves on a
    combinational loop; None where the census did not complete."""

    combinational: list[str] = field(default_factory=list)
    state: list[str] = field(default_factory=list)
    unclassified: list[str] = field(default_factory=list)
    blackboxes: int | None = None
    loops: list[str] = field(default_factory=list)
    done: bool = False


#: the leaf cells of RTL elaboration that hold no state: gates, operators,
#: multiplexers; GND and VCC are of the group OTHERS, by name, and the bit select
#: RTL_BSEL (a variable index) of the group RTL_SPECIAL, by name
COMBINATIONAL = ("RTL_GATE", "RTL_OPERATOR", "RTL_MUX")
CONSTANTS = ("GND", "VCC")
SELECTS = ("RTL_BSEL",)
#: the groups that hold state: flip-flops and latches, memories, register primitives
STATE = ("RTL_REGISTER", "RTL_MEMORY", "REGISTER")


def census_of(text: str) -> Census:
    """A census from the rows Vivado printed."""
    c = Census()
    for line in text.splitlines():
        f = line.rstrip("\n").split("\t")
        if f[0] != "CENSUS" or len(f) < 2:
            continue
        if f[1] == "CELL" and len(f) >= 6:
            name, ref, group, sequential = f[2], f[3], f[4], f[5]
            what = f"{name} ({ref}, {group})"
            if group in STATE or sequential in ("1", "true"):
                c.state.append(what)
            elif (
                group in COMBINATIONAL
                or (group == "OTHERS" and ref in CONSTANTS)
                or (group == "RTL_SPECIAL" and ref in SELECTS)
            ):
                c.combinational.append(what)
            else:
                c.unclassified.append(what)
        elif f[1] == "BLACKBOX" and len(f) >= 3:
            c.blackboxes = int(f[2]) if f[2].isdigit() else None
        elif f[1] == "LOOP" and len(f) >= 3:
            c.loops.append(f[2])
        elif f[1] == "DONE":
            c.done = True
    return c


# ---------------------------------------------------------------------------
# Points: where an elaboration runs, and what it came to


@dataclass(frozen=True)
class Point:
    """Where an elaboration runs: the tool (`xsim`, `vivado`), the view, the part, the
    selection of options, the binding (each parameter's literal, `@gen@` unresolved),
    the -generate it runs with its own binding, the files that command wrote that the
    point is elaborated without (`absent`), and, for a reset's attestation, the reset
    pin its bench drives (`bench`). Every XSim point is elaborated with the listing and
    the step, every Vivado point with its cell's rows: two points are one elaboration
    only where all of these are equal."""

    tool: str
    view: str
    part: str
    options: tuple[str, ...]
    binding: tuple[tuple[str, str], ...]
    generate: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()
    bench: str = ""

    @property
    def values(self) -> dict[str, str]:
        """The binding as a mapping."""
        return dict(self.binding)

    @property
    def cell(self) -> str:
        """The tool and view, `XSim in simulation`."""
        return f"{'XSim' if self.tool == 'xsim' else 'Vivado'} in {self.view}"

    def record(self) -> dict[str, Any]:
        """The point as the records keep it."""
        return {
            "tool": self.tool,
            "view": self.view,
            "part": self.part,
            "options": list(self.options),
            "binding": dict(self.binding),
            "generate": list(self.generate),
            "absent": list(self.absent),
            "bench": self.bench,
        }


@dataclass
class Elaboration:
    """One point elaborated: its outcome, what the tools read of its instance (XSim's
    inventory, Vivado's cell joined to it), Vivado's design lines and census, its
    generated products' digests, its tool invocations, and the sides that read it;
    and its evidence record: every run at the point with its exit and its severity
    inventory (`runs`), the readback of each bound parameter by tool (`readback`), each
    product's validation (`validated`, by file: how; `unvalidated`, why not), and the
    files a missing-file point removed (`removed`)."""

    id: str
    point: Point
    outcome: Outcome | None = None
    inventory: Inventory | None = None
    lines: list[str] = field(default_factory=list)
    printed: str = ""
    step: str = ""
    census: Census | None = None
    products: dict[str, str] = field(default_factory=dict)
    directory: Path | None = None
    invocations: list[str] = field(default_factory=list)
    consumers: list[str] = field(default_factory=list)
    generator: str = ""
    recorded: dict[str, str] = field(default_factory=dict)
    runs: list[dict[str, Any]] = field(default_factory=list)
    readback: dict[str, dict[str, str]] = field(default_factory=dict)
    validated: dict[str, str] = field(default_factory=dict)
    unvalidated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def ran(self, tool: str) -> bool:
        """Whether the cell's own tool ran at this point: XSim's `xelab`, Vivado."""
        return any(r["tool"] == ("xelab" if tool == "xsim" else "vivado") for r in self.runs)

    def gaps(self, acceptance: bool) -> list[str]:
        """The parts of the evidence record a verdict on this elaboration lacks: the
        cell's tool run at the point; each run's exit known, no signal, no deadline; for
        an acceptance, every bound parameter the interface states read back equal in the tool; every product
        validated."""
        out = []
        if self.outcome is not None and self.outcome.kind == "preparation refused":
            return [f"no tool ran at {self.id}: its preparation refused the binding"]
        if not self.ran(self.point.tool):
            out.append(
                f"no {'XSim elaboration' if self.point.tool == 'xsim' else 'Vivado run'}"
                f" at {self.id}"
            )
        for r in self.runs:
            if r["signal"] or r["timeout"] or r["exit"] is None:
                state = r["signal"] or ("its deadline" if r["timeout"] else "no exit status")
                out.append(f"{r['tool']} at {self.id} ended by {state}")
        if acceptance:
            read = self.readback.get(self.point.tool, {})
            for name, _ in self.point.binding:
                if read.get(name) not in ("equal", "not stated"):
                    out.append(
                        f"{'XSim' if self.point.tool == 'xsim' else 'Vivado'} at {self.id}: {name}"
                        f" {read.get(name) or 'not read back'}"
                    )
        out += [f"{self.id}: {why}" for why in self.unvalidated]
        return out

    def record(self) -> dict[str, Any]:
        """The elaboration as the records keep it, its evidence record with it."""
        return {
            "id": self.id,
            "point": self.point.record(),
            "outcome": None if self.outcome is None else self.outcome.record(),
            "products": self.products,
            "recorded": self.recorded,
            "directory": None if self.directory is None else str(self.directory),
            "invocations": self.invocations,
            "consumers": self.consumers,
            "evidence": {
                "runs": self.runs,
                "readback": self.readback,
                "validated": self.validated,
                "unvalidated": self.unvalidated,
                "removed": self.removed,
            },
        }


def _not_equal(readback: Mapping[str, str]) -> list[str]:
    """The parameters a readback does not show equal, each with what it shows."""
    return [f"{n}: {s}" for n, s in readback.items() if s not in ("equal", "not stated")]


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def validate_products(
    directory: Path, own: str
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """The products a point's -generate wrote under its directory, validated against
    the point's binding record `own`: (each file's record, where it keeps one; each
    validated file and how, by its own record or named by a recording index; why each
    other file is not). A file that records another binding is not validated."""
    recorded = product_records(directory)
    validated: dict[str, str] = {}
    unvalidated: list[str] = []
    indices = [n for n, r in recorded.items() if r == own]
    texts = {n: (directory / n).read_text(errors="replace") for n in indices}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = str(path.relative_to(directory))
        if name in recorded:
            if recorded[name] == own:
                validated[name] = "records the point's binding"
            else:
                unvalidated.append(f"{name} records another binding, '{recorded[name]}'")
            continue
        by = next(
            (
                n
                for n in indices
                if re.search(rf"(?<![\w.]){re.escape(path.name)}(?![\w.])", texts[n])
            ),
            None,
        )
        if by is not None:
            validated[name] = f"named by {by}, which records the point's binding"
        else:
            unvalidated.append(f"{name} records no binding and no recording index names it")
    return recorded, validated, unvalidated


def product_records(directory: Path) -> dict[str, str]:
    """The generated products under a directory that record the binding they were
    generated for, as a strict index does (a last line ``record <binding record>``),
    by path relative to it, and the record each keeps."""
    out = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            try:
                last = path.read_text().rstrip("\n").rpartition("\n")[2]
            except UnicodeDecodeError:
                continue
            if last.startswith("record "):
                out[str(path.relative_to(directory))] = last[len("record ") :]
    return out


def _files_digests(directory: Path) -> dict[str, str]:
    """Each file under a directory, by its path relative to it, and its content's digest."""
    out = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(directory))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


#: the bounds of the integral types of fixed width
TYPE_LIMITS = {"int unsigned": (0, 2**32 - 1), "int": (-(2**31), 2**31 - 1)}


def _next_single(value: float, up: bool) -> float:
    """The next single-precision value above (`up`) or below a value made single."""
    bits = struct.unpack(">I", struct.pack(">f", value))[0]
    if value == 0.0:
        bits = 1 if up else 0x80000001
    elif (value > 0) == up:
        bits += 1
    else:
        bits -= 1
    return struct.unpack(">f", struct.pack(">I", bits))[0]


def _single(value: float) -> float:
    return struct.unpack(">f", struct.pack(">f", value))[0]


def type_range(p: "reader.Param", width: int | None = None) -> tuple[int, int] | None:
    """An integral parameter's range: its type's, a scalar bit's or logic's 0 and 1, a
    vector's of its width (given, else its stated extents where each is a number);
    None for other types, and for a vector whose width is not known."""
    if p.type in TYPE_LIMITS:
        return TYPE_LIMITS[p.type]
    if p.type in ("bit", "logic"):
        if not p.packed:
            return (0, 1)
        if width is None and all(re.fullmatch(r"\d+", b) for b in p.packed):
            width = math.prod(int(b) for b in p.packed)
        return (0, 2**width - 1) if width is not None else None
    return None


def outsiders(p: "reader.Param", members: Sequence[Any], width: int | None = None) -> list[Any]:
    """The values outside a finite set of a parameter's, each distinct from every
    member after the tool's coercion to its type: an integral set's integer neighbours
    within the type, a shortreal set's next single value above its greatest and below
    its least, a string set's members joined and followed by `_`; an untyped set by
    each kind of its literals. Empty where the set covers its type."""
    ints = [m for m in members if isinstance(m, int)]
    strings = [m for m in members if isinstance(m, str)]
    reals = [m for m in members if isinstance(m, float)]
    out: list[Any] = []
    if p.type == "shortreal":
        single = sorted({_single(float(m)) for m in members})
        if single:
            for v in (_next_single(single[0], False), _next_single(single[-1], True)):
                if v not in single and v not in out:
                    out.append(v)
        return out
    if ints:
        low, high = type_range(p, width) or TYPE_LIMITS["int"]
        if p.type == "untyped":
            low, high = TYPE_LIMITS["int"]
        taken = set(ints)
        for m in sorted(taken):
            for v in (m - 1, m + 1):
                if low <= v <= high and v not in taken and v not in out:
                    out.append(v)
    if strings:
        out.append("".join(strings) + "_")
    if reals and p.type == "untyped":
        single = sorted({_single(m) for m in reals})
        for v in (_next_single(single[0], False), _next_single(single[-1], True)):
            if v not in single and v not in out:
                out.append(v)
    return out


def powers(p: "reader.Param", greatest: int) -> list[int]:
    """The powers of two a -pow2 parameter's members are: within -min (else 1) and
    -max (else the greatest value a case binds)."""
    low = p.minimum if p.minimum is not None else 1
    high = p.maximum if p.maximum is not None else greatest
    out, v = [], 1
    while v <= high:
        if v >= low:
            out.append(v)
        v *= 2
    return out


def _folded(value: Any, width: int) -> int:
    """A packed vector given as an assignment pattern, as one integer of its elements."""
    folded = 0
    for element in _elements(value):
        folded = (folded << width) | element
    return folded


# ---------------------------------------------------------------------------
# Statements: each side of each, its witnesses and its status

#: the statuses of a side, worst first: a run passes where none is contradicted, and
#: under --strict where none is incomplete either. `unverified` marks what the
#: interface states and the tools do not check (wiring, a reset's length), `unstated` a guard
#: it lists as one the format cannot state; neither fails a run, and a side unverified in one release is not witnessed
#: over several.
STATUSES = (
    "contradicted",
    "incomplete",
    "unverified",
    "witnessed",
    "unstated",
    "not claimed",
    "type limit",
)
#: the statuses a run lists, each side on a line of its own: a contradicted side
#: fails the run, an incomplete one only under --strict
LISTED = ("contradicted", "incomplete")


def failing(strict: bool) -> tuple[str, ...]:
    """The statuses that fail a run: a contradicted side always, an incomplete one
    only under --strict (it is listed either way)."""
    return LISTED if strict else ("contradicted",)


@dataclass
class Witness:
    """One elaboration a side requires: its role (`at -min`, `alone`, ...), the
    outcome it must have (`accepted`, `refused`, `missing`, `no value`, `localparam`,
    `synthesis`; `observe`, none, its outcome recorded), its point, and its control,
    the anchor's binding normalised as the point is, whose acceptance a counterexample
    needs; `delta` holds each parameter the two bind differently, `joint` why the pair
    differs in more than the statement's parameters, `units` the units a `missing`
    outcome names, `scope` who refuses a scoped side (`generator`), `missing` the
    parts of the evidence record its verdict lacked."""

    role: str
    expect: str
    point: Point | None
    control: Point | None = None
    delta: dict[str, list[str | None]] = field(default_factory=dict)
    joint: str = ""
    units: frozenset[str] = frozenset()
    name: str = ""
    file: str = ""
    verdict: str = ""
    reason: str = ""
    scope: str = ""
    missing: list[str] = field(default_factory=list)


@dataclass
class Side:
    """A side of a statement, witnessed on its own: its witnesses, its status and why."""

    name: str
    witnesses: list[Witness] = field(default_factory=list)
    status: str = ""
    reason: str = ""


@dataclass
class Statement:
    """A line or option of the interface or the cases that the tools can bear out or
    contradict, or that is stated for a reader alone, with its sides."""

    kind: str
    subject: str
    line: int | None
    sides: list[Side] = field(default_factory=list)

    def side(self, name: str, status: str = "", reason: str = "") -> Side:
        """A new side of the statement."""
        s = Side(name, status=status, reason=reason)
        self.sides.append(s)
        return s


def _binding_text(w: "Witness") -> str:
    """What a witness's point moved, `W=1`, for the words of a refusal."""
    moved = {k: v[1] for k, v in w.delta.items() if not k.startswith("(")}
    return (
        " ".join(f"{k}={'(omitted)' if v is None else v}" for k, v in moved.items()) or "its point"
    )


def worst(statuses: Iterable[str]) -> str:
    """The worst of statuses."""
    found = list(statuses)
    return min(found, key=STATUSES.index) if found else "witnessed"


class Faults:
    """The faults the readings show, by the line they contradict: one Error line each."""

    def __init__(self):
        self.found: dict[tuple, list[str]] = {}
        self.lines: dict[tuple, int | None] = {}

    def add(self, key: tuple, text: str, line: int | None = None) -> None:
        """A fault against `key`, a line's directive and name, once, at its number in its
        file if known."""
        found = self.found.setdefault(key, [])
        if text not in found:
            found.append(text)
        if line is not None:
            self.lines[key] = line

    def report(self, stated: "reader.Interface", cases: "reader.Cases") -> list[str]:
        """One Error line per line contradicted, naming its file, its number and what it
        states."""
        out = []
        for key, texts in self.found.items():
            path = cases.path if key[0] in OF_CASES else stated.path
            out.append(
                f"Error: {where_in(path, self.lines.get(key))}: {stated.top} "
                f"{' '.join(str(k) for k in key)}: {'; '.join(texts)}"
            )
        return out


#: the kinds of statement and the directives whose lines stand in the cases file
OF_CASES = ("case", "tie", "refused", "lacks", "mismatch")


def where_in(path: Path, line: int | None) -> str:
    """A file, relative to the library, and a line of it."""
    path = path.relative_to(reader.ROOT) if path.is_relative_to(reader.ROOT) else path
    return f"{path}:{line}" if line else str(path)


#: the element a fill of a re-dimensioned array takes where the anchor's has none
_ZERO = {"int unsigned": "'0", "int": "'0", "bit": "'0", "logic": "'0", "shortreal": "0.0"}
_FILL = re.compile(r"'\{default: (.*)\}$")


def fills(stated: "reader.Interface", moved: Iterable[str]) -> list["reader.Param"]:
    """The arrays whose unpacked extents name a moved parameter: those a point binds
    filled, in the witness and its control alike."""
    moved = set(moved)
    return [
        p
        for p in stated.params
        if p.name not in moved
        and p.dims
        and any(re.search(rf"\b{re.escape(n)}\b", d) for d in p.dims for n in moved)
    ]


def render_read(p: "reader.Param", value: Any) -> str | None:
    """A parameter's read value as a literal: integers and strings as they are, a
    shortreal's bits as its value; None where the tools read no value or an unknown
    bit."""
    if value is None:
        return None
    if p.type == "shortreal":
        try:
            value = _walk(value, lambda bits: struct.unpack(">f", bytes.fromhex(bits))[0])
        except (TypeError, ValueError):
            return None
    elements = _elements(value)
    if p.type in ("int unsigned", "int", "bit", "logic") and any(
        not isinstance(v, int) for v in elements
    ):
        return None
    try:
        return reader.render(value)
    except (TypeError, reader.Refusal):
        return None


def first_element(p: "reader.Param", value: Any) -> str | None:
    """The literal of an array's element at index 0 in every dimension."""
    while isinstance(value, tuple):
        if not value:
            return _ZERO.get(p.type)
        value = value[0]
    return render_read(replace(p, dims=()), value) if value is not None else None


@dataclass
class Products:
    """What a point's -generate made: its directory, the sources it wrote, every
    file's digest, its run's record, its failure and its refusal's message, each
    file's record, and the files validated against the point's own binding record
    (`own`) and those not."""

    directory: Path
    generated: list[Path] = field(default_factory=list)
    digests: dict[str, str] = field(default_factory=dict)
    run: dict[str, Any] | None = None
    failure: str | None = None
    refusal: str | None = None
    recorded: dict[str, str] = field(default_factory=dict)
    validated: dict[str, str] = field(default_factory=dict)
    unvalidated: list[str] = field(default_factory=list)
    own: str = ""


# ---------------------------------------------------------------------------
# The check


#: the namespace of an IP's component file (IP-XACT 1685-2009)
_SPIRIT = "{http://www.spiritconsortium.org/XMLSchema/SPIRIT/1685-2009}"


def component_resets(path: Path) -> list[tuple[str, str]]:
    """The reset interfaces of a packaged IP's component file: the pin of each and the
    level its POLARITY gives, `low` or `high`."""
    out = []
    for bus in ElementTree.parse(path).getroot().iter(f"{_SPIRIT}busInterface"):
        kind = bus.find(f"{_SPIRIT}busType")
        if (kind.get(f"{_SPIRIT}library"), kind.get(f"{_SPIRIT}name")) != ("signal", "reset"):
            continue
        pin = bus.findtext(f".//{_SPIRIT}physicalPort/{_SPIRIT}name")
        levels = {
            p.findtext(f"{_SPIRIT}name"): p.findtext(f"{_SPIRIT}value")
            for p in bus.iter(f"{_SPIRIT}parameter")
        }
        out.append((pin, {"ACTIVE_LOW": "low", "ACTIVE_HIGH": "high"}[levels["POLARITY"]]))
    return out


class Check:
    """The interface of a top witnessed by the tools: run() reads its cases, plans each
    statement's witnesses, elaborates each point once, and gives each side its status."""

    def __init__(self, module: str, work: Path, jobs: int | None = None, strict: bool = False):
        self.module = module
        #: whether an incomplete side fails the run (--strict)
        self.strict = strict
        self.interface = reader.interface(module)
        self.cases = reader.cases(module)
        #: every pin the interface declares
        self.declared = reader.declared_pins(self.interface)
        self.work = work
        self.tools = Tools(work)
        self.faults = Faults()
        self.notes: list[str] = []
        self.jobs = jobs or int(os.environ.get("ABC_INTERFACE_JOBS", "1") or 1)
        #: the XSim analyses, by view, selection and the digests of generated sources
        self.analyses: dict[tuple, Analysis] = {}
        #: each point's elaboration
        self.done: dict[Point, Elaboration] = {}
        self._products: dict[str, Products] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        #: each accepted case's reading points, by view and tool
        self.reading: dict[str, dict[tuple[str, str], Point]] = {}
        #: what the tools read of each case, by view and case
        self.inventories: dict[str, dict[str, Inventory]] = {}
        #: the constants the tools list that the interface does not state, by view
        self.listed: dict[str, set[str]] = {}
        #: each accepted case's readings not read on a complete evidence record, and why
        self.unread: dict[str, list[str]] = {}
        #: the readings attempted: each accepted case's, in each tool and view
        self.attempted = 0
        #: the run's identity, as the records keep it (`ABC_INTERFACE_RUN`, where set)
        self.identity = os.environ.get("ABC_INTERFACE_RUN", "")
        #: Vivado's own properties of a cell, from the reference (None where it failed)
        self.own: str | None = ""
        self.reference_failure = ""
        self.statements: list[Statement] = []
        self.parts: set[str] = set()

    def note(self, text: str) -> None:
        """A line of the report that is no fault: what the check did or saw."""
        self.notes.append(f"abc: interface {self.interface.top}: {text}")

    def fault_param(self, name: str, text: str) -> None:
        """A fault against the parameter `name`, at its line where the interface states it."""
        p = self.interface.param(name)
        self.faults.add(("param", name), text, p.line if p else None)

    def part(self, case: "reader.Case") -> str:
        """The part a case is elaborated at: its own, or the library's default."""
        return case.part or PART

    @property
    def clockless(self) -> bool:
        return self.interface.clockless

    # -- points: their products, analyses and elaborations

    def point(
        self,
        tool: str,
        view: str,
        case: "reader.Case",
        binding: Mapping[str, str],
        options: Sequence[str] | None = None,
        absent: Sequence[str] = (),
        bench: str = "",
    ) -> Point:
        """A point of a case's context: its part, selection and -generate, the binding
        in the interface's order of the parameters."""
        order = {p.name: i for i, p in enumerate(self.interface.params)}
        return Point(
            tool,
            view,
            self.part(case),
            tuple(case.options if options is None else options),
            tuple(sorted(binding.items(), key=lambda kv: order.get(kv[0], len(order)))),
            tuple(case.generate),
            tuple(absent),
            bench,
        )

    def lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())

    def products(self, point: Point) -> "Products":
        """A point's generated products: its directory, where its case's -generate ran
        with the point's binding in ABC_GENERICS (`@python@` this Python, `@src@` the
        top's directory, `@gen@` and the working directory its own), the sources it
        wrote, every file's digest and validation, the generator's run, its failure and
        its refusal's message (`ABC_GENERATE_REFUSED: <message>`), if any. Once per
        binding and command."""
        key = _digest(point.generate, point.binding)[:16]
        with self.lock(f"products-{key}"):
            if key in self._products:
                return self._products[key]
            directory = self.work / "points" / key
            directory.mkdir(parents=True, exist_ok=True)
            found = Products(directory)
            if point.generate:
                gen = str(directory)
                src = str(self.cases.path.parent)
                command = [
                    w.replace("@python@", sys.executable)
                    .replace("@src@", src)
                    .replace("@gen@", gen)
                    for w in point.generate
                ]
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k not in ("PYTHON", "PYTHONHOME", "PYTHONPATH")
                }
                env["ABC_GENERICS"] = " ".join(
                    f"{k}={t.replace('@gen@', gen)}" for k, t in point.binding
                )
                run = self.tools.run(f"generate-{key}", command, directory, env)
                found.run = run.record()
                found.run["tool"] = "generate"
                ok, text = run
                if not ok:
                    found.failure = first_lines(text, 2) if "rror" in text else text.strip()[-300:]
                    refused = GENERATE_REFUSED.search(text)
                    if refused is not None:
                        found.refusal = refused.group(1).strip()
            found.generated = sorted(directory.glob("*.sv")) + sorted(directory.glob("*.vhdl"))
            found.digests = _files_digests(directory)
            if point.generate:
                own = reader.binding_record(
                    (k, t.replace("@gen@", str(directory))) for k, t in point.binding
                )
                found.recorded, found.validated, found.unvalidated = validate_products(
                    directory, own
                )
                found.own = own
            self._products[key] = found
            return found

    def analysis(self, view: str, options: Sequence[str], generated: Sequence[Path]) -> Analysis:
        """The XSim analysis of a view's sources under a selection, with generated
        sources ahead of them: one per distinct set, each in a directory of its own."""
        sources = tuple((g.name, hashlib.sha256(g.read_bytes()).hexdigest()) for g in generated)
        key = (view, tuple(options), sources)
        with self._lock:
            if key not in self.analyses:
                name = view
                if tuple(options) != tuple(reader.options(self.module)):
                    name += "-options" + "".join(f"-{o}" for o in options)
                if sources:
                    name += "-" + _digest(sources)[:8]
                taken = {a.name for a in self.analyses.values()}
                while name in taken:
                    name += "_"
                self.analyses[key] = Analysis(self, view, name, generated, options)
                self.note(
                    f"XSim analysis {name}: {view}, options {' '.join(options) or 'none'}"
                    + (f", generated {' '.join(g.name for g in generated)}" if generated else "")
                )
            return self.analyses[key]

    def synthesis_sources(
        self, options: Sequence[str], generated: Sequence[Path]
    ) -> list[tuple[Path, str]]:
        """The sources Vivado reads for a point: its generated ones, then the synthesis
        view's under its selection."""
        found = reader.sources(self.module, "synthesis", options)
        return [(p, _kind(p)) for p in generated] + [
            (s.path, s.kind) for s in found if s.kind != "xdc"
        ]

    def elaborate(self, point: Point) -> Elaboration:
        """A point's elaboration, once: its products generated and validated, its tool
        run, its outcome typed, and, where accepted, its instance read back against its
        binding (an accepted point whose effective values differ from its binding or
        are not read, or whose design carries a critical warning no fact accounts for,
        is incomplete). A -generate that refuses the binding is the outcome
        `preparation refused`: no tool runs."""
        with self._lock:
            if point in self.done:
                return self.done[point]
            e = Elaboration(f"e{len(self.done) + 1:04d}", point)
            self.done[point] = e
        made = self.products(point)
        directory = made.directory
        e.directory, e.products = directory, dict(made.digests)
        e.recorded, e.validated = dict(made.recorded), dict(made.validated)
        e.unvalidated = list(made.unvalidated)
        if made.run is not None:
            e.runs.append(made.run)
        if made.refusal is not None:
            e.generator = made.refusal
            e.outcome = Outcome(
                "preparation refused", f"its -generate refused the binding: {made.refusal}"
            )
            self.note(f"{e.id} {point.cell} at {point.part}: {e.outcome.text()}")
            return e
        if made.failure is not None:
            e.generator = made.failure
            e.outcome = Outcome("incomplete", f"its -generate failed: {made.failure}")
            self.note(f"{e.id} {point.cell} at {point.part}: {e.outcome.text()}")
            return e
        # a strict index records the binding it was generated for: one that records
        # another binding cannot stand for this point
        stale = [f"{n} records '{r}'" for n, r in e.recorded.items() if r != made.own]
        if stale:
            e.generator = "; ".join(stale)
            e.outcome = Outcome(
                "incomplete",
                f"its -generate wrote an index for another binding than the point's"
                f" '{made.own}': {e.generator}",
            )
            self.note(f"{e.id} {point.cell} at {point.part}: {e.outcome.text()}")
            return e
        resolved = {k: t.replace("@gen@", str(directory)) for k, t in point.binding}
        moved: list[tuple[Path, Path]] = []
        lock = self.lock(f"products-dir-{directory}")
        with lock:
            for name in point.absent:
                for path in sorted(directory.glob(name)):
                    aside = directory.parent / f"{directory.name}.absent" / path.name
                    aside.parent.mkdir(parents=True, exist_ok=True)
                    path.rename(aside)
                    moved.append((aside, path))
                    e.products.pop(path.name, None)
                    e.removed.append(str(path))
            try:
                if point.tool == "xsim":
                    self.elaborate_xsim(e, resolved, made.generated)
                else:
                    self.elaborate_vivado(e, resolved, made.generated)
            finally:
                for aside, path in moved:
                    aside.rename(path)
        e.runs += [
            self.tools.runs[name].record() for name in e.invocations if name in self.tools.runs
        ]
        self.note(f"{e.id} {point.cell} at {point.part}: {e.outcome.text()}")
        return e

    def elaborate_xsim(
        self, e: Elaboration, resolved: Mapping[str, str], generated: Sequence[Path]
    ) -> None:
        point = e.point
        analysis = self.analysis(point.view, point.options, generated)
        e.invocations += [f"(analysis {analysis.name})"]
        if point.bench:
            bench = self.bench(point)
            if isinstance(bench, str):
                e.outcome = Outcome("incomplete", bench)
                return
            body, ports, declarations = bench
            outcome, text = analysis.elaborate(
                e.id, resolved, e.invocations, body, ports, declarations
            )
            e.runs += analysis.records()
            e.outcome, e.step = outcome, text
            return
        outcome, text = analysis.elaborate(e.id, resolved, e.invocations)
        e.runs += analysis.records()
        e.step = text
        if outcome.kind == "accepted":
            failure, inv = inventory_of(self.interface, point.view, text)
            if failure:
                outcome = Outcome(
                    "incomplete", failure, outcome.errors, outcome.events, release=outcome.release
                )
            else:
                e.inventory = inv
                e.readback["xsim"] = self.readback(inv, resolved, "xsim")
                differ = _not_equal(e.readback["xsim"])
                if differ:
                    outcome = Outcome(
                        "incomplete",
                        f"its effective values are not its binding's: {'; '.join(differ[:3])}",
                        outcome.errors,
                        outcome.events,
                        release=outcome.release,
                    )
        e.outcome = outcome

    def elaborate_vivado(
        self, e: Elaboration, resolved: Mapping[str, str], generated: Sequence[Path]
    ) -> None:
        point = e.point
        if self.own is None:
            e.outcome = Outcome("incomplete", getattr(self, "reference_failure", "no reference"))
            return
        sources = self.synthesis_sources(point.options, generated)
        files = {str(p) for p, _ in sources} | {os.path.realpath(p) for p, _ in sources}
        ok, printed, lines = vivado_design(
            self.tools,
            self.work / "vivado" / e.id,
            e.id,
            sources,
            self.interface.top,
            resolved,
            point.part,
            e.invocations,
            census=self.clockless,
        )
        e.lines, e.printed = lines, printed
        outcome = classify_vivado(ok, printed, lines, files)
        if outcome.kind in ("refused", "missing"):
            # a refusal beside a critical warning no fact accounts for decides nothing
            reasons = [
                line for line in self.unaccounted(lines, resolved) if line.startswith("CRITICAL")
            ]
            if reasons:
                outcome = Outcome(
                    "incomplete",
                    f"a critical warning no fact accounts for, beside the refusal: {reasons[0]}",
                    outcome.errors,
                    outcome.events,
                    release=outcome.release,
                )
        if outcome.kind == "accepted":
            name = f"{WRAPPER}_{e.id}"
            stated = [p.name for p in self.interface.params]
            properties, pins = vivado_rows(self.own + printed, [name], stated)[name]
            inv = Inventory("", "synthesis", "synthesis")
            inv.vivado_pins = pins
            for pname, (kind, value) in properties.items():
                c = inv.constants.setdefault(pname, Constant(pname))
                c.vivado, c.vivado_type = value, kind
            e.inventory = inv
            if self.clockless:
                e.census = census_of(printed)
            reasons = self.unaccounted(lines, resolved)
            e.readback["vivado"] = self.readback(inv, resolved, "vivado", point)
            differ = _not_equal(e.readback["vivado"])
            if reasons or differ:
                outcome = Outcome(
                    "incomplete",
                    "; ".join(
                        [f"a critical warning no fact accounts for: {reasons[0]}"]
                        if reasons
                        else []
                    )
                    + ("; " if reasons and differ else "")
                    + (
                        f"its effective values are not its binding's: {'; '.join(differ[:3])}"
                        if differ
                        else ""
                    ),
                    outcome.errors,
                    outcome.events,
                    release=outcome.release,
                )
        e.outcome = outcome

    def run_points(self, points: Iterable[Point]) -> None:
        """Elaborate points not yet elaborated, `jobs` at a time; a point with files
        absent after the others, one at a time, since it removes a file another point's
        directory shares."""
        todo = [p for p in dict.fromkeys(points) if p not in self.done]
        first = [p for p in todo if not p.absent]
        if self.jobs > 1 and len(first) > 1:
            with concurrent.futures.ThreadPoolExecutor(self.jobs) as pool:
                list(pool.map(self.elaborate, first))
        else:
            for p in first:
                self.elaborate(p)
        for p in todo:
            if p.absent:
                self.elaborate(p)

    # -- read-back: an accepted point's effective values against its binding

    def expected(self, p: "reader.Param", text: str) -> tuple[Any, bool]:
        """The value a binding's literal gives a parameter, as the readings type it, and
        whether it is a fill (every element that value)."""
        fill = _FILL.match(text.strip())
        value = reader.literal(fill.group(1) if fill else text)
        if p.type == "shortreal":
            value = _walk(value, lambda v: real_bits(float(v)))
        return value, fill is not None

    def readback(
        self, inv: Inventory, resolved: Mapping[str, str], tool: str, point: Point | None = None
    ) -> dict[str, str]:
        """Each parameter of the binding and what the tool read of it: `equal`, `differs:
        ...`, or `not read: ...` (no listing, no property, extents not known at the
        point); `not stated` for a name the interface does not state (a localparam's override).
        XSim's typed reading; Vivado's property at the point's own extents."""
        out = {}
        for name, text in resolved.items():
            p = self.interface.param(name)
            if p is None:
                out[name] = "not stated"
                continue
            c = inv.constants.get(name)
            try:
                want, fill = self.expected(p, text)
            except (ValueError, reader.Refusal):
                out[name] = f"differs: {text} is no literal"
                continue
            if tool == "xsim":
                if c is None or c.value is None:
                    out[name] = "not read: XSim reads no value"
                    continue
                got = c.value
                if p.type in ("bit", "logic") and not p.dims and isinstance(want, tuple):
                    width = math.prod(abs(a - b) + 1 for a, b in c.ranges[-1:]) or 1
                    want = _folded(want, width)
                if fill:
                    same = all(x == want for x in _elements(got))
                    out[name] = "equal" if same else f"differs: reads {got!r}, each {want!r} bound"
                else:
                    out[name] = (
                        "equal" if got == want else f"differs: reads {got!r}, {want!r} bound"
                    )
                continue
            if c is None or c.vivado is None:
                out[name] = "not read: the cell lists no such property"
                continue
            ranges = self.ranges_of(p, resolved, point)
            if ranges is None:
                out[name] = "not read: its extents at this point are not known"
                continue
            seen = Constant(name, vivado=c.vivado, vivado_type=c.vivado_type, ranges=ranges)
            seen.value = want
            got = vivado_elements(p, seen)
            if p.type in ("bit", "logic") and not p.dims and isinstance(want, tuple):
                width = math.prod(abs(a - b) + 1 for a, b in ranges[-1:]) or 1
                want = _folded(want, width)
            if not p.dims:
                mine = [want]
            elif fill:
                mine = [want] * math.prod(abs(a - b) + 1 for a, b in ranges[: len(p.dims)])
            else:
                mine = _elements(want)
            out[name] = "equal" if got == mine else f"differs: reads {c.vivado!r}, {text} bound"
        return out

    def ranges_of(
        self, p: "reader.Param", resolved: Mapping[str, str], point: Point | None
    ) -> tuple[tuple[int, int], ...] | None:
        """A parameter's ranges at a Vivado point: XSim's of the same binding where it
        elaborated one, else its extents where each is a number or a parameter the
        binding gives an integer; None where neither."""
        if point is not None:
            for q, e in list(self.done.items()):
                if q.tool == "xsim" and q.binding == point.binding and e.inventory is not None:
                    c = e.inventory.constants.get(p.name)
                    if c is not None and c.ranges:
                        return c.ranges
        out = []
        for b in p.dims + p.packed:
            if re.fullmatch(r"\d+", b):
                out.append((int(b) - 1, 0))
                continue
            text = resolved.get(b)
            try:
                value = reader.literal(text) if text is not None else None
            except reader.Refusal:
                value = None
            if not isinstance(value, int):
                return None
            out.append((value - 1, 0))
        if p.type in ("int unsigned", "int"):
            out.append((31, 0))
        return tuple(out)

    # -- Vivado's messages in a design

    def unaccounted(self, lines: Sequence[str], resolved: Mapping[str, str]) -> list[str]:
        """The lines of critical-warning or error severity in an accepted design that no
        fact accounts for: a width mismatch is one only inside the top, at a site a
        `mismatch` names; a file not opened only where an `-opens` parameter's value names
        it."""
        values = {}
        for name, text in resolved.items():
            try:
                values[name] = reader.literal(text) if not _FILL.match(text) else None
            except reader.Refusal:
                values[name] = None
        out = []
        for line in lines:
            hit = SEVERE.match(line)
            if not hit:
                continue
            if f"[{MISMATCH}]" in line:
                if self.mismatch_site(line) is None:
                    out.append(line.strip())
                continue
            opened = unopened_in(line)
            if opened and all(self.opener(file, values) for _, file in opened):
                continue
            out.append(line.strip())
        return out

    def opener(self, file: str | None, values: Mapping[str, Any]) -> list["reader.Param"]:
        """The -opens parameters whose values name a file."""
        return [
            p
            for p in self.interface.params
            if p.opens
            and isinstance(values.get(p.name), str)
            and values[p.name]
            and file is not None
            and (file == values[p.name] if p.opens == "file" else file.startswith(values[p.name]))
        ]

    def mismatch_site(self, line: str) -> int | None:
        """The index of the `mismatch` that names a width mismatch's module, port and
        site, None where none does or it is at the binding to the top."""
        hit = re.search(
            r"port connection '([^']+)' does not match port width \([^)]*\) of module '([^']+)'",
            line,
        )
        site = re.search(r"\[([^\[\]]+):(\d+)\]\s*$", line)
        port, module = (hit.group(1), hit.group(2)) if hit else ("?", "?")
        if module == self.interface.top:
            return None
        for i, m in enumerate(self.cases.mismatches):
            if (
                (m.module, m.port) == (module, port)
                and site
                and any(
                    (site.group(1) == f or site.group(1).endswith("/" + f))
                    and int(site.group(2)) == n
                    for f, n in m.sites
                )
            ):
                return i
        return None

    # -- the run

    def run(self) -> None:
        """Read the cases, compare the readings with the interface, plan each statement's
        witnesses, elaborate their points, and give each side its status."""
        accepted = self.cases.accepted
        if not accepted:
            self.plan_reset_edges()
            return
        domains = any(
            q.minimum is not None or q.maximum is not None or q.values or q.pow2 or q.synthesis
            for q in self.interface.params
        )
        if domains or any("synthesis" in c.views for c in accepted):
            self.read_reference()
        points = []
        for c in accepted:
            self.reading[c.name] = {}
            for view in c.views:
                p = self.point("xsim", view, c, c.texts)
                self.reading[c.name][("xsim", view)] = p
                points.append(p)
            if "synthesis" in c.views:
                p = self.point("vivado", "synthesis", c, c.texts)
                self.reading[c.name][("vivado", "synthesis")] = p
                points.append(p)
                self.parts.add(self.part(c))
        self.run_points(points)
        self.collect_readings()
        groups = {
            view: [c for c in accepted if c.name in self.inventories.get(view, {})]
            for view in self.cases.views
        }
        self.compare(groups)
        self.check_types()
        self.case_messages()
        self.plan()
        self.run_points(
            w.point
            for s in self.statements
            for side in s.sides
            for w in side.witnesses
            if w.point is not None
        )
        self.run_points(
            w.control
            for s in self.statements
            for side in s.sides
            for w in side.witnesses
            if w.control is not None
        )
        self.evaluate()

    def read_reference(self) -> None:
        """Vivado's RTL elaboration of the reference, a parameterless module whose
        cell's properties are the tool's own."""
        record: list[str] = []
        ok, own, lines = vivado_design(
            self.tools, self.work / "vivado" / "reference", "reference", [], "", None, PART, record
        )
        if not ok or ACCEPTED not in own:
            # no Vivado reading can be told from the tool's own properties: each is
            # incomplete, the reference's failure named, never a fault of the interface
            self.own = None
            self.reference_failure = (
                "Vivado's RTL elaboration of a parameterless module failed: "
                f"{first_lines(own + chr(10).join(lines))}"
            )
            s = Statement("reference", "Vivado's reference", None)
            s.side("elaborated", "incomplete", self.reference_failure)
            self.statements.append(s)
            return
        self.own = own

    @staticmethod
    def reading_status(e: Elaboration) -> tuple[str, str]:
        """An accepted case's reading by one tool, judged on its evidence record:
        witnessed where accepted with every part there; contradicted where the tool or
        the case's own generator refused it on a complete record; else incomplete,
        naming what the record lacks."""
        o = e.outcome
        if o is None:
            return "incomplete", f"{e.id} was not elaborated"
        if o.kind == "preparation refused":
            return "contradicted", f"{e.id}: its generator refused the case: {e.generator}"
        if o.kind in ("accepted", "refused"):
            gaps = e.gaps(o.kind == "accepted")
            if gaps:
                return "incomplete", f"{e.id} {o.text()}, but its evidence lacks: {gaps[0]}"
            if o.kind == "refused":
                return "contradicted", f"{e.id} refused it: {o.text()}"
            return "witnessed", f"{e.id} accepted it"
        return "incomplete", f"{e.id} did not complete it: {o.text()}"

    def collect_readings(self) -> None:
        """Each accepted case's readings: XSim's inventory per view, Vivado's cell
        joined to the synthesis view's, each only from an elaboration whose evidence
        record is complete; a reading refused is a fault of the case, one missing or
        incomplete is kept apart (`unread`), never compared."""
        self.attempted = 0
        for c in self.cases.accepted:
            for (tool, view), p in self.reading[c.name].items():
                e = self.done[p]
                e.consumers.append(f"case {c.name}: reading")
                self.attempted += 1
                status, reason = self.reading_status(e)
                if status == "contradicted":
                    self.faults.add(("case", c.name), f"{p.cell} at {p.part}: {reason}", c.line)
                if status != "witnessed":
                    self.unread.setdefault(c.name, []).append(f"{p.cell}: {reason}")
                    continue
                if tool == "xsim" and e.inventory is not None:
                    inv = e.inventory
                    inv.case = c.name
                    for name in inv.constants:
                        inv.constants[name].given = name in c.parameters
                    self.inventories.setdefault(view, {})[c.name] = inv
            vivado = self.reading[c.name].get(("vivado", "synthesis"))
            inv = self.inventories.get("synthesis", {}).get(c.name)
            if vivado is None or inv is None:
                continue
            e = self.done[vivado]
            if e.inventory is None or self.reading_status(e)[0] != "witnessed":
                continue
            inv.vivado_pins = e.inventory.vivado_pins
            for name, seen in e.inventory.constants.items():
                const = inv.constants.setdefault(name, Constant(name, given=name in c.parameters))
                const.vivado, const.vivado_type = seen.vivado, seen.vivado_type
        for view, invs in self.inventories.items():
            self.note(f"{len(invs)} cases read by XSim in {view}: {', '.join(invs)}")

    def read_count(self) -> int:
        """The readings read: each accepted case's in each tool and view whose evidence
        record is complete."""
        return sum(
            1
            for c in self.cases.accepted
            for p in self.reading.get(c.name, {}).values()
            if self.reading_status(self.done[p])[0] == "witnessed"
        )

    def case_point(self, case: "reader.Case", tool: str, view: str) -> Point | None:
        return self.reading.get(case.name, {}).get((tool, view))

    # -- comparison of the readings with the interface

    def compare(self, groups: Mapping[str, Sequence["reader.Case"]]) -> None:
        """Each case's readings against the interface: its pins, then each parameter."""
        params = self.interface.params
        declared = {p.name for p in params}
        for sel_name, invs in self.inventories.items():
            for case_name, inv in invs.items():
                case = self.cases.case(case_name)
                at = f"{sel_name} case {case_name}"
                self.compare_pins(inv, case, at)
                values = {
                    p.name: inv.constants[p.name].value
                    for p in params
                    if p.name in inv.constants
                    and isinstance(inv.constants[p.name].value, int)
                    and p.type in ("int unsigned", "int", "bit", "logic")
                    and not p.dims
                }
                for p in params:
                    self.compare_param(p, inv, case, at, values)
                for name in sorted(inv.constants):
                    if name not in declared and inv.constants[name].xsim is not None:
                        self.listed.setdefault(name, set()).add(sel_name)

    def compare_pins(self, inv: Inventory, case: "reader.Case", at: str) -> None:
        """The tools' pins against the pins the interface declares, both ways: each pin listed
        is declared, with its direction and the width its protocol fixes, and each pin
        declared is listed; a tie fits its pin, each -widths entry holds, and Vivado's
        pins equal XSim's."""
        declared = self.declared
        for name, pin in sorted(inv.pins.items()):
            e = declared.get(name)
            if e is None:
                self.faults.add(("pin", name), f"a pin of the top in {at} that no line declares")
                continue
            if pin.direction != e.direction:
                self.faults.add(
                    e.key,
                    f"{name} is an {pin.direction}put in {at}, not an {e.direction}put",
                    e.line,
                )
            if e.width is not None and pin.width != e.width:
                self.faults.add(
                    e.key, f"{name} is {pin.width} bits wide in {at}, not {e.width}", e.line
                )
            data = inv.pins.get(e.bytes_of) if e.bytes_of else None
            if data is not None and pin.width * 8 != data.width:
                self.faults.add(
                    e.key,
                    f"{name} is {pin.width} bits in {at}, not a bit per byte of {e.bytes_of}",
                    e.line,
                )
        for name, e in declared.items():
            if name not in inv.pins:
                self.faults.add(e.key, f"declares {name}, which the top lacks in {at}", e.line)
        for d in self.interface.declarations:
            if isinstance(d, reader.Pin) and d.tie is not None and d.name in inv.pins:
                bits = inv.pins[d.name].width
                if d.tie >= 2**bits:
                    self.faults.add(
                        (d.directive, d.name),
                        f"its tie {d.tie} does not fit its {bits} bits in {at}",
                        d.line,
                    )
        for pin, bits in case.widths.items():
            got = inv.pins.get(pin)
            if pin not in declared:
                self.faults.add(
                    ("case", case.name), f"-widths names {pin}, which no line declares", case.line
                )
            elif got is not None and got.width != bits:
                self.faults.add(
                    ("case", case.name),
                    f"{pin} is {got.width} bits wide in {inv.selection}, the case says {bits}",
                    case.line,
                )
        if inv.vivado_pins is not None:
            x = {p.name: (p.direction, p.width) for p in inv.pins.values()}
            v = {p.name: (p.direction, p.width) for p in inv.vivado_pins.values()}
            for name in sorted(set(x) | set(v)):
                if x.get(name) != v.get(name):
                    e = declared.get(name)
                    self.faults.add(
                        e.key if e else ("pin", name),
                        f"Vivado reads {name} {v.get(name)}, XSim {x.get(name)} (direction, bits) "
                        f"in {at}",
                        e.line if e else None,
                    )

    def compare_param(
        self,
        p: "reader.Param",
        inv: Inventory,
        case: "reader.Case",
        at: str,
        values: Mapping[str, int],
    ) -> None:
        """A parameter's readings in a case against its line: whether the tools list
        it, its extents as XSim reads them, Vivado's value beside XSim's, and the value
        the case gives. `values` holds the integer parameters' values its extents use."""
        c = inv.constants.get(p.name)
        if p.type == "string":
            if (
                inv.view == "synthesis"
                and inv.vivado_pins is not None
                and (c is None or c.vivado is None)
            ):
                self.fault_param(
                    p.name,
                    f"stated string, but Vivado's RTL elaboration lists no such parameter in {at}",
                )
            if c is not None and c.xsim is not None:
                self.fault_param(
                    p.name, f"stated string, but XSim lists it, which lists no string, in {at}"
                )
        elif c is None or c.xsim is None:
            self.fault_param(
                p.name, f"no parameter of the top: XSim lists none of that name in {at}"
            )
            return
        if c is None or c.value is None:
            self.fault_param(p.name, f"no value the tools read in {at}")
            return
        if c.xsim is not None:
            try:
                unpacked = tuple((0, self.bound(b, values, inv) - 1) for b in p.dims)
                if p.type in ("int unsigned", "int"):
                    packed = ((31, 0),)
                elif p.type in ("bit", "logic"):
                    packed = tuple((self.bound(b, values, inv) - 1, 0) for b in p.packed)
                elif p.type == "shortreal":
                    packed = ()
                else:
                    packed = None
            except KeyError as missing:
                self.fault_param(p.name, f"its extent {missing} has no value in {at}")
                return
            if c.ranges[: len(unpacked)] != unpacked or (
                packed is not None and c.ranges[len(unpacked) :] != packed
            ):
                self.fault_param(
                    p.name,
                    f"XSim reads ranges {list(c.ranges)} in {at}, the interface says {list(unpacked)} "
                    f"then {'the value' if packed is None else list(packed)}",
                )
        sized = None if c.vivado is None else re.match(r"(\d+)'b", c.vivado)
        fits = True
        if sized is not None and p.dims and p.type in ("bit", "logic"):
            count = math.prod(abs(a - b) + 1 for a, b in c.ranges[: len(p.dims)])
            width = math.prod(abs(a - b) + 1 for a, b in c.ranges[len(p.dims) :])
            fits = int(sized.group(1)) == count * width
            if not fits:
                self.fault_param(
                    p.name,
                    f"Vivado reads {sized.group(1)} bits in {at}, where XSim reads {count} "
                    f"elements of {width} bits",
                )
        if c.vivado is not None and fits:
            got = vivado_elements(p, c)
            mine = _elements(c.value)
            if got is None:
                self.fault_param(
                    p.name, f"Vivado reads {c.vivado!r} in {at}, no value of a {p.type}"
                )
            elif (
                not (p.type in ("bit", "logic") and any(isinstance(v, str) for v in mine))
                and got != mine
            ):
                self.fault_param(p.name, f"Vivado reads {c.vivado!r}, XSim {c.value!r} in {at}")
        if p.name not in case.parameters:
            return
        want = case.parameters[p.name]
        point = self.case_point(case, "xsim", inv.view)
        if point is not None and point in self.done and self.done[point].directory is not None:
            text = case.texts[p.name].replace("@gen@", str(self.done[point].directory))
            want = reader.literal(text)
        if p.type == "shortreal":
            want = _walk(want, real_bits)
        elif p.type in ("bit", "logic") and not p.dims and isinstance(want, tuple):
            want = _folded(want, self.bound(p.packed[-1], values, inv))
        if c.value != want:
            self.faults.add(
                ("case", case.name),
                f"{p.name} reads {c.value!r} in {inv.selection}, the case gives {want!r}",
                case.line,
            )

    @staticmethod
    def bound(b: str, values: Mapping[str, int], inv: Inventory) -> int:
        """An extent's value: a number, a parameter's value, or the expression as the
        simulation evaluated it."""
        if re.fullmatch(r"\d+", b):
            return int(b)
        if b in values:
            return values[b]
        return inv.evaluated[b]

    def check_types(self) -> None:
        """Each parameter's type is the one type its readings leave, read from the
        first case of a synthesis selection (Vivado's readings beside XSim's)."""
        chosen = sorted(self.inventories, key=lambda s: not s.startswith("synthesis"))
        if not chosen or not self.inventories[chosen[0]]:
            return
        sel = chosen[0]
        case = next(iter(self.inventories[sel]))
        inv = self.inventories[sel][case]
        values = {n: c.value for n, c in inv.constants.items() if isinstance(c.value, int)}
        for p in self.interface.params:
            c = inv.constants.get(p.name)
            listed = c is not None and c.xsim is not None
            first = split_value(c.xsim) if listed else ""
            if listed and p.type in ("bit", "logic") and p.dims and c.exact is not None:
                first = c.exact
            while isinstance(first, tuple):
                first = first[0] if first else ""
            r = {
                "typename": inv.typenames.get(p.name, ""),
                "signed": None if p.type == "string" else inv.signed.get(p.name),
                "listed": listed,
                "packed": tuple((c.ranges if c else ())[len(p.dims) :]),
                "text": first,
                "vivado": None if c is None else c.vivado,
                "vivado_type": None if c is None else c.vivado_type,
                "scalar": not p.dims,
            }
            try:
                width = tuple((self.bound(b, values, inv) - 1, 0) for b in p.packed)
            except KeyError:
                width = ()
            candidates = []
            for t in reader.TYPES:
                w = element_type(r["typename"])[1] if t in ("bit", "logic") else ()
                if typed(t, w, r):
                    candidates.append(t)
            ok = typed(p.type, width if p.type in ("bit", "logic") else (), r)
            self.note(
                f"type of {p.name} in {sel} case {case}: "
                f"$typename <{r['typename']}>, signed {r['signed']},"
                f" Vivado {r['vivado_type']}: {' or '.join(candidates) or 'no type'}"
            )
            if not ok or len(candidates) != 1:
                self.fault_param(
                    p.name,
                    f"stated {p.type}, but the tools' readings leave "
                    f"{' or '.join(candidates) or 'no type'} ($typename <{r['typename']}>, signed "
                    f"{r['signed']}, listed by XSim {listed}, Vivado {r['vivado_type']} "
                    f"{r['vivado']!r})",
                )

    def case_messages(self) -> None:
        """In each case's design: a width mismatch at the binding to the top fails, one
        inside it unless a `mismatch` names it; every unopened file is one an `-opens`
        parameter's value names there; every other message of critical-warning or error
        severity fails. Kept per case for the mismatch and file statements."""
        self.shown: dict[int, list[str]] = {}
        self.ignored: dict[str, list[str]] = {}
        self.unrefused: dict[str, list[str]] = {}
        for c in self.cases.accepted:
            p = self.case_point(c, "vivado", "synthesis")
            if p is None or p not in self.done:
                continue
            e = self.done[p]
            if e.outcome.kind not in ("accepted", "incomplete") or not e.lines:
                continue
            values: dict[str, Any] = {}
            for name, text in c.texts.items():
                values[name] = reader.literal(text.replace("@gen@", str(e.directory)))
            for line in e.lines:
                hit = SEVERE.match(line)
                if f"[{MISMATCH}]" in line:
                    i = self.mismatch_site(line)
                    if i is None:
                        self.faults.add(
                            ("case", c.name),
                            f"a width mismatch no mismatch states, or at its binding to the top: "
                            f"{line.strip()}",
                            c.line,
                        )
                    else:
                        self.shown.setdefault(i, []).append(c.name)
                    continue
                opened = unopened_in(line)
                for message, file in opened:
                    by = self.opener(file, values)
                    if not by:
                        self.faults.add(
                            ("file", file or "?"),
                            f"[{message}] in case {c.name}: no parameter stated -opens names it there",
                        )
                    # a file not opened shows the parameter ignores its absence, or does
                    # not refuse it, only in a design the tool accepted on a complete record
                    if e.outcome.kind != "accepted" or self.reading_status(e)[0] != "witnessed":
                        continue
                    for q in by:
                        target = self.unrefused if q.missing == "refused" else self.ignored
                        target.setdefault(q.name, []).append(f"{c.name} ({file})")
                if hit and not opened and e.outcome.kind == "accepted":
                    self.faults.add(
                        ("case", c.name),
                        f"a message of {hit.group(1).lower()} severity in synthesis: {line.strip()}",
                        c.line,
                    )

    # -- anchors, normalised bindings and moves

    def reading_of(self, case: "reader.Case") -> Inventory | None:
        """What XSim read of a case: in synthesis where it takes that view, else in
        simulation."""
        for view in ("synthesis", "simulation"):
            inv = self.inventories.get(view, {}).get(case.name)
            if inv is not None:
                return inv
        return None

    def explicit(self, case: "reader.Case") -> tuple[dict[str, str] | None, str]:
        """A case's binding with every stated parameter given: its own literal where it
        gives one, else the value XSim read; (None, why) where one could not be read."""
        inv = self.reading_of(case)
        if inv is None:
            return None, f"case {case.name} was not read"
        out = {}
        for p in self.interface.params:
            if p.name in case.texts:
                out[p.name] = case.texts[p.name]
                continue
            c = inv.constants.get(p.name)
            text = render_read(p, None if c is None else c.value)
            if text is None:
                return None, f"case {case.name}'s value of {p.name} could not be read"
            out[p.name] = text
        return out, ""

    def move(
        self, case: "reader.Case", changes: Mapping[str, str], omit: Iterable[str] = ()
    ) -> tuple[dict[str, str] | None, dict[str, str] | None, str]:
        """A statement's witness and control from a case: (the witness's binding, the
        control's, why the pair is joint or cannot be made). The control is the case's
        explicit binding, each array whose extents name a parameter the statement moves
        filled with its first element; the witness is the control with the changes made
        and the omitted left out. A vector a moved parameter sizes is bound as an unsized
        literal; where its value does not fit the new width, the pair is joint."""
        base, why = self.explicit(case)
        if base is None:
            return None, None, why
        inv = self.reading_of(case)
        omit = set(omit)
        moved = set(changes) | omit
        control = dict(base)
        for p in fills(self.interface, moved):
            c = inv.constants.get(p.name)
            e = first_element(p, None if c is None else c.value)
            if e is None:
                return None, None, f"the first element of {p.name} could not be read"
            control[p.name] = f"'{{default: {e}}}"
        witness = {**control, **changes}
        for name in omit:
            witness.pop(name, None)
        joint = ""
        for p in self.interface.params:
            if p.name in moved or not p.packed or not any(b in moved for b in p.packed):
                continue
            try:
                value = reader.literal(control[p.name])
            except reader.Refusal:
                continue
            if not isinstance(value, int):
                continue
            control[p.name] = witness[p.name] = str(value)
            width = 1
            for b in p.packed:
                text = b if re.fullmatch(r"\d+", b) else witness.get(b)
                try:
                    bits = reader.literal(text) if text is not None else None
                except reader.Refusal:
                    bits = None
                if not isinstance(bits, int):
                    width = None
                    break
                width *= bits
            if width is not None and value >= 2**width:
                joint = f"{p.name} {value} does not fit its {width} bits at the moved width"
        return witness, control, joint

    def cells(self, views: Collection[str]) -> list[tuple[str, str]]:
        """The tools and views a statement of these views requires: XSim in simulation
        (else in synthesis), and Vivado in synthesis where the views take it."""
        out = [("xsim", "simulation" if "simulation" in views else "synthesis")]
        if "synthesis" in views:
            out.append(("vivado", "synthesis"))
        return out

    def anchor(self, view: str, name: str | None = None, value: Any = None) -> "reader.Case | None":
        """The first accepted case that elaborates in the view and binds `name` to
        `value`, else the first accepted case that elaborates in it."""
        cases = [c for c in self.cases.accepted if view in c.views]
        if name is not None:
            for c in cases:
                base, _ = self.explicit(c)
                if base is not None and name in base:
                    try:
                        if reader.literal(base[name]) == value:
                            return c
                    except reader.Refusal:
                        pass
        return cases[0] if cases else None

    def witness(
        self,
        role: str,
        expect: str,
        case: "reader.Case | None",
        cell: tuple[str, str],
        changes: Mapping[str, str],
        omit: Iterable[str] = (),
        options: Sequence[str] | None = None,
        **more: Any,
    ) -> Witness:
        """A witness from a case in a cell: its point, its control and their delta."""
        if case is None:
            return Witness(
                role, expect, None, reason=f"no accepted case elaborates in {cell[1]}", **more
            )
        tool, view = cell
        wb, cb, joint = self.move(case, changes, omit)
        if wb is None:
            return Witness(role, expect, None, reason=joint, **more)
        point = self.point(tool, view, case, wb, options)
        control = self.point(tool, view, case, cb)
        delta = {
            k: [cb.get(k), wb.get(k)] for k in sorted(set(cb) | set(wb)) if cb.get(k) != wb.get(k)
        }
        if tuple(point.options) != tuple(control.options):
            delta["(options)"] = [" ".join(control.options), " ".join(point.options)]
        return Witness(role, expect, point, control, delta, joint, **more)

    # -- the plan: each statement's sides and their witnesses

    def plan(self) -> None:
        """Each statement of the two files, its sides and the elaborations each
        requires."""
        stated, cases = self.interface, self.cases
        for c in cases.accepted:
            self.statements.append(Statement("case", f"case {c.name}", c.line))
        for p in stated.params:
            self.statements.append(Statement("param", f"param {p.name}", p.line))
            self.plan_domain(p)
            self.plan_default(p)
            if p.opens:
                self.plan_opens(p)
        self.plan_constants()
        for tie in cases.ties:
            self.plan_tie(tie)
        for c in cases.all:
            if c.refused:
                self.plan_refused(c)
            elif c.lacks:
                self.plan_lacks(c)
        self.plan_declarations()
        for i, m in enumerate(cases.mismatches):
            s = Statement("mismatch", f"mismatch {m.module} {m.port}", m.line)
            shown = getattr(self, "shown", {}).get(i)
            if shown:
                s.side("shown", "witnessed", f"at its sites in case {', '.join(shown)}")
            else:
                s.side("shown", "contradicted", "no case's design shows it at its sites")
            self.statements.append(s)
        if stated.clockless:
            self.plan_clockless()
        for u in stated.unstated:
            self.plan_unstated(u)
        self.plan_reset_edges()

    #: the cells a domain statement requires, whatever cases the top has
    DOMAIN_CELLS = (("xsim", "simulation"), ("vivado", "synthesis"))

    def width_of(self, p: "reader.Param") -> int | None:
        """A vector parameter's width, from its stated numbers or the first case's
        reading (its packed ranges, as XSim measured them); None where neither."""
        if all(re.fullmatch(r"\d+", b) for b in p.packed):
            return math.prod(int(b) for b in p.packed) if p.packed else None
        for invs in self.inventories.values():
            for inv in invs.values():
                c = inv.constants.get(p.name)
                if c is not None and c.ranges[len(p.dims) :]:
                    return math.prod(abs(a - b) + 1 for a, b in c.ranges[len(p.dims) :])
        return None

    def plan_domain(self, p: "reader.Param") -> None:
        """A parameter's stated domain, each side in the cells a domain requires (XSim in
        simulation, Vivado in synthesis), whatever views the cases take: a missing cell
        leaves its side incomplete. A bound's endpoint is always tried; only an outsider
        its type cannot hold is left out, the record saying so. A side scoped to
        simulation is refused by XSim, Vivado's outcome there observed; one scoped to the
        generator is refused by the preparation."""
        s = Statement("domain", f"param {p.name}", p.line)
        width = self.width_of(p) if p.packed else None
        rng = type_range(p, width)
        integral = p.type in ("int unsigned", "int", "bit", "logic") and not p.dims

        def accepted_at(side: Side, value: Any, role: str) -> None:
            text = reader.render(value)
            for cell in self.DOMAIN_CELLS:
                if cell[0] == "vivado" and p.synthesis and value not in p.synthesis:
                    continue
                side.witnesses.append(
                    self.witness(
                        role, "accepted", self.anchor(cell[1], p.name, value), cell, {p.name: text}
                    )
                )

        def refused_at(
            side: Side, value: Any, beside: Any, role: str, scope: str | None = None
        ) -> None:
            for cell in self.DOMAIN_CELLS:
                expect, more = self.refusal(scope, cell[0])
                side.witnesses.append(
                    self.witness(
                        role,
                        expect,
                        self.anchor(cell[1], p.name, beside),
                        cell,
                        {p.name: reader.render(value)},
                        **more,
                    )
                )

        def scoped(name: str, scope: str | None) -> str:
            return f"{name} ({scope})" if scope else name

        if p.minimum is not None:
            side = s.side(scoped(f"-min {p.minimum}", p.min_scope))
            accepted_at(side, p.minimum, f"at {p.minimum}")
            if rng is not None and p.minimum - 1 < rng[0]:
                side.reason = f"nothing lies below {p.minimum} in its type"
            else:
                refused_at(
                    side, p.minimum - 1, p.minimum, f"below, at {p.minimum - 1}", p.min_scope
                )
        elif integral and not p.values:
            s.side("lower", "not claimed", "the file states no -min")
        if p.maximum is not None:
            side = s.side(scoped(f"-max {p.maximum}", p.max_scope))
            accepted_at(side, p.maximum, f"at {p.maximum}")
            if rng is not None and p.maximum + 1 > rng[1]:
                side.reason = f"nothing lies above {p.maximum} in its type"
            else:
                refused_at(
                    side, p.maximum + 1, p.maximum, f"above, at {p.maximum + 1}", p.max_scope
                )
        elif integral and not p.values:
            s.side("upper", "not claimed", "the file states no -max")
        if p.values:
            for v in p.values:
                accepted_at(s.side(f"member {reader.render(v)}"), v, f"at {reader.render(v)}")
            side = s.side("outside -values")
            found = outsiders(p, p.values, width)
            if not found:
                side.status, side.reason = (
                    "type limit",
                    "the set covers its type: no value lies outside it",
                )
            for x in found:
                beside = min(
                    p.values,
                    key=lambda m: (
                        abs(m - x)
                        if isinstance(m, (int, float)) and isinstance(x, (int, float))
                        else 0
                    ),
                )
                if isinstance(x, str):
                    beside = next((m for m in p.values if isinstance(m, str)), p.values[0])
                refused_at(side, x, beside, f"outside, at {reader.render(x)}")
        if p.pow2:
            greatest = max(
                [
                    v
                    for c in self.cases.accepted
                    for v in [c.parameters.get(p.name)]
                    if isinstance(v, int)
                ]
                or [1]
            )
            members = powers(p, greatest)
            for v in members:
                accepted_at(s.side(f"power of two {v}"), v, f"at {v}")
            side = s.side("no power of two")
            for v in members:
                x = v + 1
                if x & (x - 1) and (rng is None or x <= rng[1]):
                    refused_at(side, x, v, f"at {x}, above {v}")
            if not side.witnesses:
                side.status, side.reason = (
                    "incomplete",
                    "no value one above a power of two stated is no power of two: nothing to"
                    " refuse, so nothing witnesses the side",
                )
        if p.synthesis:
            self.plan_synthesis(p, s)
        if s.sides:
            self.statements.append(s)

    def plan_synthesis(self, p: "reader.Param", s: Statement) -> None:
        """-synthesis: at one tuple of a case that elaborates in both views, Vivado
        accepts every member, refuses each value excluded (a design's refusal, or the
        want of the closure's simulation-only units alone), and XSim in simulation
        accepts it."""
        side = s.side(f"-synthesis {{{' '.join(reader.render(v) for v in p.synthesis)}}}")
        both = [c for c in self.cases.accepted if {"synthesis", "simulation"} <= set(c.views)]
        if not both:
            side.status, side.reason = "incomplete", "no case elaborates in both views"
            return
        anchor = next(
            (c for c in both if c.parameters.get(p.name) == p.synthesis[0]),
            both[0],
        )
        excluded = [v for v in p.values if v not in p.synthesis]
        if not excluded:
            excluded = [
                x
                for x in outsiders(p, p.synthesis, self.width_of(p) if p.packed else None)
                if (p.minimum is None or not isinstance(x, int) or x >= p.minimum)
                and (p.maximum is None or not isinstance(x, int) or x <= p.maximum)
            ]
        for value in p.synthesis:
            member = reader.render(value)
            side.witnesses.append(
                self.witness(
                    f"at {member}", "accepted", anchor, ("vivado", "synthesis"), {p.name: member}
                )
            )
        for x in excluded:
            text = reader.render(x)
            side.witnesses.append(
                self.witness(
                    f"at {text}", "synthesis", anchor, ("vivado", "synthesis"), {p.name: text}
                )
            )
            side.witnesses.append(
                self.witness(
                    f"at {text}", "accepted", anchor, ("xsim", "simulation"), {p.name: text}
                )
            )

    def plan_default(self, p: "reader.Param") -> None:
        """A parameter's default or its absence, by XSim from the first accepted case in
        its first view: omitted without -default, refused for want of a value; with
        -default, accepted (shown by a case that leaves it out, where one does); given
        by no case, accepted bound by name at its value."""
        accepted = self.cases.accepted
        anchor = accepted[0]
        cell = ("xsim", anchor.views[0])
        s = Statement("default", f"param {p.name}", p.line)
        if not p.default:
            side = s.side("no default")
            side.witnesses.append(
                self.witness("omitted", "no value", anchor, cell, {}, omit={p.name}, name=p.name)
            )
        else:
            side = s.side("-default")
            leaving = next((c for c in accepted if p.name not in c.texts), None)
            if leaving is not None:
                point = self.case_point(leaving, "xsim", leaving.views[0])
                side.witnesses.append(
                    Witness(f"left out by case {leaving.name}", "default", point, name=p.name)
                )
            else:
                side.witnesses.append(
                    self.witness("omitted", "default", anchor, cell, {}, omit={p.name}, name=p.name)
                )
        if not any(p.name in c.texts for c in accepted):
            w = self.witness("bound by name at its value", "accepted", anchor, cell, {})
            s.side("given by no case").witnesses.append(w)
        self.statements.append(s)

    def plan_constants(self) -> None:
        """Every constant the tools list that the interface does not state is a localparam:
        overriding it at its listed value is refused as one, by XSim in each view."""
        for view in self.cases.views:
            anchor = next((c for c in self.cases.accepted if view in c.views), None)
            inv = self.inventories.get(view, {}).get(anchor.name) if anchor else None
            if inv is None:
                continue
            for name in sorted(n for n, views in self.listed.items() if view in views):
                c = inv.constants.get(name)
                text = c.xsim.strip() if c is not None and c.xsim else ""
                value = text if re.fullmatch(r"-?\d+", text) else "1"
                s = Statement("constant", f"constant {name}", None)
                s.side(f"a localparam in {view}").witnesses.append(
                    self.witness(
                        f"overridden at {value}",
                        "localparam",
                        anchor,
                        ("xsim", view),
                        {name: value},
                        name=name,
                    )
                )
                self.statements.append(s)

    def plan_opens(self, p: "reader.Param") -> None:
        """A parameter that names files: a missing one refused, from the first synthesis
        case whose -generate writes the file it names, elaborated with and without only
        that file; or a missing one ignored, which a case's design shows."""
        s = Statement("opens", f"param {p.name}", p.line)
        if p.missing == "ignored":
            shown = getattr(self, "ignored", {}).get(p.name)
            side = s.side("-missing ignored")
            if shown:
                side.status, side.reason = "witnessed", f"elaborated without {shown[0]}"
                case = self.cases.case(shown[0].split(" ", 1)[0])
                side.witnesses += self.read_back([self.case_point(case, "vivado", "synthesis")])
            else:
                side.status, side.reason = (
                    "incomplete",
                    "no synthesis case names a file that is not there and shows the tool's message",
                )
            self.statements.append(s)
            return
        side = s.side("-missing refused")
        unrefused = getattr(self, "unrefused", {}).get(p.name)
        if unrefused:
            side.status, side.reason = "contradicted", f"case {unrefused[0]} elaborates without it"
            self.statements.append(s)
            return
        named = next(
            (
                c
                for c in self.cases.accepted
                if "synthesis" in c.views
                and c.generate
                and c.texts.get(p.name, "").startswith('"@gen@/')
            ),
            None,
        )
        if named is None:
            side.status = "incomplete"
            side.reason = "no synthesis case names a file its -generate writes, so no pair shows it"
            self.statements.append(s)
            return
        present = self.case_point(named, "vivado", "synthesis")
        file = reader.literal(named.texts[p.name])[len("@gen@/") :]
        pattern = file if p.opens == "file" else f"{file}*"
        absent = replace(present, absent=(pattern,))
        side.witnesses.append(Witness(f"case {named.name} with {file}", "accepted", present))
        side.witnesses.append(
            Witness(
                f"case {named.name} without {file}",
                "unopened",
                absent,
                present,
                name=p.name,
                file=file,
            )
        )
        self.statements.append(s)

    @staticmethod
    def refusal(scope: str | None, tool: str) -> tuple[str, dict[str, str]]:
        """What a refused side requires of a tool, by its scope: refused, its Vivado
        outcome observed where XSim alone refuses (`simulation`), refused by the
        preparation where the generator does (`generator`)."""
        if scope == "simulation" and tool == "vivado":
            return "observe", {}
        return "refused", {"scope": scope} if scope == "generator" else {}

    def plan_tie(self, tie: "reader.Tie") -> None:
        """A tie from its anchor, in each view it elaborates: together accepted, alone
        refused, and with two partners or more each single omission refused; refused
        where the tie's scope says, together in every cell."""
        anchor = self.cases.case(tie.anchor) if tie.anchor else self.cases.accepted[0]
        texts = tie.texts
        scope = getattr(tie, "scope", None)
        value = texts[tie.name] if scope is None else f"{texts[tie.name]} {scope}"
        subject = f"tie {tie.name} {{{value}}}"
        s = Statement("tie", subject, tie.line)
        suffix = f" ({scope})" if scope else ""
        sides = [s.side("together"), s.side(f"alone{suffix}")]
        partners = [n for n, _ in tie.partners]
        if len(partners) > 1:
            sides.append(s.side(f"single omissions{suffix}"))
        self.statements.append(s)
        base, why = self.explicit(anchor)
        same = []
        if base is not None:
            for name, text in texts.items():
                try:
                    if reader.literal(base[name]) == reader.literal(text):
                        same.append(name)
                except reader.Refusal:
                    pass
        if base is None or same:
            reason = (
                why
                or f"case {anchor.name} binds {' '.join(same)} at the tie's values: it moves nothing"
            )
            for side in sides:
                side.status, side.reason = "incomplete", reason
            return
        for cell in self.cells(anchor.views):
            expect, more = self.refusal(scope, cell[0])
            sides[0].witnesses.append(self.witness("together", "accepted", anchor, cell, texts))
            sides[1].witnesses.append(
                self.witness("alone", expect, anchor, cell, {tie.name: texts[tie.name]}, **more)
            )
            if len(partners) > 1:
                for q in partners:
                    moved = {n: t for n, t in texts.items() if n != q}
                    sides[2].witnesses.append(
                        self.witness(f"without {q}", expect, anchor, cell, moved, **more)
                    )

    def plan_refused(self, case: "reader.Case") -> None:
        """A refusal-only case: its parent normalised accepted, the one parameter it
        moves refused, by each of its tools in each of its views, or where its scope
        says; with -mentions, each refusal's error message mentions the parameter."""
        parent = self.cases.case(case.parent)
        name = next(k for k in case.texts if case.texts[k] != parent.texts.get(k))
        scope = getattr(case, "scope", None)
        s = Statement("refused", f"case {case.name}", case.line)
        suffix = f" ({scope})" if scope else ""
        refusal = s.side(f"{name} {{{case.texts[name]}}} refused{suffix}")
        diagnostic = s.side(f"mentions {case.mentions}") if case.mentions else None
        for view, tool in case.elaborations:
            expect, more = self.refusal(scope, tool)
            w = self.witness(
                "refused", expect, parent, (tool, view), {name: case.texts[name]}, **more
            )
            refusal.witnesses.append(w)
            if diagnostic is not None and expect == "refused":
                diagnostic.witnesses.append(
                    replace(w, role="its message", expect="mentions", name=case.mentions)
                )
        self.statements.append(s)

    def plan_lacks(self, case: "reader.Case") -> None:
        """A withheld option: at the parent's normalised binding and products, the parent
        accepted with the option, the case without it missing exactly the units named,
        nothing else failing; each unit one an option declares."""
        parent = self.cases.case(case.parent)
        s = Statement("lacks", f"case {case.name}", case.line)
        side = s.side(f"lacks {' '.join(case.lacks)}")
        self.statements.append(s)
        wrong = self.lacking_units(case)
        if wrong:
            side.status, side.reason = "contradicted", wrong
            return
        units = frozenset(u.lower() for u in case.lacks)
        for view, tool in case.elaborations:
            side.witnesses.append(
                self.witness(
                    "withheld",
                    "missing",
                    parent,
                    (tool, view),
                    {},
                    options=case.options,
                    units=units,
                )
            )

    def lacking_units(self, case: "reader.Case") -> str:
        """Why a unit a case lacks cannot be one its option withholds: one its selection
        declares, or one no source of the closure declares."""
        for view in case.views:
            mine = {
                u
                for s in reader.sources(self.module, view, case.options)
                if s.kind != "xdc"
                for u in declared_units(s.path)
            }
            every = {
                u
                for s in reader.sources(self.module, view)
                if s.kind != "xdc"
                for u in declared_units(s.path)
            }
            for unit in case.lacks:
                if unit.lower() in mine:
                    return f"lacks {unit}, which a source its selection takes declares in {view}"
                if unit.lower() not in every:
                    return f"lacks {unit}, which no source of the closure declares in {view}"
        return ""

    def plan_declarations(self) -> None:
        """Each line declaring pins: its pins' shape, from the readings; the wiring it
        states, which the tools do not check; and a reset's active level, attested by a
        bench where an output shows it."""
        first = next((c for c in self.cases.accepted if "simulation" in c.views), None)
        self.bench_case: dict[str, reader.Case] = {}
        for d in self.interface.declarations:
            s = Statement("pins", f"{d.directive} {d.named}", d.line)
            s.side("pin shape")
            if isinstance(d, reader.Stream):
                s.side(
                    "wiring",
                    "unverified",
                    "which pins form the stream and which signal each carries; an unused "
                    "receiver's tvalid, tdata, tlast and tkeep tied to 0, a transmitter's "
                    "tready to 1",
                )
            elif isinstance(d, (reader.AxiLite, reader.AxiMM)):
                s.side("wiring", "unverified", "which pins form the bus")
            elif isinstance(d, reader.Pin) and d.tie is not None:
                s.side("tie", "unverified", f"an unused input tied to {d.tie}")
            if getattr(d, "clock", None) is not None and not isinstance(d, reader.Clock):
                s.side(
                    "clock",
                    "unverified",
                    f"synchronous to {d.clock}: stated, not verified by the tools",
                )
            if isinstance(d, reader.Reset):
                side = s.side(f"-active {d.active}")
                read = (
                    first is not None
                    and first.name in self.inventories.get("simulation", {})
                    and self.inventories["simulation"][first.name].pins
                )
                if first is None:
                    side.status, side.reason = (
                        "unverified",
                        "no case elaborates in simulation for a bench",
                    )
                elif not read:
                    side.status, side.reason = (
                        "incomplete",
                        f"case {first.name} was not read in simulation: no bench without its"
                        " reading",
                    )
                else:
                    self.bench_case[d.pin] = first
                    point = self.point("xsim", "simulation", first, first.texts, bench=d.pin)
                    side.witnesses.append(Witness("bench", "reset", point, name=d.pin))
            self.statements.append(s)

    def plan_clockless(self) -> None:
        """A top declared clockless: the census of each synthesis case's design holds no
        state element and no combinational loop."""
        s = Statement("clockless", "no clock line", None)
        cases = [c for c in self.cases.accepted if "synthesis" in c.views]
        if not cases:
            s.side("census", "incomplete", "no synthesis case: the census has no design")
        for c in cases:
            point = self.case_point(c, "vivado", "synthesis")
            s.side(f"census of case {c.name}").witnesses.append(Witness("census", "census", point))
        self.statements.append(s)

    def generators(self) -> list[Path]:
        """The scripts the cases' -generate commands run from the top's directory."""
        src = self.cases.path.parent
        return sorted(
            {
                (src / w[len("@src@/") :]).resolve()
                for c in self.cases.all
                for w in c.generate
                if w.startswith("@src@/")
            }
        )

    def plan_unstated(self, u: "reader.Unstated") -> None:
        """A guard the interface lists as one the format cannot state: each site a line of a
        source of the closure (an RTL guard) or of a script a case's -generate runs (a
        generator constraint, which refuses before any tool runs)."""
        s = Statement("unstated", f"unstated {u.kind} {' '.join(u.names)}", u.line)
        files = [s_.path for s_ in reader.sources(self.module)]
        scripts = self.generators()
        wrong, kinds = [], []
        for file, line in u.sites:
            found = [f for f in files if str(f) == file or str(f).endswith("/" + file)]
            script = [f for f in scripts if str(f) == file or str(f).endswith("/" + file)]
            if not found and not script:
                wrong.append(f"{file} is no source of the closure and no case's generator")
                continue
            path = (found or script)[0]
            if line > len(path.read_text(errors="replace").splitlines()):
                wrong.append(f"{file} has no line {line}")
            kinds.append(
                f"an RTL guard at {file}:{line}"
                if found
                else f"a generator constraint at {file}:{line}"
            )
        if wrong:
            s.side("listed", "contradicted", "; ".join(wrong))
        else:
            s.side("listed", "unstated", f"{u.text}: {', '.join(kinds)}")
        self.statements.append(s)

    def plan_reset_edges(self) -> None:
        """How long the top must be held in reset, as the interface states it: no tool runs. A
        rule answers at each accepted case; one it refuses contradicts it. A packaged
        IP's reset interface is read from its component file, which must have one."""
        stated = self.interface.reset_edges
        if stated is None:
            return
        s = Statement("reset_edges", "reset_edges", stated.line)
        self.statements.append(s)

        def text(edges: int, known: str) -> str:
            return f"{edges} edge{'' if edges == 1 else 's'}, {known}"

        if stated.rule is None:
            s.side("stated", "unverified", f"{text(stated.edges, stated.known)}: {stated.why}")
        for c in self.cases.accepted if stated.rule is not None else ():
            try:
                answer = reader.reset_edges(self.module, c.parameters)
            except reader.Refusal as error:
                s.side(f"at case {c.name}", "contradicted", str(error))
            else:
                s.side(
                    f"at case {c.name}",
                    "unverified",
                    f"{text(answer.edges, answer.known)}: {answer.why}",
                )
        if self.cases.all:
            return
        directory, vlnv = reader.component(self.module)
        resets = component_resets(directory / "component.xml")
        s.side(
            "reset interface",
            "unverified" if resets else "contradicted",
            f"{vlnv}: "
            + (
                ", ".join(f"{pin} active {level}" for pin, level in resets)
                or "its component file has no reset interface"
            ),
        )

    # -- the reset's bench

    def bench(self, point: Point) -> "tuple[list[str], dict[str, str], list[str]] | str":
        """The bench attesting a reset's active level, in the wrapper of a case's
        binding, built from that case's reading in simulation (else why not, a string):
        every pin a signal; the clocks running (one whose name ends in `2x` at twice the
        rate, in phase); the reset asserted at its stated level for four cycles and
        released; every receiver valid with zero data and every transmitter not ready,
        until a transmitter's valid rises, for 64 cycles at most; then the reset
        asserted across two edges and held for 16 with traffic, every transmitter's
        valid to be clear, and released, a valid to rise again within 64. Where none
        rose, the reset is held inactive four cycles, then asserted with traffic for 64:
        a valid rising then moved while it was asserted. Only the transmitters' valid
        is observed, the one output whose reset effect the interface states: a side-band
        output may rightly be high in reset. It prints `ABC_RESET` and what it saw."""
        declared = self.interface.declarations
        case = self.bench_case[point.bench]
        inv = self.inventories.get("simulation", {}).get(case.name)
        reset = next(d for d in declared if isinstance(d, reader.Reset) and d.pin == point.bench)
        if inv is None or not inv.pins:
            return f"case {case.name} was not read in simulation: no bench without its reading"
        active, inactive = ("1'b1", "1'b0") if reset.active == "high" else ("1'b0", "1'b1")
        declarations, ports = [], {}
        for name, pin in inv.pins.items():
            ranges = "".join(f"[{a}:{b}]" for a, b in pin.ranges)
            declarations.append(f"\tlogic {ranges} s_{name};".replace("logic  ", "logic "))
            ports[name] = f"s_{name}"
        clocks = [d.pin for d in declared if isinstance(d, reader.Clock)]
        init, valid, observed = [], [], []
        for d in declared:
            if isinstance(d, reader.Clock):
                continue
            if isinstance(d, reader.Reset):
                level = active if d.pin == reset.pin else ("1'b1" if d.active == "low" else "1'b0")
                init.append(f"s_{d.pin} = {level};")
            elif isinstance(d, reader.Stream):
                sig = d.signals
                if d.role == "receiver":
                    init += [f"s_{sig[k]} = '0;" for k in sig if k != "tready"]
                    valid.append(f"s_{sig['tvalid']} = 1'b1;")
                else:
                    init.append(f"s_{sig['tready']} = 1'b0;")
                    observed.append(f"s_{sig['tvalid']}")
            elif isinstance(d, reader.Pin) and d.direction == "in":
                init.append(f"s_{d.name} = {d.tie if d.tie is not None else 0};")
        for name, e in self.declared.items():
            if e.direction == "in" and e.key[0] in ("axilite", "aximm"):
                init.append(f"s_{name} = '0;")
        moved = " || ".join(f"(!$isunknown({s}) && {s} != 0)" for s in observed) or "1'b0"
        clear = " && ".join(f"({s} === '0)" for s in observed) or "1'b1"
        clock = f"s_{reset.clock or reader.CLOCK}"
        r = f"s_{reset.pin}"
        body = []
        for c in clocks:
            half = "2.5" if c.endswith("2x") else "5"
            start = "1'b1" if c.endswith("2x") else "1'b0"
            body.append(f"\tinitial s_{c} = {start};")
            body.append(f"\talways #{half} s_{c} = ~s_{c};")
        body += [
            f"\tfunction automatic bit moved_now(); return {moved}; endfunction",
            f"\tfunction automatic bit clear_now(); return {clear}; endfunction",
            "\tbit moved, cleared, held, resumed;",
            "\tinitial begin",
            *[f"\t\t{x}" for x in init],
            f"\t\t{r} = {active};",
            f"\t\trepeat (4) @(posedge {clock});",
            f"\t\t#1 {r} = {inactive};",
            *[f"\t\t{x}" for x in valid],
            "\t\tmoved = 0;",
            f"\t\tfor (int i = 0; i < 64 && !moved; i++) begin @(posedge {clock}); #1 moved = moved_now(); end",
            "\t\tif (moved) begin",
            f"\t\t\t{r} = {active};",
            f"\t\t\trepeat (2) @(posedge {clock});",
            "\t\t\t#1 cleared = clear_now();",
            "\t\t\theld = cleared;",
            f"\t\t\tfor (int i = 0; i < 16; i++) begin @(posedge {clock}); #1 if (!clear_now()) held = 0; end",
            f"\t\t\t{r} = {inactive};",
            "\t\t\tresumed = 0;",
            f"\t\t\tfor (int i = 0; i < 64 && !resumed; i++) begin @(posedge {clock}); #1 resumed = moved_now(); end",
            '\t\t\t$display("ABC_RESET\\tmoved\\t%0d\\t%0d\\t%0d", cleared, held, resumed);',
            "\t\tend else begin",
            f"\t\t\t{r} = {inactive};",
            f"\t\t\trepeat (4) @(posedge {clock});",
            f"\t\t\t#1 {r} = {active};",
            f"\t\t\tfor (int i = 0; i < 64 && !moved; i++) begin @(posedge {clock}); #1 moved = moved_now(); end",
            '\t\t\t$display("ABC_RESET\\tstill\\t%0d", moved);',
            "\t\tend",
            f'\t\t$display("{STEP}");',
            "\t\t$finish;",
            "\tend",
        ]
        if not observed:
            body = [
                f'\tinitial begin $display("ABC_RESET\\tnothing"); $display("{STEP}"); $finish; end'
            ]
        return body, ports, declarations

    # -- the evaluation: each witness's verdict, each side's status

    def judge(self, w: Witness) -> tuple[str, str]:
        """A witness's verdict from its point's evidence record and, where it rests on
        it, its control's: `bears` where the outcome bears the side out, `contradicts`
        on a clean counterexample (its control accepted), `observed` for an outcome
        recorded and not required, else `incomplete`, each with its reason. A verdict
        is drawn only where every part of the evidence record it rests on is there
        (`Elaboration.gaps`); the parts missing are kept on the witness."""
        verdict, reason = self._judge(w)
        if verdict == "incomplete" and not w.missing:
            w.missing = [reason]
        return verdict, reason

    def _judge(self, w: Witness) -> tuple[str, str]:
        if w.point is None:
            return "incomplete", w.reason or "no point"
        e = self.done[w.point]
        o = e.outcome
        cite = f"{e.id} ({w.point.cell})"
        if w.joint:
            return "incomplete", f"{cite}: the pair differs in more than the statement: {w.joint}"
        x = w.expect
        if x == "observe":
            return "observed", f"{cite} {o.text()}: observed, not required by the side's scope"
        control = None if w.control is None or w.control == w.point else self.done[w.control]
        control_gaps: list[str] = []
        if control is not None:
            if control.outcome.kind != "accepted":
                control_gaps.append(
                    f"its control {control.id} is not accepted: {control.outcome.text()}"
                )
            else:
                control_gaps += [f"its control {g}" for g in control.gaps(True)]
        clean = control is not None and not control_gaps
        unclean = "; ".join(control_gaps) if control is not None else "it is its own control"
        if o.kind == "preparation refused":
            if w.scope == "generator" and x == "refused":
                if clean:
                    return "bears", (
                        f"{cite} refused by its generator, generator-enforced (no claim about"
                        f" the RTL): {e.generator}"
                    )
                w.missing = control_gaps or ["it is its own control"]
                return "incomplete", f"{cite} refused by its generator, but {unclean}"
            w.missing = e.gaps(False)
            return "incomplete", f"{cite}: {w.missing[0]}: {e.generator}"
        if o.kind in ("accepted", "refused", "missing"):
            # the evidence a verdict on this outcome rests on
            gaps = e.gaps(o.kind == "accepted" and x not in ("reset",))
            if gaps:
                w.missing = gaps
                return "incomplete", f"{cite} {o.text()}, but its evidence lacks: {gaps[0]}"
        if w.scope == "generator" and x == "refused":
            if o.kind == "accepted" and clean:
                return "contradicts", f"{cite} prepared by its generator and accepted"
            if o.kind in ("refused", "missing"):
                return "incomplete", (
                    f"{cite} prepared by its generator and refused by the tool: the RTL refuses"
                    f" it, not the generator: {o.reason or o.text()}"
                )
            return "incomplete", f"{cite} {o.text()}" + ("" if clean else f"; {unclean}")
        lines = "\n".join(line for _, line in o.errors)
        if x in ("accepted", "default") and o.kind == "accepted":
            if control is not None and not clean:
                w.missing = control_gaps
                return "incomplete", (
                    f"{cite} accepted, but {unclean}: the normalised control decides nothing"
                )
            return "bears", f"{cite} accepted"
        if x == "accepted":
            if o.kind == "refused" and clean:
                return (
                    "contradicts",
                    f"{cite} refused, its control {control.id} accepted: {o.reason}",
                )
            if o.kind == "refused":
                return "incomplete", f"{cite} refused, but {unclean}: {o.reason}"
            return "incomplete", f"{cite} {o.text()}"
        if x == "default":
            if o.kind == "refused" and clean and self.no_value(o, w.name):
                return "contradicts", f"{cite} refused for want of a value of {w.name}: {o.reason}"
            return "incomplete", f"{cite} {o.text()}" + ("" if clean else f"; {unclean}")
        if x in ("refused", "synthesis", "mentions"):
            if o.kind == "accepted":
                if clean:
                    return "contradicts", f"{cite} accepted, as its control {control.id}"
                return "incomplete", f"{cite} accepted, but {unclean}"
            if o.kind == "missing" and x == "synthesis":
                only = self.simulation_only()
                if o.units and o.units <= only and clean:
                    return (
                        "bears",
                        f"{cite} lacks only simulation-only units {' '.join(sorted(o.units))}",
                    )
                return "incomplete", f"{cite} {o.text()}, not all simulation-only"
            if o.kind != "refused":
                return "incomplete", f"{cite} {o.text()}"
            if not clean:
                return "incomplete", f"{cite} refused, but {unclean}"
            if x == "mentions":
                status, reason = mention(o, w.name)
                return {"witnessed": "bears", "contradicted": "contradicts"}.get(
                    status, "incomplete"
                ), (f"{cite}: {reason}")
            return "bears", f"{cite} refused at {_binding_text(w)}: {o.reason}"
        if x == "missing":
            if o.kind == "missing" and o.units == w.units and clean:
                return (
                    "bears",
                    f"{cite} lacks {' '.join(sorted(o.units))}, its control {control.id} accepted",
                )
            if o.kind in ("accepted", "refused") and clean:
                return "contradicts", f"{cite} {o.text()}, its control {control.id} accepted"
            if o.kind == "missing" and clean and o.units - w.units:
                # a unit reported missing that the case does not name: it lacks another
                return (
                    "contradicts",
                    (
                        f"{cite} lacks {' '.join(sorted(o.units))}, which names"
                        f" {' '.join(sorted(o.units - w.units))} the case does not"
                    ),
                )
            if o.kind == "missing" and clean:
                # fewer units than named: a unit not reported may not have been reached
                return (
                    "incomplete",
                    f"{cite} lacks {' '.join(sorted(o.units))}, not every unit named",
                )
            return "incomplete", f"{cite} {o.text()}" + ("" if clean else f"; {unclean}")
        if x == "no value":
            if o.kind == "refused" and self.no_value(o, w.name):
                if not clean:
                    return "incomplete", f"{cite} refused for want of a value, but {unclean}"
                return "bears", f"{cite} refused for want of a value of {w.name}"
            if o.kind == "accepted":
                if clean:
                    return "contradicts", f"{cite} accepted without it"
                return "incomplete", f"{cite} accepted without it, but {unclean}"
            return "incomplete", f"{cite} {o.text()}"
        if x == "localparam":
            named = re.search(
                rf"\[{re.escape(LOCALPARAM)}\] localparam '{re.escape(w.name)}'", lines
            )
            if o.kind == "refused" and named:
                return "bears", f"{cite} refused as a localparam"
            if o.kind == "accepted":
                return "contradicts", f"{cite} accepted: a parameter the interface does not state"
            return "incomplete", f"{cite} {o.text()}"
        if x == "unopened":
            removed = set(e.removed) | {os.path.realpath(r) for r in e.removed}
            naming = [
                line
                for line in e.lines
                if any(
                    m in ("Synth 8-3302", "Synth 8-4445")
                    and f
                    and (f in removed or os.path.realpath(f) in removed)
                    for m, f in unopened_in(line)
                )
            ]
            if not e.removed:
                return "incomplete", f"{cite}: no file was removed at the point"
            if o.kind == "accepted" and clean:
                return "contradicts", f"{cite} accepted without {w.file}"
            if o.kind == "refused" and naming and clean:
                return "bears", f"{cite} refused: {naming[0].strip()}"
            if o.kind == "refused" and naming:
                return "incomplete", f"{cite} refused, naming a removed file, but {unclean}"
            if o.kind == "refused":
                return "incomplete", (
                    f"{cite} refused, but no message names a file removed there"
                    f" ({', '.join(Path(r).name for r in e.removed)}): {o.reason}"
                )
            return "incomplete", f"{cite} {o.text()}"
        if x == "census":
            if o.kind != "accepted" or e.census is None or not e.census.done:
                return "incomplete", f"{cite}: the census did not complete: {o.text()}"
            c = e.census
            if c.state or c.loops:
                what = (c.state[:3] and f"state elements {', '.join(c.state[:3])}") or (
                    f"a combinational loop through {', '.join(c.loops[:3])}"
                )
                return "contradicts", f"{cite}: {what}"
            if c.blackboxes is None or c.blackboxes or c.unclassified:
                what = (
                    f"{c.blackboxes} black boxes"
                    if c.blackboxes
                    else f"unclassified {', '.join(c.unclassified[:3])}"
                )
                return "incomplete", f"{cite}: unknown, not a wire: {what}"
            return "bears", (
                f"{cite}: {len(c.combinational)} combinational leaf cells, no state element, no black box,"
                " no loop"
            )
        if x == "reset":
            if o.kind != "accepted":
                return "incomplete", f"{cite} {o.text()}"
            row = next(
                (line.split("\t") for line in e.step.splitlines() if line.startswith("ABC_RESET")),
                None,
            )
            if row is None:
                return "incomplete", f"{cite}: the bench printed nothing"
            if row[1] == "nothing":
                return "unverified", (
                    f"{cite}: no transmitter's valid to observe: the level rests on the source"
                )
            if row[1] == "still":
                if row[2].strip() == "1":
                    return "contradicts", (
                        f"{cite}: valid stayed low with the reset at its stated inactive level and"
                        " rose with it at its stated active level"
                    )
                return "unverified", (
                    f"{cite}: no transmitter's valid rose at either level: the level rests on the"
                    " source"
                )
            cleared, held, resumed = (row[k].strip() == "1" for k in (2, 3, 4))
            if not (cleared and held):
                return (
                    "contradicts",
                    f"{cite}: a transmitter's valid stayed high with the reset at its stated"
                    " active level",
                )
            if not resumed:
                return (
                    "incomplete",
                    f"{cite}: cleared at the stated level, but did not resume within 64 cycles",
                )
            return "bears", f"{cite}: cleared at the stated level, resumed after it"
        return "incomplete", f"{cite}: no rule for {x}"

    @staticmethod
    def no_value(o: Outcome, name: str) -> bool:
        """Whether a refusal is XSim's of a parameter with no value, `name` the very
        parameter its message quotes, every other primary error the same message."""
        quoted = [
            hit.group(1)
            for i, line in o.errors
            if i == NO_VALUE
            for hit in [re.search(r"parameter '([^']+)'", line)]
            if hit
        ]
        others = [line for i, line in o.errors if i not in (NO_VALUE, *CONSEQUENTIAL)]
        return name in quoted and not others

    def simulation_only(self) -> set[str]:
        """The units the simulation-only sources of the top's closure declare, every
        option taken, lower case: those synthesis lacks, as a build's does."""
        return {
            unit
            for s in reader.sources(self.module, "simulation")
            if s.simulation_only and s.kind != "xdc"
            for unit in declared_units(s.path)
        }

    def readings(self) -> list[Point]:
        """Every reading's point: each case's in each view and tool that read it."""
        return [p for c in self.cases.all for p in self.reading.get(c.name, {}).values()]

    def read_back(self, points: Iterable[Point]) -> list[Witness]:
        """The readings a side stands on, as its witnesses: each point read back."""
        out = []
        for p in points:
            e = self.done.get(p)
            if e is not None and e.outcome is not None:
                out.append(Witness("read back", "accepted", p, verdict=e.outcome.kind, reason=e.id))
        return out

    #: what a witnessed refused side says of the check that refused it (section 4.4)
    UNATTRIBUTED = "the refusal is not attributed to a check"

    def side_status(self, side: Side) -> None:
        """A side's status from its witnesses' verdicts: contradicted where one
        contradicts it, incomplete where one decides nothing, unverified where one
        rests on the source, witnessed where one bears it out and none of these; a side
        with no witness, or none but observed outcomes, incomplete. A status the plan
        set stands; a reason it set is kept beside the verdicts'."""
        if side.status:
            return
        planned = side.reason
        verdicts = [w.verdict for w in side.witnesses]
        first = {v: next(w for w in side.witnesses if w.verdict == v) for v in verdicts}
        for verdict, status in (
            ("contradicts", "contradicted"),
            ("incomplete", "incomplete"),
            ("unverified", "unverified"),
        ):
            if verdict in first:
                side.status, side.reason = status, first[verdict].reason
                return
        if "bears" not in first:
            side.status = "incomplete"
            side.reason = (
                "no point witnesses the side"
                if not side.witnesses
                else "only outcomes the side's scope observes: nothing it requires was elaborated"
            )
            return
        side.status = "witnessed"
        reasons = [w.reason for w in side.witnesses]
        if any(
            w.expect in ("refused", "synthesis") and w.verdict == "bears" for w in side.witnesses
        ):
            reasons.append(self.UNATTRIBUTED)
        if planned:
            reasons.append(planned)
        side.reason = "; ".join(reasons)

    def readings_status(self, cases: Iterable[str], found: Sequence[str] | None) -> tuple[str, str]:
        """A side that stands on readings: contradicted by a fault they measured;
        incomplete where one of them was not read on a complete record (a missing
        reading is no mismatch, and no success); else witnessed."""
        if found:
            return "contradicted", "; ".join(found)
        unread = [f"case {c}: {why}" for c in cases for why in self.unread.get(c, [])]
        if unread:
            return "incomplete", f"{len(unread)} reading(s) not read: {'; '.join(unread[:3])}"
        return "witnessed", ""

    def evaluate(self) -> None:
        """Each witness judged, each side's status (`side_status`); the readings'
        statements (cases, parameters, pins) by the faults the readings measured, and
        incomplete where a reading they stand on is missing."""
        faults = self.faults.found
        every = [c.name for c in self.cases.accepted]
        for s in self.statements:
            for side in s.sides:
                for w in side.witnesses:
                    w.verdict, w.reason = self.judge(w)
                    for point, role in ((w.point, w.role), (w.control, f"{w.role}, control")):
                        if point is not None and point in self.done:
                            self.done[point].consumers.append(f"{s.subject}: {side.name}: {role}")
                self.side_status(side)
            if s.kind == "case":
                name = s.subject.split(" ", 1)[1]
                for p in self.reading.get(name, {}).values():
                    e = self.done[p]
                    status, reason = self.reading_status(e)
                    side = s.side(f"accepted by {p.cell}", status, reason)
                    side.witnesses.append(
                        Witness(
                            "reading",
                            "accepted",
                            p,
                            verdict={"witnessed": "bears", "contradicted": "contradicts"}.get(
                                status, "incomplete"
                            ),
                            reason=reason,
                        )
                    )
                    e.consumers.append(f"{s.subject}: {side.name}")
                status, reason = self.readings_status([name], faults.get(("case", name)))
                side = s.side("readings", status, reason or "its pins and parameters as stated")
                side.witnesses += self.read_back(self.reading.get(name, {}).values())
            elif s.kind == "param" and not s.sides:
                status, reason = self.readings_status(
                    every, faults.get(("param", s.subject.split(" ", 1)[1]))
                )
                side = s.side(
                    "declaration",
                    status,
                    reason or "its type, extents and values as the readings read them",
                )
                side.witnesses += self.read_back(self.readings())
            elif s.kind == "pins":
                directive, named = s.subject.split(" ", 1)
                for side in s.sides:
                    if side.name == "pin shape":
                        side.status, side.reason = self.readings_status(
                            every, faults.get((directive, named))
                        )
                        side.reason = side.reason or "in every reading"
                        side.witnesses += self.read_back(self.readings())
        for key, texts in faults.items():
            if key[0] in ("case", "param") or (
                len(key) == 2
                and any(
                    s.kind == "pins" and s.subject == f"{key[0]} {key[1]}" for s in self.statements
                )
            ):
                continue
            s = Statement("reading", " ".join(str(k) for k in key), self.faults.lines.get(key))
            s.side("reading", "contradicted", "; ".join(texts))
            self.statements.append(s)

    # -- the report and the records

    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(STATUSES, 0)
        for s in self.statements:
            for side in s.sides:
                out[side.status or "incomplete"] += 1
        return out

    def summary(self) -> str:
        """What the check read and ran, and its sides by status: the readings attempted
        and those read on a complete evidence record, the pins and parameters compared
        only in those."""
        stated, cases = self.interface, self.cases
        pins = set(self.declared)
        for invs in self.inventories.values():
            for inv in invs.values():
                pins |= set(inv.pins)
        parts = sorted({self.part(c) for c in cases.all})
        compared = sum(len(invs) for invs in self.inventories.values())
        counts = self.counts()

        def counted(n: int, what: str) -> str:
            return f"{n} {what}{'' if n == 1 else 's'}"

        return (
            f"abc: interface {stated.top}: part{'s' if len(parts) > 1 else ''}"
            f" {', '.join(parts) or 'none'},"
            f" {counted(self.attempted, 'reading')} attempted of"
            f" {counted(len(cases.accepted), 'accepted case')}, {self.read_count()} read;"
            f" {counted(len(pins), 'pin')} and {counted(len(stated.params), 'parameter')} compared"
            f" in {counted(compared, 'XSim reading')} ({' and '.join(cases.views) or 'no view'}),"
            f" {counted(len(self.done), 'elaboration')}:"
            f" {counted(sum(counts.values()), 'side')}, "
            + ", ".join(f"{n} {status}" for status, n in counts.items() if n)
        )

    def failed(self) -> bool:
        """Whether the tools did not complete or a side is contradicted, or, under
        --strict, incomplete (a side without a status counts as incomplete)."""
        fails = failing(self.strict)
        return bool(self.tools.incomplete) or any(
            (side.status or "incomplete") in fails for s in self.statements for side in s.sides
        )

    def report(self) -> list[str]:
        """The report: the notes, one line per side witnessed or not, an Error line per
        side contradicted (a reading's fault is its own Error line), an Incomplete line
        per side incomplete (an Error line under --strict), then the summary."""
        lines = list(self.notes)
        errors = self.faults.report(self.interface, self.cases)
        for s in self.statements:
            for side in s.sides:
                if side.status in ("not claimed", "type limit") and not side.witnesses:
                    continue
                status = side.status or "incomplete"
                shown = status.upper() if status in LISTED else status
                lines.append(
                    f"abc: interface {self.interface.top}: {s.subject}: {side.name}: {shown}:"
                    f" {side.reason}"
                )
                faulted = status == "contradicted" and (
                    s.kind in ("case", "param", "reading")
                    or (s.kind == "pins" and side.name == "pin shape")
                )
                if status in LISTED and not faulted:
                    form = "Error:" if status in failing(self.strict) else "Incomplete:"
                    errors.append(
                        f"{form} {self.where(s)}: {self.interface.top} {s.subject}: "
                        f"{side.name} {status}: {side.reason}"
                    )
        return lines + errors + [self.summary()]

    def where(self, s: Statement) -> str:
        """The file a statement stands in, relative to the library, and its line."""
        return where_in((self.cases if s.kind in OF_CASES else self.interface).path, s.line)

    def finish(self) -> list[str]:
        """The report and the records written: interface.log, readings.json,
        statements.json and manifest.json; the report's lines."""
        report = self.report()
        (self.work / "interface.log").write_text("\n".join(report) + "\n")
        (self.work / "readings.json").write_text(
            json.dumps(
                {
                    view: {case: inventory_record(inv) for case, inv in invs.items()}
                    for view, invs in self.inventories.items()
                },
                indent=1,
                sort_keys=True,
                default=list,
            )
            + "\n"
        )
        releases = sorted(
            {e.outcome.release for e in self.done.values() if e.outcome and e.outcome.release}
        )
        statements = {
            "top": self.interface.top,
            "file": where_in(self.interface.path, None),
            "interface": hashlib.sha256(self.interface.path.read_bytes()).hexdigest(),
            "cases": hashlib.sha256(self.cases.path.read_bytes()).hexdigest()
            if self.cases.all
            else "none",
            "checker": checker_digest(),
            "run": self.identity or uuid.uuid4().hex,
            "releases": releases,
            "strict": self.strict,
            "passed": not self.failed(),
            "readings": {"attempted": self.attempted, "read": self.read_count()},
            "counts": self.counts(),
            "statements": [
                {
                    "kind": s.kind,
                    "subject": s.subject,
                    "file": "cases" if s.kind in OF_CASES else "interface",
                    "line": s.line,
                    "sides": [
                        {
                            "name": side.name,
                            "status": side.status,
                            "reason": side.reason,
                            "witnesses": [
                                {
                                    "role": w.role,
                                    "expect": w.expect,
                                    "verdict": w.verdict,
                                    "reason": w.reason,
                                    "point": None
                                    if w.point is None or w.point not in self.done
                                    else self.done[w.point].id,
                                    "control": None
                                    if w.control is None or w.control not in self.done
                                    else self.done[w.control].id,
                                    "delta": w.delta,
                                    "joint": w.joint,
                                    "scope": w.scope,
                                    "missing": w.missing,
                                }
                                for w in side.witnesses
                            ],
                        }
                        for side in s.sides
                    ],
                }
                for s in self.statements
            ],
            "elaborations": {e.id: e.record() for e in self.done.values()},
        }
        (self.work / "statements.json").write_text(
            json.dumps(statements, indent=1, default=list) + "\n"
        )
        manifest = {
            "top": self.interface.top,
            "releases": releases,
            "elaborations": [
                {
                    "id": e.id,
                    "tool": e.point.tool,
                    "view": e.point.view,
                    "part": e.point.part,
                    "options": list(e.point.options),
                    "binding": _digest(e.point.binding)[:16],
                    "generate": bool(e.point.generate),
                    "absent": list(e.point.absent),
                    "bench": e.point.bench,
                    "products": _digest(e.products)[:16],
                    "outcome": e.outcome.kind if e.outcome else None,
                    "invocations": e.invocations,
                    "consumers": e.consumers,
                }
                for e in self.done.values()
            ],
            "analyses": [
                {
                    "name": a.name,
                    "view": a.view,
                    "sources": len(a.sources),
                    "invocations": a.invocations,
                }
                for a in self.analyses.values()
            ],
            "counts": {
                "elaborations": len(self.done),
                "xsim": sum(1 for p in self.done if p.tool == "xsim"),
                "vivado": sum(1 for p in self.done if p.tool == "vivado"),
                "analyses": len(self.analyses),
                "invocations": self.tools.count,
                "reuse": sum(max(0, len(e.consumers) - 1) for e in self.done.values()),
            },
        }
        (self.work / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
        return report


def inventory_record(inv: Inventory) -> dict[str, Any]:
    """An inventory as readings.json keeps it."""
    return {
        "pins": {n: [p.direction, p.ranges] for n, p in inv.pins.items()},
        "vivado_pins": None
        if inv.vivado_pins is None
        else {n: [p.direction, p.ranges] for n, p in inv.vivado_pins.items()},
        "constants": {
            n: [c.xsim, c.ranges, c.vivado, c.vivado_type, c.given, c.exact, c.value]
            for n, c in inv.constants.items()
        },
        "typenames": inv.typenames,
        "signed": inv.signed,
        "evaluated": inv.evaluated,
    }


def checker_digest() -> str:
    """The digest of the checker's own code: this file and the reader's."""
    here = Path(__file__).resolve().parent
    return _digest(
        *(
            hashlib.sha256((here / n).read_bytes()).hexdigest()
            for n in ("abc_interface.py", "abc_reader.py")
        )
    )


class MergeRefused(Exception):
    """Records that cannot be joined: why."""


def merge(records: Sequence[Mapping[str, Any]], strict: bool = False) -> dict[str, Any]:
    """The records of several runs, one release each, joined, when they are runs of
    one top, one interface, one set of cases and one checker, each a distinct run of its own
    release: each side the worst of its statuses (unverified in one release is not
    witnessed over all), with each release's status, reason and point count beside
    it; a side one run lacks is incomplete there. The readings attempted and read add
    up. It passes where no merged side is contradicted, and under --strict (`strict`)
    none incomplete, whatever rule each record was judged under. MergeRefused where
    they cannot be joined."""
    if not records:
        raise MergeRefused("no record to merge")
    for key in ("top", "interface", "cases", "checker"):
        seen = {r.get(key) for r in records}
        if None in seen or len(seen) > 1:
            raise MergeRefused(f"the records are not of one {key}: {sorted(map(str, seen))}")
    runs = [r.get("run") for r in records]
    if None in runs or len(set(runs)) < len(runs):
        raise MergeRefused("a run is given twice, or a record names no run")
    releases = []
    for r in records:
        if len(r.get("releases") or []) != 1:
            raise MergeRefused(f"run {r['run']} is of releases {r.get('releases')}, not one")
        releases.append(r["releases"][0])
    if len(set(releases)) < len(releases):
        raise MergeRefused(f"a release is given twice: {releases}")
    sides: dict[tuple, dict[str, Any]] = {}
    for k, r in enumerate(records):
        for s in r["statements"]:
            for side in s["sides"]:
                key = (s["kind"], s["subject"], s["line"], side["name"])
                entry = sides.setdefault(
                    key,
                    {
                        "statuses": [None] * len(records),
                        "reasons": [None] * len(records),
                        "points": [0] * len(records),
                    },
                )
                entry["statuses"][k] = side["status"]
                entry["reasons"][k] = side["reason"]
                entry["points"][k] = sum(1 for w in side.get("witnesses", []) if w.get("point"))
    if not sides:
        raise MergeRefused("the records hold no side")
    out = []
    counts = dict.fromkeys(STATUSES, 0)
    for (kind, subject, line, name), entry in sides.items():
        statuses = [s or "incomplete" for s in entry["statuses"]]
        status = worst(statuses)
        counts[status] += 1
        out.append(
            {
                "kind": kind,
                "subject": subject,
                "line": line,
                "side": name,
                "status": status,
                "by_release": dict(zip(releases, statuses, strict=True)),
                "reasons": dict(zip(releases, entry["reasons"], strict=True)),
                "points": dict(zip(releases, entry["points"], strict=True)),
            }
        )
    readings = {
        release: r.get("readings", {"attempted": 0, "read": 0})
        for release, r in zip(releases, records, strict=True)
    }
    return {
        "top": records[0]["top"],
        "interface": records[0]["interface"],
        "cases": records[0]["cases"],
        "checker": records[0]["checker"],
        "runs": dict(zip(releases, runs, strict=True)),
        "releases": releases,
        "readings": readings,
        "counts": counts,
        "strict": strict,
        "passed": not any(side["status"] in failing(strict) for side in out),
        "sides": out,
    }


def main(argv: list[str]) -> int:
    """`check`: witness a top's interface, printing the report: 0 when no side is
    contradicted, an incomplete side listed but not failing, 1 when a side is
    contradicted, the reader refuses one of its files, or the check did not complete (a
    tool could not be started); 2 on a usage error. `--strict` after the command makes
    an incomplete side fail too. Past a usage error, it first removes the work
    directory with all it holds and makes it anew, before it reads the files: what the
    directory held is lost even when one is refused, so the check takes a
    directory of its own. `merge`: join several runs' statements.json into one record,
    always written, printing the sides by status and each side not witnessed in every
    run: 1 where a side is contradicted (or, under --strict, incomplete) or the records
    cannot be joined."""
    usage = __doc__.split("Usage: ")[1]
    strict = argv[1:2] == ["--strict"]
    if strict:
        argv = argv[:1] + argv[2:]
    if len(argv) >= 3 and argv[0] == "merge":
        records = [json.loads(Path(a).read_text()) for a in argv[2:]]
        try:
            merged = merge(records, strict)
        except MergeRefused as refused:
            Path(argv[1]).write_text(
                json.dumps(
                    {"refused": str(refused), "strict": strict, "passed": False, "sides": []},
                    indent=1,
                )
                + "\n"
            )
            print(f"Error: abc: interface merge refused: {refused}")
            return 1
        Path(argv[1]).write_text(json.dumps(merged, indent=1) + "\n")
        for side in merged["sides"]:
            if side["status"] in LISTED:
                form = "Error:" if side["status"] in failing(strict) else "Incomplete:"
                print(
                    f"{form} {side['subject']}: {side['side']}: {side['status']}: {side['by_release']}"
                )
        print(
            f"abc: interface {merged['top']} merged over "
            + " and ".join(merged["releases"])
            + ": "
            + ", ".join(
                f"{r}: {n['attempted']} readings attempted, {n['read']} read"
                for r, n in merged["readings"].items()
            )
            + "; "
            + ", ".join(f"{n} {s}" for s, n in merged["counts"].items() if n)
        )
        return 0 if merged["passed"] else 1
    if len(argv) != 3 or argv[0] != "check":
        print(usage, file=sys.stderr)
        return 2
    module, work = argv[1], Path(argv[2]).resolve()
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    log = work / "interface.log"
    try:
        check = Check(module, work, strict=strict)
    except (reader.Refusal, reader.NotFound) as error:
        # a file the reader refuses: its one Error line, kept as a check's are;
        # any other error keeps its traceback
        line = f"Error: interface of {module}: {error}"
        log.write_text(line + "\n")
        print(line)
        return 1
    check.run()
    report = check.finish()
    top = check.interface.top
    if check.tools.incomplete:
        line = (
            f"abc: interface {top}: the check did not complete: {'; '.join(check.tools.incomplete)}"
        )
        with log.open("a") as kept:
            kept.write(line + "\n")
        print(line)
        return 1
    for line in report:
        print(line)
    return 1 if check.failed() else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
