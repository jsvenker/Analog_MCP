"""The iic_osic profile: the shell transport on bash, the session relay, the ngspice client, the GUI bridge client,
the verify summaries, the guard's options, the profile's tools.

The transport, relay, REPL and bridge tests run local processes: a bash as the profile runs one in its container, a
fake ngspice in place of ngspice, and a stand-in program that runs the KLayout bridge with a stub pya in place of
KLayout.
"""
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from unittest.mock import MagicMock, patch

from src.clients.gui_bridge_client import KlayoutClient, XschemClient, tcl_quote
from src.clients.ngspice_client import NgspiceClient, default_layout, parse_measures, render_waveforms
from src.clients.verify_client import VerifyClient, format_drc, format_lvs
from src.core.command_guard import CommandGuard
from src.core.ssh_client import RemoteSession

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HAVE_BASH = os.name == "posix" and shutil.which("bash") is not None

# What ngspice does in a pipe. -b: a batch run that writes the log named by -o, or ends without one when a file
# 'fail' lies beside the netlist. -p: the REPL, with a prompt, the echo of each command after it, a message that
# arrives after the prompt (its stderr), and buffered input; a netlist that fails to load ends it, 'crash' ends it at
# once (its buffered input lost with it), 'slow' takes 2 s, 'repeat' collects the lines up to 'end', then runs them
# twice, as a control block.
FAKE_NGSPICE = r'''#!/usr/bin/env python3
import os, sys, time
args = sys.argv[1:]
if "-b" in args:
    netlist = args[-1]
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(netlist)), "fail")):
        sys.exit(1)
    with open(args[args.index("-o") + 1], "w") as log:
        log.write("Circuit: fake\nvm = 6.17306e-01\ndoAnalyses: TRAN:  Timestep too small\n")
    sys.exit(0)
if args and args[-1].endswith("broken.cir"):
    print("Error: could not load the circuit")
    sys.exit(1)
n = 0
def prompt():
    global n
    n += 1
    sys.stdout.write(f"ngspice {n} -> ")
    sys.stdout.flush()
def run(command):
    if command.startswith("echo "):
        print(command[5:])
    elif command == "print v(out)":
        print("v(out) = 1.200000e+00")
print("Circuit: fake")
prompt()
print("a message after the prompt", flush=True)
block = None
for line in sys.stdin:
    command = line.strip()
    if block is not None:
        if command != "end":
            block.append(command)
            continue
        for c in block * 2:
            run(c)
        block = None
        prompt()
        continue
    print(command)
    if command == "quit":
        print("ngspice-47 done", flush=True)
        sys.exit(0)
    if command == "crash":
        sys.stdout.flush()
        os._exit(139)
    if command.startswith("repeat"):
        block = []
        continue
    if command == "slow":
        sys.stdout.flush()
        time.sleep(2)
        print("slow done")
    else:
        run(command)
    prompt()
'''

# A stand-in for KLayout: the KLayout bridge with a stub pya, its timer called from a plain loop; MainWindow.exit()
# (the quit script) ends it
FAKE_GUI = r'''
import os, sys, time, types
class Signal:
    def __init__(self):
        self.handlers = []
    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self
class QTimer:
    made = []
    def __init__(self):
        self.timeout = Signal()
        QTimer.made.append(self)
    def start(self, interval):
        pass
class MainWindow:
    @staticmethod
    def instance():
        return MainWindow()
    def set_config(self, name, value):
        pass
    def commit_config(self):
        pass
    def close_all(self):
        pass
    def exit(self):
        os._exit(0)
class QApplication:
    @staticmethod
    def topLevelWidgets():
        return []
    @staticmethod
    def activeModalWidget():
        # A dialog is open while a file 'modal' lies in the bridge directory
        return object() if os.path.exists(os.path.join(os.environ["MCP_BRIDGE_DIR"], "modal")) else None
pya = types.ModuleType("pya")
pya.QTimer, pya.MainWindow, pya.QApplication = QTimer, MainWindow, QApplication
sys.modules["pya"] = pya
bridge = sys.argv[1]
exec(compile(open(bridge).read(), bridge, "exec"), {"__name__": "bridge"})
while True:
    for timer in QTimer.made:
        for handler in timer.timeout.handlers:
            handler()
    time.sleep(0.02)
'''

# A stand-in for xschem: tclsh under that name, with an xschem command for the scripts the client sends, which
# sources the bridge and runs the event loop
TCLSH = shutil.which("tclsh") or shutil.which("tclsh8.6")
FAKE_XSCHEM = r'''
proc xschem {args} {
    switch -- [lindex $args 0] {
        get { return [dict get {schname /foss/designs/x.sch modified 0 instances 2} [lindex $args 1]] }
        selected_set { return {r1 r2} }
        unselect_all { set ::selected {} }
        select { lappend ::selected [lindex $args 2] }
        print { set f [open [lindex $args 2] w]; puts -nonewline $f PNG; close $f }
        exit { exit 0 }
    }
}
source [lindex $argv 0]
vwait forever
'''


def local_session(tmp: str, env_setup: str = "true", **config) -> RemoteSession:
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump({"shell": "bash", "shell_command": ["bash"], "env_setup_cmd": env_setup, "work_dir": tmp, **config}, f)
    return RemoteSession(path)


def running(marker: str) -> bool:
    """A process whose command line holds marker."""
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    if marker.encode() in f.read():
                        return True
            except OSError:
                pass
    return False


@unittest.skipUnless(HAVE_BASH, "needs a local bash")
class TestBashSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.session = local_session(self.tmp)

    def tearDown(self):
        self.session.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exit_status_and_state(self):
        self.assertEqual(self.session.execute_command("echo hi; false")[:2], (1, "hi\n"))
        self.session.execute_command(f"cd {self.tmp} && export X=42")
        self.assertEqual(self.session.execute_command("echo $X $PWD")[1], f"42 {self.tmp}\n")

    def test_output_without_final_newline(self):
        self.assertEqual(self.session.execute_command("printf 'no newline'")[:2], (0, "no newline"))

    def test_heredoc_comment_and_background_job(self):
        out = self.session.execute_command("cat <<EOF\nin a heredoc\nEOF\necho after # a comment", timeout=10)[1]
        self.assertEqual(out, "in a heredoc\nafter\n")
        self.assertEqual(self.session.execute_command("sleep 0 &", timeout=10)[0], 0)

    def test_commands_that_read_input_get_its_end(self):
        # They read /dev/null, not the session's input: there they would eat the end-of-command marker and the
        # commands after it, which then never ran but seemed to
        self.assertEqual(self.session.execute_command("cat; echo after", timeout=10)[:2], (0, "after\n"))
        self.assertEqual(self.session.execute_command("read -r x; echo $?", timeout=10)[1], "1\n")
        self.session.execute_command(f"touch {self.tmp}/ran", timeout=10)
        self.assertTrue(os.path.exists(f"{self.tmp}/ran"))

    def test_utf8_split_between_reads(self):
        # One write of 1 + 2 * 5000 bytes: its 4096-byte pieces end inside a character
        self.assertEqual(self.session.execute_command("printf '%s' \"a$(printf 'ü%.0s' $(seq 5000))\"")[1], "a" + "ü" * 5000)

    def test_file_roundtrip(self):
        path = os.path.join(self.tmp, "f.txt")
        self.session.write_file(path, "line one\nünïcødé two")
        self.assertEqual(self.session.read_file(path), "line one\nünïcødé two")

    def test_match_anywhere(self):
        start = time.time()
        out = self.session.execute_interactive_stream("echo ready; echo later", prompt_regex=r"(?m)^ready$",
                                                      timeout=5, match_anywhere=True)[1]
        self.assertLess(time.time() - start, 4)
        self.assertIn("ready", out)
        # The last line alone does not match: it waits out the timeout
        start = time.time()
        # In one write: from two echo commands, a read may end after "ready", whose line then is the last one
        self.session.execute_interactive_stream("printf 'ready\\nlater\\n'", prompt_regex=r"^ready$", timeout=1)
        self.assertGreaterEqual(time.time() - start, 1)


@unittest.skipUnless(HAVE_BASH and shutil.which("setsid") and shutil.which("pkill"), "needs bash, setsid and pkill")
class TestSessionRelay(unittest.TestCase):
    """server_side/iic_osic/session_relay.sh under a process that, as the docker exec client does, goes away without
    taking the relay along."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with open(os.path.join(ROOT, "server_side", "iic_osic", "session_relay.sh")) as f:
            relay = f.read()
        self.session = local_session(self.tmp, shell_command=["bash", "-c", 'bash -c "$1" <&0 & wait', "client", relay])

    def tearDown(self):
        self.session.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_shell_that_exits_ends_the_session_at_once(self):
        self.assertEqual(self.session.execute_command("echo up")[1], "up\n")
        start = time.time()
        with self.assertRaises(RuntimeError):
            self.session.execute_command("exit 3", timeout=30)
        self.assertLess(time.time() - start, 5)

    def test_closing_ends_what_the_session_runs(self):
        marker = f"relay_probe_{uuid.uuid4().hex}"
        self.session.connect()
        self.session.execute_interactive_stream(f"bash -c {shlex.quote(f'exec -a {marker} sleep 300')}",
                                                prompt_regex="never", timeout=0.5)
        self.assertTrue(running(marker))
        self.session.close()
        deadline = time.time() + 5
        while running(marker) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(running(marker))


@unittest.skipUnless(HAVE_BASH and shutil.which("python3"), "needs a local bash and python3")
class TestNgspice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        fake = os.path.join(bin_dir, "ngspice")
        with open(fake, "w") as f:
            f.write(FAKE_NGSPICE)
        os.chmod(fake, 0o755)
        self.session = local_session(self.tmp, env_setup=f"export PATH={bin_dir}:$PATH")
        self.client = NgspiceClient(self.session)

    def tearDown(self):
        self.session.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self):
        self.assertIn("Started the interactive ngspice session", self.client.start_interactive("tb.cir", work_dir=self.tmp, timeout=10))

    def test_session(self):
        started = self.client.start_interactive("tb.cir", work_dir=self.tmp, timeout=10)
        self.assertIn("Started the interactive ngspice session", started)
        self.assertIn("a message after the prompt", started)
        reply = self.client.run_interactive("print v(out)", timeout=10)
        self.assertIn("v(out) = 1.200000e+00", reply)
        self.assertNotIn("MCP_DONE", reply)
        self.assertIn("stop it first", self.client.run_script("tb.cir"))
        self.assertEqual(self.client.run_interactive("quit"), "Stopped the interactive ngspice session.")
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_failed_start(self):
        reply = self.client.start_interactive("broken.cir", work_dir=self.tmp, timeout=10)
        self.assertTrue(reply.startswith("Error: ngspice is not running"), reply)
        self.assertIn("could not load the circuit", reply)
        self.assertFalse(self.client.interactive_active)
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_a_crash_is_reported_at_once_and_nothing_reaches_the_shell(self):
        self.start()
        start = time.time()
        reply = self.client.run_interactive("crash", timeout=30)
        self.assertLess(time.time() - start, 5)
        self.assertIn("ngspice has exited", reply)
        self.assertFalse(self.client.interactive_active)
        proof = os.path.join(self.tmp, "ran_in_the_shell")
        self.assertTrue(self.client.run_interactive(f"touch {proof}").startswith("Error: no interactive ngspice session"))
        self.assertFalse(os.path.exists(proof))
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_ngspice_that_ended_between_commands(self):
        self.start()
        subprocess.run(["pkill", "-KILL", "-f", f"{self.tmp}/bin/ngspice"], check=True)
        time.sleep(0.5)
        proof = os.path.join(self.tmp, "ran_in_the_shell")
        reply = self.client.run_interactive(f"touch {proof}", timeout=10)
        self.assertTrue(reply.startswith("Error: ngspice has exited"), reply)
        self.assertFalse(os.path.exists(proof))
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_a_new_shell_has_no_ngspice(self):
        self.start()
        self.session.close()
        proof = os.path.join(self.tmp, "ran_in_the_shell")
        self.assertTrue(self.client.run_interactive(f"touch {proof}").startswith("Error: no interactive ngspice session"))
        self.assertFalse(os.path.exists(proof))
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_quit_among_other_lines_is_refused(self):
        self.start()
        self.assertTrue(self.client.run_interactive("print v(out)\nquit", timeout=10).startswith("Error: quit or exit"))
        self.assertIn("v(out) = 1.200000e+00", self.client.run_interactive("print v(out)", timeout=10))

    def test_stop_after_ngspice_has_gone(self):
        self.start()
        subprocess.run(["pkill", "-KILL", "-f", f"{self.tmp}/bin/ngspice"], check=True)
        time.sleep(0.5)
        start = time.time()
        self.assertEqual(self.client.stop_interactive(), "ngspice had already exited; the session is closed.")
        self.assertLess(time.time() - start, 5)
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))

    def test_an_unfinished_block_does_not_lock_the_session(self):
        # ngspice collects the lines of a block, the marker's among them, until its end: the next request ends it
        self.start()
        self.assertIn("still busy", self.client.run_interactive("repeat 2", timeout=1))
        reply = self.client.run_interactive("echo hi\nend", timeout=10)
        self.assertNotIn("still busy", reply)
        self.assertEqual([line for line in reply.splitlines() if line == "hi"], ["hi", "hi"], reply)
        self.assertNotIn("MCP_DONE", reply)
        self.assertEqual(self.client.stop_interactive(), "Stopped the interactive ngspice session.")

    def test_output_of_a_command_that_timed_out_comes_with_the_next(self):
        self.start()
        self.assertIn("still busy", self.client.run_interactive("slow", timeout=0.5))
        time.sleep(2.5)
        reply = self.client.run_interactive("print v(out)", timeout=10)
        self.assertIn("slow done", reply)
        self.assertIn("v(out) = 1.200000e+00", reply)
        self.assertNotIn("MCP_DONE", reply)

    def test_a_batch_run_never_reports_an_older_log(self):
        first = self.client.run_script("tb.cir", work_dir=self.tmp)
        self.assertIn("vm = 6.17306e-01", first)
        self.assertIn("Timestep too small", first.split("--- ERRORS ---")[1])
        open(os.path.join(self.tmp, "fail"), "w").close()
        second = self.client.run_script("tb.cir", work_dir=self.tmp)
        self.assertNotIn("6.17306e-01", second)
        self.assertIn("(no log", second)

    def test_a_relative_work_dir_is_the_design_folders_on_every_call(self):
        os.makedirs(os.path.join(self.tmp, "amp"))
        for _ in range(2):
            self.assertIn(f"--- STDOUT ---\n{self.tmp}/amp", self.client.run_terminal_command("pwd", work_dir="amp"))


@unittest.skipUnless(HAVE_BASH and shutil.which("python3"), "needs a local bash and python3")
class TestGuiBridgeClient(unittest.TestCase):
    """The client against a stand-in program that runs the KLayout bridge; each client has a session of its own,
    with one lock and one bridge directory, as the servers of several sessions have."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = os.path.join(self.tmp, "fake_gui.py")
        with open(self.fake, "w") as f:
            f.write(FAKE_GUI)
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            if client.session.process:
                client.stop()
                client.session.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def client(self) -> KlayoutClient:
        fake = self.fake

        class StandIn(KlayoutClient):
            name = "python3"  # the stand-in's process name, which is_running checks

            def launch_command(self):
                return f"python3 {shlex.quote(fake)} {shlex.quote(self.bridge_path)}"

            def screenshot_script(self, png_path, width, height):
                return f"open({png_path!r}, 'wb').write(b'\\x89PNG {width}x{height}')"

        session = local_session(tempfile.mkdtemp(dir=self.tmp), bridge_root=os.path.join(self.tmp, "bridge"))
        client = StandIn(session, lock_path=os.path.join(self.tmp, "bridge.lock"))
        self.clients.append(client)
        return client

    def test_run_screenshot_stop(self):
        client = self.client()
        self.assertTrue(client.run("print('hello')\n40 + 2").endswith("hello\nRESULT: 42"))
        reply, png = client.screenshot(width=50, height=99999)
        self.assertEqual(png, b"\x89PNG 100x4000", reply)
        self.assertEqual([f for f in os.listdir(client.bridge_dir) if f.startswith("screenshot")], [])
        self.assertTrue(client.stop().endswith("exited."))
        self.assertFalse(client.is_running())

    def test_two_servers_starting_at_once_make_one_program(self):
        first, second = self.client(), self.client()
        replies = []
        threads = [threading.Thread(target=lambda c=c: replies.append(c.start())) for c in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(reply.split(" (")[0].split(" with")[0] for reply in replies),
                         ["Started python3", "python3 is already running"])
        programs = sum(1 for pid in os.listdir("/proc") if pid.isdigit() and self._runs_bridge(pid, first.bridge_path))
        self.assertEqual(programs, 1)

    def _runs_bridge(self, pid, bridge_path):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().split(b"\0")[1:3] == [self.fake.encode(), bridge_path.encode()]
        except OSError:
            return False

    def test_a_program_that_ends_at_once_fails_fast(self):
        client = self.client()
        client.launch_command = lambda: "false"
        start = time.time()
        self.assertTrue(client.start(timeout=30).startswith("Error"))
        self.assertLess(time.time() - start, 10)

    def test_a_start_that_gives_up_ends_the_program(self):
        # Left running, a program stuck in a dialog would attach to the bridge of the next start
        client = self.client()
        seconds = f"{uuid.uuid4().int % 100000 + 100000}.25"
        client.launch_command = lambda: f"sleep {seconds}"
        self.assertTrue(client.start(timeout=2).startswith("Error"))
        time.sleep(0.5)
        self.assertFalse(running(seconds))
        self.assertFalse(os.path.exists(client.bridge_dir))

    def test_bad_requests_leave_the_bridge_serving(self):
        client = self.client()
        client.run("1")
        client.session.execute_command(f"printf 'garbage {{ line\\nno_request\\n' > {client.bridge_dir}/command")
        self.assertTrue(client.run("'still serving'").endswith("RESULT: 'still serving'"))
        self.assertIn("RESULT: ERROR (no request", client.session.execute_command(f"cat {client.bridge_dir}/no_request.out")[1])
        self.assertIn("RESULT: ERROR (SystemExit", client.run("exit()"))
        # Printed text that UTF-8 cannot encode (a file name that is not UTF-8) still gets a reply
        self.assertIn("\\udcff", client.run("print('\\udcff')"))
        self.assertTrue(client.run("1 + 1").endswith("RESULT: 2"))

    def test_requests_wait_while_a_dialog_is_open(self):
        client = self.client()
        client.run("1")
        modal = os.path.join(client.bridge_dir, "modal")
        open(modal, "w").close()
        self.assertIn("Timeout Warning", client.run("ran = True", timeout=1))
        os.remove(modal)
        self.assertTrue(client.run("ran").endswith("RESULT: True"))

    def test_one_bridge_directory_has_one_reader(self):
        client = self.client()
        pid = client.run("__import__('os').getpid()").split("RESULT: ")[-1]
        log = os.path.join(self.tmp, "second.log")
        with open(log, "w") as out:
            second = subprocess.Popen(["python3", self.fake, client.bridge_path], stdout=out, stderr=subprocess.STDOUT,
                                      env=dict(os.environ, MCP_BRIDGE_DIR=client.bridge_dir))
        try:
            time.sleep(1)
            with open(log) as f:
                self.assertIn("does not attach", f.read())
            for _ in range(5):
                self.assertEqual(client.run("__import__('os').getpid()").split("RESULT: ")[-1], pid)
        finally:
            second.kill()
            second.wait()

    def test_a_relative_work_dir_is_the_design_folders_on_every_call(self):
        client = self.client()
        os.makedirs(os.path.join(client.work_dir, "amp"))
        for _ in range(2):
            self.assertIn(f"--- STDOUT ---\n{client.work_dir}/amp", client.run_terminal_command("pwd", work_dir="amp"))


@unittest.skipUnless(HAVE_BASH and TCLSH, "needs a local bash and tclsh")
class TestXschemBridge(unittest.TestCase):
    """The xschem client and its Tcl bridge, in tclsh under xschem's name."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        shutil.copy(TCLSH, os.path.join(bin_dir, "xschem"))
        self.fake = os.path.join(self.tmp, "fake_xschem.tcl")
        with open(self.fake, "w") as f:
            f.write(FAKE_XSCHEM)
        session = local_session(self.tmp, env_setup=f"export PATH={bin_dir}:$PATH", bridge_root=os.path.join(self.tmp, "bridge"))
        self.client = XschemClient(session, lock_path=os.path.join(self.tmp, "bridge.lock"))
        self.client.launch_command = lambda: f"xschem {shlex.quote(self.fake)} {shlex.quote(self.client.bridge_path)}"

    def tearDown(self):
        if self.client.session.process:
            self.client.stop()
            self.client.session.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_requests_run_and_report(self):
        self.assertTrue(self.client.run("puts hello\nputs stderr oops\nexpr {6 * 7}").endswith("hello\noops\nRESULT: 42"))
        self.assertIn("RESULT: ERROR (boom)", self.client.run("error boom"))
        # A script that removes puts leaves puts, and the bridge, working
        self.client.run("rename puts {}")
        self.assertTrue(self.client.run("puts back\nset x 1").endswith("back\nRESULT: 1"))
        self.assertIn("schematic /foss/designs/x.sch modified 0", self.client.status())
        reply, png = self.client.screenshot()
        self.assertEqual(png, b"PNG", reply)
        self.assertTrue(self.client.run("set ::selected").endswith("RESULT: r1 r2"))
        self.assertTrue(self.client.stop().endswith("exited."))

    def test_a_request_waits_while_a_dialog_is_open(self):
        # A dialog of the user's runs a nested event loop (tkwait), here for 2 s: a request that ran inside it could
        # change the schematic under it
        self.client.run("set ::in_dialog 0\n"
                        "after 100 {set ::in_dialog 1; after 2000 {set ::closed 1}; vwait ::closed; set ::in_dialog 0}")
        time.sleep(0.5)
        start = time.time()
        self.assertTrue(self.client.run("set ::in_dialog", timeout=10).endswith("RESULT: 0"))
        self.assertGreater(time.time() - start, 1)

    def test_bad_lines_and_a_second_xschem(self):
        pid = self.client.run("pid").split("RESULT: ")[-1]
        self.client.session.execute_command(f"printf 'garbage {{ line\\nno_request\\n' > {self.client.bridge_dir}/command")
        self.assertTrue(self.client.run("set y 2").endswith("RESULT: 2"))
        log = os.path.join(self.tmp, "second.log")
        with open(log, "w") as out:
            second = subprocess.Popen([os.path.join(self.tmp, "bin", "xschem"), self.fake, self.client.bridge_path],
                                      stdout=out, stderr=subprocess.STDOUT,
                                      env=dict(os.environ, MCP_BRIDGE_DIR=self.client.bridge_dir))
        try:
            time.sleep(1)
            with open(log) as f:
                self.assertIn("does not attach", f.read())
            for _ in range(5):
                self.assertEqual(self.client.run("pid").split("RESULT: ")[-1], pid)
        finally:
            second.kill()
            second.wait()


class TestTclQuote(unittest.TestCase):
    def unquote(self, word: str) -> str:
        """The value Tcl gives a double-quoted word, failing on anything it would substitute."""
        self.assertTrue(word.startswith('"') and word.endswith('"'), word)
        value, chars = "", iter(word[1:-1])
        for char in chars:
            if char == "\\":
                value += next(chars)
            else:
                self.assertNotIn(char, '$[]"', word)
                value += char
        return value

    def test_words_with_special_characters(self):
        self.assertEqual(tcl_quote("/foss/designs/amp/amp.sch"), "/foss/designs/amp/amp.sch")
        for text in ("a b.sch", "my$design.sch", "[pwd].sch", "a;b", 'say"hi"', "{brace", "back\\slash", "", "new\nline"):
            self.assertEqual(self.unquote(tcl_quote(text)), text)


class TestMeasures(unittest.TestCase):
    def test_meas_statements_and_commands(self):
        log = textwrap.dedent("""\
            Doing analysis at TEMP = 27.000000 and TNOM = 27.000000
            No. of Data Rows : 241
            vm                  =  6.17306e-01
            gain_min            =  -1.71068e+01 at=  6.15000e-01

              Measurements for Transient Analysis

            tpd                 =  failed
            """)
        self.assertEqual(parse_measures(log), [("vm", "6.17306e-01"), ("gain_min", "-1.71068e+01"), ("tpd", "failed")])

    def test_failed_measurements_and_the_resource_summary(self):
        log = textwrap.dedent("""\
            vm                  =  6.17306e-01
             .meas tran tdelay trig v(in) val=0.6 rise=1 targ v(out) val=0.6 fall=1 failed!
            Error: measure  tdelay  (TRIG) : start of interval out of range
            Total elapsed time (seconds) = 0.012
            Stack = 0 bytes.
            """)
        self.assertEqual(parse_measures(log), [("vm", "6.17306e-01"), ("tdelay", "failed")])


class TestWaveforms(unittest.TestCase):
    def test_dc_sweep_has_its_sweep_variable_as_axis(self):
        # Binary, as ngspice writes it: PyLTSpice finds no axis in a DC sweep
        header = ("Title: dc sweep\nDate: Tue Dec  8 18:00:00  2026\nPlotname: DC transfer characteristic\nFlags: real\n"
                  "No. Variables: 3\nNo. Points: 3\nVariables:\n\t0\tv(v-sweep)\tvoltage\n\t1\tv(out)\tvoltage\n"
                  "\t2\ti(vdd)\tcurrent\nBinary:\n")
        values = struct.pack("<9d", 0.0, 1.2, 0.0, 0.6, 0.6, -2e-5, 1.2, 0.0, 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "dc.raw")
            with open(path, "wb") as f:
                f.write(header.encode() + values)
            png, note = render_waveforms(path, [{"pane_title": "out", "signals": ["v(out)", "v(missing)"]}], title="dc")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertTrue(note.startswith("X axis: v(v-sweep)."), note)
        self.assertIn("Not in the file: v(missing)", note)

    def test_the_first_plot_with_a_curve_is_drawn(self):
        def plot(name, variables, values):
            header = (f"Title: two plots\nDate: Tue Dec  8 18:00:00  2026\nPlotname: {name}\nFlags: real\n"
                      f"No. Variables: {len(variables)}\nNo. Points: {len(values) // len(variables)}\nVariables:\n"
                      + "".join(f"\t{i}\t{v}\tvoltage\n" for i, v in enumerate(variables)) + "Binary:\n")
            return header.encode() + struct.pack(f"<{len(values)}d", *values)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "two.raw")
            with open(path, "wb") as f:
                f.write(plot("Operating Point", ["v(in)", "v(out)"], [0.6, 0.6]))
                f.write(plot("DC transfer characteristic", ["v(v-sweep)", "v(out)"], [0.0, 1.2, 0.6, 0.6, 1.2, 0.0]))
            png, note = render_waveforms(path)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertTrue(note.startswith("Plot: DC transfer characteristic (the file holds 2: Operating Point, "
                                        "DC transfer characteristic). X axis: v(v-sweep)."), note)

    def test_default_layout_limits(self):
        layout = default_layout(["time"] + [f"v(n{i})" for i in range(60)] + ["i(vdd)"])
        self.assertEqual(len(layout), 6)
        self.assertTrue(all(len(pane["signals"]) <= 8 for pane in layout))
        self.assertEqual(layout[-1], {"pane_title": "Currents", "signals": ["i(vdd)"]})

    @unittest.skipUnless(HAVE_BASH, "needs a local bash")
    def test_missing_and_oversized_raw_files(self):
        import src.server as server
        with tempfile.TemporaryDirectory() as tmp:
            session = local_session(tmp)
            try:
                with patch.object(server, "remote_session", session):
                    missing = os.path.join(tmp, "none.raw")
                    self.assertEqual(server.ngspice(action="visualize_waveforms", file_path=missing), [f"Error: no file {missing}."])
                    big = os.path.join(tmp, "big.raw")
                    with open(big, "wb") as f:
                        f.truncate(server.MAX_RAW_BYTES + 1)
                    reply = server.ngspice(action="visualize_waveforms", file_path=big)[0]
                    self.assertTrue(reply.startswith(f"Error: {big} has 100 MB"), reply)
                    reply = server.ngspice(action="visualize_waveforms", file_path="x.raw", layout=[{"signals": "v(out)"}])[0]
                    self.assertIn("a list of trace names", reply)
            finally:
                session.close()


class TestGuardOptions(unittest.TestCase):
    def test_history_bang_only_blocked_for_csh(self):
        self.assertFalse(CommandGuard().validate("echo !done")[0])
        self.assertTrue(CommandGuard(block_history_bang=False).validate("echo !done")[0])

    def test_refusal_names_the_profiles_file(self):
        guard = CommandGuard.from_config(os.path.join(ROOT, "config", "iic_osic", "command_guard.json"))
        ok, reason = guard.validate("rm -rf /etc/x")
        self.assertFalse(ok)
        self.assertIn(os.path.join("config", "iic_osic", "command_guard.json"), guard.blocked_message(reason))
        self.assertTrue(guard.validate("rm -rf /foss/designs/x/old")[0])


class TestVerifySummaries(unittest.TestCase):
    def test_lvs_mismatch_hint(self):
        # sak-lvs.sh --json for a layout whose PMOS is wider than the schematic's
        net = lambda side, name: {"circuit": "inv", "side": side, "name": name}
        data = {"status": "findings", "match": False, "reports": [{
            "engine": "klayout", "top_cell": "inv", "match": False, "path": "inv.lvsdb", "property_errors": False,
            "layout": {"devices": 2, "nets": 4}, "schematic": {"devices": 2, "nets": 4},
            "unmatched": {"nets": [net("layout", "Y"), net("schematic", "Y")], "devices": [], "pins": []}}]}
        text = format_lvs(data)
        self.assertIn("MISMATCH", text)
        self.assertIn("unmatched nets: layout:Y, schematic:Y", text)
        self.assertIn("a connection or a device parameter (W, L) differs", text)

    def test_drc_summary_survives_odd_values(self):
        data = {"status": "findings", "total": 1, "reports": [{"engine": "klayout", "top_cell": "inv", "total": 1, "rules": [
            {"rule": "LU.b", "count": 1, "description": None, "markers": [{"cell": "inv", "bbox_um": [0, "?", 1.5, None]}]}]}]}
        self.assertIn("at inv [0.000, ?, 1.500, None] um", format_drc(data))

    def test_json_among_other_output(self):
        session = MagicMock()
        session.config = {}
        session.execute_command.return_value = (0, 'a tool said {this}\n{\n  "status": "clean",\n  "total": 0\n}\ntrailing\n', "")
        data, error = VerifyClient(session)._run_json("sak-drc.sh --json x.gds", "log", 10)
        self.assertEqual((data, error), ({"status": "clean", "total": 0}, ""))

    def test_drc_marker_note(self):
        def data(count):
            rule = {"rule": "M1.a", "count": count, "description": "width",
                    "markers": [{"cell": "c", "bbox_um": [0, 0, 1, 1]}] * min(count, 3)}
            return {"status": "findings", "total": count, "cap": 20,
                    "reports": [{"engine": "klayout", "top_cell": "c", "total": count, "rules": [rule]}]}
        self.assertIn("(at most 3 markers shown per rule", format_drc(data(5)))
        self.assertNotIn("markers shown", format_drc(data(2)))
        self.assertNotIn("rules listed", format_drc(data(5)))

    def test_failed_pex_shows_why_and_no_older_log(self):
        session = MagicMock()
        session.config = {"work_dir": "/foss/designs"}
        session.execute_command.side_effect = [(1, "bash: cd: /foss/designs/nope: No such file or directory\n", ""), (1, "", "")]
        reply = VerifyClient(session).pex("inv.gds", engine="magic", work_dir="nope")
        self.assertIn("No such file or directory", reply)
        self.assertIn("--- /foss/designs/nope/pex_inv/sak-pex.log ---\n(no log)", reply)
        self.assertIn("cat /foss/designs/nope/pex_inv/sak-pex.log", session.execute_command.call_args_list[1][0][0])


class TestProfile(unittest.TestCase):
    """The tools and guides a profile registers, in a fresh interpreter (the server reads its profile at import)."""

    def run_server_code(self, code: str, config_dir: str = "", cwd: str = ROOT) -> object:
        env = dict(os.environ, PYTHONPATH=ROOT)
        env.pop("EDA_MCP_CONFIG_DIR", None)
        if config_dir:
            env["EDA_MCP_CONFIG_DIR"] = config_dir
        done = subprocess.run([sys.executable, "-c", "import json, asyncio, src.server as s\n" + code], cwd=cwd,
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_iic_osic_tools_and_guides(self):
        result = self.run_server_code(
            "tools = sorted(t.name for t in asyncio.run(s.mcp.list_tools()))\n"
            "guides = {t: s.designer_guide(t)[:80] for t in ('', 'xschem', 'klayout', 'ngspice', 'verification', 'devices', 'nope')}\n"
            "print(json.dumps([tools, guides]))", os.path.join(ROOT, "config", "iic_osic"))
        tools, guides = result
        self.assertEqual(tools, ["designer_guide", "klayout", "ngspice", "remote_control", "verify", "xschem"])
        self.assertTrue(guides[""].startswith("# EDA_MCP designer context"))
        for topic in ("xschem", "klayout", "ngspice", "verification", "devices"):
            self.assertTrue(guides[topic].startswith("# "), topic)
        self.assertTrue(guides["nope"].startswith("No guide 'nope'. Topics: devices, klayout, ngspice"))

    def test_default_profile_keeps_the_virtuoso_flow(self):
        tools = self.run_server_code("print(json.dumps(sorted(t.name for t in asyncio.run(s.mcp.list_tools()))))")
        self.assertEqual(tools, ["eldo", "remote_control", "report_issue", "virtuoso", "workboard"])

    def test_config_dir_is_the_repositorys_and_must_exist(self):
        # From another working directory, a relative EDA_MCP_CONFIG_DIR is still the repository's
        tools = self.run_server_code("print(json.dumps(sorted(t.name for t in asyncio.run(s.mcp.list_tools()))))",
                                     "config/iic_osic", cwd=tempfile.gettempdir())
        self.assertIn("xschem", tools)
        done = subprocess.run([sys.executable, "-c", "import src.server"], cwd=ROOT, capture_output=True, text=True,
                              env=dict(os.environ, EDA_MCP_CONFIG_DIR="config/iic_osc"), timeout=120)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no directory", done.stderr)

    def test_logs_of_running_servers_are_kept(self):
        import src.server as server
        self.assertTrue(server._server_alive(f"eda_mcp_20260101_000000_{os.getpid()}.log"))
        ended = subprocess.Popen(["true"])
        ended.wait()
        self.assertFalse(server._server_alive(f"eda_mcp_20260101_000000_{ended.pid}.log"))


if __name__ == "__main__":
    unittest.main()
