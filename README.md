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

Use **tmux prefix + <-** to open the dashboard, and `Esc` to go back. In Pi,
press **<-** with an empty editor to return to it. The list uses Pi’s session name when available.

| Key | Action |
| --- | --- |
| `up` / `down`, then `Enter` | Open or resume a session |
| `->` | From empty input, preview the agent and type a reply; `Enter` sends |
| `Enter` / `Alt-Enter` | With a task typed, start a session for it with / without a worktree |
| `/` | Search sessions |
| `Ctrl-N` | Create a session by name: `name` (no worktree), `name@` or `name@base` (worktree) |
| `Ctrl-O` | Open a shell in the worktree |
| `Ctrl-R` | Rename the session: edit its name, then `Enter` |
| `Ctrl-E` | On a session, show its worktree's pull requests, else its project's open ones; again to close |
| `Ctrl-Y` | Refresh the list, Git changes and pull requests now |
| `Ctrl-X`, then `y` and `Enter` | Stop Pi and keep the worktree and branch under Not running |
| `Ctrl-D` | Remove a managed worktree and branch, or forget an unmanaged/manual session from pimux; confirm with `y`/`yes` (or the workspace name), then `Enter` |
| `?` | Show all shortcuts |

**Pressing `Ctrl-D` again forces removal** and can discard local changes and unmerged commits.

`Ctrl-E` opens a panel under the list, where the peek shows, with pull
requests as `gh pr list` in the project's main checkout reports them. On a
worktree's row, live or stopped, it lists the 32 newest pull requests for
that worktree's branch, in any state. On any other session (the main
checkout, a session without a worktree, a shell), it lists the project's 32
newest open pull requests (drafts included, from any author). On a heading it
does nothing. Each line has the number, the title, and at the end the checks
(`✓`, `✗`, `…`) and `draft` or the review state, or `merged` / `closed`. The
panel keeps the project and branch it opened on. While it is
open, typing filters it by number and title, `up`/`down` select, `Enter` opens
the pull request in the browser (`gh pr view --web`), `Ctrl-Y` reloads, and
`Esc` clears the filter, then closes it. It needs an authenticated `gh`.

### Vim keys

For a modal keymap, set `set -g @pimux-keys vim` in tmux. The dashboard reads
it when it starts and on refresh (`Ctrl-Y` or `R`), so you don't need to restart it.
Without it, or with any other value, the keys are as above.

The dashboard opens in NORMAL. It goes back to NORMAL after you start an
action, create a session, or answer or cancel a prompt. In NORMAL, letters run
commands and are never typed. INSERT is the input as described above: `Enter`
starts a session in a worktree, `Alt-Enter` starts one without a worktree, and
`Shift-Enter` adds a new line. `Esc` goes back to NORMAL and keeps the dimmed
text; `i` resumes it, and `Ctrl-U` clears it. The hint line shows `NORMAL` or
`INSERT`, and NORMAL draws no cursor in the input. Every
`Ctrl` key, the arrows, `Enter` and `Esc` still work in both modes. Prompts
take text as usual, and `Esc` cancels them.

| Key | Action |
| --- | --- |
| `j` / `k`, `gg` / `G` | Move; go to the top or the bottom |
| `Enter` | Open or resume the session; on a heading, fold it |
| `i` / `a` | Type a task (INSERT) |
| `o` | Type a session name (`name`, `name@`, `name@base`), as with `Ctrl-N` |
| `/` | Search: `Enter` opens the match, `Esc` ends the search |
| `l` / `h` | Open the peek (as `->`), close it; in the peek, `i` types a reply |
| `x` | Stop Pi, after the prompt |
| `d` | Remove, after the prompt (as `Ctrl-D`) |
| `dd` | **Force** removal, after the prompt |
| `r` | Rename |
| `s` | Open a shell (`Ctrl-O`) |
| `m` | Pin or unpin (`Ctrl-T`) |
| `p` | Show or hide the pull request panel (`Ctrl-E`) |
| `P` | This project only or all projects (`Ctrl-P`) |
| `gs` | Group by status or by directory (`Ctrl-S`) |
| `za` | Fold or unfold the selected group or directory |
| `R` | Refresh (`Ctrl-Y`) |
| `:` | Command line (see below) |
| `?` | Show the shortcuts |

After `d`, the dashboard shows `d…` and waits up to 500 ms for a second `d`.
`Esc` cancels it; any other key, or the timeout, makes it a single `d`. Unlike a second
`Ctrl-D`, `dd` does not force at once. It opens the force prompt, which says
what forcing discards and also needs `y`/`yes` (or the name), then `Enter`.
A `g` or `z` followed by any other key does nothing. In the pull request
panel, `j`/`k` move, `Enter` opens in the browser, `/` or `i` types the
filter, `Esc` clears the filter and then closes the panel, `p` closes it, and
`R` reloads.

`:` opens a command line in the input, also from the peek or the pull request
panel. `Enter` runs it and `Esc` cancels it, both back to NORMAL; `up`/`down`
recall earlier commands, and `Tab` completes a command's name, a session's for
`:open`, or `status`/`dir` for `:group`. With several matches, `Tab` lists them
in a line above the input: `Tab`/`->` and `Shift-Tab`/`<-` pick one, `Enter`
takes it without running, and `Esc` puts back what you typed. An unknown command or a wrong argument
says so in the hint line. Commands act on the selected session unless they
name one; those that need it say so on a heading or in the pull request panel.

| Command | Action |
| --- | --- |
| `:new name`, `:new name@`, `:new name@base` | Create a session: without a worktree, or in one (as `o`); `:new` alone opens the name input |
| `:task <task>`, `:task! <task>` | Start a task in a worktree (as `Enter`), or without one (`Alt-Enter`) |
| `:open`, `:o` | Open or resume the session (`Enter`) |
| `:open <name>` | Open or resume the session of that name, or the only one whose name it begins |
| `:rename <name>`, `:ren` | Rename the session, without a prompt |
| `:stop`, `:stop!` | Stop Pi, after the prompt (`x`); with `!`, at once |
| `:remove`, `:rm`, `:rm!` | Remove, after the prompt (`d`); with `!`, at once, but only a safe removal |
| `:clean`, `:clean!` | Remove every merged workspace that is not running, after the prompt (`Ctrl-L`); with `!`, at once |
| `:shell`, `:sh` | Open a shell (`s`) |
| `:pin` | Pin or unpin (`m`) |
| `:prs` | Show or hide the pull request panel (`p`) |
| `:project` | This project only or all projects (`P`) |
| `:group`, `:group status`, `:group dir` | Group by status or by directory (`gs`), or choose |
| `:refresh` | Refresh (`R`) |
| `:help`, `:h` | List the commands; `?` shows the shortcuts |
| `:q` | Go back to the previous session, as `Esc` does; the dashboard keeps running |
| `:q!` | Quit the dashboard (`Ctrl-C`), asking first while actions wait or run |

A `!` skips the confirmation and nothing else. `:rm!` still makes every check a
safe removal makes, and fails with the reason where `d` would only offer to
force. Forcing a removal always takes its prompt (`dd`, or `Ctrl-D` in the
prompt). Other commands refuse a `!`.

Renaming changes both the Pi session name (as `/name` does) and the tmux session
name; the branch, worktree and owner dashboard stay. Names follow the same rules
as new sessions and must not be another tmux session's or another saved
session's. A running Pi is renamed in place, even while busy, through the
pimux extension; if it predates this, run `/reload` in Pi first. A stopped
session keeps the new names for its next resume. When several Pi sessions
share one tmux session, only the Pi session is renamed.
`pimux rename <target> <new-name>` does the same from a script.

If a mounted Clove clone has switched branches, `Ctrl-D` removes only the clone
after pimux verifies its name and path. Type the clone name to confirm.
**All branches are kept**, even on forced removal. `Ctrl-L` skips these clones.

When Pi starts in tmux, the extension saves its session name, ID and directory in
`$XDG_STATE_HOME/pimux/sessions.json` (by default `~/.local/state/pimux/sessions.json`).
This includes manually started sessions, even outside Git. Pi sessions sharing a
directory or tmux session are tracked and pinned separately by their full Pi IDs.
Enter resumes only the selected ID, never the most recent session in a directory.
If an older Pi pane has no ID, run `/reload` in Pi before stopping it. For an
unidentified stopped workspace, open the session manually in Pi first.

For managed worktrees, removal applies to the whole worktree, and ordinary
worktrees on a different branch can be resumed but not removed. For unmanaged or
manually started Pi sessions (including the main checkout, unmanaged linked
worktrees, and directories outside Git), `Ctrl-D` removes only that Pi session
from pimux (stopping only its own Pi pane if running) and keeps all files,
worktrees, branches, sibling panes, and user locks.

For a compact picker, use **tmux prefix + a** or `pimux --fzf`. It lists every
agent, whichever dashboard owns it, in a popup 40% wide and 30% high (set
`@pimux-width` and `@pimux-height` to change it). It uses fzf 0.74+ and `tput`
when installed; otherwise a built-in picker opens in the same popup. Type to
filter, `up`/`down` to move, `Enter` to jump or resume, `Ctrl-N` to create a
session (named as in the dashboard), `Ctrl-O` for a shell, `Ctrl-R` to rename
the session. Stopping and removing from the list need fzf; use the dashboard
instead.

## Named dashboards

`pimux --name foo` opens a separate dashboard in tmux session `foo@pimux`.
Sessions created from it (Enter, `Ctrl-N`, or `pimux --name foo new fix-auth@`)
belong to it, and it lists only those. The owner is kept in tmux and in
`sessions.json`, so it survives stopping, resuming and tmux restarts.
The plain `pimux` dashboard still lists everything, including manual Pi
sessions, and tags sessions owned by a named dashboard with `@foo`, as does
prefix + a.

Inside any dashboard, **prefix + <-** offers the dashboards in a picker, even
when only the plain one runs, to switch to another; `Esc` (or `:q` with Vim
keys) leaves a dashboard. From a session with an owner it opens that
dashboard, starting it if needed. From any other pane it opens the plain
dashboard, or, while a named dashboard is running, offers the picker of the
running dashboards. The picker opens in a popup the same size as prefix + a's (fzf, or the
built-in picker without it). `pimux dashboards` opens the same picker, or runs
it in the terminal outside tmux. Pi’s **<-** returns to the owner dashboard, else the plain one,
if running.

## Setup and updates

`make build` produces a standalone `bin/pimux`. On launch, pimux updates changed
files in `~/.pi/agent/extensions/pimux/` and configures the running tmux server.
After replacing the binary, run `pimux` again and use `/reload` in existing Pi sessions.

pimux never edits `tmux.conf`. To enable bindings before the first launch, add:

```tmux
run-shell 'pimux init'
```
