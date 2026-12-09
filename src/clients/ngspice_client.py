"""
ngspice over a RemoteSession: what EldoClient is for Eldo.

Batch runs report errors and the results of .meas statements; the interactive REPL (ngspice -p) keeps a circuit
loaded between commands and shows its plot windows on the display of the session; render_waveforms draws a .raw
file into a PNG, for an agent to look at.
"""
import contextlib
import io
import logging
import posixpath
import re
import secrets
import shlex
import sys

from src.core.ssh_client import RemoteSession, resolve_dir, shell_path

logger = logging.getLogger("eda_mcp.ngspice_client")

# "name = value ..." as ngspice prints the results of .meas statements (under "Measurements for ...") and of meas
# commands in .control blocks (without a heading). After the value come only "key= value" pairs (at=, targ=, trig=),
# so that the resource summary closing a batch log ("Stack = 0 bytes.") is not one. "name = failed": a param or
# expression measurement that found nothing
MEASURE = re.compile(r"^([A-Za-z_][\w.\-]*)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|failed)(?=\s*$|\s+\w+\s*=)")
# A trig/targ, when or find measurement that found nothing: ngspice prints its statement, then "failed!"
MEASURE_FAILED = re.compile(r"^\.?meas(?:ure)?\s+\w+\s+([A-Za-z_][\w.\-]*)\s.*\bfailed!?$", re.IGNORECASE)
# Lines of an ngspice log that report a failed run
ERROR = re.compile(r"^\s*(error|fatal)\b|error:|simulation\(s\) aborted|timestep too small|stepping failed|\bop failed|"
                   r"iteration limit reached|circuit not parsed", re.IGNORECASE)
# A command that ends ngspice: anything sent after it in the same request would reach the shell
QUIT_LINE = re.compile(r"(?m)^\s*(quit|exit)\b")
# What an earlier request left unread: the echo of its marker (after the prompt ngspice shows inside a control
# block, "> "), and the marker
STALE_MARKER = re.compile(r"(?m)^(> ?)?(echo )?MCP_DONE_[0-9a-f]{8}[ \t]*\r?(\n|$)")
PROMPT = re.compile(r"ngspice \d+ -> ?")


def parse_measures(log: str) -> list[tuple[str, str]]:
    """The measurement results of an ngspice log: its 'name = value' lines, and 'name = failed' for a measurement
    that found nothing."""
    found = []
    for line in log.splitlines():
        line = line.strip()
        match = MEASURE.match(line)
        if match:
            found.append((match.group(1), match.group(2)))
            continue
        match = MEASURE_FAILED.match(line)
        if match:
            found.append((match.group(1), "failed"))
    return found


class NgspiceClient:
    def __init__(self, session: RemoteSession):
        self.session = session
        self.work_dir = (getattr(session, "config", {}) or {}).get("work_dir", "/foss/designs")
        self.interactive_active = False
        self.interactive_netlist = None
        # The line the REPL's shell prints when ngspice exits, and that shell's process
        self._exit_token = ""
        self._repl_process = None

    def _cd(self, work_dir: str) -> str:
        target = resolve_dir(work_dir, self.work_dir)
        code, out, _ = self.session.execute_command(f"cd {shell_path(target)}")
        if code != 0:
            raise RuntimeError(f"could not cd to '{target}': {out.strip()}")
        return target

    def _repl_holds_shell(self) -> bool:
        """Whether the REPL holds this tool's shell; a REPL whose shell has gone is ended here."""
        if self.interactive_active and not self._repl_alive():
            self._ended()
        return self.interactive_active

    def _repl_alive(self) -> bool:
        # ngspice runs in the shell that started it: a new shell (a timeout closed the old one, the container
        # restarted) has no ngspice, and lines sent to it would run as shell commands
        process = self.session.process
        return process is not None and process is self._repl_process and process.poll() is None

    def _ended(self):
        self.interactive_active = False
        self.interactive_netlist = None
        self._repl_process = None

    def _exit_line(self) -> str:
        return rf"(?m)^{self._exit_token}[ \t]*\r?$"

    def run_script(self, netlist: str, work_dir: str = "", timeout: float = 120.0) -> str:
        """Batch simulation of a netlist (ngspice -b), logged next to it."""
        if self._repl_holds_shell():
            return "Error: the interactive ngspice session holds this tool's shell; stop it first (action='stop_interactive')."
        self.session.connect()
        netlist = netlist.strip()
        if not netlist:
            return "Error: netlist path is required for an ngspice batch simulation."
        target = self._cd(work_dir)
        # Next to the netlist; a relative path resolves in the session's working directory, target
        log_path = posixpath.join(posixpath.dirname(netlist), posixpath.splitext(posixpath.basename(netlist))[0] + ".log")
        # A stale log of an earlier run must not pass for this run's when ngspice writes none (not found, crashed)
        exit_code, stdout, _ = self.session.execute_command(
            f"rm -f {shlex.quote(log_path)}; ngspice -b -o {shlex.quote(log_path)} {shlex.quote(netlist)}", timeout=timeout)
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

    @staticmethod
    def _clean(text: str) -> str:
        return STALE_MARKER.sub("", PROMPT.sub("", text)).strip()

    def _send(self, lines: str, timeout: float) -> tuple[str, str]:
        """Sends lines to the ngspice REPL, then 'echo <marker>', and reads until the marker comes back or ngspice
        exits.

        Returns (state, output): state 'done' when ngspice printed the marker (ngspice pipe mode echoes each command
        after its prompt, the shell does not), 'gone' when ngspice exited (its shell printed the exit token) or the
        shell printed the marker, 'busy' when neither came within timeout. Matching a marker, not the last line,
        copes with messages that ngspice prints after its prompt."""
        marker = f"MCP_DONE_{secrets.token_hex(4)}"
        marker_line = rf"(?m)^{marker}[ \t]*\r?$"
        ending = rf"(?m)^(?:{marker}|{self._exit_token})[ \t]*\r?$"
        _, out, _ = self.session.execute_interactive_stream(f"{lines}\necho {marker}", prompt_regex=ending,
                                                            timeout=timeout, match_anywhere=True)
        exited = re.search(self._exit_line(), out)
        echoed = out.find(f"echo {marker}")
        if exited:
            # The shell goes on with the lines ngspice left unread (the marker's echo among them): read what it
            # prints, so that the next command's output does not begin with it
            state, body = "gone", out[:exited.start()] + out[exited.end():] + self.session.read_available(0.3)
        elif re.search(marker_line, out):
            state = "done" if echoed >= 0 else "gone"
            body = out[:echoed] if echoed >= 0 else re.sub(marker_line, "", out)
        else:
            state, body = "busy", out
        return state, self._clean(body)

    def start_interactive(self, netlist: str = "", work_dir: str = "", timeout: float = 120.0) -> str:
        """Starts the ngspice REPL (ngspice -p) in this tool's shell, loading netlist if given."""
        if self._repl_holds_shell():
            return f"The interactive ngspice session is already running ({self.interactive_netlist}). Send commands with action='run_interactive'."
        self.session.connect()
        target = self._cd(work_dir)
        netlist = netlist.strip()
        command = f"ngspice -p {shlex.quote(netlist)}" if netlist else "ngspice -p"
        self._exit_token = f"NGSPICE_EXITED_{secrets.token_hex(4)}"
        # One line for the shell: it runs ngspice and prints the exit token the moment ngspice exits (quit, a
        # crash), whatever ngspice's buffered input took with it. The shell reads a pipe a byte at a time, so the
        # lines after this one reach ngspice. noaskquit: quit must not wait for a confirmation that nobody answers
        state, out = self._send(f"{command}; echo {self._exit_token}\nset noaskquit", timeout)
        if state == "gone":
            return (f"Error: ngspice is not running in {target}: it did not start, or it ended at once (a .control "
                    f"block that ends in quit or exit?).\nOutput:\n{out}")
        self.interactive_active = True
        self.interactive_netlist = netlist or "no netlist"
        self._repl_process = self.session.process
        if state == "busy":
            return (f"ngspice started in {target} but was still busy after {timeout:g}s (a long .control section?). "
                    f"Its output so far:\n{out}\n\nSend a command once it is done, or stop it with action='stop_interactive'.")
        return f"Started the interactive ngspice session for '{self.interactive_netlist}' in {target}.\nOutput:\n{out}"

    def run_interactive(self, command: str, timeout: float = 60.0) -> str:
        """Sends commands (one per line) to the ngspice REPL and returns their output."""
        if not self._repl_holds_shell():
            return ("Error: no interactive ngspice session (none was started, or ngspice went with its shell: a "
                    "timeout closed it, or the container restarted); start one with action='start_interactive'.")
        command = command.strip()
        if not command:
            return f"The interactive ngspice session is running ({self.interactive_netlist}). Provide a command."
        if command in ("quit", "exit"):
            return self.stop_interactive()
        if QUIT_LINE.search(command):
            return ("Error: quit or exit ends ngspice, and the lines after it would reach the shell: send it alone, or "
                    "use action='stop_interactive'. Nothing was sent.")
        # What came after an earlier request gave up; and the exit token, when ngspice has exited since (crashed):
        # lines sent now would run as shell commands
        earlier = self.session.read_available(0.05)
        exited = re.search(self._exit_line(), earlier)
        if exited:
            earlier = earlier[:exited.start()] + earlier[exited.end():] + self.session.read_available(0.3)
        earlier = self._clean(earlier)
        earlier = f"--- OUTPUT OF EARLIER COMMANDS ---\n{earlier}\n\n" if earlier else ""
        if exited:
            self._ended()
            return f"Error: ngspice has exited; the session is closed and '{command}' was not sent.\n\n{earlier}".rstrip()
        state, out = self._send(command, timeout)
        if state == "gone":
            self._ended()
            return f"[Interactive ngspice]: {command}\n\n{earlier}ngspice has exited; the session is closed.\n--- OUTPUT ---\n{out}"
        note = (f"\n\n(ngspice was still busy after {timeout:g}s; the rest of its output comes with the next command)"
                if state == "busy" else "")
        return f"[Interactive ngspice]: {command}\n\n{earlier}--- OUTPUT ---\n{out}{note}"

    def stop_interactive(self) -> str:
        if not self.interactive_active:
            return "No interactive ngspice session is running."
        try:
            if not self._repl_alive():
                return "ngspice had already gone with the shell it ran in; the session is closed."
            exit_line = self._exit_line()
            if re.search(exit_line, self.session.read_available(0.05)):
                return "ngspice had already exited; the session is closed."
            # quit alone: ngspice reads its input buffered and would swallow anything sent with it. Its shell prints
            # the exit token once ngspice has exited
            _, out, _ = self.session.execute_interactive_stream("quit", prompt_regex=exit_line, timeout=15.0,
                                                                match_anywhere=True)
            if not re.search(exit_line, out):
                # Still busy with an analysis: end its shell, ngspice with it; the next request starts a new one
                self.session.close()
                return "ngspice did not quit within 15s (busy with an analysis?); ended its shell, and ngspice with it."
        finally:
            self._ended()
        return "Stopped the interactive ngspice session."

    def run_terminal_command(self, command: str, work_dir: str = "", timeout: float = 60.0) -> str:
        if self._repl_holds_shell():
            return "Error: the interactive ngspice session holds this tool's shell; stop it first (action='stop_interactive')."
        self.session.connect()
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


# The default layout: at most this many traces in a pane, and this many panes
PANE_TRACES = 8
MAX_PANES = 6


def default_layout(names: list[str]) -> list[dict]:
    """The voltages, then the currents, PANE_TRACES to a pane and MAX_PANES panes at most, of which the currents keep
    one (the Eldo visualizer groups them the same way)."""
    axis = names[0].lower() if names else ""
    voltages = [n for n in names[1:] if not n.lower().startswith("i")]
    currents = [n for n in names[1:] if n.lower().startswith("i")]
    panes = {title: [{"pane_title": title, "signals": group[start:start + PANE_TRACES]}
                     for start in range(0, len(group), PANE_TRACES)]
             for title, group in (("Voltages", voltages), ("Currents", currents))}
    kept = min(len(panes["Currents"]), max(1, MAX_PANES - len(panes["Voltages"])))
    layout = panes["Voltages"][:MAX_PANES - kept] + panes["Currents"][:kept]
    return layout or [{"pane_title": "Waveforms", "signals": [n for n in names if n.lower() != axis]}]


def render_waveforms(raw_path: str, layout: list[dict] | None = None, title: str = "") -> tuple[bytes, str]:
    """Draws a SPICE .raw file into a PNG: its first plot with more than one point, one pane per layout entry, AC
    traces in dB on a logarithmic frequency axis. Returns the PNG and a note on the plot and its traces."""
    # stdout is the server's MCP channel: whatever the libraries print goes to stderr
    with contextlib.redirect_stdout(sys.stderr):
        return _render(raw_path, layout, title)


def _render(raw_path: str, layout: list[dict] | None, title: str) -> tuple[bytes, str]:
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
    plots = list(raw.plots)
    if not plots:
        raise ValueError("the file holds no plot")
    # A file can hold several plots (ngspice -r, or write after several analyses), the first often an operating
    # point of a single point: the first with more than one point is the one to draw
    plot = next((p for p in plots if p.get_len() > 1), plots[0])
    names = list(plot.get_trace_names())
    try:
        axis = np.asarray(plot.get_axis())
    except Exception:
        # PyLTSpice knows time and frequency axes only; a DC sweep has its sweep variable first
        axis = np.asarray(plot.get_trace(names[0]).get_wave())
    ac = np.iscomplexobj(axis)
    x = np.abs(axis) if ac else np.real(axis)
    panes = layout or default_layout(names)
    missing, drawn = [], set()
    fig, axes = plt.subplots(len(panes), 1, sharex=True, figsize=(10, 0.8 + 2.6 * len(panes)), squeeze=False)
    for ax, pane in zip(axes[:, 0], panes):
        for signal in pane.get("signals", []):
            name = find_trace(names, signal)
            if name is None:
                missing.append(signal)
                continue
            drawn.add(name)
            y = np.asarray(plot.get_trace(name).get_wave())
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
    note = (f"X axis: {names[0] if names else '?'}. Traces in the file ({len(names)}): {', '.join(names[:60])}"
            f"{' ...' if len(names) > 60 else ''}")
    if len(plots) > 1:
        note = (f"Plot: {plot.get_plot_name()} (the file holds {len(plots)}: "
                f"{', '.join(p.get_plot_name() for p in plots)}). {note}")
    if len(x) < 2:
        note += "\nThe plot has a single point (an operating point): there is no curve to draw."
    if not layout and len(drawn) < len(names) - 1:
        note += (f"\nDrawn: {len(drawn)} of the {len(names) - 1} traces ({PANE_TRACES} to a pane, {MAX_PANES} panes); "
                 f"pass layout for the others.")
    if missing:
        note += f"\nNot in the file: {', '.join(missing)}"
    return buf.getvalue(), note
