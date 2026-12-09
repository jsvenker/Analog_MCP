# EDA_MCP bridge for KLayout: what server_side/virtuoso/MCP_setup.il is for Virtuoso.
# Started with the editor: klayout -e -rm mcp_bridge.py
#
# The MCP server writes each Python script into <dir>/<id>.req and its id into the FIFO <dir>/command, one per line
# (a line that short is written whole or not at all). A timer in KLayout's event loop runs each request in one
# namespace that persists across requests, with pya imported, and writes <dir>/<id>.out: what the code printed,
# then "RESULT: <repr of its last expression>", or "RESULT: ERROR (<message>)" followed by the traceback. <dir> is
# $MCP_BRIDGE_DIR, else /tmp/eda_mcp/klayout.
import ast
import contextlib
import io
import os
import re
import sys
import traceback

import pya

_DIR = os.environ.get("MCP_BRIDGE_DIR", "/tmp/eda_mcp/klayout")
_READY = os.path.join(_DIR, "ready")
_FIFO = os.path.join(_DIR, "command")


def _comm(pid) -> str:
    with open(f"/proc/{pid}/comm") as f:
        return f.read().strip()


def _served_by_another() -> bool:
    """Another live KLayout already serving this directory: two readers of one FIFO would each get some requests."""
    try:
        with open(_READY) as f:
            other = f.read().strip()
        return other.isdigit() and int(other) != os.getpid() and _comm(other) == _comm(os.getpid())
    except OSError:
        return False


def _reply(request_id, text):
    tmp = os.path.join(_DIR, request_id + ".tmp")
    # backslashreplace: printed file names that are not UTF-8 must not cost the reply
    with open(tmp, "w", encoding="utf-8", errors="backslashreplace") as f:
        f.write(text)
    os.replace(tmp, os.path.join(_DIR, request_id + ".out"))


def _run(request_id, code):
    out = io.StringIO()
    try:
        tree = ast.parse(code, "<mcp>", "exec")
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            exec(compile(tree, "<mcp>", "exec"), _namespace)
            value = eval(compile(ast.Expression(last.value), "<mcp>", "eval"), _namespace) if last else None
        text = f"{out.getvalue()}RESULT: {'' if value is None else repr(value)}\n"
    except BaseException as e:
        # BaseException: exit() and sys.exit() raise SystemExit, which must end the request, not KLayout
        text = f"{out.getvalue()}RESULT: ERROR ({type(e).__name__}: {e})\n{traceback.format_exc()}"
    _reply(request_id, text)


def _poll():
    global _pending, _busy, _startup_ticks
    if _startup_ticks:
        _startup_ticks -= 1
        _dismiss_startup_tip()
    # One request at a time: code that opens a modal dialog runs a nested event loop, which runs this timer too and
    # must not start the next request. Nor may a request run inside a dialog of the user's (Save As, PCell
    # parameters): it would change the layout under it. Requests wait until the dialog is closed
    if _busy or (_active_modal is not None and _active_modal() is not None):
        return
    try:
        _pending += os.read(_fd, 1 << 16)
    except BlockingIOError:
        pass
    _busy = True
    try:
        while b"\n" in _pending:
            line, _pending = _pending.split(b"\n", 1)
            request_id = line.decode("ascii", "replace").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]+", request_id):
                continue
            # Nothing may escape the timer's callback: KLayout reports it in a dialog, and the request gets no reply
            try:
                request = os.path.join(_DIR, request_id + ".req")
                try:
                    with open(request, encoding="utf-8") as f:
                        code = f.read()
                    os.remove(request)
                except (OSError, ValueError) as e:
                    _reply(request_id, f"RESULT: ERROR (no request {request}: {e})\n")
                    continue
                _run(request_id, code)
            except Exception:
                traceback.print_exc()
    finally:
        _busy = False


def _dismiss_startup_tip():
    for w in pya.QApplication.topLevelWidgets():
        if w.isVisible() and w.isModal() and w.windowTitle == "Tip":
            w.reject()


_pending = b""
_busy = False
_namespace = {"pya": pya, "__name__": "__mcp__"}
# Looked up once: were it missing from this KLayout's Qt binding, every tick would raise
_active_modal = getattr(pya.QApplication, "activeModalWidget", None)

os.makedirs(_DIR, exist_ok=True)
if _served_by_another():
    print(f"EDA_MCP bridge: {_DIR} is served by another process; this one does not attach", file=sys.stderr)
else:
    if not os.path.exists(_FIFO):
        os.mkfifo(_FIFO, 0o600)
    # Opened for reading and writing, so that a writer closing the FIFO never ends the input
    _fd = os.open(_FIFO, os.O_RDWR | os.O_NONBLOCK)

    # Draw the cells inside a new layout's top cell (PCell devices included), as a designer and a screenshot need.
    # With KLayout's default (top cell only), MainWindow::about_to_exec() asks about it in a modal tip when the event
    # loop starts. The setting answers the tip, so the first ticks of the timer close it (they run inside its event
    # loop): an open modal dialog holds off MainWindow.exit(), and holds back every request
    _mw = pya.MainWindow.instance()
    _mw.set_config("full-hierarchy-new-cell", "true")
    _mw.commit_config()
    _startup_ticks = 30

    _timer = pya.QTimer()
    _timer.timeout += _poll
    _timer.start(100)
    with open(_READY, "w") as f:
        f.write(str(os.getpid()))
