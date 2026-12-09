import codecs
import posixpath
import re
import time
import os
import json
import logging
import shlex
import subprocess
import base64
import select
import tempfile
from typing import Tuple, List, Optional

logger = logging.getLogger("eda_mcp.ssh_client")


def shell_path(path: str) -> str:
    """A remote path as one shell word, a leading ~ still expanded."""
    if path == "~" or path.startswith("~/"):
        return '"$HOME"' + shlex.quote(path[1:]) if len(path) > 1 else '"$HOME"'
    return shlex.quote(path)


def resolve_dir(work_dir: str, default: str) -> str:
    """The directory a tool works in: default when work_dir is empty, work_dir when absolute (or under ~), else
    work_dir under default. Never relative: a session keeps its last cd, and a relative directory taken from there
    would move one level deeper on every call."""
    target = (work_dir or "").strip()
    if not target:
        return default
    if target.startswith(("/", "~")):
        return target
    return posixpath.normpath(posixpath.join(default, target))

class RemoteSession:
    def __init__(self, config_path="config/config.json"):
        self.config_path = config_path
        self.process = None
        self.load_config()
        
    def load_config(self):
        target_path = self.config_path
        if not os.path.exists(target_path):
            dir_name = os.path.dirname(os.path.abspath(target_path))
            fallback_candidates = [
                os.path.join(dir_name, "config", "config.json"),
                os.path.join(dir_name, "config.json"),
                os.path.join(os.path.dirname(dir_name), "config", "config.json"),
                os.path.join(os.path.dirname(dir_name), "config.json"),
            ]
            found = False
            for fb in fallback_candidates:
                if os.path.exists(fb):
                    logger.warning(f"Config file '{target_path}' not found. Falling back to '{fb}'.")
                    target_path = fb
                    found = True
                    break
            if not found:
                raise FileNotFoundError(f"Configuration file not found: {self.config_path}")
            
        with open(target_path, "r") as f:
            self.config = json.load(f)
            
        self.ssh_host = self.config.get("ssh_host", "eda-uni")
        self.env_setup_cmd = self.config.get("env_setup_cmd", "source /cadence/cshrc")
        # The persistent shell: csh on the EDA server over ssh by default, or any command that starts a shell
        # reading commands from stdin ("shell_command", where {base_dir} stands for the repository root), such
        # as bash in a local IIC-OSIC-TOOLS container. "shell" names its dialect, for the exit status variable.
        self.shell = self.config.get("shell", "csh")
        self.posix_shell = os.path.basename(self.shell) in ("bash", "sh", "dash", "ksh", "zsh")
        self.status_var = "$?" if self.posix_shell else "$status"
        # Seconds the shell may take to start: the iic_osic profile's may first have to make its container
        self.init_timeout = float(self.config.get("init_timeout", 30))
        base_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
        self.shell_command = [str(arg).replace("{base_dir}", base_dir) for arg in self.config.get("shell_command") or []] \
            or ['ssh', '-o', 'BatchMode=yes', self.ssh_host, 'csh']

    def connect(self):
        if self.process is not None and self.process.poll() is None:
            return
            
        logger.info(f"Establishing persistent shell session: {' '.join(self.shell_command)}")
        try:
            # Start the shell, by default csh on the remote host over ssh.
            # We merge stderr into stdout (stderr=subprocess.STDOUT) to easily interleave them,
            # which mimics a real terminal and prevents pipe buffer deadlocks.
            self.process = subprocess.Popen(
                self.shell_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0  # Unbuffered raw binary streams
            )
            
            # Sourcing the CAD environment script on startup
            init_sentinel = "__CSH_INIT_DONE__"
            init_cmd = f"{self.env_setup_cmd}\necho '{init_sentinel}:'{self.status_var}\n"
            try:
                os.write(self.process.stdin.fileno(), init_cmd.encode('utf-8'))
            except OSError as e:
                # The shell ended at once: what it printed says why
                try:
                    early = (self.process.communicate(timeout=5)[0] or b"").decode("utf-8", "replace")
                except Exception:
                    early = ""
                raise RuntimeError(f"The shell ended at start ({e}). Output: {early[-800:].strip()}")
            # The whole sentinel line: a rest of it left in the pipe would open the first command's output
            init_done = re.compile(re.escape(init_sentinel) + r":\S*[ \t]*\r?\n")
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            
            # Read stdout until the initialization is complete with timeout
            start_time = time.time()
            init_timeout = self.init_timeout
            init_buf = ""
            while True:
                elapsed = time.time() - start_time
                if elapsed > init_timeout:
                    raise TimeoutError(f"SSH initialization timed out after {init_timeout}s. Output: {init_buf[-800:].strip()}")
                
                r, _, _ = select.select([self.process.stdout], [], [], 1.0)
                if not r:
                    if self.process.poll() is not None:
                        raise RuntimeError(f"SSH process terminated during initialization. Output: {init_buf[-800:].strip()}")
                    continue

                raw = os.read(self.process.stdout.fileno(), 65536)
                if not raw:
                    raise RuntimeError(f"SSH connection lost during shell initialization. Output: {init_buf[-800:].strip()}")
                init_buf += decoder.decode(raw)
                if init_done.search(init_buf):
                    break
                    
            logger.info("Persistent SSH shell session established and sourced successfully.")
        except Exception as e:
            self.close()
            logger.error(f"Failed to connect and initialize persistent shell: {e}")
            raise e

    def close(self):
        if self.process:
            logger.info("Closing persistent SSH session...")
            try:
                # Send exit to csh
                os.write(self.process.stdin.fileno(), b"exit\n")
                self.process.terminate()
                self.process.wait(timeout=2)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass
            self.process = None
        logger.info("SSH connection closed.")

    def execute_command(self, cmd: str, timeout: float = 60.0) -> tuple[int, str, str]:
        """
        Executes a command on the remote host in the persistent shell session.
        Keeps directory state (cd) and environment variables across calls.
        Returns: (exit_status, stdout_string, stderr_string)
        """
        self.connect()
        sentinel = f"__CMD_FINISHED_{os.urandom(4).hex()}__"
        
        # The shell executes command and prints the sentinel with exit status. The sentinel goes on a line of its
        # own: appended to the command's last line it would be part of a heredoc's end marker, a comment or 'cmd &'.
        # A POSIX shell runs the command with its input from /dev/null: a command that reads input (cat, read)
        # would otherwise eat the sentinel's echo, and the commands sent after it
        if self.posix_shell:
            full_cmd = f"{{\n{cmd if cmd.strip() else ':'}\n}} < /dev/null\necho '{sentinel}:'$?\n"
        else:
            full_cmd = f"{cmd}\necho '{sentinel}:'{self.status_var}\n"
        
        try:
            os.write(self.process.stdin.fileno(), full_cmd.encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write command to SSH session: {e}")
        
        output_lines, status_str = self._read_until_sentinel(sentinel, timeout=timeout)
        try:
            exit_code = int(status_str)
        except ValueError:
            exit_code = 0
            
        stdout_str = "".join(output_lines)
        return exit_code, stdout_str, ""

    def execute_interactive_stream(self, cmd: str, prompt_regex: str = r"(%|>|\$|eldo>)\s*$", timeout: float = 10.0,
                                   match_anywhere: bool = False) -> tuple[int, str, str]:
        """
        Sends a command to the persistent interactive SSH session and streams stdout in real-time,
        detecting prompt readiness (matching prompt_regex) instantly even without trailing newlines.
        match_anywhere: match prompt_regex against all output received so far instead of its last line
        (for a tool whose messages can arrive after its prompt).
        Returns: (exit_status, stdout_string, stderr_string)
        """
        self.connect()
        logger.debug(f"Sending interactive stream command: {cmd}")
        
        try:
            os.write(self.process.stdin.fileno(), (cmd + "\n").encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write interactive command to SSH session: {e}")
        
        output_buffer = ""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        prompt = re.compile(prompt_regex)
        start_time = time.time()
        
        while True:
            elapsed = time.time() - start_time
            remaining = timeout - elapsed
            if remaining <= 0:
                logger.warning(f"Interactive stream timed out after {timeout}s waiting for prompt matching '{prompt_regex}'")
                break

            r, _, _ = select.select([self.process.stdout], [], [], min(remaining, 0.5))
            if not r:
                if self.process.poll() is not None:
                    self.close()
                    raise RuntimeError("SSH process terminated unexpectedly during interactive stream.")
                continue

            raw = os.read(self.process.stdout.fileno(), 65536)
            if not raw:
                self.close()
                break
            previous = len(output_buffer)
            output_buffer += decoder.decode(raw)

            # Test trailing line (or, with match_anywhere, the output from shortly before the new text) against
            # prompt regex. Both look back at most 4 KB, longer than a prompt, so that a large output is not scanned
            # again and again; search(pos) keeps ^ for the real starts of lines
            if match_anywhere:
                if prompt.search(output_buffer, max(0, previous - 4096)):
                    break
                continue
            lines = output_buffer[-4096:].splitlines()
            last_line = lines[-1] if lines else output_buffer[-4096:]
            if prompt.search(last_line):
                break
                
        return 0, output_buffer, ""

    def read_available(self, wait: float = 0.0) -> str:
        """Output nobody has read yet, such as what a command printed after an earlier read gave up, read for at most
        wait seconds. Sends nothing, and never starts a shell."""
        if self.process is None or self.process.poll() is not None:
            return ""
        fd = self.process.stdout.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        parts, size = [], 0
        deadline = time.time() + wait
        # Past the deadline, what is already in the pipe is still read (select waits 0 then), up to 16 MB
        while size < 1 << 24:
            ready, _, _ = select.select([fd], [], [], max(0.0, deadline - time.time()))
            raw = os.read(fd, 65536) if ready else b""
            if not raw:
                break
            size += len(raw)
            parts.append(decoder.decode(raw))
        parts.append(decoder.decode(b"", final=True))
        return "".join(parts)

    def read_file(self, remote_path: str, timeout: float = 60.0) -> str:
        """
        Reads a file from the remote server over the persistent SSH session 
        with non-blocking timeout handling via _read_until_sentinel().
        """
        self.connect()
        logger.debug(f"Reading remote file: {remote_path}")
        
        target_path = remote_path.strip()
        quoted_path = f"$HOME{shlex.quote(target_path[1:])}" if target_path.startswith("~") else shlex.quote(target_path)
        sentinel = f"__READ_FINISHED_{os.urandom(4).hex()}__"
        
        # Single-line csh command to prevent parser stalls
        cmd = f"test -d {quoted_path} && echo '{sentinel}:is_dir' || (base64 {quoted_path}; echo '{sentinel}:'{self.status_var})\n"
        
        try:
            os.write(self.process.stdin.fileno(), cmd.encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write read command to SSH session: {e}")
        
        output_lines, result_status = self._read_until_sentinel(sentinel, timeout=timeout)
            
        if result_status == "404":
            raise FileNotFoundError(f"File not found: {remote_path}")
        elif result_status == "is_dir":
            raise IsADirectoryError(f"Path is a directory: {remote_path}")
            
        # If base64 failed (e.g. status was non-zero like 1 or command not found)
        if result_status != "0":
            cat_sentinel = f"__CAT_FINISHED_{os.urandom(4).hex()}__"
            cat_cmd = f"cat {quoted_path}; echo '{cat_sentinel}:'{self.status_var}\n"
            try:
                os.write(self.process.stdin.fileno(), cat_cmd.encode('utf-8'))
            except Exception as e:
                self.close()
                raise RuntimeError(f"Failed to write fallback read command to SSH session: {e}")
            
            cat_lines, cat_status = self._read_until_sentinel(cat_sentinel, timeout=timeout)
            try:
                cat_exit_code = int(cat_status)
            except ValueError:
                cat_exit_code = 0
                
            if cat_exit_code != 0:
                err_msg = "".join(cat_lines).strip()
                if "Permission denied" in err_msg:
                    raise PermissionError(f"Permission denied: {remote_path}")
                raise RuntimeError(f"Failed to read file {remote_path}: {err_msg}")
                
            return "".join(cat_lines)
            
        # Decode base64
        b64_data = "".join(output_lines)
        b64_clean = "".join(c for c in b64_data if c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\n\r")
        try:
            return base64.b64decode(b64_clean.encode('utf-8')).decode('utf-8', errors='replace')
        except Exception as e:
            # Fallback to output lines if base64 decoding fails unexpectedly
            logger.warning(f"Base64 decoding failed for {remote_path}, returning raw lines: {e}")
            return "".join(output_lines)

    def _read_until_sentinel(self, sentinel: str, timeout: float = 30.0) -> Tuple[List[str], str]:
        """
        Reads stdout from persistent SSH session until sentinel token is encountered.
        Returns: (output_lines, result_status_code)
        """
        start_time = time.time()
        buf = ""
        # Only the line echo prints ends the read (sentinel, ':', a status), never the command text quoting it
        done = re.compile(re.escape(sentinel) + r":(-?\d+|is_dir)[ \t]*\r?\n")
        # A character split across two reads decodes whole
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        while True:
            if time.time() - start_time > timeout:
                self.close()
                raise TimeoutError(f"Operation timed out after {timeout} seconds reading SSH stream.")

            rlist, _, _ = select.select([self.process.stdout], [], [], 0.5)
            if not rlist:
                if self.process.poll() is not None:
                    self.close()
                    raise RuntimeError("SSH process terminated unexpectedly.")
                continue

            raw = os.read(self.process.stdout.fileno(), 65536)
            if not raw:
                self.close()
                raise RuntimeError("SSH connection lost while reading stdout stream.")

            # Searched only where the new output can complete the sentinel's line, so that a large output is not
            # scanned again and again
            scan_from = max(0, len(buf) - len(sentinel) - 64)
            buf += decoder.decode(raw)
            found = done.search(buf, scan_from)
            if found:
                # Output that does not end in a newline shares the sentinel's line: keep it
                before, after = buf[:found.start()], buf[found.end():]
                if before and after and not before.endswith("\n"):
                    before += "\n"
                return (before + after).splitlines(keepends=True), found.group(1)

    def write_file(self, remote_path: str, content: str, timeout: float = 30.0) -> str:
        """
        Writes content to a remote file.
        """
        self.connect()
        logger.debug(f"Writing remote file: {remote_path}")
        
        b64_content = base64.b64encode(content.encode('utf-8')).decode('utf-8')
        sentinel = f"__WRITE_FINISHED_{os.urandom(4).hex()}__"
        target_path = remote_path.strip()
        quoted_path = f"$HOME{shlex.quote(target_path[1:])}" if target_path.startswith("~") else shlex.quote(target_path)
        
        cmd = f"echo {shlex.quote(b64_content)} | base64 -d > {quoted_path}; echo '{sentinel}:'{self.status_var}\n"
        try:
            os.write(self.process.stdin.fileno(), cmd.encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write file command to SSH session: {e}")
        
        _, status_str = self._read_until_sentinel(sentinel, timeout=timeout)
        try:
            exit_code = int(status_str)
        except ValueError:
            exit_code = 0
                
        if exit_code != 0:
            raise RuntimeError(f"Failed to write file {remote_path} (exit status: {exit_code})")

        return f"Successfully wrote {len(content)} bytes to remote file '{remote_path}'."

    def read_file_bytes(self, remote_path: str, timeout: float = 30.0) -> bytes:
        """
        Reads remote file raw bytes over persistent SSH session (Base64 fallback).
        """
        self.connect()
        logger.debug(f"Reading remote file bytes via subshell fallback: {remote_path}")
        target_path = remote_path.strip()
        quoted_path = f"$HOME{shlex.quote(target_path[1:])}" if target_path.startswith("~") else shlex.quote(target_path)
        sentinel = f"__READ_FINISHED_{os.urandom(4).hex()}__"
        cmd = f"test -d {quoted_path} && echo '{sentinel}:is_dir' || (base64 {quoted_path}; echo '{sentinel}:'{self.status_var})\n"
        
        try:
            os.write(self.process.stdin.fileno(), cmd.encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write read command to SSH session: {e}")
            
        output_lines, result_status = self._read_until_sentinel(sentinel, timeout=timeout)
        if result_status == "404":
            raise FileNotFoundError(f"File not found: {remote_path}")
        elif result_status == "is_dir":
            raise IsADirectoryError(f"Path is a directory: {remote_path}")
            
        b64_data = "".join(output_lines)
        b64_clean = "".join(c for c in b64_data if c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\n\r")
        return base64.b64decode(b64_clean.encode('ascii'))

    def write_file_bytes(self, remote_path: str, content: bytes, timeout: float = 30.0):
        """
        Writes raw bytes to remote file over persistent SSH session (Base64 fallback).
        """
        self.connect()
        logger.debug(f"Writing remote file bytes via subshell fallback: {remote_path}")
        b64_content = base64.b64encode(content).decode('ascii')
        sentinel = f"__WRITE_FINISHED_{os.urandom(4).hex()}__"
        target_path = remote_path.strip()
        quoted_path = f"$HOME{shlex.quote(target_path[1:])}" if target_path.startswith("~") else shlex.quote(target_path)
        cmd = f"echo {shlex.quote(b64_content)} | base64 -d > {quoted_path}; echo '{sentinel}:'{self.status_var}\n"
        try:
            os.write(self.process.stdin.fileno(), cmd.encode('utf-8'))
        except Exception as e:
            self.close()
            raise RuntimeError(f"Failed to write file command to SSH session: {e}")
            
        _, status_str = self._read_until_sentinel(sentinel, timeout=timeout)
        try:
            exit_code = int(status_str)
        except ValueError:
            exit_code = 0
        if exit_code != 0:
            raise RuntimeError(f"Failed to write file {remote_path} (exit status: {exit_code})")

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

