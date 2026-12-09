"""
ngspice over a RemoteSession: what EldoClient is for Eldo.

Batch runs report errors and the results of .meas statements; the interactive REPL (ngspice -p) keeps a circuit
loaded between commands and shows its plot windows on the display of the session; render_waveforms draws a .raw
file into a PNG, for an agent to look at.
"""
import io
import logging
import posixpath
import re
import secrets
import shlex

from src.core.ssh_client import RemoteSession

logger = logging.getLogger("eda_mcp.ngspice_client")

# "name = value ..." as ngspice prints the results of .meas statements (under "Measurements for ...") and of meas
# commands in .control blocks (without a heading); "name = failed" when a measurement found nothing
MEASURE = re.compile(r"^([A-Za-z_][\w.\-]*)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|failed)(?=\s|$)")
ERROR = re.compile(r"^\s*(error|fatal)\b|error:", re.IGNORECASE)


def parse_measures(log: str) -> list[tuple[str, str]]:
    """The measurement results of an ngspice log: its 'name = value' lines."""
    found = []
    for line in log.splitlines():
        match = MEASURE.match(line.strip())
        if match:
            found.append((match.group(1), match.group(2)))
    return found


class NgspiceClient:
    def __init__(self, session: RemoteSession):
        self.session = session
        self.work_dir = (getattr(session, "config", {}) or {}).get("work_dir", "/foss/designs")
        self.interactive_active = False
        self.interactive_netlist = None

    def _cd(self, work_dir: str) -> str:
        target = (work_dir or "").strip() or self.work_dir
        code, out, _ = self.session.execute_command(f"cd {shlex.quote(target)}")
        if code != 0:
            raise RuntimeError(f"could not cd to '{target}': {out.strip()}")
        return target

    def run_script(self, netlist: str, work_dir: str = "", timeout: float = 120.0) -> str:
        """Batch simulation of a netlist (ngspice -b), logged next to it."""
        self.session.connect()
        if self.interactive_active:
            return "Error: the interactive ngspice session holds this tool's shell; stop it first (action='stop_interactive')."
        netlist = netlist.strip()
        if not netlist:
            return "Error: netlist path is required for an ngspice batch simulation."
        target = self._cd(work_dir)
        # Next to the netlist; a relative path resolves in the session's working directory, target
        log_path = posixpath.join(posixpath.dirname(netlist), posixpath.splitext(posixpath.basename(netlist))[0] + ".log")
        exit_code, stdout, _ = self.session.execute_command(
            f"ngspice -b -o {shlex.quote(log_path)} {shlex.quote(netlist)}", timeout=timeout)
        try:
            log_text = self.session.read_file(log_path)
        except Exception as e:
            log_text = f"(no log: {e})"
        lines = log_text.splitlines()
        errors = [line for line in lines if ERROR.search(line)]
        warnings = sum(1 for line in lines if line.lstrip().lower().startswith("warning"))
        measures = parse_measures(log_text)

        output = [f"[ngspice Batch Simulation (Exit code {exit_code})]: ngspice -b -o {log_path} {netlist} (in {target})"]
        if measures:
            output.append("\n--- MEASUREMENTS ---\n" + "\n".join(f"{name} = {value}" for name, value in measures))
        if errors:
            output.append("\n--- ERRORS ---\n" + "\n".join(errors[:30]))
        if warnings:
            output.append(f"\n{warnings} warning line(s) in the log.")
        tail = lines[-40:] if len(lines) > 40 else lines
        output.append(f"\n--- LOG ({'last 40 lines of ' if len(lines) > 40 else ''}{log_path}) ---\n" + "\n".join(tail))
        # On success the console holds only ngspice's banner; the log has the rest
        if exit_code != 0 and stdout.strip():
            output.append(f"\n--- STDOUT ---\n{stdout.strip()}")
        return "\n".join(output)

    def _send(self, lines: str, timeout: float) -> tuple[str, str]:
        """Sends lines to the ngspice REPL, then 'echo <marker>', and reads until the marker comes back.

        Returns (state, output): state 'done' when ngspice printed the marker, 'gone' when the shell printed it (no
        ngspice reading: ngspice pipe mode echoes each command after its prompt, the shell does not), 'busy' when
        the marker did not come within timeout. Matching a marker, not the last line, copes with messages that
        ngspice prints after its prompt."""
        marker = f"MCP_DONE_{secrets.token_hex(4)}"
        marker_line = rf"(?m)^{marker}[ \t]*\r?$"
        _, out, _ = self.session.execute_interactive_stream(f"{lines}\necho {marker}", prompt_regex=marker_line,
                                                            timeout=timeout, match_anywhere=True)
        echoed = out.find(f"echo {marker}")
        if not re.search(marker_line, out):
            state = "busy"
        else:
            state = "done" if echoed >= 0 else "gone"
        body = out[:echoed] if echoed >= 0 else re.sub(marker_line, "", out)
        return state, re.sub(r"ngspice \d+ -> ?", "", body).strip()

    def start_interactive(self, netlist: str = "", work_dir: str = "", timeout: float = 120.0) -> str:
        """Starts the ngspice REPL (ngspice -p) in this tool's shell, loading netlist if given."""
        self.session.connect()
        if self.interactive_active:
            return f"The interactive ngspice session is already running ({self.interactive_netlist}). Send commands with action='run_interactive'."
        target = self._cd(work_dir)
        netlist = netlist.strip()
        command = f"ngspice -p {shlex.quote(netlist)}" if netlist else "ngspice -p"
        # The shell reads its input a byte at a time from a pipe, so the lines after the first reach ngspice;
        # noaskquit: quit must not wait for a confirmation that nobody answers
        state, out = self._send(f"{command}\nset noaskquit", timeout)
        if state == "gone":
            return f"Error: ngspice did not start in {target}.\nOutput:\n{out}"
        self.interactive_active = True
        self.interactive_netlist = netlist or "no netlist"
        if state == "busy":
            return (f"ngspice started in {target} but was still busy after {timeout:g}s (a long .control section?). "
                    f"Its output so far:\n{out}\n\nSend a command once it is done, or stop it with action='stop_interactive'.")
        return f"Started the interactive ngspice session for '{self.interactive_netlist}' in {target}.\nOutput:\n{out}"

    def run_interactive(self, command: str, timeout: float = 60.0) -> str:
        """Sends commands (one per line) to the ngspice REPL and returns their output."""
        if not self.interactive_active:
            return "Error: no interactive ngspice session; start one with action='start_interactive'."
        command = command.strip()
        if not command:
            return f"The interactive ngspice session is running ({self.interactive_netlist}). Provide a command."
        if command in ("quit", "exit"):
            return self.stop_interactive()
        state, out = self._send(command, timeout)
        if state == "gone":
            self.interactive_active = False
            self.interactive_netlist = None
            return f"[Interactive ngspice]: {command}\n\nngspice has exited; the session is closed.\n--- OUTPUT ---\n{out}"
        note = (f"\n\n(ngspice was still busy after {timeout:g}s; the rest of its output comes with the next command)"
                if state == "busy" else "")
        return f"[Interactive ngspice]: {command}\n\n--- OUTPUT ---\n{out}{note}"

    def stop_interactive(self) -> str:
        if not self.interactive_active:
            return "No interactive ngspice session is running."
        try:
            # quit alone: ngspice reads its input buffered and would swallow anything sent with it
            self.session.execute_interactive_stream("quit", prompt_regex=r"ngspice-\d+ done", timeout=15.0,
                                                    match_anywhere=True)
            # Back in the shell: the next command must not read what ngspice left in the pipe
            self.session.execute_command("true")
        finally:
            self.interactive_active = False
            self.interactive_netlist = None
        return "Stopped the interactive ngspice session."

    def run_terminal_command(self, command: str, work_dir: str = "", timeout: float = 60.0) -> str:
        self.session.connect()
        if self.interactive_active:
            return "Error: the interactive ngspice session holds this tool's shell; stop it first (action='stop_interactive')."
        target = self._cd(work_dir)
        exit_code, stdout, _ = self.session.execute_command(f"bash -c {shlex.quote(command)}", timeout=timeout)
        output = [f"[ngspice Terminal Command]: {command} (in {target})", f"Exit Status: {exit_code}"]
        if stdout.strip():
            output.append(f"\n--- STDOUT ---\n{stdout.strip()}")
        return "\n".join(output)


def find_trace(names: list[str], signal: str) -> str | None:
    """A trace by name, ignoring case and quotes (as the Eldo visualizer matches them)."""
    if signal in names:
        return signal
    wanted = signal.lower().replace('"', "").strip()
    for name in names:
        if name.lower().replace('"', "").strip() == wanted:
            return name
    return None


def default_layout(names: list[str]) -> list[dict]:
    """Voltages and currents in two panes, as the Eldo visualizer groups them."""
    axis = names[0].lower() if names else ""
    voltages = [n for n in names[1:] if not n.lower().startswith("i")]
    currents = [n for n in names[1:] if n.lower().startswith("i")]
    layout = []
    if voltages:
        layout.append({"pane_title": "Voltages", "signals": voltages})
    if currents:
        layout.append({"pane_title": "Currents", "signals": currents})
    return layout or [{"pane_title": "Waveforms", "signals": [n for n in names if n.lower() != axis]}]


def render_waveforms(raw_path: str, layout: list[dict] | None = None, title: str = "") -> tuple[bytes, str]:
    """Draws the first plot of a SPICE .raw file into a PNG: one pane per layout entry, AC traces in dB on a
    logarithmic frequency axis. Returns the PNG and a note on the traces."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from PyLTSpice import RawRead

    raw, last_error = None, None
    for dialect in ("ngspice", "ltspice", "spice3", "nutspice", None):
        try:
            raw = RawRead(raw_path, dialect=dialect)
            break
        except Exception as e:
            last_error = e
    if raw is None:
        raise ValueError(f"could not read the SPICE output: {last_error}")
    names = list(raw.get_trace_names())
    try:
        axis = np.asarray(raw.get_axis())
    except Exception:
        # PyLTSpice knows time and frequency axes only; a DC sweep has its sweep variable first
        axis = np.asarray(raw.get_trace(names[0]).get_wave())
    ac = np.iscomplexobj(axis)
    x = np.abs(axis) if ac else np.real(axis)
    panes = layout or default_layout(names)
    missing = []
    fig, axes = plt.subplots(len(panes), 1, sharex=True, figsize=(10, 0.8 + 2.6 * len(panes)), squeeze=False)
    for ax, pane in zip(axes[:, 0], panes):
        for signal in pane.get("signals", []):
            name = find_trace(names, signal)
            if name is None:
                missing.append(signal)
                continue
            y = np.asarray(raw.get_trace(name).get_wave())
            if np.iscomplexobj(y):
                ax.plot(x, 20 * np.log10(np.maximum(np.abs(y), 1e-30)), label=f"{name} (dB)")
            else:
                ax.plot(x, y, label=name)
        ax.set_title(pane.get("pane_title", ""), fontsize=10)
        ax.grid(True, alpha=0.3)
        if ax.has_data():
            ax.legend(loc="best", fontsize=8)
        if ac:
            ax.set_xscale("log")
    axes[-1, 0].set_xlabel(names[0] if names else "")
    if title:
        fig.suptitle(title)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    plt.close(fig)
    note = f"Traces in the file ({len(names)}): {', '.join(names[:60])}{' ...' if len(names) > 60 else ''}"
    if missing:
        note += f"\nNot in the file: {', '.join(missing)}"
    return buf.getvalue(), note
