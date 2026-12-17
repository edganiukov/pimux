# pimux

Run Pi agents in tmux, in separate Git worktrees or side by side in one directory.
The dashboard shows who needs input, what’s running, and what’s ready for review.
Heavily inspired by `claude agents`.

![pimux dashboard grouping Pi sessions by status](docs/screenshot.png)

## Quick start

Requires Git, tmux, and Pi on Linux or macOS. From the repository root with Go 1.22+:

```sh
go install  # or make install
```

Put the install directory (usually `~/go/bin`) on `PATH`.

Run `pimux` from a Git repository. Type a task and press **Enter** to start
an agent in a new worktree, or **Alt-Enter** to start it without one. Or name
the session yourself:

```sh
pimux new fix-auth@main  # branch fix-auth from main, in .worktrees/fix-auth
pimux new fix-auth@      # the same, from HEAD
pimux new notes          # no worktree
```

With `@`, pimux creates the branch, checks it out in `.worktrees/<name>` and
starts Pi there in a tmux session of that name. Without `@`, Pi starts in the
project's main checkout (or, outside Git, the current directory) as a manual
session: nothing is created on disk, and `Ctrl-D` only forgets it.

## Dashboard

**tmux prefix + <-** opens the dashboard, and `Esc` leaves it. In Pi, **<-**
with an empty editor returns to it.

| Key | Action |
| --- | --- |
| `up` / `down`, `Enter` | Select; open or resume the session |
| a task, then `Enter` / `Alt-Enter` | Start a session for it, with / without a worktree |
| `Ctrl-N` | Create a session by name: `name`, `name@` or `name@base` |
| `->` | Preview the agent and type a reply |
| `/` | Search |
| `Ctrl-O` | Open a shell in the worktree |
| `Ctrl-R` | Rename the Pi and tmux session; the branch and worktree stay |
| `Ctrl-E` | Show pull requests; `Enter` opens one in the browser |
| `Ctrl-X` | Stop Pi, keeping the worktree and branch |
| `Ctrl-D` | Remove the worktree and branch, or forget a manual session |
| `Ctrl-Y` | Refresh |
| `?` | Show all shortcuts |

- **Removing.** `Ctrl-X` and `Ctrl-D` ask first. **`Ctrl-D` again in the
  prompt forces removal** and can discard local changes and unmerged commits.
  For a session outside a managed worktree (the main checkout, `pimux new
  notes`, a Pi you started by hand), `Ctrl-D` only forgets the session and
  stops its own Pi; files, branches and other panes stay. For a Clove clone
  that has switched branches, it removes only the clone and keeps every branch.
- **Pull requests.** On a worktree, `Ctrl-E` lists its branch's pull requests
  in any state; on any other session, the project's open ones (the 32 newest).
  Type to filter. It needs an authenticated `gh`.
- **Sessions.** When Pi starts in tmux, its session is saved by its Pi ID in
  `$XDG_STATE_HOME/pimux/sessions.json` (default `~/.local/state/pimux/`), so
  sessions sharing a directory stay separate and `Enter` resumes exactly the
  selected one. If a Pi pane predates a pimux update, run `/reload` in it.

**tmux prefix + a** (or `pimux --fzf`) opens a compact list of every agent in
a popup: type to filter, `Enter` jumps or resumes, `Ctrl-N` creates, `Ctrl-O`
opens a shell, `Ctrl-R` renames. With fzf 0.74+ it also stops (`Ctrl-X`) and
removes (`Ctrl-D`); without fzf a built-in picker opens instead. Resize it with
`@pimux-width` and `@pimux-height` (default 40% × 30%).

### Vim keys

`set -g @pimux-keys vim` in tmux turns on a modal keymap. The dashboard opens
in NORMAL, where letters are commands; `i` or `a` types a task (INSERT), and
`Esc` returns to NORMAL, keeping the text. The `Ctrl` keys above work in both.

| Key | Action |
| --- | --- |
| `j` / `k`, `gg` / `G` | Move; top, bottom |
| `i` / `a`, `o`, `/` | Type a task, a session name, a search |
| `l` / `h` | Open / close the preview; `i` types a reply |
| `r`, `s`, `m` | Rename, shell, pin |
| `x`, `d`, `dd` | Stop, remove, **force** remove; each asks first |
| `p`, `P` | Pull requests; this project only or all |
| `gs`, `za` | Group by status or directory; fold a group |
| `R`, `?` | Refresh; shortcuts |
| `:` | Command line |

`:` takes commands, with history on `up`/`down` and `Tab` completion:
`:new fix-auth@main`, `:task <task>`, `:open <name>`, `:rename <name>`, `:rm`,
`:q` to leave the dashboard, `:q!` to quit it. `:help` lists them all. A `!`
skips the confirmation (`:stop!`, `:rm!`, `:clean!`); forcing a removal always
asks.

## Named dashboards

`pimux --name foo` opens a separate dashboard in tmux session `foo@pimux`. It
lists only the sessions created from it (or with `pimux --name foo new …`).
The plain dashboard lists everything and tags those sessions with `@foo`, as
does prefix + a. The owner survives stopping, resuming and tmux restarts.

**prefix + <-** opens the dashboard that owns the session. From a pane without
an owner, it opens the sole running dashboard, starts the plain one if none
are running, or shows a picker if several are running. Inside a dashboard,
it always opens the picker. `pimux dashboards` opens the same picker or
reports that no dashboards are running.

## Setup and updates

`make build` produces a standalone `bin/pimux`. On launch, pimux updates changed
files in `~/.pi/agent/extensions/pimux/` and configures the running tmux server.
After replacing the binary, run `pimux` again and use `/reload` in existing Pi sessions.

pimux never edits `tmux.conf`. To enable bindings before the first launch, add:

```tmux
run-shell 'pimux init'
```
