import os
import posixpath
import re
import inspect
import tempfile
import sys
import time
import json
import shlex
import logging
import subprocess
import anyio
from urllib.parse import urlparse, unquote
from typing import Any, List, Dict
from mcp.server.fastmcp import FastMCP, Context, Image
from src.core.ssh_client import RemoteSession, resolve_dir, shell_path
from src.core.scp_client import SCPClient, validate_remote_path
from src.core.command_guard import CommandGuard
from src.clients.virtuoso_client import VirtuosoClient, DEFAULT_WORK_DIR
from src.clients.eldo_client import EldoClient
from src.clients.workboard_client import WorkBoardClient
from src.clients.gui_bridge_client import XschemClient, KlayoutClient
from src.clients.ngspice_client import NgspiceClient, render_waveforms
from src.clients.verify_client import VerifyClient
from src.issue_reporter import IssueReporter

# Get absolute path to base dir (repo root) and setup logs logging folder
base_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
logs_dir = os.path.join(base_dir, "logs")
os.makedirs(logs_dir, exist_ok=True)

# Generate unique log file for each server instance (timestamp + PID)
session_timestamp = time.strftime("%Y%m%d_%H%M%S")
log_filename = f"eda_mcp_{session_timestamp}_{os.getpid()}.log"
log_filepath = os.path.join(logs_dir, log_filename)


def _server_alive(log_name: str) -> bool:
    """Whether the server that writes a log (its PID ends the name) still runs."""
    pid = log_name[:-len(".log")].rsplit("_", 1)[-1]
    if not pid.isdigit():
        return False
    if os.name == "nt":
        # os.kill(pid, 0) on Windows sends CTRL_C_EVENT to a console process group: ask for the process instead
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


# A client such as omp may start a server per session: keep the newest 100 logs (their names sort by time), and the
# logs of servers that still run
for _old_log in sorted(f for f in os.listdir(logs_dir) if f.startswith("eda_mcp_") and f.endswith(".log"))[:-99]:
    if _server_alive(_old_log):
        continue
    try:
        os.remove(os.path.join(logs_dir, _old_log))
    except OSError:
        pass

# Configure logger
logger = logging.getLogger("EDA_MCP")
logger.setLevel(logging.INFO)

formatter = logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s")

# File handler for saving logs in logs/
file_handler = logging.FileHandler(log_filepath, encoding="utf-8")
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)

# Attach file handler to eda_mcp module logger as well
logging.getLogger("eda_mcp").addHandler(file_handler)
logging.getLogger("eda_mcp").setLevel(logging.INFO)

# Stderr handler for stdio output
stderr_handler = logging.StreamHandler(sys.stderr)
stderr_handler.setFormatter(formatter)
logger.addHandler(stderr_handler)

logger.info(f"EDA_MCP Server logging initialized. Log file: {log_filepath}")

# The config directory, EDA_MCP_CONFIG_DIR or config/, holds the connection settings of every tool and, in
# config_server.json, the tools this server offers and its instructions. Without that file: the Virtuoso/Eldo flow.
# A relative EDA_MCP_CONFIG_DIR is the repository's, as instructions_file and guides_dir are; one that does not exist
# stops the server rather than leave it on the Virtuoso/Eldo flow of config/
config_dir = os.path.join(base_dir, os.environ.get("EDA_MCP_CONFIG_DIR") or "config")
if not os.path.isdir(config_dir):
    raise FileNotFoundError(f"EDA_MCP_CONFIG_DIR: no directory {config_dir}")
server_config = {}
if os.path.exists(os.path.join(config_dir, "config_server.json")):
    with open(os.path.join(config_dir, "config_server.json"), "r", encoding="utf-8") as f:
        server_config = json.load(f)
DEFAULT_TOOLS = ["remote_control", "virtuoso", "eldo", "workboard", "report_issue"]
enabled_tools = server_config.get("tools") or DEFAULT_TOOLS
instructions = None
if server_config.get("instructions_file"):
    with open(os.path.join(base_dir, server_config["instructions_file"]), "r", encoding="utf-8") as f:
        instructions = f.read()
guides_dir = os.path.join(base_dir, server_config.get("guides_dir", "context/designer"))
logger.info(f"Config directory {config_dir}; tools: {', '.join(enabled_tools)}")

# Initialize FastMCP named EDA_MCP
mcp = FastMCP("EDA_MCP", instructions=instructions)

def _tool_config(tool: str) -> str:
    """config_<tool>.json of the config directory, else its config.json."""
    path = os.path.join(config_dir, f"config_{tool}.json")
    return path if os.path.exists(path) else os.path.join(config_dir, "config.json")

# Get tool-specific config paths inside the config directory
remote_control_config = _tool_config("remote_control")
virtuoso_config = _tool_config("virtuoso")
eldo_config = _tool_config("eldo")

# Dedicated SSH sessions per tool
remote_session = RemoteSession(config_path=remote_control_config)
virtuoso_session = RemoteSession(config_path=virtuoso_config)
virtuoso_standalone_session = RemoteSession(config_path=virtuoso_config)
eldo_session = RemoteSession(config_path=eldo_config)

virtuoso_client = VirtuosoClient(session=virtuoso_session)
virtuoso_standalone_client = VirtuosoClient(session=virtuoso_standalone_session)
eldo_client = EldoClient(session=eldo_session)
workboard_client = WorkBoardClient(base_workboard_dir=os.path.join(base_dir, "workboard"))

# The open-source kit of an IIC-OSIC-TOOLS container: xschem and KLayout live through their bridges, ngspice, and
# the sak scripts for DRC, LVS and PEX, each in a session of its own
xschem_client = XschemClient(session=RemoteSession(config_path=_tool_config("xschem")))
klayout_client = KlayoutClient(session=RemoteSession(config_path=_tool_config("klayout")))
ngspice_client = NgspiceClient(session=RemoteSession(config_path=_tool_config("ngspice")))
verify_client = VerifyClient(session=RemoteSession(config_path=_tool_config("verify")), klayout=klayout_client)
command_guard = CommandGuard.from_config(
    config_path=os.path.join(config_dir, "command_guard.json"),
    audit_log_path=os.path.join(logs_dir, "remote_commands_audit.jsonl"),
)
logger.info(f"Command guard {'enabled' if command_guard.enabled else 'DISABLED'}; allowed dirs: {command_guard.allowed_dirs}")

def _guard_command(tool: str, command: str, cwd: str = None, dry_run: bool = False) -> str:
    """Runs CommandGuard on a shell command. Returns an error/dry-run message to return instead of executing, or ""."""
    ok, reason = command_guard.validate(command, cwd=cwd)
    command_guard.audit(tool, command, ok, reason, dry_run=dry_run)
    if not ok:
        logger.warning(f"[COMMAND GUARD] {tool} blocked: {command!r} -> {reason}")
        return command_guard.blocked_message(reason)
    if dry_run:
        return f"[DRY RUN] Command was NOT executed.\nCommand: {command}\nGuard verdict: {reason} (would run)."
    return ""

def _format_result_summary(res: str, max_len: int = 300) -> str:
    """Formats tool return result on a single line for clean, full lifecycle logging."""
    if not res:
        return "<empty>"
    lines = [line.strip() for line in res.strip().splitlines() if line.strip()]
    clean = " || ".join(lines)
    if len(clean) > max_len:
        return f"{clean[:max_len]}... [{len(res)} bytes total]"
    return clean

def remote_control(action: str, command: str = "", path: str = "", content: str = "", timeout: float = 60.0, dry_run: bool = False) -> str:
    """
    Execute shell commands and perform file operations on the remote EDA server.
    
    Args:
        action: The operation to perform ('run_command', 'read_file', or 'write_file')
        command: Shell command to execute when action='run_command'
        path: Remote file path when action='read_file' or action='write_file'
        content: Text content to write when action='write_file'
        timeout: Maximum wait time in seconds for execution (default: 60.0)
        dry_run: If True, only report whether the command guard would allow 'run_command'/'write_file' (nothing is executed)

    Safety guard: destructive commands (rm, mv, chmod, redirects, ...) may only target paths inside the
    allowed directories (default ~/Desktop/cmos65, ~/Desktop/eldo, /tmp); mkfs/dd/shutdown etc. are always blocked.
    """
    logger.info(f"[TOOL CALL] remote_control: action={action!r}, command={command!r}, path={path!r}, content_len={len(content)}, timeout={timeout}, dry_run={dry_run}")
    start_time = time.time()
    act = action.lower().strip()
    
    try:
        if act in ("run_command", "run_remote_command", "run", "exec", "execute"):
            if not command.strip():
                return "Error: 'command' argument is required when action='run_command'."
            guard_msg = _guard_command("remote_control", command, dry_run=dry_run)
            if guard_msg:
                return guard_msg
            exit_code, stdout, stderr = remote_session.execute_command(command, timeout=timeout)
            output = []
            output.append(f"Exit Status: {exit_code}")
            if stdout.strip():
                output.append(f"\n--- STDOUT ---\n{stdout}")
            if stderr.strip():
                output.append(f"\n--- STDERR ---\n{stderr}")
            res = "\n".join(output)
            
        elif act in ("read_file", "read_remote_file", "read"):
            if not path.strip():
                return "Error: 'path' argument is required when action='read_file'."
            res = remote_session.read_file(path, timeout=timeout)
            
        elif act in ("write_file", "write_remote_file", "write"):
            if not path.strip():
                return "Error: 'path' argument is required when action='write_file'."
            ok, reason = command_guard.check_write_path(path)
            command_guard.audit("remote_control.write_file", path, ok, reason, dry_run=dry_run)
            if not ok:
                return command_guard.blocked_message(reason)
            if dry_run:
                return f"[DRY RUN] write_file to '{path}' was NOT executed. Guard verdict: {reason} (would write {len(content)} bytes)."
            write_res = remote_session.write_file(path, content, timeout=timeout)
            res = write_res or f"Successfully wrote {len(content)} bytes to remote file '{path}'."
            
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'run_command', 'read_file', 'write_file'."
            
        duration = time.time() - start_time
        logger.info(f"[TOOL RESULT] remote_control (action={act}) finished in {duration:.2f}s | Result: {_format_result_summary(res)}")
        return res
        
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"[TOOL ERROR] remote_control (action={action}) failed in {duration:.2f}s: {e}")
        return f"Error in remote_control tool: {str(e)}"

def virtuoso(action: str, command: str = "", timeout: float = 30.0) -> str:
    """
    Control and interact with Cadence Virtuoso. Always runs in the Virtuoso session directory (~/Desktop/cmos65).
    
    Args:
        action: The operation to perform ('assisted_run', 'standalone', 'start_standalone', 'stop_standalone', 'run_terminal_command', 'exit')
        command: SKILL code when action='assisted_run'/'standalone', or shell command when action='run_terminal_command'
        timeout: Maximum wait time in seconds for execution/response (default: 30.0)
    """
    logger.info(f"[TOOL CALL] virtuoso: action={action!r}, command={command!r}, timeout={timeout}")
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act in ("assisted_run", "assisted", "run"):
            if not command.strip():
                res = "Error: 'command' argument is required when action='assisted_run'."
            else:
                res = virtuoso_client.assisted_run(skill_code=command, work_dir=DEFAULT_WORK_DIR, timeout=timeout)
        elif act in ("standalone", "run_standalone"):
            res = virtuoso_standalone_client.run_standalone(command=command, work_dir=DEFAULT_WORK_DIR, timeout=timeout)
        elif act in ("start_standalone", "start"):
            res = virtuoso_standalone_client.start_standalone(work_dir=DEFAULT_WORK_DIR)
        elif act in ("stop_standalone", "stop"):
            res = virtuoso_standalone_client.stop_standalone()
        elif act in ("run_terminal_command", "terminal_command", "run_terminal", "terminal", "cmd", "shell"):
            if not command.strip():
                res = "Error: 'command' argument is required when action='run_terminal_command'."
            else:
                res = _guard_command("virtuoso", command, cwd=DEFAULT_WORK_DIR) or \
                    virtuoso_client.run_terminal_command(command=command, work_dir=DEFAULT_WORK_DIR, timeout=timeout)
        elif act == "exit":
            res = virtuoso_client.exit()
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'assisted_run', 'standalone', 'start_standalone', 'stop_standalone', 'run_terminal_command', 'exit'."
        
        duration = time.time() - start_time
        logger.info(f"[TOOL RESULT] virtuoso (action={act}) finished in {duration:.2f}s | Result: {_format_result_summary(res)}")
        return res
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"[TOOL ERROR] virtuoso (action={action}) failed in {duration:.2f}s: {e}")
        return f"Error in virtuoso tool: {str(e)}"

def eldo(
    action: str = "run_terminal_command",
    command: str = "",
    file_path: str = "",
    layout: List[Dict[str, Any]] | None = None,
    work_dir: str = "~/Desktop/eldo",
    timeout: float = 30.0
) -> str:
    """
    Control and interact with Siemens/Mentor Graphics Eldo simulator and waveform visualizer.
    
    Args:
        action: The operation to perform ('run_terminal_command', 'start_interactive', 'run_interactive', 'stop_interactive', 'run_script', or 'visualize_waveforms')
        command: Netlist/script path when action='run_script'/'start_interactive', REPL command when action='run_interactive', shell command when action='run_terminal_command', or SPICE output file path when action='visualize_waveforms'.
        file_path: Simulation output file path when action='visualize_waveforms' (strictly expecting .raw or .spi3 files).
        layout: Array of pane objects defining how signals should be grouped into vertical plot panes when action='visualize_waveforms'.
                Each object MUST contain 'pane_title' (string) and 'signals' (list of strings).
        work_dir: Working directory for simulation execution (defaults to ~/Desktop/eldo if not specified)
        timeout: Maximum wait time in seconds for execution/response (default: 30.0)
    """
    logger.info(f"[TOOL CALL] eldo: action={action!r}, command={command!r}, file_path={file_path!r}, layout_panes={len(layout) if layout else 0}, work_dir={work_dir!r}, timeout={timeout}")
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act in ("visualize_waveforms", "visualize", "plot_waveforms", "plot"):
            target_path = file_path.strip() or command.strip()
            if not target_path:
                return "Error: 'file_path' or 'command' argument is required when action='visualize_waveforms'."
                
            ext = os.path.splitext(target_path)[1].lower()
            if ext not in ('.raw', '.spi3'):
                return f"Error: File must strictly target a .raw or .spi3 SPICE output file (got '{target_path}')."
                
            abs_path = os.path.abspath(os.path.expanduser(target_path))
            if not os.path.exists(abs_path):
                return f"Error: Simulation output file not found at '{abs_path}'."
                
            if layout is not None and isinstance(layout, list) and len(layout) > 0:
                for i, pane in enumerate(layout):
                    if not isinstance(pane, dict) or "pane_title" not in pane or "signals" not in pane:
                        return f"Error: Layout item at index {i} is invalid. Each object must have 'pane_title' and 'signals' keys."
            
            plotter_script = os.path.join(base_dir, "src", "clients", "eldo_plotter.py")
            cmd_args = [sys.executable, plotter_script, "--input", abs_path]
            if layout:
                cmd_args.extend(["--layout", json.dumps(layout)])
                
            proc = subprocess.Popen(cmd_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            duration = time.time() - start_time
            pane_count = len(layout) if layout else 0
            res = f"Successfully launched PyQtGraph waveform visualizer (Process PID: {proc.pid}) for SPICE output '{os.path.basename(abs_path)}' with {pane_count} specified pane(s)."
            logger.info(f"[TOOL RESULT] eldo (action={act}) finished in {duration:.2f}s | {res}")
            return res

        elif act in ("start_interactive", "start_inter", "start"):
            res = eldo_client.start_interactive(netlist_file=command, work_dir=work_dir)
        elif act in ("run_interactive", "run_inter", "interactive", "inter"):
            res = eldo_client.run_interactive(command=command, work_dir=work_dir, timeout=timeout)
        elif act in ("stop_interactive", "stop_inter", "stop", "exit_interactive", "exit"):
            res = eldo_client.stop_interactive(work_dir=work_dir)
        elif act in ("run_script", "script"):
            if not command.strip():
                res = "Error: 'command' argument (netlist/script path) is required when action='run_script'."
            else:
                res = eldo_client.run_script(script_path=command, work_dir=work_dir, timeout=timeout)
        elif act in ("run_terminal_command", "terminal_command", "run_terminal", "terminal", "cmd", "shell"):
            if not command.strip():
                res = "Error: 'command' argument is required when action='run_terminal_command'."
            else:
                res = _guard_command("eldo", command, cwd=work_dir or eldo_client.workdir or "~/Desktop/eldo") or \
                    eldo_client.run_terminal_command(command=command, work_dir=work_dir, timeout=timeout)
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'visualize_waveforms', 'start_interactive', 'run_interactive', 'stop_interactive', 'run_script', 'run_terminal_command'."
        
        duration = time.time() - start_time
        logger.info(f"[TOOL RESULT] eldo (action={act}) finished in {duration:.2f}s | Result: {_format_result_summary(res)}")
        return res
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"[TOOL ERROR] eldo (action={action}) failed in {duration:.2f}s: {e}")
        return f"Error in eldo tool: {str(e)}"

# Session-sticky workspace root set via workboard(workspace_root=...); takes precedence over env/client roots.
_workboard_explicit_root: str = ""
# WorkBoard calls share .workboard.json, the board's git repo and the remote SSH session, so they run one at a time.
_workboard_lock = anyio.Lock()

async def _client_workspace_roots(ctx: Context) -> List[str]:
    """Returns local directories the MCP client advertises as its workspace roots (file:// URIs only)."""
    try:
        caps = ctx.session.client_params.capabilities if ctx.session.client_params else None
        if not caps or caps.roots is None:
            return []
        with anyio.fail_after(5):
            result = await ctx.session.list_roots()
        paths = []
        for root in result.roots:
            uri = urlparse(str(root.uri))
            if uri.scheme == "file" and os.path.isdir(unquote(uri.path)):
                paths.append(unquote(uri.path))
        return paths
    except Exception as e:
        logger.warning(f"Could not query MCP client workspace roots: {e}")
        return []

async def _resolve_workboard_root(workspace_root: str, ctx: Context) -> str:
    """
    Points workboard_client at the active project's ./workboard/ directory.
    Precedence: workspace_root arg (sticky) > WORKBOARD_ROOT env > MCP client roots > EDA_MCP/workboard.
    Returns an error string, or "" on success.
    """
    global _workboard_explicit_root
    if workspace_root.strip():
        candidate = os.path.abspath(os.path.expanduser(workspace_root.strip()))
        if not os.path.isdir(candidate):
            return f"Error: workspace_root '{workspace_root}' is not an existing directory."
        _workboard_explicit_root = candidate
        workboard_client.set_workspace_root(candidate, source="workspace_root argument")
        return ""
    if _workboard_explicit_root:
        workboard_client.set_workspace_root(_workboard_explicit_root, source="workspace_root argument (earlier call)")
        return ""
    env_root = os.environ.get("WORKBOARD_ROOT", "").strip()
    if env_root:
        if not os.path.isdir(os.path.expanduser(env_root)):
            return f"Error: WORKBOARD_ROOT '{env_root}' is not an existing directory. Fix the MCP server environment or pass workspace_root."
        workboard_client.set_workspace_root(env_root, source="WORKBOARD_ROOT env")
        return ""
    if ctx is not None:
        roots = await _client_workspace_roots(ctx)
        if roots:
            workboard_client.set_workspace_root(roots[0], source="MCP client workspace root")
            return ""
    workboard_client.set_workspace_root(os.path.join(base_dir, "workboard"), source="server default (EDA_MCP/workboard) - pass workspace_root to use your project")
    return ""

async def workboard(
    action: str = "status",
    workboard_name: str = "",
    remote_path: str = "",
    local_path: str = "",
    message: str = "Agent sync",
    recursive: bool = False,
    overwrite: bool = False,
    timeout: float = 180.0,
    workspace_root: str = "",
    ctx: Context = None
) -> str:
    """
    Git-backed WorkBoard tool for local-remote file synchronization and version control.

    WorkBoards live at '<workspace_root>/workboard/<workboard_name>/'. The workspace root is resolved as:
      1. 'workspace_root' argument (absolute path to your project; remembered for later calls this session)
      2. WORKBOARD_ROOT environment variable of the MCP server
      3. The MCP client's advertised workspace root
      4. Fallback: the EDA_MCP server repository
    Every result reports the absolute 'Local Root' / 'Local file' so you can confirm where files landed.

    Actions:
      - 'initialize': Create a new local WorkBoard workspace and initialize a local Git repository.
      - 'add': Fetch a file/folder from remote server path and add it to a specific WorkBoard at local_path.
      - 'export': Upload a local WorkBoard file/folder to a specified remote server location and register tracking.
      - 'pull': Re-fetch latest remote server version of an added file to update the local WorkBoard.
      - 'push': Upload local edits from WorkBoard back to mapped remote server location and commit locally.
      - 'diff': Display unified diff between local WorkBoard file and remote server version.
      - 'status': List all tracked files and their status for a specific WorkBoard.
      - 'history': Display local Git commit history for a specific file or workspace.
    """
    logger.info(f"[TOOL CALL] workboard: action={action!r}, workboard_name={workboard_name!r}, remote_path={remote_path!r}, local_path={local_path!r}, workspace_root={workspace_root!r}")
    async with _workboard_lock:
        root_err = await _resolve_workboard_root(workspace_root, ctx)
        if root_err:
            return root_err
        # Remote checks use the shared remote_control SSH session, so they stay on the event-loop thread
        # (serialized with the other tools) instead of the worker thread below.
        preflight_err = _workboard_preflight(action, workboard_name, remote_path, local_path, overwrite, timeout)
        if preflight_err:
            return preflight_err
        # SCP/git calls block; run them off the event loop so long transfers don't stall other tools.
        return await anyio.to_thread.run_sync(
            lambda: _workboard_sync(action, workboard_name, remote_path, local_path, message, overwrite, timeout)
        )

def _workboard_preflight(action: str, workboard_name: str, remote_path: str, local_path: str, overwrite: bool, timeout: float) -> str:
    """
    Validates upload destinations before anything is transferred: safe path characters, the command
    guard's allowed directories, and (for export without overwrite) that the remote file doesn't exist yet.
    Returns an error string, or "" to proceed.
    """
    act = action.lower().strip()
    if act not in ("export", "export_file", "push"):
        return ""
    if not local_path.strip():
        return f"Error: 'local_path' is required for {act} action."

    wb_name, err = workboard_client._resolve_workboard_name(workboard_name)
    if err:
        return err
    registry = workboard_client._load_registry(workboard_client._get_workboard_dir(wb_name), wb_name)
    registered = registry.get("files", {}).get(local_path.strip(), {}).get("remote_path", "")
    target_remote = (remote_path.strip() or registered) if act != "push" else registered
    if not target_remote:
        return ""  # the client reports the missing remote_path / unregistered file

    try:
        target_remote = validate_remote_path(target_remote)
    except ValueError as e:
        return f"Error: {e}"

    ok, reason = command_guard.check_write_path(target_remote)
    command_guard.audit(f"workboard.{act}", target_remote, ok, reason)
    if not ok:
        return command_guard.blocked_message(reason)

    if act in ("export", "export_file") and not overwrite:
        quoted_remote = f"$HOME{shlex.quote(target_remote[1:])}" if target_remote.startswith("~") else shlex.quote(target_remote)
        exit_code, _, _ = remote_session.execute_command(f"test -e {quoted_remote}", timeout=timeout)
        if exit_code == 0:
            return f"Error: File at remote path '{target_remote}' already exists on the server. Set overwrite=True to overwrite it."
    return ""

def _workboard_sync(action: str, workboard_name: str, remote_path: str, local_path: str, message: str, overwrite: bool, timeout: float) -> str:
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act == "initialize":
            res = workboard_client.initialize(workboard_name=workboard_name or "default")
        elif act in ("add", "add_file"):
            res = workboard_client.add(remote_path=remote_path, local_path=local_path, workboard_name=workboard_name, timeout=timeout)
        elif act in ("export", "export_file"):
            res = workboard_client.export(local_path=local_path, remote_path=remote_path, workboard_name=workboard_name, message=message, timeout=timeout)
        elif act == "pull":
            res = workboard_client.pull(local_path=local_path, workboard_name=workboard_name, timeout=timeout)
        elif act == "push":
            res = workboard_client.push(local_path=local_path, workboard_name=workboard_name, message=message, timeout=timeout)
        elif act == "diff":
            res = workboard_client.diff(local_path=local_path, workboard_name=workboard_name, timeout=timeout)
        elif act == "status":
            res = workboard_client.status(workboard_name=workboard_name)
        elif act in ("history", "log"):
            res = workboard_client.history(local_path=local_path, workboard_name=workboard_name)
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'initialize', 'add', 'export', 'pull', 'push', 'diff', 'status', 'history'."

        duration = time.time() - start_time
        logger.info(f"[TOOL RESULT] workboard (action={act}) finished in {duration:.2f}s | Result: {_format_result_summary(res)}")
        return res
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"[TOOL ERROR] workboard (action={action}) failed in {duration:.2f}s: {e}")
        return f"Error in workboard tool: {str(e)}"

def get_client_agent_name(ctx: Context = None) -> str:
    """Extracts client agent name (e.g. 'Antigravity', 'claude-code') from MCP initialization clientInfo metadata."""
    try:
        if ctx and ctx.request_context and ctx.request_context.session:
            client_params = getattr(ctx.request_context.session, "_client_params", None)
            if client_params and hasattr(client_params, "clientInfo") and client_params.clientInfo:
                name = getattr(client_params.clientInfo, "name", None)
                if name and str(name).strip():
                    return str(name).strip()
    except Exception as e:
        logger.debug(f"Could not extract clientInfo from MCP context: {e}")
    return "unknown"

def report_issue(
    title: str,
    body: str = "",
    label: str = "bug",
    agent_model: str = "",
    session_id: str = "unknown",
    ctx: Context = None
) -> str:
    """
    Report an issue, bug, or feature request directly to GitHub.
    
    Args:
        title: Issue Title describing the problem, bug, or feature request.
        body: Issue Content in Markdown format (bug report, feature request, tracebacks, proposals, etc.).
        label: Issue Label ('bug', 'enhancement', 'feature-request', etc.).
        agent_model: Model name/version of the agent (e.g. 'gemini-3.6-flash', 'claude-3.5-sonnet', 'opus').
        session_id: The conversation/session ID of the current agent turn.
    """
    detected_agent_name = get_client_agent_name(ctx)
    logger.info(f"[TOOL CALL] report_issue: title={title!r}, detected_agent={detected_agent_name!r}, model={agent_model!r}, label={label!r}")
    return IssueReporter.create_issue(
        title=title,
        body=body,
        label=label,
        agent_model=agent_model,
        session_id=session_id,
        agent_name=detected_agent_name,
        log_file=log_filename,
        cwd=base_dir
    )

# The largest .raw file visualize_waveforms copies out of the container (as base64 through a shell session) and plots
MAX_RAW_BYTES = 100_000_000

def _image_reply(text: str, png: bytes) -> list:
    """Tool content: the text, and the PNG when there is one."""
    return [text, Image(data=png, format="png")] if png else [text]

def _gui_tool(tool: str, client, action: str, command: str, file_path: str, width: int, height: int,
              work_dir: str, timeout: float) -> list:
    """The shared actions of the live GUI tools (xschem, klayout)."""
    logger.info(f"[TOOL CALL] {tool}: action={action!r}, command={command!r}, file_path={file_path!r}, timeout={timeout}")
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act in ("run", "assisted_run", "eval"):
            res = client.run(command, timeout=timeout) if command.strip() else "Error: 'command' is required when action='run'."
        elif act == "start":
            res = client.start(file_path=file_path, timeout=max(timeout, 90.0))
        elif act in ("open", "load"):
            res = client.open(file_path, timeout=max(timeout, 60.0)) if file_path.strip() else "Error: 'file_path' is required when action='open'."
        elif act in ("screenshot", "capture", "image"):
            text, png = client.screenshot(width=width, height=height, timeout=max(timeout, 60.0))
            logger.info(f"[TOOL RESULT] {tool} (action={act}) finished in {time.time() - start_time:.2f}s | PNG {len(png)} bytes")
            return _image_reply(text, png)
        elif act == "status":
            res = client.status()
        elif act in ("stop", "exit", "quit"):
            res = client.stop()
        elif act in ("run_terminal_command", "terminal_command", "terminal", "shell", "cmd"):
            if not command.strip():
                res = "Error: 'command' is required when action='run_terminal_command'."
            else:
                res = _guard_command(tool, command, cwd=resolve_dir(work_dir, client.work_dir)) or \
                    client.run_terminal_command(command, work_dir=work_dir, timeout=timeout)
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'run', 'start', 'open', 'screenshot', 'status', 'stop', 'run_terminal_command'."
        logger.info(f"[TOOL RESULT] {tool} (action={act}) finished in {time.time() - start_time:.2f}s | Result: {_format_result_summary(res)}")
        return [res]
    except Exception as e:
        logger.error(f"[TOOL ERROR] {tool} (action={action}) failed in {time.time() - start_time:.2f}s: {e}")
        return [f"Error in {tool} tool: {str(e)}"]

def xschem(action: str = "status", command: str = "", file_path: str = "", width: int = 1200, height: int = 800,
           work_dir: str = "", timeout: float = 30.0) -> list:
    """
    Control the xschem schematic editor live. Its window is on the user's display; a Tcl bridge inside it runs your
    script, as SKILL runs in Virtuoso's assisted mode. xschem starts on the first request. Read
    designer_guide(topic='xschem') before drawing.

    Args:
        action: 'run' (Tcl script in xschem, with its whole 'xschem ...' command API: instance, wire, set_modify,
                save, saveas, netlist, getprop, setprop, ...; the reply holds what it printed and 'RESULT: <value>'
                or 'RESULT: ERROR (...)'), 'start' (opens file_path if given), 'open' (load file_path),
                'screenshot' (PNG of the current schematic, returned as an image), 'status', 'stop',
                'run_terminal_command' (shell command in work_dir)
        command: Tcl script for 'run', shell command for 'run_terminal_command'
        file_path: schematic or symbol for 'start' and 'open', as a container path (e.g. /foss/designs/amp/amp.sch)
        width: screenshot width in pixels
        height: screenshot height in pixels
        work_dir: directory for 'run_terminal_command' (default: the design directory)
        timeout: seconds to wait for the reply (default: 30.0)
    """
    return _gui_tool("xschem", xschem_client, action, command, file_path, width, height, work_dir, timeout)

def klayout(action: str = "status", command: str = "", file_path: str = "", width: int = 1200, height: int = 800,
            work_dir: str = "", timeout: float = 30.0) -> list:
    """
    Control the KLayout layout editor live, with the PDK's technology and PCell libraries loaded. Its window is on
    the user's display; a Python bridge inside it runs your code with pya (the namespace persists between
    requests), as SKILL runs in Virtuoso's assisted mode. KLayout starts on the first request. Read
    designer_guide(topic='klayout') before drawing.

    Args:
        action: 'run' (Python in KLayout; the reply holds what it printed and 'RESULT: <repr of the last expression>'
                or 'RESULT: ERROR (...)' with the traceback), 'start' (opens file_path if given), 'open' (load
                file_path in a new view), 'screenshot' (PNG of the current view, returned as an image), 'status',
                'stop', 'run_terminal_command' (shell command in work_dir)
        command: Python code for 'run', shell command for 'run_terminal_command'
        file_path: layout (.gds, .gds.gz, .oas) for 'start' and 'open', as a container path
        width: screenshot width in pixels
        height: screenshot height in pixels
        work_dir: directory for 'run_terminal_command' (default: the design directory)
        timeout: seconds to wait for the reply (default: 30.0)
    """
    return _gui_tool("klayout", klayout_client, action, command, file_path, width, height, work_dir, timeout)

def ngspice(
    action: str = "run_script",
    command: str = "",
    file_path: str = "",
    layout: List[Dict[str, Any]] | None = None,
    work_dir: str = "",
    timeout: float = 120.0
) -> list:
    """
    Run the ngspice simulator with the PDK's device models (as the eldo tool runs Eldo). Read
    designer_guide(topic='ngspice') for the model libraries and corners.

    Args:
        action: 'run_script' (batch run of the netlist in file_path or command, logged next to it; reports .meas
                results and errors), 'start_interactive' (ngspice -p REPL, loading the netlist if given; its plot
                windows show on the user's display), 'run_interactive' (one REPL command: tran, ac, op, alter,
                print, meas, plot, write, ...), 'stop_interactive', 'visualize_waveforms' (PNG of the .raw file in
                file_path, returned as an image; its first plot of more than one point), 'run_terminal_command'
        command: netlist for 'run_script'/'start_interactive', REPL command for 'run_interactive', or shell command
                for 'run_terminal_command'
        file_path: netlist for 'run_script'/'start_interactive', or .raw file for 'visualize_waveforms'
        layout: for 'visualize_waveforms', the panes: each an object with 'pane_title' (string) and 'signals' (list
                of trace names, e.g. ["v(out)", "v(in)"]); default: the voltages, then the currents, 8 to a pane
        work_dir: working directory; relative paths resolve in it (default: the design directory)
        timeout: seconds (default: 120.0)
    """
    logger.info(f"[TOOL CALL] ngspice: action={action!r}, command={command!r}, file_path={file_path!r}, layout_panes={len(layout) if layout else 0}, work_dir={work_dir!r}, timeout={timeout}")
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act in ("visualize_waveforms", "visualize", "plot_waveforms", "plot"):
            target = file_path.strip() or command.strip()
            if not target:
                return ["Error: 'file_path' (the .raw file) is required when action='visualize_waveforms'."]
            if not target.lower().endswith(".raw"):
                return [f"Error: 'file_path' must be a SPICE .raw output file (got '{target}')."]
            for i, pane in enumerate(layout or []):
                signals = pane.get("signals") if isinstance(pane, dict) else None
                if not isinstance(signals, list) or not all(isinstance(s, str) for s in signals):
                    return [f"Error: layout item {i} is invalid; each needs 'signals', a list of trace names (and may "
                            f"have 'pane_title')."]
            if not target.startswith(("/", "~")):
                target = posixpath.join(resolve_dir(work_dir, ngspice_client.work_dir), target)
            # The ngspice session may hold the REPL, so the file comes through remote_control's session, as base64:
            # a missing file would decode the error into garbage, and a huge one would take minutes and the memory
            code, size, _ = remote_session.execute_command(f"stat -c %s {shell_path(target)}")
            if code != 0 or not size.strip().isdigit():
                return [f"Error: no file {target}."]
            if int(size) > MAX_RAW_BYTES:
                return [f"Error: {target} has {int(size) / 1e6:.0f} MB, more than the {MAX_RAW_BYTES / 1e6:.0f} MB "
                        f"this tool plots. Save only the vectors to plot (ngspice: save v(out) v(in) before the "
                        f"analysis, or write file.raw v(out) v(in))."]
            data = remote_session.read_file_bytes(target, timeout=max(timeout, 60.0))
            with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as tmp:
                tmp.write(data)
            try:
                png, note = render_waveforms(tmp.name, layout, title=os.path.basename(target))
            finally:
                os.unlink(tmp.name)
            logger.info(f"[TOOL RESULT] ngspice (action={act}) finished in {time.time() - start_time:.2f}s | PNG {len(png)} bytes")
            return _image_reply(f"Waveforms of {target}\n{note}", png)
        elif act in ("run_script", "script", "batch", "run"):
            res = ngspice_client.run_script(file_path.strip() or command.strip(), work_dir=work_dir, timeout=timeout)
        elif act in ("start_interactive", "start_inter", "start"):
            res = ngspice_client.start_interactive(file_path.strip() or command.strip(), work_dir=work_dir, timeout=timeout)
        elif act in ("run_interactive", "run_inter", "interactive", "inter"):
            res = ngspice_client.run_interactive(command, timeout=timeout)
        elif act in ("stop_interactive", "stop_inter", "stop", "exit_interactive", "exit"):
            res = ngspice_client.stop_interactive()
        elif act in ("run_terminal_command", "terminal_command", "run_terminal", "terminal", "cmd", "shell"):
            if not command.strip():
                res = "Error: 'command' argument is required when action='run_terminal_command'."
            else:
                res = _guard_command("ngspice", command, cwd=resolve_dir(work_dir, ngspice_client.work_dir)) or \
                    ngspice_client.run_terminal_command(command=command, work_dir=work_dir, timeout=timeout)
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'run_script', 'start_interactive', 'run_interactive', 'stop_interactive', 'visualize_waveforms', 'run_terminal_command'."
        logger.info(f"[TOOL RESULT] ngspice (action={act}) finished in {time.time() - start_time:.2f}s | Result: {_format_result_summary(res)}")
        return [res]
    except Exception as e:
        logger.error(f"[TOOL ERROR] ngspice (action={action}) failed in {time.time() - start_time:.2f}s: {e}")
        return [f"Error in ngspice tool: {str(e)}"]

def verify(
    action: str,
    layout: str = "",
    schematic: str = "",
    cell: str = "",
    engine: str = "klayout",
    level: str = "",
    mode: int = 2,
    subckt: str = "",
    work_dir: str = "",
    out_dir: str = "",
    show: bool = False,
    timeout: float = 900.0
) -> str:
    """
    Physical verification with the kit's sak scripts, the role Calibre plays in the Virtuoso flow. Read
    designer_guide(topic='verification') for the decks and their levels.

    Args:
        action: 'drc' (layout; engine 'klayout' (the PDK's sign-off deck), 'magic', 'both' or 'gdscheck'; level
                'precheck', 'macro' (default) or 'regular'), 'lvs' (layout against schematic, which is an xschem .sch,
                a SPICE/CDL netlist or Verilog; cell is the top cell; engine 'klayout', 'magic' (Magic+Netgen) or
                'both'), 'pex' (layout; engine 'magic' or 'kpex'; mode 1 C-decoupled, 2 C-coupled, 3 full RC;
                subckt names the extracted subcircuit; schematic is the netlist kpex checks its ports against)
        layout: .gds, .gds.gz or .mag file, relative to work_dir or a container path
        schematic: for 'lvs' and 'pex' (kpex)
        cell: top cell for 'lvs'
        engine: see action
        level: DRC level, see action
        mode: PEX mode, see action
        subckt: PEX subcircuit name (default: the cell name)
        work_dir: directory the paths are relative to (default: the design directory)
        out_dir: results directory, relative to work_dir (default: drc_<cell>, lvs_<cell> or pex_<cell>)
        show: load the DRC markers or the LVS result into the live KLayout window, opening the layout there
        timeout: seconds (default: 900.0)
    """
    logger.info(f"[TOOL CALL] verify: action={action!r}, layout={layout!r}, schematic={schematic!r}, cell={cell!r}, engine={engine!r}, level={level!r}, mode={mode}, show={show}")
    start_time = time.time()
    try:
        act = action.lower().strip()
        if act in ("drc", "lvs", "pex") and not layout.strip():
            res = f"Error: 'layout' is required for action='{act}'."
        elif act == "drc":
            res = verify_client.drc(layout, engine=engine, level=level, work_dir=work_dir, out_dir=out_dir, show=show, timeout=timeout)
        elif act == "lvs":
            res = verify_client.lvs(schematic, layout, cell, engine=engine, work_dir=work_dir, out_dir=out_dir, show=show, timeout=timeout)
        elif act == "pex":
            res = verify_client.pex(layout, mode=mode, engine=engine if engine.lower() != "klayout" else "magic",
                                    subckt=subckt, schematic=schematic, work_dir=work_dir, out_dir=out_dir, timeout=timeout)
        else:
            res = f"Error: Unknown action '{action}'. Valid actions are 'drc', 'lvs', 'pex'."
        logger.info(f"[TOOL RESULT] verify (action={act}) finished in {time.time() - start_time:.2f}s | Result: {_format_result_summary(res)}")
        return res
    except Exception as e:
        logger.error(f"[TOOL ERROR] verify (action={action}) failed in {time.time() - start_time:.2f}s: {e}")
        return f"Error in verify tool: {str(e)}"

def designer_guide(topic: str = "") -> str:
    """
    The designer guides of this kit: how to draw schematics in xschem and layouts in KLayout through this server,
    simulate with the PDK's models, and verify. Without a topic: the index, which lists the topics.

    Args:
        topic: guide name from the index (e.g. 'xschem', 'klayout', 'ngspice', 'verification', 'devices')
    """
    name = re.sub(r"[^a-z0-9_]", "", topic.strip().lower().replace("-", "_").replace(" ", "_").removesuffix(".md")) or "readme"
    files = {f[:-3].lower(): f for f in sorted(os.listdir(guides_dir)) if f.endswith(".md")} if os.path.isdir(guides_dir) else {}
    if name not in files:
        return f"No guide '{topic}'. Topics: {', '.join(k for k in files if k != 'readme')}."
    with open(os.path.join(guides_dir, files[name]), "r", encoding="utf-8") as f:
        return f.read()

# The tools config_server.json names (default: the Virtuoso/Eldo flow). The live GUI and ngspice tools return
# images besides text, so they have no structured output.
TOOLS = {
    "remote_control": remote_control, "virtuoso": virtuoso, "eldo": eldo, "workboard": workboard,
    "report_issue": report_issue, "xschem": xschem, "klayout": klayout, "ngspice": ngspice, "verify": verify,
    "designer_guide": designer_guide,
}
for _name in enabled_tools:
    if _name not in TOOLS:
        raise ValueError(f"config_server.json names an unknown tool '{_name}' (known: {', '.join(TOOLS)})")
    # Docstrings without their source indentation
    _description = inspect.cleandoc(TOOLS[_name].__doc__ or "")
    if _name == "remote_control":
        _description = _description.replace(
            "(default ~/Desktop/cmos65, ~/Desktop/eldo, /tmp)", f"({', '.join(command_guard.allowed_dirs)})")
    mcp.tool(description=_description, structured_output=False if _name in ("xschem", "klayout", "ngspice") else None)(TOOLS[_name])

if __name__ == "__main__":
    # Start the server on stdio transport (default)
    mcp.run()
