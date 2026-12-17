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
# fake ssh: -G prints a prepared config; else record the call, then run the remote command here
if [ "$1" = -G ]; then for a; do last=$a; done; exec cat "$FAKE_SSH_G/$last"; fi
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
        self.shared = os.path.join(r, "work", "shared")      # a repository with two workers nested in it
        self.core = os.path.join(self.shared, "workers", "core")   # may push it (named in the config)
        self.acct = os.path.join(self.shared, "workers", "acct")   # may not
        for d in (self.w1, self.w2, self.nobody, self.nogrant, self.core, self.acct):
            os.makedirs(d)
            open(os.path.join(d, "CLAUDE.md"), "w").close()
        put(os.path.join(self.w1, "hello.txt"), "hello\n")
        self.secret = os.path.join(r, "secret.txt")
        put(self.secret, "TOP-SECRET\n")
        self.kit = os.path.join(r, "kit.json")
        put(self.kit, json.dumps({"owners": {self.w1: "w1", self.w2: "w2", self.nogrant: "w3", self.core: "core",
                                             self.acct: "acct"},
                                  "grants": {"w1": {"mac": "read"}, "core": {"git.example.org": "read", "nas": "run"},
                                             "acct": {"mac": "run", "git.example.org": "run"},
                                             "w2": {"mac": "run", "srv1": "run", "srv1.long": "run",
                                                    "srv2": "run", "srv3": "run", "srv4": "run", "git.example.org": "run",
                                                    "box1": "run",
                                                    "code.example.com": "run"}}}))
        self._script("checker", FAKE_CHECKER.format(py=sys.executable))
        self._script("ssh", FAKE_SSH)
        self.guard = self._script("guard.sh", FAKE_GUARD)
        self.git_ssh_log = os.path.join(r, "git-ssh.log")
        self._script("git-ssh", f'#!/bin/sh\n# fake ssh for git: record whether the agent is there, and the target\n'
                                f'echo "AGENT=${{SSH_AUTH_SOCK:-none}} $*" >> "{self.git_ssh_log}"\n'
                                f'# with FAKE_GIT_REMOTE_ROOT, serve the push from bare repositories there\n'
                                f'[ -n "${{FAKE_GIT_REMOTE_ROOT:-}}" ] || exit 1\n'
                                f'for a; do last=$a; done\n'
                                f'cd "$FAKE_GIT_REMOTE_ROOT" && eval "exec $(printf %s "$last" | sed "s/^git-/git /")"\n')
        self.rsync_log = os.path.join(r, "rsync.log")
        self.rsync_list = os.path.join(r, "rsync.list")
        self._script("rsync", f'#!/bin/sh\n# fake rsync: record the agent and the arguments (and a list on stdin)\n'
                              f'echo "AGENT=${{SSH_AUTH_SOCK:-none}} $*" >> "{self.rsync_log}"\n'
                              f'case "$*" in *--files-from=-*) cat > "{self.rsync_list}";; esac\n')
        self.keys = os.path.join(r, "keys")                 # stands for ~/.ssh
        os.makedirs(self.keys)
        put(os.path.join(self.keys, "id_test.pem"), "KEY\n")
        # relay copies: ssh -G answers, the Mac's known_hosts, and fakes of ssh-agent, ssh-add and ssh-keygen
        self.ssh_g = os.path.join(r, "ssh-G")
        os.makedirs(self.ssh_g)
        known = os.path.join(self.keys, "known_hosts")
        put(known, "box1.example ssh-ed25519 AAAAbox1key\n[srv1.real]:2222 ssh-rsa AAAAsrv1rsa\n"
                   "[srv1.real]:2222 ssh-ed25519 AAAAsrv1key+/=\n")
        put(os.path.join(self.ssh_g, "box1.example"),
            f"user me\nhostname box1.example\nport 22\nuserknownhostsfile {known} {known}2\n")
        put(os.path.join(self.ssh_g, "srv1.example"),
            f"user bdlt\nhostname srv1.real\nport 2222\nuserknownhostsfile {known}\n")
        self.agent_log = os.path.join(r, "agent.log")
        self._script("ssh-agent", f'#!/bin/sh\n# fake ssh-agent -D -a SOCKET\necho "AGENT $*" >> "{self.agent_log}"\n'
                                  f'touch "$3"\nexec sleep 60\n')
        self._script("ssh-add", f'#!/bin/sh\n# fake ssh-add: record, with the host key file it is given\n'
                                f'echo "ADD SOCK=$SSH_AUTH_SOCK $*" >> "{self.agent_log}"\n'
                                f'prev=; for a; do [ "$prev" = -H ] && cat "$a" >> "{self.agent_log}"; prev=$a; done\n'
                                f'[ -z "${{FAKE_SSH_ADD_FAIL:-}}" ] || {{ echo "Error loading key" >&2; exit 1; }}\n')
        self._script("ssh-keygen", '#!/bin/sh\n# fake ssh-keygen -F NAME -f FILE\n'
                                   'echo "# Host $2 found: line 1"\ngrep -F "$2 " "$4"\n')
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
            [hosts.srv4]
            ssh = "srv4.example"
            wrapper = ["{self.guard}", "--"]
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
            git_ssh = "{self.bin}/git-ssh"
            git_push_hosts = {{ "git.example.org" = ["*"], "code.example.com" = ["presenter"] }}
            git_fetch_hosts = {{ "git.example.org" = ["w2"] }}
            copy_workers = ["w2"]
            copy_targets = {{ "srv1" = ["deploy/", "/local/scratch/proj/deploy/"] }}
            doc_targets = {{ "srv1" = ["/home/share/wheels/"] }}
            rsync = "{self.bin}/rsync"
            key_dir = "{self.keys}"
            held_hosts = ["srv4"]
            rpc_read_hosts = ["box1", "srv4"]
            git_push_repos = {{ "core" = [{{ repo = "{self.shared}", url = "git@git.example.org:grp/shared.git", branches = ["main"] }}] }}
            relay_workers = ["w2"]
            ssh_agent = "{self.bin}/ssh-agent"
            ssh_add = "{self.bin}/ssh-add"
            ssh_add_options = ["--apple-use-keychain"]
            ssh_keygen = "{self.bin}/ssh-keygen"
            [[relay]]
            from = "box1"
            to = "srv1"
            sources = ["/data/chains/"]
            targets = ["/archive/box1"]
            identity = "{self.keys}/id_test.pem"
            [hosts.box1]
            ssh = "box1.example"
            path = "{self.bin}:/usr/bin:/bin"
            wrapper = ["{self.guard}", "--"]
            [hosts.nas]
            ssh = "nas.example"
            ssh_options = ["HostName=100.64.0.9", "HostKeyAlias=nas.ts.example"]
            lan = {{ prefix = "198.51.100.", hostname = "198.51.100.7" }}
            path = "/opt/bin:/usr/bin:/bin"
            shell = "/bin/sh"
            wrapper = ["{self.guard}", "--"]
            [[hold]]
            program = "tool"
            sub = ["build", "update"]
            [[hold]]
            program = "loop.sh"
            [[hold]]
            stop = ["tool", "node"]
            [[hold]]
            program = "mv"
            hosts = ["srv1"]
            [[hold]]
            program = "chmod"
            hosts = ["srv1"]
            outside = ["/work/srv1/"]
            [[exact_run]]
            worker = "w2"
            hosts = ["box1", "srv4"]
            command = "sudo -n /usr/local/bin/stack rebuild app"
            """))
        self.ssh_log = os.path.join(r, "ssh.log")
        self.guard_log = os.path.join(r, "guard.log")
        os.environ["FAKE_SSH_LOG"] = self.ssh_log
        os.environ["FAKE_SSH_G"] = self.ssh_g
        os.environ["FAKE_GUARD_LOG"] = self.guard_log

    def _script(self, name, text):
        p = os.path.join(self.bin, name)
        put(p, text)
        os.chmod(p, 0o755)
        return p

    def bridge_once(self):
        subprocess.run([sys.executable, BRIDGE, "--config", self.config, "--once"], check=True)

    def client(self, folder, *args, stdin=None, approve=None, cwd=None):
        """Run the worker script while the bridge handles what it leaves; return (code, out, err). With cwd, the
        script finds its folder itself (no CJT_EXEC_DIR)."""
        env = dict(os.environ, CJT_EXEC_DIR=folder, CJT_EXEC_POLL="0.05")
        if cwd:
            env.pop("CJT_EXEC_DIR")
        p = subprocess.Popen(["sh", CLIENT, *args], env=env, cwd=cwd, stdin=subprocess.PIPE if stdin is not None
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
        # hidden behind shell words, variables, quotes, substitutions and option values (6 Dec)
        "if true; then sudo ls; fi": "privilege", "for p in a; do sudo kill $p; done": "privilege",
        "while true; do rm x; done": "delete", "{ sudo ls; }": "privilege", "! sudo ls": "privilege",
        "if sudo ls; then echo; fi": "privilege", "f() { sudo ls; }; f": "privilege",
        "function f { ls; }": "hidden", "coproc sudo ls": "hidden",
        "S=sudo; $S ls": "hidden", "\"$S\" ls": "hidden", "$(echo sudo) ls": "hidden", "/usr/bin/sud? ls": "hidden",
        "echo \"$(sudo ls)\"": "privilege", "x=\"$(rm f)\"": "delete", "cat <(sudo ls)": "privilege",
        "diff <(ls) <(rm x)": "delete", "timeout -s KILL 10 sudo ls": "privilege", "env -u X sudo ls": "privilege",
        "xargs -I {} sudo ls {}": "privilege", "stdbuf -o L rm x": "delete",
        # jobs that outlive the command, outside the cap and the guard (6 Dec): only -d starts one
        "tmux new -d -s x 'sleep 1'": "background", "tmux -L s new-session -d x": "background",
        "tmux send-keys -t x 'rm -rf a' Enter": "background", "tmux run-shell 'x'": "background",
        "screen -dmS x ./run.sh": "background", "screen -S x -X stuff 'ls\\n'": "background",
        "at now": "background", "systemd-run --user x": "background",
        # short options run together (16 Dec): the data or the method hid in a cluster
        "curl -sd @f https://x": "send", "curl -sSd '{}' https://x": "send", "curl -sXPOST https://x": "send",
        "curl -sX POST https://x": "send", "curl -sF a=@f https://x": "send", "curl -sT f https://x": "send",
        "curl --request=PUT https://x": "send",
    }
    ALLOWED = [
        "ls -la", "grep -r rm .", "echo a && echo b | wc -l", "python3 analyse.py --out res.json",
        "tar -x -C code < /dev/stdin", "git log --oneline -5", "git status", "rsync -a a/ b/",
        "curl -s https://example.org/x.json", "systemctl --user status x", "pkill -u me sleep",
        "nice -n 19 python3 x.py > out.log 2>&1", "echo $(date)", "tmux ls", "tmux has-session -t x", "screen -ls",
        "if [ -f x ]; then cat x; else echo none; fi", "for p in $(pgrep -d ' ' node); do ps -p $p; done",
        "ps -o pid,args -p \"$(pgrep -d, geth)\"", "case $x in a) echo a;; esac", "[[ -n $x ]] && echo y",
        "diff <(ls a) <(ls b)", "timeout 600 python3 x.py", "cat x 2>/dev/null || grep ' y$' z",
        "curl -sS https://example.org/x", "curl -sX GET https://x", "curl -s http://127.0.0.1:5052/eth/v1/node/syncing",
    ]

    RPC = '{"jsonrpc":"2.0","id":1,"method":"%s","params":[]}'
    URL = "http://127.0.0.1:8545"

    def test_rpc_read(self):
        """16 Dec, item 120 ("120: yes"): a curl posting only read methods to the node on 127.0.0.1 is a read."""
        body = self.RPC % "eth_blockNumber"
        ok = {
            f"curl -s -H content-type:application/json -d '{body}' {self.URL}":
                ["curl", "-q", "-s", "-H", "content-type:application/json", "--data-binary", body, self.URL],
            # the exact command bdlt-tools-servers sent on 16 Dec (held then: 20261216T113426Z-70109-63941535)
            'curl -s -H content-type:application/json -d "{\\"jsonrpc\\":\\"2.0\\",\\"id\\":1,\\"method\\":'
            '\\"eth_blockNumber\\",\\"params\\":[]}" http://127.0.0.1:8545':
                ["curl", "-q", "-s", "-H", "content-type:application/json", "--data-binary", body, self.URL],
            f"curl -sSf -m 10 --connect-timeout 3 -X POST -H 'Content-Type: application/json' --data '{body}' "
            f"{self.URL}/": ["curl", "-q", "-sSf", "-m", "10", "--connect-timeout", "3", "-X", "POST", "-H",
                             "Content-Type: application/json", "--data-binary", body, self.URL + "/"],
            f"curl -m5 -d'{body}' {self.URL}": ["curl", "-q", "-m", "5", "--data-binary", body, self.URL],
            f"curl --json '{body}' {self.URL}": ["curl", "-q", "--json", body, self.URL],
        }
        for cmd, argv in ok.items():
            with self.subTest(ok=cmd):
                self.assertEqual(X.parse_rpc_read(cmd), argv)
        for m in ("eth_syncing", "eth_getBlockByNumber", "eth_call", "eth_getLogs", "net_version", "net_peerCount",
                  "web3_clientVersion", "eth_chainId", "eth_getTransactionReceipt"):
            with self.subTest(method=m):
                self.assertIsNotNone(X.parse_rpc_read(f"curl -d '{self.RPC % m}' {self.URL}"))
        batch = json.dumps([json.loads(self.RPC % "eth_blockNumber"), json.loads(self.RPC % "eth_syncing")])
        self.assertIsNotNone(X.parse_rpc_read(f"curl -d '{batch}' {self.URL}"))
        refused = [f"curl -d '{self.RPC % m}' {self.URL}" for m in (
            "eth_sendRawTransaction", "eth_sendTransaction", "eth_sign", "eth_signTransaction", "eth_accounts",
            "personal_unlockAccount", "admin_addPeer", "admin_nodeInfo", "debug_traceTransaction", "miner_start",
            "engine_forkchoiceUpdatedV3", "txpool_content", "trace_block", "eth_newFilter", "eth_subscribe",
            "ETH_BLOCKNUMBER", "eth_blockNumber ")]
        bad_batch = json.dumps([json.loads(self.RPC % "eth_blockNumber"), json.loads(self.RPC % "eth_sendRawTransaction")])
        refused += [
            f"curl -d '{bad_batch}' {self.URL}",
            f"curl -d '{{\"method\":\"eth_blockNumber\",\"method\":\"eth_sendRawTransaction\"}}' {self.URL}",  # dup key
            f"curl -d '{{\"method\":\"eth_sendRawTransaction\",\"method\":\"eth_blockNumber\"}}' {self.URL}",
            f"curl -d '[]' {self.URL}", f"curl -d '{{}}' {self.URL}", f"curl -d 'not json' {self.URL}",
            f"curl -d '{{\"method\":1}}' {self.URL}", f"curl -d '[1]' {self.URL}",
            f"curl -d @body.json {self.URL}", f"curl --data-binary @- {self.URL}",
            f"curl -d '{body}' -d '{body}' {self.URL}",                                   # two bodies join with &
            f"curl -d '{body}' {self.URL} https://example.org",                           # two URLs
            f"curl -d '{body}' http://localhost:8545", f"curl -d '{body}' https://127.0.0.1:8545",
            f"curl -d '{body}' http://127.0.0.1:8545/admin", f"curl -d '{body}' http://127.0.0.1:99999",
            f"curl -d '{body}' http://127.0.0.1.evil.org:8545", f"curl -d '{body}' http://user@127.0.0.1:8545",
            f"curl -d '{body}' 127.0.0.1:8545",
            f"curl -o out.json -d '{body}' {self.URL}", f"curl -K cfg -d '{body}' {self.URL}",
            f"curl -x http://proxy:3128 -d '{body}' {self.URL}", f"curl --unix-socket /x -d '{body}' {self.URL}",
            f"curl -u a:b -d '{body}' {self.URL}", f"curl -H 'X-Admin: 1' -d '{body}' {self.URL}",
            f"curl -X PUT -d '{body}' {self.URL}", f"curl -sd '{body}' {self.URL}",
            f"curl -m 1h -d '{body}' {self.URL}", f"curl -d '{body}' {self.URL} | jq .result",
            f"curl -d '{body}' {self.URL}; rm x", f"curl -d \"$BODY\" {self.URL}", f"/usr/bin/curl -d '{body}' {self.URL}",
            f"curl --data-urlencode '{body}' {self.URL}", f"curl -F 'a={body}' {self.URL}",
        ]
        for cmd in refused:
            with self.subTest(refused=cmd):
                with self.assertRaises(X.Refused) as cm:
                    X.parse_rpc_read(cmd)
                self.assertEqual(cm.exception.rule, "send")
        for cmd in ("ls", "curl -s http://127.0.0.1:5052/eth/v1/node/syncing", f"curl -d '{body}' https://example.org",
                    "echo 127.0.0.1", "git push"):
            with self.subTest(not_rpc=cmd):
                self.assertIsNone(X.parse_rpc_read(cmd))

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
        for cmd in ("pgrep -d, -x geth", "readlink -f /proc/1/cwd", "realpath x", "systemctl status x",
                    "systemctl --user show -p ExecStart x", "systemctl cat x.service", "grep ' refs/heads/main$' f",
                    "ss -ltn", "ss -l -t -n 'sport = :9556'", "ss --listening --tcp --numeric -H",
                    "journalctl -u x --since '2026-12-05 10:00' --until '2026-12-05 11:00' --utc --no-pager "
                    "--grep 'GET /health' -n 50", "journalctl --user-unit x -n20 -o short-iso",
                    "journalctl --unit=x --since=today -q", "loginctl show-user bdlt -p Linger",
                    "loginctl show-user bdlt --property=Linger --value",
                    "grep -E ':(0050|2553) [0-9A-F]+:0000 0A ' /proc/net/tcp /proc/net/tcp6",
                    "sha256sum '/volume1/a b.jpg' /volume1/c.mp4", "md5sum x", "sha1sum -b x", "b2sum x",
                    "find /volume1/x -path /volume1/x/db -prune -o -type f -printf '%s\\t%p\\n'"):
            with self.subTest(read_ok=cmd):
                X.check_read(cmd)
        for cmd in ("ls | head", "ls > f", "rm x", "git -c x=y log", "git log --output=f", "git push",
                    "find . -delete", "find . -exec ls ;", "nvidia-smi -r", "tmux kill-server",
                    "/bin/ls", "cat ~/.ssh/id_rsa", "python3 x.py", "systemctl restart x", "systemctl -H h status x",
                    "systemctl", "pkill x", "ps -p $(pgrep x)", "for p in 1; do ls; done",
                    "ss -ltnp", "ss -K dst 1.2.3.4", "ss --processes", "ss -D f", "ss -F f", "ss -e",
                    "journalctl --vacuum-size=1M", "journalctl --rotate", "journalctl --flush", "journalctl -u x -f",
                    "journalctl", "journalctl -n 5", "journalctl -u x -o export", "journalctl -u x -D /tmp",
                    "journalctl -u x extra", "journalctl -u", "journalctl -u x --no-pager=1",
                    "loginctl terminate-user bdlt", "loginctl enable-linger bdlt", "loginctl user-status bdlt",
                    "loginctl show-user bdlt -H host", "python3 --version", "curl https://x"):
            with self.subTest(cmd=cmd):
                with self.assertRaises(X.Refused):
                    X.check_read(cmd)

    def test_holds(self):
        h = X.Holds([{"program": "tool", "sub": ["build", "update"]}, {"program": "loop.sh"},
                     {"stop": ["tool", "node"]}])
        held = ["tool build x", "tool --chain a update", "nice -n 19 tool build", "./loop.sh", "bin/loop.sh -v",
                "bash -c 'tool update'", "echo a && tool build", "pkill -u me tool-x", "kill $(pgrep node)",
                "if true; then tool build; fi", "echo \"$(tool update)\"", "timeout -s INT 5 tool build",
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

    def test_holds_on_one_host(self):
        """12 Dec (Claudio "lift restrictions for benteveo", Ombu 20261212T021527Z): a host out of held_hosts keeps its
        moving and permission words held; chmod/chown run only on plain absolute paths under the work folder."""
        entries = [{"program": "mv", "hosts": ["box"]},
                   {"program": "chmod", "hosts": ["box"], "outside": ["/work/box/"]},
                   {"program": "chown", "hosts": ["box"], "outside": ["/work/box/"]},
                   {"program": "tool"}]
        all_hosts = X.Holds(entries)
        box = all_hosts.for_host("box")
        self.assertIs(all_hosts.for_host("other"), all_hosts)
        held = ["mv a b", "mv /work/box/a /work/box/b", "cd /work/box && mv a b", "bash -c 'mv a b'",
                "chmod 644 a", "chmod 644 /etc/x", "chmod -R u+w /work/box/../etc", "chmod 644 /work/boxx/a",
                "chmod 644 $HOME/a", "chmod 644 ~/a", "chmod u+w", "chmod -w /etc/a /work/box/a",
                "chmod -w /work/box/a /etc/a", "chmod 644 /work/box/a /etc/a", "chown agent /etc/a",
                "chown agent:agent a", "chown --reference=/work/box/a /etc/b", "find /work -exec chmod 600 {} +",
                "tool x", "rm /work/box/a", "find /work/box -delete", "rsync -a --delete a/ b/",
                "rsync -a --remove-source-files a/ b/"]
        free = ["ls -la /work/box/data-archive", "chmod 644 /work/box/a", "chmod -R u+w,g+r /work/box/db/",
                "chmod -w /work/box/a", "chown -R agent:agent /work/box/data", "chown --reference=/work/box/a /work/box/b",
                "sha1sum /photos/a.jpg", "cp a /work/box/b", "python3 -m index run"]
        for cmd in held:
            with self.subTest(held=cmd):
                with self.assertRaises(X.Refused):
                    X.check_run(cmd, holds=box)
        for cmd in free:
            with self.subTest(free=cmd):
                X.check_run(cmd, holds=box)
        for cmd in ("mv a b", "chmod 644 /etc/x", "chown agent a"):    # other hosts: not held
            with self.subTest(other=cmd):
                X.check_run(cmd, holds=all_hosts)
        for bad in ({"program": "mv", "hosts": "box"}, {"program": "chmod", "outside": ["work/"]},
                    {"program": "chmod", "outside": ["/work"]}, {"program": "chmod", "outside": ["/a/../b/"]}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    X.Holds([bad])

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

    def test_mac_commands_get_no_ssh_agent(self):
        os.environ["SSH_AUTH_SOCK"] = "/nonexistent/agent.sock"      # the bridge's own environment
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "printenv SSH_AUTH_SOCK SSH_AGENT_PID; echo end")
        self.assertEqual((code, out), (0, b"end\n"), err)            # Mac command: no agent address
        code, out, err = self.e.client(self.e.w2, "-n", "srv1", "printenv SSH_AUTH_SOCK")
        self.assertEqual((code, out), (0, b"/nonexistent/agent.sock\n"), err)   # ssh to a server keeps it

    def git_repo(self, folder, name, url):
        repo = os.path.join(folder, name)
        os.makedirs(repo)
        git = ["git", "-C", repo, "-c", "user.email=t@example.org", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        put(os.path.join(repo, "f"), "x\n")
        subprocess.run(git + ["add", "f"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", url], check=True)
        return repo

    def push(self, folder, repo, command):
        return self.e.client(folder, "-n", "-C", os.path.relpath(repo, folder), "mac", command)

    def ssh_calls(self):
        return get(self.e.git_ssh_log).splitlines() if os.path.exists(self.e.git_ssh_log) else []

    def test_git_push_uses_the_agent_only_as_allowed(self):
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        old = os.environ.get("GIT_SSH_COMMAND")                          # in the bridge's environment, it must not count
        os.environ["GIT_SSH_COMMAND"] = "touch " + os.path.join(self.e.root, "MARKER") + "; ssh"
        self.addCleanup(lambda: os.environ.__setitem__("GIT_SSH_COMMAND", old) if old is not None
                        else os.environ.pop("GIT_SSH_COMMAND", None))
        repo = self.git_repo(self.e.w2, "repo", "git@git.example.org:grp/x.git")
        marker = os.path.join(self.e.root, "MARKER")
        put(os.path.join(repo, ".git", "hooks", "pre-push"), f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(os.path.join(repo, ".git", "hooks", "pre-push"), 0o755)
        subprocess.run(["git", "-C", repo, "config", "core.sshCommand", f"touch {marker}; ssh"], check=True)
        code, _, err = self.push(self.e.w2, repo, "git push origin main")
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1, err)                              # the push went out once, through the bridge's ssh
        self.assertTrue(calls[0].startswith("AGENT=/test/agent.sock "), calls[0])   # with the agent
        self.assertIn("git@git.example.org", calls[0])
        self.assertFalse(os.path.exists(marker), "the repository's hook or sshCommand ran")
        self.assertNotEqual(code, 126, err)                               # not refused (the fake server fails it)
        self.assertTrue(any("\tpush\tgit push to git.example.org\t" in l for l in self.e.log_lines()))

    def test_git_push_controls(self):
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        ok = self.git_repo(self.e.w2, "ok", "git@git.example.org:grp/x.git")
        cases = [  # (folder, repo, command, reason expected)
            (self.e.nogrant, self.git_repo(self.e.nogrant, "r", "git@git.example.org:grp/x.git"),
             "git push origin main", "grant"),                                       # a worker without the grant
            (self.e.w2, self.git_repo(self.e.w2, "gh", "git@code.example.com:grp/x.git"),
             "git push origin main", "may not push"),                                # a host for another worker only
            (self.e.w2, self.git_repo(self.e.w2, "other", "git@other.example.net:grp/x.git"),
             "git push origin main", "not allowed"),                                 # any other host
            (self.e.w2, self.git_repo(self.e.w2, "https", "https://git.example.org/grp/x.git"),
             "git push origin main", "not allowed"),                                 # not ssh
            (self.e.w2, ok, "git push --force origin main", "--force"),
            (self.e.w2, ok, "git push -f origin main", "-f"),
            (self.e.w2, ok, "git push origin +main", "refspec"),
            (self.e.w2, ok, "git push origin :main", "refspec"),
            (self.e.w2, ok, "git push --delete origin main", "--delete"),
            (self.e.w2, ok, "git push --mirror origin", "--mirror"),
            (self.e.w2, ok, "git push --prune origin main", "--prune"),
            (self.e.w2, ok, "git push origin main; ls", "whole command"),
            (self.e.w2, ok, "git -c x=y push origin main", "options before"),
        ]
        for folder, repo, command, reason in cases:
            with self.subTest(command=command, repo=os.path.basename(repo)):
                code, _, err = self.push(folder, repo, command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        rew = self.git_repo(self.e.w2, "rewrite", "git@git.example.org:grp/x.git")
        subprocess.run(["git", "-C", rew, "config", "url.git@other.example.net:.pushInsteadOf",
                        "git@git.example.org:"], check=True)
        code, _, err = self.push(self.e.w2, rew, "git push origin main")
        self.assertEqual(code, 126, err)
        self.assertIn("insteadOf", err)
        outside = self.git_repo(self.e.root, "elsewhere", "git@git.example.org:grp/x.git")
        os.makedirs(os.path.join(self.e.w2, "linked"))
        put(os.path.join(self.e.w2, "linked", ".git"), f"gitdir: {outside}/.git\n")
        code, _, err = self.push(self.e.w2, os.path.join(self.e.w2, "linked"), "git push origin main")
        self.assertEqual(code, 126, err)
        self.assertIn("not inside your own folder", err)
        self.assertEqual(self.ssh_calls(), [], "a refused push reached ssh")
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "printenv SSH_AUTH_SOCK; echo end")
        self.assertEqual(out, b"end\n", err)                                # any other Mac command: no agent

    def test_named_push_of_the_repository_above(self):
        """7 Dec: one worker pushes the shared repository its folder (and another worker's) is nested in. Only that
        worker, only with -C to exactly that repository, only its named URL and branch; no tags, no force."""
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        sh = self.e.shared
        git = ["git", "-C", sh, "-c", "user.email=t@example.org", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", "-b", "main", sh], check=True)
        put(os.path.join(sh, "f"), "x\n")
        subprocess.run(git + ["add", "f"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "x"], check=True)
        subprocess.run(git + ["branch", "other"], check=True)
        subprocess.run(git + ["remote", "add", "origin", "git@git.example.org:grp/shared.git"], check=True)
        refused = [  # (folder, -C, command, reason)
            (self.e.core, "../..", "git push --tags origin main", "--tags"),
            (self.e.core, "../..", "git push --follow-tags origin main", "--follow-tags"),
            (self.e.core, "../..", "git push origin other", "only main"),
            (self.e.core, "../..", "git push origin main:other", "only main"),
            (self.e.core, "../..", "git push origin HEAD", "only main"),
            (self.e.core, "../..", "git push --force origin main", "--force"),
            (self.e.core, "../..", "git push origin +main", "refspec"),
            (self.e.core, ".", "git push origin main", "not inside your own folder"),   # not named: the usual rule
            (self.e.acct, "../..", "git push origin main", "only from your own folder"),  # not Core
        ]
        for folder, c, command, reason in refused:
            with self.subTest(command=command, folder=os.path.basename(folder)):
                code, _, err = self.e.client(folder, "-n", "-C", c, "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(self.ssh_calls(), [], "a refused push reached ssh")
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", "git push origin main")
        self.assertNotEqual(code, 126, err)                                   # not refused (the fake server fails it)
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1, err)
        self.assertIn("git@git.example.org", calls[0])
        self.assertIn("grp/shared.git", calls[0])
        self.assertTrue(any("\tpush\tgit push to git.example.org (named: " in l for l in self.e.log_lines()))
        subprocess.run(git + ["remote", "set-url", "origin", "git@git.example.org:grp/elsewhere.git"], check=True)
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", "git push origin main")
        self.assertEqual(code, 126, err)
        self.assertIn("goes only to", err)
        subprocess.run(git + ["remote", "set-url", "origin", "git@git.example.org:grp/shared.git"], check=True)
        subprocess.run(git + ["config", "url.git@other.example.net:.pushInsteadOf", "git@git.example.org:"], check=True)
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", "git push origin main")
        self.assertEqual(code, 126, err)
        self.assertIn("insteadOf", err)
        self.assertEqual(len(self.ssh_calls()), 1)
        # a push that works moves origin/main to what went out; a dry run does not (Core, 7 Dec)
        subprocess.run(git + ["config", "--unset", "url.git@other.example.net:.pushInsteadOf"], check=True)
        served = os.path.join(self.e.root, "served")
        subprocess.run(["git", "init", "-q", "--bare", os.path.join(served, "grp", "shared.git")], check=True)
        os.environ["FAKE_GIT_REMOTE_ROOT"] = served
        self.addCleanup(os.environ.pop, "FAKE_GIT_REMOTE_ROOT", None)
        put(os.path.join(sh, "g"), "y\n")
        subprocess.run(git + ["add", "g"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "y"], check=True)
        head = subprocess.run(git + ["rev-parse", "main"], capture_output=True, text=True).stdout.strip()
        tracking = lambda: subprocess.run(git + ["rev-parse", "-q", "--verify", "refs/remotes/origin/main"],
                                          capture_output=True, text=True).stdout.strip()
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", "git push --dry-run origin main")
        self.assertEqual(code, 0, err)
        self.assertEqual(tracking(), "")                                     # a dry run moves nothing
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", "git push origin main")
        self.assertEqual(code, 0, err)
        served_head = subprocess.run(["git", "-C", os.path.join(served, "grp", "shared.git"), "rev-parse", "main"],
                                     capture_output=True, text=True).stdout.strip()
        self.assertEqual(served_head, head)                                  # it went out
        self.assertEqual(tracking(), head)                                   # and origin/main follows
        # one exact commit: <full hash>:main or :refs/heads/main; never another branch, a short hash or an unknown one
        put(os.path.join(sh, "h"), "z\n")
        subprocess.run(git + ["add", "h"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "z"], check=True)
        mid = subprocess.run(git + ["rev-parse", "main"], capture_output=True, text=True).stdout.strip()
        put(os.path.join(sh, "i"), "w\n")
        subprocess.run(git + ["add", "i"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "w"], check=True)            # main moves on; mid is pushed
        for command, reason in ((f"git push origin {mid}:refs/heads/other", "only main"),
                                (f"git push origin {mid[:12]}:main", "only main"),
                                (f"git push origin {'0' * 40}:main", "is not a commit"),
                                (f"git push origin +{mid}:main", "refspec")):
            with self.subTest(command=command):
                code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        code, _, err = self.e.client(self.e.core, "-n", "-C", "../..", "mac", f"git push origin {mid}:refs/heads/main")
        self.assertEqual(code, 0, err)
        served_head = subprocess.run(["git", "-C", os.path.join(served, "grp", "shared.git"), "rev-parse", "main"],
                                     capture_output=True, text=True).stdout.strip()
        self.assertEqual((served_head, tracking()), (mid, mid))             # exactly that commit, and the ref follows

    def test_own_host_with_a_path(self):
        """7 Dec: the bridge's own hosts (the owner's NAS) sit in its config, beside remote.toml; `path` comes first."""
        code, out, err = self.e.client(self.e.core, "-n", "nas", "echo $PATH")
        self.assertEqual((code, out), (0, b"/opt/bin:/usr/bin:/bin\n"), err)
        sent = get(self.e.ssh_log).splitlines()
        self.assertIn("nas.example", sent)
        self.assertTrue(sent[-1].startswith("PATH=/opt/bin:/usr/bin:/bin; export PATH; "), sent[-1])
        self.assertIn(" /bin/sh -c ", sent[-1])                              # 8 Dec: the host's own shell (no bash on ADM)
        self.assertIn("GUARD --", get(self.e.guard_log))
        # 8 Dec: a long job's state is asked with the host's PATH too (DSM's tmux is off the plain ssh PATH)
        rid = "20261208T015509Z-1-abcd1234"
        os.makedirs(os.path.join(self.e.logs, "jobs"), exist_ok=True)
        put(os.path.join(self.e.logs, "jobs", rid + ".json"),
            json.dumps({"worker": "core", "host": "nas", "session": "core-" + rid, "start": "x"}))
        code, out, err = self.e.client(self.e.core, "job", rid)       # the fake host has no such log: tail fails
        self.assertNotEqual(code, 126, err)
        sent = get(self.e.ssh_log).splitlines()
        self.assertTrue(sent[-1].startswith("PATH=/opt/bin:/usr/bin:/bin; export PATH; tmux has-session -t "), sent)
        self.assertEqual(sent[sent.index("nas.example") - 4:sent.index("nas.example")],
                         ["-o", "HostName=100.64.0.9", "-o", "HostKeyAlias=nas.ts.example"])   # the job read too
        # 9 Dec (Tero 112247Z): a host's address and host-key name, so the UZH VPN's DNS cannot hide it
        code, _, err = self.e.client(self.e.core, "-n", "nas", "true")
        self.assertEqual(code, 0, err)
        sent = get(self.e.ssh_log).splitlines()
        self.assertEqual(sent[sent.index("nas.example") - 4:sent.index("nas.example") + 1],
                         ["-o", "HostName=100.64.0.9", "-o", "HostKeyAlias=nas.ts.example", "nas.example"])
        with open(self.e.config) as f:
            good = f.read()
        for bad in ('"ProxyCommand=sh -c x"', '"HostName=a b"', '"User=root"', '"-oHostName=x"'):
            with self.subTest(option=bad):
                put(self.e.config, good.replace('"HostKeyAlias=nas.ts.example"', bad))
                code, _, err = self.e.client(self.e.core, "-n", "nas", "true")
                self.assertEqual(code, 126, err)
                self.assertIn("ssh_options", err)
        put(self.e.config, good)
        with open(self.e.remote, "a") as f:                                   # the same name in both tables
            f.write('[hosts.nas]\nssh = "other.example"\nwrapper = ["x"]\n')
        code, _, err = self.e.client(self.e.core, "-n", "nas", "true")
        self.assertEqual(code, 126, err)
        self.assertIn("both in remote.toml and in the bridge", err)

    def test_git_fetch(self):
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        repo = self.git_repo(self.e.w2, "repo", "git@git.example.org:grp/x.git")
        marker = os.path.join(self.e.root, "MARKER")
        subprocess.run(["git", "-C", repo, "config", "remote.origin.uploadpack", f"touch {marker}; git-upload-pack"],
                       check=True)
        put(os.path.join(repo, ".git", "hooks", "reference-transaction"), f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(os.path.join(repo, ".git", "hooks", "reference-transaction"), 0o755)
        code, _, err = self.push(self.e.w2, repo, "git fetch origin tag v1.2")
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1, err)
        self.assertTrue(calls[0].startswith("AGENT=/test/agent.sock "), calls[0])
        self.assertIn("git@git.example.org", calls[0])
        self.assertIn("git-upload-pack 'grp/x.git'", calls[0])            # not the repository's own uploadpack
        self.assertFalse(os.path.exists(marker), "the repository's hook or uploadpack ran")
        self.assertNotEqual(code, 126, err)
        self.assertTrue(any("\tfetch\tgit fetch from git.example.org\t" in l for l in self.e.log_lines()))
        cases = [
            (self.e.w1, self.git_repo(self.e.w1, "r", "git@git.example.org:grp/x.git"), "git fetch origin tag v1",
             "may not fetch"),                                                   # not listed for fetch
            (self.e.w2, self.git_repo(self.e.w2, "gh", "git@code.example.com:grp/x.git"), "git fetch origin tag v1",
             "not allowed"),                                                     # a host not listed for fetch
            (self.e.w2, repo, "git fetch origin", "name what to fetch"),
            (self.e.w2, repo, "git fetch origin +main", "not allowed"),
            (self.e.w2, repo, "git fetch origin 'refs/heads/*:refs/remotes/o/*'", "refspec"),
            (self.e.w2, repo, "git fetch origin main:refs/heads/main", "destination"),
            (self.e.w2, repo, "git fetch --upload-pack=x origin tag v1", "--upload-pack"),
            (self.e.w2, repo, "git fetch -f origin tag v1", "-f"),
            (self.e.w2, repo, "git fetch origin tag v1; ls", "whole command"),
            (self.e.w2, repo, "git -c a=b fetch origin tag v1", "options before"),
        ]
        for folder, r, command, reason in cases:
            with self.subTest(command=command, repo=os.path.basename(r)):
                code, _, err = self.push(folder, r, command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(len(self.ssh_calls()), 1, "a refused fetch reached ssh")
        # a first fetch into a new folder, by URL: the bridge makes an empty repository there, without hooks
        new = os.path.join(self.e.w2, "build", "proj")
        code, _, err = self.e.client(self.e.w2, "-n", "-C", "build/proj", "mac",
                                     "git fetch git@git.example.org:grp/x.git tag v1")
        self.assertNotEqual(code, 126, err)
        self.assertTrue(os.path.isdir(os.path.join(new, ".git")))
        self.assertEqual(os.listdir(os.path.join(new, ".git", "hooks")) if os.path.isdir(
            os.path.join(new, ".git", "hooks")) else [], [])
        self.assertEqual(len(self.ssh_calls()), 2, err)
        code, _, err = self.e.client(self.e.w1, "-n", "-C", "build/p", "mac",
                                     "git fetch git@git.example.org:grp/x.git tag v1")
        self.assertEqual(code, 126, err)                                     # not a fetch worker: nothing made
        self.assertFalse(os.path.exists(os.path.join(self.e.w1, "build")))

    def test_checkout_for_fetch_workers(self):
        def made(name):                      # a repository as the bridge's fetch leaves it, with a tag
            repo = os.path.join(self.e.w2, "build", name)
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", "--template=", repo], check=True)
            put(os.path.join(repo, "f"), "x\n")
            g = ["git", "-C", repo, "-c", "user.email=t@example.org", "-c", "user.name=t"]
            subprocess.run(g + ["add", "f"], check=True)
            subprocess.run(g + ["commit", "-q", "-m", "x"], check=True)
            subprocess.run(g + ["tag", "v1"], check=True)
            return repo
        ok = made("ok")
        head = subprocess.run(["git", "-C", ok, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        code, out, err = self.e.client(self.e.w2, "-n", "-C", "build/ok", "mac", "git checkout v1")
        self.assertEqual((code, out), (0, f"HEAD={head}\n".encode()), err)
        self.assertTrue(any("\tcheckout\tgit checkout v1\t0\t" in l for l in self.e.log_lines()))
        bad = made("filtered")
        marker = os.path.join(self.e.root, "MARKER")
        subprocess.run(["git", "-C", bad, "config", "filter.x.smudge", f"touch {marker}; cat"], check=True)
        cases = [
            (self.e.w2, "build/filtered", "git checkout v1", "own config"),
            (self.e.w2, ".", "git checkout v1", "only in a repository"),
            (self.e.w2, "build/ok", "git checkout v1; ls", "whole command"),
            (self.e.w2, "build/ok", "git checkout -b x v1", "write: git checkout"),
            (self.e.w2, "build/ok", "git checkout v1 -- f", "write: git checkout"),
            (self.e.w1, "build/ok", "git checkout v1", "read"),          # not a fetch worker: an ordinary command
        ]
        for folder, cwd, command, reason in cases:
            with self.subTest(command=command, cwd=cwd, worker=os.path.basename(folder)):
                code, _, err = self.e.client(folder, "-n", "-C", cwd, "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertFalse(os.path.exists(marker), "a filter named by the repository ran")

    def test_fetch_and_checkout_never_fall_through_to_the_workers_repository(self):
        """6 Dec 14:23Z: build/token-studio/.git was half-made (no HEAD, config, objects), so git searched upwards and
        the fetch and checkout landed in the worker's own repository."""
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        w = self.e.w2
        g = ["git", "-C", w, "-c", "user.email=t@example.org", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", w], check=True)                 # the worker's own repository
        subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "own"], check=True)
        subprocess.run(g + ["tag", "v1"], check=True)
        own_head = subprocess.run(g + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        half = os.path.join(w, "build", "half", ".git")
        for d in ("hooks", "info"):
            os.makedirs(os.path.join(half, d))
        put(os.path.join(half, "description"), "x\n")
        os.makedirs(os.path.join(w, "build", "file"))
        put(os.path.join(w, "build", "file", ".git"), f"gitdir: {os.path.join(w, '.git')}\n")
        url = "git@git.example.org:grp/x.git"
        cases = [
            ("build/half", f"git fetch {url} tag v1", "half-made"),
            ("build/half", "git checkout v1", "half-made"),
            ("build/file", f"git fetch {url} tag v1", "not a repository folder"),
            ("build/file", "git checkout v1", "not a repository folder"),
            (".", f"git fetch {url} tag v1", "never in your own repository"),
        ]
        for cwd, command, reason in cases:
            with self.subTest(command=command, cwd=cwd):
                code, _, err = self.e.client(w, "-n", "-C", cwd, "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(self.ssh_calls(), [], "a refused fetch reached ssh")
        self.assertEqual(subprocess.run(g + ["rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
                         own_head)
        self.assertEqual(sorted(os.listdir(half)), ["description", "hooks", "info"])   # nothing re-made or added

    def test_copy(self):
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        build = os.path.join(self.e.w2, "build")
        os.makedirs(build)
        put(os.path.join(build, "app.py"), "x\n")
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -az --stats build/ srv1:deploy/poll-wrapper/")
        self.assertEqual(code, 0, err)
        calls = get(self.e.rsync_log).splitlines()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("AGENT=/test/agent.sock -az --stats -e "), calls[0])
        self.assertTrue(calls[0].endswith(f" {os.path.realpath(build)}/ srv1.example:deploy/poll-wrapper/"),
                        calls[0])                                               # the alias from remote.toml
        self.assertTrue(any("\tcopy\trsync to srv1:deploy/poll-wrapper/\t0\t" in l for l in self.e.log_lines()))
        # --files-from: the bridge checks the list and gives rsync its own copy on stdin
        os.makedirs(os.path.join(build, "mobile"))
        put(os.path.join(build, "mobile", "run.sh"), "x\n")
        put(os.path.join(self.e.w2, "ok.list"), "# allowlist\napp.py\n\nmobile/run.sh\n")
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a --files-from=ok.list build/ srv1:deploy/x/")
        self.assertEqual(code, 0, err)
        calls = get(self.e.rsync_log).splitlines()
        self.assertEqual(len(calls), 2)
        self.assertIn(" -a --files-from=- -e ", calls[1])
        self.assertNotIn("ok.list", calls[1])
        self.assertEqual(get(self.e.rsync_list), "app.py\nmobile/run.sh\n")
        outside = os.path.join(self.e.root, "outside")
        os.makedirs(outside)
        put(os.path.join(outside, "f"), "secret\n")
        os.symlink(outside, os.path.join(self.e.w2, "link"))
        os.symlink(outside, os.path.join(build, "out"))
        put(os.path.join(self.e.w2, "bad.list"), "app.py\n../../keys/id_test.pem\n")
        put(os.path.join(self.e.w2, "abs.list"), "/etc/passwd\n")
        put(os.path.join(self.e.w2, "link.list"), "out/f\n")
        os.makedirs(os.path.join(self.e.w2, "hardlinked"))
        os.link(os.path.join(self.e.keys, "id_test.pem"), os.path.join(self.e.w2, "hardlinked", "notes.txt"))
        cases = [
            (self.e.w1, "rsync -a hello.txt srv1:deploy/x/", "may not copy"),       # not a copy worker
            (self.e.w2, "rsync -a build/ srv1:www/x/", "not under an allowed path"),
            (self.e.w2, "rsync -a build/ srv1:deploy/", "single files only"),   # the prefix itself: no folders
            (self.e.w2, "rsync -a build srv1:deploy/", "single files only"),
            (self.e.w2, "rsync -a build/app.py build/ srv1:deploy/", "single files only"),
            (self.e.w2, "rsync -a build/app.py srv1:deploy", "not under an allowed path"),  # no slash: could be a file
            (self.e.w2, "rsync -a build/ srv1:deploy/../x", "plain path"),
            (self.e.w2, "rsync -a build/ srv1:/etc/x", "not under an allowed path"),   # absolute: only listed ones
            (self.e.w2, "rsync -a build/ srv1:/local/scratch/proj/x/../../y/", "plain path"),
            (self.e.w2, "rsync -a build/ srv1://local/scratch/proj/deploy/x/", "plain path"),
            (self.e.w2, "rsync -a build/ srv1:/local/scratch/proj/deployx/", "not under an allowed path"),
            (self.e.w2, "rsync -a build/ srv1:local/scratch/proj/deploy/x/", "not under an allowed path"),
            (self.e.w2, "rsync -a build/ srv1:~/deploy/x", "plain path"),
            (self.e.w2, "rsync -a build/ srv3:deploy/x/", "not under an allowed path"),  # a host with no targets
            (self.e.w2, "rsync -a build/ srv2:deploy/x/", "enabled = false"),
            (self.e.w2, "rsync -a --delete build/ srv1:deploy/x/", "--delete"),
            (self.e.w2, "rsync -a -e ssh build/ srv1:deploy/x/", "-e"),
            (self.e.w2, "rsync -a --rsync-path='sudo rsync' build/ srv1:deploy/x/", "--rsync-path"),
            (self.e.w2, "rsync -aL build/ srv1:deploy/x/", "-aL"),
            (self.e.w2, "rsync -a srv1:deploy/x/ build/", "one target"),
            (self.e.w2, "rsync -a ../w1/hello.txt srv1:deploy/x/", "own folder"),
            (self.e.w2, "rsync -a link/ srv1:deploy/x/", "own folder"),
            (self.e.w2, "rsync -a .cjt-exec srv1:deploy/x/", ".cjt-exec"),
            (self.e.w2, "rsync -a build/ srv1:deploy/x/ && ls", "whole command"),
            (self.e.w2, "rsync -a --files-from=bad.list build/ srv1:deploy/x/", "a plain path"),
            (self.e.w2, "rsync -a --files-from=abs.list build/ srv1:deploy/x/", "a plain path"),
            (self.e.w2, "rsync -a --files-from=link.list build/ srv1:deploy/x/", "leads outside"),
            (self.e.w2, "rsync -a --files-from=ok.list build/ ok.list srv1:deploy/x/", "one source folder"),
            (self.e.w2, "rsync -a hardlinked/ srv1:deploy/x/", "hard link"),
        ]
        for folder, command, reason in cases:
            with self.subTest(command=command):
                code, _, err = self.e.client(folder, "-n", "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(len(get(self.e.rsync_log).splitlines()), 2, "a refused copy reached rsync")
        # 8 Dec (Servers 124628Z): a single file into the allowed path itself, written with its slash, is accepted
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a build/app.py srv1:deploy/")
        self.assertEqual(code, 0, err)
        calls = get(self.e.rsync_log).splitlines()
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[2].endswith(f" {os.path.realpath(build)}/app.py srv1.example:deploy/"), calls[2])
        # 8 Dec (Tero 133301Z): an absolute target, listed in copy_targets (abacus-2's /local/scratch/…)
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a build/app.py srv1:/local/scratch/proj/deploy/")
        self.assertEqual(code, 0, err)
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a build/ srv1:/local/scratch/proj/deploy/g/")
        self.assertEqual(code, 0, err)
        calls = get(self.e.rsync_log).splitlines()
        self.assertEqual(len(calls), 5)
        self.assertTrue(calls[3].endswith(" srv1.example:/local/scratch/proj/deploy/"), calls[3])
        self.assertTrue(calls[4].endswith(" srv1.example:/local/scratch/proj/deploy/g/"), calls[4])

    def test_doc_targets_take_documentation_only(self):
        """11 Dec (owner, Tero 20261211T111614Z): a shared folder takes README.md and example.py beside what is
        shared, and never a wheel, an archive, a folder or a link."""
        os.environ["SSH_AUTH_SOCK"] = "/test/agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        docs = os.path.join(self.e.w2, "docs")
        os.makedirs(os.path.join(docs, "sub"))
        for n in ("README.md", "example.py", "Guide.PDF", "pkg-1.0-py3-none-any.whl", "run.sh", "sub/x.md"):
            put(os.path.join(docs, n), "x\n")
        os.symlink(os.path.join(docs, "pkg-1.0-py3-none-any.whl"), os.path.join(docs, "link.md"))
        put(os.path.join(docs, "list"), "README.md\n")
        code, out, err = self.e.client(self.e.w2, "-n", "mac",
                                       "rsync -a docs/README.md docs/example.py docs/Guide.PDF srv1:/home/share/wheels/")
        self.assertEqual(code, 0, err)
        calls = get(self.e.rsync_log).splitlines()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith(" srv1.example:/home/share/wheels/"), calls[0])
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a docs/README.md srv1:/home/share/wheels/v2/")
        self.assertEqual(code, 0, err)                                  # a subfolder of it: documentation as well
        cases = [
            ("rsync -a docs/pkg-1.0-py3-none-any.whl srv1:/home/share/wheels/", "documentation only"),
            ("rsync -a docs/run.sh srv1:/home/share/wheels/", "documentation only"),
            ("rsync -a docs/README.md docs/run.sh srv1:/home/share/wheels/", "documentation only"),
            ("rsync -a docs/sub srv1:/home/share/wheels/x/", "documentation only"),     # a folder, even of .md
            ("rsync -a docs/sub/ srv1:/home/share/wheels/", "single files only"),
            ("rsync -a docs/link.md srv1:/home/share/wheels/", "documentation only"),   # a .md link to a wheel
            ("rsync -a --files-from=docs/list docs/ srv1:/home/share/wheels/x/", "no --files-from"),
            ("rsync -a docs/README.md srv1:/home/share/wheelsx/", "documentation only)"),  # listed in the refusal
            ("rsync -a docs/README.md srv1:/home/share/", "not under an allowed path"),
        ]
        for command, reason in cases:
            with self.subTest(command=command):
                code, _, err = self.e.client(self.e.w2, "-n", "mac", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(len(get(self.e.rsync_log).splitlines()), 2, "a refused copy reached rsync")
        # the ordinary targets are unchanged: a wheel may still go to deploy/
        code, out, err = self.e.client(self.e.w2, "-n", "mac", "rsync -a docs/pkg-1.0-py3-none-any.whl srv1:deploy/")
        self.assertEqual(code, 0, err)

    def test_relay_copy(self):
        """9 Dec (Claudio's directive, Tero 101608Z): server to server with his key, in an agent of the copy's own
        limited to this hop, forwarded alone; held every time; never --delete."""
        os.environ["SSH_AUTH_SOCK"] = "/test/main-agent.sock"
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        cmd = "rsync -a --partial /data/chains/cardano/ srv1:/archive/box1/cardano/"
        code, _, err = self.e.client(self.e.w2, "-n", "box1", cmd)
        self.assertEqual(code, 76, err)                                         # held for the owner
        self.assertIn("relay copy", err)
        self.assertFalse(os.path.exists(self.e.agent_log))                    # nothing started yet
        self.assertFalse(os.path.exists(self.e.ssh_log))
        msgs = os.listdir(self.e.messages)
        self.assertEqual(len(msgs), 1)
        self.assertIn(cmd, get(os.path.join(self.e.messages, msgs[0])))
        rid = [n for n in os.listdir(os.path.join(self.e.w2, ".cjt-exec", "in")) if n.endswith(".pending")][0][:-8]
        put(os.path.join(self.e.approvals, rid + ".ok"), "approver\n")
        code, out, err = self.e.client(self.e.w2, "wait", rid)
        self.assertEqual(code, 0, err)
        agent = get(self.e.agent_log).splitlines()
        sock = agent[0].split()[-1]
        self.assertEqual(agent[0], f"AGENT -D -a {sock}")
        self.assertTrue(sock.startswith(os.path.join(self.e.logs, "relay") + "/"), sock)
        hk = agent[1].split(" -H ")[1].split()[0]
        self.assertEqual(agent[1], f"ADD SOCK={sock} --apple-use-keychain -q -t 7500 -H {hk} -h cjt-relay-source "
                                   f"-h cjt-relay-source>bdlt@cjt-relay-target {self.e.keys}/id_test.pem")
        self.assertEqual(agent[2:], ["cjt-relay-source ssh-ed25519 AAAAbox1key",
                                     "cjt-relay-target ssh-rsa AAAAsrv1rsa", "cjt-relay-target ssh-ed25519 AAAAsrv1key+/="])
        ssh = get(self.e.ssh_log).splitlines()
        self.assertIn(f"ForwardAgent={sock}", ssh)                         # only the copy's agent is forwarded
        self.assertEqual(ssh[ssh.index("--") - 1], "box1.example")
        call = get(self.e.rsync_log).splitlines()[-1]
        self.assertTrue(call.startswith("AGENT=/test/main-agent.sock -a --partial -e ssh -F /dev/null "), call)
        for part in ("-o IdentityFile=/dev/null/none", "-o StrictHostKeyChecking=yes",
                     "-o UserKnownHostsFile=/dev/null", "-o HostKeyAlias=cjt-relay-target",
                     "-o HostKeyAlgorithms=ssh-ed25519",
                     '-o "KnownHostsCommand=/bin/echo cjt-relay-target ssh-ed25519 AAAAsrv1key+/="',
                     " -p 2222 -l bdlt /data/chains/cardano/ srv1.real:/archive/box1/cardano/"):
            self.assertIn(part, call)
        self.assertNotIn("--delete", call)
        self.assertIn("GUARD --", get(self.e.guard_log))
        self.assertEqual(os.listdir(os.path.join(self.e.logs, "relay")), [])    # the agent and its files are gone
        self.assertTrue(any("\trelay\trelay box1 -> srv1:/archive/box1/cardano/\tAPPROVED approver; 0\t" in l
                            for l in self.e.log_lines()))
        os.makedirs(os.path.join(self.e.w2, "again"))
        self.e.bridge_once()                                                  # approved once only
        self.assertEqual(len(get(self.e.rsync_log).splitlines()), 1)
        # refusals: nothing is held, nothing starts
        cases = [
            (self.e.w2, "rsync -a --delete /data/chains/x/ srv1:/archive/box1/x/", "--delete"),
            (self.e.w2, "rsync -a -e ssh /data/chains/x/ srv1:/archive/box1/x/", "-e"),
            (self.e.w2, "rsync -a /etc/ srv1:/archive/box1/x/", "not under an allowed source"),
            (self.e.w2, "rsync -a /data/chains/ srv1:/archive/box1/x/", "not under an allowed source"),
            (self.e.w2, "rsync -a /data/chains/../../etc/ srv1:/archive/box1/x/", "plain absolute"),
            (self.e.w2, "rsync -a data/chains/x/ srv1:/archive/box1/x/", "plain absolute"),
            (self.e.w2, "rsync -a /data/chains/x/ srv1:/archive/box1/", "not under an allowed target"),
            (self.e.w2, "rsync -a /data/chains/x/ srv1:/archive/other/", "not under an allowed target"),
            (self.e.w2, "rsync -a /data/chains/x/ srv1:archive/box1/x/", "not under an allowed target"),
            (self.e.w2, "rsync -a /data/chains/x/ srv1.long:/archive/box1/../../x/", "plain path"),
            (self.e.w2, "rsync -a --files-from=l /data/chains/x/ srv1:/archive/box1/x/", "--files-from"),
            (self.e.acct, "rsync -a /data/chains/x/ srv1:/archive/box1/x/", "may not ask for relay copies"),
        ]
        for folder, command, reason in cases:
            with self.subTest(command=command):
                code, _, err = self.e.client(folder, "-n", "box1", command)
                self.assertEqual(code, 126, err)
                self.assertIn(reason, err)
        self.assertEqual(len(os.listdir(self.e.messages)), 1, "a refused relay copy was held")
        # an rsync to a host that is not paired with this one goes the ordinary way: held as a push
        code, _, err = self.e.client(self.e.w2, "-n", "box1", "rsync -a /data/chains/x/ srv3:/archive/box1/x/")
        self.assertEqual(code, 76, err)
        self.assertIn("push", err)
        # the key does not load: an error, no ssh, and the agent is gone
        os.environ["FAKE_SSH_ADD_FAIL"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_SSH_ADD_FAIL", None)
        os.unlink(self.e.ssh_log)
        inbox = os.path.join(self.e.w2, ".cjt-exec", "in")
        before = set(os.listdir(inbox))
        code, _, err = self.e.client(self.e.w2, "-n", "box1", cmd)
        self.assertEqual(code, 76, err)
        rid = [n for n in set(os.listdir(inbox)) - before if n.endswith(".pending")][0][:-8]
        put(os.path.join(self.e.approvals, rid + ".ok"), "approver\n")
        code, _, err = self.e.client(self.e.w2, "wait", rid)
        self.assertEqual(code, 125, err)
        self.assertIn("could not take the key", err)
        self.assertFalse(os.path.exists(self.e.ssh_log))
        self.assertEqual(os.listdir(os.path.join(self.e.logs, "relay")), [])

    def test_home_lan_instead_of_tailscale(self):
        """9 Dec (Claudio, Tero 132703Z): at home the box's LAN address, else its Tailscale one; the host-key name is
        the same either way, so one known_hosts entry serves both."""
        b = X.Bridge(self.e.config)
        os.makedirs(b.log_dir, exist_ok=True)                           # serve() makes it; this test logs directly
        self.assertFalse(b.port_open("192.0.2.1", 22))                  # TEST-NET: never answers
        self.assertNotEqual(b.probe.error, "")                          # and says why, for the log
        hosts, err = b.remote_hosts()
        self.assertIsNone(err)
        nas = hosts["nas"]
        probes = []
        b.port_open = lambda ip, port: probes.append((ip, port)) or True
        b.source_address = lambda ip: "192.0.2.4"                       # away: another network
        self.assertEqual(b.ssh_opts(nas), ["-o", "HostName=100.64.0.9", "-o", "HostKeyAlias=nas.ts.example"])
        self.assertEqual(probes, [])                                    # no port test when the address says away
        b.lan_cache.clear()
        b.source_address = lambda ip: "198.51.100.13"                   # home
        self.assertEqual(b.ssh_opts(nas), ["-o", "HostName=198.51.100.7", "-o", "HostKeyAlias=nas.ts.example"])
        self.assertEqual(probes, [("198.51.100.7", 22)])
        b.ssh_opts(nas)
        self.assertEqual(len(probes), 1)                                # kept for 60 s
        b.lan_cache.clear()
        b.port_open = lambda ip, port: False                            # same prefix, but not our LAN
        self.assertEqual(b.ssh_opts(nas), ["-o", "HostName=100.64.0.9", "-o", "HostKeyAlias=nas.ts.example"])
        b.lan_cache.clear()

        def refused(ip, port):                                          # 10 Dec: what macOS's Local Network gives
            b.probe.error, b.probe.errno = "No route to host", X.errno.EHOSTUNREACH
            return False
        b.port_open = refused
        self.assertEqual(b.ssh_opts(nas), ["-o", "HostName=100.64.0.9", "-o", "HostKeyAlias=nas.ts.example"])
        routes = [l.split("\t")[3:7] for l in self.e.log_lines() if "\troute\t" in l]   # one line per change
        via = f" [{os.path.basename(b.lan_probe) if b.lan_probe else 'python'}]"   # nc on macOS (10 Dec)
        self.assertEqual(b.lan_probe, "/usr/bin/nc" if sys.platform == "darwin" else "")
        hint = (f"; if Terminal reaches it, macOS Local Network refuses this job ({X.running_binary()})"
                if sys.platform == "darwin" else "")
        self.assertEqual(routes, [
            ["nas", "route", "tailscale", "the Mac sends to 198.51.100.7 from 192.0.2.4"],
            ["nas", "route", "lan", "from 198.51.100.13; 198.51.100.7:22 answers" + via],
            ["nas", "route", "tailscale", "from 198.51.100.13; 198.51.100.7:22 does not answer (no answer)" + via],
            ["nas", "route", "tailscale",
             "from 198.51.100.13; 198.51.100.7:22 does not answer (No route to host)" + via + hint]])
        self.assertTrue(os.path.isfile(X.running_binary()))
        argv, _ = b.build(b.host_info("nas", "run"), "run", "true", None, None, self.e.w2)
        self.assertEqual(argv[-4:-2], ["HostKeyAlias=nas.ts.example", "nas.example"])
        self.assertEqual(b.ssh_opts(hosts["srv1"]), [])                 # hosts without lan: unchanged
        with open(self.e.config) as f:
            good = f.read()
        for bad in ('{ prefix = "198.51.100.", hostname = "10.0.0.1" }', '{ prefix = "x", hostname = "198.51.100.7" }',
                    '{ prefix = "198.51.100.", hostname = "198.51.100.7", port = 2 }'):
            with self.subTest(lan=bad):
                put(self.e.config, good.replace('{ prefix = "198.51.100.", hostname = "198.51.100.7" }', bad))
                bb = X.Bridge(self.e.config)
                bb.dry = True                                           # writes no log (no log folder here)
                _, err = bb.remote_hosts()
                self.assertIn("hosts.nas.lan", err or "")
        put(self.e.config, good)

    def test_checkouts_under_build_are_not_workers(self):
        """6 Dec 15:01Z: from inside build/<project> (which has its own CLAUDE.md) the script spooled there, and the
        bridge never answered. Such a spool must not be taken either: checked-out code sends no requests."""
        proj = os.path.join(self.e.w1, "build", "proj")
        os.makedirs(os.path.join(proj, "sub"))
        put(os.path.join(proj, "CLAUDE.md"), "a checked-out project\n")
        code, out, err = self.e.client(self.e.w1, "-n", "mac", "pwd", cwd=os.path.join(proj, "sub"))
        self.assertEqual(code, 0, err)                                       # spooled in w1, the worker
        self.assertFalse(os.path.exists(os.path.join(proj, ".cjt-exec")))
        forged = os.path.join(proj, ".cjt-exec", "out")
        os.makedirs(forged)
        os.makedirs(os.path.join(proj, ".cjt-exec", "in"))
        marker = os.path.join(self.e.root, "MARKER")
        rid = "20261206T150000Z-1-0000beef"
        put(os.path.join(forged, rid + ".cmd"), f"touch {marker}")
        put(os.path.join(forged, rid + ".req"), "v=1\nop=run\nhost=mac\ntimeout=\ndetach=0\nout=\ncwd=\nstdin=0\n")
        self.e.bridge_once()
        self.assertFalse(os.path.exists(marker), "a request from under build/ ran")
        self.assertTrue(os.path.exists(os.path.join(forged, rid + ".req")), "a request from under build/ was taken")
        self.assertTrue(any("under a build/ folder" in l for l in self.e.log_lines()))

    def test_no_worker_folder_refuses_at_once(self):
        """6 Dec 15:59Z: from a folder with no CLAUDE.md above it (the Milestones messages folder) the script spooled
        in the current folder, where no bridge looks, and hung until its timeout. It must refuse at once instead."""
        stray = os.path.join(self.e.root, "stray", "messages")
        os.makedirs(stray)
        up, found = stray, False
        while up != os.path.dirname(up):
            found = found or os.path.exists(os.path.join(up, "CLAUDE.md"))
            up = os.path.dirname(up)
        if found:
            self.skipTest("a CLAUDE.md above the test folder")
        code, _, err = self.e.client(self.e.w1, "-n", "mac", "pwd", cwd=stray)
        self.assertEqual(code, 125, err)
        self.assertIn("no worker folder", err)
        self.assertFalse(os.path.exists(os.path.join(stray, ".cjt-exec")))

    def test_a_new_spool_is_announced(self):
        """The first request from a folder says where its spool is, so a wrong folder shows at once."""
        sub = os.path.join(self.e.w1, "deep", "er")
        os.makedirs(sub)
        shutil.rmtree(os.path.join(self.e.w1, ".cjt-exec"), ignore_errors=True)
        code, _, err = self.e.client(self.e.w1, "-n", "mac", "pwd", cwd=sub)
        self.assertEqual(code, 0, err)
        self.assertIn("new spool", err)
        code, _, err = self.e.client(self.e.w1, "-n", "mac", "pwd", cwd=sub)
        self.assertEqual(code, 0, err)
        self.assertNotIn("new spool", err)

    def test_a_restart_answers_the_requests_it_cut(self):
        """6 Dec: a restart 4 s after a push was taken left the worker waiting with no answer."""
        code, _, err = self.e.client(self.e.w1, "-n", "mac", "ls")           # an answered request
        self.assertEqual(code, 0, err)
        b = X.Bridge(self.e.config)
        cut = "20261206T135511Z-3325-56064198"
        keep = os.path.join(b.log_dir, "requests", cut)
        os.makedirs(keep)
        put(os.path.join(keep, "cmd"), "git push origin v1")
        b.scan()
        w1 = next(f for f in b.spools if os.path.realpath(f) == os.path.realpath(self.e.w1))
        put(os.path.join(keep, "folder"), w1)                                # as take() writes it
        old = os.path.join(b.log_dir, "requests", "20261206T120000Z-1-00000000")   # kept before this fix: no folder
        os.makedirs(old)
        b.orphans()
        done = os.path.join(self.e.w1, ".cjt-exec", "in", cut + ".done")
        self.assertIn("restarted", get(done))
        self.assertIn(f"exit={X.EXIT_BRIDGE}", get(done))
        self.assertTrue(os.path.exists(os.path.join(keep, "answered")))
        lost = [l for l in self.e.log_lines() if "LOST in a restart" in l]
        self.assertEqual(len(lost), 1, lost)                                 # not the answered one, not the old one
        b.orphans()                                                          # a second start says nothing more
        self.assertEqual(len([l for l in self.e.log_lines() if "LOST in a restart" in l]), 1)

    def test_a_hanging_checker_does_not_hang_the_bridge(self):
        """6 Dec: a checker that times out with a child still holding its pipes must not hold a thread for ever."""
        hang = self.e._script("hang", "#!/bin/sh\nsleep 120 &\nsleep 120\n")
        b = X.Bridge(self.e.config)
        b.checker, b.checker_timeout = hang, 1
        t0 = time.monotonic()
        rc, out, err = b.run_checker("owner", self.e.w1)
        self.assertLess(time.monotonic() - t0, 15)
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("no answer", err)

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

    def test_held_host_holds_every_command(self):
        """The wrapper's split (the owner, 6 Dec): on the user with sudo, even a read waits for the owner."""
        code, _, err = self.e.client(self.e.w2, "-n", "srv4", "ls")
        self.assertEqual(code, 76, err)
        self.assertIn("held host", err)
        self.assertFalse(os.path.exists(self.e.ssh_log))                     # nothing reached the server
        rid = [n for n in os.listdir(os.path.join(self.e.w2, ".cjt-exec", "in")) if n.endswith(".pending")][0][:-8]
        put(os.path.join(self.e.approvals, rid + ".ok"), "approver\n")
        code, _, err = self.e.client(self.e.w2, "wait", rid)
        self.assertEqual(code, 0, err)
        self.assertIn("srv4.example", get(self.e.ssh_log).splitlines())      # ran once, after the OK
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", "echo free")     # other hosts are not held
        self.assertEqual(code, 0, err)

    def test_rpc_read_on_a_chain_host(self):
        """16 Dec, item 120: on an rpc_read_hosts host a JSON-RPC read of the node runs without the owner, as a read
        (no shell, curl -q, through the wrapper), with a run or a read grant; a write method waits as before; elsewhere
        nothing changes; a held host still holds it."""
        self.e._script("curl", '#!/bin/sh\necho "CURL $*"\n')            # box1's PATH starts with the test's bin
        kit = json.loads(get(self.e.kit))
        kit["grants"]["w1"]["box1"] = "read"
        put(self.e.kit, json.dumps(kit))
        rpc = TestChecks.RPC
        read = f"curl -s -H content-type:application/json -d '{rpc % 'eth_blockNumber'}' http://127.0.0.1:8545"
        for folder in (self.e.w2, self.e.w1):                            # a run grant, then a read grant
            with self.subTest(worker=os.path.basename(folder)):
                code, out, err = self.e.client(folder, "-n", "box1", read)
                self.assertEqual(code, 0, err)
                self.assertEqual(out.decode(), f"CURL -q -s -H content-type:application/json --data-binary "
                                               f"{rpc % 'eth_blockNumber'} http://127.0.0.1:8545\n")
                sent = get(self.e.ssh_log).splitlines()[-1]
                self.assertNotIn(" -c ", sent)                            # no shell on the host
                self.assertIn("GUARD --", get(self.e.guard_log))          # under the host's wrapper
        self.assertEqual(len([l for l in self.e.log_lines() if "\tbox1\tread\t" in l and "rpc read" in l]), 2)
        os.unlink(self.e.ssh_log)
        send = f"curl -s -d '{rpc % 'eth_sendRawTransaction'}' http://127.0.0.1:8545"
        code, _, err = self.e.client(self.e.w2, "-n", "box1", send)       # run grant: to the owner
        self.assertEqual(code, 76, err)
        self.assertIn("eth_sendRawTransaction is not a read", err)
        code, _, err = self.e.client(self.e.w1, "-n", "box1", send)       # read grant: refused
        self.assertEqual(code, 126, err)
        code, _, err = self.e.client(self.e.w2, "-n", "box1", read + " | head -1")     # only alone
        self.assertEqual(code, 76, err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", read)       # not an rpc host: held, as before
        self.assertEqual(code, 76, err)
        self.assertIn("'curl' sending data", err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv4", read)       # a held host holds it too
        self.assertEqual(code, 76, err)
        self.assertIn("held host", err)
        self.assertFalse(os.path.exists(self.e.ssh_log))                  # none of these reached a server

    def test_exact_line_runs_without_the_owner(self):
        """17 Dec (the owner: container rebuilds need not wait for him): an exact_run line runs unheld for its worker on
        its hosts, with a run grant, through the wrapper; any other text, worker, grant or host waits or is refused as
        before; a held host still holds it."""
        self.e._script("sudo", '#!/bin/sh\necho "SUDO $*"\n')            # box1's PATH starts with the test's bin
        line = "sudo -n /usr/local/bin/stack rebuild app"
        code, out, err = self.e.client(self.e.w2, "-n", "box1", line)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.decode(), "SUDO -n /usr/local/bin/stack rebuild app\n")
        self.assertIn("GUARD --", get(self.e.guard_log))                  # under the host's wrapper
        self.assertEqual(len([l for l in self.e.log_lines() if "\tbox1\trun\t" in l and "exact line" in l]), 1)
        os.unlink(self.e.ssh_log)
        for other in (line + " other", line + "; id", line + " && id", "sudo -n /usr/local/bin/stack rebuild bpp",
                      "sudo  -n /usr/local/bin/stack rebuild app", "sudo -n /usr/local/bin/stack check app"):
            with self.subTest(other=other):
                code, _, err = self.e.client(self.e.w2, "-n", "box1", other)   # not the line: held, as before
                self.assertEqual(code, 76, err)
                self.assertIn("privilege", err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", line)       # not one of its hosts: held
        self.assertEqual(code, 76, err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv4", line)       # a held host holds it too
        self.assertEqual(code, 76, err)
        self.assertIn("held host", err)
        code, _, err = self.e.client(self.e.w2, "-n", "mac", line)        # never on the Mac
        self.assertEqual(code, 76, err)
        kit = json.loads(get(self.e.kit))
        kit["grants"]["w1"]["box1"] = "read"
        put(self.e.kit, json.dumps(kit))
        code, _, err = self.e.client(self.e.w1, "-n", "box1", line)       # another worker, a read grant: refused
        self.assertEqual(code, 126, err)
        self.assertFalse(os.path.exists(self.e.ssh_log))                  # none of these reached a server

    def test_one_bridge_per_log_folder(self):
        """13 Dec: the bridge may run from a tmux session (cjt-execd-run) as well as from launchd: a second one on the
        same log folder stops at once with exit 3, and the first keeps serving. The lock goes with the process."""
        first = subprocess.Popen([sys.executable, BRIDGE, "--config", self.e.config],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            lock = os.path.join(self.e.logs, "cjt-execd.lock")
            for _ in range(200):
                if os.path.exists(lock) and get(lock).strip() == str(first.pid):
                    break
                time.sleep(0.05)
            self.assertEqual(get(lock).strip(), str(first.pid), "the first bridge wrote no lock")
            second = subprocess.run([sys.executable, BRIDGE, "--config", self.e.config, "--once"],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(second.returncode, 3, second.stderr)
            self.assertIn(f"another bridge is running (pid {first.pid}", second.stderr)
            self.assertIsNone(first.poll())                                    # the first one still serves
        finally:
            first.terminate()
            first.wait(timeout=10)
        self.e.bridge_once()                                                   # free again once it has gone

    def test_host_bound_hold(self):
        """12 Dec: a [[hold]] with hosts = [...] holds only there (the alias finds the same host); elsewhere it runs."""
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", "mv a b")
        self.assertEqual(code, 76, err)
        self.assertIn("'mv' waits for the owner's OK", err)
        code, _, err = self.e.client(self.e.w2, "-n", "srv1.long", "chmod 644 /etc/x")
        self.assertEqual(code, 76, err)
        self.assertIn("outside /work/srv1/", err)
        self.assertFalse(os.path.exists(self.e.ssh_log))                     # nothing reached the server
        code, _, err = self.e.client(self.e.w2, "-n", "srv1", "chmod 644 /work/srv1/a || echo ran")
        self.assertEqual(code, 0, err)                          # sent on (the fake server has no such file)
        self.assertIn("srv1.example", get(self.e.ssh_log).splitlines())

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

    def test_a_reused_id_keeps_the_first_answer(self):
        spool = os.path.join(self.e.w2, ".cjt-exec")
        for d in ("out", "in"):
            os.makedirs(os.path.join(spool, d))
        rid = "20261121T000000Z-9-abcd"
        for text in ("first", "second"):
            put(os.path.join(spool, "out", rid + ".cmd"), f"echo {text}")
            put(os.path.join(spool, "out", rid + ".req"), "v=1\nop=run\nhost=mac\n")
            self.e.bridge_once()
        self.assertIn("status=ok", get(os.path.join(spool, "in", rid + ".done")))
        self.assertEqual(get(os.path.join(spool, "in", rid + ".out")), "first\n")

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
