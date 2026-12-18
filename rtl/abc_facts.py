#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""The facts check: a canonical top's facts file (`<top>.facts`, read by
abc_reader.facts()) held to what XSim and Vivado's RTL elaboration read of the top,
both ways. abc.tcl runs it in the facts mode, `./run_tests.sh facts <group>/<top>`.

Each case is elaborated in each view it is taken in, from the
sources the reader selects for them (the synthesis view leaves the simulation-only
ones out); the cases of one selection are instances of the top in one wrapper:
- XSim (`xelab --debug typical`) lists each instance's pins and constants, and the
  wrapper's simulation prints what the listing does not state exactly: a string's
  bytes, an untyped parameter's bits, a shortreal's bits, each extent expression
  evaluated in the instance, each parameter's $typename and signedness.
- In the synthesis view, Vivado's RTL elaboration (`synth_design -rtl`) reads each
  case as a design of its own: the cell's parameters (`report_property`,
  `get_property`) and its pins, beside a reference cell whose properties are the
  tool's own; its log holds the messages of each design.
- Probes, each an elaboration of its own that the tool must refuse or accept: a
  localparam overridden, a parameter without default omitted, one with a default
  omitted, a value outside a stated domain, a tied parameter moved alone, a file a
  top refuses to miss not there.

Every elaboration runs in a process of its own and keeps its transcript under
`<work>/logs`, so that a refusal a probe expects never reaches the runner's count.
The check prints one `Error:` line per fact the tools contradict (all its findings
in that line), and `abc: facts` lines naming each probe and its outcome, so that
the log shows each check reached.

Usage: abc_facts.py check <group>/<top> <work> [--part <part>] [--project <listing>]
       [--generated <file>]...
  --project: the project's sources as abc.tcl read them, a line `<path>\\t<USED_IN>`
  each, which the reader's selection must equal; --generated: sources a generator
  wrote, read ahead of the selection's.
"""

import importlib.util
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("abc_reader", HERE / "abc_reader.py")
reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reader)

#: the part of an elaboration where neither the case nor abc.tcl names one
PART = "xcvc1902-vsva2197-2MP-e-S"
#: an elaboration's deadline, in seconds
TIMEOUT = 1800
#: the prefix of the wrapper modules
WRAPPER = "abc_facts"
#: a parameterless module elaborated beside the cases: its cell's properties are the tool's
REFERENCE = "abc_facts_reference"
#: the primitive libraries an XSim elaboration takes
PRIMITIVES = ("unisims_ver", "xpm")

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
#: Vivado's echo of an elaboration, naming its design
SYNTH_TOP = re.compile(r"Command: synth_design\b.*?-top (\S+)")
#: a Vivado line of critical-warning or error severity, with its message id
SEVERE = re.compile(r"^(CRITICAL WARNING|ERROR):\s*(?:\[([^\]]+)\])?")


# ---------------------------------------------------------------------------
# The pins a facts file declares: each line expanded by its protocol

#: an AXI stream's signals and their directions at a transmitter
STREAM = {"tdata": "out", "tvalid": "out", "tready": "in", "tlast": "out", "tkeep": "out"}
#: AXI-Lite's signals and their directions at a subordinate
AXILITE = {
    **{s: "in" for s in ("AWADDR", "AWPROT", "AWVALID", "WDATA", "WSTRB", "WVALID")},
    **{s: "in" for s in ("BREADY", "ARADDR", "ARPROT", "ARVALID", "RREADY")},
    **{s: "out" for s in ("AWREADY", "WREADY", "BRESP", "BVALID", "ARREADY")},
    **{s: "out" for s in ("RDATA", "RRESP", "RVALID")},
}
_ADDRESS = ("ID", "ADDR", "LEN", "SIZE", "BURST", "LOCK", "CACHE", "PROT", "VALID")
#: the signals the library's AXI4 managers carry, by channel, and their directions at
#: a manager: no QOS, REGION or USER
AXIMM = {
    "read": {
        **{"AR" + s: "out" for s in _ADDRESS},
        "ARREADY": "in",
        **{"R" + s: "in" for s in ("ID", "DATA", "RESP", "LAST", "VALID")},
        "RREADY": "out",
    },
    "write": {
        **{"AW" + s: "out" for s in _ADDRESS},
        "AWREADY": "in",
        **{"W" + s: "out" for s in ("DATA", "STRB", "LAST", "VALID")},
        "WREADY": "in",
        **{"B" + s: "in" for s in ("ID", "RESP", "VALID")},
        "BREADY": "out",
    },
}
#: the widths the protocols fix, by signal; a strobe or keep is its data's bytes
FIXED = {
    **{s: 1 for s in ("tvalid", "tready", "tlast")},
    **{s: 1 for c in AXIMM.values() for s in c if s.endswith(("VALID", "READY", "LAST"))},
    **{s: 1 for s in AXILITE if s.endswith(("VALID", "READY"))},
    **{c + s: w for c in ("AW", "AR") for s, w in [("PROT", 3), ("LEN", 8), ("SIZE", 3)]},
    **{c + s: w for c in ("AW", "AR") for s, w in [("BURST", 2), ("LOCK", 1), ("CACHE", 4)]},
    "BRESP": 2,
    "RRESP": 2,
}
BYTES_OF = {"tkeep": "tdata", "WSTRB": "WDATA"}
_FLIP = {"in": "out", "out": "in"}


@dataclass(frozen=True)
class Expected:
    """A pin as a line of the facts declares it: its direction, the width its protocol
    fixes (or the data pin whose bytes it counts), and the line (directive, name)."""

    direction: str
    width: int | None
    bytes_of: str | None
    key: tuple[str, str]
    line: int


def declared_pins(facts: "reader.Facts") -> dict[str, Expected]:
    """Every pin the facts' lines declare, each line expanded by its protocol. A pin two
    lines declare, or a signal -absent names that its bus does not carry, is refused,
    naming the file and line."""
    out: dict[str, Expected] = {}
    for d in facts.declarations:
        key, where = (d.directive, d.named), f"{facts.path}:{d.line}: {d.directive} {d.named}"
        pins: list[tuple[str, str, str]] = []  # (pin, direction, signal)
        if isinstance(d, (reader.Clock, reader.Reset)):
            pins.append((d.pin, "in", ""))
        elif isinstance(d, reader.Pin):
            pins.append((d.name, d.direction, ""))
        elif isinstance(d, reader.Stream):
            for signal in ("tdata", "tvalid", "tready", *d.extra):
                direction = STREAM[signal]
                pins.append(
                    (
                        f"{d.prefix}_{signal}",
                        direction if d.role == "transmitter" else _FLIP[direction],
                        signal,
                    )
                )
        else:
            if isinstance(d, reader.AxiLite):
                signals = dict(AXILITE)
            else:
                signals = {k: v for c in d.channels for k, v in AXIMM[c].items()}
            for signal in d.absent:
                if signals.pop(signal, None) is None:
                    raise ValueError(f"{where}: -absent {signal}, which the bus does not carry")
            pins += [(f"{d.prefix}_{s}", direction, s) for s, direction in signals.items()]
        for pin, direction, signal in pins:
            if pin in out:
                other = out[pin]
                raise ValueError(
                    f"{where}: declares {pin}, which {' '.join(other.key)} at line"
                    f" {other.line} declares"
                )
            width = 1 if isinstance(d, (reader.Clock, reader.Reset)) else FIXED.get(signal)
            bytes_of = pin[: -len(signal)] + BYTES_OF[signal] if signal in BYTES_OF else None
            out[pin] = Expected(direction, width, bytes_of, key, d.line)
    return out


# ---------------------------------------------------------------------------
# The tools' texts


@dataclass(frozen=True)
class Pin:
    "A pin as a tool reads it: direction (in, out, inout, inconsistent) and ranges."

    name: str
    direction: str
    ranges: tuple[tuple[int, int], ...]

    @property
    def width(self) -> int:
        return math.prod(abs(a - b) + 1 for a, b in self.ranges)


@dataclass
class Constant:
    """A constant of an instance's scope as the tools read it: XSim's listing (text,
    ranges), Vivado's property (text, type), whether the case gave it, the exact
    reading of its simulation, and its value typed by the facts."""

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
    "A string from the simulation's `len:hex` reading."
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
    "The 32 bits of a value made a shortreal, in hex as the simulation prints them."
    return struct.pack(">f", value).hex()


def _walk(value: Any, atom: Any) -> Any:
    return tuple(_walk(v, atom) for v in value) if isinstance(value, tuple) else atom(value)


def _elements(value: Any) -> list[Any]:
    return [e for v in value for e in _elements(v)] if isinstance(value, tuple) else [value]


def typed_value(p: "reader.Param", xsim: str | None, exact: Any) -> Any:
    """A constant's effective value typed by the facts: integers for the integral types
    (a vector with an unknown bit stays its text), reals by their bits (as bits), strings
    from the exact reading, nested tuples for arrays; None where no tool read it."""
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
    "The lines of a Vivado log by the design whose elaboration printed them."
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
    "The unopened-file messages of a Vivado line: (id, file, None where unparsed)."
    out = []
    for message, pattern in UNOPENED.items():
        if f"[{message}]" in line:
            hit = pattern.search(line)
            out.append((message, hit.group(1) if hit else None))
    return out


def simulation_refusals(transcript: str) -> list[str]:
    "The lines in which a simulation or an elaboration reported an error."
    return [
        line.strip()
        for line in transcript.splitlines()
        if re.match(r"\s*(Error|Fatal|ERROR|FATAL)\b", line)
    ]


def first_lines(transcript: str, count: int = 1) -> str:
    "The first error lines of a transcript, for a report."
    lines = simulation_refusals(transcript) or [
        line.strip() for line in transcript.splitlines() if "WARNING: [VRFC" in line
    ]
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
    if kind in ("bit", "logic"):
        if packed != width or signed:
            return False
        if not (_BINARY.match(text) if packed else text in ("0", "1")):
            return False
        return vivado is None or bool(_SIZED_ANY.match(vivado))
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
        return [int(text)]
    if count == 1 and _REALTEXT.match(text) and p.type == "shortreal":
        return [real_bits(float(text))]
    return None


# ---------------------------------------------------------------------------
# A selection: the top in one view, its sources analysed once


class Tools:
    "Runs the tools in processes of their own, each transcript kept under logs."

    def __init__(self, work: Path):
        self.work = work
        self.logs = work / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.count = 0

    def run(self, label: str, command: Sequence[str], cwd: Path) -> tuple[bool, str]:
        self.count += 1
        log = self.logs / f"{self.count:03d}-{label}.log"
        try:
            done = subprocess.run(
                list(command),
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=TIMEOUT,
                check=False,
            )
            ok, text = done.returncode == 0, done.stdout
        except (OSError, subprocess.TimeoutExpired) as error:
            ok, text = False, f"ERROR: {command[0]}: {error}"
        log.write_text(f"# {' '.join(command)}\n# in {cwd}\n{text}")
        return ok, text


@dataclass
class Design:
    "A wrapper elaborated by Vivado: whether it was accepted, and its log lines."

    accepted: bool
    lines: list[str]


class Selection:
    """The top in one view: its sources from the reader (the
    generated ones first), analysed once by XSim in a directory of its own."""

    def __init__(self, check: "Check", view: str):
        self.check = check
        self.view = view
        self.name = view
        self.dir = check.work / self.name
        self.dir.mkdir(parents=True, exist_ok=True)
        found = reader.sources(check.module, view)
        self.sources = [(Path(g), _kind(Path(g))) for g in check.generated] + [
            (s.path, s.kind) for s in found if s.kind != "xdc"
        ]
        self.wrappers = 0
        self.compiled: bool | None = None
        self.compile_text = ""

    @property
    def top(self) -> str:
        return self.check.facts.top

    def compile(self) -> bool:
        "Analyse the sources and the simulator's global module, once."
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
                    f"{self.name}-{command[0]}", command + paths, self.dir
                )
                self.compile_text += text
                self.compiled = self.compiled and ok
        return self.compiled

    def wrapper(self, label: str, instances: Mapping[str, Mapping[str, str]], body=()) -> str:
        """A module instantiating the top once per instance at its parameters (each a
        literal's text), pins open, and the body's lines after them; its name."""
        name = f"{WRAPPER}_{label}"
        lines = [f"module {name};"]
        for instance, parameters in instances.items():
            association = ", ".join(f".{k}({v})" for k, v in parameters.items())
            lines.append(f"\t{self.top} #({association}) {instance} ();")
        lines += list(body)
        (self.dir / f"{name}.sv").write_text("\n".join(lines + ["endmodule"]) + "\n")
        return name

    def elaborate(self, label: str, instances, body=(), debug="off") -> tuple[bool, str, str]:
        """Analyse a wrapper and elaborate it: (accepted, snapshot, transcript); XSim's
        warning of a parameter the top does not have counts as refusal."""
        if not self.compile():
            return False, "", self.compile_text
        name = self.wrapper(label, instances, body)
        ok, text = self.check.tools.run(
            f"{self.name}-xvlog-{label}", ["xvlog", "--sv", "--relax", f"{name}.sv"], self.dir
        )
        if not ok:
            return False, name, text
        libraries = [a for lib in PRIMITIVES for a in ("-L", lib)]
        command = ["xelab", "--relax", "--debug", debug, "--mt", "off", *libraries]
        command += [f"work.{name}", "work.glbl", "-s", f"snap_{name}"]
        ok, more = self.check.tools.run(f"{self.name}-xelab-{label}", command, self.dir)
        text += more
        return ok and UNKNOWN not in text, name, text

    def simulate(self, label: str, parameters: Mapping[str, Any]) -> tuple[bool, str]:
        """One instance elaborated and simulated for a step, so that the top's own
        checks at time 0 run: (accepted, transcript)."""
        ok, name, text = self.elaborate(label, {"probe": parameters}, ["\tinitial #1 $finish;"])
        if not ok:
            return False, text
        ok, more = self.check.tools.run(
            f"{self.name}-xsim-{label}", ["xsim", f"snap_{name}", "-R"], self.dir
        )
        text += more
        return ok and not simulation_refusals(more), text

    def read(
        self, cases: Mapping[str, Mapping[str, Any]]
    ) -> tuple[str | None, dict[str, Inventory]]:
        """Each case's instance read by XSim: its listing, then the readout of its
        simulation. (None, inventories), or (the failure, {})."""
        facts = self.check.facts
        instances = {f"case_{c}": dict(v) for c, v in cases.items()}
        body = readout(facts, list(instances))
        ok, name, text = self.elaborate("cases", instances, body, "typical")
        if not ok:
            return f"XSim's elaboration of the cases failed: {first_lines(text, 3)}", {}
        script = self.dir / f"read_{name}.tcl"
        script.write_text(
            "\n".join(
                [
                    f"foreach inst {{{' '.join(instances)}}} {{",
                    f"  foreach o [get_objects /{name}/$inst/*] {{",
                    '    set d [lindex [split [describe $o] "\\n"] 0]',
                    '    if {[string match "*Port(*" $d]} { puts "FACT\\t$inst\\t$d\\t" }',
                    '    if {[string match "*Parameter:*" $d]} { puts "FACT\\t$inst\\t$d\\t[get_value $o]" }',
                    "  }",
                    "}",
                    "run all",
                    "quit",
                ]
            )
            + "\n"
        )
        ok, text = self.check.tools.run(
            f"{self.name}-xsim-cases", ["xsim", f"snap_{name}", "-tclbatch", script.name], self.dir
        )
        refusals = simulation_refusals(text)
        if not ok or refusals:
            return f"XSim's simulation of the cases refused them: {' | '.join(refusals[:3])}", {}
        inventories = {c: Inventory(c, self.name, self.view) for c in cases}
        rows: list[list[str]] = []
        for line in text.splitlines():
            if line.startswith("READ\t"):
                rows.append(line.split("\t")[1:])
            elif line.startswith("FACT\t"):
                _, inst, described, value = (line.split("\t", 3) + [""])[:4]
                pname, direction, ranges = parse_described(described)
                if not _IDENTIFIER.fullmatch(pname):
                    continue
                inv = inventories[inst[len("case_") :]]
                if direction is None:
                    inv.constants[pname] = Constant(pname, value, ranges)
                else:
                    inv.pins[pname] = Pin(pname, direction, ranges)
        failure = readings(facts, rows, inventories)
        return failure, inventories


def _kind(path: Path) -> str:
    return "vhdl2019" if path.suffix in (".vhd", ".vhdl") else "sv"


def _in_instance(expression: str, instance: str, names: set[str]) -> str:
    "An expression with each parameter it names referred to in the instance."
    return _IDENTIFIER.sub(
        lambda m: f"{instance}.{m.group(0)}" if m.group(0) in names else m.group(0), expression
    )


def bound_texts(facts: "reader.Facts") -> list[str]:
    "Every extent expression the facts state (a number or a name needs no evaluation)."
    texts: list[str] = []
    for p in facts.params:
        for b in p.packed + p.dims:
            if not re.fullmatch(r"\d+", b) and not _IDENTIFIER.fullmatch(b) and b not in texts:
                texts.append(b)
    return texts


def readout(facts: "reader.Facts", instances: Sequence[str]) -> list[str]:
    """The wrapper's simulation reading, from each instance, what XSim's listing does
    not state exactly, a `READ` row each: a string's length and bytes, an untyped
    parameter's width and bits, a shortreal's bits, each extent expression, each
    parameter's $typename and signedness. One step, so that time 0's checks run."""
    names = {p.name for p in facts.params}
    texts = bound_texts(facts)
    body = ["\tinitial begin"]
    for inst in instances:
        for p in facts.params:
            ref = f"{inst}.{p.name}"
            body.append(
                f'\t\t$display("READ\\tTYPENAME\\t{inst}\\t{p.name}\\t<%s>", $typename({ref}));'
            )
            if p.type == "string":
                body.append(
                    f'\t\t$display("READ\\tSTRING\\t{inst}\\t{p.name}\\t%0d:%h", {ref}.len(), {ref});'
                )
                continue
            element = ref + "[0]" * len(p.dims)
            body.append(
                f'\t\t$display("READ\\tSIGNED\\t{inst}\\t{p.name}\\t%0d", (({element} - {element}) - 1) < 0);'
            )
            if p.type == "untyped":
                body.append(
                    f'\t\t$display("READ\\tUNTYPED\\t{inst}\\t{p.name}\\t%0d\'h%h", $bits({ref}), {ref});'
                )
            elif p.type == "shortreal" and p.dims:
                index = [f"i{k}" for k in range(len(p.dims))]
                fmt = ",".join(["%0d"] * len(index))
                at = "".join(f"[{i}]" for i in index)
                body.append(
                    f'\t\tforeach ({ref}[{", ".join(index)}]) $display("READ\\tREAL\\t{inst}\\t{p.name}\\t{fmt}\\t%h",'
                    f" {', '.join(index)}, $shortrealtobits({ref}{at}));"
                )
            elif p.type == "shortreal":
                body.append(
                    f'\t\t$display("READ\\tREAL\\t{inst}\\t{p.name}\\t\\t%h", $shortrealtobits({ref}));'
                )
        for k, text in enumerate(texts):
            body.append(
                f'\t\t$display("READ\\tBOUND\\t{inst}\\t{k}\\t%0d", {_in_instance(text, inst, names)});'
            )
    body += ["\t\t#1 $finish;", "\tend"]
    return body


def _nest(
    elements: Mapping[tuple[int, ...], str], extents: Sequence[int], prefix: tuple[int, ...]
) -> Any:
    "Elements by index as nested tuples of the extents."
    if len(prefix) == len(extents):
        return elements.get(prefix)
    return tuple(_nest(elements, extents, (*prefix, i)) for i in range(extents[len(prefix)]))


def readings(
    facts: "reader.Facts", rows: Sequence[Sequence[str]], inventories: Mapping[str, Inventory]
) -> str | None:
    """Fill the inventories from the readout's rows and type each value by the facts;
    a failure where a reading is missing."""
    texts = bound_texts(facts)
    reals: dict[tuple[str, str], dict[tuple[int, ...], str]] = {}
    for row in rows:
        kind, inst = row[0], row[1][len("case_") :]
        inv = inventories.get(inst)
        if inv is None:
            continue
        if kind == "TYPENAME" and len(row) == 4:
            inv.typenames[row[2]] = row[3][1:-1].strip()
        elif kind == "SIGNED" and len(row) == 4:
            inv.signed[row[2]] = row[3].strip() == "1"
        elif kind in ("STRING", "UNTYPED") and len(row) == 4:
            inv.constants.setdefault(row[2], Constant(row[2])).exact = row[3]
        elif kind == "REAL" and len(row) == 5:
            index = tuple(int(i) for i in row[3].split(",")) if row[3] else ()
            reals.setdefault((inst, row[2]), {})[index] = row[4]
        elif kind == "BOUND" and len(row) == 4:
            inv.evaluated[texts[int(row[2])]] = int(row[3])
    for (inst, name), elements in reals.items():
        c = inventories[inst].constants.setdefault(name, Constant(name))
        if () in elements:
            c.exact = elements[()]
            continue
        extents = [max(i[k] for i in elements) + 1 for k in range(len(next(iter(elements))))]
        c.exact = _nest(elements, extents, ())
    missing = [
        f"{i}.{p.name}"
        for i, inv in inventories.items()
        for p in facts.params
        if p.name not in inv.typenames
    ]
    if missing:
        return f"the simulation printed no reading of {', '.join(missing[:5])}"
    return None


# ---------------------------------------------------------------------------
# Vivado: one session per synthesis selection, a design per case and per probe


def vivado(
    selection: Selection,
    reads: Mapping[str, Mapping[str, Any]],
    probes: Mapping[str, Mapping[str, Any]],
    parts: Mapping[str, str],
) -> tuple[dict[str, Design], dict[str, tuple[dict, dict]], str]:
    """Vivado's RTL elaboration of each case (read) and each probe, each a design of
    its own in one session, each at its part: the designs (accepted, log lines), the
    cases' readings, and the log."""
    d = selection.dir
    (d / f"{REFERENCE}.sv").write_text(
        f"module {REFERENCE}_top;\n\t{REFERENCE} {REFERENCE}_0 (.a(1'b0), .b());\nendmodule\n"
        f"module {REFERENCE} (input logic a, output logic b);\n\tassign b = a;\nendmodule\n"
    )
    wrappers = {}
    for case, parameters in reads.items():
        wrappers[case] = selection.wrapper(f"vivado_{case}", {f"case_{case}": parameters})
    for label, parameters in probes.items():
        wrappers[label] = selection.wrapper(label, {"probe": parameters})
    lines = [
        f"read_verilog -sv {{{d / (REFERENCE + '.sv')}}}",
        f"synth_design -rtl -top {REFERENCE}_top -part {selection.check.part} -mode out_of_context",
        f"set c [get_cells {REFERENCE}_0]",
        'foreach p [list_property $c] { puts "OWN\\t$p\\t<[get_property $p $c]>" }',
        "close_design",
    ]
    for path, kind in selection.sources:
        lines.append(
            f"read_vhdl -vhdl2019 {{{path}}}"
            if kind == "vhdl2019"
            else f"read_verilog -sv {{{path}}}"
        )
    for name in wrappers.values():
        lines.append(f"read_verilog -sv {{{d / (name + '.sv')}}}")
    for key, name in wrappers.items():
        part = parts.get(key) or selection.check.part
        lines += [
            f'puts "ABC_FACTS_DESIGN\\t{name}"',
            f"if {{[catch {{synth_design -rtl -top {name} -part {part} -mode out_of_context}}]}} {{",
            f'\tputs "ABC_FACTS_REFUSED\\t{name}"',
            "} else {",
        ]
        if key in reads:
            lines += [
                "\tforeach c [get_cells] {",
                '\t\tforeach line [split [report_property -return_string $c] "\\n"] {',
                f'\t\t\tputs "TYPE\\t{name}\\t$line"',
                "\t\t}",
                "\t\tforeach p [list_property $c] {",
                f'\t\t\tputs "VALUE\\t{name}\\t$p\\t<[get_property $p $c]>"',
                "\t\t}",
                "\t\tforeach p [get_pins -of $c] {",
                "\t\t\tset f [list [get_property REF_PIN_NAME $p] [get_property DIRECTION $p]]",
                "\t\t\tlappend f [get_property BUS_NAME $p] [get_property BUS_WIDTH $p]",
                f'\t\t\tputs "PIN\\t{name}\\t[join $f \\t]"',
                "\t\t}",
                "\t}",
            ]
        lines += [f'\tputs "ABC_FACTS_ACCEPTED\\t{name}"', "\tclose_design", "}"]
    script = d / "vivado.tcl"
    script.write_text("\n".join(lines) + "\n")
    log = d / "vivado.log"
    ok, text = selection.check.tools.run(
        f"{selection.name}-vivado",
        ["vivado", "-mode", "batch", "-nojournal", "-log", str(log), "-source", str(script)],
        d,
    )
    full = log.read_text(errors="replace") if log.is_file() else text
    by_design = designs_of(full)
    printed = set(text.splitlines())
    designs = {}
    for key, name in wrappers.items():
        accepted = f"ABC_FACTS_ACCEPTED\t{name}" in printed
        designs[key] = Design(accepted, by_design.get(name, []))
    rows = vivado_rows(
        text, list(wrappers.values()), [p.name for p in selection.check.facts.params]
    )
    cells = {case: rows[wrappers[case]] for case in reads}
    if not ok:
        designs = {
            k: Design(False, v.lines + [f"ERROR: Vivado did not complete: {first_lines(text)}"])
            for k, v in designs.items()
        }
    return designs, cells, full


# ---------------------------------------------------------------------------
# The check


class Faults:
    """The faults found, by the fact they contradict: one Error line each."""

    def __init__(self):
        self.found: dict[tuple, list[str]] = {}
        self.lines: dict[tuple, int | None] = {}

    def add(self, key: tuple, text: str, line: int | None = None) -> None:
        found = self.found.setdefault(key, [])
        if text not in found:
            found.append(text)
        if line is not None:
            self.lines[key] = line

    def report(self, facts: "reader.Facts") -> list[str]:
        root = reader.ROOT
        path = facts.path.relative_to(root) if facts.path.is_relative_to(root) else facts.path
        out = []
        for key, texts in self.found.items():
            line = self.lines.get(key)
            where = f"{path}:{line}" if line else str(path)
            subject = " ".join(str(k) for k in key)
            out.append(f"Error: {where}: {facts.top} {subject}: {'; '.join(texts)}")
        return out


def outside(p: "reader.Param", values: Sequence[Any]) -> Any:
    "A value of the parameter's type outside the given values."
    if (
        p.type in ("bit", "logic")
        and not p.packed
        and set(values) <= {0, 1}
        and len(set(values)) == 1
    ):
        return 1 - values[0]
    if all(isinstance(v, int) for v in values):
        low = min(values)
        return low // 2 if low > 1 and low // 2 not in values else max(values) + 1
    if all(isinstance(v, str) for v in values):
        return "".join(values) + "_"
    return max(values) * 2 + 1


def shaped_by(facts: "reader.Facts", name: str) -> set[str]:
    """A parameter and each with a default whose extents it bounds, at any depth: what
    is left to its default with it."""
    out = {name}
    grown = True
    while grown:
        grown = False
        for p in facts.params:
            if p.name in out or not p.default:
                continue
            if any(re.search(rf"\b{re.escape(n)}\b", b) for b in p.packed + p.dims for n in out):
                out.add(p.name)
                grown = True
    return out


class Check:
    """The facts of a top held to the tools: run() reads and probes, then compares."""

    def __init__(
        self,
        module: str,
        work: Path,
        part: str | None,
        project: Path | None,
        generated: Sequence[str],
    ):
        self.module = module
        self.facts = reader.facts(module)
        #: every pin the facts declare
        self.declared = declared_pins(self.facts)
        self.work = work
        self.part = part or PART
        self.project = project
        self.generated = list(generated)
        self.tools = Tools(work)
        self.faults = Faults()
        self.notes: list[str] = []
        self.selections: dict[str, Selection] = {}
        self.inventories: dict[str, dict[str, Inventory]] = {}
        self.designs: dict[str, dict[str, Design]] = {}
        #: the constants the tools list that the facts do not state, by selection
        self.listed: dict[str, set[str]] = {}
        self.probes = 0

    def note(self, text: str) -> None:
        self.notes.append(f"abc: facts {self.facts.top}: {text}")

    def param(self, name: str) -> "reader.Param":
        p = self.facts.param(name)
        assert p is not None
        return p

    def fault_param(self, name: str, text: str) -> None:
        p = self.facts.param(name)
        self.faults.add(("param", name), text, p.line if p else None)

    # -- reading

    def run(self) -> None:
        facts = self.facts
        groups: dict[str, list[reader.Case]] = {}
        for view in facts.views:
            for c in facts.cases:
                if view in c.views:
                    groups.setdefault(view, []).append(c)
        self.check_selection()
        probes_v: dict[tuple, dict[str, dict[str, Any]]] = {}
        expected_v: dict[tuple, dict[str, tuple[str, str]]] = {}
        for key, cases in groups.items():
            sel = Selection(self, key)
            self.selections[key] = sel
            failure, invs = sel.read({c.name: c.texts for c in cases})
            if failure:
                self.faults.add(("cases",), f"in {sel.name}: {failure}")
                continue
            self.inventories[sel.name] = invs
            for c in cases:
                for name in invs[c.name].constants:
                    invs[c.name].constants[name].given = name in c.parameters
            self.note(
                f"{len(cases)} cases read by XSim in {sel.name}: {', '.join(c.name for c in cases)}"
            )
        # the probes Vivado runs, per synthesis selection, before its session
        for key, sel in self.selections.items():
            if sel.view == "synthesis":
                probes_v[key], expected_v[key] = {}, {}
        self.plan_vivado_probes(groups, probes_v, expected_v)
        for key, sel in self.selections.items():
            if sel.view != "synthesis":
                continue
            cases = groups[key]
            parts = {c.name: c.part for c in cases if c.part}
            designs, cells, _ = vivado(sel, {c.name: c.texts for c in cases}, probes_v[key], parts)
            self.designs[sel.name] = designs
            invs = self.inventories.get(sel.name)
            for c in cases:
                d = designs[c.name]
                if not d.accepted:
                    lines = [x for x in d.lines if SEVERE.match(x)]
                    self.faults.add(
                        ("case", c.name),
                        f"Vivado's RTL elaboration refused it in {sel.name}: {' | '.join(lines[:2])}",
                        c.line,
                    )
                    continue
                if invs is None:
                    continue
                properties, pins = cells[c.name]
                inv = invs[c.name]
                inv.vivado_pins = pins
                for name, (kind, value) in properties.items():
                    const = inv.constants.setdefault(
                        name, Constant(name, given=name in c.parameters)
                    )
                    const.vivado, const.vivado_type = value, kind
            self.note(
                f"{len(cases)} cases read by Vivado's RTL elaboration in {sel.name}: "
                + ", ".join(
                    f"{c.name} {'accepted' if designs[c.name].accepted else 'REFUSED'}"
                    for c in cases
                )
            )
            self.vivado_probe_results(sel, designs, expected_v[key])
        for invs in self.inventories.values():
            for inv in invs.values():
                for name, const in inv.constants.items():
                    p = facts.param(name)
                    if p is not None:
                        const.value = typed_value(p, const.xsim, const.exact)
                        if p.dims and const.value is not None:
                            const.value = shaped(const.value, const.ranges[: len(p.dims)])
        self.compare(groups)
        self.xsim_probes(groups)
        self.check_types()
        self.check_messages(groups)

    def check_selection(self) -> None:
        """The reader's sources of each view equal those abc.tcl's project read."""
        if self.project is None:
            return
        rows = [line.split("\t") for line in self.project.read_text().splitlines() if line.strip()]
        generated = {str(Path(g).resolve()) for g in self.generated}
        project = [(str(Path(r[0]).resolve()), r[1].split() if len(r) > 1 else []) for r in rows]
        project = [(p, used) for p, used in project if p not in generated]
        for view in reader.VIEWS:
            mine = [str(s.path) for s in reader.sources(self.module, view) if s.kind != "xdc"]
            theirs = [p for p, used in project if view in used]
            if sorted(mine) != sorted(theirs):
                diff = sorted(set(mine) ^ set(theirs))
                self.faults.add(
                    ("selection", view),
                    f"the reader selects {len(mine)} sources, abc.tcl's project {len(theirs)}; they differ in {', '.join(Path(p).name for p in diff)}",
                )
            else:
                self.note(
                    f"the reader's {view} sources equal abc.tcl's: {', '.join(Path(p).name for p in mine)}"
                )

    # -- comparison of the readings with the facts

    def compare(self, groups) -> None:
        facts = self.facts
        declared = {p.name: p for p in facts.params}
        for sel_name, invs in self.inventories.items():
            for case_name, inv in invs.items():
                case = next(c for c in facts.cases if c.name == case_name)
                at = f"{sel_name} case {case_name}"
                self.compare_pins(inv, case, at)
                values = {
                    p.name: inv.constants[p.name].value
                    for p in facts.params
                    if p.name in inv.constants
                    and isinstance(inv.constants[p.name].value, int)
                    and p.type in ("int unsigned", "int", "bit", "logic")
                    and not p.dims
                }
                for p in facts.params:
                    self.compare_param(p, inv, case, at, values)
                for name in sorted(inv.constants):
                    if name not in declared:
                        self.listed.setdefault(name, set()).add(sel_name)

    def compare_pins(self, inv: Inventory, case: "reader.Case", at: str) -> None:
        """The tools' pins against the pins the facts declare, both ways: each pin listed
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
        for d in self.facts.declarations:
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
                        f"Vivado reads {name} {v.get(name)}, XSim {x.get(name)} (direction, bits) in {at}",
                        e.line if e else None,
                    )

    def compare_param(
        self, p: "reader.Param", inv: Inventory, case: "reader.Case", at: str, values
    ) -> None:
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
                    f"XSim reads ranges {list(c.ranges)} in {at}, the facts say {list(unpacked)} then {'the value' if packed is None else list(packed)}",
                )
        if c.vivado is not None:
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
        if p.type == "shortreal":
            want = _walk(want, real_bits)
        elif p.type in ("bit", "logic") and not p.dims and isinstance(want, tuple):
            inner = self.bound(p.packed[-1], values, inv)
            folded = 0
            for element in _elements(want):
                folded = (folded << inner) | element
            want = folded
        if c.value != want:
            self.faults.add(
                ("case", case.name),
                f"{p.name} reads {c.value!r} in {inv.selection}, the case gives {want!r}",
                case.line,
            )

    @staticmethod
    def bound(b: str, values: Mapping[str, int], inv: Inventory) -> int:
        if re.fullmatch(r"\d+", b):
            return int(b)
        if b in values:
            return values[b]
        return inv.evaluated[b]

    # -- types

    def check_types(self) -> None:
        """Each parameter's type is the one type its readings leave, read from the
        first case of a synthesis selection (Vivado's readings beside XSim's)."""
        chosen = sorted(self.inventories, key=lambda s: not s.startswith("synthesis"))
        if not chosen:
            return
        sel = chosen[0]
        case = next(iter(self.inventories[sel]))
        inv = self.inventories[sel][case]
        values = {n: c.value for n, c in inv.constants.items() if isinstance(c.value, int)}
        for p in self.facts.params:
            c = inv.constants.get(p.name)
            listed = c is not None and c.xsim is not None
            first = split_value(c.xsim) if listed else ""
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
                f"type of {p.name} in {sel} case {case}: $typename <{r['typename']}>, signed {r['signed']},"
                f" Vivado {r['vivado_type']}: {' or '.join(candidates) or 'no type'}"
            )
            if not ok or len(candidates) != 1:
                self.fault_param(
                    p.name,
                    f"stated {p.type}, but the tools' readings leave {' or '.join(candidates) or 'no type'} ($typename <{r['typename']}>, signed {r['signed']}, listed by XSim {listed}, Vivado {r['vivado_type']} {r['vivado']!r})",
                )

    # -- probes

    def base(self, groups, view: str | None = None) -> tuple[str, "reader.Case"] | None:
        """The first selection of a view (the first one at all where None) and its first
        case: what a probe moves one value of."""
        for key, cases in groups.items():
            if (view is None or key == view) and self.selections[key].name in self.inventories:
                return key, cases[0]
        return None

    def domains(self, p: "reader.Param") -> list[tuple[str, Any, str]]:
        """The probes of a parameter's domains: (view, value, the claim it tests)."""
        out = []
        views = self.facts.views
        if p.values:
            for v in views:
                out.append(
                    (
                        v,
                        outside(p, p.values),
                        f"outside -values {{{' '.join(reader.render(x) for x in p.values)}}}",
                    )
                )
        lows = {"int unsigned": 0, "int": -(2**31), "bit": 0, "logic": 0}
        highs = {"int unsigned": 2**32 - 1, "int": 2**31 - 1}
        if p.minimum is not None and p.minimum > lows.get(p.type, -math.inf):
            for v in views:
                out.append((v, p.minimum - 1, f"below -min {p.minimum}"))
        if p.maximum is not None and p.maximum < highs.get(p.type, math.inf):
            for v in views:
                out.append((v, p.maximum + 1, f"above -max {p.maximum}"))
        if p.synthesis:
            pool = [x for x in p.values if x not in p.synthesis]
            value = pool[0] if pool else outside(p, p.synthesis)
            out.append(
                (
                    "synthesis",
                    value,
                    f"outside -synthesis {{{' '.join(reader.render(x) for x in p.synthesis)}}}",
                )
            )
        return out

    def plan_vivado_probes(self, groups, probes, expected) -> None:
        """The probes Vivado runs: each domain in the synthesis view, each file a top
        refuses to miss."""
        found = self.base(groups, "synthesis")
        if found is None:
            return
        key, case = found
        for p in self.facts.params:
            for view, value, claim in self.domains(p):
                if view == "synthesis":
                    label = f"v_{p.name}_{len(probes[key])}"
                    probes[key][label] = {**case.texts, p.name: reader.render(value)}
                    expected[key][label] = (
                        "refused",
                        f"{p.name}={reader.render(value)} {claim}",
                        p.name,
                    )
            if p.missing == "refused":
                named = next(
                    (
                        c
                        for c in groups[key]
                        if isinstance(c.parameters.get(p.name), str) and c.parameters[p.name]
                    ),
                    None,
                )
                if named is None:
                    self.fault_param(
                        p.name,
                        "stated -missing refused, but no synthesis case names a file, so no probe shows it",
                    )
                    continue
                missing = "unstaged_" + named.parameters[p.name]
                label = f"v_{p.name}_missing"
                probes[key][label] = {**named.texts, p.name: reader.render(missing)}
                expected[key][label] = ("refused-file", missing, p.name)

    def vivado_probe_results(self, sel: Selection, designs: Mapping[str, Design], expected) -> None:
        for label, (kind, what, name) in expected.items():
            d = designs[label]
            severe = [x for x in d.lines if SEVERE.match(x)]
            if kind == "refused":
                self.note(
                    f"probe {what} in synthesis (Vivado): {'refused: ' + (severe[0] if severe else '') if not d.accepted else 'ACCEPTED'}"
                )
                if d.accepted:
                    self.fault_param(name, f"{what}, but Vivado's RTL elaboration accepts it")
            else:
                naming = [
                    x
                    for x in d.lines
                    if ("Synth 8-3302", what) in unopened_in(x)
                    or ("Synth 8-4445", what) in unopened_in(x)
                ]
                self.note(
                    f"probe {name}={what!r}, no file there, in synthesis (Vivado): {'ACCEPTED' if d.accepted else 'refused'}{': ' + naming[0] if naming else ''}"
                )
                if d.accepted:
                    self.fault_param(
                        name,
                        f"stated -missing refused, but {name}={what!r} with no file there is accepted",
                    )
                elif not naming:
                    self.fault_param(
                        name,
                        f"{name}={what!r} with no file there is refused, but no message names the file",
                    )

    def xsim_probes(self, groups) -> None:
        """The probes XSim runs: localparams overridden, defaults, parameters given by
        no case, domains in the simulation view, ties."""
        facts = self.facts
        found = self.base(groups)
        if found is None:
            return
        key, case = found
        sel = self.selections[key]
        given = dict(case.texts)
        # every listed constant the facts do not state is a localparam: overriding it is refused
        sources_done: set[tuple] = set()
        for skey, s in self.selections.items():
            ident = tuple(p for p, _ in s.sources)
            if ident in sources_done or s.name not in self.inventories:
                continue
            sources_done.add(ident)
            first = groups[skey][0]
            for name in sorted(n for n, sels in self.listed.items() if s.name in sels):
                ok, _, text = s.elaborate(f"local_{name}", {"probe": {**first.texts, name: "1"}})
                refused = not ok and LOCALPARAM in text
                self.note(
                    f"probe override of {name} in {s.name} (XSim): {'refused as a localparam' if refused else 'NOT refused as a localparam'}: {first_lines(text)}"
                )
                if not refused:
                    self.faults.add(
                        ("constant", name),
                        f"listed by the tools in {s.name}, not stated, and overriding it is not refused as a localparam",
                    )
        # without a default, omitting it is refused for want of a value
        for p in facts.params:
            if p.default:
                continue
            ok, _, text = sel.elaborate(
                f"omit_{p.name}", {"probe": {k: v for k, v in given.items() if k != p.name}}
            )
            refused = not ok and NO_VALUE in text and p.name in text
            self.note(
                f"probe {p.name} omitted in {sel.name} (XSim): {'refused for want of a value' if refused else 'NOT refused'}: {first_lines(text)}"
            )
            if not refused:
                self.fault_param(
                    p.name,
                    "stated without -default, but omitting it is not refused for want of a value",
                )
        # with a default no case leaves to it, omitting it (and what it shapes) is accepted
        for p in facts.params:
            if not p.default or any(p.name not in c.parameters for c in facts.cases):
                continue
            left = shaped_by(facts, p.name)
            ok, _, text = sel.elaborate(
                f"default_{p.name}", {"probe": {k: v for k, v in given.items() if k not in left}}
            )
            self.note(
                f"probe {p.name} left to its default in {sel.name} (XSim): {'accepted' if ok else 'REFUSED: ' + first_lines(text)}"
            )
            if not ok:
                self.fault_param(
                    p.name, "stated -default, but omitting it is refused: " + first_lines(text)
                )
        # given by no case: bound at the value the base case reads, accepted by name
        inv = self.inventories[sel.name][case.name]
        for p in facts.params:
            if any(p.name in c.parameters for c in facts.cases):
                continue
            c = inv.constants.get(p.name)
            if c is None or c.value is None:
                continue
            value = c.value
            if p.type == "shortreal":
                value = _walk(c.value, lambda bits: struct.unpack(">f", bytes.fromhex(bits))[0])
            ok, _, text = sel.elaborate(
                f"given_{p.name}", {"probe": {**given, p.name: reader.render(value)}}
            )
            self.note(
                f"probe {p.name} given at its default {reader.render(value)} in {sel.name} (XSim): {'accepted' if ok else 'REFUSED: ' + first_lines(text)}"
            )
            if not ok:
                self.fault_param(
                    p.name,
                    "given by no case, and binding it by name is refused: " + first_lines(text),
                )
        # domains in the simulation view: elaborated and simulated for a step
        sim = self.base(groups, "simulation")
        for p in facts.params:
            for view, value, claim in self.domains(p):
                if view != "simulation" or sim is None:
                    continue
                skey, scase = sim
                s = self.selections[skey]
                self.probes += 1
                ok, text = s.simulate(
                    f"domain_{p.name}_{self.probes}", {**scase.texts, p.name: reader.render(value)}
                )
                what = f"{p.name}={reader.render(value)} {claim}"
                self.note(
                    f"probe {what} in simulation (XSim): {'ACCEPTED' if ok else 'refused: ' + first_lines(text)}"
                )
                if ok:
                    self.fault_param(p.name, f"{what}, but XSim accepts it")
        # ties: moved alone, the top's own check refuses it in simulation
        tie = sim or found
        for p in facts.params:
            if not p.tied:
                continue
            skey, scase = tie
            s = self.selections[skey]
            ok, text = s.simulate(f"tie_{p.name}", {**scase.texts, p.name: reader.render(p.alone)})
            what = f"{p.name}={reader.render(p.alone)} alone, tied to {' '.join(p.tied)}"
            self.note(
                f"probe {what} in {s.name} (XSim): {'ACCEPTED' if ok else 'refused: ' + first_lines(text)}"
            )
            if ok:
                self.fault_param(p.name, f"{what}, but the top accepts it")

    # -- Vivado's messages in the cases' designs

    def check_messages(self, groups) -> None:
        """In each case's design: a width mismatch (Synth 8-689) at the binding to the top
        fails, one inside it unless a mismatch names it; every unopened file is one a
        parameter stated -opens names there, by its value; every other message of
        critical-warning or error severity fails. Each parameter whose top ignores a
        missing file has such a case; each mismatch stated is shown by some case."""
        facts = self.facts
        shown: set[int] = set()
        witnessed: dict[str, list[str]] = {}
        unrefused: dict[tuple[str, str], list[str]] = {}
        for key, cases in groups.items():
            sel = self.selections[key]
            designs = self.designs.get(sel.name)
            if designs is None:
                continue
            for c in cases:
                d = designs[c.name]
                values = {}
                inv = self.inventories.get(sel.name, {}).get(c.name)
                if inv is not None:
                    values = {n: k.value for n, k in inv.constants.items()}
                values.update(c.parameters)
                for line in d.lines:
                    if f"[{MISMATCH}]" in line:
                        self.classify_mismatch(line, c, sel, shown)
                        continue
                    opened = unopened_in(line)
                    if opened:
                        for message, file in opened:
                            by = [
                                p
                                for p in facts.params
                                if p.opens
                                and isinstance(values.get(p.name), str)
                                and values[p.name]
                                and file is not None
                                and (
                                    file == values[p.name]
                                    if p.opens == "file"
                                    else file.startswith(values[p.name])
                                )
                            ]
                            if not by:
                                self.faults.add(
                                    ("file", file or "?"),
                                    f"[{message}] in case {c.name} ({sel.name}): no parameter stated -opens names it there",
                                )
                            for p in by:
                                if p.missing == "refused":
                                    unrefused.setdefault((p.name, c.name), []).append(file)
                                else:
                                    witnessed.setdefault(p.name, []).append(f"{c.name} ({file})")
                        continue
                    hit = SEVERE.match(line)
                    if hit and d.accepted:
                        self.faults.add(
                            ("case", c.name),
                            f"a message of {hit.group(1).lower()} severity in {sel.name}: {line.strip()}",
                            c.line,
                        )
        for (name, case), files in unrefused.items():
            self.fault_param(
                name,
                f"stated -missing refused, but case {case} elaborates without {', '.join(files)}",
            )
        for p in facts.params:
            if p.missing == "ignored":
                if p.name in witnessed:
                    self.note(
                        f"{p.name}'s missing file ignored, as case {witnessed[p.name][0]} shows"
                    )
                elif "synthesis" in groups:
                    self.fault_param(
                        p.name,
                        "stated -missing ignored, but no synthesis case names a file that is not there and shows the tool's message",
                    )
        for i, m in enumerate(facts.mismatches):
            if i not in shown:
                self.faults.add(
                    ("mismatch", m.module, m.port),
                    "stated, but no case's design shows it at its sites",
                    m.line,
                )
            else:
                self.note(f"mismatch {m.module}.{m.port} shown at its sites, as stated")

    def classify_mismatch(
        self, line: str, case: "reader.Case", sel: Selection, shown: set[int]
    ) -> None:
        hit = re.search(
            r"port connection '([^']+)' does not match port width \([^)]*\) of module '([^']+)'",
            line,
        )
        site = re.search(r"\[([^\[\]]+):(\d+)\]\s*$", line)
        port, module = (hit.group(1), hit.group(2)) if hit else ("?", "?")
        if module == self.facts.top:
            self.faults.add(
                ("case", case.name),
                f"a width mismatch at its binding to the top in {sel.name}: {line.strip()}",
                case.line,
            )
            return
        for i, m in enumerate(self.facts.mismatches):
            if (
                (m.module, m.port) == (module, port)
                and site
                and any(
                    (site.group(1) == f or site.group(1).endswith("/" + f))
                    and int(site.group(2)) == n
                    for f, n in m.sites
                )
            ):
                shown.add(i)
                return
        self.faults.add(
            ("mismatch", module, port),
            f"a width mismatch no mismatch states, in case {case.name} ({sel.name}): {line.strip()}",
        )

    # -- the report

    def finish(self) -> list[str]:
        report = self.notes + self.faults.report(self.facts)
        (self.work / "facts.log").write_text("\n".join(report) + "\n")
        (self.work / "readings.json").write_text(
            json.dumps(
                {
                    sel: {
                        case: {
                            "pins": {n: [p.direction, p.ranges] for n, p in inv.pins.items()},
                            "vivado_pins": None
                            if inv.vivado_pins is None
                            else {n: [p.direction, p.ranges] for n, p in inv.vivado_pins.items()},
                            "constants": {
                                n: [
                                    c.xsim,
                                    c.ranges,
                                    c.vivado,
                                    c.vivado_type,
                                    c.given,
                                    c.exact,
                                    c.value,
                                ]
                                for n, c in inv.constants.items()
                            },
                            "typenames": inv.typenames,
                            "signed": inv.signed,
                            "evaluated": inv.evaluated,
                        }
                        for case, inv in invs.items()
                    }
                    for sel, invs in self.inventories.items()
                },
                indent=1,
                sort_keys=True,
                default=list,
            )
            + "\n"
        )
        return report


def main(argv: list[str]) -> int:
    usage = __doc__.split("Usage: ")[1]
    if len(argv) < 3 or argv[0] != "check":
        print(usage, file=sys.stderr)
        return 2
    module, work, rest = argv[1], Path(argv[2]).resolve(), argv[3:]
    part, project, generated = None, None, []
    while rest:
        if len(rest) < 2 or rest[0] not in ("--part", "--project", "--generated"):
            print(usage, file=sys.stderr)
            return 2
        if rest[0] == "--part":
            part = rest[1]
        elif rest[0] == "--project":
            project = Path(rest[1])
        else:
            generated.append(rest[1])
        rest = rest[2:]
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    try:
        check = Check(module, work, part, project, generated)
        check.run()
    except (ValueError, OSError) as error:
        print(f"Error: facts of {module}: {error}")
        return 0
    for line in check.finish():
        print(line)
    errors = len(check.faults.found)
    print(f"abc: facts {check.facts.top}: {errors} fact{'s' if errors != 1 else ''} contradicted")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
