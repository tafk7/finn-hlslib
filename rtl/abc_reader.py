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

Usage: abc_reader.py files [--view synthesis|simulation] <group>/<module>
       (prints the sources, one per line; all of them without --view)
"""

import os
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
