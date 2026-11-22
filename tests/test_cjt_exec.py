#!/usr/bin/env python3
"""Tests for cjt-exec (worker script) and cjt-execd (bridge), in a temporary folder only.

The checker (owner / may-exec / hosts), ssh and the host's guard are fakes; nothing leaves the machine.
The Mac's own sandbox (sandbox-exec) is switched off here: run with CJT_EXEC_TEST_SANDBOX=1 to test it too.

    python3 tests/test_cjt_exec.py
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT = os.path.join(HERE, "..", "cjt-exec")
BRIDGE = os.path.join(HERE, "..", "cjt-execd")


def load_bridge():
    loader = importlib.machinery.SourceFileLoader("cjt_execd", BRIDGE)
    spec = importlib.util.spec_from_loader("cjt_execd", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


X = load_bridge()


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


def get(path):
    with open(path) as f:
        return f.read()

FAKE_CHECKER = """#!{py}
import json, os, sys
kit = json.load(open(os.environ["FAKE_KIT"]))
op = sys.argv[1]
if op == "owner":
    path = os.path.realpath(sys.argv[2])
    best = ""
    for folder in kit["owners"]:
        f = os.path.realpath(folder)
        if (path == f or path.startswith(f + "/")) and len(f) > len(best):
            best = f
    if not best:
        sys.exit(print("no owner: no roster folder holds the path", file=sys.stderr) or 1)
    print(kit["owners"][next(k for k in kit["owners"] if os.path.realpath(k) == best)])
elif op == "may-exec":
    w, h, m = sys.argv[2], sys.argv[3], sys.argv[4]
    g = kit["grants"].get(w, {{}}).get(h)
    if g == "run" or (g == "read" and m == "read"):
        sys.exit(0)
    sys.exit(print(f"no grant: {{w}} {{h}} {{m}}", file=sys.stderr) or 1)
elif op == "hosts":
    print(json.dumps({{"worker": sys.argv[2], "hosts": kit["grants"].get(sys.argv[2], {{}})}}))
"""

FAKE_SSH = """#!/bin/sh
# fake ssh: record the call, then run the remote command here
printf '%s\\n' "$@" > "$FAKE_SSH_LOG"
while [ "$1" != -- ]; do shift; done; shift
exec /bin/sh -c "$1"
"""

FAKE_GUARD = """#!/bin/sh
# fake guard.sh: record, then run what follows --
echo "GUARD $*" >> "$FAKE_GUARD_LOG"
while [ "$1" != -- ]; do shift; done; shift
exec "$@"
"""


class Env:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="cjt-exec-test-")
        r = self.root
        self.bin = os.path.join(r, "bin")
        os.makedirs(self.bin)
        self.w1 = os.path.join(r, "work", "w1")           # a worker with a read grant on mac
        self.w2 = os.path.join(r, "work", "w2")           # a worker with run grants
        self.nobody = os.path.join(r, "work", "nobody")   # a folder with no roster row
        self.nogrant = os.path.join(r, "work", "w3")      # a worker without grants
        for d in (self.w1, self.w2, self.nobody, self.nogrant):
            os.makedirs(d)
            open(os.path.join(d, "CLAUDE.md"), "w").close()
        put(os.path.join(self.w1, "hello.txt"), "hello\n")
        self.secret = os.path.join(r, "secret.txt")
        put(self.secret, "TOP-SECRET\n")
        self.kit = os.path.join(r, "kit.json")
        put(self.kit, json.dumps({"owners": {self.w1: "w1", self.w2: "w2", self.nogrant: "w3"},
                                  "grants": {"w1": {"mac": "read"},
                                             "w2": {"mac": "run", "srv1": "run", "srv1.long": "run",
                                                    "srv2": "run", "srv3": "run"},
                                             "cloud:chat1": {"srv1": "run", "mac": "run"}}}))
        for name in ("chat1", "chat2"):                   # chat2 has a folder but no key
            for d in ("out", "in"):
                os.makedirs(os.path.join(r, "cloud", name, d))
        os.makedirs(os.path.join(r, "keys"))
        self.cloud_key = "k" * 40
        put(os.path.join(r, "keys", "chat1"), self.cloud_key + "\n")
        self._script("checker", FAKE_CHECKER.format(py=sys.executable))
        self._script("ssh", FAKE_SSH)
        self.guard = self._script("guard.sh", FAKE_GUARD)
        self.remote = os.path.join(r, "remote.toml")
        put(self.remote, textwrap.dedent(f"""\
            format = "bdlt-remote/1"
            [hosts.srv1]
            aliases = ["srv1.long"]
            ssh = "srv1.example"
            wrapper = ["{self.guard}", "-c", "8", "-l", "guard.log", "--"]
            [hosts.srv1.limits]
            time_cap = "30min"
            concurrent = 1
            [hosts.srv2]
            ssh = "srv2.example"
            enabled = false
            wrapper = ["{self.guard}", "--"]
            [hosts.srv3]
            ssh = "srv3.example"
            """))
        self.logs = os.path.join(r, "logs")
        self.approvals = os.path.join(r, "approvals")
        self.messages = os.path.join(r, "messages")
        os.makedirs(self.approvals)
        os.makedirs(self.messages)
        self.config = os.path.join(r, "config", "config.toml")
        os.makedirs(os.path.dirname(self.config))
        sandbox = os.environ.get("CJT_EXEC_TEST_SANDBOX") == "1"
        put(self.config, textwrap.dedent(f"""\
            version = 1
            checker = "{self.bin}/checker"
            checker_env = {{ FAKE_KIT = "{self.kit}" }}
            roots = ["{os.path.join(r, 'work')}"]
            remote_toml = "{self.remote}"
            log_dir = "{self.logs}"
            approvals_dir = "{self.approvals}"
            messages_dir = "{self.messages}"
            ssh = "{self.bin}/ssh"
            remote_shell = "sh"
            mac_sandbox = {"true" if sandbox else "false"}
            poll_seconds = 0.05
            cloud_root = "{os.path.join(r, 'cloud')}"
            cloud_keys_dir = "{os.path.join(r, 'keys')}"
            cloud_settle_seconds = 0
            [[hold]]
            program = "tool"
            sub = ["build", "update"]
            [[hold]]
            program = "loop.sh"
            [[hold]]
            stop = ["tool", "node"]
            """))
        self.ssh_log = os.path.join(r, "ssh.log")
        self.guard_log = os.path.join(r, "guard.log")
        os.environ["FAKE_SSH_LOG"] = self.ssh_log
        os.environ["FAKE_GUARD_LOG"] = self.guard_log

    def _script(self, name, text):
        p = os.path.join(self.bin, name)
        put(p, text)
        os.chmod(p, 0o755)
        return p

    def bridge_once(self):
        subprocess.run([sys.executable, BRIDGE, "--config", self.config, "--once"], check=True)

    def client(self, folder, *args, stdin=None, approve=None):
        """Run the worker script while the bridge handles what it leaves; return (code, out, err)."""
        env = dict(os.environ, CJT_EXEC_DIR=folder, CJT_EXEC_POLL="0.05")
        p = subprocess.Popen(["sh", CLIENT, *args], env=env, stdin=subprocess.PIPE if stdin is not None
                             else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if stdin is not None:
            p.stdin.write(stdin)
            p.stdin.close()
            p.stdin = None             # communicate() below must not touch it again
        for _ in range(200):
            if p.poll() is not None:
                break
            self.bridge_once()
            time.sleep(0.05)
        out, err = p.communicate(timeout=10)
        return p.returncode, out, err.decode()

    def cloud(self, name, rid, host, cmd, key=None, when=None, stdin=b"", bad_sig=False):
        """Leave a signed cloud request the way a chat would, let the bridge run once, return (done, out)."""
        import base64, datetime as dt, hashlib, hmac
        t = when or dt.datetime.now(dt.timezone.utc)
        body = f"v=1\nid={rid}\ntime={t:%Y-%m-%dT%H:%M:%SZ}\nhost={host}\n"
        if stdin:
            body += f"stdin_b64={base64.b64encode(stdin).decode()}\n"
        body = (body + "\n" + cmd + "\n").encode()
        sig = hmac.new((key or self.cloud_key).encode(), body, hashlib.sha256).hexdigest()
        if bad_sig:
            sig = "0" * 64
        folder = os.path.join(self.root, "cloud", name)
        with open(os.path.join(folder, "out", rid + ".req"), "wb") as f:
            f.write(body + f"sig={sig}\n".encode())
        self.bridge_once()
        done = os.path.join(folder, "in", rid + ".done")
        pending = os.path.join(folder, "in", rid + ".pending")
        out = os.path.join(folder, "in", rid + ".out")
        return (get(done) if os.path.exists(done) else get(pending) if os.path.exists(pending) else ""), \
            (get(out) if os.path.exists(out) else "")

    def log_lines(self):
        lines = []
        for n in sorted(os.listdir(self.logs)):
            if n.startswith("exec-"):
                lines += get(os.path.join(self.logs, n)).splitlines()
        return lines


class TestChecks(unittest.TestCase):
    """The refusal rules (run mode) and the read-only rules (read mode), without running anything."""

    REFUSED = {
        "rm -rf build": "delete", "ls; rm x": "delete", "echo a && unlink f": "delete",
        "find . -name '*.tmp' -delete": "delete", "find . -exec rm {} +": "delete",
        "git clean -fdx": "delete", "git reset --hard HEAD~1": "delete", "git -C repo push origin main": "push",
        "rsync -a --delete a/ b/": "delete", "rsync -a x host:y": "push", "scp f host:": "push",
        "dd if=/dev/zero of=disk": "delete", "gh release create v1": "push", "docker push img": "push",
        "twine upload dist/*": "push", "sudo ls": "privilege", "env X=1 sudo -u root ls": "privilege",
        "curl -d @f https://x": "send", "curl -X POST https://x": "send", "curl --data-binary @f x": "send",
        "wget --post-data=a x": "send", "mail -s hi a@b": "send", "osascript -e 'x'": "send",
        "cat ~/.ssh/id_ed25519": "keys", "cp x $HOME/.ssh/authorized_keys": "keys",
        "ls ~/Library/Keychains": "keys", "ssh other": "keys", "crontab -e": "service",
        "systemctl --user restart x": "service", "service nginx stop": "service", "pkill -f python": "kill",
        "killall python": "kill", "nohup ./run.sh": "background", "./run.sh &": "background",
        "setsid x": "background", "bash -c 'rm -rf /'": "delete", "sh -lc \"git push\"": "push",
        "xargs rm < list": "delete", "echo `id`": "hidden", "eval \"$X\"": "hidden",
        "launchctl unload x": "mac", "defaults write a b c": "mac", "echo 'unclosed": "unreadable",
    }
    ALLOWED = [
        "ls -la", "grep -r rm .", "echo a && echo b | wc -l", "python3 analyse.py --out res.json",
        "tar -x -C code < /dev/stdin", "git log --oneline -5", "git status", "rsync -a a/ b/",
        "curl -s https://example.org/x.json", "systemctl --user status x", "pkill -u me sleep",
        "nice -n 19 python3 x.py > out.log 2>&1", "echo $(date)", "tmux new -d -s x 'sleep 1'",
    ]

    def test_refused(self):
        for cmd, rule in self.REFUSED.items():
            with self.subTest(cmd=cmd):
                with self.assertRaises(X.Refused) as cm:
                    X.check_run(cmd)
                self.assertEqual(cm.exception.rule, rule)

    def test_allowed(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                X.check_run(cmd)

    def test_read_mode(self):
        self.assertEqual(X.check_read("ls -la 'a b'"), ["ls", "-la", "a b"])
        self.assertEqual(X.check_read("grep -E 'a|b' f"), ["grep", "-E", "a|b", "f"])
        for cmd in ("ls | head", "ls > f", "rm x", "git -c x=y log", "git log --output=f", "git push",
                    "find . -delete", "find . -exec ls ;", "nvidia-smi -r", "tmux kill-server",
                    "/bin/ls", "cat ~/.ssh/id_rsa", "python3 x.py"):
            with self.subTest(cmd=cmd):
                with self.assertRaises(X.Refused):
                    X.check_read(cmd)

    def test_holds(self):
        h = X.Holds([{"program": "tool", "sub": ["build", "update"]}, {"program": "loop.sh"},
                     {"stop": ["tool", "node"]}])
        held = ["tool build x", "tool --chain a update", "nice -n 19 tool build", "./loop.sh", "bin/loop.sh -v",
                "bash -c 'tool update'", "echo a && tool build", "pkill -u me tool-x", "kill $(pgrep node)",
                "tmux kill-session -t tool-1", "screen -S node-a -X quit", "find . -exec tool build {} +"]
        free = ["tool info 1", "tool explain x", "loop.shx", "tmux kill-session -t other", "pkill -u me sleep",
                "tmux ls", "grep tool log.txt", "tail -f node.log"]
        for cmd in held:
            with self.subTest(held=cmd):
                with self.assertRaises(X.Refused) as cm:
                    X.check_run(cmd, holds=h)
                self.assertEqual(cm.exception.rule, "hold")
        for cmd in free:
            with self.subTest(free=cmd):
                X.check_run(cmd, holds=h)

    def test_durations(self):
        self.assertEqual([X.parse_duration(t) for t in ("90", "90s", "10m", "30min", "2h", "1 h")],
                         [90, 90, 600, 1800, 7200, 3600])


class TestBridge(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def tearDown(self):
        shutil.rmtree(self.e.root, ignore_errors=True)

    def test_mac_read_mode(self):
        code, out, err = self.e.client(self.e.w1, "mac", "ls")
        self.assertEqual(code, 0, err)
        self.assertIn(b"hello.txt", out)
        code, out, err = self.e.client(self.e.w1, "mac", "cat hello.txt")
        self.assertEqual((code, out), (0, b"hello\n"), err)
        self.assertTrue(any(re.search(r"\tw1\tmac\tread\tgranted read; owner \d+\.\d s\t0\t", l)
                            for l in self.e.log_lines()))

    def test_read_mode_refusals(self):
        for cmd in ("ls | head", "rm hello.txt", "sh -c ls"):
            with self.subTest(cmd=cmd):
                code, _, err = self.e.client(self.e.w1, "mac", cmd)
                self.assertEqual(code, 126, err)
        self.assertTrue(os.path.exists(os.path.join(self.e.w1, "hello.txt")))

    def test_exit_code_and_stdin_pass_through(self):
        code, _, _ = self.e.client(self.e.w2, "-n", "mac", "exit 3")
        self.assertEqual(code, 3)
        blob = bytes(range(256)) * 1000
        code, out, err = self.e.client(self.e.w2, "mac", "cat", stdin=blob)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, blob)

    def test_output_file(self):
        code, out, err = self.e.client(self.e.w2, "-n", "-o", "res.json", "mac", "echo '{\"a\": 1}'")
        self.assertEqual((code, out), (0, b""), err)
        self.assertEqual(get(os.path.join(self.e.w2, ".cjt-exec", "in", "res.json")), '{"a": 1}\n')

    def test_timeout(self):
        t = time.time()
        code, _, err = self.e.client(self.e.w2, "-n", "-t", "1s", "mac", "sleep 30")
        self.assertEqual(code, 124, err)
        self.assertLess(time.time() - t, 20)

    def test_who_and_grant(self):
        code, _, err = self.e.client(self.e.nobody, "mac", "ls")
        self.assertEqual(code, 126)
        self.assertIn("who", err)
        code, _, err = self.e.client(self.e.nogrant, "mac", "ls")
        self.assertEqual(code, 126)
        self.assertIn("grant", err)
        code, _, err = self.e.client(self.e.w1, "srv1", "ls")
        self.assertEqual(code, 126)

    def test_cloud_chat(self):
        import datetime as dt
        e = self.e
        done, out = e.cloud("chat1", "20261122T090000Z-1-aaaa", "srv1", "echo from the cloud; cat", stdin=b"in\n")
        self.assertIn("status=ok", done)
        self.assertEqual(out, "from the cloud\nin\n")
        self.assertTrue(any("\tcloud:chat1\tsrv1\trun\t" in l for l in e.log_lines()))
        cases = [  # (name, rid, host, command, extra) -> the reason expected in the answer
            ("chat1", "20261122T090000Z-2-aaaa", "srv1", "echo x", {"bad_sig": True}, "wrong signature"),
            ("chat1", "20261122T090000Z-3-aaaa", "srv1", "echo x",
             {"when": dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)}, "replay"),
            ("chat1", "20261122T090000Z-4-aaaa", "mac", "ls", {}, "never run commands on the Mac"),
            ("chat2", "20261122T090000Z-5-aaaa", "srv1", "echo x", {}, "no key"),
            ("chat1", "20261122T090000Z-6-aaaa", "srv1", "echo x", {"key": "wrong" * 8}, "wrong signature"),
        ]
        for name, rid, host, cmd, extra, reason in cases:
            with self.subTest(reason=reason):
                done, out = e.cloud(name, rid, host, cmd, **extra)
                self.assertIn("status=refused", done)
                self.assertIn(reason, done)
                self.assertEqual(out, "")
        done, _ = e.cloud("chat1", "20261122T090000Z-7-aaaa", "srv1", "tool build x")   # held: to the owner
        self.assertIn("status=pending", done)
        done, out = e.cloud("chat1", "20261122T090000Z-1-aaaa", "srv1", "echo again")   # a reused id
        self.assertIn("status=ok", done)                     # the first answer stays as it was
        self.assertEqual(out, "from the cloud\nin\n")
        self.assertTrue(any("seen before" in l for l in e.log_lines()))

    def test_held_command_goes_to_the_owner(self):
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", "tool build all")
        self.assertEqual(code, 76, err)
        self.assertIn("hold", err)
        self.assertFalse(os.path.exists(self.e.ssh_log))          # nothing reached the server
        self.assertTrue(any("PENDING hold" in l for l in self.e.log_lines()))

    def test_refused_goes_to_the_owner_and_runs_once_approved(self):
        victim = os.path.join(self.e.w2, "old.txt")
        put(victim, "x")
        code, _, err = self.e.client(self.e.w2, "-n", "mac", "rm old.txt")
        self.assertEqual(code, 76, err)
        self.assertTrue(os.path.exists(victim))
        msgs = os.listdir(self.e.messages)
        self.assertEqual(len(msgs), 1)
        text = get(os.path.join(self.e.messages, msgs[0]))
        self.assertIn("rm old.txt", text)
        rid = [n for n in os.listdir(os.path.join(self.e.w2, ".cjt-exec", "in")) if n.endswith(".pending")][0][:-8]
        self.e.bridge_once()                                   # no approval yet: nothing happens
        self.assertTrue(os.path.exists(victim))
        put(os.path.join(self.e.approvals, rid + ".ok"), "approver\n")
        code, _, err = self.e.client(self.e.w2, "wait", rid)
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(victim))
        self.assertTrue(any("APPROVED approver" in l for l in self.e.log_lines()))
        os.makedirs(os.path.join(self.e.w2, "again"))
        self.e.bridge_once()                                   # approved once only
        self.assertEqual(len([l for l in self.e.log_lines() if "APPROVED" in l]), 1)

    def test_server_through_wrapper(self):
        code, out, err = self.e.client(self.e.w2, "-n", "srv1", "echo \"it's $((6*7))\"; exit 5")
        self.assertEqual(code, 5, err)
        self.assertEqual(out, b"it's 42\n")
        ssh_args = get(self.e.ssh_log).splitlines()
        self.assertIn("srv1.example", ssh_args)
        self.assertIn("BatchMode=yes", ssh_args)
        self.assertIn("-c 8 -l guard.log --", get(self.e.guard_log))

    def test_alias_finds_the_same_section(self):
        code, out, err = self.e.client(self.e.w2, "-n", "srv1.long", "echo via alias")
        self.assertEqual((code, out), (0, b"via alias\n"), err)
        self.assertIn("srv1.example", get(self.e.ssh_log).splitlines())   # same ssh alias and wrapper
        self.assertIn("-c 8 -l guard.log --", get(self.e.guard_log))
        put(self.e.remote, get(self.e.remote).replace('[hosts.srv3]', '[hosts.srv3]\naliases = ["srv1.long"]'))
        code, _, err = self.e.client(self.e.w2, "-n", "srv1.long", "echo x")
        self.assertEqual(code, 126)                                      # one name in two sections: refused
        self.assertIn("two sections", err)

    def test_disabled_host_and_host_without_wrapper(self):
        code, _, err = self.e.client(self.e.w2, "-n", "srv2", "ls")
        self.assertEqual(code, 126)
        self.assertIn("enabled = false", err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv3", "uptime; ls")
        self.assertEqual(code, 126)
        self.assertIn("no wrapper", err)
        code, out, err = self.e.client(self.e.w2, "-n", "srv3", "echo read-only-here")   # run grant, no wrapper
        self.assertEqual((code, out), (0, b"read-only-here\n"), err)                       # -> read commands only
        self.assertTrue(any("read only here" in l for l in self.e.log_lines()))

    def test_links_are_not_followed(self):
        # stdin given as a link to a file outside the folder: refused, the file is never read
        spool = os.path.join(self.e.w2, ".cjt-exec")
        os.makedirs(os.path.join(spool, "out"))
        os.makedirs(os.path.join(spool, "in"))
        rid = "20261121T000000Z-1-abcd"
        put(os.path.join(spool, "out", rid + ".cmd"), "cat")
        os.symlink(self.e.secret, os.path.join(spool, "out", rid + ".in"))
        put(os.path.join(spool, "out", rid + ".req"), "v=1\nop=run\nhost=mac\nstdin=1\n")
        self.e.bridge_once()
        done = get(os.path.join(spool, "in", rid + ".done"))
        self.assertIn("status=refused", done)
        self.assertFalse(os.path.exists(os.path.join(spool, "in", rid + ".out")))
        # a hard link to the secret: refused too
        rid2 = "20261121T000000Z-2-abcd"
        put(os.path.join(spool, "out", rid2 + ".cmd"), "cat")
        os.link(self.e.secret, os.path.join(spool, "out", rid2 + ".in"))
        put(os.path.join(spool, "out", rid2 + ".req"), "v=1\nop=run\nhost=mac\nstdin=1\n")
        self.e.bridge_once()
        self.assertIn("status=refused", get(os.path.join(spool, "in", rid2 + ".done")))
        # the answer folder as a link elsewhere: the bridge writes nothing there
        elsewhere = os.path.join(self.e.root, "elsewhere")
        os.makedirs(elsewhere)
        shutil.rmtree(os.path.join(spool, "in"))
        os.symlink(elsewhere, os.path.join(spool, "in"))
        rid3 = "20261121T000000Z-3-abcd"
        put(os.path.join(spool, "out", rid3 + ".cmd"), "ls")
        put(os.path.join(spool, "out", rid3 + ".req"), "v=1\nop=run\nhost=mac\n")
        self.e.bridge_once()
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertTrue(any("REFUSED spool" in l for l in self.e.log_lines()))

    def test_unreadable_remote_toml_refuses_servers_only(self):
        put(self.e.remote, "format = 'bdlt-remote/9'\n")
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", "ls")
        self.assertEqual(code, 126)
        self.assertIn("remote.toml", err)
        code, _, _ = self.e.client(self.e.w1, "mac", "ls")
        self.assertEqual(code, 0)

    def test_check_and_plist(self):
        p = subprocess.run([sys.executable, BRIDGE, "--config", self.e.config, "--check"], capture_output=True,
                           text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("srv1.example", p.stdout)
        p = subprocess.run([sys.executable, BRIDGE, "--config", self.e.config, "--print-plist"],
                           capture_output=True, text=True)
        self.assertIn("<key>KeepAlive</key>", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
