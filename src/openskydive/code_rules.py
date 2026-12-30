"""Reads the tree of a script the planner wrote for the desktop, before anything of it runs (CR62).

A code step is a small Python program that drives the desktop through the ``computer`` object of
:mod:`openskydive.code_steps`. It is never run as it is: :func:`check` walks its tree first and refuses, with
the line and a fix, everything that is not on the lists below. What is left is plain Python (assignments, ``if``,
``for``, ``while``, ``try``/``except Exception``, functions, comprehensions) around calls to the computer object.
:func:`check` reads only the code's text; the namespace without builtins in
:mod:`openskydive.code_steps` is the other half.

Refused: syntax not on the list (``class``, ``match``, decorators, ``global``, ``async``, ``yield``, ``del``, ``:=``),
imports, names that run text or reach the system (``exec``, ``eval``, ``getattr``, ``open``, ``type``, ...), private
names, every double-underscore attribute but a list of plain operations, attribute names that reach a thread, a program,
native code, a frame or a file, catching anything but ``Exception`` or one of its kinds, and a tree too large to read.

Entry points: :class:`Finding`, :func:`check`, :func:`program`.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from types import CodeType

MAX_SOURCE = 4000
MAX_NODES = 2000
FILENAME = "<code step>"

_SYNTAX = frozenset(
    {
        ast.Module,
        ast.Expr,
        ast.Assign,
        ast.AugAssign,
        ast.AnnAssign,
        ast.Pass,
        ast.Break,
        ast.Continue,
        ast.If,
        ast.For,
        ast.While,
        ast.Try,
        ast.ExceptHandler,
        ast.Raise,
        ast.Assert,
        ast.Return,
        ast.FunctionDef,
        ast.arguments,
        ast.arg,
        ast.Lambda,
        ast.Name,
        ast.Attribute,
        ast.Subscript,
        ast.Slice,
        ast.Starred,
        ast.Call,
        ast.keyword,
        ast.Constant,
        ast.Tuple,
        ast.List,
        ast.Dict,
        ast.Set,
        ast.BinOp,
        ast.UnaryOp,
        ast.BoolOp,
        ast.Compare,
        ast.IfExp,
        ast.ListComp,
        ast.SetComp,
        ast.DictComp,
        ast.GeneratorExp,
        ast.comprehension,
        ast.JoinedStr,
        ast.FormattedValue,
        ast.And,
        ast.Or,
        ast.Not,
        ast.USub,
        ast.UAdd,
        ast.Invert,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.FloorDiv,
        ast.Mod,
        ast.Pow,
        ast.MatMult,
        ast.LShift,
        ast.RShift,
        ast.BitOr,
        ast.BitXor,
        ast.BitAnd,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.Is,
        ast.IsNot,
        ast.In,
        ast.NotIn,
        ast.Load,
        ast.Store,
        ast.Import,
        ast.ImportFrom,
        ast.alias,
    }  # fmt: skip
)
_SYNTAX_NAMES = {
    "Match": "`match`",
    "ClassDef": "`class`",
    "Global": "`global`",
    "Nonlocal": "`nonlocal`",
    "Delete": "`del`",
    "NamedExpr": "`:=`",
    "Await": "`await`",
    "AsyncFunctionDef": "`async def`",
    "AsyncFor": "`async for`",
    "AsyncWith": "`async with`",
    "With": "`with`",
    "Yield": "`yield`",
    "YieldFrom": "`yield from`",
    "TryStar": "`except*`",
    "TypeAlias": "`type` aliases",
}
_SYNTAX_FIX = (
    "write it with plain statements: assignments, if, for, while, try/except, def, lambda and comprehensions; "
    "this syntax is not open to code steps"
)
# Built-in names that run text as code, reach any attribute or name by a string, open files, or wait on a console.
_NAMES = {
    "exec": "write the code out directly instead of running it from text",
    "eval": "write the code out directly instead of running it from text",
    "compile": "write the code out directly instead of running it from text",
    "getattr": "write the attribute out, as obj.name, or use a plain string",
    "setattr": "assign it written out, as obj.name = value",
    "delattr": "write it out, as del obj.name",
    "globals": "use the variable by its name",
    "locals": "use the variable by its name",
    "vars": "use the variable by its name",
    "open": "code steps read and write no file; read what is on the screen with the computer object",
    "input": "nobody reads the console; use computer.note(text) for what you want to tell",
    "print": "nobody reads the console; use computer.note(text) for what you want to tell",
    "breakpoint": "nobody reads the console; use computer.note(text) for what you want to tell",
    "help": "nobody reads the console; use computer.note(text) for what you want to tell",
    "type": "compare with isinstance(x, int) instead; classes cannot be made or read here",
    "super": "code steps define no class",
    "object": "code steps define no class",
}
# Attribute names that reach a thread, another program, native code, a frame (and through a frame any module) or a
# file, whatever object they are read from.
_REACH = frozenset(
    {
        # modules
        "os",
        "sys",
        "subprocess",
        "ctypes",
        "builtins",
        "importlib",
        "threading",
        "multiprocessing",
        "concurrent",
        "asyncio",
        "socket",
        "signal",
        "shutil",
        "inspect",
        "gc",
        "pyautogui",
        "pynput",
        "ImageShow",
        # threads and programs
        "Thread",
        "Timer",
        "start_new_thread",
        "ThreadPoolExecutor",
        "ProcessPoolExecutor",
        "Process",
        "Popen",
        "system",
        "popen",
        "fork",
        "spawnv",
        "spawnl",
        "execv",
        "execl",
        "startfile",
        "run_in_executor",
        "to_thread",
        "subprocess_exec",
        "subprocess_shell",
        "call_soon_threadsafe",
        "show",
        # native code
        "CDLL",
        "cdll",
        "windll",
        "WinDLL",
        "LoadLibrary",
        "dlopen",
        "pythonapi",
        # frames and code objects
        "gi_frame",
        "gi_code",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "tb_frame",
        "tb_next",
        "f_back",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_code",
        # files
        "save",
        "save_ppm",
    }  # fmt: skip
)
# Double-underscore attributes that are only an object's own operations: everything else that starts with __ reaches the
# object's class, its function's globals or the interpreter.
_SAFE_DUNDERS = frozenset(
    f"__{name}__"
    for name in (
        "init len iter next contains getitem setitem delitem eq ne lt le gt ge hash bool str repr format add sub mul "
        "truediv floordiv mod pow neg pos abs and or xor lshift rshift invert radd rsub rmul rtruediv rfloordiv rmod "
        "rpow iadd isub imul itruediv name qualname doc round floor ceil index int float complex bytes reversed"
    ).split()
)
_NAME_DUNDERS = frozenset({"__name__"})
# Attributes checked by how they are used, so that they are not read any other way: .format reads attributes and items
# by the names in its template.
_SYNTAX_ONLY = frozenset({"format", "format_map"})
# What a code step may catch: our own stops derive from BaseException and pass through "except Exception".
_EXCEPTIONS = frozenset(
    "Exception ValueError TypeError KeyError IndexError AttributeError NameError UnboundLocalError ZeroDivisionError "
    "ArithmeticError LookupError RuntimeError AssertionError OverflowError UnicodeError UnicodeDecodeError "
    "UnicodeEncodeError StopIteration NotImplementedError RecursionError FloatingPointError".split()
)
_NOT_CAUGHT = frozenset({"BaseException", "KeyboardInterrupt", "SystemExit", "GeneratorExit"})
_PRIVATE_FIX = (
    "use the computer object's public methods (computer.click, computer.write, ...) and name your own variables "
    "without a leading underscore"
)
_DUNDER_FIX = "call the operation itself (len(x), str(x), x == y); this attribute is not open to code steps"
_REACH_FIX = (
    "a code step may not start threads or other programs, load native code, or reach the system past the computer "
    "object; do the step through the computer object"
)
_IMPORT_FIX = "a code step imports nothing; use the computer object and the plain functions that are already there"


@dataclass(frozen=True)
class Finding:
    """One reason a code step was refused: the line, what is wrong there, and how to write it instead."""

    line: int
    what: str
    fix: str

    def said(self) -> str:
        """Return the finding as one sentence for the planner."""
        return f"line {self.line}: {self.what}: {self.fix}."


def _name_is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _check_except(handler: ast.ExceptHandler) -> Finding | None:
    """Return why ``handler`` catches too much, or ``None`` when it catches a kind of Exception."""
    kind = handler.type
    names: list[str] = []
    if kind is None:
        return Finding(handler.lineno, "a bare except catches every stop of the script", "write except Exception")
    if isinstance(kind, ast.Name):
        names = [kind.id]
    elif isinstance(kind, ast.Tuple):
        names = [item.id for item in kind.elts if isinstance(item, ast.Name)]
    if not names or any(name in _NOT_CAUGHT or name not in _EXCEPTIONS for name in names):
        return Finding(
            handler.lineno,
            "this except catches more than Exception",
            "catch Exception, or one of its kinds such as ValueError or KeyError",
        )
    return None


def check(source: str) -> list[Finding]:
    """Return every reason ``source`` may not run as a code step; empty when it may.

    The source is parsed once and read as a tree. It is never executed here.
    """
    if len(source) > MAX_SOURCE:
        return [Finding(1, "the code is too long", f"keep a code step under {MAX_SOURCE} characters")]
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [Finding(exc.lineno or 1, "the code does not parse", exc.msg or "fix the syntax")]
    findings: list[Finding] = []
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        findings.append(Finding(1, "the code is too large", f"keep a code step under {MAX_NODES} tree nodes"))
    for node in nodes:
        line = getattr(node, "lineno", 1)
        if type(node) not in _SYNTAX:
            findings.append(
                Finding(
                    line, f"{_SYNTAX_NAMES.get(type(node).__name__, type(node).__name__)} is not listed", _SYNTAX_FIX
                )
            )
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            findings.append(Finding(line, "an import", _IMPORT_FIX))
        elif isinstance(node, ast.Name):
            if node.id in _NAMES:
                findings.append(Finding(line, f"{node.id} is not open to code steps", _NAMES[node.id]))
            elif node.id.startswith("__") and node.id not in _NAME_DUNDERS:
                findings.append(Finding(line, f"{node.id} reaches past this check", _DUNDER_FIX))
        elif isinstance(node, ast.Attribute):
            name = node.attr
            if name.startswith("__") and name not in _SAFE_DUNDERS:
                findings.append(Finding(line, f".{name} reaches the object's class or the interpreter", _DUNDER_FIX))
            elif _name_is_private(name):
                findings.append(Finding(line, f".{name} is private", _PRIVATE_FIX))
            elif name in _REACH:
                findings.append(Finding(line, f".{name} reaches the system past the computer object", _REACH_FIX))
            elif name in _SYNTAX_ONLY:
                findings.append(
                    Finding(line, f".{name} reads attributes by names in text", "build text with an f-string")
                )
        elif isinstance(node, ast.ExceptHandler):
            if finding := _check_except(node):
                findings.append(finding)
        elif isinstance(node, ast.FunctionDef) and node.decorator_list:
            findings.append(Finding(line, "a decorator", _SYNTAX_FIX))
    return sorted({*findings}, key=lambda finding: (finding.line, finding.what))


def program(source: str) -> CodeType:
    """Return ``source`` compiled as a code step; it must have passed :func:`check` first.

    Raises:
        SyntaxError: when the source does not parse.
    """
    return compile(ast.parse(source), FILENAME, "exec")
