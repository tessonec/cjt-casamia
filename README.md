# cjt-casamia

One command to keep the same shell setup (zsh, prompt, screen, tmux, mc, ssh config ...) on every machine
you use: Mac, Linux servers, NAS boxes with Entware, for your user and for root.

`cjt-casamia` is a thin wrapper around [chezmoi](https://www.chezmoi.io) and git, so you never run either
yourself. This repository holds only the script; your configurations live in a **private** repository of
your own (by default `git@github.com:tessonec/cjt-dotfiles.git`; set `CASAMIA_REPO_SSH` and
`CASAMIA_REPO_WEB` to use yours).

## New machine

```sh
curl -fsSL https://raw.githubusercontent.com/tessonec/cjt-casamia/main/cjt-casamia | sh -s init
sudo cjt-casamia init        # the same for root (Linux, NAS)
```

An account that already has an SSH key on GitHub uses it (and can push). Any other account gets a
read-only deploy key: `init` creates it, prints it with the link where to add it, and waits.

## Commands

| Command | What it does |
|---|---|
| `init` | install chezmoi, set up access, apply the configurations; also repairs a half-set-up machine |
| `pull` / `push` / `sync` | fetch and apply / publish local edits / both |
| `add FILE...` | start managing more files |
| `edit FILE` | edit a managed file (templates too) and apply |
| `status`, `diff`, `apply` | what differs; preview; apply the local copy |
| `reset` | throw away local changes and match the repository exactly |
| `auto on/off` | background pull at shell start, at most every 12 h |

`cjt-statusinfo` (uptime, IP) feeds the screen and tmux status bars on Linux, NAS and macOS.

## cjt-exec (in development)

A bridge for sandboxed AI workers that need to run a command on the Mac or on a server:

```sh
cjt-exec <host> '<command>'          # e.g. cjt-exec mac 'git status'
```

- **`cjt-exec`** (the worker side, POSIX sh) holds no key and opens no connection. It leaves the request in
  the worker's own folder (`.cjt-exec/out/`) and waits for the answer (`.cjt-exec/in/`).
- **`cjt-execd`** (the bridge, Python 3.11+, standard library only) runs outside every sandbox as the Mac's
  user. For each request it:
  1. finds out who is asking from the folder, not from the worker;
  2. checks that worker's grant for the host (read or run);
  3. refuses deleting, privilege, pushing, sending, keys and service changes, and holds them for the owner's OK;
  4. runs the command locally (under `sandbox-exec`) or over ssh, through the host's own wrapper;
  5. logs one line per request.
- **Holds:** a `[[hold]]` list in the config names further commands that wait for the owner's OK.
- **Cloud chats** (optional, off by default): signed request files in a synced folder, with one key per chat. They
  never run anything on the Mac.
- **Config:** every path comes from a TOML config (see the top of `cjt-execd`).
- **Tests:** `python3 tests/test_cjt_exec.py` (temporary folders and fakes only).
