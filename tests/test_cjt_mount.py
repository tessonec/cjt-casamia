"""Tests for cjt-mount (15 Dec 2026). Stand-ins for mount, ifconfig, ssh and osascript: nothing is mounted for real."""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "cjt-mount")
LINE = "share pics smb://me@10.0.0.7/pics 10.0.0.7 box.example   # the test box\n"
DENIED = "me@10.0.0.7: Permission denied (publickey,password)."


class Mount(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.state = os.path.join(self.root, "state")
        self.shares = os.path.join(self.root, "shares")
        self.mounts = os.path.join(self.root, "mounts")        # what the fake `mount` prints
        self.calls = os.path.join(self.root, "calls")          # one line per ssh or osascript call
        self.fake("mount", f'cat "{self.mounts}" 2>/dev/null\n')
        self.fake("ifconfig", 'echo "en0: flags=8863"\necho "\tinet ${FAKE_INET:-10.0.0.23} netmask 0xffffff00"\n')
        self.fake("ssh", f'echo "ssh $*" >> "{self.calls}"\necho "${{FAKE_SSH_SAYS-{DENIED}}}" >&2\nexit 255\n')
        # osascript: mounts (writes the line `mount` will print) at FAKE_OSA_AT, or fails with a message
        self.fake("osascript", f'echo "osascript $*" >> "{self.calls}"\n'
                  'if [ -n "${FAKE_OSA_AT:-}" ]; then '
                  f'echo "//me@10.0.0.7/pics on $FAKE_OSA_AT (smbfs, nodev, nosuid, mounted by me)" >> "{self.mounts}"; '
                  'echo "file pics:"; else echo "execution error: An error of type -5014 has occurred." >&2; exit 1; fi\n')
        with open(self.shares, "w") as f:
            f.write("# shares of a test Mac\n" + LINE)

    def fake(self, name, body):
        p = os.path.join(self.root, "fake-" + name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)

    def run_it(self, *args, **extra):
        env = {"HOME": self.root, "PATH": "/usr/bin:/bin", "CJT_MOUNT_SHARES": self.shares,
               "CJT_MOUNT_STATE": self.state, "CJT_MOUNT_RETRY": "1800"}
        for n in ("mount", "ifconfig", "ssh", "osascript"):
            env["CJT_MOUNT_" + n.upper()] = os.path.join(self.root, "fake-" + n)
        env.update({k: str(v) for k, v in extra.items()})
        p = subprocess.run([os.environ.get("TEST_SH", "sh"), SCRIPT, *args], env=env, capture_output=True, text=True,
                           timeout=60)
        return p.returncode, p.stdout, p.stderr

    def called(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return f.read().splitlines()

    def test_syntax(self):
        self.assertEqual(subprocess.run(["sh", "-n", SCRIPT]).returncode, 0)

    def test_at_home_it_mounts_the_way_finder_does(self):
        code, out, err = self.run_it("check", FAKE_OSA_AT="/Volumes/pics")
        self.assertEqual(code, 0, err)
        self.assertIn("pics: mounted at /Volumes/pics", out)
        c = self.called()
        self.assertEqual(len(c), 2)
        self.assertTrue(c[0].startswith("ssh "))                       # the host key first, then the mount
        for must in ("StrictHostKeyChecking=yes", "HostKeyAlias=box.example", "PreferredAuthentications=none",
                     "BatchMode=yes", "IdentityAgent=none", "me@10.0.0.7"):
            self.assertIn(must, c[0])
        self.assertEqual(c[1], 'osascript -e mount volume "smb://me@10.0.0.7/pics"')
        with open(os.path.join(self.state, "cjt-mount.log")) as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_mounted_already_does_nothing(self):
        with open(self.mounts, "w") as f:
            f.write("//me@box.local/pics on /Volumes/pics (smbfs, nodev, nosuid, mounted by me)\n")
        code, out, _ = self.run_it("check")
        self.assertEqual(code, 0)
        self.assertEqual(self.called(), [])
        code, out, _ = self.run_it("status")
        self.assertEqual(code, 0)
        self.assertIn("pics: mounted at /Volumes/pics", out)

    def test_away_asks_nobody(self):
        code, out, _ = self.run_it("check", FAKE_INET="172.20.3.9")
        self.assertEqual(code, 1)
        self.assertIn("away", out)
        self.assertEqual(self.called(), [])

    def test_a_foreign_network_with_the_same_numbers_gets_no_mount_request(self):
        for says in ("Host key verification failed.", "No ED25519 host key is known for box.example and you have "
                     "requested strict checking.", "ssh: connect to host 10.0.0.7 port 22: Operation timed out", ""):
            if os.path.exists(self.calls):
                os.remove(self.calls)
            code, out, _ = self.run_it("check", FAKE_SSH_SAYS=says)
            self.assertEqual(code, 1, says)
            self.assertIn("does not show the host key", out)
            self.assertFalse([c for c in self.called() if c.startswith("osascript")], says)

    def test_a_failed_mount_waits_before_the_next_try(self):
        code, out, _ = self.run_it("check")                            # osascript fails
        self.assertEqual(code, 1)
        self.assertIn("the mount did not give /Volumes/pics", out)
        self.assertIn("-5014", out)
        n = len([c for c in self.called() if c.startswith("osascript")])
        self.assertEqual(n, 1)
        # the loop's passes leave it alone until RETRY has passed (the host key is still asked: it is cheap)
        self.run_it("loop", CJT_MOUNT_PASSES=2, CJT_MOUNT_EVERY=0, FAKE_OSA_AT="/Volumes/pics")
        self.assertEqual(len([c for c in self.called() if c.startswith("osascript")]), 1)
        # after RETRY the loop tries again
        self.run_it("loop", CJT_MOUNT_PASSES=1, CJT_MOUNT_RETRY=0, FAKE_OSA_AT="/Volumes/pics")
        self.assertEqual(len([c for c in self.called() if c.startswith("osascript")]), 2)
        code, out, _ = self.run_it("status")
        self.assertIn("pics: mounted at /Volumes/pics", out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "pics.failed")))

    def test_mounted_somewhere_else_is_not_mounted(self):
        code, out, _ = self.run_it("check", FAKE_OSA_AT="/Volumes/pics-1")
        self.assertEqual(code, 1)
        self.assertIn("did not give /Volumes/pics", out)

    def test_bad_lines_are_skipped(self):
        for bad in ("share pics smb://me:secret@10.0.0.7/pics 10.0.0.7 box.example",
                    "share pics smb://me@10.0.0.7/other 10.0.0.7 box.example",
                    "share pics smb://me@10.0.0.7/pics box.local box.example",
                    'share pics smb://me@10.0.0.7/pics";x 10.0.0.7 box.example',
                    "share pics smb://me@10.0.0.7/pics 10.0.0.7",
                    "share ../x smb://me@10.0.0.7/../x 10.0.0.7 box.example"):
            with open(self.shares, "w") as f:
                f.write(bad + "\n")
            code, out, err = self.run_it("check", FAKE_OSA_AT="/Volumes/pics")
            self.assertIn("skipped", err, bad)
            self.assertEqual(self.called(), [], bad)

    def test_no_shares_file(self):
        os.remove(self.shares)
        code, _, err = self.run_it("check")
        self.assertEqual(code, 2)
        self.assertIn("no shares file", err)


if __name__ == "__main__":
    unittest.main()
