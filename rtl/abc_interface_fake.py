#!/usr/bin/env python3
# Copyright (C) Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Stand-ins for XSim and Vivado, for abc_interface_test.py: run as `xvlog`, `xvhdl`,
`xelab`, `xsim` or `vivado` (its first argument), each prints what the tool prints for
a top described by a model, a Python file `ABC_FAKE_MODEL` names, in the forms
Vivado and XSim 2024.2 and 2026.1 print (`ABC_FAKE_RELEASE`, 2024.2 by default).

A model states:

- `PARAMS`: each parameter's type (`int unsigned`, `int`, `bit`, `string`, `untyped`),
  its default (None where it has none, a function of the other values where it
  follows them) and, for an unpacked array, a function giving its extent;
  `LOCALPARAMS`, each constant's value; `FILE`, the source its events name; `SCOPE`,
  the path under the instance that `%m` names;
- `pins(p)`: each pin's direction and ranges at the parameters' values `p`;
- `check(p, tool, view, units, sources)`: the events of an elaboration (`units` those
  the analysed or read sources declare, `sources` their paths), each a tuple:
  `("error", message)`, a `$error` in a generate scope; `("fatal", message)`, a
  `$fatal` in one; `("initial", message)`, a `$error` in an initial block; `("display",
  text)`, a line printed at the step; `("id", id, text)`, an error of the tool;
  `("cw", id, text)`, a critical warning of the tool; `("stray", id, text)`, an error
  line the tool prints while it exits with 0; `("abort", text)`, a crash; `("signal",
  name)`, the tool ended by that signal after what it printed; `("vhdl", severity,
  message)`, a VHDL assertion, which XSim reports at its step (`failure` stopping it)
  and Vivado's RTL elaboration not at all;
- optionally `ANALYSIS_CW`, a critical warning XSim's analysis of `FILE` prints;
  `UNLISTED`, the parameters Vivado's cell does not list as properties;
  `units(p)`, the units the design instantiates; `census(p)`, Vivado's leaf
  cells (name, ref, group, sequential), its black boxes and the cells on a loop;
  `bench(active)`, the line a reset's bench prints where the bench asserts the reset
  at `active` (`1'b0` or `1'b1`).

Nothing but the tools' texts is emulated: a `$display` of the check's readout is
answered from the model by the kind of reading it asks for.
"""

import importlib.util
import json
import os
import re
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("abc_reader", HERE / "abc_reader.py")
reader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reader)

RELEASE = os.environ.get("ABC_FAKE_RELEASE", "2024.2")
_UNIT = re.compile(
    r"^\s*(?:module|interface|package)\s+([A-Za-z_][A-Za-z0-9_$]*)|^\s*entity\s+(\w+)\s+is\b",
    re.MULTILINE | re.IGNORECASE,
)


def model():
    spec = importlib.util.spec_from_file_location("model", os.environ["ABC_FAKE_MODEL"])
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def split_top(text: str) -> list[str]:
    """Items separated by commas outside braces, parentheses and strings."""
    out, depth, start, i = [], 0, 0, 0
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        elif c == "," and depth == 0:
            out.append(text[start:i])
            start = i + 1
        i += 1
    if text[start:].strip():
        out.append(text[start:])
    return out


def wrapper(path: Path) -> tuple[str, dict[str, dict[str, str]], list[str]]:
    """A wrapper's module name, its instances' parameter texts and its body's lines."""
    lines = path.read_text().splitlines()
    name = next(re.match(r"module (\w+);", x).group(1) for x in lines if x.startswith("module "))
    instances = {}
    for line in lines:
        hit = re.match(r"^\t(\w+) #\((.*)\) (\w+) \((.*)\);$", line)
        if hit:
            assoc = {}
            for item in split_top(hit.group(2)):
                m = re.match(r"\s*\.(\w+)\((.*)\)\s*$", item, re.DOTALL)
                assoc[m.group(1)] = m.group(2)
            instances[hit.group(3)] = assoc
    return name, instances, lines


def value_of(text: str):
    """A parameter's value from its literal; a fill as ('fill', element)."""
    fill = re.match(r"'\{default: (.*)\}$", text.strip())
    if fill:
        return ("fill", reader.literal(fill.group(1)))
    return reader.literal(text)


def spec(m, name: str) -> tuple:
    entry = tuple(m.PARAMS[name])
    return entry + (None,) * (3 - len(entry))


def effective(m, given: dict[str, str]) -> tuple[dict, list[tuple[str, str]]]:
    """An instance's values and the errors and warnings of its binding."""
    out, problems = {}, []
    for name, text in given.items():
        if name in getattr(m, "LOCALPARAMS", {}):
            problems.append(("ERROR", f"[VRFC 10-2858] localparam '{name}' cannot be overwritten"))
        elif name not in m.PARAMS:
            problems.append(
                ("WARNING", f"[VRFC 10-2861] module 'top' does not have a parameter named {name}")
            )
        else:
            out[name] = value_of(text)
    for name in m.PARAMS:
        default = spec(m, name)[1]
        if name not in out:
            if default is None:
                problems.append(
                    ("ERROR", f"[VRFC 10-3617] parameter '{name}' has no actual or default value")
                )
            elif not callable(default):
                out[name] = default
    for name in m.PARAMS:
        default = spec(m, name)[1]
        if name not in out and callable(default):
            out[name] = default(out)
    for name in m.PARAMS:
        extent = spec(m, name)[2]
        if extent is not None and isinstance(out.get(name), tuple) and out[name][:1] == ("fill",):
            out[name] = (out[name][1],) * extent(out)
    return out, problems


def state(directory: Path) -> dict:
    path = directory / "xsim.dir" / "fake.json"
    return json.loads(path.read_text()) if path.is_file() else {"sources": [], "units": []}


def save(directory: Path, data: dict) -> None:
    (directory / "xsim.dir").mkdir(exist_ok=True)
    (directory / "xsim.dir" / "fake.json").write_text(json.dumps(data))


def source_file(m, sources: list[str]) -> str:
    want = getattr(m, "FILE", "top.sv")
    return next((s for s in sources if s.endswith("/" + want)), sources[0] if sources else want)


def analyse(argv: list[str]) -> int:
    cwd = Path.cwd()
    data = state(cwd)
    print(f"INFO: [VRFC 10-2263] Analyzing file{'s' if len(argv) > 1 else ''}")
    for arg in argv:
        if arg.startswith("-"):
            continue
        path = Path(arg)
        if not path.is_absolute() or not path.is_file():
            continue
        data["sources"].append(str(path))
        for hit in _UNIT.finditer(path.read_text(errors="replace")):
            data["units"].append((hit.group(1) or hit.group(2)).lower())
    m = model()
    if getattr(m, "ANALYSIS_ERROR", None) and any(a.endswith(m.FILE) for a in argv):
        print(f"ERROR: [VRFC 10-4982] {m.ANALYSIS_ERROR} [{argv[-1]}:3]")
        return 1
    if getattr(m, "ANALYSIS_CW", None) and any(a.endswith(m.FILE) for a in argv):
        print(f"CRITICAL WARNING: [VRFC 10-3091] {m.ANALYSIS_CW} [{argv[-1]}:3]")
    save(cwd, data)
    return 0


def events_of(m, values, tool, view, units, sources) -> list[tuple]:
    found = [u for u in getattr(m, "units", lambda p: [])(values) if u.lower() not in units]
    out = [("missing", u) for u in found]
    return out + list(m.check(values, tool, view, units, sources))


def xelab(argv: list[str]) -> int:
    cwd = Path.cwd()
    print(f"Vivado Simulator v{RELEASE}.0")
    name = next(a[len("work.") :] for a in argv if a.startswith("work.") and a != "work.glbl")
    m = model()
    data = state(cwd)
    src = source_file(m, data["sources"])
    module, instances, _ = wrapper(cwd / f"{name}.sv")
    snap = {"name": module, "instances": {}, "source": src}
    failed = False
    for inst, given in instances.items():
        values, problems = effective(m, given)
        for level, text in problems:
            print(f"{level}: {text} [{cwd / (name + '.sv')}:2]")
            failed = failed or level == "ERROR"
        if any(level == "ERROR" for level, _ in problems):
            continue
        path = f"{module}.{inst}{getattr(m, 'SCOPE', '')}"
        events = events_of(m, values, "xsim", "synthesis", data["units"], data["sources"])
        for e in events:
            if e[0] == "missing":
                print(
                    f"ERROR: [VRFC 10-2063] Module <{e[1]}> not found while processing module "
                    f"instance <u> [{src}:5]"
                )
                failed = True
            elif e[0] == "error":
                print(
                    f"ERROR: [XSIM 43-4462] File {src}, line 3: $error : {e[1].replace('%m', '')}"
                )
                failed = True
            elif e[0] == "fatal":
                print(f"ERROR: [VRFC 10-8279] $fatal : {e[1].replace('%m', path)} [{src}:4]")
                failed = True
            elif e[0] == "id":
                print(f"ERROR: [{e[1]}] {e[2]}")
                failed = True
            elif e[0] == "cw":
                print(f"CRITICAL WARNING: [{e[1]}] {e[2]}")
            elif e[0] == "stray":
                print(f"ERROR: [{e[1]}] {e[2]}")
            elif e[0] == "signal":
                sys.stdout.flush()
                os.kill(os.getpid(), getattr(signal, e[1]))
            elif e[0] == "abort":
                print(f"FATAL_ERROR: {e[1]}")
                return 1
        snap["instances"][inst] = {
            "values": values,
            "events": [list(e) for e in events if e[0] in ("initial", "display", "vhdl")],
            "path": path,
        }
    if failed:
        print(
            "ERROR: [XSIM 43-3322] Static elaboration of top level Verilog design unit(s) in "
            "library work failed."
        )
        return 1
    (cwd / "xsim.dir" / f"snap_{name}.json").write_text(json.dumps(snap))
    return 0


def typename(kind: str) -> str:
    return {"int unsigned": "int", "untyped": ""}.get(kind, kind)


def _bytes(value) -> bytes:
    if isinstance(value, str):
        return value.encode("latin-1")
    return (value & 0xFFFFFFFF).to_bytes(4, "big")


def printf(fmt: str, args: list) -> str:
    out, k, i = [], 0, 0
    fmt = fmt.encode().decode("unicode_escape")
    while i < len(fmt):
        hit = re.match(r"%(0?)(d|s|h|b|%)", fmt[i:])
        if hit is None:
            out.append(fmt[i])
            i += 1
            continue
        if hit.group(2) == "%":
            out.append("%")
        else:
            out.append(str(args[k]))
            k += 1
        i += len(hit.group(0))
    return "".join(out)


def scalar(value):
    """An array's first element; a scalar itself."""
    while isinstance(value, list | tuple):
        value = value[0]
    return value


def readout(m, snap: dict, line: str) -> str | None:
    """A readout's $display answered from the model, None where it is none of them."""
    hit = re.search(r'\$display\("((?:[^"\\]|\\.)*)"(?:,\s*(.*))?\);\s*$', line)
    if hit is None:
        return None
    fmt, args = hit.group(1), hit.group(2) or ""
    refs = re.findall(r"\b(\w+)\.(\w+)", args)
    if not refs:
        return printf(fmt, [])
    inst, param = refs[0]
    data = snap["instances"].get(inst)
    if data is None or param not in m.PARAMS:
        return None
    kind, _, extent = spec(m, param)
    value = data["values"][param]
    read = fmt.split("\\t")[1] if "\\t" in fmt else ""
    if read == "TYPENAME":
        n = len(value) if extent is not None else 0
        vals = [typename(kind) + (f"$[0:{n - 1}]" if extent is not None else "")]
    elif read == "STRING":
        vals = [len(value), _bytes(value).hex() or "00"]
    elif read == "SIGNED":
        vals = [1 if kind == "int" else 0]
    elif read == "UNTYPED":
        b = _bytes(value)
        vals = [8 * len(b) if isinstance(value, str) else 32, b.hex()]
    elif read == "BOUND":
        expr = re.sub(r"\b\w+\.(\w+)", r"\1", args)
        vals = [eval(expr, {}, dict(data["values"]))]
    else:
        return None
    return printf(fmt, vals)


def listed(kind: str, value, extent) -> tuple[str, str] | None:
    """A parameter's describe ranges and value as XSim lists them; None for a string."""
    if kind == "string":
        return None
    unpacked = f"[0:{len(value) - 1}]" if extent is not None else ""
    if kind == "bit":
        packed, text = "", lambda v: str(v)
    elif kind == "untyped" and isinstance(scalar(value), str):
        packed, text = f"[{8 * max(1, len(scalar(value))) - 1}:0]", lambda v: v or " "
    else:
        packed, text = "[31:0]", lambda v: str(v)
    if extent is not None:
        return unpacked + packed, "'{" + ", ".join(text(v) for v in value) + "}"
    return packed, text(value)


def xsim(argv: list[str]) -> int:
    cwd = Path.cwd()
    print(f"****** xsim v{RELEASE} (64-bit)")
    m = model()
    path = cwd / "xsim.dir" / f"{argv[0]}.json"
    if not path.is_file():
        print(f"ERROR: [XSIM 43-3225] Cannot find design unit {argv[0]}")
        return 1
    snap = json.loads(path.read_text())
    name = snap["name"]
    _, _, lines = wrapper(cwd / f"{name}.sv")
    body = "\n".join(lines)
    if "-tclbatch" in argv:
        script = (cwd / argv[argv.index("-tclbatch") + 1]).read_text()
        inst = re.search(r"get_objects /\w+/(\w+)/\*", script).group(1)
        values = snap["instances"][inst]["values"]
        for pin, (direction, ranges) in m.pins(values).items():
            r = "".join(f"[{a}:{b}]" for a, b in ranges)
            print(f"FACT\t    Port({direction.upper()}): {{{pin}{r}}}\t")
        for p in m.PARAMS:
            kind, _, extent = spec(m, p)
            shown = listed(kind, values[p], extent)
            if shown is not None:
                print(f"FACT\t    Parameter: {{{p}{shown[0]}}}\t{shown[1]}")
        for p, value in getattr(m, "LOCALPARAMS", {}).items():
            print(f"FACT\t    Parameter: {{{p}[31:0]}}\t{value}")
    if "ABC_RESET" in body:
        if "ABC_RESET\\tnothing" in body:
            print("ABC_RESET\tnothing")
        else:
            active = None
            for i, line in enumerate(lines):
                if "repeat (4)" in line:
                    active = re.search(r"= (1'b[01]);", lines[i - 1]).group(1)
                    break
            print(m.bench(active))
        print("ABC_INTERFACE_STEP")
        print(f'$finish called at time : 700 ns : File "{cwd / (name + ".sv")}" Line 9')
        return 0
    for data in snap["instances"].values():
        for e in data["events"]:
            if e[0] == "vhdl":
                print(f"{e[1].capitalize()}: {e[2]}")
                print(
                    f"Time: 0 ps  Iteration: 0  Process: /{name}/dut/line__33  "
                    f"File: {snap['source']}"
                )
                if e[1] == "failure":
                    print(f'$finish called at time : 0 fs : File "{snap["source"]}" Line 33')
                    return 0
            elif e[0] == "initial":
                print(f"Error: {e[1].replace('%m', data['path'])}")
                print(
                    f"Time: 0 ps  Iteration: 0  Process: /{name}/dut/Initial10_0  "
                    f"Scope: {data['path']}  File: {snap['source']} Line: 13"
                )
            elif e[0] == "display":
                print(e[1])
    for line in lines:
        shown = readout(m, snap, line)
        if shown is not None:
            print(shown)
    print(f'$finish called at time : 1 ns : File "{cwd / (name + ".sv")}" Line 4')
    return 0


def vivado_value(kind: str, value) -> str:
    """A parameter's value as Vivado's RTL elaboration prints the cell's property."""
    if isinstance(value, list | tuple):
        return f"{32 * len(value)}'b" + "".join(f"{v & 0xFFFFFFFF:032b}" for v in value)
    if kind == "int unsigned":
        return f"32'b{value & 0xFFFFFFFF:032b}"
    if kind == "bit":
        return f"1'b{value}"
    return str(value)


def vivado(argv: list[str]) -> int:
    script = Path(argv[argv.index("-source") + 1])
    log = Path(argv[argv.index("-log") + 1])
    cwd = script.parent
    text = script.read_text()
    banner = f"****** Vivado v{RELEASE} (64-bit)"
    files = re.findall(r"^read_\w+(?: -\w+)* \{(.*)\}$", text, re.MULTILINE)
    top = re.search(r"synth_design -rtl -top (\S+) -part (\S+)", text)
    name, part = top.group(1), top.group(2)
    logged = [f"Command: synth_design -rtl -top {name} -part {part} -mode out_of_context"]
    if name.endswith("_reference_top"):
        out = [banner, "OWN\tNAME\t<dut>", "OWN\tREF_NAME\t<abc_interface_reference>"]
        log.write_text("\n".join([banner, *logged]) + "\n")
        print("\n".join([*out, "ABC_INTERFACE_ACCEPTED"]))
        return 0
    m = model()
    sources = [f for f in files if not Path(f).name.startswith("abc_interface_")]
    units = []
    for f in sources:
        if Path(f).is_file():
            found = _UNIT.finditer(Path(f).read_text(errors="replace"))
            units += [(h.group(1) or h.group(2)).lower() for h in found]
    src = source_file(m, sources)
    _, instances, _ = wrapper(cwd / f"{name}.sv")
    inst, given = next(iter(instances.items()))
    values, problems = effective(m, given)
    refused = any(level == "ERROR" for level, _ in problems)
    for level, text_ in problems:
        logged.append(f"{level}: {text_} [{cwd / (name + '.sv')}:2]")
    if not refused:
        for e in events_of(m, values, "vivado", "synthesis", units, sources):
            if e[0] == "missing":
                logged.append(f"ERROR: [Synth 8-439] module '{e[1]}' not found [{src}:5]")
                refused = True
            elif e[0] in ("error", "fatal", "initial"):
                message = e[1].replace("%m", "")
                logged.append(f"ERROR: [Synth 8-6058] Synth Error: {message}  [{src}:3]")
                refused = True
            elif e[0] == "id":
                logged.append(f"ERROR: [{e[1]}] {e[2]}")
                refused = True
            elif e[0] == "cw":
                logged.append(f"CRITICAL WARNING: [{e[1]}] {e[2]}")
            elif e[0] == "stray":
                logged.append(f"ERROR: [{e[1]}] {e[2]}")
            elif e[0] == "signal":
                print("\n".join([banner, *logged]))
                sys.stdout.flush()
                os.kill(os.getpid(), getattr(signal, e[1]))
            elif e[0] == "abort":
                log.write_text("\n".join([banner, *logged, f"FATAL_ERROR: {e[1]}"]) + "\n")
                print("\n".join([banner, *logged, f"FATAL_ERROR: {e[1]}"]))
                return 1
    out = [banner]
    if refused:
        logged.append(f"ERROR: [Synth 8-6156] failed synthesizing module 'top' [{src}:1]")
        logged.append(
            f"ERROR: [Synth 8-6156] failed synthesizing module '{name}' [{cwd / name}.sv:1]"
        )
        out += [*logged, "ABC_INTERFACE_REFUSED"]
    else:
        out += logged
        rows = [
            f"TYPE\t{name}\tProperty  Type    Read-only  Value",
            f"VALUE\t{name}\tNAME\t<{inst}>",
        ]
        for p in m.PARAMS:
            if p in getattr(m, "UNLISTED", ()):
                continue
            shown = vivado_value(spec(m, p)[0], values[p])
            rows.append(f"TYPE\t{name}\t{p}  string  false  {shown}")
            rows.append(f"VALUE\t{name}\t{p}\t<{shown}>")
        for pin, (direction, ranges) in m.pins(values).items():
            width = 1
            for a, b in ranges:
                width *= abs(a - b) + 1
            rows.append(
                f"PIN\t{name}\t{pin}\t{direction.upper()}\t{pin if ranges else ''}\t{width}"
            )
        out += rows
        if "CENSUS" in text:
            cells, blackboxes, loops = getattr(m, "census", lambda p: ([], 0, []))(values)
            out += ["CENSUS\tCELL\t" + "\t".join(c) for c in cells]
            out += [f"CENSUS\tBLACKBOX\t{blackboxes}"] + [f"CENSUS\tLOOP\t{c}" for c in loops]
            out.append("CENSUS\tDONE")
        out.append("ABC_INTERFACE_ACCEPTED")
    log.write_text("\n".join([banner, *logged]) + "\n")
    print("\n".join(out))
    return 0


def main(argv: list[str]) -> int:
    tool, rest = argv[0], argv[1:]
    if tool in ("xvlog", "xvhdl"):
        return analyse(rest)
    return {"xelab": xelab, "xsim": xsim, "vivado": vivado}[tool](rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
