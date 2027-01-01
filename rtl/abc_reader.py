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

`import -option <name> <dep>...` imports modules only the instances that select the
option need. A build takes every option, and so does the reader unless its caller names
a selection: `sources(module, options=())` takes none, `options=("name", ...)` those
named. An import under an option not taken is skipped, its dependencies not visited, so
a later plain import reads them there. Each name of a selection must be reached, on an
`import -option` line of a module the selection reads; `options()` lists the names of a
closure, `selection()` the names a selection takes.

`components()` returns the packaged IPs a closure declares with `component <dir>
<vlnv>`: an integrator adds each directory to its IP repositories and
instantiates the VLNV.

`procedures()` returns the Tcl files a closure declares with `procedures <file>...`:
procedures with which an integrator builds a module's surroundings (a block design).
A module's files follow those of everything it imports, wherever its `procedures` line
stands, each once. A build sources none of them.

`opens beside|listed <file>...` marks sources the module has read as opening data
files by name: the tool finds a bare name beside the source (VHDL file I/O) or
among the synthesis sources (listed, Verilog `$readmem`).

`interface()` reads the interface of a canonical top, `<top>.interface` beside its .abc:
what whoever instantiates it binds, connects and waits for. In the .abc's command syntax,
read by a parser of its own, it states the parameters an instantiator may bind (`param`),
every pin, by a line per clock, reset, stream and bus and one per side-band pin (`clock`,
`reset`, `stream`, `axilite`, `aximm`, `pin`), the guards of the top the format cannot
state (`unstated`) and how long it must be held in reset (`reset_edges`). A top without a
`clock` line is declared clockless: its streams and pins name no clock, and it has no
reset, bus or `-clock`. A packaged IP, whose component file states its pins, has an
interface file of its `reset_edges` line alone. `unused()` gives the value of each input
nothing drives, as those lines state it; `reset_edges()` the edges a binding needs under
reset.

`cases()` reads what the check holds that interface to, `<top>.cases` beside it, in the
same syntax: the cases at which the tools elaborate the top (`case`), the ties between its
parameters at named values (`tie`) and the width mismatches inside it that are intended
(`mismatch`). A case's values are name and braced-value pairs, each a SystemVerilog
literal (`literal()`, `render()`); a braced word is taken verbatim. Where the top's closure
declares options, each case states its selection, `-options {...}` or inherited by
`-from`. A case with `-refused` (and `-mentions <NAME>`) or `-lacks {<unit> ...}` is one the
tools must refuse, the one change from its accepted parent `-from` names: one parameter
moved, or an option withheld, each tool of its `-tools` in each of its views. A top has an
accepted case in each of its views, a packaged IP no case and no such file.
`./run_tests.sh interface <group>/<top>` witnesses both files with the tools. No build and
no instantiator reads the cases.

The reader refuses a description with a `Refusal` (a missing file with `NotFound`),
whose message names the file and line, the module or the argument at fault; the
command line prints such a refusal alone, and any other error with its traceback. A
selection of options is checked before it is read: a string is no selection.

Usage: abc_reader.py files [--view synthesis|simulation] [--options <name>,...] <group>/<module>
       (prints the sources, one per line; all of them without --view, with every
       option without --options, none with --options '')
       abc_reader.py options <group>/<module>
       (prints the options of the module's closure, one per line)
       abc_reader.py procedures [--options <name>,...] <group>/<module>
       (prints the procedure files of the module's closure, one per line)
"""

import argparse
import os
import re
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parent

VIEWS = ("synthesis", "simulation")

#: the kind of source each read gives, as `abc.tcl` reads it
_KINDS = {"read_sv": "sv", "read_v": "verilog", "read_vhdl": "vhdl2019"}

#: the name of an option, as `abc.tcl` accepts it
_OPTION = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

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
    "read_v",
    "read_vhdl",
    "read_xdc",
    "view",
    "opens",
    "component",
    "procedures",
    "config",
}


class Refusal(ValueError):
    """A description the reader refuses, in a message naming the file and line, the
    module or the argument at fault: what the command line prints alone."""


class NotFound(FileNotFoundError):
    """A file a description names, or a module's .abc, interface or cases file, that
    does not exist, in a message naming it: what the command line prints alone."""


@dataclass(frozen=True)
class Source:
    """A source file of a module and how it is read: sv (SystemVerilog, `read_sv`),
    verilog (plain Verilog, `read_v`), vhdl2019 or xdc.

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
                raise Refusal(f"unbalanced braces from line {line}")
            words.append(text[i + 1 : j - 1])
            line += text.count("\n", i, j)
            i = j
        elif c == '"':
            j = text.find('"', i + 1)
            if j < 0:
                raise Refusal(f"a quote from line {line} that no quote closes")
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
            prefix = deps.pop() if deps else base
        elif dep.startswith("@"):
            deps.append((ROOT / dep[1:]).resolve())
        else:
            deps.append((prefix / dep).resolve())
    return deps


def _abc_file(dep: Path) -> Path:
    path = dep.parent / (os.path.splitext(dep.name)[0] + ".abc")
    if not path.is_file():
        raise NotFound(f"abc: cannot resolve import: {path} does not exist")
    return path


@dataclass
class _Frame:
    """A module's .abc as it is read: the module (the `ref` of abc.tcl), its view,
    the files it has read and the procedure files it declares, which join the
    closure's after its imports are read."""

    abc: Path
    top: bool
    view: str | None = None
    reads: list[Path] = field(default_factory=list)
    procedures: list[Path] = field(default_factory=list)

    @property
    def here(self) -> Path:
        return self.abc.parent

    @property
    def ref(self) -> str:
        return os.path.splitext(self.abc.name)[0]


@dataclass
class _Closure:
    """What the reading of a module and its imports collects, under a selection of
    options (`selected`, None for every option): the options declared by the modules
    read, in the order first met, whether taken or not."""

    seen: set[Path]
    selected: frozenset[str] | None = None
    sources: list[Source] = field(default_factory=list)
    configs: dict[str, str] = field(default_factory=dict)
    components: list[tuple[Path, str]] = field(default_factory=list)
    procedures: list[Path] = field(default_factory=list)
    declared: list[str] = field(default_factory=list)


def _xdc(frame: _Frame, args: list[str], where: str) -> list[Source]:
    """The constraints of a `read_xdc`, with the qualifiers abc.tcl gives them."""
    if frame.view:
        raise Refusal(f"{where}: read_xdc: a simulation-only module reads no constraints")
    steps: tuple[str, ...] = ("synthesis", "implementation")
    scope: str | None = frame.ref
    scoped = None
    while args and args[0] in ("-top", "-ref", "synth", "impl"):
        qualifier, *args = args
        if qualifier in ("-top", "-ref"):
            if scoped:
                raise Refusal(f"{where}: read_xdc: {scoped} and {qualifier} together")
            scoped = qualifier
            if qualifier == "-top":
                scope = None
            elif not args or args[0].startswith("-"):
                raise Refusal(f"{where}: read_xdc: -ref takes a module")
            else:
                scope, *args = args
        else:
            steps = ("synthesis",) if qualifier == "synth" else ("implementation",)
    for a in args:
        if a.startswith("-"):
            raise Refusal(
                f"{where}: read_xdc {a}: Vivado's own arguments, which the reader cannot interpret"
            )
    return [Source((frame.here / f).resolve(), "xdc", steps, scope) for f in args]


def _read(abc: Path, closure: _Closure, top: bool) -> None:
    frame = _Frame(abc, top)
    try:
        commands = _words(abc.read_text())
    except Refusal as refusal:
        raise Refusal(f"{abc}: {refusal}") from None
    for line, (cmd, *args) in commands:
        where = f"{abc}:{line}"
        if cmd == "import":
            option = None
            if args[:1] == ["-option"]:
                if len(args) < 3 or not _OPTION.fullmatch(args[1]):
                    raise Refusal(f"{where}: import -option takes a name, then modules")
                option, args = args[1], args[2:]
            for a in args:
                if a.startswith("-"):
                    raise Refusal(f"{where}: import {a}: no module (-option qualifies, first)")
            deps = _resolve(frame.here, args)
            if option is not None:
                if not deps:
                    raise Refusal(f"{where}: import -option {option} resolves no module")
                if option not in closure.declared:
                    closure.declared.append(option)
                if closure.selected is not None and option not in closure.selected:
                    continue
            for dep in deps:
                if dep not in closure.seen:
                    closure.seen.add(dep)
                    _read(_abc_file(dep), closure, False)
        elif cmd in _KINDS:
            kind = _KINDS[cmd]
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
                raise Refusal(f"{where}: unknown view {' '.join(args)}")
            if frame.reads:
                raise Refusal(f"{where}: view simulation follows the module's reads")
            frame.view = args[0]
        elif cmd == "opens":
            if not args or args[0] not in ("beside", "listed"):
                raise Refusal(f"{where}: opens takes beside or listed, then files")
            for f in args[1:]:
                path = (frame.here / f).resolve()
                if path not in frame.reads:
                    raise Refusal(f"{where}: opens {f}, which the module does not read")
                i = max(i for i, s in enumerate(closure.sources) if s.path == path)
                closure.sources[i] = replace(closure.sources[i], opens=args[0])
        elif cmd == "component":
            if len(args) != 2 or len(args[1].split(":")) != 4:
                raise Refusal(f"{where}: component takes a directory and a VLNV")
            closure.components.append(((frame.here / args[0]).resolve(), args[1]))
        elif cmd == "procedures":
            if not args:
                raise Refusal(f"{where}: procedures takes files")
            for f in args:
                path = (frame.here / f).resolve()
                if not path.is_file():
                    raise Refusal(f"{where}: procedures {f}: {path} does not exist")
                frame.procedures.append(path)
        elif cmd == "config":
            if frame.top:
                closure.configs[args[0]] = args[1]  # the testbench generics
        elif cmd not in _TEST_DIRECTIVES:
            raise Refusal(f"{where}: {_misplaced(cmd, abc, _DIRECTIVES)}")
    # a module's procedures follow those of everything it imports, wherever it
    # declares them, as its sources follow theirs
    for path in frame.procedures:
        if path not in closure.procedures:
            closure.procedures.append(path)


def _selected(options: Iterable[str] | None) -> frozenset[str] | None:
    """A caller's selection of options as the reader takes it, checked before it is
    converted: None (every option), or a collection of names, each a string. A string
    is refused: its characters are no names."""
    if options is None:
        return None
    if isinstance(options, str):
        raise TypeError(f"options: a collection of names, not the string {options!r}")
    names = tuple(options)
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"options: {name!r} is no name")
    return frozenset(names)


def _closure(module: str, options: Iterable[str] | None = None) -> _Closure:
    """The reading of `module` and its imports under a selection of options: every
    option where None; else each name must be reached, by an `import -option` of a
    module the selection reads."""
    selected = _selected(options)
    top = (ROOT / module).resolve()
    closure = _Closure({top}, selected)
    _read(_abc_file(top), closure, True)
    for name in sorted(set() if selected is None else selected - set(closure.declared)):
        declared = _closure(module).declared
        raise Refusal(
            f"{module}: option {name} is reached on no import -option of its closure as"
            f" selected; it declares {', '.join(declared) or 'none'}"
        )
    return closure


def sources(
    module: str, view: str | None = None, options: Iterable[str] | None = None
) -> list[Source]:
    """The sources of `module` (`<group>/<name>`), its dependencies' first: all of
    them, or those of a view, `synthesis` (without the simulation-only sources) or
    `simulation`; with every option (`options` None, as a build), or with the options
    named (`()`, none)."""
    if view is not None and view not in VIEWS:
        raise Refusal(f"unknown view {view}, not one of {', '.join(VIEWS)}")
    found = _closure(module, options).sources
    return [s for s in found if not (view == "synthesis" and s.simulation_only)]


def options(module: str) -> tuple[str, ...]:
    """The options `module`'s closure declares, with every option taken, in the order
    first declared."""
    return tuple(_closure(module).declared)


def selection(module: str, options: Iterable[str] | None = None) -> tuple[str, ...]:
    """The options a selection takes, checked as `sources()` checks it, in the order of
    `options(module)`: all of them where None."""
    taken = _selected(options)
    every = tuple(_closure(module).declared)
    if taken is None:
        return every
    _closure(module, taken)
    return tuple(o for o in every if o in taken)


def components(module: str, options: Iterable[str] | None = None) -> list[tuple[Path, str]]:
    """The packaged IPs of `module`'s closure: (directory, VLNV), dependencies' first."""
    return _closure(module, options).components


def procedures(module: str, options: Iterable[str] | None = None) -> list[Path]:
    """The Tcl files of procedures `module`'s closure declares for its integrators,
    dependencies' first, each once."""
    return _closure(module, options).procedures


def configs(module: str) -> dict[str, str]:
    """The named test configurations of `module` and their testbench generics."""
    return _closure(module).configs


def views(module: str) -> tuple[str, ...]:
    """The views `module` has: simulation alone where every HDL source of its closure is
    simulation-only, else both."""
    hdl = [s for s in sources(module) if s.kind != "xdc"]
    return ("simulation",) if hdl and all(s.simulation_only for s in hdl) else VIEWS


# What is stated of a canonical top beside its .abc: its interface, `<top>.interface`, and
# the cases of its check, `<top>.cases`

#: the types a top's parameter is declared with (`untyped`: declared without one)
TYPES = ("int unsigned", "int", "bit", "logic", "shortreal", "string", "untyped")
_INTEGRAL = ("int unsigned", "int", "bit", "logic")
#: the range of each integral type of fixed width
_RANGES = {"int unsigned": (0, 2**32 - 1), "int": (-(2**31), 2**31 - 1)}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
#: the directives that declare pins of a top
_DECLARING = ("clock", "reset", "stream", "axilite", "aximm", "pin")
#: the directives of each of a top's files, by its suffix
_DIRECTIVES = {
    ".abc": _ABC_DIRECTIVES,
    ".interface": {"param", *_DECLARING, "unstated", "reset_edges"},
    ".cases": {"case", "tie", "mismatch"},
}
#: the clock a pin is synchronous to where its line names none, in a top with a clock
CLOCK = "ap_clk"
#: the tools that elaborate a case: XSim in either view, Vivado's RTL elaboration in
#: the synthesis view
TOOLS = ("xsim", "vivado")
#: who enforces a refused side, the word after the value it moves (`{3 simulation}`):
#: XSim alone (a VHDL assertion, which Vivado's RTL elaboration does not report), or
#: the case's -generate, before any tool runs
SCOPES = ("simulation", "generator")
#: how the edges a top needs under reset are known: a simulation of the module held for
#: as many (`measured`), its source as read against them (`read`), or the statement the
#: source makes of them (`library`)
KNOWN = ("measured", "read", "library")

#: a parameter's value: an integer, a real, a string, or an array of values
Value = int | float | str | tuple


@dataclass(frozen=True)
class Param:
    """A parameter of a top that an instantiator may bind (`param`): its type, the
    packed (`bit`, `logic`) and unpacked extents of an array, whether the top gives
    it a default, and the values the top accepts where fewer than its type holds:
    `values`, a fixed domain; `minimum`, `maximum`, bounds; `pow2`, powers of two
    alone; `synthesis`, the values synthesis accepts where they are fewer. A parameter
    naming files the top opens says how (`opens`: `file`, the name, or `prefix`, the
    beginning of the names) and what the top does where one is missing (`missing`:
    `ignored` or `refused`). `min_scope` and `max_scope` name who refuses beyond a
    bound where not every tool does (one of `SCOPES`)."""

    name: str
    type: str
    line: int
    packed: tuple[str, ...] = ()
    dims: tuple[str, ...] = ()
    default: bool = False
    values: tuple[Value, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    pow2: bool = False
    synthesis: tuple[Value, ...] = ()
    opens: str | None = None
    missing: str | None = None
    min_scope: str | None = None
    max_scope: str | None = None


@dataclass(frozen=True)
class Tie:
    """A tie (`tie`): from the anchor case `anchor` (the first case the tools accept
    where None), the parameter `name` moved to `value` together with each partner moved
    to its value is accepted, `name` moved alone is refused, and, with two partners or
    more, `name` moved with every partner but one is refused. A statement at those
    tuples in the anchor's context, no more. `texts` keeps each literal as stated;
    `scope` names who refuses alone and the single omissions where not every tool
    does (one of `SCOPES`)."""

    name: str
    value: Value
    partners: tuple[tuple[str, Value], ...]
    line: int
    texts: dict[str, str] = field(default_factory=dict)
    anchor: str | None = None
    scope: str | None = None


@dataclass(frozen=True)
class Unstated:
    """A guard of the top the format cannot state (`unstated`): its `kind`, `element`
    (over an array's elements) or `relation` (between parameters: divisibility, order,
    a mode excluding another), the stated parameters it constrains, the source lines
    that enforce it (file, line) and what it requires, in words."""

    kind: str
    names: tuple[str, ...]
    sites: tuple[tuple[str, int], ...]
    text: str
    line: int


@dataclass(frozen=True)
class Clock:
    """A clock (`clock`): one 1-bit input."""

    directive: ClassVar[str] = "clock"
    pin: str
    line: int

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.pin


@dataclass(frozen=True)
class Reset:
    """A reset (`reset`): one 1-bit input, synchronous to `clock`, asserted at the level
    `active` (`low`, as `ap_rst_n`, or `high`)."""

    directive: ClassVar[str] = "reset"
    pin: str
    line: int
    clock: str | None = CLOCK
    active: str = "low"

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.pin


@dataclass(frozen=True)
class Stream:
    """An AXI stream (`stream`): `<prefix>_tdata`, `_tvalid` and `_tready`, with the
    signals of `extra` (`tlast`, `tkeep`) in `tdata`'s direction; a receiver's
    `tdata` is an input, a transmitter's an output. `pins` names the pin of each signal
    where the pins are not named after the stream (`-pins`), the stream's name then
    being the channel's. A clockless top's stream names no `clock`: it passes through."""

    directive: ClassVar[str] = "stream"
    prefix: str
    role: str
    line: int
    extra: tuple[str, ...] = ()
    clock: str | None = CLOCK
    pins: tuple[tuple[str, str], ...] = ()

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.prefix

    @property
    def signals(self) -> dict[str, str]:
        """Each signal of the stream (`tdata`, `tvalid`, `tready`, then `extra`) and
        its pin."""
        mapped = dict(self.pins)
        return {
            s: mapped.get(s, f"{self.prefix}_{s}")
            for s in ("tdata", "tvalid", "tready", *self.extra)
        }


@dataclass(frozen=True)
class AxiLite:
    """An AXI-Lite subordinate (`axilite`): the specification's signals after
    `<prefix>_`, those of `absent` left out."""

    directive: ClassVar[str] = "axilite"
    prefix: str
    line: int
    absent: tuple[str, ...] = ()
    clock: str | None = CLOCK

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.prefix


@dataclass(frozen=True)
class AxiMM:
    """An AXI4 manager (`aximm <name>`): the signals of its `channels` (`read`,
    `write`) after `<prefix>_`, `m_axi_<name>` by default, those of `absent` left out."""

    directive: ClassVar[str] = "aximm"
    name: str
    prefix: str
    line: int
    channels: tuple[str, ...] = ("read", "write")
    absent: tuple[str, ...] = ()
    clock: str | None = CLOCK

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.name


@dataclass(frozen=True)
class Pin:
    """A side-band pin (`pin`): its direction, the clock it is synchronous to (none in a
    clockless top), and the value an instantiator ties an unused input to."""

    directive: ClassVar[str] = "pin"
    name: str
    direction: str
    line: int
    clock: str | None = CLOCK
    tie: int | None = None

    @property
    def named(self) -> str:
        """The name its line declares it by."""
        return self.name


#: a line that declares pins of the top
Declaration = Clock | Reset | Stream | AxiLite | AxiMM | Pin


@dataclass(frozen=True)
class Case:
    """Values at which the check elaborates the top (`case`), in its views, at a
    part, with the widths it expects of pins, the command that stages its files and
    the options its closure takes (`options`, in the order of the top's `options()`;
    none where the top declares none). `parameters` holds each value as read, `texts`
    the literal as the file states it.

    A case the tools must refuse is one change from its accepted parent `parent`:
    `refused`, one parameter moved, the error message naming `mentions` where given; or
    `lacks`, an option withheld, refused for want of exactly those units. `tools` are
    those that must refuse it, each in each of its views it elaborates (Vivado the
    synthesis view alone); a refused case's `scope` names who refuses it where not
    every tool does (one of `SCOPES`, after its moved value)."""

    name: str
    parameters: dict[str, Value]
    line: int
    texts: dict[str, str] = field(default_factory=dict)
    views: tuple[str, ...] = VIEWS
    part: str | None = None
    widths: dict[str, int] = field(default_factory=dict)
    generate: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    refused: bool = False
    mentions: str | None = None
    lacks: tuple[str, ...] = ()
    tools: tuple[str, ...] = TOOLS
    parent: str | None = None
    scope: str | None = None

    @property
    def accepted(self) -> bool:
        """Whether the tools must accept the case: it states no refusal."""
        return not self.refused and not self.lacks

    @property
    def elaborations(self) -> tuple[tuple[str, str], ...]:
        """The (view, tool) of each elaboration of the case: each of its tools in each
        of its views that tool elaborates."""
        return tuple(
            (v, t) for v in self.views for t in self.tools if t == "xsim" or v == "synthesis"
        )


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
class ResetEdges:
    """How long a top must be held in reset (`reset_edges`): the least number of rising
    edges in a row of its clock that must see its reset active before what it holds is
    what it holds after any longer reset, how the number is `known` (one of `KNOWN`) and
    why. Where the number depends on the binding, `rule` is the script beside the
    interface file that gives it, and `edges` and `known` are None until `reset_edges()` answers for a
    binding."""

    edges: int | None
    known: str | None
    why: str
    line: int
    rule: Path | None = None


@dataclass(frozen=True)
class Interface:
    """The interface of a canonical top: its parameters, the lines that declare its pins (in
    the file's order), the guards it leaves unstated and how long it must be held in reset,
    where it says so. A packaged IP's states its reset alone: its component file states its
    pins."""

    top: str
    path: Path
    params: tuple[Param, ...]
    declarations: tuple[Declaration, ...]
    unstated: tuple[Unstated, ...] = ()
    reset_edges: ResetEdges | None = None

    def param(self, name: str) -> Param | None:
        """The parameter of that name, or None where the file states none."""
        return next((p for p in self.params if p.name == name), None)

    @property
    def clockless(self) -> bool:
        """Whether the top has no clock: no line declares one, in a file that declares
        its pins (a packaged IP's does not)."""
        return bool(self.declarations) and not any(isinstance(d, Clock) for d in self.declarations)


@dataclass(frozen=True)
class Cases:
    """What the check holds a top's interface to, in the file's order: its cases, its ties
    and its intended width mismatches. A packaged IP has none, and no file at `path`."""

    top: str
    path: Path
    all: tuple[Case, ...] = ()
    ties: tuple[Tie, ...] = ()
    mismatches: tuple[Mismatch, ...] = ()

    def case(self, name: str) -> Case | None:
        """The case of that name, or None where the file states none."""
        return next((c for c in self.all if c.name == name), None)

    @property
    def accepted(self) -> tuple[Case, ...]:
        """The cases the tools must accept."""
        return tuple(c for c in self.all if c.accepted)

    @property
    def views(self) -> tuple[str, ...]:
        """The views the cases are taken in."""
        return tuple(v for v in VIEWS if any(v in c.views for c in self.all))


# The pins an interface declares: each line expanded by its protocol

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
    """A pin as a line of the interface declares it: its direction, the width its protocol
    fixes (or the data pin whose bytes it counts), and the line (directive, name)."""

    direction: str
    width: int | None
    bytes_of: str | None
    key: tuple[str, str]
    line: int


def declared_pins(stated: Interface) -> dict[str, Expected]:
    """Every pin an interface declares, each line expanded by its protocol. A pin two
    lines declare, or a signal -absent names that its bus does not carry, is refused,
    naming the file and line."""
    out: dict[str, Expected] = {}
    for d in stated.declarations:
        key, where = (d.directive, d.named), f"{stated.path}:{d.line}: {d.directive} {d.named}"
        pins: list[tuple[str, str, str]] = []  # (pin, direction, signal)
        if isinstance(d, (Clock, Reset)):
            pins.append((d.pin, "in", ""))
        elif isinstance(d, Pin):
            pins.append((d.name, d.direction, ""))
        elif isinstance(d, Stream):
            for signal, pin in d.signals.items():
                direction = STREAM[signal]
                pins.append(
                    (pin, direction if d.role == "transmitter" else _FLIP[direction], signal)
                )
        else:
            if isinstance(d, AxiLite):
                signals = dict(AXILITE)
            else:
                signals = {k: v for c in d.channels for k, v in AXIMM[c].items()}
            for signal in d.absent:
                if signals.pop(signal, None) is None:
                    raise Refusal(f"{where}: -absent {signal}, which the bus does not carry")
            pins += [(f"{d.prefix}_{s}", direction, s) for s, direction in signals.items()]
        for pin, direction, signal in pins:
            if pin in out:
                other = out[pin]
                raise Refusal(
                    f"{where}: declares {pin}, which {' '.join(other.key)} at line"
                    f" {other.line} declares"
                )
            width = 1 if isinstance(d, (Clock, Reset)) else FIXED.get(signal)
            bytes_of = None
            if isinstance(d, Stream) and signal in BYTES_OF:
                bytes_of = d.signals[BYTES_OF[signal]]
            elif signal in BYTES_OF:
                bytes_of = pin[: -len(signal)] + BYTES_OF[signal]
            out[pin] = Expected(direction, width, bytes_of, key, d.line)
    return out


#: what `unused()` gives a strobe: every bit one, whatever its width
ONES = "ones"


def unused(stated: Interface) -> dict[str, int | str]:
    """What an instantiator gives each input nothing drives, by pin, as the pin's line
    states it: a `pin` its `-tie`; an unused receiver's signals 0; an unused
    transmitter's `tready` 1, so its data is dropped; and a bus no other end is
    connected to no transfer, asked or answered: 0 on every input but a write strobe,
    whose bits are all one (`ONES`). A clock, a reset and a `pin` line without `-tie`
    give none: whoever instantiates the top drives them."""
    declared = declared_pins(stated)
    out: dict[str, int | str] = {}
    for d in stated.declarations:
        if isinstance(d, Pin):
            if d.tie is not None:
                out[d.name] = d.tie
        elif isinstance(d, Stream):
            if d.role == "transmitter":
                out[d.signals["tready"]] = 1
            else:
                out.update({pin: 0 for s, pin in d.signals.items() if s != "tready"})
        elif isinstance(d, (AxiLite, AxiMM)):
            for pin, e in declared.items():
                if e.key == (d.directive, d.named) and e.direction == "in":
                    out[pin] = ONES if e.bytes_of else 0
    return out


# The syntax of both files: commands of words, a braced word verbatim


@dataclass(frozen=True)
class _Word:
    """A word of a command or an item of a list: its text (a braced word without its
    outer braces), whether it was braced, and the line it starts on."""

    text: str
    braced: bool
    line: int


def _split(text: str, path: Path, line: int = 1, *, items: bool = False) -> list[list[_Word]]:
    """A file's commands of words, or (`items`) a list's items as one command.

    A command ends at a newline outside braces (a `\\` before the newline continues
    it); words are separated by blanks outside braces. A braced word loses its outer
    pair of braces and keeps everything inside verbatim, nested braces and quotes
    included; it ends at its closing brace. A `"` is an ordinary character. Braces in
    an unbraced word balance within it. `#` starts a comment where a command starts.
    In a list, a newline separates items as a blank does and `#` is ordinary."""
    commands: list[list[_Word]] = []
    words: list[_Word] = []
    blanks = " \t\r\n" if items else " \t\r"
    i, n = 0, len(text)

    def continuation(at: int) -> bool:
        return text.startswith("\\\n", at)

    while i < n:
        c = text[i]
        if continuation(i):
            line += 1
            i += 2
        elif c in blanks:
            line += c == "\n"
            i += 1
        elif c == "\n":
            if words:
                commands.append(words)
                words = []
            line += 1
            i += 1
        elif c == "#" and not words and not items:
            while i < n and text[i] != "\n":
                i += 1
        elif c == "{":
            depth, j = 1, i + 1
            while j < n and depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            if depth:
                raise Refusal(f"{path}:{line}: a {{ that no }} closes")
            if j < n and text[j] not in " \t\r\n" and not continuation(j):
                raise Refusal(f"{path}:{line}: {text[j]!r} follows a closing }}")
            words.append(_Word(text[i + 1 : j - 1], True, line))
            line += text.count("\n", i, j)
            i = j
        else:
            depth, j = 0, i
            while j < n and text[j] not in " \t\r\n" and not continuation(j):
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                if depth < 0:
                    raise Refusal(f"{path}:{line}: a }} that closes no {{")
                j += 1
            if depth:
                raise Refusal(
                    f"{path}:{line}: {text[i:j]}: braces that do not balance in a word"
                    " (a value with blanks is braced whole)"
                )
            words.append(_Word(text[i:j], False, line))
            i = j
    if words:
        commands.append(words)
    return commands


def _items(word: _Word, path: Path) -> list[_Word]:
    """A list's items: separated by blanks outside braces, a braced item unbraced once."""
    found = _split(word.text, path, word.line, items=True)
    return found[0] if found else []


def _names(word: _Word, path: Path, what: str) -> tuple[str, ...]:
    """A list of names: identifiers, none twice."""
    names = tuple(w.text for w in _items(word, path))
    for name in names:
        if not _IDENT.fullmatch(name):
            raise Refusal(f"{path}:{word.line}: {what}: {name} is no name")
    if len(set(names)) != len(names):
        raise Refusal(f"{path}:{word.line}: {what}: a name given twice")
    return names


def _pairs(word: _Word, path: Path, what: str) -> list[tuple[str, str]]:
    """Name and braced-value pairs, `{NAME {value} ...}`: each value verbatim."""
    found = _items(word, path)
    if len(found) % 2 or any(n.braced or not _IDENT.fullmatch(n.text) for n in found[::2]):
        raise Refusal(
            f"{path}:{word.line}: {what}: {{{word.text}}} is no list of name and"
            " braced-value pairs, {NAME {value} ...}"
        )
    pairs: list[tuple[str, str]] = []
    for name, value in zip(found[::2], found[1::2], strict=True):
        if not value.braced:
            raise Refusal(
                f"{path}:{value.line}: {what}: {name.text}'s value is braced,"
                f" {name.text} {{{value.text}}}"
            )
        if any(n == name.text for n, _ in pairs):
            raise Refusal(f"{path}:{name.line}: {what}: {name.text} given twice")
        pairs.append((name.text, value.text))
    return pairs


# Values: SystemVerilog literals

_DECIMAL = re.compile(r"-?\d+")
_BASED = re.compile(r"(\d+)?'([sS])?([bBoOdDhH])([0-9a-zA-Z_?]+)")
#: the digits of each base
_DIGITS = {"b": "01", "o": "01234567", "d": "0123456789", "h": "0123456789abcdef"}
_REAL = re.compile(r"-?\d+(?:\.\d+(?:[eE][-+]?\d+)?|[eE][-+]?\d+)")
_ESCAPES = {"n": "\n", "t": "\t", "v": "\v", "f": "\f", "a": "\a", "\\": "\\", '"': '"'}
_RENDERED = {v: k for k, v in _ESCAPES.items()}


def _string(text: str, start: int) -> tuple[str, int]:
    """The string literal at `text[start]`, a `"`: its value and the index past its
    closing quote. Escapes as SystemVerilog's: `\\n`, `\\t`, `\\v`, `\\f`, `\\a`, `\\\\`,
    `\\"`, an octal `\\ddd` and a hexadecimal `\\xhh`."""
    out: list[str] = []
    i, n = start + 1, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            return "".join(out), i + 1
        if c == "\n":
            break
        if c != "\\":
            out.append(c)
            i += 1
            continue
        escape = text[i + 1 : i + 2]
        octal = re.match(r"[0-7]{1,3}", text[i + 1 :])
        hexadecimal = re.match(r"x([0-9a-fA-F]{1,2})", text[i + 1 :])
        if escape in _ESCAPES:
            out.append(_ESCAPES[escape])
            i += 2
        elif octal:
            out.append(chr(int(octal.group(0), 8)))
            i += 1 + len(octal.group(0))
        elif hexadecimal:
            out.append(chr(int(hexadecimal.group(1), 16)))
            i += 1 + len(hexadecimal.group(0))
        else:
            raise Refusal(f"{text}: \\{escape} is no escape of a string literal")
    raise Refusal(f"{text}: a string literal without its closing quote")


def _elements(inner: str) -> list[str]:
    """An assignment pattern's elements: separated by commas outside braces and
    outside string literals."""
    found: list[str] = []
    depth, start, i = 0, 0, 0
    while i < len(inner):
        c = inner[i]
        if c == '"':
            _, i = _string(inner, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                raise Refusal(f"'{{{inner}}}: a }} that closes no {{")
        elif c == "," and depth == 0:
            found.append(inner[start:i])
            start = i + 1
        i += 1
    if depth:
        raise Refusal(f"'{{{inner}}}: a {{ that no }} closes")
    found.append(inner[start:])
    return found


def _based(text: str, size: str | None, signed: str | None, base: str, digits: str) -> int:
    """A based integer literal's value at its width and signedness: `4'shf` is -1. A
    digit its base does not have, an unknown bit (`x`, `z`, `?`), a width of no bits,
    a value its width does not hold (`2'd4`), and an unsized one beyond 32 bits are
    refused."""
    radix = base.lower()
    plain = digits.replace("_", "").lower()
    wrong = sorted({c for c in plain if c not in _DIGITS[radix]})
    if not plain or wrong:
        raise Refusal(f"{text}: {' '.join(wrong) or 'no digit'} is no digit of base '{radix}")
    width = int(size) if size is not None else 32
    if width == 0:
        raise Refusal(f"{text}: a literal of no bits")
    value = int(plain, {"b": 2, "o": 8, "d": 10, "h": 16}[radix])
    if value >> width:
        what = f"its {width} bits" if size is not None else "32 bits, unsized"
        raise Refusal(f"{text}: {value} does not fit {what}")
    if signed and value >> (width - 1):
        value -= 1 << width
    return value


def literal(text: str) -> Value:
    """A SystemVerilog literal as a value: a decimal or based integer, a real, a
    string, or an assignment pattern `'{...}` of literals (a tuple). A based integer
    keeps its width and signedness (`4'shf` is -1); one its width cannot hold, or
    with a digit its base lacks, is refused."""
    text = text.strip()
    if _DECIMAL.fullmatch(text):
        return int(text)
    based = _BASED.fullmatch(text)
    if based:
        return _based(text, *based.groups())
    if _REAL.fullmatch(text):
        return float(text)
    if text.startswith('"'):
        value, end = _string(text, 0)
        if end != len(text):
            raise Refusal(f"{text}: {text[end:]} follows the string's closing quote")
        return value
    if text.startswith("'{") and text.endswith("}"):
        if not text[2:-1].strip():
            raise Refusal(f"{text}: an assignment pattern without elements")
        return tuple(literal(t) for t in _elements(text[2:-1]))
    raise Refusal(f'{text}: not a literal (an integer, a real, a "string" or \'{{...}})')


def render(value: Value) -> str:
    """A value as SystemVerilog text: an integer, a real, a string literal or an
    assignment pattern, nested. literal(render(v)) is v."""
    if isinstance(value, bool):
        raise TypeError("no boolean values: state 0 or 1")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = repr(value)
        return text if any(c in text for c in ".en") else text + ".0"
    if isinstance(value, str):
        out = []
        for c in value:
            if c in _RENDERED:
                out.append("\\" + _RENDERED[c])
            elif " " <= c <= "~":
                out.append(c)
            elif ord(c) < 256:
                out.append(f"\\{ord(c):03o}")
            else:
                raise Refusal(f"{value!r}: a string literal holds bytes only")
        return '"' + "".join(out) + '"'
    return "'{" + ", ".join(render(v) for v in value) + "}"


def _flat(value: Value) -> list:
    return [e for v in value for e in _flat(v)] if isinstance(value, tuple) else [value]


def binding_record(binding: Iterable[tuple[str, str]]) -> str:
    """The record of a binding (each name and its literal's text) that a generated
    index keeps of the binding it was generated for: every binding that holds no
    string, as ``NAME=<its value rendered>``, sorted by name. A string names where
    the products are written, so it is left out, and the record is the same wherever
    they are and however the literals are spelled (``4``, ``32'd4``). An array
    filled with one element (``'{default: e}``) is recorded so."""
    out = []
    for name, text in sorted(binding):
        fill = _FILL.fullmatch(text.strip())
        v = literal(fill.group(1) if fill else text)
        if not any(isinstance(e, str) for e in _flat(v)):
            out.append(f"{name}=" + (f"'{{default: {render(v)}}}" if fill else render(v)))
    return " ".join(out)


#: an array filled with one element, as the checker binds a reshaped array
_FILL = re.compile(r"'\{\s*default\s*:\s*(.*)\}", re.DOTALL)


def _of_type(param: Param, value: Value) -> bool:
    """Whether each element of a value is one of the parameter's type, within the
    range its type holds where the file states its width."""
    held = _type_range(param)
    for v in _flat(value):
        if param.type in _INTEGRAL and not isinstance(v, int):
            return False
        if held is not None and param.type in _INTEGRAL and not held[0] <= v <= held[1]:
            return False
        if param.type in ("bit", "logic") and v < 0:
            return False
        if param.type == "shortreal" and not isinstance(v, (int, float)):
            return False
        if param.type == "string" and not isinstance(v, str):
            return False
    return True


def _literal(text: str, where: str, what: str) -> Value:
    try:
        return literal(text)
    except Refusal as error:
        raise Refusal(f"{where}: {what}: {error}") from None


def _braced(word: _Word, where: str, at: str, option: str) -> str:
    """A value an option takes braced, `-<option> {<v>}`: its text verbatim."""
    if not word.braced:
        raise Refusal(f"{where}: {at}: -{option}'s value is braced, -{option} {{{word.text}}}")
    return word.text


def _integer(word: _Word, where: str, what: str) -> int:
    value = _literal(word.text, where, what)
    if not isinstance(value, int):
        raise Refusal(f"{where}: {what} takes an integer, not {word.text}")
    return value


def _scoped(text: str) -> tuple[str, str | None]:
    """A value's text and the scope word after it, braced with it (`3 simulation`);
    None where it has none."""
    head, _, last = text.rstrip().rpartition(" ")
    if last in SCOPES and head.strip():
        return head.strip(), last
    return text, None


def _type_range(param: Param) -> tuple[int, int] | None:
    """The values an integral parameter's type holds, where its width is known when the
    file is read: an int's, a scalar bit's, a vector's of numbered extents; None for a
    vector whose width a parameter sets (it holds no value below 0) and other types."""
    if param.type in _RANGES:
        return _RANGES[param.type]
    if param.type in ("bit", "logic"):
        if not param.packed:
            return (0, 1)
        if all(re.fullmatch(r"\d+", b) for b in param.packed):
            width = 1
            for b in param.packed:
                width *= int(b)
            return (0, (1 << width) - 1)
    return None


def _options(
    words: list[_Word], flags: set[str], valued: set[str], where: str
) -> dict[str, "_Word | bool"]:
    """A command's `-flag` and `-option value` words."""
    out: dict[str, _Word | bool] = {}
    i = 0
    while i < len(words):
        key = words[i]
        if key.braced or not key.text.startswith("-"):
            raise Refusal(f"{where}: {key.text} is no option (an option begins with -)")
        name = key.text[1:]
        if name in out:
            raise Refusal(f"{where}: {key.text} given twice")
        if name in flags:
            out[name] = True
            i += 1
        elif name in valued:
            if i + 1 == len(words):
                raise Refusal(f"{where}: {key.text} takes a value")
            out[name] = words[i + 1]
            i += 2
        else:
            raise Refusal(f"{where}: unknown option {key.text}")
    return out


def _param(words: list[_Word], line: int, path: Path) -> Param:
    where = f"{path}:{line}"
    if len(words) < 2 or not _IDENT.fullmatch(words[0].text):
        raise Refusal(f"{where}: param takes a name, a type and options")
    name, kind, *rest = words
    at = f"param {name.text}"
    type_ = " ".join(kind.text.split())
    if type_ not in TYPES:
        raise Refusal(f"{where}: {at}: type {type_} is none of {', '.join(TYPES)}")
    o = _options(
        rest,
        {"default", "pow2"},
        {"packed", "dims", "values", "min", "max", "synthesis", "opens", "missing"},
        where,
    )

    def listed(key: str) -> tuple[_Word, ...]:
        found = tuple(_items(o[key], path)) if key in o else ()
        if key in o and not found:
            raise Refusal(f"{where}: {at}: -{key} {{}} names no value: leave it out")
        return found

    def word(key: str) -> str | None:
        return o[key].text if key in o else None

    def bound(key: str) -> tuple[int | None, str | None]:
        if key not in o:
            return None, None
        text, scope = _scoped(o[key].text) if o[key].braced else (o[key].text, None)
        return _integer(_Word(text, False, o[key].line), where, f"{at}: -{key}"), scope

    minimum, min_scope = bound("min")
    maximum, max_scope = bound("max")
    p = Param(
        name.text,
        type_,
        line,
        packed=tuple(w.text for w in listed("packed")),
        dims=tuple(w.text for w in listed("dims")),
        default="default" in o,
        values=tuple(_literal(w.text, where, at) for w in listed("values")),
        minimum=minimum,
        maximum=maximum,
        pow2="pow2" in o,
        synthesis=tuple(_literal(w.text, where, at) for w in listed("synthesis")),
        opens=word("opens"),
        missing=word("missing"),
        min_scope=min_scope,
        max_scope=max_scope,
    )
    if p.packed and p.type not in ("bit", "logic"):
        raise Refusal(f"{where}: {at}: -packed is for a bit or logic vector")
    if (p.minimum is not None or p.maximum is not None or p.pow2) and p.type not in _INTEGRAL:
        raise Refusal(f"{where}: {at}: -min, -max and -pow2 bound an integral type")
    if (p.minimum is not None or p.maximum is not None or p.pow2) and p.dims:
        raise Refusal(f"{where}: {at}: -min, -max and -pow2 bound a scalar, not an array")
    if p.minimum is not None and p.maximum is not None and p.minimum > p.maximum:
        raise Refusal(f"{where}: {at}: -min {p.minimum} lies above -max {p.maximum}")
    for bound_, value in (("-min", p.minimum), ("-max", p.maximum)):
        if value is not None and not _of_type(p, value):
            raise Refusal(f"{where}: {at}: {bound_} {value} is no value of {p.type}")
    if p.pow2:
        if p.values:
            raise Refusal(f"{where}: {at}: -pow2 or -values, not both")
        for bound, value in (("-min", p.minimum), ("-max", p.maximum)):
            if value is not None and not _power_of_two(value):
                raise Refusal(f"{where}: {at}: {bound} {value} is no power of two, under -pow2")
    for v in p.values + p.synthesis:
        if not _of_type(p, v):
            raise Refusal(f"{where}: {at}: {render(v)} is no value of {p.type}")
    for v in p.values + p.synthesis:
        if not _bounded(p, v):
            raise Refusal(f"{where}: {at}: {render(v)} lies outside -min, -max and -pow2")
    if len(set(p.values)) != len(p.values):
        raise Refusal(f"{where}: {at}: -values names a value twice")
    if p.values and p.synthesis and not set(p.synthesis) <= set(p.values):
        raise Refusal(f"{where}: {at}: -synthesis names values outside -values")
    if (p.opens is None) != (p.missing is None):
        raise Refusal(f"{where}: {at}: -opens and -missing go together")
    if p.opens is not None:
        if p.opens not in ("file", "prefix") or p.missing not in ("ignored", "refused"):
            raise Refusal(f"{where}: {at}: -opens file|prefix -missing ignored|refused")
        if p.type not in ("string", "untyped"):
            raise Refusal(f"{where}: {at}: a parameter that names files is a string or untyped")
    return p


def _power_of_two(value: int) -> bool:
    return value >= 1 and value & (value - 1) == 0


def _bounded(p: Param, value: Value) -> bool:
    """Whether each integer of a value lies within the parameter's -min and -max, and
    is a power of two under -pow2."""
    return all(
        (p.minimum is None or v >= p.minimum)
        and (p.maximum is None or v <= p.maximum)
        and (not p.pow2 or _power_of_two(v))
        for v in _flat(value)
        if isinstance(v, int)
    )


def _within(p: Param, value: Value, synthesis: bool) -> bool:
    """Whether a value lies in the parameter's stated domain (of synthesis)."""
    if p.values and value not in p.values:
        return False
    if synthesis and p.synthesis and value not in p.synthesis:
        return False
    return _bounded(p, value)


def _declaration(cmd: str, words: list[_Word], line: int, path: Path) -> Declaration:
    """A line declaring pins: `clock`, `reset`, `stream`, `axilite`, `aximm` or `pin`.
    Its clock is None where it names none: `interface()` makes it `CLOCK` in a top with a
    clock line."""
    where = f"{path}:{line}"
    head = [w.text for w in words[:2]]
    if cmd == "clock":
        if len(words) != 1 or not _IDENT.fullmatch(head[0]):
            raise Refusal(f"{where}: clock takes a pin")
        return Clock(head[0], line)
    if cmd == "axilite":
        o = _options(words, set(), {"prefix", "absent", "clock"}, where)
        prefix = o["prefix"].text if "prefix" in o else "s_axilite"
        absent = _names(o["absent"], path, "axilite -absent") if "absent" in o else ()
        clock = o["clock"].text if "clock" in o else None
        return AxiLite(prefix, line, absent, clock)
    if not words or not _IDENT.fullmatch(head[0]):
        raise Refusal(f"{where}: {cmd} takes a name first")
    if cmd == "reset":
        o = _options(words[1:], set(), {"clock", "active"}, where)
        active = o["active"].text if "active" in o else "low"
        if active not in ("low", "high"):
            raise Refusal(f"{where}: reset {head[0]}: -active low|high")
        return Reset(head[0], line, o["clock"].text if "clock" in o else None, active)
    if cmd == "aximm":
        o = _options(words[1:], {"read", "write"}, {"prefix", "absent", "clock"}, where)
        if "read" in o and "write" in o:
            raise Refusal(f"{where}: aximm {head[0]}: -read or -write, not both")
        channels = ("read",) if "read" in o else ("write",) if "write" in o else ("read", "write")
        return AxiMM(
            head[0],
            o["prefix"].text if "prefix" in o else f"m_axi_{head[0]}",
            line,
            channels,
            _names(o["absent"], path, f"aximm {head[0]} -absent") if "absent" in o else (),
            o["clock"].text if "clock" in o else None,
        )
    if cmd == "stream":
        if len(words) < 2 or head[1] not in ("receiver", "transmitter"):
            raise Refusal(f"{where}: stream takes a prefix, receiver or transmitter, and options")
        o = _options(words[2:], set(), {"with", "clock", "pins"}, where)
        extra = _names(o["with"], path, f"stream {head[0]} -with") if "with" in o else ()
        if not set(extra) <= {"tlast", "tkeep"}:
            raise Refusal(f"{where}: stream {head[0]}: -with takes tlast and tkeep")
        pins: tuple[tuple[str, str], ...] = ()
        if "pins" in o:
            items = _names(o["pins"], path, f"stream {head[0]} -pins")
            pins = tuple(zip(items[::2], items[1::2], strict=False))
            signals = ("tdata", "tvalid", "tready", *extra)
            if len(items) % 2 or sorted(s for s, _ in pins) != sorted(signals):
                raise Refusal(
                    f"{where}: stream {head[0]}: -pins names the pin of each of its signals,"
                    f" {{{' '.join(f'{s} <pin>' for s in signals)}}}"
                )
        return Stream(
            head[0], head[1], line, extra, o["clock"].text if "clock" in o else None, pins
        )
    if len(words) < 2 or head[1] not in ("in", "out"):
        raise Refusal(f"{where}: pin takes a name, in or out, and options")
    o = _options(words[2:], set(), {"clock", "tie"}, where)
    if "tie" in o:
        _braced(o["tie"], where, f"pin {head[0]}", "tie")
    tie = _integer(o["tie"], where, f"pin {head[0]}: -tie") if "tie" in o else None
    if tie is not None and (head[1] != "in" or tie < 0):
        raise Refusal(f"{where}: pin {head[0]}: -tie is an input's, a value of its bits")
    return Pin(head[0], head[1], line, o["clock"].text if "clock" in o else None, tie)


def _case(
    words: list[_Word],
    line: int,
    path: Path,
    cases: dict[str, Case],
    top: tuple[str, tuple[str, ...]],
) -> Case:
    """A `case` line; `top` is the module and the options its closure declares."""
    where = f"{path}:{line}"
    if len(words) < 2 or not _IDENT.fullmatch(words[0].text) or words[0].text in cases:
        raise Refusal(f"{where}: case takes a new name, its values and options")
    name, given, *rest = words
    at = f"case {name.text}"
    o = _options(
        rest,
        {"refused"},
        {
            "from",
            "omit",
            "views",
            "part",
            "widths",
            "generate",
            "options",
            "mentions",
            "lacks",
            "tools",
        },
        where,
    )
    base = None
    if "from" in o:
        base = cases.get(o["from"].text)
        if base is None:
            raise Refusal(f"{where}: {at}: -from {o['from'].text}, no case before it")
    module, declared = top
    given_options = o.get("options")
    if isinstance(given_options, _Word):
        chosen = _names(given_options, path, f"{at}: -options")
    elif base is not None:
        chosen = base.options
    elif declared:
        raise Refusal(
            f"{where}: {at}: {module} declares the options {' '.join(declared)}: -options"
            " {<name> ...} states the case's selection, -options {} none"
        )
    else:
        chosen = ()
    try:
        effective = selection(module, chosen)
    except Refusal as refusal:
        raise Refusal(f"{where}: {at}: -options: {refusal}") from None
    texts = dict(base.texts) if base else {}
    for key in _names(o["omit"], path, f"{at}: -omit") if "omit" in o else ():
        if texts.pop(key, None) is None:
            raise Refusal(f"{where}: {at}: -omit {key}, which it is not given")
    scopes: dict[str, str] = {}
    for key, text in _pairs(given, path, at):
        texts[key], scope = _scoped(text)
        if scope is not None:
            scopes[key] = scope
    views = tuple(w.text for w in _items(o["views"], path)) if "views" in o else None
    if views is not None and (not views or not set(views) <= set(VIEWS)):
        raise Refusal(f"{where}: {at}: -views among {' '.join(VIEWS)}")
    widths: dict[str, int] = {}
    for pin, bits in _pairs(o["widths"], path, f"{at}: -widths") if "widths" in o else ():
        if not re.fullmatch(r"[1-9]\d*", bits):
            raise Refusal(f"{where}: {at}: -widths {pin} {{{bits}}} is no number of bits")
        widths[pin] = int(bits)
    generate = tuple(w.text for w in _items(o["generate"], path)) if "generate" in o else None
    if generate == ():
        raise Refusal(f"{where}: {at}: -generate takes a command")
    refused = "refused" in o
    mentions = o["mentions"].text if "mentions" in o else None
    if mentions is not None and (not refused or not _IDENT.fullmatch(mentions)):
        raise Refusal(f"{where}: {at}: -mentions names a parameter, with -refused")
    lacks = _names(o["lacks"], path, f"{at}: -lacks") if "lacks" in o else ()
    if refused and lacks:
        raise Refusal(f"{where}: {at}: a case is refused for one reason, -refused or -lacks")
    if "lacks" in o and (not lacks or any(not _IDENT.fullmatch(u) for u in lacks)):
        raise Refusal(f"{where}: {at}: -lacks takes the names of units")
    tools = _names(o["tools"], path, f"{at}: -tools") if "tools" in o else TOOLS
    if "tools" in o and not refused and not lacks:
        raise Refusal(
            f"{where}: {at}: -tools names the tools that refuse a case, with -refused or -lacks"
        )
    if not set(tools) <= set(TOOLS):
        raise Refusal(f"{where}: {at}: -tools among {' '.join(TOOLS)}")
    if (refused or lacks) and widths:
        raise Refusal(f"{where}: {at}: -widths: the tools read no pin of a case they refuse")
    if refused or lacks:
        _one_change(base, texts, o, effective, where, at, bool(lacks))
    scope = None
    if scopes:
        moved = [k for k in texts if base is None or texts[k] != base.texts.get(k)]
        if not refused or list(scopes) != moved:
            raise Refusal(
                f"{where}: {at}: a scope follows the value a refused case moves, {{<v> <scope>}}"
            )
        scope = next(iter(scopes.values()))
        if mentions is not None and scope == "generator":
            raise Refusal(
                f"{where}: {at}: -mentions: a generator's refusal prints no message of a tool"
            )
        if "tools" in o:
            raise Refusal(f"{where}: {at}: -tools or a scope names who refuses it, not both")
    case = Case(
        name.text,
        {k: _literal(t, where, f"{at}: {k}") for k, t in texts.items()},
        line,
        texts,
        tuple(v for v in VIEWS if v in views) if views else (base.views if base else VIEWS),
        o["part"].text if "part" in o else (base.part if base else None),
        widths,
        generate if generate is not None else (base.generate if base else ()),
        effective,
        refused,
        mentions,
        lacks,
        tuple(t for t in TOOLS if t in tools),
        base.name if base is not None else None,
        scope,
    )
    if not case.elaborations:
        raise Refusal(f"{where}: {at}: -tools {{vivado}} elaborates the synthesis view alone")
    return case


def _one_change(
    base: Case | None,
    texts: dict[str, str],
    o: dict[str, "_Word | bool"],
    chosen: tuple[str, ...],
    where: str,
    at: str,
    lacks: bool,
) -> None:
    """A case the tools refuse is its accepted parent with one change: a parameter
    moved (`-refused`) or an option withheld (`-lacks`), nothing else."""
    if base is None or not base.accepted:
        raise Refusal(
            f"{where}: {at}: a refused case names the accepted case it changes, -from <case>"
        )
    for option in ("omit", "views", "part", "generate"):
        if option in o:
            raise Refusal(
                f"{where}: {at}: -{option}: a refused case keeps its parent's values, views,"
                " part and generator"
            )
    moved = sorted(k for k in set(texts) | set(base.texts) if texts.get(k) != base.texts.get(k))
    if lacks:
        if moved:
            raise Refusal(
                f"{where}: {at}: -lacks withholds an option at its parent's values, but it moves"
                f" {' '.join(moved)}"
            )
        if not set(chosen) < set(base.options) or "options" not in o:
            raise Refusal(f"{where}: {at}: -lacks withholds an option its parent -from takes")
        return
    if len(moved) != 1:
        raise Refusal(
            f"{where}: {at}: -refused moves one parameter of its parent, not"
            f" {' '.join(moved) or 'none'}"
        )
    if "options" in o:
        raise Refusal(f"{where}: {at}: -options: a refused case keeps its parent's options")


def _tie(words: list[_Word], line: int, path: Path) -> Tie:
    where = f"{path}:{line}"
    if len(words) < 2 or not _IDENT.fullmatch(words[0].text) or not words[1].braced:
        raise Refusal(
            f"{where}: tie takes a name, its braced value and -with {{<NAME> {{<v>}} ...}}"
        )
    name, value, *rest = words
    at = f"tie {name.text}"
    o = _options(rest, set(), {"with", "from"}, where)
    if "with" not in o:
        raise Refusal(f"{where}: {at}: -with {{<NAME> {{<v>}} ...}} names its partners")
    partners = _pairs(o["with"], path, f"{at}: -with")
    if not partners or any(n == name.text for n, _ in partners):
        raise Refusal(f"{where}: {at}: -with names one partner or more, other than {name.text}")
    if any(_scoped(v)[1] for _, v in partners):
        raise Refusal(f"{where}: {at}: -with: a scope follows the tie's own value, {{<v> <scope>}}")
    text, scope = _scoped(value.text)
    texts = {name.text: text, **dict(partners)}
    return Tie(
        name.text,
        _literal(text, where, at),
        tuple((n, _literal(v, where, f"{at}: {n}")) for n, v in partners),
        line,
        texts,
        o["from"].text if "from" in o else None,
        scope,
    )


def _unstated(words: list[_Word], line: int, path: Path) -> Unstated:
    where = f"{path}:{line}"
    if len(words) != 4 or words[0].text not in ("element", "relation"):
        raise Refusal(
            f"{where}: unstated takes element|relation, its parameters, its sites and what"
            " it requires"
        )
    names = _names(words[1], path, "unstated")
    if not names:
        raise Refusal(f"{where}: unstated names the parameters it constrains")
    sites = []
    for site in _items(words[2], path):
        file, _, number = site.text.rpartition(":")
        if not file or not number.isdigit():
            raise Refusal(f"{where}: unstated: {site.text} is no file:line")
        sites.append((file, int(number)))
    if not sites or not words[3].text.strip():
        raise Refusal(f"{where}: unstated names its sites and what it requires")
    return Unstated(words[0].text, names, tuple(sites), words[3].text, line)


def _mismatch(words: list[_Word], line: int, path: Path) -> Mismatch:
    where = f"{path}:{line}"
    if len(words) != 4:
        raise Refusal(f"{where}: mismatch takes a module, a port, its sites and a reason")
    sites = []
    for site in _items(words[2], path):
        file, _, number = site.text.rpartition(":")
        if not file or not number.isdigit():
            raise Refusal(f"{where}: mismatch: {site.text} is no file:line")
        sites.append((file, int(number)))
    return Mismatch(words[0].text, words[1].text, tuple(sites), words[3].text, line)


def _reset_edges(words: list[_Word], line: int, path: Path) -> ResetEdges:
    where = f"{path}:{line}: reset_edges"
    if not words or not words[-1].braced:
        raise Refusal(f"{where} ends in why, braced")
    *words, reason = words
    why = " ".join(reason.text.split())
    if not why:
        raise Refusal(f"{where} says why, not {{}}")
    if words and not words[0].text.startswith("-"):
        o = _options(words[1:], set(), {"known"}, f"{path}:{line}")
        edges = _integer(words[0], f"{path}:{line}", "reset_edges")
        if edges < 1:
            raise Refusal(f"{where} {edges}: a reset is seen by one edge or more")
        if "known" not in o or o["known"].text not in KNOWN:
            raise Refusal(f"{where} {edges}: -known {'|'.join(KNOWN)}")
        return ResetEdges(edges, o["known"].text, why, line)
    o = _options(words, set(), {"rule"}, f"{path}:{line}")
    if "rule" not in o:
        raise Refusal(f"{where} takes a number of edges with -known, or -rule")
    name = o["rule"].text
    if Path(name).name != name or not name.endswith(".py"):
        raise Refusal(f"{where}: -rule {name} is not the bare name of a Python file")
    rule = path.parent / name
    if not rule.is_file():
        raise NotFound(f"{where}: -rule {name}: {rule} does not exist")
    return ResetEdges(None, None, why, line, rule)


def component(module: str) -> tuple[Path, str] | None:
    """The packaged IP that is `module` itself (directory, VLNV): the one its closure
    declares under its own name; None where the module is no packaged IP."""
    top = module.rsplit("/", 1)[-1]
    return next((c for c in components(module) if c[1].split(":")[2] == top), None)


def _rule(path: Path) -> Callable[[Mapping[str, Value]], tuple[int, str, str]]:
    """The function of a `-rule` script, its `reset_edges(binding)`. The script runs from
    its source, so that reading an interface writes nothing into the library."""
    script = {"__name__": path.stem, "__file__": str(path)}
    exec(compile(path.read_bytes(), str(path), "exec"), script)
    rule = script.get("reset_edges")
    if not callable(rule):
        raise Refusal(f"{path}: a -rule script has a function reset_edges(binding)")
    return rule


def reset_edges(module: str, binding: Mapping[str, Value]) -> ResetEdges:
    """How long the top `module` must be held in reset at a binding, its parameters'
    values by name (as `literal()` gives them): what its `reset_edges` line states, or
    what the line's rule answers for the binding, then as `edges`, `known` and `why`. A
    parameter the binding leaves out takes the top's default. Refused where the
    interface states no such line, where the rule's binding is none of the top's (a name it does not
    state, a value its type does not hold, a parameter left out that has no default), and
    where the rule refuses it."""
    found = interface(module)
    stated = found.reset_edges
    if stated is None:
        raise Refusal(f"{found.path}: states no reset_edges")
    if stated.rule is None:
        return stated
    where = f"{found.path}:{stated.line}: reset_edges"
    for name, value in binding.items():
        p = found.param(name)
        if p is None:
            raise Refusal(f"{where}: {name} is no stated parameter")
        if not _of_type(p, value):
            raise Refusal(f"{where}: {name} {render(value)} is no value of {p.type}")
    for p in found.params:
        if not p.default and p.name not in binding:
            raise Refusal(f"{where}: the binding omits {p.name}, which has no default")
    try:
        edges, known, why = _rule(stated.rule)(dict(binding))
    except ValueError as error:
        raise Refusal(f"{where}: {stated.rule.name}: {error}") from None
    if isinstance(edges, bool) or not isinstance(edges, int) or edges < 1 or known not in KNOWN:
        raise Refusal(
            f"{where}: {stated.rule.name} answers {edges!r}, {known!r}: a number of edges and"
            f" one of {', '.join(KNOWN)}"
        )
    return replace(stated, edges=edges, known=known, why=why)


def _misplaced(cmd: str, path: Path, directives: Mapping[str, Collection[str]]) -> str:
    """What is wrong with a directive a file of this suffix has not: another of the
    module's files has it, or none."""
    home = next((s for s, known in directives.items() if cmd in known), None)
    if home is None:
        return f"unknown directive {cmd}"
    return f"{cmd} is a directive of {path.with_suffix(home).name}, not of {path.name}"


def _commands(
    path: Path, directives: Mapping[str, Collection[str]] = _DIRECTIVES
) -> Iterator[tuple[str, list[_Word], int]]:
    """The commands of a module's file, each its directive, its words and its line; one
    that `directives` gives another suffix, or none, is refused."""
    for head, *words in _split(path.read_text(), path):
        if head.braced:
            raise Refusal(f"{path}:{head.line}: a braced word where a directive begins")
        if head.text not in directives[path.suffix]:
            raise Refusal(f"{path}:{head.line}: {_misplaced(head.text, path, directives)}")
        yield head.text, words, head.line


def interface(module: str) -> Interface:
    """The interface of the canonical top `module` (`<group>/<top>`), from `<top>.interface`
    beside its .abc. Values are SystemVerilog literals (`literal()`)."""
    abc = _abc_file((ROOT / module).resolve())
    path = abc.with_suffix(".interface")
    if not path.is_file():
        raise NotFound(f"{module}: no interface file {path}")
    params: list[Param] = []
    declarations: list[Declaration] = []
    unstated: list[Unstated] = []
    held: ResetEdges | None = None
    for cmd, words, line in _commands(path):
        where = f"{path}:{line}"
        if cmd == "param":
            p = _param(words, line, path)
            if any(q.name == p.name for q in params):
                raise Refusal(f"{where}: param {p.name} stated twice")
            params.append(p)
        elif cmd in _DECLARING:
            d = _declaration(cmd, words, line, path)
            if any((e.directive, e.named) == (d.directive, d.named) for e in declarations):
                raise Refusal(f"{where}: {cmd} {d.named} declared twice")
            declarations.append(d)
        elif cmd == "unstated":
            unstated.append(_unstated(words, line, path))
        else:
            if held is not None:
                raise Refusal(f"{where}: reset_edges stated twice")
            held = _reset_edges(words, line, path)
    names = {p.name for p in params}
    for p in params:
        where = f"{path}:{p.line}: param {p.name}"
        for extent in p.packed + p.dims:
            if _IDENT.fullmatch(extent) and extent not in names:
                raise Refusal(f"{where}: extent {extent} names no stated parameter")
    clocks = {d.pin for d in declarations if isinstance(d, Clock)}
    for i, d in enumerate(declarations):
        if isinstance(d, Clock):
            continue
        at = f"{path}:{d.line}: {d.directive} {d.named}"
        if not clocks:
            # a clockless top: its streams and pins pass through, nothing is registered
            if isinstance(d, Reset):
                raise Refusal(f"{at}: a reset, but no clock line declares a clock")
            if isinstance(d, (AxiLite, AxiMM)):
                raise Refusal(f"{at}: a registered bus, but no clock line declares a clock")
            if d.clock is not None:
                raise Refusal(
                    f"{at}: registered to the clock {d.clock}, but no clock line declares a clock"
                )
            continue
        if d.clock is None:
            d = declarations[i] = replace(d, clock=CLOCK)
        if d.clock not in clocks:
            raise Refusal(f"{at}: its clock {d.clock} is declared by no clock line")
    for u in unstated:
        for key in u.names:
            if key not in names:
                raise Refusal(f"{path}:{u.line}: unstated: {key} is no stated parameter")
    found = Interface(abc.stem, path, tuple(params), tuple(declarations), tuple(unstated), held)
    declared_pins(found)
    if component(module) is not None:
        if held is None or held.rule is not None or params or declarations or unstated:
            raise Refusal(
                f"{path}: the interface of a packaged IP states a number of reset_edges and"
                " nothing else"
            )
    elif not declarations:
        raise Refusal(f"{path}: states no pin")
    return found


def cases(module: str) -> Cases:
    """What the check holds the interface of the top `module` to, from `<top>.cases` beside
    `<top>.interface`, which is read first. Values are SystemVerilog literals
    (`literal()`)."""
    stated = interface(module)
    path = stated.path.with_suffix(".cases")
    if component(module) is not None:
        if path.exists():
            raise Refusal(f"{path}: a packaged IP has no case")
        return Cases(stated.top, path)
    if not path.is_file():
        raise NotFound(f"{module}: no cases file {path}")
    top = (module, options(module))
    found: dict[str, Case] = {}
    mismatches: list[Mismatch] = []
    ties: list[Tie] = []
    for cmd, words, line in _commands(path):
        if cmd == "case":
            c = _case(words, line, path, found, top)
            found[c.name] = c
        elif cmd == "mismatch":
            mismatches.append(_mismatch(words, line, path))
        else:
            ties.append(_tie(words, line, path))
    for c in found.values():
        where = f"{path}:{c.line}: case {c.name}"
        for key, value in c.parameters.items():
            p = stated.param(key)
            if p is None:
                raise Refusal(f"{where}: {key} is no stated parameter")
            if not _of_type(p, value):
                raise Refusal(f"{where}: {key} {{{c.texts[key]}}} is no value of {p.type}")
            # a case the tools refuse may lie outside a domain: that may be why
            if c.accepted and not _within(p, value, "synthesis" in c.views):
                raise Refusal(f"{where}: {key} {{{c.texts[key]}}} lies outside its stated domain")
        for p in stated.params:
            if not p.default and p.name not in c.parameters:
                raise Refusal(f"{where}: omits {p.name}, which has no default")
        if c.mentions is not None and stated.param(c.mentions) is None:
            raise Refusal(f"{where}: -mentions {c.mentions}, which is no stated parameter")
    accepted = [c for c in found.values() if c.accepted]
    for view in views(module):
        if not any(view in c.views for c in accepted):
            raise Refusal(f"{path}: no accepted case in the {view} view, which the top has")
    for tie in ties:
        where = f"{path}:{tie.line}: tie {tie.name}"
        anchor = found.get(tie.anchor) if tie.anchor is not None else accepted[0]
        if anchor is None or not anchor.accepted:
            raise Refusal(f"{where}: -from {tie.anchor}, which is no case the tools accept")
        for key, value in ((tie.name, tie.value), *tie.partners):
            p = stated.param(key)
            if p is None:
                raise Refusal(f"{where}: {key} is no stated parameter")
            if not _of_type(p, value):
                raise Refusal(f"{where}: {key} {{{tie.texts[key]}}} is no value of {p.type}")
            if not _within(p, value, "synthesis" in anchor.views):
                raise Refusal(
                    f"{where}: {key} {{{tie.texts[key]}}} lies outside its stated domain: a tie"
                    " moves each parameter within it"
                )
            if anchor.texts.get(key) == tie.texts[key]:
                raise Refusal(
                    f"{where}: {key} {{{tie.texts[key]}}} is case {anchor.name}'s own value: a"
                    " tie moves each of its parameters"
                )
    return Cases(stated.top, path, tuple(found.values()), tuple(ties), tuple(mismatches))


def _main(argv: list[str]) -> None:
    usage = __doc__.split("Usage: ")[1].rstrip()
    parser = argparse.ArgumentParser(prog="abc_reader.py", usage=usage, add_help=False)
    parser.add_argument("command", choices=("files", "options", "procedures"))
    parser.add_argument("--view", choices=VIEWS)
    parser.add_argument("--options")
    parser.add_argument("module")
    a = parser.parse_args(argv)
    if (a.command != "files" and a.view) or (a.command == "options" and a.options is not None):
        parser.error(f"{a.command}: no such option")
    selected = None if a.options is None else tuple(n for n in a.options.split(",") if n)
    try:
        if a.command == "files":
            lines = [str(s.path) for s in sources(a.module, a.view, selected)]
        elif a.command == "procedures":
            lines = [str(f) for f in procedures(a.module, selected)]
        else:
            lines = list(options(a.module))
        for line in lines:
            print(line)
    except (Refusal, NotFound) as refusal:
        sys.exit(f"abc_reader.py: {refusal}")


if __name__ == "__main__":
    _main(sys.argv[1:])
