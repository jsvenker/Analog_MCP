"""
Live GUI control of open-source IC design tools: what VirtuosoClient's assisted mode is for Virtuoso.

A bridge script runs inside the GUI program (server_side/xschem/mcp_bridge.tcl, server_side/klayout/mcp_bridge.py).
This client writes each script into <bridge_dir>/<id>.req through the tool's persistent shell session, sends its id
through the FIFO <bridge_dir>/command, and reads the reply from <bridge_dir>/<id>.out, which ends in a "RESULT: ..."
line as Virtuoso's mcp_output.txt does. The program is started on first use, detached from the session, so that its
window stays open across server restarts.
"""
import logging
import os
import re
import shlex
import tempfile
import time
import uuid

from filelock import FileLock, Timeout

from src.core.ssh_client import RemoteSession, resolve_dir, shell_path

logger = logging.getLogger("eda_mcp.gui_bridge_client")

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


class GuiBridgeClient:
    name = ""
    # The bridge script, relative to the repository root
    bridge_file = ""

    def __init__(self, session: RemoteSession, lock_path: str = ""):
        self.session = session
        config = getattr(session, "config", {}) or {}
        self.work_dir = config.get("work_dir", "/foss/designs")
        root = config.get("bridge_root", "/tmp/eda_mcp")
        self.bridge_dir = f"{root}/{self.name}"
        self.bridge_path = f"{root}/{self.name}_bridge{os.path.splitext(self.bridge_file)[1]}"
        self.log_path = f"{root}/{self.name}.log"
        # The FIFO takes one request at a time, also across the MCP servers of this computer
        self.lock = FileLock(lock_path or os.path.join(tempfile.gettempdir(), f"eda_mcp_{self.name}_bridge.lock"), timeout=120.0)

    # Per-program scripts, overridden by the subclasses
    def launch_command(self) -> str:
        raise NotImplementedError

    def open_script(self, file_path: str) -> str:
        raise NotImplementedError

    def screenshot_script(self, png_path: str, width: int, height: int) -> str:
        raise NotImplementedError

    def quit_script(self) -> str:
        raise NotImplementedError

    def status_script(self) -> str:
        raise NotImplementedError

    def is_running(self) -> bool:
        # Alive, not a zombie (a process just killed still passes kill -0 until it is reaped), and still this program:
        # after the container restarts, the PID of the ready file may belong to another process
        code, _, _ = self.session.execute_command(
            f"test -p {self.bridge_dir}/command && pid=$(cat {self.bridge_dir}/ready 2>/dev/null) && [ -n \"$pid\" ] "
            f"&& ps -o stat=,comm= -p \"$pid\" | awk '$1 !~ /^Z/ && $2 == \"{self.name}\" {{ok = 1}} END {{exit !ok}}'")
        return code == 0

    def _wait_gone(self, seconds: float) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not self.is_running():
                return True
            time.sleep(0.25)
        return False

    def _lock_error(self) -> str:
        return (f"Error: could not acquire the {self.name} bridge lock '{self.lock.lock_file}' within "
                f"{self.lock.timeout}s. Another request may be running.")

    def start(self, file_path: str = "", timeout: float = 90.0) -> str:
        """Starts the program with the bridge, opening file_path if given; opens file_path in it if it already runs."""
        try:
            # Under the lock: two servers starting it at once would make two programs reading one FIFO
            with self.lock:
                self.session.connect()
                if self.is_running():
                    if file_path.strip():
                        return f"{self.name} is already running. {self._request(self.open_script(file_path.strip()), 60.0)}"
                    return f"{self.name} is already running with the MCP bridge."
                return self._start(file_path.strip(), timeout)
        except Timeout:
            return self._lock_error()

    def _start(self, file_path: str, timeout: float) -> str:
        with open(os.path.join(BASE_DIR, self.bridge_file), "r", encoding="utf-8") as f:
            bridge = f.read()
        root = os.path.dirname(self.bridge_dir)
        self.session.execute_command(f"rm -rf {self.bridge_dir} && mkdir -p {root}")
        self.session.write_file(self.bridge_path, bridge)
        # Started without the file, which opens through the bridge: a file the program cannot open on its command
        # line stops it in an alert before the bridge loads
        code, out, _ = self.session.execute_command(
            f"cd {shlex.quote(self.work_dir)} && (setsid env MCP_BRIDGE_DIR={shlex.quote(self.bridge_dir)} "
            f"{self.launch_command()} > {self.log_path} 2>&1 < /dev/null & echo $!)")
        launched = out.strip()
        if code != 0 or not launched.isdigit():
            return f"Error: could not start {self.name} (exit status {code}): {out.strip()}"
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_running():
                _, pid, _ = self.session.execute_command(f"cat {self.bridge_dir}/ready")
                started = f"Started {self.name} (PID {pid.strip()}) with the MCP bridge. Its window is on the display of the container."
                return f"{started}\n{self._request(self.open_script(file_path), 60.0)}" if file_path else started
            # A program that ended at once (a bad option, a display it cannot open) fails now, not at the deadline
            if self.session.execute_command(f"kill -0 {launched} 2>/dev/null")[0] != 0:
                break
            time.sleep(0.5)
        # Given up: a program left waiting (in a dialog) would attach to the bridge of a later start, and two programs
        # would read one FIFO. setsid made it the leader of a process group of its own
        self.session.execute_command(f"kill -KILL -- -{launched} 2>/dev/null; rm -rf {self.bridge_dir}")
        _, log, _ = self.session.execute_command(f"tail -n 25 {self.log_path} 2>/dev/null")
        return f"Error: {self.name} did not answer within {timeout:g}s, or ended.\n--- {self.log_path} ---\n{log.strip()}"

    def _ensure_running(self) -> str:
        """Starts the program unless it runs; the lock is held. Returns an error, or ''."""
        if self.is_running():
            return ""
        started = self._start("", 90.0)
        return started if started.startswith("Error") else ""

    def run(self, script: str, timeout: float = 30.0) -> str:
        """Runs a script in the live program and returns what it printed and its RESULT line."""
        if not script.strip():
            return "Error: empty script."
        try:
            with self.lock:
                self.session.connect()
                return self._ensure_running() or self._request(script, timeout)
        except Timeout:
            return self._lock_error()

    def _send_script(self, script: str) -> tuple[str, str]:
        """Hands a script to the bridge. Returns (request id, error or '')."""
        request_id = uuid.uuid4().hex[:12]
        request = f"{self.bridge_dir}/{request_id}.req"
        self.session.write_file(request, script)
        # Only the id goes through the FIFO: a line that short is written whole or not at all, so a request cut off
        # (a session that timed out) cannot leave half a line to garble the next one. The bridge holds the FIFO
        # open, so the write does not wait, unless the FIFO is full
        code, out, _ = self.session.execute_command(
            f"timeout 10 sh -c 'echo \"$1\" > \"$2\"' _ {request_id} {self.bridge_dir}/command")
        if code != 0:
            self.session.execute_command(f"rm -f {request}")
            return request_id, f"Error: could not send the request to {self.name} (exit status {code}). {out.strip()}".rstrip()
        return request_id, ""

    def _request(self, script: str, timeout: float) -> str:
        request_id, error = self._send_script(script)
        if error:
            return error
        reply = f"{self.bridge_dir}/{request_id}.out"
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, content, _ = self.session.execute_command(f"cat {reply} 2>/dev/null && rm -f {reply}")
            if code == 0 and "RESULT:" in content:
                return content.rstrip("\n")
            time.sleep(0.15)
        return (f"[Timeout Warning: no RESULT from {self.name} within {timeout}s]\n"
                f"The request may still be running; its reply will be left in {reply}.\n"
                f"Possible causes: a modal dialog waiting in the {self.name} window (save prompt, overwrite confirmation, "
                f"error box), or a long-running script. Close the dialog or pass a larger 'timeout'.")

    def open(self, file_path: str, timeout: float = 60.0) -> str:
        return self.run(self.open_script(file_path.strip()), timeout=timeout)

    def screenshot(self, width: int = 1200, height: int = 800, timeout: float = 60.0) -> tuple[str, bytes]:
        """Renders the current view into a PNG inside the container and returns (bridge reply, PNG bytes)."""
        width, height = (min(max(int(v), 100), 4000) for v in (width, height))
        # A file of its own, read under the lock: a fixed name could be another server's picture, or an older one
        png = f"{self.bridge_dir}/screenshot_{uuid.uuid4().hex[:12]}.png"
        try:
            with self.lock:
                self.session.connect()
                error = self._ensure_running()
                if error:
                    return error, b""
                reply = self._request(self.screenshot_script(png, width, height), timeout)
                if "RESULT:" not in reply or "RESULT: ERROR" in reply:
                    return reply, b""
                try:
                    return reply, self.session.read_file_bytes(png)
                finally:
                    self.session.execute_command(f"rm -f {png}")
        except Timeout:
            return self._lock_error(), b""

    def status(self) -> str:
        try:
            # Checked under the lock and asked directly: run() would start a program that has just ended
            with self.lock:
                self.session.connect()
                if not self.is_running():
                    return f"{self.name} is not running with the MCP bridge (it starts on the first request)."
                return self._request(self.status_script(), 15.0)
        except Timeout:
            return self._lock_error()

    def stop(self, timeout: float = 15.0) -> str:
        try:
            # Its PID read under the lock: another server may have stopped and started it meanwhile
            with self.lock:
                self.session.connect()
                if not self.is_running():
                    return f"{self.name} is not running."
                _, pid, _ = self.session.execute_command(f"cat {self.bridge_dir}/ready")
                pid = pid.strip()
                # The program exits while it runs the request, so its reply is not waited for
                self._send_script(self.quit_script())
                if self._wait_gone(timeout):
                    return f"{self.name} (PID {pid}) exited."
                self.session.execute_command(f"kill {pid} 2>/dev/null")
                if self._wait_gone(3):
                    return f"{self.name} (PID {pid}) did not exit within {timeout:g}s (a dialog may be open); ended it with SIGTERM."
                self.session.execute_command(f"kill -KILL {pid} 2>/dev/null")
                self._wait_gone(5)
                return f"{self.name} (PID {pid}) did not exit within {timeout:g}s (a dialog may be open); killed it (SIGKILL)."
        except Timeout:
            return self._lock_error()

    def run_terminal_command(self, command: str, work_dir: str = "", timeout: float = 60.0) -> str:
        """Runs a shell command in the tool's persistent session, in work_dir (default: the design directory)."""
        self.session.connect()
        target = resolve_dir(work_dir, self.work_dir)
        cd_code, _, _ = self.session.execute_command(f"cd {shell_path(target)}")
        if cd_code != 0:
            return f"Error: could not cd to '{target}'. The command was NOT run."
        exit_code, stdout, _ = self.session.execute_command(f"bash -c {shlex.quote(command)}", timeout=timeout)
        output = [f"[{self.name} Terminal Command]: {command}", f"Exit Status: {exit_code}"]
        if stdout.strip():
            output.append(f"\n--- STDOUT ---\n{stdout.strip()}")
        return "\n".join(output)


def tcl_quote(text: str) -> str:
    """One Tcl word for text: bare only when it holds nothing that Tcl substitutes ($, [ ]) or splits on (; space)."""
    if re.fullmatch(r"[\w./+:@%,=-]+", text):
        return text
    return "\"" + re.sub(r"([\\\"$\[\]])", r"\\\1", text) + "\""


class XschemClient(GuiBridgeClient):
    """xschem schematic editor, driven with Tcl (every 'xschem ...' command of its API)."""
    name = "xschem"
    bridge_file = "server_side/xschem/mcp_bridge.tcl"

    def launch_command(self) -> str:
        return f"xschem --command {shlex.quote('source ' + self.bridge_path)}"

    def open_script(self, file_path: str) -> str:
        # load replaces the open schematic and drops its unsaved edits (the user's, perhaps) without asking; and for a
        # file that does not exist it makes an empty schematic of that name, which looks like success
        path = tcl_quote(file_path)
        return ("if {[xschem get modified]} {\n"
                "\terror \"[xschem get schname] has unsaved changes: save them (xschem save) or discard them "
                "(xschem set_modify 0), then open again\"\n"
                "}\n"
                f"if {{![file exists [abs_sym_path {path}]]}} {{\n"
                f"\terror \"no file [abs_sym_path {path}] (a new schematic: xschem clear force, then xschem saveas)\"\n"
                "}\n"
                f"xschem load {path}\nxschem zoom_full\nxschem get schname")

    def screenshot_script(self, png_path: str, width: int, height: int) -> str:
        # print png draws only the selection when there is one, and clears it: drawn with nothing selected, then
        # the selected instances are selected again (names start with _mcp: the globals are the agent's too)
        return ("set _mcp_selection [xschem selected_set]\n"
                "xschem unselect_all\n"
                f"set _mcp_failed [catch {{xschem print png {tcl_quote(png_path)} {width} {height}}} _mcp_message]\n"
                "foreach _mcp_name $_mcp_selection {xschem select instance $_mcp_name}\n"
                "if {$_mcp_failed} {error $_mcp_message}\n"
                f"file size {tcl_quote(png_path)}")

    def quit_script(self) -> str:
        # exit closes only the current tab or window (IHP's xschemrc turns tabs on), so close the others first
        return "xschem new_schematic destroy_all force\nxschem exit closewindow force"

    def status_script(self) -> str:
        # xschem keeps the netlist directory in the Tcl variable netlist_dir (empty: ~/.xschem/simulations)
        return ('list schematic [xschem get schname] modified [xschem get modified] '
                'netlist_dir [expr {[info exists ::netlist_dir] ? $::netlist_dir : ""}] '
                'instances [xschem get instances] pdk [expr {[info exists ::env(PDK)] ? $::env(PDK) : ""}]')


class KlayoutClient(GuiBridgeClient):
    """KLayout layout editor, driven with Python (pya), with the PDK's technology and PCell libraries loaded."""
    name = "klayout"
    bridge_file = "server_side/klayout/mcp_bridge.py"

    def launch_command(self) -> str:
        return f"klayout -e -rm {shlex.quote(self.bridge_path)}"

    def open_script(self, file_path: str) -> str:
        # Names start with _mcp: the namespace is the agent's too
        return (f"pya.MainWindow.instance().load_layout({file_path!r}, 1)\n"
                "_mcp_view = pya.LayoutView.current()\n_mcp_view.max_hier()\n_mcp_view.zoom_fit()\n"
                "_mcp_cv = _mcp_view.active_cellview()\n"
                "(_mcp_cv.filename(), _mcp_cv.cell_name, _mcp_cv.layout().technology_name)")

    def screenshot_script(self, png_path: str, width: int, height: int) -> str:
        # Drawn with every hierarchy level, so that the devices inside PCell instances show, then the view's own
        # setting is restored (names start with _mcp: the namespace is the agent's too)
        return ("_mcp_view = pya.LayoutView.current()\n"
                "if _mcp_view is None:\n"
                "    raise RuntimeError('no layout is open in KLayout: open one (action=open) or create one (action=run)')\n"
                "_mcp_levels = _mcp_view.max_hier_levels\n"
                "_mcp_view.max_hier()\n"
                "try:\n"
                f"    _mcp_view.save_image({png_path!r}, {width}, {height})\n"
                "finally:\n"
                "    _mcp_view.max_hier_levels = _mcp_levels\n"
                f"__import__('os').path.getsize({png_path!r})")

    def quit_script(self) -> str:
        # Application.exit() tears KLayout down inside the bridge's timer callback and crashes it (SIGSEGV);
        # MainWindow.exit() schedules a clean shutdown. close_all() first: it discards unsaved edits without asking
        return "_mcp_mw = pya.MainWindow.instance()\n_mcp_mw.close_all()\n_mcp_mw.exit()"

    def status_script(self) -> str:
        return ("_mcp_mw = pya.MainWindow.instance()\n"
                "[{'view': i, 'cellviews': [(cv.filename(), cv.cell_name, cv.layout().technology_name, cv.is_dirty()) "
                "for cv in (v.cellview(j) for j in range(v.cellviews()))]} "
                "for i, v in enumerate(_mcp_mw.view(k) for k in range(_mcp_mw.views()))]")
