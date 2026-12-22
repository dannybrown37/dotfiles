# Plan: `just usage`, what I use and what I don't

Status: draft for review (2026-12-22). Nothing built yet.

## Goal

One command shows which dotfiles things I use, how often and when last, and flags what to trim.
Trimming is a separate PR I review. The report never deletes anything.

## Approach

No new tracking. atuin already logs every command locally (`~/.local/share/atuin/history.db`,
`auto_sync = false`, so it never leaves this PC). The report joins an **inventory** (what exists)
against that **history** (what ran).

```
 inventory (parse repo files)            history (read-only)
 ────────────────────────────            ───────────────────
 config/.bash_aliases  aliases, fns ─┐   atuin history.db
 bin/*.sh              fns (@doc)    │     opened mode=ro
 scripts/*             files         ├─►   first word only ──┐
 justfile              recipes       │     author = $USER    │
 @keep tags            never flag   ─┘     (skips Claude)    │
                                                             ▼
                                          join on name ─► table ─► stdout
```

```
 $ just usage            # 90 days by default
 $ just usage --days 30 --unused

 kind     name          uses  last used   flag
 alias    gst            412  today
 fn       clip             3  2026-10-02
 script   bench-shell      0  never        trim?
 recipe   land             0  never        keep (@keep)
```

## Inventory: what counts as "a thing"

| Kind | Source | How it's named in history |
| --- | --- | --- |
| alias | `alias x=` in `config/.bash_aliases` and other sourced files | first word `x` |
| function | `name() {` in `config/*` and `bin/*.sh` (all sourced by `.bashrc:139`) | first word `name` |
| script | files in `scripts/` | first word is the path or basename (`fleet.sh`, `fleet` via alias) |
| recipe | `just --summary` in the repo | `just <recipe>` (second word) |

- A script only called by other scripts or by an alias counts through that caller. Grep the repo
  for callers and show `via <caller>` instead of `never`.
- Private helpers (`_name`) are not listed.

## Privacy and security

- Read history with Python's stdlib `sqlite3`, URI `file:...?mode=ro`. No writes, no network, no
  new dependency. `sqlite3` CLI isn't installed; not needed.
- Keep only the first word (and the recipe name for `just`). Arguments are never read into the
  output: no paths, URLs, hosts or tokens.
- Only rows whose author is me (same filter as `mystats`), so Claude Code's commands don't count
  as my use.
- Output goes to stdout. No file is written, nothing committed. `--json` for later tooling.
- If someone turns on atuin sync later, this tool still adds nothing new that leaves the PC.

## Performance

- Nothing runs at the prompt or at shell start. Zero cost until `just usage` is run.
- One indexed query over the history table; target under 1 s for 100k rows. A test checks the
  parse/join on a 100k-row fixture stays under that.

## Flags and keeping things

- `trim?` = 0 uses in the window and no caller. `rare` = 1–2 uses.
- `# @keep` on the definition line (next to `@doc`) means never flag. Seed it on rare-but-vital
  things: `bootstrap.sh`, `install/*`, recovery helpers. I review that list in the PR.
- Window: `--days N` (default 90). atuin's history only goes back as far as it was installed;
  the header prints the oldest entry so a "never" is read with that in mind.

## Build steps (one PR, steps are commits)

1. `scripts/usage.py` (uv, type hints, ruff): inventory parsers, with parametrized pytest
   fixtures for each kind (alias, fn, recipe, script, @keep, `_private` skipped). TDD.
2. History reader: read-only, first word only, author filter. Tests on a fixture DB, including
   a row with secrets in its arguments that must not appear in the output.
3. Join, flags, table and `--json`, `--days`, `--unused`. Caller detection for scripts.
4. `just usage` recipe; `--version` and `--help` (cli-ergonomics).
5. Seed `@keep` tags; run it for real; paste the top and bottom of the report (names only) in
   the PR.

## Later (not in this PR)

- skill-tree skills: count uses from Claude session logs (`~/.claude/projects/*.jsonl`, already
  read by ccgarden). Same read-only, names-only rules.
- nvim plugins and tmux keys: no log exists; needs an opt-in hook. Decide after the first report.
- tarn: per-page visit counts, server-side, only for me.

## Questions for Danny

1. Default window 90 days OK?
2. Report also lists things in other repos' `justfile`s (tarn, skill-tree), or dotfiles only?
