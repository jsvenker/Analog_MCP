"""The iic_osic profile: the shell transport on bash, the ngspice client, the guard's options, the profile's tools.

The transport and REPL tests run a local bash, as the profile runs one in its container; a fake ngspice stands in
for ngspice -p.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from src.clients.ngspice_client import NgspiceClient, parse_measures, render_waveforms
from src.clients.verify_client import format_lvs
from src.core.command_guard import CommandGuard
from src.core.ssh_client import RemoteSession

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HAVE_BASH = os.name == "posix" and shutil.which("bash") is not None

# What ngspice -p does in a pipe: a prompt, the echo of each command after it, messages that arrive after the
# prompt (its stderr), buffered input; a netlist that fails to load ends it.
FAKE_NGSPICE = r'''#!/usr/bin/env python3
import sys
if sys.argv[-1].endswith("broken.cir"):
    print("Error: could not load the circuit")
    sys.exit(1)
n = 0
def prompt():
    global n
    n += 1
    sys.stdout.write(f"ngspice {n} -> ")
    sys.stdout.flush()
print("Circuit: fake")
prompt()
print("a message after the prompt", flush=True)
for line in sys.stdin:
    command = line.strip()
    print(command)
    if command == "quit":
        print("ngspice-47 done", flush=True)
        sys.exit(0)
    if command.startswith("echo "):
        print(command[5:])
    elif command == "print v(out)":
        print("v(out) = 1.200000e+00")
    prompt()
'''


def local_session(tmp: str, env_setup: str = "true") -> RemoteSession:
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump({"shell": "bash", "shell_command": ["bash"], "env_setup_cmd": env_setup, "work_dir": tmp}, f)
    return RemoteSession(path)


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
        self.session.execute_interactive_stream("echo ready; echo later", prompt_regex=r"^ready$", timeout=1)
        self.assertGreaterEqual(time.time() - start, 1)


@unittest.skipUnless(HAVE_BASH and shutil.which("python3"), "needs a local bash and python3")
class TestNgspiceRepl(unittest.TestCase):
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
        self.assertTrue(reply.startswith("Error: ngspice did not start"), reply)
        self.assertIn("could not load the circuit", reply)
        self.assertFalse(self.client.interactive_active)
        self.assertIn("Exit Status: 0", self.client.run_terminal_command("true", work_dir=self.tmp))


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


class TestWaveforms(unittest.TestCase):
    def test_dc_sweep_has_its_sweep_variable_as_axis(self):
        raw = textwrap.dedent("""\
            Title: dc sweep
            Date: Tue Dec  8 18:00:00  2026
            Plotname: DC transfer characteristic
            Flags: real
            No. Variables: 3
            No. Points: 3
            Variables:
            \t0\tv(v-sweep)\tvoltage
            \t1\tv(out)\tvoltage
            \t2\ti(vdd)\tcurrent
            Values:
             0\t0.000000e+00
            \t1.200000e+00
            \t0.000000e+00
             1\t6.000000e-01
            \t6.000000e-01
            \t-2.000000e-05
             2\t1.200000e+00
            \t0.000000e+00
            \t0.000000e+00
            """)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "dc.raw")
            with open(path, "w") as f:
                f.write(raw)
            png, note = render_waveforms(path, [{"pane_title": "out", "signals": ["v(out)"]}], title="dc")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertIn("v(out)", note)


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


class TestLvsSummary(unittest.TestCase):
    def test_parameter_mismatch_hint(self):
        # sak-lvs.sh --json for a layout whose PMOS is wider than the schematic's
        net = lambda side, name: {"circuit": "inv", "side": side, "name": name}
        data = {"status": "findings", "match": False, "reports": [{
            "engine": "klayout", "top_cell": "inv", "match": False, "path": "inv.lvsdb", "property_errors": False,
            "layout": {"devices": 2, "nets": 4}, "schematic": {"devices": 2, "nets": 4},
            "unmatched": {"nets": [net("layout", "Y"), net("schematic", "Y")], "devices": [], "pins": []}}]}
        text = format_lvs(data)
        self.assertIn("MISMATCH", text)
        self.assertIn("unmatched nets: layout:Y, schematic:Y", text)
        self.assertIn("a device parameter (W, L) may differ", text)


class TestProfile(unittest.TestCase):
    """The tools and guides a profile registers, in a fresh interpreter (the server reads its profile at import)."""

    def run_server_code(self, code: str, config_dir: str = "") -> object:
        env = dict(os.environ)
        env.pop("EDA_MCP_CONFIG_DIR", None)
        if config_dir:
            env["EDA_MCP_CONFIG_DIR"] = config_dir
        done = subprocess.run([sys.executable, "-c", "import json, asyncio, src.server as s\n" + code], cwd=ROOT,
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


if __name__ == "__main__":
    unittest.main()
