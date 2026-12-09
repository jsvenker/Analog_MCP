# EDA_MCP bridge for KLayout: what server_side/virtuoso/MCP_setup.il is for Virtuoso.
# Started with the editor: klayout -e -rm mcp_bridge.py [layout]
#
# The MCP server writes requests into the FIFO <dir>/command, one per line: "<id> <base64 Python code>".
# A timer in KLayout's event loop runs each request in one namespace that persists across requests, with
# pya imported, and writes <dir>/<id>.out: what the code printed, then "RESULT: <repr of its last
# expression>", or "RESULT: ERROR (<message>)" followed by the traceback. <dir> is $MCP_BRIDGE_DIR, else
# /tmp/eda_mcp/klayout.
import ast
import base64
import contextlib
import io
import os
import re
import traceback

import pya

_DIR = os.environ.get("MCP_BRIDGE_DIR", "/tmp/eda_mcp/klayout")
os.makedirs(_DIR, exist_ok=True)
_FIFO = os.path.join(_DIR, "command")
if not os.path.exists(_FIFO):
    os.mkfifo(_FIFO, 0o600)
# Opened for reading and writing, so that a writer closing the FIFO never ends the input
_fd = os.open(_FIFO, os.O_RDWR | os.O_NONBLOCK)
_pending = b""
_busy = False
_namespace = {"pya": pya, "__name__": "__mcp__"}


def _run(request_id, code):
    out = io.StringIO()
    try:
        tree = ast.parse(code, "<mcp>", "exec")
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            exec(compile(tree, "<mcp>", "exec"), _namespace)
            value = eval(compile(ast.Expression(last.value), "<mcp>", "eval"), _namespace) if last else None
        text = f"{out.getvalue()}RESULT: {'' if value is None else repr(value)}\n"
    except Exception as e:
        text = f"{out.getvalue()}RESULT: ERROR ({type(e).__name__}: {e})\n{traceback.format_exc()}"
    tmp = os.path.join(_DIR, request_id + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, os.path.join(_DIR, request_id + ".out"))


def _poll():
    global _pending, _busy, _startup_ticks
    if _startup_ticks:
        _startup_ticks -= 1
        _dismiss_startup_tip()
    # One request at a time: code that opens a modal dialog runs a nested event loop, which must not
    # start the next request
    if _busy:
        return
    try:
        _pending += os.read(_fd, 1 << 20)
    except BlockingIOError:
        pass
    _busy = True
    try:
        while b"\n" in _pending:
            line, _pending = _pending.split(b"\n", 1)
            parts = line.decode("ascii", "replace").split()
            if len(parts) != 2 or not re.fullmatch(r"[A-Za-z0-9_]+", parts[0]):
                continue
            _run(parts[0], base64.b64decode(parts[1]).decode("utf-8"))
    finally:
        _busy = False


# Draw the cells inside a new layout's top cell (PCell devices included), as a designer and a screenshot need.
# With KLayout's default (top cell only), MainWindow::about_to_exec() asks about it in a modal tip when the event
# loop starts. The setting answers the tip, so the first ticks of the timer close it (they run inside its event
# loop): an open modal dialog holds off MainWindow.exit()
_mw = pya.MainWindow.instance()
_mw.set_config("full-hierarchy-new-cell", "true")
_mw.commit_config()
_startup_ticks = 30


def _dismiss_startup_tip():
    for w in pya.QApplication.topLevelWidgets():
        if w.isVisible() and w.isModal() and w.windowTitle == "Tip":
            w.reject()


_timer = pya.QTimer()
_timer.timeout += _poll
_timer.start(100)
with open(os.path.join(_DIR, "ready"), "w") as f:
    f.write(str(os.getpid()))
