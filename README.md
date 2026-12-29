# Overview

Debian dotfiles for a WSL2-based setup.

## Clone and Run

In WSL, install `apt` packages and basic Bash profile in one command:

```bash
curl -s https://raw.githubusercontent.com/dannybrown37/dotfiles/main/bootstrap.sh | bash
```

## Install Options

The output of `just` in the root directory:

<!-- make:start -->

```
Usage: just [option]

Start Here:
  bootstrap       Full machine setup (apt, bash, cli-tools, python, password-store)
  extras          Languages, editors, and opt-in tools, with ✓ for installed

Environment-Specific:
  vscode          Link VS Code settings, then pick extensions (✓ = installed)
  windows         Windows-side tools (winget, npm, uv, win32yank, net-rescue, talon), with ✓ for installed
  gnome           Install Gnome extensions (dash-to-dock, just-perfection)
  talon           Copy talon/ voice commands into Talon's user dir on Windows

Secrets (requires GPG keys):
  secrets-save    Save local secrets to password-store, push to private repo
  secrets-load    Pull private repo, load secrets from password-store to local files

Verification:
  qa              Run every prek hook, then all tests (also callable alone: just check, just test)
  audit           Audit this machine against every dotfiles dependency (read-only)
  git-doctor      Diagnose a refused git push -- credentials, remotes, transport (read-only)
  net-doctor      Diagnose a dead network -- link, IP, gateway, internet, DNS (read-only, works offline)
  bench-shell     Benchmark interactive shell startup time
  usage           What I use and what to trim, from atuin history: --days N, --unused, --json (read-only)
```

<!-- make:end -->

## Commands Available

Commands are auto-documented with a # @doc comment on the same line as the command definition.

<!-- @doc:commands:start -->

| Command | Description | Source |
| --- | --- | --- |
| `ahk` | Start AutoHotkey (ahk/main.ahk); ahk --help for more (Windows only) | `config/.bash_aliases` |
| `app_toggle` | Ctrl+Shift+X/C/D - Toggle focus for VS Code / Chrome / Teams; Alt+A - jump to tmux in VSCode's terminal; Alt+S - same, but to the spotify_player tmux window | `ahk/app_toggle.ahk` |
| `asciinema` | Record and replay terminal sessions | asciinema rec session.cast | `bin/stubs.sh` |
| `atuin` | Shell history search/sync (replaces Ctrl+R) | atuin search | `bin/stubs.sh` |
| `autocorrect` | Fixes ~7,000 common typos as you type, everywhere except VS Code and terminals (community list, fetched by `ahk`) | `ahk/autocorrect.ahk` |
| `awsconfig` | Edit AWS config file in Neovim | `config/.bash_aliases` |
| `beep` | Play a beep sound (Windows only) | `config/.bash_aliases` |
| `bl` | Alias for backlog command from skill-tree | `config/.bash_aliases` |
| `bubblewrap` | Run a command in a sandbox | bwrap --ro-bind / / <cmd> | `bin/stubs.sh` |
| `cartoon` | Compress noisy CLI output for AI agents | cartoon pytest | `bin/stubs.sh` |
| `cb` | Copy stdin to clipboard. <command> | cb | `config/.bash_aliases` |
| `cdf` | Code Dot Files: Open the dotfiles repo in VSCode | `config/.bash_aliases` |
| `cdp` | Cd to any project directory from anywhere (with tab autocomplete) | `bin/cdp.sh` |
| `chafa` | Render an image as terminal ANSI art -- powers `screenshot pick` previews | chafa <image> | `bin/stubs.sh` |
| `chrome` | Alt+C in Chrome - copy the current tab as a markdown link, tracking params stripped | `ahk/chrome.ahk` |
| `chrome` | Google Chrome browser | chrome <url> | `bin/stubs.sh` |
| `cht` | Query cht.sh for info on many technologies | `bin/chtsh.sh` |
| `claude` | Claude Code coding agent | claude | `bin/stubs.sh` |
| `clip` | Copy a screen recording to OneDrive with fzf selection: clip [--reset] | `bin/clip.sh` |
| `cmds` | Search all commands, aliases, and AHK hotkeys via fzf | `bin/cmds.sh` |
| `copilot` | GitHub Copilot CLI coding agent | copilot | `bin/stubs.sh` |
| `cowsay` | ASCII cow speech bubbles | echo hi | cowsay | `bin/stubs.sh` |
| `croc` | Send files between machines securely | croc send <file> | `bin/stubs.sh` |
| `delta` | Syntax-highlighting pager for git diffs (replaces less) | `bin/stubs.sh` |
| `deno` | Deno JavaScript/TypeScript runtime | deno run <file> | `bin/stubs.sh` |
| `difftastic` | Diff that understands syntax | difft <old> <new> | `bin/stubs.sh` |
| `docker-doctor` | Diagnose why the docker CLI can't reach a daemon (Engine or Desktop) | docker-doctor | `bin/docker.sh` |
| `docker-up` | Start the docker daemon (Engine service or Desktop) and block until it answers | docker-up [timeout_seconds] | `bin/docker.sh` |
| `docker` | Containers -- Docker Engine in WSL or Docker Desktop on Windows | just extras docker-engine | `bin/stubs.sh` |
| `dotaudit` | Audit system for dotfile setup compliance | `config/.bash_aliases` |
| `du` | Disk usage sorted and human-readable | `config/.bash_aliases` |
| `epoch_timestamp` | Print the current epoch timestamp in milliseconds, copy to clipboard | `bin/timestamps.sh` |
| `eza` | Modern ls replacement with git status and icons | `bin/stubs.sh` |
| `faker` | Generate fake test data | faker name | `bin/stubs.sh` |
| `fastfetch` | System info summary (neofetch successor) | fastfetch | `bin/stubs.sh` |
| `fd` | Fast find that respects .gitignore | fd <pattern> | `bin/stubs.sh` |
| `fleet` | Alt+W - show/hide the always-warm fleet cockpit (agents, review radar, Ctrl+P palette) | `ahk/fleet.ahk` |
| `fleet` | Parallel Claude/Copilot agents in worktrees + review radar (bare: dashboard) | fleet new NAME -p "task" [--at 2:22am], fleet new --jira KEY [--autopilot], fleet pr NAME, fleet radar --review, fleet work, fleet cockpit, fleet gc [--yes] | `config/.bash_aliases` |
| `fzf` | Interactive fuzzy finder for any list | `bin/stubs.sh` |
| `gb` | Fuzzy-find and checkout a git branch | `config/.bash_aliases` |
| `gem` | Ask Gemini questions from the terminal (lazy-loaded on first use) | `bin/gem.sh` |
| `generate_random_uuid_and_put_in_clipboard` | Generate a random UUID and copy to clipboard | `bin/uuid.sh` |
| `gh-dash` | Terminal GitHub dashboard -- PRs, issues, notifications | gh-dash | `bin/stubs.sh` |
| `ghautomerge` | Enable auto-merge + auto-delete head branches: ghautomerge [owner/repo] | `bin/ghautomerge.sh` |
| `ghpr` | Push branch and open GitHub PR creation page in browser | ghprc [--draft] | `config/.bash_aliases` |
| `ghrun` | github-action-run: ghrun [repo] [workflow] | `bin/ghrun.sh` |
| `ghwatch` | github-action-watch: watch the current repo's in-progress CI | ghwatch [--any-branch] | `bin/ghwatch.sh` |
| `gh` | GitHub CLI -- PRs, issues, workflows, and more | `bin/stubs.sh` |
| `git-absorb` | Auto-fixup commits by matching hunks to the right commit | git-absorb | `bin/stubs.sh` |
| `git-open` | Open current repo/branch in browser | git-open [remote] [branch] | `bin/stubs.sh` |
| `git-sync` | Backs the git sync alias in config/.gitconfig | git sync | `scripts/git-sync.sh` |
| `gitdoctor` | Diagnose why a GitHub push is refused (HTTPS chain or SSH): gitdoctor [repo-dir] | `config/.bash_aliases` |
| `gitlines` | Count lines of code in all files from current branch | `config/.bash_aliases` |
| `gitwf` | Show the git workflow cheat sheet (git start / ship / done) | `config/.bash_aliases` |
| `git_workflow` | Backs the git start/ship/fix/rescue/done/purge aliases in config/.gitconfig | git_workflow.sh help | `scripts/git_workflow.sh` |
| `glog` | Graph log of all branches | `config/.bash_aliases` |
| `glow` | Render markdown in the terminal | glow <file> | `bin/stubs.sh` |
| `glo` | Show last commit message (Git Log One-Line) | `config/.bash_aliases` |
| `gpup` | Push new branch and open PR in browser | `config/.bash_aliases` |
| `gp` | Git push; if remote is ahead, pull --rebase and push again | `config/.bash_aliases` |
| `grl` | List recent CI runs on current branch | `config/.bash_aliases` |
| `grw` | Watch CI run for current branch live | grw | `config/.bash_aliases` |
| `gsl` | Git stash list | `config/.bash_aliases` |
| `gsp` | Git stash pop | `config/.bash_aliases` |
| `gss` | Git stash save | `config/.bash_aliases` |
| `gwt` | git-worktree: gwt <add|list|rm|cd|bootstrap> [branch] [options] | `bin/gwt.sh` |
| `htmlq` | jq for HTML | htmlq <selector> < page.html | `bin/stubs.sh` |
| `httpie` | Friendly HTTP client (httpie) | http GET <url> | `bin/stubs.sh` |
| `hyperfine` | Benchmark commands head-to-head | hyperfine 'cmd1' 'cmd2' | `bin/stubs.sh` |
| `jless` | Pager for JSON | jless <file.json> | `bin/stubs.sh` |
| `just` | Command runner (modern Make alternative) | just <recipe> | `bin/stubs.sh` |
| `komo` | Reset komorebi window manager (Windows only) | `config/.bash_aliases` |
| `lazygit` | TUI git client | lg (alias) | `bin/stubs.sh` |
| `lg` | Open lazygit TUI | `config/.bash_aliases` |
| `lolcat` | Rainbow text | echo hi | lolcat | `bin/stubs.sh` |
| `media` | Read educational media in glow (links: refs links media) | `config/.bash_aliases` |
| `mentalmodels` | Read mental models in glow (links: refs links mental-models) | `config/.bash_aliases` |
| `mkwebapp` | Create a Chrome --app= shortcut on the Windows Desktop | mkwebapp <name> <url> [--taskbar] | `bin/mkwebapp.sh` |
| `mk` | Create a directory and cd into it | `bin/mk.sh` |
| `mprocs` | Run several commands side by side | mprocs 'cmd1' 'cmd2' | `bin/stubs.sh` |
| `mystats` | Top commands I typed, excluding Claude Code's atuin entries | mystats [count] | `config/.bash_aliases` |
| `neofetch` | Alias for fastfetch, for muscle memory | neofetch | `bin/stubs.sh` |
| `net-doctor` | Diagnose a dead network in order (link, IP, gateway, internet, DNS) and print each fix | net-doctor | `bin/net.sh` |
| `noteion` | Create Notion pages from the terminal (lazy-loaded on first use) | `bin/noteion.sh` |
| `open_url_in_browser` | Open a URL in the browser, system-agnostic | `bin/browser.sh` |
| `pass` | Password store -- manage secrets via GPG | pass show <name> | `bin/stubs.sh` |
| `pcb` | Print clipboard contents | `config/.bash_aliases` |
| `picker` | Alt+, - fuzzy-search every ,, snippet and bash alias, Enter inserts it into the window you were in | `ahk/picker.ahk` |
| `push_to_topic` | Push a message to ntfy.sh at a topic | push_to_topic <topic> <message> | `bin/ntfy.sh` |
| `push` | Push a message to ntfy.sh at $PERSONAL_ALERT_TOPIC | push <message> | `bin/ntfy.sh` |
| `quick_run` | Alt+P - show/hide an always-warm WSL terminal on the `quickrun` tmux session | `ahk/quick_run.ahk` |
| `refs` | Read references and repo guides in glow (bare: pick one) | refs [links] [media|mental-models] | `config/.bash_aliases` |
| `rescue` | Offline cheat sheet: network recovery, Hyper-V console, restarting WSL | rescue | `bin/net.sh` |
| `rg` | Fast regex search across files (ripgrep) | rg <pattern> | `bin/stubs.sh` |
| `rsync` | Copy and sync files locally or over SSH | rsync -av --progress <src>/ <dest>/ | `bin/stubs.sh` |
| `screenshot` | Take a Windows screenshot from WSL, or find existing ones: screenshot, screenshot open, screenshot latest, screenshot pick, screenshot move [dest] | `config/.bash_aliases` |
| `selection` | Alt+T - transform selected text (case, JSON, URL) from a keyboard menu; Alt+G - open selection (or clipboard) as URL / Jira key / Google search | `ahk/selection.ahk` |
| `shot` | Alias for screenshot | `config/.bash_aliases` |
| `socat` | Relay data between sockets, ports, and files | socat TCP-LISTEN:8080,fork TCP:host:80 | `bin/stubs.sh` |
| `song` | ,,song -- insert a Spotify link for the currently playing track | `ahk/hotstrings.ahk` |
| `song` | Copy the Spotify link for the currently playing track: song | `config/.bash_aliases` |
| `sorn` | ,,sorn -- insert "Song On Right Now" markdown for the currently playing track | `ahk/hotstrings.ahk` |
| `sorn` | Copy a "Song On Right Now" markdown blurb for the currently playing Spotify track: sorn | `config/.bash_aliases` |
| `src` | Reload bash configuration | `config/.bash_aliases` |
| `starship` | Cross-shell prompt with git/lang context | `bin/stubs.sh` |
| `terraform` | Provision infrastructure as code | terraform plan | `bin/stubs.sh` |
| `tldr` | Simplified man pages with practical examples | tldr <cmd> | `bin/stubs.sh` |
| `tmconf` | Reload tmux config | `config/.bash_aliases` |
| `tms` | Start or attach to tmux Session | `config/.bash_aliases` |
| `tmux` | Terminal multiplexer -- sessions, windows, panes | `bin/stubs.sh` |
| `tokei` | Count lines of code by language in current repo | `bin/stubs.sh` |
| `tree` | Show a tree view of files and directories | `config/.bash_aliases` |
| `utc_timestamp` | Print the current UTC timestamp in ISO format with microseconds, copy to clipboard | `bin/timestamps.sh` |
| `vc` | Vim cheatsheet fuzzy finder | `config/.bash_aliases` |
| `vsi` | Fuzzy find files and open in Neovim (git-aware) | `config/.bash_aliases` |
| `win32yank` | Fast Windows clipboard bridge for WSL | echo foo | win32yank.exe -i | `bin/stubs.sh` |
| `zoxide` | Smarter cd that learns your most-used directories (alias: cd) | `bin/stubs.sh` |
<!-- @doc:commands:end -->

### Directory Structure

<!-- @doc:structure:start -->
| Directory | Description |
| --- | --- |
| `ahk/` | AutoHotkey v2 scripts for Windows, run as one process from main.ahk |
| `aws/` | AWS helper scripts and configuration |
| `bin/` | Sourced shell scripts loaded into the current session |
| `config/` | Dotfiles (.bashrc, .gitconfig, .inputrc, .ruff.toml, .secrets) symlinked to ~ |
| `docs/` | Long-form documentation extracted from the README |
| `githooks/` | Tracked git hooks (core.hooksPath) -- forward pre-commit, commit-msg and pre-push to prek |
| `install/` | Bootstrap install scripts invoked via justfile recipes |
| `nvim/` | Neovim configuration (lazy.nvim, Lua) |
| `references/` | Reference documentation — mental models, LLM rules, and other persistent reference material |
| `scripts/` | Non-sourced standalone executable scripts |
| `talon/` | Talon voice commands (mode switching, fleet, tmux, slash commands), copied to Windows by just talon |
| `windows/` | Windows PowerShell network-rescue verbs and the offline rescue cheat sheet |
| `wsl/` | WSL-specific settings, functions, and komorebi config |

<!-- @doc:structure:end -->

### Bash Customizations

- Use Ctrl+J/Ctrl+K to scroll up and down through command history
- Use escape to clear current prompt entry
- bash-preexec hooks provide smart warnings, context awareness, and auto-activation

### Shell Startup Benchmark

Updated with `just bench-shell`:

<!-- bench:start -->
10 runs — min: 0.042s · median: 0.044s · avg: 0.045s · max: 0.052s (updated 2026-09-18)
<!-- bench:end -->

### Further Reading

- [Handling Secrets](docs/secrets.md) — password-store sync, manifest format, new machine setup
- [Multiple GitHub Accounts](docs/github-accounts.md) — identity routing, credential helpers, `gitdoctor`
- [Git Workflow](docs/git-workflow.md) — branch, PR, auto-merge on green CI (`gitwf` to view)
- [Fleet](docs/fleet.md) — dashboard for every Claude/Copilot session, agents in worktrees, local PR review radar, GitHub org / Jira / AWS alarms in the palette (`fleet`, Alt+W)

## Initial Windows Setup Notes

For when you're truly starting from scratch. `just windows --all` installs Windows Terminal, VS Code, AutoHotkey v2, and the rest of the winget-managed toolchain (plain `just windows` picks items one by one); only Chrome and the WSL distro itself are manual.

### Downloads

- [Google Chrome](https://www.google.com/search?q=google+chrome+download)

After WSL is up and this repo is cloned, run `just windows --all`, then `ahk && ahk startup` from WSL.

### Network Rescue (offline)

The fix for a dead network can't live on the internet, so it lives here. Run `just windows net-rescue` once, while things work: it copies `windows/` to `C:\Users\<you>\.dotfiles`, loads it from the PowerShell profile, and takes a first snapshot. The copy is on `C:` so it still works when WSL won't start.

| Command | Where | What |
| --- | --- | --- |
| `net-doctor` (or `just net-doctor`) | bash, PowerShell | Checks link, IPv4, gateway, internet by IP, DNS in order; prints the fix per failure with the real adapter name. Under WSL a failure hands over to the Windows doctor. |
| `rescue` (or `refs net-rescue`) | bash, PowerShell | Offline cheat sheet (`windows/net-rescue.md`): network recovery, Hyper-V console, restarting WSL |
| `net-show` | PowerShell | Adapter / IP / gateway / DNS at a glance |
| `net-snapshot` | PowerShell | Save the current config to `~\.net-snapshots` |
| `net-restore [file] [-Full] [-Yes]` | PowerShell | Reapply the latest snapshot's DNS to the adapter that now holds the gateway; `-Full` adds IP + gateway when the adapter name still matches |
| `dns-set <ip>...` | PowerShell | Set DNS on the adapter holding the default route |

The write verbs print the exact command and self-elevate through UAC. `just windows` shows `net-rescue` unticked, and `just audit` warns, when the `C:` copy is stale.

### Talon Voice Commands

My own Talon files live in `talon/`; [talonhub/community](https://github.com/talonhub/community) stays a separate clone at `%APPDATA%\Talon\user\community`. `just windows talon` runs the Talon installer (it isn't on winget) and clones community and [rango-talon](https://github.com/david-tejada/rango-talon). Rango also needs its [Chrome extension](https://chrome.google.com/webstore/detail/rango/lnemjdnjjofijemhdogofbpcedhgcpmb), a manual install. `just talon` copies `talon/` to `%APPDATA%\Talon\user\mine`. Rerun it after each edit: it is a copy, not a link, because Windows gets no file-change events from `\\wsl$`, so Talon would never reload a linked folder.

| Say / do | Effect |
| --- | --- |
| pop (lip pop or tongue click) | Toggle dictation ↔ command mode. Still stops mouse drag/scroll first; ignored while asleep or in zoom mouse |
| `start typing` / `stop typing` | Dictation mode / command mode (spoken fallback) |
| `go to sleep` | Put Talon to sleep (`wake up` to resume; from community) |
| `mux left` / `mux right`, `mux window <n>` | Switch tmux windows (on when the window title starts with `tmux`) |
| `pane left` / `right` / `up` / `down` | Switch tmux panes. Full list: `refs talon` (`talon/talon.md`) |
| `slash <name>` | Type a Claude Code / Copilot slash command or skill, e.g. `slash code review` |
| `run <tool>` | Type a shell command in tmux, e.g. `run just` (`talon/cli_command.talon-list`) |

`just talon` also writes `slash_skill.talon-list` from the skills installed under `~/.claude` and `~/.copilot` (`scripts/talon_slash_list.py`), so rerun it after adding a skill.

`settings.talon` turns on community's mode indicator dot. Use headphones or sleep Talon while testing: it transcribes speaker audio too.

### Set Up a WSL Debian Distro

In PowerShell, choose a distro:

```powershell
  wsl --set-default-version 2
  wsl --install -d Debian
```

To reset a WSL distro (for example):

```powershell
  wsl --unregister kali-linux
```
