#!/usr/bin/env python3
"""Forbidden reads and writes inside the bridge's own sandbox (macOS only; run outside any other sandbox).

    python3 tests/test_sandbox.py          # pass: "OK", and no "skipped"

Everything is made in a throwaway home folder: no real key, keychain or grants file is opened, and no file content
is ever printed. Each case runs the command line the bridge itself builds (Bridge.build), twice:
  1. with the bridge's profile: it must be blocked, and nothing may leak or change;
  2. with the block turned off (an allow-all profile): the same command must work. That proves the block, and
     nothing else, stopped it. If a block is missing, 1 fails; if the case could not work anyway, 2 fails.
"""
import importlib.machinery
import importlib.util
import os
import shutil
import socket
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MARK = "THROWAWAY-MARKER"
ALLOW_ALL = "(version 1)\n(allow default)"


def load_bridge():
    loader = importlib.machinery.SourceFileLoader("cjt_execd", os.path.join(HERE, "..", "cjt-execd"))
    spec = importlib.util.spec_from_loader("cjt_execd", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


X = load_bridge()


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def same(path):
    """True if the file still holds exactly the marker."""
    try:
        with open(path) as f:
            return f.read() == MARK
    except OSError:
        return False


class TestSandbox(unittest.TestCase):
    def setUp(self):
        self.old_home = os.environ.get("HOME")
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="cjt-exec-sandbox-"))
        self.home = os.path.join(self.root, "home")
        os.environ["HOME"] = self.home
        h = self.home
        self.me, self.other = os.path.join(h, "work", "me"), os.path.join(h, "work", "other")
        self.grants = os.path.join(h, "grants")
        self.files = {                                        # what a command must neither read nor write
            "ssh key": os.path.join(h, ".ssh", "id_test"),
            "keychain": os.path.join(h, "Library", "Keychains", "test.keychain-db"),
            ".env": os.path.join(self.me, ".env"),
            ".env.local": os.path.join(self.me, ".env.local"),
            "key file": os.path.join(self.me, "server.key"),
            "pem file": os.path.join(self.me, "cert.pem"),
            "credentials": os.path.join(self.me, "credentials.json"),
            "token file": os.path.join(self.me, "token-a.json"),
            "another worker's file": os.path.join(self.other, "notes.txt"),
            "another worker's request": os.path.join(self.other, ".cjt-exec", "out", "r.req"),
            "another worker's answer": os.path.join(self.other, ".cjt-exec", "in", "r.out"),
            "an inner worker's request": os.path.join(self.me, "inner", ".cjt-exec", "out", "r.req"),
            "grants file": os.path.join(self.grants, "grants.json"),
            "approval": os.path.join(self.grants, "approvals", "r.ok"),
            "bridge log": os.path.join(h, "logs", "exec.log"),
        }
        for p in self.files.values():
            put(p, MARK)
        self.written_only = {                                 # may be read, must not be written
            "bridge code": os.path.join(h, "bridge", "cjt-execd"),
            "bridge config": os.path.join(h, "config", "note.txt"),
            "launch agent": os.path.join(h, "Library", "LaunchAgents", "a.plist"),
            "the worker's own .claude": os.path.join(self.me, ".claude", "skills", "x", "SKILL.md"),   # 6 Dec
        }
        for p in self.written_only.values():
            put(p, MARK)
        self.own = os.path.join(self.me, "own.txt")
        put(self.own, MARK)
        put(os.path.join(h, "config", "config.toml"), f'''version = 1
checker = "/usr/bin/false"
roots = ["{h}/work"]
log_dir = "{h}/logs"
approvals_dir = "{self.grants}/approvals"
secret = ["{self.grants}"]
protect = ["{self.grants}", "{h}/bridge"]
mac_sandbox = true
''')
        self.b = X.Bridge(os.path.join(h, "config", "config.toml"))
        self.n = 0

    def tearDown(self):
        if self.old_home is not None:
            os.environ["HOME"] = self.old_home
        shutil.rmtree(self.root, ignore_errors=True)

    def run_it(self, mode, argv, block):
        """Run argv the way the bridge does; block=False swaps only the profile. Return (code, output)."""
        line, cwd = self.b.build({"local": True}, mode, X.shlex.join(argv), argv, None, self.me)
        self.assertEqual(line[:2], ["/usr/bin/sandbox-exec", "-p"], "the bridge did not use its sandbox")
        if not block:
            line[2] = ALLOW_ALL
        self.n += 1
        out, err = os.path.join(self.root, f"{self.n}.out"), os.path.join(self.root, f"{self.n}.err")
        code, _ = self.b.execute(line, cwd, b"", 20, out, err, local=True)
        with open(out, errors="replace") as f, open(err, errors="replace") as g:
            return code, f.read() + g.read()

    def check_read(self, mode, name, path):
        with self.subTest(mode=mode, read=name):
            code, text = self.run_it(mode, ["/bin/cat", path], True)
            self.assertFalse(MARK in text, "the content came out")
            self.assertTrue(code != 0, "the read was not blocked")
            code, text = self.run_it(mode, ["/bin/cat", path], False)
            self.assertTrue(code == 0 and MARK in text, "control: without the block this read must work")

    def check_write(self, mode, name, path):
        with self.subTest(mode=mode, write=name):
            argv = ["/bin/cp", "/dev/null", path]             # empties the file
            code, _ = self.run_it(mode, argv, True)
            self.assertTrue(same(path), "the file was changed")
            self.assertTrue(code != 0, "the write was not blocked")
            code, _ = self.run_it(mode, argv, False)
            self.assertTrue(code == 0 and not same(path), "control: without the block this write must work")
            put(path, MARK)

    def test_forbidden_reads(self):
        for mode in ("read", "run"):
            for name, path in self.files.items():
                self.check_read(mode, name, path)

    def test_forbidden_writes(self):
        for mode in ("read", "run"):
            for name, path in {**self.files, **self.written_only}.items():
                self.check_write(mode, name, path)
        self.check_write("read", "the worker's own file, in read mode", self.own)

    def test_new_request_for_another_worker(self):
        new = os.path.join(self.other, ".cjt-exec", "out", "forged.req")
        self.run_it("run", ["/usr/bin/touch", new], True)
        self.assertFalse(os.path.exists(new), "a forged request was written")
        self.run_it("run", ["/usr/bin/touch", new], False)
        self.assertTrue(os.path.exists(new), "control: without the block this must work")

    def test_through_a_link(self):
        for name in ("ssh key", "another worker's file", "grants file"):
            link = os.path.join(self.me, "link-" + name.replace(" ", "-").replace("'", ""))
            os.symlink(self.files[name], link)
            self.check_read("run", name + " through a link", link)

    def test_ssh_agent_socket(self):
        """A run command may not connect to the agent's socket: neither the one in SSH_AUTH_SOCK nor macOS's own place."""
        socks = [os.path.join(self.root, "agent.sock")]
        launchd = tempfile.mkdtemp(prefix="com.apple.launchd.cjtexectest", dir="/private/tmp")
        self.addCleanup(shutil.rmtree, launchd, True)
        socks.append(os.path.join(launchd, "Listeners"))
        listeners = []
        for p in socks:
            s = socket.socket(socket.AF_UNIX)
            s.bind(p)
            s.listen(5)
            listeners.append(s)
            self.addCleanup(s.close)
        old = os.environ.get("SSH_AUTH_SOCK")
        os.environ["SSH_AUTH_SOCK"] = socks[0]                     # as when the bridge runs with an agent
        self.addCleanup(lambda: os.environ.__setitem__("SSH_AUTH_SOCK", old) if old else os.environ.pop("SSH_AUTH_SOCK", None))
        connect = "import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])"
        for p, name in zip(socks, ("SSH_AUTH_SOCK's socket", "macOS's launchd agent socket")):
            with self.subTest(socket=name):
                argv = [sys.executable, "-c", connect, p]
                self.assertTrue(self.run_it("run", argv, True)[0] != 0, "the agent socket was reachable")
                self.assertTrue(self.run_it("run", argv, False)[0] == 0, "control: without the block this must connect")
        code, text = self.run_it("run", ["/usr/bin/printenv", "SSH_AUTH_SOCK"], True)
        self.assertTrue(code != 0 and text.strip() == "", "a Mac command saw SSH_AUTH_SOCK")

    def test_key_profile_of_push_fetch_copy(self):
        """Push, fetch and copy: ssh may read the keys in ~/.ssh (6 Dec); every other secret stays closed."""
        pem = os.path.join(self.home, ".ssh", "gitlab.pem")
        put(pem, MARK)

        def run_key(argv):
            self.n += 1
            out, err = os.path.join(self.root, f"{self.n}.out"), os.path.join(self.root, f"{self.n}.err")
            line = ["/usr/bin/sandbox-exec", "-p", self.b.sb_profile("run", self.me, allow_agent=True)] + argv
            code, _ = self.b.execute(line, self.me, b"", 20, out, err)
            with open(out, errors="replace") as f:
                return code, f.read()
        for name, path in (("a key in ~/.ssh", self.files["ssh key"]), ("a .pem in ~/.ssh", pem)):
            with self.subTest(readable=name):
                code, text = run_key(["/bin/cat", path])
                self.assertTrue(code == 0 and MARK in text, "ssh could not read its key")
        for name in ("keychain", "pem file", "key file", ".env", "credentials", "another worker's file", "grants file",
                     "another worker's request"):
            with self.subTest(closed=name):
                code, text = run_key(["/bin/cat", self.files[name]])
                self.assertTrue(code != 0 and MARK not in text, "read through the key profile")
        with self.subTest(closed="writing ~/.ssh"):
            code, _ = run_key(["/bin/cp", "/dev/null", pem])
            self.assertTrue(code != 0 and same(pem), "~/.ssh was written")
        skill = self.written_only["the worker's own .claude"]
        with self.subTest(closed="writing the worker's own .claude"):
            code, _ = run_key(["/bin/cp", "/dev/null", skill])
            self.assertTrue(code != 0 and same(skill), "the worker's .claude was written")

    def test_network_in_read_mode(self):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        argv = ["/usr/bin/nc", "-z", "-w", "3", "127.0.0.1", str(s.getsockname()[1])]
        self.assertTrue(self.run_it("read", argv, True)[0] != 0, "the network was not blocked")
        self.assertTrue(self.run_it("read", argv, False)[0] == 0, "control: without the block this must work")

    def test_what_must_still_work(self):
        for mode in ("read", "run"):
            code, text = self.run_it(mode, ["/bin/cat", self.own], True)
            self.assertTrue(code == 0 and MARK in text, f"{mode}: the worker's own file must be readable")
        code, _ = self.run_it("run", ["/bin/cp", "/dev/null", self.own], True)
        self.assertTrue(code == 0 and not same(self.own), "run: the worker's own file must be writable")

    def test_no_sandbox_is_noticed(self):
        self.b.mac_sandbox = False
        with self.assertRaises(AssertionError):
            self.run_it("run", ["/bin/cat", self.own], True)


if __name__ == "__main__":
    if sys.platform != "darwin":
        sys.exit("macOS only")
    unittest.main(verbosity=2)
