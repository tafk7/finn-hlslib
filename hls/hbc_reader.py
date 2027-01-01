#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
# @author	Thomas Keller <github@tafk.dev>
"""Reader of the HLS kernels' descriptions, for tools that write C++ which instantiates
them (e.g. the FINN compiler).

A kernel is a class of namespace finn with a public `execute()`. What C++ declares of it is
read from its header, by a scan of the text: its template's parameters with their kinds,
order and defaults, whether it holds state that a reset clears (`rst`), and each overload of
`execute()` with its operands. What C++ does not say stands in `<header>.interface` beside the
header, in the command syntax of the .abc files (a braced word is taken verbatim):

    class <Name> {<what it is>}     a kernel; the lines after it are the class's
    type <Name> {<what it is>}      a name that is no kernel: the type a kernel takes as a
                                    parameter or an operand
    pack <P> ?-lead {<name> ...}? -each {<name> ...} ?-per <operand>? ?-require {{<a> >= <b>} ...}? {<what>}
                                    how the values of the parameter pack P group: first one
                                    of each name of -lead, then a group of the names of -each,
                                    any number of times, one per stream of the operand pack
                                    that -per names. -require bounds each group's values
    one_of <P> {<Name> ...} {<what>}
                                    the types that the type parameter P takes
    needs {<P> ...} {<why>}         parameters whose default no use can take
    initialized <member> {<what>}   an object is defined with an aggregate initializer, whose
                                    first member it is
    reset {<what it clears>}        the class has rst, which FINN_RESET clears
    stateless {<why>}               the class has none
    execute <name> ?-reads <ops>? ?-writes <ops>? ?-takes <ops>? ?-where {<op> {<type>} ...}? {<what>}
                                    an overload of execute(): each of its operands is read
                                    from, written to, both, or taken (a value or a table).
                                    -where tells it from an overload whose operands have the
                                    same names, by the types the header gives them

The interface repeats no name's order, kind or default: the header is their authority, and a
line that names what the header does not declare, or leaves out what it does, is refused. It
describes every kernel of its header. The uses it is held to stand in `<header>.cases` beside
it, which no writer of C++ reads:

    class <Name>                    the kernel the cases after it use
    case <name> -bind {<P> {<value>} ...} -calls <overload> {<op> {<type>} ...}
         ?-includes {<header> ...}? ?-init {<text>}?
    case <name> -from <case> ?-bind {...}? ?-operands {<op> {<type>} ...}? ?-init {<text>}? -refused {<why>}
                                    a use the compiler accepts, which selects the overload; or
                                    a change of one that it refuses

`interface()` reads a header's interface, `cases()` its cases, `kernel()` finds a kernel by its
name, `included()` gives the headers of the library that one brings with it. `specialization()`
writes a kernel's type from values by the parameters' names, and `overload()` finds the overload that
operands of given types select. Both take C++ text and refuse, with a `Refusal`, a name the
class has not, a missing one, a value of another kind, a pack of another shape and operands
that select no overload or two. A pack's value is the list of its -lead values, then a tuple
per group. A default a type leaves out is the default it has (`ap_fixed<8, 4>` is
`ap_fixed<8, 4, AP_TRN, AP_WRAP, 0>`); where nothing here states it, the operands are refused as
the compiler's to decide. The types computed by a class (`typename F::output_t`) are left to the
compiler and pass. `./run_tests.sh interface <group>/<header>` holds the interface and both
functions to the compiler and to Vitis HLS.

Usage: hbc_reader.py ?<Name> ...?   (prints what each described kernel takes)
"""

import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent


def _syntax() -> ModuleType:
    """The reader of the .abc files, whose command syntax these files share, run from its
    source: reading a description writes nothing into the library."""
    path = ROOT.parent / "rtl" / "abc_reader.py"
    name = "_hbc_syntax_%d" % len([m for m in sys.modules if m.startswith("_hbc_syntax_")])
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module  # its dataclasses look their module up by name
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


_abc = _syntax()
Refusal: type[ValueError] = _abc.Refusal
NotFound: type[FileNotFoundError] = _abc.NotFound

#: the kinds of template parameters that take an integer
INTEGERS = ("unsigned", "size_t", "int")
#: the operand types any number converts to
_SCALARS = ("unsigned", "int", "bool", "float", "ap_uint", "ap_int")
#: the template defaults of the vendor's types that have some, None for a parameter without one
#: (ap_decl.h of Vitis HLS)
_FIXED = (None, None, "AP_TRN", "AP_WRAP", "0")
_VENDOR: Mapping[str, tuple[str | None, ...]] = {"ap_fixed": _FIXED, "ap_ufixed": _FIXED}


# ---------------------------------------------------------------------------------------
# what a description holds


@dataclass(frozen=True)
class Pack:
    """How a parameter pack's values group (`pack`): the names of the leading values, those
    of a group, the operand pack with a stream per group, and the bounds of a group."""

    lead: tuple[str, ...]
    each: tuple[str, ...]
    per: str | None
    require: tuple[tuple[str, str], ...]
    what: str


@dataclass(frozen=True)
class Formal:
    """A template parameter: its `kind` (`type`, an integer kind, `bool` or the name of an
    enumeration), its default's text, None without one, its shape where it is a pack, the
    names it takes where the interface lists them, and whether every use must give it."""

    name: str
    kind: str
    default: str | None
    pack: Pack | None = None
    one_of: tuple[str, ...] = ()
    needed: bool = False


@dataclass(frozen=True)
class Operand:
    """An operand of an `execute()`. `carried` is how it is passed: a `stream`, `streams` (an
    array of them), a `memory` (a pointer), a `table` (constant contents), a `register` (a
    reference it writes) or a `value`. `text` is the type the header gives it, a stream's of
    its beats. A `pack` stands for any number of streams."""

    name: str
    carried: str
    text: str
    pack: bool
    optional: bool
    reads: bool
    writes: bool


@dataclass(frozen=True)
class Overload:
    """One `execute()`: the name the interface gives it, its operands in order, and the parameters
    of its own template, which the operands' types determine."""

    name: str
    operands: tuple[Operand, ...]
    own: tuple[str, ...]
    what: str
    line: int


@dataclass(frozen=True)
class Kernel:
    """A kernel class: the header to include, its template parameters, its overloads, what a
    reset clears (None where it holds no state), and the member its object's initializer
    begins with (None where it takes no initializer)."""

    name: str
    header: str
    formals: tuple[Formal, ...]
    overloads: tuple[Overload, ...]
    reset: str | None
    initialized: str | None
    what: str
    line: int
    #: the class's own type names and constants, as the header defines them
    local: Mapping[str, str] = field(default_factory=dict, compare=False)

    def formal(self, name: str) -> Formal | None:
        return next((f for f in self.formals if f.name == name), None)


@dataclass(frozen=True)
class Type:
    "A type or an enumeration a kernel takes, with its parameters, or its enumerators."

    name: str
    header: str
    formals: tuple[Formal, ...]
    enumerators: tuple[str, ...]
    what: str
    line: int


@dataclass(frozen=True)
class Case:
    """A use of a kernel: the values by parameter name, the overload it selects (None in a
    refused one), the operands' types by name, the initializer's text, headers its types
    need, and why the compiler refuses it (None where it accepts it)."""

    name: str
    kernel: str
    binding: Mapping[str, "str | tuple[str | tuple[str, ...], ...]"]
    calls: str | None
    operands: Mapping[str, "str | tuple[str, ...]"]
    init: str | None
    includes: tuple[str, ...]
    refused: str | None
    line: int


@dataclass(frozen=True)
class Interface:
    "A header's interface: its kernels and the other names it states."

    header: str
    path: Path
    kernels: tuple[Kernel, ...]
    types: tuple[Type, ...]


#: a parameter's value as text, or a pack's: the -lead values, then a tuple per group
Value = "str | Sequence[str | Sequence[str]]"


# ---------------------------------------------------------------------------------------
# the header, by a scan of its text


@dataclass(frozen=True)
class _Declared:
    "What the header's text declares of a name of namespace finn."

    kind: str  # class, alias or enum
    formals: tuple[Formal, ...]
    packs: tuple[str, ...]
    rst: bool
    #: per execute(): its own template's parameters, and its operands (name, carried, text,
    #: pack, optional)
    execute: tuple[tuple[tuple[str, ...], tuple[tuple[str, str, str, bool, bool], ...]], ...]
    local: Mapping[str, str]
    enumerators: tuple[str, ...]
    #: an alias's own type
    of: str | None


def _uncommented(text: str) -> str:
    "The text without comments, preprocessor lines and what its strings say."

    def blank(m: re.Match[str]) -> str:
        if m.group(0)[0] in "\"'":
            return 2 * m.group(0)[0]
        return "\n" * m.group(0).count("\n") or " "

    # in one pass: what comes first decides, a comment in a string is none
    text = re.sub(
        r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])'|/\*.*?\*/|//[^\n]*""", blank, text, flags=re.S
    )
    return re.sub(r"^[ \t]*#[^\n]*(?:\\\n[^\n]*)*", blank, text, flags=re.M)


def _opens(text: str, i: int) -> bool:
    "Whether a bracket opens at i. A `<` does behind a name, without a blank: `M < 0` compares."
    return text[i] in "([{" or (text[i] == "<" and bool(re.match(r"\w", text[i - 1 : i])))


def _closing(text: str, at: int) -> int:
    """The index past the bracket that closes the one at `at`. Inside any other bracket than
    `<`, a `<` is no bracket."""
    pair = {"<": ">", "(": ")", "[": "]", "{": "}"}
    opened = [pair[text[at]]]
    i = at + 1
    while opened:
        c = text[i : i + 1]
        if not c:
            raise Refusal(f"a {text[at]} that nothing closes: {text[at : at + 60]!r}")
        if c == opened[-1]:
            opened.pop()
        elif _opens(text, i) and (c != "<" or opened[-1] == ">"):
            opened.append(pair[c])
        i += 1
    return i


def _split(text: str) -> list[str]:
    "The text at its commas outside brackets, each part stripped, none empty."
    parts, begin, i = [], 0, 0
    while i < len(text):
        if _opens(text, i):
            i = _closing(text, i)
            continue
        if text[i] == ",":
            parts.append(text[begin:i])
            begin = i + 1
        i += 1
    parts.append(text[begin:])
    return [" ".join(p.split()) for p in parts if p.strip()]


def _defaulted(text: str) -> tuple[str, str | None]:
    "A declaration and its default, at the first `=` outside brackets."
    for m in re.finditer(r"=", text):
        head = text[: m.start()]
        if head.count("<") == head.count(">") and head.count("(") == head.count(")"):
            return head.strip(), text[m.end() :].strip()
    return text.strip(), None


def _formal(text: str) -> tuple[Formal, bool]:
    "A template parameter of a declaration, and whether it is a pack."
    head, default = _defaulted(text)
    pack = "..." in head
    words = head.replace("...", " ").split()
    kind = "type" if words[0] in ("typename", "class") else " ".join(words[:-1])
    return Formal(words[-1], kind, default), pack


def _operand(text: str) -> tuple[str, str, str, bool, bool]:
    "An operand's declaration as (name, carried, type, pack, optional)."
    head, default = _defaulted(text)
    array = re.fullmatch(r"(.+?)\(\s*&\s*(\w+)\s*\)\s*\[(.+)\]", head)
    if array:
        return array[2], "streams", _beats(array[1]), False, default is not None
    m = re.fullmatch(r"(.+?)(\w+)\s*(\[.*\])?", head)
    if m is None:
        raise Refusal(f"an operand this reader does not know: {text}")
    declared, name, extent = m[1].strip(), m[2], m[3]
    pack = declared.endswith("...")
    declared = declared.removesuffix("...").strip()
    if extent:
        return name, "table", declared + " " + extent, pack, default is not None
    if "*" in declared:
        return name, "memory", declared.split("*")[0].strip(), pack, default is not None
    referred = declared.endswith("&")
    declared = declared.rstrip("& ").strip()
    if declared.startswith("hls::stream"):
        return name, "stream", _beats(declared), pack, default is not None
    constant = bool(re.search(r"\bconst\b", declared))
    declared = " ".join(re.sub(r"\bconst\b", " ", declared).split())
    carried = "value" if not referred or default is not None else "register"
    if referred and constant and default is None:
        carried = "table"
    return name, carried, declared, pack, default is not None


def _beats(stream: str) -> str:
    "The type of a stream's beats."
    begin = stream.index("<")
    return _split(stream[begin + 1 : _closing(stream, begin) - 1])[0]


def _namespaces(text: str) -> Iterator[tuple[int, tuple[str, ...]]]:
    "Where each namespace begins or ends in the text, and the namespaces open from there."
    depth = 0
    opened: list[tuple[str, int]] = []
    for m in re.finditer(r"namespace\s+(\w+)\s*\{|\{|\}", text):
        if m[1]:
            opened.append((m[1], depth))
        if m[0] == "}":
            depth -= 1
            if opened and opened[-1][1] == depth:
                opened.pop()
                yield m.end(), tuple(n for n, _ in opened)
        else:
            depth += 1
            if m[1]:
                yield m.end(), tuple(n for n, _ in opened)


def _members(body: str) -> str:
    "A class's own declarations: its body with every nested block emptied."
    out, i = [], 0
    while i < len(body):
        if body[i] == "{":
            i = _closing(body, i)
            out.append("{}")
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def _public(members: str) -> str:
    "The public ones of a class's declarations, a class's first ones being private."
    parts = re.split(r"\b(public|private|protected)\s*:", members)
    return "".join(b for a, b in zip(parts[1::2], parts[2::2], strict=True) if a == "public")


_LOCAL = re.compile(
    r"\busing\s+(\w+)\s*=\s*([^;]+);"
    r"|\bstatic\s+constexpr\s+(?:unsigned|size_t|int|bool)\s+(\w+)\s*=\s*([^;]+);"
)


@lru_cache(maxsize=None)
def _header(path: Path) -> dict[str, _Declared]:
    "Every class, alias template and enumeration of namespace finn a header declares."
    text = _uncommented(path.read_text())
    marks = list(_namespaces(text))
    found: dict[str, _Declared] = {}
    for m in re.finditer(r"\btemplate\s*<|\b(?:class|struct|enum)\s+(?:class\s+)?\w+\s*\{", text):
        inside: tuple[str, ...] = ()
        for at, names in marks:
            if at <= m.start():
                inside = names
        # a declaration of the namespace itself, none of a class or a function in it
        if inside != ("finn",) or _depth(text, m.start()) != 1:
            continue
        formals: list[Formal] = []
        packs: list[str] = []
        begin = m.start()
        if m[0].startswith("template"):
            end = _closing(text, m.end() - 1)
            for part in _split(text[m.end() : end - 1]):
                formal, pack = _formal(part)
                formals.append(formal)
                packs += [formal.name] if pack else []
            begin = end
        declared = re.compile(
            r"\s*(?:(class|struct|enum)\s+(?:class\s+)?(\w+)\s*\{|using\s+(\w+)\s*=\s*([^;]+);)"
        ).match(text, begin)
        if declared is None or (declared[2] or declared[3]) in found:
            continue
        if declared[3]:
            found[declared[3]] = _Declared(
                "alias", tuple(formals), tuple(packs), False, (), {}, (), declared[4].strip()
            )
            continue
        body = text[declared.end() : _closing(text, declared.end() - 1) - 1]
        if declared[1] == "enum":
            names_ = tuple(re.findall(r"(\w+)(?:\s*=[^,]*)?", body))
            found[declared[2]] = _Declared("enum", (), (), False, (), {}, names_, None)
            continue
        members = _members(body)
        public = members if declared[1] == "struct" else _public(members)
        execute = []
        for e in re.finditer(r"(\btemplate\s*<[^;{}]*>\s*)?\bvoid\s+execute\s*\(", public):
            inner = public[e.end() : _closing(public, e.end() - 1) - 1]
            own = _split(e[1].strip()[:-1].split("<", 1)[1]) if e[1] else ()
            execute.append(
                (tuple(_formal(o)[0].name for o in own), tuple(_operand(o) for o in _split(inner)))
            )
        local = {(a or c): " ".join((b or d).split()) for a, b, c, d in _LOCAL.findall(members)}
        rst = bool(re.search(r"\bstruct\s*\{\}\s*rst\s*;", public))
        found[declared[2]] = _Declared(
            "class", tuple(formals), tuple(packs), rst, tuple(execute), local, (), None
        )
    return found


def _depth(text: str, at: int) -> int:
    "How many braces are open at a place of the text."
    return text.count("{", 0, at) - text.count("}", 0, at)


# ---------------------------------------------------------------------------------------
# types and values, as text


@dataclass(frozen=True)
class _Term:
    "A type: its name, without `finn::`, and its arguments, each a term, an integer or text."

    name: str
    args: tuple["_Term | int | str | None", ...] = ()


def _constant(text: str, known: Mapping[str, object]) -> int | None:
    "An integer expression's value where only integers and known names make it up, else None."
    words = re.findall(r"[A-Za-z_]\w*|\d+[uUlL]*|<=|>=|==|!=|&&|\|\||\S", text)
    out = []
    for word in words:
        if re.fullmatch(r"\d+[uUlL]*", word):
            out.append(word.rstrip("uUlL"))
        elif word in known and isinstance(known[word], int):
            out.append("(%d)" % known[word])
        elif word in ("true", "false"):
            out.append(word.capitalize())
        elif word in ("+", "-", "*", "/", "%", "(", ")", "<", ">", "<=", ">=", "==", "!="):
            out.append("//" if word == "/" else word)
        else:
            return None
    try:
        return int(eval(" ".join(out), {"__builtins__": {}}))
    except (SyntaxError, TypeError, ValueError, ZeroDivisionError):
        return None


def _term(text: str, known: Mapping[str, object] | None = None) -> "_Term | int | None":
    """A type or an integer as a term, names replaced by what is `known` of them (a term, an
    integer, or a type's text); None for what only the compiler can tell."""
    known = known or {}
    text = " ".join(re.sub(r"\bconst\b", " ", text).split())
    chosen = re.fullmatch(r"typename std::conditional\s*<(.+)>\s*::\s*type", text)
    if chosen:
        condition, yes, no = _split(chosen[1])
        value = _constant(condition, known)
        return None if value is None else _term(yes if value else no, known)
    value = _constant(text, known)
    if value is not None:
        return value
    m = re.fullmatch(r"((?:\w+::)*\w+)\s*(<.*>)?", text)
    if m is None:
        return None
    if m[2] is None and m[1] in known:
        meant = known[m[1]]
        return _term(meant, known) if isinstance(meant, str) else meant  # type: ignore[return-value]
    if m[2] is None:
        return _Term(m[1].removeprefix("finn::"))
    # a constant computed of a type (width_v<T>), or more than one bracket
    if m[1].endswith("_v") or _closing(m[2], 0) != len(m[2]):
        return None
    args = tuple(_term(a, known) for a in _split(m[2][1:-1]))
    return _Term(m[1].removeprefix("finn::"), args)


def _integer(text: str) -> bool:
    return bool(re.fullmatch(r"-?\d+", text))


def _is_type(text: str) -> bool:
    "Whether the text is a type: a name, with arguments or without, and no value."
    found = _term(text)
    return isinstance(found, _Term) and found.name not in ("true", "false")


def _shown(term: object) -> str:
    "A term as C++ writes it, `...` for what only the compiler can tell."
    if isinstance(term, _Term):
        return term.name + ("<%s>" % ", ".join(map(_shown, term.args)) if term.args else "")
    return "..." if term is None else str(term)


def _whole(term: _Term) -> _Term | None:
    "A type with the defaults it leaves out, None where nothing here states one of them."
    known: dict[str, object] = {}
    names: Sequence[str]
    defaults: Sequence[str | None]
    if term.name in _VENDOR:
        defaults = _VENDOR[term.name]
        names = [f"#{i}" for i in range(len(defaults))]
    else:
        try:
            formals = kernel(term.name).formals
        except NotFound:
            return None
        if any(f.pack is not None for f in formals):
            return None
        names, defaults = [f.name for f in formals], [f.default for f in formals]
    if len(term.args) > len(names):
        return None
    args = list(term.args)
    for i, (name, default) in enumerate(zip(names, defaults, strict=True)):
        if i == len(args):
            if default is None:
                return None
            args.append(_term(default, known))
        known[name] = args[i]
    return _Term(term.name, tuple(args))


def _agrees(
    stated: object, given: object, free: dict[str, object], unsure: list[str] | None = None
) -> bool:
    """Whether a type given is the one a declaration states, `free` holding the types the
    declaration's own parameters stand for so far. What either leaves open agrees. Two uses of
    one template that give it numbers of arguments apart agree where the defaults left out
    make them equal; where nothing here states those, they agree and `unsure` gains the two."""
    if stated is None or given is None:
        return True
    if isinstance(stated, _Term) and stated.name in free and not stated.args:
        if free[stated.name] is None:
            free[stated.name] = given
            return True
        return _agrees(free[stated.name], given, {}, unsure)
    if not isinstance(stated, _Term) or not isinstance(given, _Term):
        return stated == given
    if stated.name != given.name:
        return False
    if len(stated.args) != len(given.args):
        if stated.name == "tensor":  # its extents are a pack
            return False
        ours, theirs = _whole(stated), _whole(given)
        if ours is None or theirs is None:
            if unsure is not None:
                unsure.append(f"{_shown(given)} and {_shown(stated)}")
            return all(
                _agrees(a, b, free, unsure) for a, b in zip(stated.args, given.args, strict=False)
            )
        stated, given = ours, theirs
    return all(_agrees(a, b, free, unsure) for a, b in zip(stated.args, given.args, strict=True))


# ---------------------------------------------------------------------------------------
# the interface and its cases

#: the directives of each of a header's two files, by its suffix
_DIRECTIVES = {
    ".interface": {
        *("class", "type", "pack", "one_of", "needs"),
        *("initialized", "reset", "stateless", "execute"),
    },
    ".cases": {"class", "case"},
}


def headers() -> tuple[str, ...]:
    "The headers that have an interface file, `<group>/<name>` below hls/, sorted."
    found = ROOT.rglob("*.interface")
    return tuple(sorted(str(p.relative_to(ROOT).with_suffix("")) for p in found))


_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"', re.M)


@lru_cache(maxsize=None)
def included(header: str) -> tuple[str, ...]:
    """The headers of the library that including one brings, by their paths below hls/: itself
    first, then each it names, directly or not. A name is one below hls/, as every header is
    included, or beside the header that names it. Refused (NotFound) where there is none."""
    if not (ROOT / header).is_file():
        raise NotFound(f"{header}: no header of the library, {ROOT / header} does not exist")
    found: dict[str, None] = {}
    left = [header]
    while left:
        name = left.pop(0)
        if name in found:
            continue
        found[name] = None
        text = re.sub(r"/\*.*?\*/", " ", (ROOT / name).read_text(), flags=re.S)
        for named in _INCLUDE.findall(text):
            for path in ((ROOT / name).parent / named, ROOT / named):
                if path.is_file() and path.resolve().is_relative_to(ROOT):
                    left.append(str(path.resolve().relative_to(ROOT)))
                    break
    return tuple(found)


def _pack(words: list, declared: _Declared, where: str, path: Path) -> tuple[str, Pack]:
    name, *rest, what = words
    options = _abc._options(rest, set(), {"lead", "each", "per", "require"}, where)
    if name.text not in declared.packs:
        raise Refusal(f"{where}: {name.text} is no parameter pack of the class")
    if "each" not in options:
        raise Refusal(f"{where}: a pack has a group of values, -each")
    lead = _abc._names(options["lead"], path, "-lead") if "lead" in options else ()
    each = _abc._names(options["each"], path, "-each")
    require = []
    for item in _abc._items(options["require"], path) if "require" in options else ():
        m = re.fullmatch(r"(\w+)\s*>=\s*(\w+)", item.text.strip())
        if m is None or m[1] not in each or not (m[2] in each or m[2].isdigit()):
            raise Refusal(f"{where}: -require {{{item.text}}} is no bound of {', '.join(each)}")
        require.append((m[1], m[2]))
    per = options["per"].text if "per" in options else None
    return name.text, Pack(lead, each, per, tuple(require), " ".join(what.text.split()))


def _types_by_name(word, path: Path, what: str) -> dict[str, "str | tuple[str, ...]"]:
    """Operand types by name: `{src {T} dst {U}}`, a list of types for an operand pack
    (each braced)."""
    out: dict[str, str | tuple[str, ...]] = {}
    for name, value in _abc._pairs(word, path, what):
        text = value.strip()
        if text.startswith("{"):
            inner = _abc._Word(text, True, word.line)
            out[name] = tuple(" ".join(w.text.split()) for w in _abc._items(inner, path))
        else:
            out[name] = " ".join(text.split())
    return out


def _binding(
    word, path: Path, packs: Sequence[str]
) -> dict[str, "str | tuple[str | tuple[str, ...], ...]"]:
    "Values by parameter name; of a pack, its list: a word per lead value, a braced group each."
    out: dict[str, str | tuple[str | tuple[str, ...], ...]] = {}
    for name, value in _abc._pairs(word, path, "-bind"):
        if name in packs:
            out[name] = tuple(
                tuple(w.text for w in _abc._items(i, path)) if i.braced else i.text
                for i in _abc._items(_abc._Word(value, True, word.line), path)
            )
        else:
            out[name] = " ".join(value.split())
    return out


def _overloads(
    lines: Sequence[tuple[list, int]], declared: _Declared, path: Path
) -> tuple[Overload, ...]:
    "A class's overloads in the interface's order, each the one of the header its line names."
    found: list[Overload] = []
    taken: set[int] = set()
    for words, line in lines:
        where = f"{path}:{line}: execute"
        if len(words) < 2 or words[0].braced or not words[-1].braced:
            raise Refusal(f"{where} <name> ... {{<what>}}")
        name, *rest, what = words
        options = _abc._options(rest, set(), {"reads", "writes", "takes", "where"}, where)
        said = {
            key: _abc._names(options[key], path, f"-{key}") if key in options else ()
            for key in ("reads", "writes", "takes")
        }
        if set(said["takes"]) & {*said["reads"], *said["writes"]}:
            raise Refusal(f"{where} {name.text}: an operand is taken, or it is read or written")
        names = {n for key in said for n in said[key]}
        types = _types_by_name(options["where"], path, "-where") if "where" in options else {}
        fits = [
            i
            for i, (_, operands) in enumerate(declared.execute)
            if {o[0] for o in operands} == names
            and all(any(o[0] == n and _same(o, t) for o in operands) for n, t in types.items())
        ]
        if len(fits) != 1:
            raise Refusal(
                f"{where} {name.text}: the header has {len(fits)} overloads of these operands"
                + (", which -where tells apart" if len(fits) > 1 else "")
            )
        if fits[0] in taken or any(o.name == name.text for o in found):
            raise Refusal(f"{where} {name.text}: stated twice")
        taken.add(fits[0])
        own, passed = declared.execute[fits[0]]
        operands = tuple(
            Operand(*o, reads=o[0] in said["reads"], writes=o[0] in said["writes"]) for o in passed
        )
        for o in operands:
            streamed = o.carried in ("stream", "streams", "memory", "register")
            if streamed != (o.reads or o.writes):
                raise Refusal(
                    f"{where} {name.text}: {o.name} is a {o.carried}, which is "
                    + ("read or written" if streamed else "taken")
                )
            if o.carried in ("stream", "streams") and o.reads and o.writes:
                raise Refusal(f"{where} {name.text}: the stream {o.name} has one direction")
        found.append(Overload(name.text, operands, own, " ".join(what.text.split()), line))
    if len(taken) != len(declared.execute):
        raise Refusal(
            f"{path}: the header declares {len(declared.execute)} execute() of the class at"
            f" line {lines[0][1] if lines else '?'}, the interface states {len(taken)}"
        )
    return tuple(found)


def _same(operand: tuple[str, str, str, bool, bool], stated: "str | tuple[str, ...]") -> bool:
    "Whether a -where type is an operand's: its declaration, a pack's with `...` after it."
    _, carried, text, pack, _ = operand
    if isinstance(stated, tuple):
        return False
    spelled = {
        "stream": f"hls::stream<{text}>" + ("..." if pack else ""),
        "streams": f"hls::stream<{text}>[]",
        "memory": f"{text}*",
    }.get(carried, text)
    return re.sub(r"\s", "", spelled) == re.sub(r"\s", "", stated)


def _case(
    words: list, line: int, path: Path, kernel: str, packs: Sequence[str], cases: Mapping[str, Case]
) -> Case:
    where = f"{path}:{line}: case"
    if len(words) < 2 or words[0].braced:
        raise Refusal(f"{where} <name> -bind ... -calls ..., or -from ... -refused ...")
    name = words[0].text
    where = f"{where} {name}"
    if name in cases:
        raise Refusal(f"{where}: stated twice")
    rest = list(words[1:])
    calls: str | None = None
    operands: dict[str, str | tuple[str, ...]] = {}
    at = next((i for i, w in enumerate(rest) if not w.braced and w.text == "-calls"), None)
    if at is not None:
        if len(rest) < at + 3:
            raise Refusal(f"{where}: -calls <overload> {{<operand> {{<type>}} ...}}")
        calls = rest[at + 1].text
        operands = _types_by_name(rest[at + 2], path, "-calls")
        del rest[at : at + 3]
    options = _abc._options(
        rest, set(), {"bind", "from", "operands", "init", "includes", "refused"}, where
    )
    init = " ".join(options["init"].text.split()) if "init" in options else None
    if "from" not in options:
        if calls is None or "refused" in options or "operands" in options:
            raise Refusal(f"{where}: an accepted case names the overload it selects, -calls")
        includes = (
            tuple(w.text for w in _abc._items(options["includes"], path))
            if ("includes" in options)
            else ()
        )
        binding = _binding(options["bind"], path, packs) if "bind" in options else {}
        return Case(name, kernel, binding, calls, operands, init, includes, None, line)
    parent = cases.get(options["from"].text)
    if parent is None or parent.refused is not None:
        raise Refusal(f"{where}: -from {options['from'].text} is no accepted case of the class")
    changes = [k for k in ("bind", "operands", "init") if k in options]
    if calls is not None or "refused" not in options or len(changes) != 1:
        raise Refusal(f"{where}: a refused case changes one thing of its parent, and says why")
    why = " ".join(options["refused"].text.split())
    binding = dict(parent.binding)
    if "bind" in options:
        changed = _binding(options["bind"], path, packs)
        if len(changed) != 1:
            raise Refusal(f"{where}: one parameter changes")
        binding.update(changed)
    types = dict(parent.operands)
    if "operands" in options:
        moved = _types_by_name(options["operands"], path, "-operands")
        if len(moved) != 1 or not set(moved) <= set(types):
            raise Refusal(f"{where}: one operand of its parent changes")
        types.update(moved)
    return Case(
        name,
        kernel,
        binding,
        None,
        types,
        init if "init" in options else parent.init,
        parent.includes,
        why,
        line,
    )


@lru_cache(maxsize=None)
def interface(header: str) -> Interface:
    "The interface of the header `<group>/<name>`, from `<name>.interface` beside it."
    path = ROOT / (header + ".interface")
    source = ROOT / (header + ".hpp")
    if not path.is_file():
        raise NotFound(f"{header}: no interface file {path}")
    if not source.is_file():
        raise NotFound(f"{path}: {source} does not exist")
    declared = _header(source)
    blocks: list[tuple[str, str, int, str, dict[str, list[tuple[list, int]]]]] = []
    for directive, words, line in _abc._commands(path, _DIRECTIVES):
        where = f"{path}:{line}: {directive}"
        if directive in ("class", "type"):
            if len(words) != 2 or words[0].braced or not words[1].braced:
                raise Refusal(f"{where} <Name> {{<what it is>}}")
            name = words[0].text
            if name not in declared:
                raise Refusal(f"{where} {name}: {source.name} declares no such name in finn")
            if any(b[1] == name for b in blocks):
                raise Refusal(f"{where} {name}: stated twice")
            if (directive == "class") != bool(declared[name].execute):
                raise Refusal(f"{where} {name}: a class has a public execute(), a type has none")
            blocks.append((directive, name, line, " ".join(words[1].text.split()), {}))
        else:
            if not blocks:
                raise Refusal(f"{where}: before the first class")
            if blocks[-1][0] == "type" and directive not in ("pack", "one_of", "needs"):
                raise Refusal(f"{where}: {blocks[-1][1]} is a type")
            if directive != "execute" and (not words or not words[-1].braced):
                raise Refusal(f"{where} ends in what it says, braced")
            blocks[-1][4].setdefault(directive, []).append((words, line))
    undescribed = sorted(
        n for n, d in declared.items() if d.execute and not any(b[1] == n for b in blocks)
    )
    if undescribed:
        raise Refusal(
            f"{path}: describes no {', '.join(undescribed)}, which {source.name} declares"
        )
    kernels: list[Kernel] = []
    types: list[Type] = []
    for directive, name, line, what, lines in blocks:
        d = declared[name]
        formals = _formals(d, lines, path, f"{path}:{line}: {directive} {name}")
        if directive == "type":
            types.append(Type(name, header + ".hpp", formals, d.enumerators, what, line))
            continue
        states = [k for k in ("reset", "stateless") if k in lines]
        if len(states) != 1 or len(lines[states[0]]) != 1:
            raise Refusal(f"{path}:{line}: class {name}: reset or stateless, one of them once")
        if (states[0] == "reset") != d.rst:
            raise Refusal(
                f"{path}:{lines[states[0]][0][1]}: {states[0]}: {source.name} declares "
                + (f"{name}::rst" if d.rst else f"no public {name}::rst")
            )
        initialized = lines.get("initialized", [])
        if len(initialized) > 1 or any(len(w) != 2 for w, _ in initialized):
            raise Refusal(f"{path}:{line}: class {name}: initialized <member> {{<what>}}, once")
        kernels.append(
            Kernel(
                name,
                header + ".hpp",
                formals,
                _overloads(lines.get("execute", []), d, path),
                " ".join(lines["reset"][0][0][-1].text.split()) if d.rst else None,
                initialized[0][0][0].text if initialized else None,
                what,
                line,
                d.local,
            )
        )
        for f in formals:
            per = f.pack.per if f.pack is not None else None
            if per and not any(
                o.pack and o.name == per for v in kernels[-1].overloads for o in v.operands
            ):
                raise Refusal(f"{path}:{line}: class {name}: -per {per} is no operand pack")
    return Interface(header, path, tuple(kernels), tuple(types))


@lru_cache(maxsize=None)
def cases(header: str) -> tuple[Case, ...]:
    """The uses that the interface of the header `<group>/<name>` is held to, from
    `<name>.cases` beside `<name>.interface`, which is read first."""
    stated = interface(header)
    path = stated.path.with_suffix(".cases")
    if not path.is_file():
        raise NotFound(f"{header}: no cases file {path}")
    kernels = {k.name: k for k in stated.kernels}
    found: dict[str, dict[str, Case]] = {}
    lines: dict[str, int] = {}
    name = ""
    for directive, words, line in _abc._commands(path, _DIRECTIVES):
        where = f"{path}:{line}: {directive}"
        if directive == "class":
            if len(words) != 1 or words[0].braced:
                raise Refusal(f"{where} <Name>")
            name = words[0].text
            if name not in kernels:
                raise Refusal(f"{where} {name}: {stated.path.name} states no such class")
            if name in found:
                raise Refusal(f"{where} {name}: stated twice")
            found[name], lines[name] = {}, line
            continue
        if not name:
            raise Refusal(f"{where}: before the first class")
        packs = [f.name for f in kernels[name].formals if f.pack is not None]
        c = _case(words, line, path, name, packs, found[name])
        found[name][c.name] = c
    for name, k in kernels.items():
        overloads = {o.name for o in k.overloads}
        called = {c.calls for c in found.get(name, {}).values() if c.calls}
        if called != overloads:
            at = f"{path}:{lines[name]}" if name in lines else str(path)
            raise Refusal(
                f"{at}: class {name}: every overload has a case and every accepted case an"
                f" overload; they differ in {', '.join(sorted(called ^ overloads))}"
            )
    return tuple(c for own in found.values() for c in own.values())


def _formals(
    declared: _Declared, lines: Mapping[str, list[tuple[list, int]]], path: Path, where: str
) -> tuple[Formal, ...]:
    "The header's template parameters with what the interface adds to each."
    packs = dict(
        _pack(words, declared, f"{path}:{line}: pack", path)
        for words, line in lines.get("pack", [])
    )
    if set(packs) != set(declared.packs) or len(packs) != len(lines.get("pack", [])):
        raise Refusal(f"{where}: a pack line for each of {', '.join(declared.packs) or 'none'}")
    of: dict[str, tuple[str, ...]] = {}
    for words, line in lines.get("one_of", []):
        if len(words) != 3 or not any(
            f.name == words[0].text and f.kind == "type" for f in declared.formals
        ):
            raise Refusal(f"{path}:{line}: one_of <type parameter> {{<Name> ...}} {{<what>}}")
        of[words[0].text] = _abc._names(words[1], path, "one_of")
    needed: set[str] = set()
    for words, line in lines.get("needs", []):
        names = _abc._names(words[0], path, "needs")
        if not set(names) <= {f.name for f in declared.formals if f.default is not None}:
            raise Refusal(f"{path}:{line}: needs names parameters that have a default")
        needed |= set(names)
    return tuple(
        Formal(
            f.name,
            f.kind,
            f.default,
            packs.get(f.name),
            of.get(f.name, ()),
            f.name in needed or (f.default is None and f.name not in packs),
        )
        for f in declared.formals
    )


def kernel(name: str) -> "Kernel | Type":
    "The kernel or type of namespace finn of this name that an interface file describes."
    for header in headers():
        found = interface(header)
        for item in (*found.kernels, *found.types):
            if item.name == name:
                return item
    raise NotFound(f"finn::{name}: no interface file describes it")


# ---------------------------------------------------------------------------------------
# a kernel's type from values by name, and the overload operands select


def _value(formal: Formal, value: object, where: str) -> str:
    "A parameter's value as C++ text, refused where it is not of the parameter's kind."
    if not isinstance(value, str):
        raise Refusal(f"{where}: {formal.name} takes one value, not {value!r}")
    text = " ".join(value.split())
    if formal.kind == "type":
        if not _is_type(text):
            raise Refusal(f"{where}: {formal.name} is a type; {text} is none")
        found = _term(text)
        assert isinstance(found, _Term)
        if formal.one_of and found.name not in formal.one_of:
            raise Refusal(
                f"{where}: {formal.name} is one of {', '.join(formal.one_of)}, not {text}"
            )
    elif formal.kind in INTEGERS:
        if not _integer(text) or (formal.kind != "int" and text.startswith("-")):
            raise Refusal(
                f"{where}: {formal.name} is of type {formal.kind}; {text} is no such number"
            )
    elif formal.kind == "bool":
        if text not in ("true", "false"):
            raise Refusal(f"{where}: {formal.name} is true or false, not {text}")
    else:
        try:
            enum = kernel(formal.kind)
        except NotFound:
            raise Refusal(
                f"{where}: {formal.name}: no interface describes finn::{formal.kind}"
            ) from None
        assert isinstance(enum, Type)
        if text.removeprefix("finn::") not in ["%s::%s" % (enum.name, e) for e in enum.enumerators]:
            raise Refusal(f"{where}: {formal.name} is a {formal.kind}; {text} is no value of it")
    return text


def _expanded(formal: Formal, value: object, where: str) -> list[str]:
    "A pack's values in the header's order, from the list of its -lead values and its groups."
    pack = formal.pack
    assert pack is not None
    shape = " ".join([*pack.lead, "(%s) ..." % " ".join(pack.each)])
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise Refusal(f"{where}: {formal.name} is given as {shape}, not {value!r}")
    lead, groups = list(value[: len(pack.lead)]), list(value[len(pack.lead) :])
    if len(lead) != len(pack.lead) or not all(isinstance(v, str) for v in lead) or not groups:
        raise Refusal(f"{where}: {formal.name} is given as {shape}, not {value!r}")
    out = [_value(formal, v, where) for v in lead]
    for group in groups:
        if isinstance(group, str) or len(group) != len(pack.each):
            raise Refusal(
                f"{where}: a group of {formal.name} is ({' '.join(pack.each)}), not {group!r}"
            )
        values = [_value(formal, v, where) for v in group]
        named = dict(zip(pack.each, map(int, values), strict=True))
        for low, bound in pack.require:
            if named[low] < (named[bound] if bound in named else int(bound)):
                raise Refusal(f"{where}: {formal.name} {tuple(values)}: {low} >= {bound}")
        out += values
    return out


def arguments(item: "Kernel | Type", binding: Mapping[str, "str | Sequence[object]"]) -> list[str]:
    """The template arguments of a kernel or a type in the header's order, from values by
    parameter name. Trailing defaults are left out; a parameter left out before one that is
    given is refused, since C++ has no spelling for it."""
    where = "finn::%s" % item.name
    formals = {f.name: f for f in item.formals}
    for name in binding:
        if name not in formals:
            raise Refusal(f"{where} has no parameter {name}")
    out: list[str] = []
    gap: str | None = None
    for f in item.formals:
        if f.name not in binding:
            if f.needed or f.pack is not None:
                raise Refusal(f"{where} needs {f.name}")
            gap = gap or f.name
            continue
        if gap is not None:
            raise Refusal(f"{where}: {f.name} is given and {gap} before it is not")
        given = binding[f.name]
        out += [_value(f, given, where)] if f.pack is None else _expanded(f, given, where)
    return out


def specialization(item: "Kernel | Type", binding: Mapping[str, "str | Sequence[object]"]) -> str:
    "A kernel's or a type's C++ type at values by parameter name (`arguments`)."
    given = arguments(item, binding)
    return "finn::" + item.name + ("<%s>" % ", ".join(given) if given else "")


def _known(item: Kernel, binding: Mapping[str, object]) -> dict[str, object]:
    "What the names a class's declarations use stand for at a binding: terms and integers."
    known: dict[str, object] = {}
    for f in item.formals:
        if f.pack is None:
            text = binding.get(f.name, f.default)
            known[f.name] = _term(text, known) if isinstance(text, str) else None
    for name, text in item.local.items():
        known.setdefault(name, _term(text, known))
    return known


def overload(
    item: Kernel,
    binding: Mapping[str, "str | Sequence[object]"],
    operands: Mapping[str, "str | Sequence[str]"],
) -> Overload:
    """The overload of a kernel's `execute()` that operands select, each a C++ type by the
    operand's name: `hls::stream<T>`, `hls::stream<T>[N]` for an array of streams, a pointer
    for a memory, an array or a type for a table; for an operand pack, the list of its
    streams' types. The operand a pack's -per names has a stream for each group."""
    where = "finn::%s::execute" % item.name
    known = _known(item, binding)
    fits, missed = [], []
    open_: list[str] = []
    for form in item.overloads:
        unsure: list[str] = []
        why = _misfit(form, operands, known, unsure)
        if why is not None:
            missed.append(f"{form.name}: {why}")
        elif unsure:
            open_ += [f"{form.name}: whether {pair} are one type" for pair in unsure]
        else:
            fits.append(form)
    if open_:
        raise Refusal(
            f"{where}: only the compiler can tell what these operands select"
            + "".join(f"\n  {o}" for o in open_)
        )
    if len(fits) != 1:
        raise Refusal(
            f"{where}: these operands select "
            + (f"{', '.join(f.name for f in fits)}" if fits else "no overload")
            + "".join(f"\n  {m}" for m in missed if not fits)
        )
    for f in item.formals:
        if f.pack is not None and f.pack.per is not None:
            given, groups = operands[f.pack.per], len(binding[f.name]) - len(f.pack.lead)
            streams = len(given)
            if isinstance(given, str):
                streams = int(given[given.rindex("[") + 1 : -1])
            if streams != groups:
                raise Refusal(
                    f"{where}: {f.pack.per} has {streams} streams and {f.name} {groups} groups"
                )
    return fits[0]


def _misfit(
    form: Overload,
    operands: Mapping[str, "str | Sequence[str]"],
    known: Mapping[str, object],
    unsure: list[str],
) -> str | None:
    """Why operands do not fit an overload, None where they do, or where they do unless one of
    the pairs of types `unsure` gains are two."""
    names = [o.name for o in form.operands]
    unknown = [n for n in operands if n not in names]
    if unknown:
        return f"it has no operand {', '.join(unknown)}"
    #: the function's own parameters, each the type it stands for once an operand gives it
    free: dict[str, object] = dict.fromkeys(form.own)
    for o in form.operands:
        if o.name not in operands:
            if o.optional:
                continue
            return f"it needs {o.name}"
        given = operands[o.name]
        if o.pack == isinstance(given, str):
            return f"{o.name} is {'a list of streams' if o.pack else 'one operand'}"
        for text in given if o.pack else (given,):
            assert isinstance(text, str)
            why = _mispassed(o, text)
            if why is not None:
                return why
            beats = _beats(text) if text.startswith("hls::stream") else text
            beats = re.sub(r"\[[^\]]*\]|\*", " ", beats)
            stated = _term(re.sub(r"\[[^\]]*\]", " ", o.text), known)
            if o.carried == "value" and getattr(stated, "name", None) in _SCALARS:
                continue  # converted by the language
            # each element of a pack has types of its own
            here = dict.fromkeys(form.own) if o.pack else free
            if not _agrees(stated, _term(beats), here, unsure):
                return f"{o.name} carries {o.text}, not {beats.strip()}"
    return None


def _mispassed(o: Operand, text: str) -> str | None:
    "Why an operand cannot be passed as the type given, None where it can."
    given = "value"
    if text.startswith("hls::stream"):
        given = "streams" if text.endswith("]") else "stream"
    elif text.endswith("*"):
        given = "memory"
    elif text.endswith("]"):
        given = "table"
    takes = {
        "stream": ("stream",),
        "streams": ("streams",),
        "memory": ("memory", "table"),
        "table": ("table", "value"),
        "register": ("value",),
        "value": ("value",),
    }[o.carried]
    return None if given in takes else f"{o.name} is a {o.carried}, not {text}"


def _main(names: Sequence[str]) -> None:
    try:
        found = (
            [kernel(n) for n in names]
            if names
            else [i for h in headers() for i in (*interface(h).kernels, *interface(h).types)]
        )
    except (Refusal, NotFound) as refusal:
        sys.exit(f"hbc_reader.py: {refusal}")
    for item in found:
        formals = ", ".join(
            "%s%s %s%s"
            % (f.kind, "..." if f.pack else "", f.name, f" = {f.default}" if f.default else "")
            for f in item.formals
        )
        print(f"finn::{item.name}{f'<{formals}>' if formals else ''}  ({item.header})")
        for form in getattr(item, "overloads", ()):
            described = [
                "%s%s %s" % ("reads " if o.reads else "", "writes" if o.writes else "", o.name)
                if o.reads or o.writes
                else "takes %s" % o.name
                for o in form.operands
            ]
            print(
                "  execute %s: %s" % (form.name, ", ".join(" ".join(d.split()) for d in described))
            )


if __name__ == "__main__":
    _main(sys.argv[1:])
