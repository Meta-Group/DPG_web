"""Helpers for the Sandbox copilot (copilot.js), loaded into the Python of both Sandbox pages.

Files the visitor gives the copilot are written to the working directory. The page asks what they hold with
describe() and unpacks archives with unpack_zip(); the Counterfactuals page, which has no notebook, runs the
copilot's scratch code with run_scratch(). These take and return JSON strings (the page's calling convention).
files() and peek() are for the copilot's own code.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import sys
import time
import traceback

MAX_UNZIPPED = 200 * 2**20  # bytes unpacked from one uploaded archive
TIME_LIMIT = 30  # seconds the copilot's own code may run (Pyodide can't be interrupted from the page)
_NOT_UPLOADS = {"dpg_sandbox.py", "sandbox_files.py", "dpg_cf_app.py", "iris.csv"}


def unpack_zip(spec_json: str) -> str:
    """{"name": archive} -> {"files": [...], "skipped": [...]}: unpack an uploaded archive into the working
    directory, flat (a folder prefix only when two files share a name); files past MAX_UNZIPPED are skipped."""
    import zipfile

    name = json.loads(spec_json)["name"]
    names, skipped, total = [], [], 0
    with zipfile.ZipFile(name) as z:
        for m in z.infolist():
            parts = m.filename.replace("\\", "/").split("/")
            if m.is_dir() or parts[0] == "__MACOSX" or parts[-1].startswith("."):
                continue
            if total + m.file_size > MAX_UNZIPPED:
                skipped.append(m.filename)
                continue
            out = re.sub(r"[^\w.\- ()]", "_", parts[-1])
            if out in names and len(parts) > 1:
                out = re.sub(r"[^\w.\- ()]", "_", "_".join(parts[-2:]))
            data = z.read(m)
            total += len(data)
            with open(out, "wb") as fh:
                fh.write(data)
            names.append(out)
    return json.dumps({"files": names, "skipped": skipped})


def _sniff(name: str) -> dict:
    """What the copilot is told about a file without reading it whole: size, whether it is text, its line count,
    the separator and number of fields of its first data line, and its first lines."""
    size = os.path.getsize(name)
    with open(name, "rb") as fh:
        head = fh.read(65536)
    info = {"name": name, "size": size, "text": b"\0" not in head[:4000]}
    if not info["text"]:
        return info
    with open(name, "rb") as fh:
        info["lines"] = sum(1 for _ in fh)
    rows = head.decode("utf-8", "replace").splitlines()
    info["head"] = [r[:240] for r in rows[:4]]
    data = next((r for r in rows if r.strip() and not r.lstrip().startswith(("%", "#", "@"))), None)
    if data is not None:
        sep = next((s for s in (",", "\t", ";") if s in data), None)
        info["separator"] = {",": "comma", "\t": "tab", ";": "semicolon", None: "whitespace"}[sep]
        info["fields"] = len(data.split(sep) if sep else data.split())
    return info


def describe(spec_json: str) -> str:
    """{"names": [...]} -> [_sniff(name), ...]"""
    return json.dumps([_sniff(n) for n in json.loads(spec_json)["names"]])


def files() -> list:
    """The files in the working directory (uploads, and what the copilot wrote), with their sizes."""
    out = sorted((n, os.path.getsize(n)) for n in os.listdir(".") if os.path.isfile(n) and n not in _NOT_UPLOADS)
    for n, size in out:
        print(f"{n}  {size / 1024:.0f} kB")
    return [n for n, _ in out]


def peek(name: str, lines: int = 5, width: int = 300) -> None:
    """Print the first lines of a file in the working directory (each cut to `width` characters) and its line count."""
    with open(name, "rb") as fh:
        raw = fh.read()
    rows = raw.decode("utf-8", "replace").splitlines()
    for r in rows[:lines]:
        print(r[:width] + (" …" if len(r) > width else ""))
    print(f"[{name}: {len(rows)} lines, {len(raw) / 1024:.0f} kB]")


_scratch: dict = {"__name__": "__main__"}


class TimeLimit(BaseException):
    """Raised into the copilot's code when it runs past its time limit (a BaseException, so `except Exception`
    in that code doesn't swallow it)."""


@contextlib.contextmanager
def time_limit(seconds: float = TIME_LIMIT):
    """Stop the code run inside after `seconds`. The page can't interrupt Pyodide (that needs cross-origin
    isolation, which GitHub Pages can't give), so a trace function checks the clock: on every line of code
    compiled from a string (the copilot's code, a notebook cell) and on every Python call elsewhere."""
    end = time.monotonic() + seconds

    def check():
        if time.monotonic() > end:
            raise TimeLimit(f"stopped after {seconds:g} s: the copilot's code must finish within {seconds:g} s; "
                            "use a smaller sample or grid")

    def local(frame, event, arg):
        check()
        return local

    def call(frame, event, arg):
        check()
        return local if frame.f_code.co_filename.startswith("<") else None

    previous = sys.gettrace()
    sys.settrace(call)
    try:
        yield
    finally:
        sys.settrace(previous)


def run_scratch(spec_json: str) -> str:
    """{"code": ...} -> {"ok": bool, "outs": [...]}: run code in a namespace that persists between calls, with the
    printed output and the value of a trailing expression returned as the notebook's output records."""
    code = json.loads(spec_json)["code"]
    outs, buf = [], io.StringIO()
    ok = True
    try:
        tree = ast.parse(code, "<copilot>")
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), time_limit():
            exec(compile(tree, "<copilot>", "exec"), _scratch)
            value = eval(compile(ast.Expression(last.value), "<copilot>", "eval"), _scratch) if last else None
        if buf.getvalue():
            outs.append({"kind": "stream", "text": buf.getvalue()})
        if value is not None:
            outs.append({"kind": "text", "text": repr(value)[:20000]})
    except BaseException as exc:  # noqa: BLE001 - report everything, like a notebook cell
        ok = False
        if buf.getvalue():
            outs.append({"kind": "stream", "text": buf.getvalue()})
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "<copilot>"]
        outs.append({"kind": "error", "ename": type(exc).__name__, "evalue": str(exc),
                     "traceback": "".join(traceback.format_list(frames))})
    return json.dumps({"ok": ok, "outs": outs}, default=str)
