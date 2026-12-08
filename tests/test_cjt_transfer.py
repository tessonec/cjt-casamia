"""Tests for cjt-transfer (copy routes, 8 Dec 2026). A fake rsync records its arguments; nothing leaves the machine."""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "cjt-transfer")


class Transfer(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.home = os.path.join(self.root, "home")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(os.path.join(self.home, ".ssh"))
        os.makedirs(self.bin)
        self.args = os.path.join(self.root, "rsync.args")
        with open(os.path.join(self.bin, "rsync"), "w") as f:
            f.write(f'#!/bin/sh\nfor a; do printf "%s\\n" "$a"; done > "{self.args}"\nexit "${{FAKE_RSYNC_CODE:-0}}"\n')
        os.chmod(os.path.join(self.bin, "rsync"), 0o755)
        for k in ("photos-box", "archive-box"):
            open(os.path.join(self.home, ".ssh", k), "w").close()
        self.write_routes(
            "# routes of a test box\n"
            "pull photos mac tessonec@100.64.0.1 ~/.ssh/photos-box ~/Transfer/photos\n"
            "pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Archive/mac   # comment\n"
            "pull archive bad1 tessonec@100.64.0.2 ~/.ssh/archive-box /tmp/elsewhere\n"
            "pull archive bad2 tessonec@100.64.0.2:/etc ~/.ssh/archive-box ~/Archive/x\n"
            "pull archive bad3 tessonec@100.64.0.2 ~/.ssh/archive-box ~/Archive/../.ssh\n"
            "pull archive nokey tessonec@100.64.0.2 ~/.ssh/none ~/Archive/y\n"
            "exclude photos *.LRF\n"
            "exclude photos .DS_Store\n"
            "exclude photos #recycle   # DSM's recycle bin: a pattern, not a comment\n"
            "  # exclude photos commented-out\n"
            "exclude photos\n")

    def write_routes(self, text):
        os.makedirs(os.path.join(self.home, ".config", "cjt-transfer"), exist_ok=True)
        with open(os.path.join(self.home, ".config", "cjt-transfer", "routes"), "w") as f:
            f.write(text)

    def run_it(self, *args, code=None):
        env = {"HOME": self.home, "PATH": f"{self.bin}:/usr/bin:/bin"}
        if code is not None:
            env["FAKE_RSYNC_CODE"] = str(code)
        p = subprocess.run([os.environ.get("TEST_SH", "sh"), SCRIPT, *args], env=env, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def sent(self):
        with open(self.args) as f:
            return f.read().splitlines()

    def test_syntax(self):
        self.assertEqual(subprocess.run(["sh", "-n", SCRIPT]).returncode, 0)

    def test_pull_runs_fixed_flags_into_the_route_folder(self):
        code, out, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertEqual(a[:3], ["-a", "-v", "--partial"])
        self.assertIn("--exclude=*.LRF", a)                       # the pattern, not a file it matched
        self.assertIn("--exclude=.DS_Store", a)
        self.assertIn("--exclude=#recycle", a)
        self.assertNotIn("--exclude=commented-out", a)
        self.assertNotIn("--exclude=", a)                         # an exclude line without a pattern adds nothing
        self.assertEqual(a[-2:], ["tessonec@100.64.0.1:", os.path.join(self.home, "Transfer", "photos") + "/"])
        e = a[a.index("-e") + 1]
        self.assertIn(f"-i {self.home}/.ssh/photos-box", e)
        self.assertIn("BatchMode=yes", e)
        self.assertIn("IdentitiesOnly=yes", e)
        self.assertFalse([x for x in a if x.startswith("--delete") or x.startswith("--remove")])
        self.assertNotIn("-n", a)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "Transfer", "photos")))
        self.assertIn("START ", out)
        self.assertIn("END 0 ", out)

    def test_dry_run_and_exit_code(self):
        code, out, _ = self.run_it("pull", "archive", "mac", "-n", code=23)
        self.assertEqual(code, 23)
        a = self.sent()
        self.assertIn("-n", a)
        self.assertNotIn("--exclude=*.LRF", a)                    # excludes are per route
        self.assertEqual(a[-1], os.path.join(self.home, "Archive", "mac") + "/")
        self.assertIn("END 23 ", out)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache", "cjt-transfer", "archive-mac.lock")))

    def test_refusals(self):
        cases = [
            (["pull", "photos", "mac", "--delete"], "only option is -n"),
            (["pull", "photos", "mac", "-n", "x"], "usage"),
            (["pull", "photos"], "usage"),
            (["pull", "Photos", "mac"], "not a route name"),
            (["pull", "photos", "../x"], "not a source name"),
            (["pull", "photos", "ds620"], "no route 'photos' with source 'ds620'"),
            (["pull", "archive", "bad1"], "under ~/Transfer/ or ~/Archive/"),
            (["pull", "archive", "bad2"], "plain USER@ADDRESS"),
            (["pull", "archive", "bad3"], "no . or .."),
            (["pull", "archive", "nokey"], "no key file"),
            (["sync"], "cjt-transfer list"),
        ]
        for args, why in cases:
            with self.subTest(args=args):
                if os.path.exists(self.args):
                    os.remove(self.args)
                code, _, err = self.run_it(*args)
                self.assertEqual(code, 2, err)
                self.assertIn(why, err)
                self.assertFalse(os.path.exists(self.args), "rsync ran")

    def test_one_run_at_a_time(self):
        lock = os.path.join(self.home, ".cache", "cjt-transfer", "photos-mac.lock")
        os.makedirs(lock)
        code, _, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 2)
        self.assertIn("already running", err)
        self.assertTrue(os.path.isdir(lock), "another run's lock was removed")

    def test_list_and_no_routes(self):
        code, out, _ = self.run_it("list")
        self.assertEqual(code, 0)
        self.assertIn("photos", out)
        self.assertIn("into ~/Archive/mac", out)
        os.remove(os.path.join(self.home, ".config", "cjt-transfer", "routes"))
        code, _, err = self.run_it("list")
        self.assertEqual(code, 2)
        self.assertIn("no routes file", err)

    def test_a_route_twice_is_refused(self):
        self.write_routes("pull photos mac tessonec@100.64.0.1 ~/.ssh/photos-box ~/Transfer/photos\n" * 2)
        code, _, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 2)
        self.assertIn("twice", err)


if __name__ == "__main__":
    unittest.main()
