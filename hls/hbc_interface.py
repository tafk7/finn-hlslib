#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""The interface check of the HLS kernels: a header's interface (`<header>.interface`, read by
hbc_reader.interface()) held to the host compiler and to Vitis HLS at its cases
(`<header>.cases`, read by hbc_reader.cases()), and the report of what witnesses each kernel's
overloads. `./run_tests.sh interface <group>/<header>` runs `check` in the build tree, its work
directory `<group>/<header>.interface`.

`check` compiles each case with the host compiler against the Vitis HLS headers:

- an accepted case, the type written by `specialization()` from the case's values: it
  compiles, and the `execute()` the compiler resolved, read back from the object file, is the
  overload the case names, which is the one `overload()` selects;
- a refused case: it does not compile. Where the reader refuses it too, the check says so; a
  case the reader refuses and the compiler accepts fails;
- of each kernel, `finn::reset_csim()` compiles where the interface states what a reset clears,
  and does not where it calls it stateless.

Then Vitis HLS synthesizes one top per overload, whose arguments are the operands themselves,
of the first case that selects it: the direction its report gives each argument, and that of
each stream's TDATA port, are the ones the interface states. `--no-tool` leaves this out.

`report` lists every overload an interface states, each with what witnesses it: its compiled cases,
its synthesized directions, and the tests that call it. Which those are the compiler says: each
configuration of each .hbc file is compiled, and the `execute()` calls of its top read back, and
for its C simulation those of its testbench, which may run other kernels than the top's. A stage
of a test counts where a run of the same sources left its record in build/hls (hbc.tcl). What
has no witness is printed as untested.

A record states the release and the digest of the sources it was made of; `report` leaves out
one of other sources and says so.

Usage: hbc_interface.py check [--no-tool] <group>/<header> <work>
       hbc_interface.py report <work>
       hbc_interface.py digest
       (HLS_INCLUDE: the Vitis HLS headers, include/ beside vitis-run where it is not set)
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import hbc_reader as reader

ROOT = reader.ROOT
BUILD = ROOT.parent / "build" / "hls"
#: the device and clock of the synthesized tops, hbc.tcl's defaults
PART, CLOCK = "xczu3eg-sbva484-1-i", "5"
#: how many compilers run at once
JOBS = int(os.environ.get("MAX_WORKERS", "4"))


#: what a test run is made of, and a check of an interface
SOURCES = (".hpp", ".cpp", ".h", ".hbc", ".tcl")
CHECKED = (*SOURCES, ".interface", ".cases")


def digest(suffixes: Sequence[str] = SOURCES) -> str:
    "The digest of the sources a run is made of, which run_tests.sh takes from here."
    files = [
        "./" + str(p.relative_to(ROOT))
        for p in ROOT.rglob("*")
        if p.suffix in suffixes and p.is_file()
    ]
    total = hashlib.sha256()
    for name in sorted(files, key=os.fsencode):
        total.update((ROOT / name).read_bytes())
    return total.hexdigest()


def _include() -> str:
    "The Vitis HLS headers."
    given = os.environ.get("HLS_INCLUDE")
    if given:
        return given
    tool = shutil.which("vitis-run")
    if tool is None:
        sys.exit("Error: neither HLS_INCLUDE nor vitis-run names the Vitis HLS headers")
    return str(Path(tool).resolve().parents[1] / "include")


# ---------------------------------------------------------------------------------------
# the host compiler


def compiled(source: Path, flags: Sequence[str] = ()) -> str | None:
    "Compiles a source into an object beside it; the first error, None where there is none."
    ran = subprocess.run(
        ["g++", "-std=c++14", "-O0", "-w", *flags, "-I", str(ROOT), "-I", _include()]
        + ["-c", str(source), "-o", str(source.with_suffix(".o"))],
        capture_output=True,
        text=True,
    )
    if ran.returncode == 0:
        return None
    errors = re.findall(r"(?:fatal )?error: (.*)", ran.stderr)
    return errors[0] if errors else (ran.stderr.strip() or f"exit status {ran.returncode}")


def resolved(source: Path, within: str | None = None) -> list[str]:
    """The `execute()` functions called in a compiled source's object, demangled, in the order
    of the calls: those of one function, or of all but a kernel's own."""
    text = subprocess.run(
        ["objdump", "-d", "-r", "-C", "--no-show-raw-insn", str(source.with_suffix(".o"))],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = []
    for part in re.split(r"\n\n", text):
        head = re.match(r"\s*[0-9a-f]+ <(.*)>:", part)
        if head is None:
            continue
        if within is not None and not head[1].startswith(within + "("):
            continue
        caller = _class_of(head[1])
        for call in re.findall(r"R_X86_64_PLT32\s+(.*)", part):
            name = re.sub(r"-0x[0-9a-f]+$", "", call.strip())
            callee = _class_of(name)
            if callee is not None and (within is not None or callee != caller):
                found.append(name)
    return found


def _class_of(function: str) -> str | None:
    "The class of namespace finn whose `execute()` a demangled function is, None for another."
    m = re.match(r"(?:void\s+)?finn::(\w+)", function)
    if m is None:
        return None
    rest = function[m.end() :]
    if rest.startswith("<"):
        rest = rest[reader._closing(rest, 0) if reader._opens("x" + rest, 1) else 0 :]
    return m[1] if re.match(r"::execute\b", rest) else None


def _parts(function: str) -> tuple[str, list[str], list[str]]:
    "A demangled `execute()`: its class, the class's arguments, and its operands' types."
    begin = function.index("finn::") + len("finn::")
    name = re.match(r"\w+", function[begin:])
    assert name is not None
    at = begin + name.end()
    given: list[str] = []
    if function[at] == "<":
        end = _angle(function, at)
        given = reader._split(function[at + 1 : end - 1])
        at = end
    at += len("::execute")
    if function[at] == "<":
        at = _angle(function, at)
    return name[0], given, reader._split(function[at + 1 : function.rindex(")")])


def _angle(text: str, at: int) -> int:
    "The index past the `>` that closes the `<` at `at` of a demangled name."
    depth = 0
    for i in range(at, len(text)):
        depth += {"<": 1, ">": -1}.get(text[i], 0)
        if depth == 0:
            return i + 1
    raise ValueError(text)


def called(function: str) -> tuple[str, str] | None:
    """The kernel and the overload, as the interface names them, that a demangled `execute()` is;
    None where no interface describes its class."""
    name, given, operands = _parts(function)
    try:
        kernel = reader.kernel(name)
    except reader.NotFound:
        return None
    assert isinstance(kernel, reader.Kernel)
    known: dict[str, object] = {}
    rest = list(given)
    for f in kernel.formals:
        if f.pack is None and rest:
            known[f.name] = reader._term(rest.pop(0))
    for local, text in kernel.local.items():
        known.setdefault(local, reader._term(text, known))
    fits = [form.name for form in kernel.overloads if _is(form, operands, known)]
    if len(fits) != 1:
        raise reader.Refusal(f"{function} is {len(fits)} of finn::{name}'s overloads: {fits}")
    return name, fits[0]


def _is(form: Any, operands: Sequence[str], known: Mapping[str, object]) -> bool:
    "Whether operands' demangled types are those of an overload."
    stated = [o for o in form.operands if not o.pack]
    packed = next((o for o in form.operands if o.pack), None)
    if packed is not None:
        at = form.operands.index(packed)
        tail = len(form.operands) - at - 1
        count = len(operands) - len(stated)
        if count < 0:
            return False
        stated = [*form.operands[:at], *[packed] * count, *form.operands[at + 1 :]]
        assert tail == 0 or stated[-tail:] == list(form.operands[-tail:])
    if len(stated) != len(operands):
        return False
    free: dict[str, object] = dict.fromkeys(form.own)
    for o, given in zip(stated, operands, strict=True):
        stream = given.startswith("hls::stream")
        carried = {
            "stream": stream and given.endswith("&") and not given.endswith("const&"),
            "streams": stream and given.endswith("]"),
            "memory": given.rstrip().endswith("*") or given.endswith("const"),
            "table": not stream or "const" in given,
            "register": not stream and given.endswith("&") and "const" not in given,
            "value": not stream,
        }[o.carried]
        if not carried:
            return False
        text = reader._beats(given) if stream and o.carried in ("stream", "streams") else given
        text = re.sub(r"\([^()]*\)|\[[^\]]*\]|[*&]", " ", text)
        here = dict.fromkeys(form.own) if o.pack else free
        pattern = reader._term(re.sub(r"\[[^\]]*\]", " ", o.text), known)
        if o.carried != "value" and not reader._agrees(_plain(pattern), reader._term(text), here):
            return False
    return True


@lru_cache(maxsize=None)
def _aliases() -> frozenset[str]:
    "The alias templates a declaration may name, which a demangled type spells out."
    declared = (d for p in ROOT.rglob("*.hpp") for d in reader._header(p).items())
    return frozenset(name for name, d in declared if d.kind == "alias") | {"qdma_axis"}


def _plain(term: object) -> object:
    "A declaration's type, open where it names an alias."
    if isinstance(term, reader._Term):
        if term.name in _aliases():
            return None
        return reader._Term(term.name, tuple(_plain(a) for a in term.args))  # type: ignore[arg-type]
    return term


# ---------------------------------------------------------------------------------------
# a case as C++


def _written(kernel: Any, binding: Mapping[str, Any]) -> str:
    "The type at a case's values as they stand, without the reader's checks."
    out: list[str] = []
    for f in kernel.formals:
        for value in (binding.get(f.name, ()),):
            if isinstance(value, str):
                out.append(value)
            else:
                out += [w for v in value for w in ((v,) if isinstance(v, str) else v)]
    return "finn::" + kernel.name + ("<%s>" % ", ".join(out) if out else "")


def _parameters(kernel: Any, operands: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    "A function's parameters for the operands, in the header's order, and their names."
    order = [o.name for o in kernel.overloads[0].operands]
    for form in kernel.overloads:
        if {*operands} <= {o.name for o in form.operands}:
            order = [o.name for o in form.operands if o.name in operands]
            break
    declared, names = [], []
    for name in order:
        given = operands[name]
        for i, text in enumerate([given] if isinstance(given, str) else given):
            each = name if isinstance(given, str) else f"{name}_{i}"
            extents = re.search(r"((?:\[[^\]]*\])+)$", text)
            if text.startswith("hls::stream") and extents:
                declared.append(f"{text[: extents.start()]} (&{each}){extents[1]}")
            elif extents:
                declared.append(f"{text[: extents.start()]} {each}{extents[1]}")
            elif text.endswith("*") or text.split("<")[0] in (
                "unsigned",
                "float",
                "ap_uint",
                "bool",
            ):
                by = "" if text.endswith("*") or not _register(kernel, name) else "&"
                declared.append(f"{text} {by}{each}")
            else:
                declared.append(f"{text} &{each}")
            names.append(each)
    return declared, names


def _register(kernel: Any, name: str) -> bool:
    return any(
        o.carried == "register" for v in kernel.overloads for o in v.operands if o.name == name
    )


def source(kernel: Any, case: Any, spelled: str, function: str, pragmas: Iterable[str] = ()) -> str:
    "A function that runs a case's object on its own parameters, the case's operands."
    declared, names = _parameters(kernel, case.operands)
    lines = [f'#include "{kernel.header}"', '#include "tensor.hpp"']
    lines += [f"#include {h}" if h.startswith("<") else f'#include "{h}"' for h in case.includes]
    lines.append(f"static {spelled}  object{f' = {case.init}' if case.init else ''};")
    lines.append(f"void {function}({', '.join(declared)}) {{")
    lines += pragmas
    if kernel.reset is not None:
        lines.append("FINN_RESET(object)")
    lines += [f"\tobject.execute({', '.join(names)});", "}"]
    return "\n".join(lines) + "\n"


def check_case(kernel: Any, case: Any, work: Path) -> dict[str, Any]:
    "A case held to the compiler: its record, with `faults`, what contradicts the files."
    record: dict[str, Any] = {"kernel": kernel.name, "case": case.name, "faults": []}
    faults = record["faults"]
    refusal, selected, spelled = None, None, _written(kernel, case.binding)
    try:
        by_name = reader.specialization(kernel, case.binding)
        selected = reader.overload(kernel, case.binding, case.operands).name
        spelled = by_name
    except reader.Refusal as error:
        refusal = str(error).split("\n")[0]
    unit = work / f"{kernel.name}-{case.name}.cpp"
    unit.write_text(source(kernel, case, spelled, "use"))
    error = compiled(unit)
    record.update(type=spelled, reader=refusal, compiler=error)
    if case.refused is None:
        record["overload"] = case.calls
        if refusal is not None:
            faults.append(f"the reader refuses it: {refusal}")
        elif selected != case.calls:
            faults.append(f"the reader selects {selected}, the case names {case.calls}")
        if error is not None:
            faults.append(f"it does not compile: {error}")
            return record
        found = [called(f) for f in resolved(unit, "use")]
        record["resolved"] = found
        if found != [(kernel.name, case.calls)]:
            faults.append(f"the compiler resolved {found}, the case names {case.calls}")
    else:
        record["refused"] = case.refused
        if error is None:
            faults.append(
                "the compiler accepts it" + (f"; the reader does not: {refusal}" if refusal else "")
            )
    return record


def check_reset(kernel: Any, case: Any, work: Path) -> dict[str, Any]:
    "Whether the kernel's object has state a reset clears, by the compiler."
    unit = work / f"{kernel.name}.reset.cpp"
    text = source(kernel, case, reader.specialization(kernel, case.binding), "use")
    unit.write_text(text + "void clear() { finn::reset_csim(object); }\n")
    error = compiled(unit)
    faults = []
    if (error is None) != (kernel.reset is not None):
        said = "stateless" if kernel.reset is None else f"reset {{{kernel.reset}}}"
        faults.append(f"the interface says {said}; reset_csim(): {error or 'compiles'}")
    return {"kernel": kernel.name, "reset": kernel.reset, "compiler": error, "faults": faults}


# ---------------------------------------------------------------------------------------
# Vitis HLS


def directions(kernel: Any, form: Any, case: Any, work: Path) -> dict[str, Any]:
    """The interface Vitis HLS gives a top whose arguments are an overload's operands, held to
    the directions the interface states."""
    record: dict[str, Any] = {
        "kernel": kernel.name, "overload": form.name, "case": case.name, "faults": []
    }  # fmt: skip
    faults = record["faults"]
    at = work / f"{kernel.name}.{form.name}"
    at.mkdir(parents=True)
    ports = {
        each: o
        for o in form.operands
        if o.name in case.operands
        for each in (
            [o.name]
            if isinstance(case.operands[o.name], str)
            else [f"{o.name}_{i}" for i in range(len(case.operands[o.name]))]
        )
    }
    pragmas = ["#pragma HLS interface ap_ctrl_none port=return"]
    for name, o in ports.items():
        if o.carried in ("stream", "streams"):
            pragmas.append(f"#pragma HLS interface axis port={name}")
        elif o.carried == "memory":
            pragmas = pragmas[1:] if pragmas[0].endswith("port=return") else pragmas
            pragmas.append(f"#pragma HLS interface m_axi port={name} depth=1024 offset=slave")
    (at / "top.cpp").write_text(
        source(kernel, case, reader.specialization(kernel, case.binding), "top", pragmas)
    )
    (at / "top.tcl").write_text(
        "open_project -reset top.hls\n"
        f"add_files -cflags {{-std=c++14 -I{ROOT}}} top.cpp\n"
        "set_top top\nopen_solution sol1 -reset\n"
        f"set_part {PART}\ncreate_clock -period {CLOCK} -name default\n"
        'csynth_design\nputs "RELEASE [version -short]"\nexit\n'
    )
    with (at / "top.log").open("w") as log:
        status = subprocess.run(
            ["vitis-run", "--mode", "hls", "--tcl", "top.tcl"],
            cwd=at, stdout=log, stderr=subprocess.STDOUT,
        ).returncode  # fmt: skip
    text = (at / "top.log").read_text(errors="replace")
    release = re.search(r"^RELEASE (\S+)", text, re.M)
    if status or release is None:
        errors = re.findall(r"^ERROR: .*", text, re.M)
        faults.append(f"it is not synthesized: {errors[0] if errors else f'exit status {status}'}")
        return record
    record["release"] = release[1]
    report = at / "top.hls" / "sol1" / "syn" / "report"
    record["arguments"] = arguments((report / "csynth.rpt").read_text())
    record["interfaces"] = interfaces((report / "csynth.rpt").read_text())
    record["tdata"] = tdata((report / "top_csynth.xml").read_text())
    for name, o in ports.items():
        stated = "inout" if o.reads and o.writes else "out" if o.writes else "in"
        given = record["arguments"].get(name)
        if given != stated:
            faults.append(f"{name}: the interface says {stated}, Vitis HLS's report {given}")
        if o.carried in ("stream", "streams"):
            names = [f"{port}_TDATA" for port in record["interfaces"].get(name, [])]
            pins = {p: record["tdata"][p] for p in names if p in record["tdata"]}
            if not pins or len(pins) != len(names) or set(pins.values()) != {stated}:
                faults.append(
                    f"{name}: the interface says {stated}, the ports {pins or 'have no TDATA'}"
                )
    return record


def arguments(report: str) -> dict[str, str]:
    "The direction of each argument of the top, from the synthesis report's table of them."
    return {cells[0]: cells[1] for cells in _table(report, "Top Function Arguments")}


def interfaces(report: str) -> dict[str, list[str]]:
    """The names of each argument's interfaces in the RTL, from the synthesis report's table of
    them: the tool renames one that an HDL reserves (`in` is `in_r`), and an array has several."""
    found: dict[str, list[str]] = {}
    for argument, port, kind, *_ in _table(report, "SW-to-HW Mapping"):
        if kind == "interface":
            found.setdefault(argument, []).append(port)
    return found


def _table(report: str, title: str) -> list[list[str]]:
    "The rows of one of the report's tables, their cells without the spaces around them."
    begin = report.index(f"* {title}")
    lines = report[begin : report.index("\n\n", begin)].splitlines()
    rows = [[c.strip() for c in line.split("|")[1:-1]] for line in lines if line.startswith("|")]
    return rows[1:]


def tdata(report: str) -> dict[str, str]:
    "The direction of each TDATA port of the top, from the synthesis report."
    ports = ElementTree.fromstring(report).iter("RtlPorts")
    found = {(p.findtext("name") or ""): (p.findtext("Dir") or "") for p in ports}
    return {name: way for name, way in found.items() if name.endswith("_TDATA")}


# ---------------------------------------------------------------------------------------
# the check of a header


def check(header: str, work: Path, tool: bool) -> int:
    try:
        kernels, uses = reader.interface(header).kernels, reader.cases(header)
    except (reader.Refusal, reader.NotFound) as refusal:
        print(f"Error: {refusal}")
        return 1
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    named = {k.name: k for k in kernels}
    first: dict[tuple[str, str], Any] = {}
    for c in uses:
        if c.calls is not None:
            first.setdefault((c.kernel, c.calls), c)
    with ThreadPoolExecutor(JOBS) as pool:
        cases = list(pool.map(lambda c: check_case(named[c.kernel], c, work), uses))
        resets = list(
            pool.map(lambda k: check_reset(k, first[k.name, k.overloads[0].name], work), kernels)
        )
    tops = [
        directions(k, form, first[k.name, form.name], work)
        for k in kernels
        for form in k.overloads
        if tool
    ]
    faults = 0
    for kind, records in (("case", cases), ("reset", resets), ("direction", tops)):
        for r in records:
            name = " ".join(str(r[k]) for k in ("kernel", "case", "overload") if r.get(k))
            for fault in r["faults"]:
                faults += 1
                print(f"Error: {header}: {kind} {name}: {fault}")
    (work / "record.json").write_text(
        json.dumps(
            {
                "header": header,
                "sources": digest(CHECKED),
                "cases": cases,
                "resets": resets,
                "tops": tops,
            },
            indent=1,
        )
        + "\n"
    )
    refused = [c for c in cases if "refused" in c]
    print(
        f"hbc: interface {header}: {len(cases) - len(refused)} cases accepted and {len(refused)} refused,"
        f" {sum(c['reader'] is not None for c in refused)} of them by the reader;"
        f" {len(tops)} of {sum(len(k.overloads) for k in kernels)} overloads synthesized;"
        f" {faults} faults"
    )
    return 1 if faults else 0


# ---------------------------------------------------------------------------------------
# the report


def tests() -> list[dict[str, Any]]:
    "Every configuration of every .hbc file, as run_test takes it: its options, all filled in."
    found: list[dict[str, Any]] = []
    for hbc in sorted(ROOT.rglob("*.hbc")):
        listed = subprocess.run(
            ["tclsh", str(hbc)],
            env={**os.environ, "HBC_LIST": "1", "HBC_CONFIG": ""},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for block in listed.split("TEST\t")[1:]:
            kernel, *lines = block.split("\n")
            options = dict(line.split("\t", 1) for line in lines if line.startswith("-"))
            group = str(hbc.parent.relative_to(ROOT))
            config = options["-config"]
            found.append(
                {
                    "name": f"{group}/{kernel}" + (f"@{config}" if config else ""),
                    "record": f"{group}/{kernel}" + (f"_{config}" if config else "") + ".passed",
                    "directory": hbc.parent,
                    **{k.removeprefix("-"): v for k, v in options.items()},
                }
            )
    return found


def _tested(test: dict[str, Any], work: Path) -> dict[str, Any]:
    """A test with the overloads its top calls, those its C simulation runs, its testbench's
    among them, and the kernels its testbench resets."""
    flags = [f"-std={test['std']}", *_words(test["cflags"]), "-I", str(test["directory"])]
    calls: dict[str, set[tuple[str, str]]] = {"src": set(), "tb": set()}
    cleared: set[str] = set()
    error = None
    for part in ("src", "tb") if "csim" in test["stages"].split() else ("src",):
        unit = work / f"{test['name'].replace('/', '-').replace('@', '-')}-{part}.cpp"
        unit.write_text(
            "".join(f'#include "{test["directory"] / name}"\n' for name in test[part].split())
        )
        error = error or compiled(unit, flags)
        if error is None:
            calls[part] = {c for c in map(called, resolved(unit)) if c is not None}
            text = subprocess.run(
                ["nm", "-C", str(unit.with_suffix(".o"))],
                capture_output=True, text=True, check=True,
            ).stdout  # fmt: skip
            cleared |= set(re.findall(r"finn::reset_csim<finn::(\w+)", text))
    code = "".join((test["directory"] / t).read_text() for t in test["tb"].split())
    code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", code, flags=re.S)
    if not re.search(r"\b\w+_reset\b|\breset_csim\s*\(", code):
        cleared = set()
    stages = {}
    record = BUILD / test["record"]
    for line in record.read_text().splitlines() if record.is_file() else ():
        stage, release, of = line.split()
        stages[stage] = (release, of == digest())
    return {
        **test,
        "calls": calls["src"],
        "simulated": calls["src"] | calls["tb"],
        "error": error,
        "resets": cleared,
        "ran": stages,
    }


def _words(text: str) -> list[str]:
    "The words of a Tcl list of compiler flags (no flag holds a blank)."
    return re.sub(r"[{}]", " ", text).split()


def report(work: Path) -> int:
    work.mkdir(parents=True, exist_ok=True)
    now = digest(CHECKED)
    with ThreadPoolExecutor(JOBS) as pool:
        found = list(pool.map(lambda t: _tested(t, work), tests()))
    rows, other = [], set()
    for header in reader.headers():
        path = BUILD / f"{header}.interface" / "record.json"
        record = json.loads(path.read_text()) if path.is_file() else None
        if record is not None and record["sources"] != now:
            other.add(header)
            record = None
        for kernel in reader.interface(header).kernels:
            for form in kernel.overloads:
                rows.append(_row(kernel, form, record, found))
    none = ("untested", "not run", "other sources")
    whole = [r for r in rows if not set(r[2:7]) & set(none)]
    print(
        f"{len(whole)} of {len(rows)} overloads of {len({r[0] for r in rows})} kernels have every"
        " witness a test of this library can give; none can give the reset in RTL, since a"
        " co-simulation cannot reset a top mid-stream"
    )
    if other:
        print(f"left out, checked with other sources: {', '.join(sorted(other))}")
    broken = [t for t in found if t["error"]]
    for t in broken:
        print(f"not read, its top does not compile: {t['name']}: {t['error']}")
    heads = (
        "kernel",
        "overload",
        "compiled",
        "directions",
        "C simulation",
        "co-simulation",
        "reset in C",
        "reset in RTL",
        "tests",
    )
    table = [heads, *rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(heads) - 1)]
    for r in table:
        print("  ".join([*(c.ljust(w) for c, w in zip(r, widths, strict=False)), r[-1]]).rstrip())
    return 1 if broken else 0


def _row(kernel: Any, form: Any, record: Any, found: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    "An overload's row: what witnesses it, `untested` where nothing does."
    compiled_, ways = "untested", "untested"
    if record is not None:
        cases = [c for c in record["cases"] if c["kernel"] == kernel.name and not c["faults"]]
        accepted = [c for c in cases if c.get("overload") == form.name]
        refused = [c for c in cases if "refused" in c]
        if accepted:
            compiled_ = f"{len(accepted)}, {len(refused)} refused"
        tops = [
            t
            for t in record["tops"]
            if (t["kernel"], t["overload"]) == (kernel.name, form.name) and not t["faults"]
        ]
        if tops:
            ways = tops[0]["release"]
    simulated = [
        t for t in found if "csim" in t["stages"] and (kernel.name, form.name) in t["simulated"]
    ]
    called_ = [t for t in found if (kernel.name, form.name) in t["calls"]]

    def stage(name: str, mine: Sequence[dict[str, Any]]) -> str:
        ran = {t["ran"][name] for t in mine if name in t["ran"]}
        good = sorted({release for release, same in ran if same})
        if good:
            return ", ".join(good)
        if ran:
            return "other sources"
        return "not run" if any(name in t["stages"].split() for t in mine) else "untested"

    reset = "stateless"
    if kernel.reset is not None:
        resetting = [t for t in simulated if kernel.name in t["resets"]]
        reset = "untested"
        if resetting:
            good = {
                r for t in resetting for s, (r, same) in t["ran"].items() if s == "csim" and same
            }
            reset = ", ".join(sorted(good)) or "not run"
    return (
        kernel.name, form.name, compiled_, ways, stage("csim", simulated), stage("cosim", called_),
        reset, "stateless" if kernel.reset is None else "untested",
        ", ".join(t["name"] for t in found if t in simulated or t in called_) or "none",
    )  # fmt: skip


def _main(argv: Sequence[str]) -> int:
    assert __doc__ is not None
    parser = argparse.ArgumentParser(
        prog="hbc_interface.py", usage=__doc__.split("Usage: ")[1].rstrip()
    )
    parser.add_argument("command", choices=("check", "report", "digest"))
    parser.add_argument("--no-tool", action="store_true")
    parser.add_argument("rest", nargs="*")
    a = parser.parse_intermixed_args(argv)
    if a.command == "digest":
        print(digest())
        return 0
    if len(a.rest) != {"check": 2, "report": 1}[a.command]:
        parser.error("the arguments do not fit the command")
    if a.command == "report":
        return report(Path(a.rest[0]).resolve())
    return check(a.rest[0], Path(a.rest[1]).resolve(), not a.no_tool)


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
