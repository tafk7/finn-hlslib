#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas B. Preußer <thomas.preusser@amd.com>
# @author	Thomas Keller <github@tafk.dev>
"""Reader of .abc build configurations, for tools that need a module's sources
without Vivado (e.g. the FINN compiler assembling an IP's file list).

It follows `abc.tcl`: `import` sources a dependency's .abc once, depth first and in
order, so a module's sources come after those of everything it imports. `@group/mod`
anchors at the rtl/ root, bare names resolve against the importing module, and a
`:` takes the preceding path as the prefix of the names after it. The test
directives (`setup_tb`, `setup_netlist_tb`, `setup_top`, `config`, `part`, `generate`, `sim_option`,
`require_result`) contribute no sources; `configs()` reads the `config` ones.

A constraint keeps what its `read_xdc` states: the steps it serves and the module it
is scoped to, as `abc.tcl` passes them to Vivado's `-ref`: the reading module, the
one `-ref <module>` names, or none under `-top`. A `read_xdc --` hands its arguments
to Vivado unread, so the reader refuses it, naming the file and line.

`view simulation`, before a module's reads, makes its sources simulation-only, as
`abc.tcl` keeps them out of synthesis and implementation; the synthesis view of a
closure leaves them out.

`components()` returns the packaged IPs a closure declares with `component <dir>
<vlnv>`: an integrator adds each directory to its IP repositories and
instantiates the VLNV.

`opens beside|listed <file>...` marks sources the module has read as opening data
files by name: the tool finds a bare name beside the source (VHDL file I/O) or
among the synthesis sources (listed, Verilog `$readmem`).

`facts()` reads the facts of a canonical top, `<top>.facts` beside its .abc in the
same command syntax: the parameters an instantiator may bind (`param`), the pins the
canonical convention does not fix (`pin`, `stream`), the cases at which the tools
elaborate the top (`case`) and the width mismatches inside it that are intended
(`mismatch`). Values are SystemVerilog literals (`literal()`, `render()`). Builds do
not read them; `./run_tests.sh facts <group>/<top>` holds them to the tools.

Usage: abc_reader.py files [--view synthesis|simulation] <group>/<module>
       (prints the sources, one per line; all of them without --view)
"""

import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent

VIEWS = ("synthesis", "simulation")

_TEST_DIRECTIVES = {
    "setup_tb",
    "setup_netlist_tb",
    "setup_top",
    "part",
    "generate",
    "sim_option",
    "require_result",
}

_ABC_DIRECTIVES = _TEST_DIRECTIVES | {
    "import",
    "read_sv",
    "read_vhdl",
    "read_xdc",
    "view",
    "opens",
    "component",
    "config",
}


@dataclass(frozen=True)
class Source:
    """A source file of a module and how it is read: sv, vhdl2019 or xdc.

    A constraint (xdc) also carries the steps it is used in, synthesis and
    implementation unless `read_xdc` names one, and `ref`, the module it is scoped
    to (the module whose .abc reads it, or the one `-ref` names), None under `-top`.
    A source of a module with `view simulation` is `simulation_only`. A source that
    opens data files by name says where the tool finds them, `opens` `beside` or
    `listed`.
    """

    path: Path
    kind: str
    steps: tuple[str, ...] = ()
    ref: str | None = None
    simulation_only: bool = False
    opens: str | None = None


def _words(text: str, line: int = 1) -> list[tuple[int, list[str]]]:
    """Split an .abc file into commands of words: whitespace-separated, `{...}`
    (nesting) and `"..."` groups, `#` comments at command start, `\\` continuation.
    Each command comes with the line it starts on, counted from `line`."""
    commands: list[tuple[int, list[str]]] = []
    words: list[str] = []
    start = line
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if not words:
            start = line
        if c == "\\" and i + 1 < n and text[i + 1] == "\n":
            line += 1
            i += 2
        elif c in " \t":
            i += 1
        elif c in "\n;":
            if words:
                commands.append((start, words))
                words = []
            line += c == "\n"
            i += 1
        elif c == "#" and not words:
            while i < n and text[i] != "\n":
                i += 1
        elif c == "{":
            depth, j = 1, i + 1
            while j < n and depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            if depth:
                raise ValueError(f"unbalanced braces from line {line}")
            words.append(text[i + 1 : j - 1])
            line += text.count("\n", i, j)
            i = j
        elif c == '"':
            j = text.index('"', i + 1)
            words.append(text[i + 1 : j])
            line += text.count("\n", i, j)
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in " \t\n;":
                j += 1
            words.append(text[i:j])
            i = j
    if words:
        commands.append((start, words))
    return commands


def _resolve(base: Path, args: list[str]) -> list[Path]:
    """Dependency paths of an `import`, as abc.tcl's `resolve`."""
    deps: list[Path] = []
    prefix: Path = base
    for dep in args:
        if dep == ":":
            prefix = deps.pop()
        elif dep.startswith("@"):
            deps.append((ROOT / dep[1:]).resolve())
        else:
            deps.append((prefix / dep).resolve())
    return deps


def _abc_file(dep: Path) -> Path:
    path = dep.parent / (os.path.splitext(dep.name)[0] + ".abc")
    if not path.is_file():
        raise FileNotFoundError(f"abc: cannot resolve import: {path} does not exist")
    return path


@dataclass
class _Frame:
    """A module's .abc as it is read: the module (the `ref` of abc.tcl), its view
    and the files it has read."""

    abc: Path
    top: bool
    view: str | None = None
    reads: list[Path] = field(default_factory=list)

    @property
    def here(self) -> Path:
        return self.abc.parent

    @property
    def ref(self) -> str:
        return os.path.splitext(self.abc.name)[0]


@dataclass
class _Closure:
    """What the reading of a module and its imports collects."""

    seen: set[Path]
    sources: list[Source] = field(default_factory=list)
    configs: dict[str, str] = field(default_factory=dict)
    components: list[tuple[Path, str]] = field(default_factory=list)


def _xdc(frame: _Frame, args: list[str], where: str) -> list[Source]:
    """The constraints of a `read_xdc`, with the qualifiers abc.tcl gives them."""
    if frame.view:
        raise ValueError(f"{where}: read_xdc: a simulation-only module reads no constraints")
    steps: tuple[str, ...] = ("synthesis", "implementation")
    scope: str | None = frame.ref
    scoped = None
    while args and args[0] in ("-top", "-ref", "synth", "impl"):
        qualifier, *args = args
        if qualifier in ("-top", "-ref"):
            if scoped:
                raise ValueError(f"{where}: read_xdc: {scoped} and {qualifier} together")
            scoped = qualifier
            if qualifier == "-top":
                scope = None
            elif not args or args[0].startswith("-"):
                raise ValueError(f"{where}: read_xdc: -ref takes a module")
            else:
                scope, *args = args
        else:
            steps = ("synthesis",) if qualifier == "synth" else ("implementation",)
    for a in args:
        if a.startswith("-"):
            raise ValueError(
                f"{where}: read_xdc {a}: Vivado's own arguments, which the reader cannot interpret"
            )
    return [Source((frame.here / f).resolve(), "xdc", steps, scope) for f in args]


def _read(abc: Path, closure: _Closure, top: bool) -> None:
    frame = _Frame(abc, top)
    for line, (cmd, *args) in _words(abc.read_text()):
        where = f"{abc}:{line}"
        if cmd == "import":
            for dep in _resolve(frame.here, args):
                if dep not in closure.seen:
                    closure.seen.add(dep)
                    _read(_abc_file(dep), closure, False)
        elif cmd in ("read_sv", "read_vhdl"):
            kind = "sv" if cmd == "read_sv" else "vhdl2019"
            read = [Source((frame.here / f).resolve(), kind) for f in args]
            if frame.view:
                read = [replace(s, simulation_only=True) for s in read]
            closure.sources.extend(read)
            frame.reads.extend(s.path for s in read)
        elif cmd == "read_xdc":
            read = _xdc(frame, args, where)
            closure.sources.extend(read)
            frame.reads.extend(s.path for s in read)
        elif cmd == "view":
            if args != ["simulation"]:
                raise ValueError(f"{where}: unknown view {' '.join(args)}")
            if frame.reads:
                raise ValueError(f"{where}: view simulation follows the module's reads")
            frame.view = args[0]
        elif cmd == "opens":
            if not args or args[0] not in ("beside", "listed"):
                raise ValueError(f"{where}: opens takes beside or listed, then files")
            for f in args[1:]:
                path = (frame.here / f).resolve()
                if path not in frame.reads:
                    raise ValueError(f"{where}: opens {f}, which the module does not read")
                i = max(i for i, s in enumerate(closure.sources) if s.path == path)
                closure.sources[i] = replace(closure.sources[i], opens=args[0])
        elif cmd == "component":
            if len(args) != 2 or len(args[1].split(":")) != 4:
                raise ValueError(f"{where}: component takes a directory and a VLNV")
            closure.components.append(((frame.here / args[0]).resolve(), args[1]))
        elif cmd == "config":
            if frame.top:
                closure.configs[args[0]] = args[1]  # the testbench generics
        elif cmd in _FACTS_DIRECTIVES:
            raise ValueError(f"{where}: {cmd} is a directive of a .facts file, not of an .abc")
        elif cmd not in _TEST_DIRECTIVES:
            raise ValueError(f"{where}: unknown directive {cmd}")


def _closure(module: str) -> _Closure:
    top = (ROOT / module).resolve()
    closure = _Closure({top})
    _read(_abc_file(top), closure, True)
    return closure


def sources(module: str, view: str | None = None) -> list[Source]:
    """The sources of `module` (`<group>/<name>`), its dependencies' first: all of
    them, or those of a view, `synthesis` (without the simulation-only sources) or
    `simulation`."""
    if view is not None and view not in VIEWS:
        raise ValueError(f"unknown view {view}, not one of {', '.join(VIEWS)}")
    found = _closure(module).sources
    return [s for s in found if not (view == "synthesis" and s.simulation_only)]


def components(module: str) -> list[tuple[Path, str]]:
    """The packaged IPs of `module`'s closure: (directory, VLNV), dependencies' first."""
    return _closure(module).components


def configs(module: str) -> dict[str, str]:
    """The named test configurations of `module` and their testbench generics."""
    return _closure(module).configs


# Facts: the checked tables of a canonical top, `<top>.facts` beside its .abc

#: the types a top's parameter is declared with (`untyped`: declared without one)
TYPES = ("int unsigned", "int", "bit", "logic", "shortreal", "string", "untyped")
_INTEGRAL = ("int unsigned", "int", "bit", "logic")
#: the range of each integral type of fixed width
_RANGES = {"int unsigned": (0, 2**32 - 1), "int": (-(2**31), 2**31 - 1)}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_FACTS_DIRECTIVES = {"param", "pin", "stream", "case", "mismatch"}

#: a parameter's value: an integer, a real, a string, or an array of values
Value = int | float | str | tuple


@dataclass(frozen=True)
class Param:
    """A parameter of a top that an instantiator may bind (`param`): its type, the
    packed (`bit`, `logic`) and unpacked extents of an array, whether the top gives
    it a default, and the values the top accepts where fewer than its type holds:
    `values`, a fixed domain; `minimum`, `maximum`, bounds; `synthesis`, the values
    synthesis accepts where they are fewer. `tied` names the parameters the top ties
    it to by its own check, which refuses it moved to `alone`. A parameter naming
    files the top opens says how (`opens`: `file`, the name, or `prefix`, the
    beginning of the names) and what the top does where one is missing (`missing`:
    `ignored` or `refused`)."""

    name: str
    type: str
    line: int
    packed: tuple[str, ...] = ()
    dims: tuple[str, ...] = ()
    default: bool = False
    values: tuple[Value, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    synthesis: tuple[Value, ...] = ()
    tied: tuple[str, ...] = ()
    alone: Value | None = None
    opens: str | None = None
    missing: str | None = None


@dataclass(frozen=True)
class Pin:
    """A pin the canonical convention does not fix (`pin`): its direction, the clock
    it is synchronous to, and the value an instantiator ties an unused input to."""

    name: str
    direction: str
    line: int
    clock: str | None = None
    tie: int | None = None


@dataclass(frozen=True)
class Stream:
    """An AXI stream outside the canonical names (`stream`): its pins are
    `<prefix>_tdata`, `_tvalid`, `_tready`, with `_tlast`, `_tkeep`."""

    prefix: str
    role: str
    line: int
    clock: str | None = None


@dataclass(frozen=True)
class Case:
    """Values at which the check elaborates the top (`case`), in its views, at a
    part, with the widths it expects of pins."""

    name: str
    parameters: dict[str, Value]
    line: int
    views: tuple[str, ...] = VIEWS
    part: str | None = None
    widths: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Mismatch:
    """A connection inside the top whose two ends differ in width (`mismatch`): the
    instantiated module, its port, the sites (file, line) and why it is intended."""

    module: str
    port: str
    sites: tuple[tuple[str, int], ...]
    reason: str
    line: int


@dataclass(frozen=True)
class Facts:
    """The facts file of a canonical top."""

    top: str
    path: Path
    params: tuple[Param, ...]
    pins: tuple[Pin, ...]
    streams: tuple[Stream, ...]
    cases: tuple[Case, ...]
    mismatches: tuple[Mismatch, ...]

    def param(self, name: str) -> Param | None:
        return next((p for p in self.params if p.name == name), None)

    @property
    def views(self) -> tuple[str, ...]:
        """The views the cases are taken in."""
        return tuple(v for v in VIEWS if any(v in c.views for c in self.cases))


def _items(text: str) -> list[str]:
    """A list's items: separated by blanks outside a string literal and outside
    braces, so that `'{1, 2}` and `"a b"` stay whole."""
    items: list[str] = []
    depth, quoted, start = 0, False, None
    i = 0
    while i < len(text):
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif c in " \t\n" and depth == 0:
            if start is not None:
                items.append(text[start:i])
                start = None
            i += 1
            continue
        if start is None:
            start = i
        i += 1
    if quoted or depth:
        raise ValueError(f"unbalanced list: {text}")
    if start is not None:
        items.append(text[start:])
    return items


_BASED = re.compile(r"(?:\d+)?'[sS]?([bBoOdDhH])([0-9a-fA-F_]+)")
_REAL = re.compile(r"-?\d+(?:\.\d+(?:[eE][-+]?\d+)?|[eE][-+]?\d+)")


def literal(text: str) -> Value:
    """A SystemVerilog literal as a value: a decimal or based integer, a real, a
    string, or an assignment pattern `'{...}` of literals (a tuple)."""
    text = text.strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    based = _BASED.fullmatch(text)
    if based:
        return int(
            based.group(2).replace("_", ""),
            {"b": 2, "o": 8, "d": 10, "h": 16}[based.group(1).lower()],
        )
    if _REAL.fullmatch(text):
        return float(text)
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return re.sub(r"\\(.)", r"\1", text[1:-1])
    if text.startswith("'{") and text.endswith("}"):
        inner, items, depth, quoted, start = text[2:-1], [], 0, False, 0
        for i, c in enumerate(inner):
            if quoted:
                quoted = not (c == '"' and inner[i - 1] != "\\")
            elif c == '"':
                quoted = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            elif c == "," and depth == 0:
                items.append(inner[start:i])
                start = i + 1
        items.append(inner[start:])
        return tuple(literal(t) for t in items)
    raise ValueError(f'{text}: not a literal (an integer, a real, a "string" or \'{{...}})')


def render(value: Value) -> str:
    """A value as SystemVerilog text: an integer, a real, a string literal or an
    assignment pattern, nested."""
    if isinstance(value, bool):
        raise TypeError("no boolean values: state 0 or 1")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = repr(value)
        return text if any(c in text for c in ".en") else text + ".0"
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return "'{" + ", ".join(render(v) for v in value) + "}"


def _flat(value: Value) -> list:
    return [e for v in value for e in _flat(v)] if isinstance(value, tuple) else [value]


def _of_type(param: Param, value: Value) -> bool:
    """Whether each element of a value is one of the parameter's type."""
    for v in _flat(value):
        if param.type in _INTEGRAL and not isinstance(v, int):
            return False
        if param.type in _RANGES and not _RANGES[param.type][0] <= v <= _RANGES[param.type][1]:
            return False
        if param.type in ("bit", "logic") and v < 0:
            return False
        if param.type == "shortreal" and not isinstance(v, (int, float)):
            return False
        if param.type == "string" and not isinstance(v, str):
            return False
    return True


def _options(
    args: list[str], flags: set[str], valued: set[str], where: str
) -> dict[str, str | bool]:
    """A command's `-flag` and `-option value` words."""
    out: dict[str, str | bool] = {}
    while args:
        key, *args = args
        name = key[1:]
        if name in out:
            raise ValueError(f"{where}: {key} given twice")
        if name in flags:
            out[name] = True
        elif name in valued and args:
            out[name], *args = args
        else:
            raise ValueError(f"{where}: unknown option {key}")
    return out


def _param(args: list[str], line: int, where: str) -> Param:
    if len(args) < 2 or not _IDENT.fullmatch(args[0]):
        raise ValueError(f"{where}: param takes a name, a type and options")
    name, kind, *rest = args
    kind = " ".join(kind.split())
    if kind not in TYPES:
        raise ValueError(f"{where}: param {name}: type {kind} is none of {', '.join(TYPES)}")
    o = _options(
        rest,
        {"default"},
        {
            "packed",
            "dims",
            "values",
            "min",
            "max",
            "synthesis",
            "tied",
            "alone",
            "opens",
            "missing",
        },
        where,
    )
    p = Param(
        name,
        kind,
        line,
        packed=tuple(_items(o.get("packed", ""))),
        dims=tuple(_items(o.get("dims", ""))),
        default="default" in o,
        values=tuple(literal(v) for v in _items(o.get("values", ""))),
        minimum=int(o["min"]) if "min" in o else None,
        maximum=int(o["max"]) if "max" in o else None,
        synthesis=tuple(literal(v) for v in _items(o.get("synthesis", ""))),
        tied=tuple(_items(o.get("tied", ""))),
        alone=literal(o["alone"]) if "alone" in o else None,
        opens=o.get("opens"),
        missing=o.get("missing"),
    )
    at = f"{where}: param {name}"
    if p.packed and p.type not in ("bit", "logic"):
        raise ValueError(f"{at}: -packed is for a bit or logic vector")
    if (p.minimum is not None or p.maximum is not None) and p.type not in _INTEGRAL:
        raise ValueError(f"{at}: -min and -max bound an integral type")
    for v in p.values + p.synthesis + (() if p.alone is None else (p.alone,)):
        if not _of_type(p, v):
            raise ValueError(f"{at}: {render(v)} is no value of {p.type}")
    if p.values and p.synthesis and not set(p.synthesis) <= set(p.values):
        raise ValueError(f"{at}: -synthesis names values outside -values")
    if bool(p.tied) != (p.alone is not None):
        raise ValueError(f"{at}: -tied and -alone go together")
    if (p.opens is None) != (p.missing is None):
        raise ValueError(f"{at}: -opens and -missing go together")
    if p.opens is not None:
        if p.opens not in ("file", "prefix") or p.missing not in ("ignored", "refused"):
            raise ValueError(f"{at}: -opens file|prefix -missing ignored|refused")
        if p.type not in ("string", "untyped"):
            raise ValueError(f"{at}: a parameter that names files is a string or untyped")
    return p


def _within(p: Param, value: Value, synthesis: bool) -> bool:
    """Whether a value lies in the parameter's stated domain (of synthesis)."""
    if p.values and value not in p.values:
        return False
    if synthesis and p.synthesis and value not in p.synthesis:
        return False
    return all(
        (p.minimum is None or v >= p.minimum) and (p.maximum is None or v <= p.maximum)
        for v in _flat(value)
        if isinstance(v, int)
    )


def facts(module: str) -> Facts:
    """The facts of the canonical top `module` (`<group>/<top>`), from `<top>.facts`
    beside its .abc. Values are SystemVerilog literals (`literal()`)."""
    abc = _abc_file((ROOT / module).resolve())
    path = abc.with_suffix(".facts")
    if not path.is_file():
        raise FileNotFoundError(f"{module}: no facts file {path}")
    params: list[Param] = []
    pins: list[Pin] = []
    streams: list[Stream] = []
    cases: dict[str, Case] = {}
    mismatches: list[Mismatch] = []
    for line, (cmd, *args) in _words(path.read_text()):
        where = f"{path}:{line}"
        if cmd == "param":
            p = _param(args, line, where)
            if any(q.name == p.name for q in params):
                raise ValueError(f"{where}: param {p.name} stated twice")
            params.append(p)
        elif cmd == "pin":
            if len(args) < 2 or args[1] not in ("in", "out"):
                raise ValueError(f"{where}: pin takes a name, in or out, and options")
            o = _options(args[2:], set(), {"clock", "tie"}, where)
            if "tie" in o and args[1] != "in":
                raise ValueError(f"{where}: pin {args[0]}: -tie is an input's")
            tie = literal(o["tie"]) if "tie" in o else None
            if tie is not None and not isinstance(tie, int):
                raise ValueError(f"{where}: pin {args[0]}: -tie takes an integer")
            pins.append(Pin(args[0], args[1], line, o.get("clock"), tie))
        elif cmd == "stream":
            if len(args) < 2 or args[1] not in ("receiver", "transmitter"):
                raise ValueError(
                    f"{where}: stream takes a prefix, receiver or transmitter, and options"
                )
            o = _options(args[2:], set(), {"clock"}, where)
            streams.append(Stream(args[0], args[1], line, o.get("clock")))
        elif cmd == "case":
            if len(args) < 2 or not _IDENT.fullmatch(args[0]) or args[0] in cases:
                raise ValueError(f"{where}: case takes a new name, its values and options")
            name, given, *rest = args
            o = _options(rest, set(), {"from", "omit", "views", "part", "widths"}, where)
            base = cases.get(o["from"]) if "from" in o else None
            if "from" in o and base is None:
                raise ValueError(f"{where}: case {name}: -from {o['from']}, no case before it")
            values = dict(base.parameters) if base else {}
            for key in _items(o.get("omit", "")):
                if values.pop(key, None) is None:
                    raise ValueError(f"{where}: case {name}: -omit {key}, which it is not given")
            for item in _items(given):
                key, eq, text = item.partition("=")
                if not eq or not _IDENT.fullmatch(key):
                    raise ValueError(f"{where}: case {name}: {item} is no NAME=value")
                values[key] = literal(text)
            views = tuple(_items(o["views"])) if "views" in o else (base.views if base else VIEWS)
            if not views or not set(views) <= set(VIEWS):
                raise ValueError(f"{where}: case {name}: -views among {' '.join(VIEWS)}")
            widths: dict[str, int] = {}
            for item in _items(o.get("widths", "")):
                pin, eq, bits = item.partition("=")
                if not eq or not bits.isdigit() or int(bits) < 1:
                    raise ValueError(f"{where}: case {name}: {item} is no pin=bits")
                widths[pin] = int(bits)
            cases[name] = Case(
                name,
                values,
                line,
                tuple(v for v in VIEWS if v in views),
                o.get("part", base.part if base else None),
                widths,
            )
        elif cmd == "mismatch":
            if len(args) != 4:
                raise ValueError(
                    f"{where}: mismatch takes a module, a port, its sites and a reason"
                )
            sites = []
            for site in _items(args[2]):
                file, _, number = site.rpartition(":")
                if not file or not number.isdigit():
                    raise ValueError(f"{where}: mismatch: {site} is no file:line")
                sites.append((file, int(number)))
            mismatches.append(Mismatch(args[0], args[1], tuple(sites), args[3], line))
        elif cmd in _ABC_DIRECTIVES:
            raise ValueError(f"{where}: {cmd} is a directive of an .abc file, not of facts")
        else:
            raise ValueError(f"{where}: unknown facts directive {cmd}")
    names = {p.name for p in params}
    for p in params:
        where = f"{path}:{p.line}: param {p.name}"
        for extent in p.packed + p.dims:
            if _IDENT.fullmatch(extent) and extent not in names:
                raise ValueError(f"{where}: extent {extent} names no stated parameter")
        if p.name in p.tied or not set(p.tied) <= names:
            raise ValueError(f"{where}: -tied names other stated parameters")
    if not cases:
        raise ValueError(f"{path}: no case")
    for c in cases.values():
        where = f"{path}:{c.line}: case {c.name}"
        for key, value in c.parameters.items():
            p = next((q for q in params if q.name == key), None)
            if p is None:
                raise ValueError(f"{where}: {key} is no stated parameter")
            if not _of_type(p, value):
                raise ValueError(f"{where}: {key}={render(value)} is no value of {p.type}")
            if not _within(p, value, "synthesis" in c.views):
                raise ValueError(f"{where}: {key}={render(value)} lies outside its stated domain")
        for p in params:
            if not p.default and p.name not in c.parameters:
                raise ValueError(f"{where}: omits {p.name}, which has no default")
    return Facts(
        abc.stem,
        path,
        tuple(params),
        tuple(pins),
        tuple(streams),
        tuple(cases.values()),
        tuple(mismatches),
    )


def _main(argv: list[str]) -> None:
    usage = __doc__.split("Usage: ")[1]
    view = None
    if argv[1:2] == ["--view"] and len(argv) == 4:
        view, argv = argv[2], argv[:1] + argv[3:]
    if len(argv) != 2 or argv[0] != "files" or (view is not None and view not in VIEWS):
        sys.exit(usage)
    for s in sources(argv[1], view):
        print(s.path)


if __name__ == "__main__":
    _main(sys.argv[1:])
