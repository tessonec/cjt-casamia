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
