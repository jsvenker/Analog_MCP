"""
Physical verification with the sak scripts of an IIC-OSIC-TOOLS container: the open-source counterpart of the
Calibre runs of the Virtuoso flow. DRC with KLayout, Magic or gdscheck and LVS with KLayout or Magic+Netgen report
through their JSON summaries; PEX with Magic or kpex writes a SPICE netlist. DRC and LVS results can be loaded into
the live KLayout window (its marker and netlist browsers).
"""
import json
import logging
import posixpath
import re
import shlex
from typing import Optional

from src.core.ssh_client import RemoteSession, resolve_dir, shell_path

logger = logging.getLogger("eda_mcp.verify_client")

DRC_FLAGS = {"klayout": "-k", "magic": "-m", "both": "-b", "gdscheck": "-g"}
LVS_FLAGS = {"klayout": "-k", "magic": "-m", "both": "-b"}
PEX_ENGINES = ("magic", "kpex")


def _stem(path: str) -> str:
    name = posixpath.basename(path)
    for ext in (".gz", ".gds", ".oas", ".mag", ".klay"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _um(value) -> str:
    return f"{value:.3f}" if isinstance(value, (int, float)) else str(value)


def format_drc(data: dict, markers_per_rule: int = 3) -> str:
    # Every field read leniently: one odd value must not cost the whole report
    lines = [f"DRC {data.get('status', '?')}: {data.get('total', '?')} violation(s), {data.get('waived', 0)} waived"]
    for report in data.get("reports") or []:
        lines.append(f"\n[{report.get('engine')}] top cell {report.get('top_cell')}: {report.get('total')} violation(s) "
                     f"- report {report.get('path')}")
        for rule in report.get("rules") or []:
            lines.append(f"  {rule.get('rule')} x{rule.get('count')}: {str(rule.get('description') or '').strip()}")
            for marker in (rule.get("markers") or [])[:markers_per_rule]:
                box = ", ".join(_um(v) for v in marker.get("bbox_um") or [])
                lines.append(f"      at {marker.get('cell')} [{box}] um")
    if any(isinstance(rule.get("count"), int) and rule["count"] > markers_per_rule
           for report in data.get("reports") or [] for rule in report.get("rules") or []):
        lines.append(f"\n(at most {markers_per_rule} markers shown per rule; the report file has every one)")
    return "\n".join(lines)


def format_lvs(data: dict) -> str:
    verdict = "match" if data.get("match") else "MISMATCH"
    lines = [f"LVS {data.get('status', '?')}: {verdict}"]
    for report in data.get("reports") or []:
        lay, sch = report.get("layout") or {}, report.get("schematic") or {}
        lines.append(f"\n[{report.get('engine')}] {report.get('top_cell')}: {'match' if report.get('match') else 'MISMATCH'} "
                     f"- report {report.get('path')}")
        if lay or sch:
            lines.append(f"  layout: {lay.get('devices', '?')} devices, {lay.get('nets', '?')} nets; "
                         f"schematic: {sch.get('devices', '?')} devices, {sch.get('nets', '?')} nets")
        if report.get("property_errors"):
            lines.append("  device parameters differ (W, L, ...)")
        unmatched = report.get("unmatched") or {}
        for kind, items in unmatched.items():
            if items:
                shown = ", ".join(f"{i.get('side')}:{i.get('name')}" for i in items[:12])
                lines.append(f"  unmatched {kind}: {shown}{' ...' if len(items) > 12 else ''}")
        # A wrong connection, or a W or L that differs (KLayout leaves property_errors false then), shows only as
        # unmatched nets around the device when the device counts agree
        if (not report.get("match") and not report.get("property_errors") and lay and lay.get("devices") == sch.get("devices")
                and unmatched.get("nets") and not unmatched.get("devices")):
            lines.append("  the device counts agree, so a connection or a device parameter (W, L) differs: the .lvsdb's "
                         "cross-reference names the devices (designer_guide topic 'verification')")
    return "\n".join(lines)


class VerifyClient:
    def __init__(self, session: RemoteSession, klayout=None):
        self.session = session
        self.klayout = klayout
        self.work_dir = (getattr(session, "config", {}) or {}).get("work_dir", "/foss/designs")

    def _target(self, work_dir: str) -> str:
        return resolve_dir(work_dir, self.work_dir)

    def _absolute(self, path: str, work_dir: str) -> str:
        return path if posixpath.isabs(path) else posixpath.normpath(posixpath.join(work_dir, path))

    def _run_json(self, command: str, log: str, timeout: float) -> tuple[Optional[dict], str]:
        code, out, _ = self.session.execute_command(command, timeout=timeout)
        # The script's JSON document begins a line; text before it (a tool that printed to stdout) or after it is
        # not part of it
        decoder = json.JSONDecoder()
        for found in re.finditer(r"(?m)^\{", out):
            try:
                data, _ = decoder.raw_decode(out, found.start())
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data, ""
        _, tail, _ = self.session.execute_command(f"tail -n 30 {shell_path(log)} 2>/dev/null")
        return None, f"(exit status {code}) {out.strip()}\n--- {log} ---\n{tail.strip()}"

    def _script_error(self, script: str, data: dict, log: str) -> str:
        """The error a sak script reported in its JSON, with the [ERROR] lines of its log, which say why."""
        _, lines, _ = self.session.execute_command(f"grep -F '[ERROR]' {shlex.quote(log)} 2>/dev/null | tail -n 5")
        reason = f"\n{lines.strip()}" if lines.strip() else ""
        return f"Error: {script}: {data.get('error')} (exit {data.get('exit_code')}); log {log}{reason}"

    def drc(self, layout: str, engine: str = "klayout", level: str = "", work_dir: str = "", out_dir: str = "",
            show: bool = False, timeout: float = 900.0) -> str:
        """DRC of a layout file (.gds, .gds.gz, .mag) with sak-drc.sh; level: precheck, macro (default) or regular."""
        flag = DRC_FLAGS.get(engine.strip().lower())
        if not flag:
            return f"Error: unknown DRC engine '{engine}' (use {', '.join(DRC_FLAGS)})."
        self.session.connect()
        target = self._target(work_dir)
        out = out_dir.strip() or f"drc_{_stem(layout)}"
        log = posixpath.join(out, "sak-drc.log")
        level_arg = f"-l {shlex.quote(level.strip())} " if level.strip() else ""
        data, error = self._run_json(
            f"cd {shell_path(target)} && mkdir -p {shlex.quote(out)} && "
            f"sak-drc.sh --json {flag} {level_arg}-w {shlex.quote(out)} {shlex.quote(layout)} 2> {shlex.quote(log)}",
            posixpath.join(target, log), timeout)
        if data is None:
            return f"Error: sak-drc.sh gave no result {error}"
        if data.get("status") == "error":
            return self._script_error("sak-drc.sh", data, posixpath.join(target, log))
        text = format_drc(data)
        if show:
            reports = [r["path"] for r in data.get("reports", []) if r.get("format") == "lyrdb"]
            text += "\n\n" + (self._show(self._absolute(layout, target), reports, "rdb") if reports
                              else "Nothing to show in KLayout: no .lyrdb report (use engine='klayout').")
        return text

    def lvs(self, schematic: str, layout: str, cell: str, engine: str = "klayout", work_dir: str = "",
            out_dir: str = "", show: bool = False, timeout: float = 900.0) -> str:
        """LVS of a layout against a schematic (.sch, SPICE/CDL netlist or Verilog) with sak-lvs.sh."""
        flag = LVS_FLAGS.get(engine.strip().lower())
        if not flag:
            return f"Error: unknown LVS engine '{engine}' (use {', '.join(LVS_FLAGS)})."
        if not (schematic.strip() and layout.strip() and cell.strip()):
            return "Error: LVS needs 'schematic', 'layout' and 'cell'."
        self.session.connect()
        target = self._target(work_dir)
        out = out_dir.strip() or f"lvs_{cell.strip()}"
        log = posixpath.join(out, "sak-lvs.log")
        data, error = self._run_json(
            f"cd {shell_path(target)} && mkdir -p {shlex.quote(out)} && sak-lvs.sh --json {flag} -w {shlex.quote(out)} "
            f"-s {shlex.quote(schematic)} -l {shlex.quote(layout)} -c {shlex.quote(cell)} 2> {shlex.quote(log)}",
            posixpath.join(target, log), timeout)
        if data is None:
            return f"Error: sak-lvs.sh gave no result {error}"
        if data.get("status") == "error":
            return self._script_error("sak-lvs.sh", data, posixpath.join(target, log))
        text = format_lvs(data)
        if show:
            reports = [r["path"] for r in data.get("reports", []) if r.get("format") == "lvsdb"]
            text += "\n\n" + (self._show(self._absolute(layout, target), reports, "lvsdb") if reports
                              else "Nothing to show in KLayout: no .lvsdb report (use engine='klayout').")
        return text

    def pex(self, layout: str, mode: int = 2, engine: str = "magic", subckt: str = "", schematic: str = "",
            work_dir: str = "", out_dir: str = "", timeout: float = 900.0) -> str:
        """Parasitic extraction with sak-pex.sh: mode 1 C-decoupled, 2 C-coupled (default), 3 full RC."""
        engine = engine.strip().lower()
        if engine not in PEX_ENGINES:
            return f"Error: unknown PEX engine '{engine}' (use {', '.join(PEX_ENGINES)})."
        if int(mode) not in (1, 2, 3):
            return "Error: PEX mode is 1 (C-decoupled), 2 (C-coupled) or 3 (full RC)."
        self.session.connect()
        target = self._target(work_dir)
        out = out_dir.strip() or f"pex_{_stem(layout)}"
        log = posixpath.join(out, "sak-pex.log")
        args = ["-k"] if engine == "kpex" else []
        args += ["-m", str(int(mode)), "-w", out]
        if subckt.strip():
            args += ["-n", subckt.strip()]
        if schematic.strip() and engine == "kpex":
            args += ["-S", schematic.strip()]
        log_path = posixpath.join(target, log)
        # Its console output tells why when it does not run (a work_dir that does not exist, say), and the log is
        # read where this run wrote it, not where the shell happens to be
        code, console, _ = self.session.execute_command(
            f"cd {shell_path(target)} && mkdir -p {shlex.quote(out)} && "
            f"sak-pex.sh {' '.join(shlex.quote(a) for a in args)} {shlex.quote(layout)} > {shlex.quote(log)} 2>&1",
            timeout=timeout)
        _, log_text, _ = self.session.execute_command(f"cat {shell_path(log_path)} 2>/dev/null")
        found = re.search(r"netlist is <([^>]+)>", log_text)
        if code != 0 or not found:
            shown = "\n".join(log_text.splitlines()[-30:]) or "(no log)"
            detail = f"\n{console.strip()}" if console.strip() else ""
            return f"Error: sak-pex.sh failed (exit status {code}).{detail}\n--- {log_path} ---\n{shown}"
        netlist = found.group(1)
        _, counts, _ = self.session.execute_command(
            "awk 'toupper(substr($1,1,1)) ~ /^[CRMXQD]$/ {n[toupper(substr($1,1,1))]++} "
            "END {for (k in n) printf \"%s=%d \", k, n[k]}' " + shlex.quote(netlist))
        names = {"C": "capacitors", "R": "resistors", "M": "MOSFETs", "X": "subcircuit instances", "Q": "BJTs", "D": "diodes"}
        summary = ", ".join(f"{int(v)} {names.get(k, k)}" for k, v in (p.split("=") for p in counts.split()))
        return (f"PEX ({engine}, mode {int(mode)}) done: {netlist}\nElements: {summary or 'none counted'}\n"
                f"Log: {log_path}")

    def _show(self, layout_path: str, reports: list[str], kind: str) -> str:
        """Opens the layout in the live KLayout (unless it is the current one) and loads the reports into its browser."""
        if self.klayout is None:
            return "No KLayout bridge to show the result in."
        # active_cellview_index is a property (pya makes a getter with a setter one); names start with _mcp: the
        # namespace is the agent's too
        if kind == "rdb":
            attach = ("for _mcp_p in _mcp_reports:\n"
                      "    _mcp_i = _mcp_view.create_rdb(_mcp_p.rsplit('/', 1)[-1])\n"
                      "    _mcp_view.rdb(_mcp_i).load(_mcp_p)\n"
                      "    _mcp_view.show_rdb(_mcp_i, _mcp_view.active_cellview_index)\n")
        else:
            attach = ("for _mcp_p in _mcp_reports:\n"
                      "    _mcp_db = pya.LayoutVsSchematic()\n"
                      "    _mcp_db.read(_mcp_p)\n"
                      "    _mcp_i = _mcp_view.add_lvsdb(_mcp_db)\n"
                      "    _mcp_view.show_lvsdb(_mcp_i, _mcp_view.active_cellview_index)\n")
        script = (f"_mcp_path = {layout_path!r}\n_mcp_reports = {reports!r}\n"
                  "_mcp_view = pya.LayoutView.current()\n"
                  "if _mcp_view is None or _mcp_view.active_cellview().filename() != _mcp_path:\n"
                  "    pya.MainWindow.instance().load_layout(_mcp_path, 1)\n"
                  "    _mcp_view = pya.LayoutView.current()\n"
                  "    _mcp_view.max_hier()\n"
                  "    _mcp_view.zoom_fit()\n"
                  f"{attach}"
                  "f'shown in KLayout: {len(_mcp_reports)} report(s) on {_mcp_path}'")
        return self.klayout.run(script, timeout=60.0)
