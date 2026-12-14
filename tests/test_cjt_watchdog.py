"""cjt-watchdog against a real tmux on a private socket (14 Dec)."""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

WATCHDOG = os.path.join(os.path.dirname(__file__), "..", "cjt-watchdog")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TestWatchdog(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.msgs = os.path.join(self.d, "messages")
        os.makedirs(self.msgs)
        self.prog = os.path.join(self.d, "progress.log")
        open(self.prog, "w").close()
        reg = os.path.join(self.d, "jobs.toml")
        with open(reg, "w") as f:
            f.write(textwrap.dedent(f"""\
                [watchdog]
                messages = "{self.msgs}"
                to = ["cjt-coordinator", "cjt-knowledge"]
                [[job]]
                name = "j1"
                command = "sleep 300"
                progress = ["{self.prog}"]
                stall_minutes = 0
                [[job]]
                name = "once"
                command = "sleep 300"
                progress = ["{self.d}/none"]
                stall_minutes = 0
                restart = false
                """))
        # A fake tmux (a sandbox keeps no tmux server alive): a session is a real process group started in the
        # background, its pid in <dir>/<name>; list-panes prints it, kill-session ends it.
        self.sess = os.path.join(self.d, "sessions")
        os.makedirs(self.sess)
        self.fake = os.path.join(self.d, "faketmux")
        with open(self.fake, "w") as f:
            f.write(textwrap.dedent(f"""\
                #!/bin/sh
                D={self.sess}
                cmd=$1; shift
                while [ $# -gt 0 ]; do case $1 in -t|-s) n=$2; shift 2 ;; -d) shift ;; -F) shift 2 ;; *) c=$1; shift ;; esac; done
                case $cmd in
                  new-session) sh -c "$c" </dev/null >/dev/null 2>&1 & echo $! > "$D/$n" ;;
                  has-session) [ -f "$D/$n" ] && kill -0 "$(cat "$D/$n")" 2>/dev/null ;;
                  list-panes) [ -f "$D/$n" ] && cat "$D/$n" ;;
                  kill-session) [ -f "$D/$n" ] && kill "$(cat "$D/$n")" 2>/dev/null; rm -f "$D/$n" ;;
                  kill-server) for p in "$D"/*; do [ -f "$p" ] && kill "$(cat "$p")" 2>/dev/null; done ;;
                esac
                """))
        os.chmod(self.fake, 0o755)
        fakeps = os.path.join(self.d, "fakeps")          # the sessions' processes, as `ps -o pid=,ppid=,stat=`
        with open(fakeps, "w") as f:
            f.write(f"#!/bin/sh\nfor p in {self.sess}/*; do [ -f \"$p\" ] && "
                    "kill -0 \"$(cat \"$p\")\" 2>/dev/null && echo \"$(cat \"$p\") 1 S\"; done; exit 0\n")
        os.chmod(fakeps, 0o755)
        self.env = dict(os.environ, CJT_WATCHDOG_REGISTRY=reg, CJT_WATCHDOG_STATE=os.path.join(self.d, "state"),
                        CJT_WATCHDOG_TMUX=self.fake, CJT_WATCHDOG_PS=fakeps)
        self.addCleanup(self.tmux, "kill-server")

    def tmux(self, *a):
        return subprocess.run([self.fake, *a], env=self.env, capture_output=True, text=True)

    def wd(self, *a):
        r = subprocess.run([sys.executable, WATCHDOG, *a], env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def pane_pid(self, s):
        return self.tmux("list-panes", "-t", s, "-F", "#{pane_pid}").stdout.strip()

    def test_restart_give_up_report_and_recover(self):
        self.tmux("new-session", "-d", "-s", "j1", "sleep 300")
        self.tmux("new-session", "-d", "-s", "once", "sleep 300")
        first = self.pane_pid("j1")
        self.assertTrue(first)
        self.wd("check")                                   # first look: progress recorded
        self.wd("check")                                   # no progress, stall 0: restarted
        self.assertNotEqual(self.pane_pid("j1"), first)
        with self.assertRaises(ProcessLookupError):        # the old process is gone
            os.kill(int(first), 0)
        self.assertIn("j1: restarted 1", self.wd("status"))
        reports = [n for n in os.listdir(self.msgs)]
        self.assertEqual(len(reports), 1, "the one-shot job reports its stall once")
        self.assertTrue(self.pane_pid("once"), "a one-shot job is never stopped")
        self.wd("check")
        self.wd("check")
        self.assertIn("restarts 3", self.wd("status"))
        self.wd("check")                                   # a 4th would be needed: give up, one report
        self.wd("check")                                   # and nothing more
        self.assertEqual(len(os.listdir(self.msgs)), 2)
        with open(os.path.join(self.msgs, sorted(os.listdir(self.msgs))[-1])) as f:
            text = f.read()
        self.assertIn("j1 stopped making progress", text)
        self.assertIn("to: [cjt-coordinator, cjt-knowledge]", text)
        self.assertIn("gave up", self.wd("status"))
        with open(self.prog, "a") as f:                     # progress again: counts start over
            f.write("x\n")
        time.sleep(0.05)
        self.wd("check")
        self.assertIn("j1: ok, last progress 0 min ago, restarts 0", self.wd("status"))
        self.wd("reset", "once")
        self.assertIn("once: not checked yet", self.wd("status"))

    def test_session_gone_is_started_again(self):
        self.wd("check")                                    # neither session exists
        self.wd("check")
        self.assertTrue(self.pane_pid("j1"), "a restartable job whose session is gone is started again")
        self.assertEqual(self.pane_pid("once"), "", "a one-shot job is never started")


if __name__ == "__main__":
    unittest.main()
