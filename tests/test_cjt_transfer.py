"""Tests for cjt-transfer (copy routes, 8 Dec 2026). A fake rsync records its arguments; nothing leaves the machine."""
import os
import shutil
import subprocess
import tempfile
import time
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
            f.write(f'#!/bin/sh\nfor a; do printf "%s\\n" "$a"; done > "{self.args}"\n'
                    '[ -n "${FAKE_RSYNC_SLEEP:-}" ] && exec sleep "$FAKE_RSYNC_SLEEP"\n'
                    'exit "${FAKE_RSYNC_CODE:-0}"\n')
        os.chmod(os.path.join(self.bin, "rsync"), 0o755)
        # a fake tailscale: `ping` answers per line of the file "where" (one line per call; the last line repeats)
        self.where = os.path.join(self.root, "where")
        self.pings = os.path.join(self.root, "pings")
        self.tailscale = os.path.join(self.bin, "fake-tailscale")
        with open(self.tailscale, "w") as f:
            f.write(f'#!/bin/sh\necho "$*" >> "{self.pings}"\nn=$(grep -c . "{self.pings}")\n'
                    f'w=$(sed -n "${{n}}p" "{self.where}"); [ -n "$w" ] || w=$(tail -n 1 "{self.where}")\n'
                    'case $w in\n'
                    '  home)   echo "pong from mac (100.64.0.1) via 10.0.0.23:41641 in 2ms" ;;\n'
                    '  derp)   echo "pong from mac (100.64.0.1) via DERP(zrh) in 30ms" ;;\n'
                    '  public) echo "pong from mac (100.64.0.1) via 85.1.2.3:41641 in 20ms" ;;\n'
                    '  *)      echo "timeout" >&2; exit 1 ;;\n'
                    'esac\n')
        os.chmod(self.tailscale, 0o755)
        # a fake ssh for the local-address test (10 Dec): records its arguments, exits FAKE_SSH_CODE (1 = rrsync refused
        # the login without a command, so the address answered and took the key; 255 = no answer or key refused)
        self.ssh_args = os.path.join(self.root, "ssh.args")
        self.ssh = os.path.join(self.bin, "fake-ssh")
        with open(self.ssh, "w") as f:
            # FAKE_SSH_SEQ="1 255": the exit code per call (the last one repeats), for a source that stops answering
            self.ssh_calls = os.path.join(self.root, "ssh.calls")
            f.write(f'#!/bin/sh\nfor a; do printf "%s\\n" "$a"; done > "{self.ssh_args}"\n'
                    f'echo x >> "{self.ssh_calls}"\nn=$(grep -c . "{self.ssh_calls}")\n'
                    'c=\nfor s in ${FAKE_SSH_SEQ:-}; do c=$s; n=$((n - 1)); [ "$n" -le 0 ] && break; done\n'
                    'exit "${c:-${FAKE_SSH_CODE:-1}}"\n')
        os.chmod(self.ssh, 0o755)
        self.set_where("home")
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

    def set_where(self, *lines):
        with open(self.where, "w") as f:
            f.write("\n".join(lines) + "\n")
        if os.path.exists(self.pings):
            os.remove(self.pings)

    def run_it(self, *args, code=None, **extra):
        env = {"HOME": self.home, "PATH": f"{self.bin}:/usr/bin:/bin", "CJT_TRANSFER_TAILSCALE": self.tailscale,
               "CJT_TRANSFER_SSH": self.ssh}
        if code is not None:
            env["FAKE_RSYNC_CODE"] = str(code)
        env.update({k: str(v) for k, v in extra.items()})
        p = subprocess.run([os.environ.get("TEST_SH", "sh"), SCRIPT, *args], env=env, capture_output=True, text=True,
                           timeout=60)
        return p.returncode, p.stdout, p.stderr

    def home_routes(self, extra=""):
        self.write_routes("pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Transfer/archive/mac\n"
                          "home archive mac 10.0.0.\n" + extra)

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
            (["pull", "photos", "mac", "--delete"], "only options are -n"),
            (["pull", "photos", "mac", "-n", "x"], "only options"),
            (["pull", "photos", "mac", "-n", "-n"], "-n once"),
            (["pull", "photos", "mac", "--only"], "usage"),
            (["pull", "photos", "mac", "--only", "a", "--only", "b"], "usage"),
            (["pull", "photos", "mac", "--only", "../x"], "one folder name"),
            (["pull", "photos", "mac", "--only", "a/b"], "one folder name"),
            (["pull", "photos", "mac", "--only", ".hidden"], "one folder name"),
            (["pull", "photos", "mac", "--only", "-r"], "one folder name"),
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

    # --- home-only sources, limits, stale locks (8 Dec: Sync-Backup only while Claudio is at home) ---

    def test_home_only_starts_only_on_a_direct_lan_pong(self):
        self.home_routes()
        for where in ("derp", "public", "timeout"):
            with self.subTest(where=where):
                self.set_where(where)
                if os.path.exists(self.args):
                    os.remove(self.args)
                code, out, err = self.run_it("pull", "archive", "mac")
                self.assertEqual(code, 75, err)
                self.assertIn("AWAY ", out)
                self.assertFalse(os.path.exists(self.args), "rsync ran away from home")
                self.assertFalse(os.path.exists(os.path.join(self.home, ".cache", "cjt-transfer", "archive-mac.lock")))
        self.set_where("home")
        code, out, err = self.run_it("pull", "archive", "mac")
        self.assertEqual(code, 0, err)
        self.assertIn("(home only)", out)
        with open(self.pings) as f:
            self.assertIn("ping -c 5 --timeout 5s 100.64.0.1", f.read())
        self.assertEqual(self.sent()[-2], "tessonec@100.64.0.1:")

    def test_a_route_without_home_line_never_pings(self):
        self.set_where("derp")
        code, _, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.pings))

    def test_home_check_command(self):
        self.home_routes()
        code, out, _ = self.run_it("home", "archive", "mac")
        self.assertEqual(code, 0)
        self.assertIn("home: pong from mac", out)
        self.set_where("derp")
        code, out, _ = self.run_it("home", "archive", "mac")
        self.assertEqual(code, 75)
        self.assertIn("away", out)
        code, _, err = self.run_it("home", "archive", "box")
        self.assertEqual(code, 2)
        self.assertIn("not home-only", err)

    def test_leaving_home_stops_the_copy(self):
        self.home_routes()
        self.set_where("home", "home", "derp")      # the start check, one check during the copy, then away
        t = time.time()
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_RSYNC_SLEEP=40, CJT_TRANSFER_CHECK_EVERY=2)
        self.assertLess(time.time() - t, 30, "the copy was not stopped")
        self.assertEqual(code, 75, err)
        self.assertIn("left the home network", out)
        self.assertIn("END ", out)
        self.assertIn("--partial", self.sent())
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache", "cjt-transfer", "archive-mac.lock")))

    def test_only_one_folder(self):
        code, out, err = self.run_it("pull", "photos", "mac", "--only", "_speedtest", "-n")
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertEqual(a[-2:], ["tessonec@100.64.0.1:_speedtest/",
                                  os.path.join(self.home, "Transfer", "photos", "_speedtest") + "/"])
        self.assertIn("-n", a)
        self.assertIn("(only _speedtest)", out)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "Transfer", "photos", "_speedtest")))

    def test_one_file_of_the_locked_folder(self):
        base = ("pull archive box-index tessonec@100.64.0.2 ~/.ssh/archive-box ~/Transfer/archive/in/box-index\n"
                "pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Transfer/archive/mac\n")
        self.write_routes(base + "file archive box-index box.sqlite\n")
        code, out, err = self.run_it("pull", "archive", "box-index")
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertEqual(a[-2:], ["tessonec@100.64.0.2:box.sqlite",
                                  os.path.join(self.home, "Transfer", "archive", "in", "box-index") + "/"])
        self.assertIn("(file box.sqlite)", out)
        self.assertFalse([x for x in a if x.startswith("--delete") or x.startswith("--remove")])
        code, _, err = self.run_it("pull", "archive", "mac", "-n")      # another source still pulls its whole folder
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sent()[-2], "tessonec@100.64.0.1:")
        code, out, _ = self.run_it("list")
        self.assertIn("only the file box.sqlite", out)
        code, _, err = self.run_it("pull", "archive", "box-index", "--only", "x")
        self.assertEqual(code, 2)
        self.assertIn("no --only", err)
        for bad in ("../x", "a/b", "-x", ".ssh", "a;b"):
            self.write_routes(base + f"file archive box-index {bad}\n")
            code, _, err = self.run_it("pull", "archive", "box-index")
            self.assertEqual(code, 2, bad)
            self.assertIn("one file name", err)
        self.write_routes(base + "file archive box-index a.sqlite\nfile archive box-index b.sqlite\n")
        code, _, err = self.run_it("pull", "archive", "box-index")
        self.assertEqual(code, 2)
        self.assertIn("two 'file' lines", err)

    def test_a_root_line_allows_one_more_destination_folder(self):
        """18 Dec (Decision 97: the archive route's Mac folder moves into a robots' folder): a `root ~/FOLDER` line lets a
        source that is not add-only land under that folder, and nowhere else; bad root lines stop every pull."""
        base = ("pull archive box-index tessonec@100.64.0.2 ~/.ssh/archive-box ~/Work/transfer/archive/in/box-index\n"
                "file archive box-index box.sqlite\n")
        self.write_routes(base)
        code, _, err = self.run_it("pull", "archive", "box-index", "-n")
        self.assertEqual(code, 2)
        self.assertIn("only for a source with a keep line", err)
        self.write_routes(base + "root ~/Work/transfer   # the owner's folder\n")
        code, _, err = self.run_it("pull", "archive", "box-index", "-n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sent()[-2:], ["tessonec@100.64.0.2:box.sqlite",
                                            os.path.join(self.home, "Work", "transfer", "archive", "in", "box-index") + "/"])
        self.assertIn("--partial", self.sent())                                 # not add only: an index is replaced
        code, out, _ = self.run_it("list")
        self.assertIn("root       ~/Work/transfer", out)
        for root in ("~/Work/transfer/", "~/Work"):                             # a trailing / or a parent folder
            with self.subTest(root=root):
                self.write_routes(base + f"root {root}\n")
                code, _, err = self.run_it("pull", "archive", "box-index", "-n")
                self.assertEqual(code, 0, err)
        cases = [
            ("root ~/Work/other\n", "only for a source with a keep line"),     # a root elsewhere does not count
            ("root ~/Work/transfer/archive/in/box-index\n", "only for a source with a keep line"),   # DEST is not under it
            ("root ~/.ssh\n", "not starting with a dot"),
            ("root /tmp\n", "written ~/FOLDER"),
            ("root ~/\n", "written ~/FOLDER"),
            ("root ~/Work/../.ssh\n", "no . or .."),
            ("root ~//Work\n", "no //"),
            ("root ~/Work extra\n", "just 'root ~/FOLDER'"),
            ("root\n", "just 'root ~/FOLDER'"),
        ]
        for extra, why in cases:
            with self.subTest(extra=extra):
                if os.path.exists(self.args):
                    os.remove(self.args)
                self.write_routes(base + extra)
                code, _, err = self.run_it("pull", "archive", "box-index", "-n")
                self.assertEqual(code, 2, err)
                self.assertIn(why, err)
                self.assertFalse(os.path.exists(self.args), "rsync ran")
        self.write_routes("pull archive x tessonec@100.64.0.2 ~/.ssh/archive-box ~/Work/transfer/../../.ssh\n"
                          "root ~/Work/transfer\n")
        code, _, err = self.run_it("pull", "archive", "x", "-n")
        self.assertEqual(code, 2)
        self.assertIn("no . or ..", err)

    def test_keep_adds_only_and_may_land_in_a_named_home_folder(self):
        """17 Dec (a photo batch box to box): a keep source never touches a file that is there (--ignore-existing), keeps
        a cut file aside (--partial-dir, not --partial), and may land outside ~/Transfer and ~/Archive, in a home folder
        whose name has spaces; without keep that stays refused, and a hidden folder always is."""
        dest = "~/Photos/event-drive (Photos - Event)"
        base = (f"pull archive nas-batch tessonec@100.64.0.2 ~/.ssh/archive-box   {dest}   # the folder of the batch\n"
                "pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Transfer/archive/mac\n")
        self.write_routes(base + "keep archive nas-batch\n")
        code, out, err = self.run_it("pull", "archive", "nas-batch", "-n")
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertIn("--ignore-existing", a)
        self.assertIn("--partial-dir=.cjt-transfer-partial", a)
        self.assertNotIn("--partial", a)
        self.assertFalse([x for x in a if x.startswith("--delete") or x.startswith("--remove")])
        self.assertEqual(a[-2:], ["tessonec@100.64.0.2:",
                                  os.path.join(self.home, "Photos", "event-drive (Photos - Event)") + "/"])
        self.assertIn("(add only)", out)
        code, out, _ = self.run_it("list")
        self.assertIn("into ~/Photos/event-drive (Photos - Event)", out)
        self.assertIn("add only", out)
        code, _, err = self.run_it("pull", "archive", "mac", "-n")       # another source: as before
        self.assertEqual(code, 0, err)
        self.assertIn("--partial", self.sent())
        self.assertNotIn("--ignore-existing", self.sent())
        cases = [
            ("", "only for a source with a keep line"),                                 # no keep: refused there
            ("keep archive nas-batch\nkeep archive nas-batch\n", "two 'keep' lines"),
            ("keep archive nas-batch yes\n", "just 'keep ROUTE SOURCE'"),
        ]
        for extra, why in cases:
            with self.subTest(extra=extra):
                if os.path.exists(self.args):
                    os.remove(self.args)
                self.write_routes(base + extra)
                code, _, err = self.run_it("pull", "archive", "nas-batch", "-n")
                self.assertEqual(code, 2, err)
                self.assertIn(why, err)
                self.assertFalse(os.path.exists(self.args), "rsync ran")
        for bad, why in (("~/.ssh/x", "under ~/Transfer/"), ("~/Photos/../.ssh", "no . or .."), ("/tmp/x y", "under ~/Transfer/"),
                         ("~/a  b", "two spaces")):
            with self.subTest(bad=bad):
                self.write_routes(f"pull archive nas-batch tessonec@100.64.0.2 ~/.ssh/archive-box {bad}\n"
                                  "keep archive nas-batch\n")
                code, _, err = self.run_it("pull", "archive", "nas-batch", "-n")
                self.assertEqual(code, 2, err)
                self.assertIn(why, err)
                self.assertFalse(os.path.exists(self.args), "rsync ran")

    def test_skip_is_per_source(self):
        self.write_routes("pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Transfer/archive/mac\n"
                          "pull archive nas tessonec@100.64.0.2 ~/.ssh/archive-box ~/Transfer/archive/nas\n"
                          "exclude archive .DS_Store\n"
                          "skip archive nas @eaDir\n"
                          "skip archive nas #recycle   # DSM's bin\n"
                          "skip archive nas\n")
        code, _, err = self.run_it("pull", "archive", "nas", "-n")
        self.assertEqual(code, 0, err)
        a = self.sent()
        for p in (".DS_Store", "@eaDir", "#recycle"):
            self.assertIn("--exclude=" + p, a)
        self.assertNotIn("--exclude=", a)
        code, _, err = self.run_it("pull", "archive", "mac", "-n")
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertIn("--exclude=.DS_Store", a)
        self.assertNotIn("--exclude=@eaDir", a)                    # another source's skip does not apply

    def test_limit(self):
        self.home_routes("limit archive mac 40000\n")
        code, out, err = self.run_it("pull", "archive", "mac", "-n")
        self.assertEqual(code, 0, err)
        self.assertIn("--bwlimit=40000", self.sent())
        self.assertIn("-n", self.sent())

    def test_home_and_limit_refusals(self):
        cases = [
            ("home archive mac 10.0.0\n", "home prefix"),
            ("home archive mac 10.0.0.*\n", "home prefix"),
            ("home archive mac 10.0.0.\nhome archive mac 10.0.0.\n", "two 'home' lines"),
            ("limit archive mac 40M\n", "a limit is KiB/s"),
            ("limit archive mac 0\n", "a limit is KiB/s"),
            ("limit archive mac 1\nlimit archive mac 2\n", "two 'limit' lines"),
        ]
        for extra, why in cases:
            with self.subTest(extra=extra):
                self.write_routes("pull archive mac tessonec@100.64.0.1 ~/.ssh/archive-box ~/Transfer/archive/mac\n"
                                  + extra)
                if os.path.exists(self.args):
                    os.remove(self.args)
                code, _, err = self.run_it("pull", "archive", "mac")
                self.assertEqual(code, 2, err)
                self.assertIn(why, err)
                self.assertFalse(os.path.exists(self.args), "rsync ran")

    def test_stale_lock_is_taken_over_live_one_is_not(self):
        lock = os.path.join(self.home, ".cache", "cjt-transfer", "photos-mac.lock")
        os.makedirs(lock)
        p = subprocess.Popen(["true"])
        p.wait()                                        # a PID that is gone
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{p.pid}\n")
        code, out, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 0, err)
        self.assertIn("STALE ", out)
        self.assertFalse(os.path.exists(lock))
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{os.getpid()}\n")                 # alive
        code, _, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 2)
        self.assertIn("already running", err)
        self.assertTrue(os.path.isdir(lock))

    def test_local_address_first_then_tailscale(self):
        """Claudio, 10 Dec: at home the local address; Tailscale only when it does not answer or refuses the key."""
        self.home_routes("lan archive mac 10.0.0.23\n")
        code, out, err = self.run_it("pull", "archive", "mac")             # the local address lets the key in
        self.assertEqual(code, 0, err)
        with open(self.ssh_args) as f:
            probe = f.read().splitlines()
        self.assertEqual(probe[-1], "tessonec@10.0.0.23")
        self.assertIn("HostKeyAlias=100.64.0.1", probe)                    # the same known_hosts entry
        self.assertIn("-n", probe)
        a = self.sent()
        self.assertEqual(a[-2], "tessonec@10.0.0.23:")
        self.assertIn("-o HostKeyAlias=100.64.0.1", a[a.index("-e") + 1])
        self.assertIn("(local 10.0.0.23)", out)
        self.assertFalse(os.path.exists(self.pings))       # 14 Dec: the local login is the home check; no ping
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_SSH_CODE=255)   # no answer, or from= refuses it
        self.assertEqual(code, 0, err)
        a = self.sent()
        self.assertEqual(a[-2], "tessonec@100.64.0.1:")
        self.assertNotIn("HostKeyAlias", a[a.index("-e") + 1])
        self.assertIn("(Tailscale 100.64.0.1: 10.0.0.23 did not let the key in or did not answer)", out)
        code, out, _ = self.run_it("list")
        self.assertEqual(code, 0)
        self.assertIn("local 10.0.0.23 first", out)
        os.remove(self.ssh_args)
        self.write_routes("pull photos mac tessonec@100.64.0.1 ~/.ssh/photos-box ~/Transfer/photos\n")
        code, _, err = self.run_it("pull", "photos", "mac")                # no lan line: no test login at all
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.ssh_args))
        for bad in ("lan photos mac 10.0.0\n", "lan photos mac host.lan\n",
                    "lan photos mac 10.0.0.1\nlan photos mac 10.0.0.2\n"):
            with self.subTest(lan=bad):
                self.write_routes("pull photos mac tessonec@100.64.0.1 ~/.ssh/photos-box ~/Transfer/photos\n" + bad)
                code, _, err = self.run_it("pull", "photos", "mac")
                self.assertEqual(code, 2, err)
                self.assertFalse(os.path.exists(self.ssh_args), "the test login ran")

    def test_home_by_the_local_login_when_tailscale_is_down(self):
        """Claudio, 14 Dec: a VPN on the source stops Tailscale; the home network still works, so the pull must run."""
        self.home_routes("lan archive mac 10.0.0.23\n")
        for where in ("timeout", "derp"):
            with self.subTest(where=where):
                self.set_where(where)
                code, out, err = self.run_it("pull", "archive", "mac")
                self.assertEqual(code, 0, err)
                self.assertIn("(home only)", out)
                self.assertIn("(local 10.0.0.23)", out)
                self.assertEqual(self.sent()[-2], "tessonec@10.0.0.23:")
                self.assertFalse(os.path.exists(self.pings))
                code, out, _ = self.run_it("home", "archive", "mac")
                self.assertEqual(code, 0)
                self.assertIn("home: 10.0.0.23 lets the key in", out)
        # neither the local login nor a direct pong: away, and the line names both
        os.remove(self.args)
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_SSH_CODE=255)
        self.assertEqual(code, 75, err)
        self.assertIn("no login at 10.0.0.23 and no direct pong via 10.0.0.*", out)
        self.assertFalse(os.path.exists(self.args), "rsync ran away from home")
        code, out, _ = self.run_it("home", "archive", "mac", FAKE_SSH_CODE=255)
        self.assertEqual(code, 75)
        self.assertIn("no login at 10.0.0.23 and no direct pong", out)
        # no local login but a direct pong: over Tailscale, as before
        self.set_where("home")
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_SSH_CODE=255)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sent()[-2], "tessonec@100.64.0.1:")

    def test_a_lan_address_outside_the_home_prefix_is_no_proof_of_home(self):
        self.home_routes("lan archive mac 10.9.9.9\n")
        self.set_where("derp")
        code, out, err = self.run_it("pull", "archive", "mac")             # it lets the key in, but it is not home
        self.assertEqual(code, 75, err)
        self.assertFalse(os.path.exists(self.args), "rsync ran away from home")
        code, _, _ = self.run_it("home", "archive", "mac")
        self.assertEqual(code, 75)
        self.set_where("home")
        code, out, err = self.run_it("pull", "archive", "mac")             # home by the pong; the copy still goes local
        self.assertEqual(code, 0, err)
        self.assertIn("(local 10.9.9.9)", out)

    def test_a_local_copy_goes_on_without_tailscale_and_stops_when_the_source_leaves(self):
        self.home_routes("lan archive mac 10.0.0.23\n")
        self.set_where("timeout")
        t = time.time()                                    # the checks during the copy pass by the local login
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_RSYNC_SLEEP=7, CJT_TRANSFER_CHECK_EVERY=2)
        self.assertEqual(code, 0, err)
        self.assertNotIn("AWAY", out)
        self.assertGreater(time.time() - t, 6)
        self.assertFalse(os.path.exists(self.pings))
        os.remove(self.ssh_calls)
        t = time.time()                                    # start, one check, then no answer and no pong
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_RSYNC_SLEEP=40, CJT_TRANSFER_CHECK_EVERY=2,
                                     FAKE_SSH_SEQ="1 1 255")
        self.assertLess(time.time() - t, 30, "the copy was not stopped")
        self.assertEqual(code, 75, err)
        self.assertIn("left the home network", out)
        os.remove(self.ssh_calls)
        self.set_where("home")                             # the local login fails once, the pong still says home
        code, out, err = self.run_it("pull", "archive", "mac", FAKE_RSYNC_SLEEP=7, CJT_TRANSFER_CHECK_EVERY=2,
                                     FAKE_SSH_SEQ="1 255")
        self.assertEqual(code, 0, err)
        self.assertNotIn("AWAY", out)

    def test_a_route_twice_is_refused(self):
        self.write_routes("pull photos mac tessonec@100.64.0.1 ~/.ssh/photos-box ~/Transfer/photos\n" * 2)
        code, _, err = self.run_it("pull", "photos", "mac")
        self.assertEqual(code, 2)
        self.assertIn("twice", err)


if __name__ == "__main__":
    unittest.main()
