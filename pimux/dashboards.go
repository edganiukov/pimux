package pimux

import (
	"cmp"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"
)

// Named dashboards (pimux --name foo) each list the sessions they created.
// This file holds what moves between them: prefix + Left, the dashboard
// picker (pimux dashboards), and the agent list as a tmux menu, for when
// fzf is not installed.

// A dashboard the picker offers: the unnamed one always, named ones while
// they run, with how many of their agents are blocked and working.
type dashboardEntry struct {
	name             string // "" for the unnamed dashboard
	running          bool
	blocked, working int
}

func (e dashboardEntry) session() string { return dashboardSessionName(e.name) }

// What the picker says about a dashboard, without colour.
func (e dashboardEntry) label() string {
	var parts []string
	if e.blocked > 0 {
		parts = append(parts, fmt.Sprintf("%d blocked", e.blocked))
	}
	if e.working > 0 {
		parts = append(parts, fmt.Sprintf("%d working", e.working))
	}
	if !e.running {
		parts = append(parts, "not running")
	}
	text := e.session()
	if len(parts) > 0 {
		text = fmt.Sprintf("%-20s %s", text, strings.Join(parts, " · "))
	}
	return text
}

func (a *app) dashboardEntries() ([]dashboardEntry, error) {
	text, err := a.output("tmux", "list-sessions", "-F", "#{session_name}"+sep+"#{@pimux_dashboard}")
	if err != nil {
		return nil, err
	}
	entries := []dashboardEntry{{running: a.dashboardPane("").ID != ""}}
	for _, line := range strings.Split(text, "\n") {
		session, marker, _ := strings.Cut(line, sep)
		if name, ok := dashboardName(session); ok && name != "" && marker == "1" {
			entries = append(entries, dashboardEntry{name: name, running: true})
		}
	}
	slices.SortFunc(entries[1:], func(x, y dashboardEntry) int { return strings.Compare(x.name, y.name) })
	panes, err := a.panes()
	if err != nil {
		return nil, err
	}
	// The unnamed dashboard lists every agent, a named one only its own.
	for _, p := range panes {
		if !p.Pi || (p.State != wait && p.State != busy) {
			continue
		}
		for i := range entries {
			if entries[i].name == "" || entries[i].name == p.Owner {
				if p.State == wait {
					entries[i].blocked++
				} else {
					entries[i].working++
				}
			}
		}
	}
	return entries, nil
}

// What prefix + Left runs: leave a dashboard from inside it, else go to the
// dashboard owning the pane's session. From any other pane, offer the
// running dashboards, or toggle the unnamed one while no named one runs.
func (a *app) toggle() error {
	caller := a.callerPane()
	if caller.Native {
		a.lastSession()
		return nil
	}
	if caller.Owner != "" {
		a.name = caller.Owner
		return a.openDashboard()
	}
	entries, err := a.dashboardEntries()
	if err != nil || len(entries) == 1 {
		return a.openDashboard()
	}
	return a.showEntries(entries)
}

// pimux dashboards: the picker, in a popup or menu on the client, or in the
// terminal outside tmux.
func (a *app) showDashboards() error {
	entries, err := a.dashboardEntries()
	if err != nil {
		if os.Getenv("TMUX") != "" {
			return err
		}
		entries = []dashboardEntry{{}} // no server yet: only the unnamed one
	}
	return a.showEntries(entries)
}

func (a *app) showEntries(entries []dashboardEntry) error {
	_, fzfErr := exec.LookPath("fzf")
	if os.Getenv("TMUX") == "" {
		if fzfErr != nil {
			return errors.New("pimux dashboards: outside tmux, fzf is required")
		}
		return a.pickFrom(entries)
	}
	if a.client == "" {
		a.client, _ = a.output("tmux", "display-message", "-p", "#{client_name}")
	}
	// The popup's command runs as it is; the env tells it the caller.
	env := "TMUX_PANE=" + shellQuote(os.Getenv("TMUX_PANE")) + " PIMUX_CLIENT=" + shellQuote(a.client) + " "
	if fzfErr == nil {
		return a.run("tmux", a.clientArgs("display-popup", "-E", "-T", " pimux dashboards ",
			"-w", a.option("@pimux-width", "50%"), "-h", a.option("@pimux-height", "30%"),
			env+shellQuote(a.exe)+" dashboards --pick")...)
	}
	var items []menuItem
	for _, e := range entries {
		command := shellQuote(a.exe)
		if e.name != "" {
			command += " --name " + shellQuote(e.name)
		}
		items = append(items, menuItem{e.label(), env + command})
	}
	return a.menu("pimux dashboards", items)
}

// The fzf picker in the popup: each line is rank, session and label, as in
// the agent list, so that it reads the same.
func (a *app) pickDashboard() error {
	entries, err := a.dashboardEntries()
	if err != nil {
		return err
	}
	return a.pickFrom(entries)
}

func (a *app) pickFrom(entries []dashboardEntry) error {
	var lines strings.Builder
	for i, e := range entries {
		fmt.Fprintf(&lines, "%d%s%s%s%s\n", i, sep, e.session(), sep, e.label())
	}
	cmd := a.command("fzf", "--delimiter="+sep, "--with-nth=3", "--no-sort", "--reverse",
		"--info=hidden", "--prompt=dashboard > ", "--footer=enter open | esc close")
	cmd.Stdin, cmd.Stderr = strings.NewReader(lines.String()), a.errOut
	out, err := cmd.Output()
	if exitCode(err) == 1 || exitCode(err) == 130 {
		return nil // nothing matched, or cancelled
	}
	if err != nil {
		return err
	}
	// The selected line is the last; nothing else is printed without --expect.
	text := strings.Split(strings.TrimRight(string(out), "\r\n"), "\n")
	fields := strings.Split(text[len(text)-1], sep)
	if len(fields) < 3 {
		return nil
	}
	name, ok := dashboardName(fields[1])
	if !ok {
		return fmt.Errorf("not a dashboard: %s", fields[1])
	}
	a.name = name
	return a.openDashboard()
}

// prefix + a without fzf: every agent, whichever dashboard owns it, in a
// tmux menu. Choosing one does what Enter does in the fzf list.
func (a *app) agentMenu() error {
	rows, err := a.agentRows("")
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return a.run("tmux", a.clientArgs("display-message", "pimux: no agents")...)
	}
	var items []menuItem
	for _, r := range rows {
		action := "resume"
		if strings.HasPrefix(r.ID, "%") || strings.HasPrefix(r.ID, "$") {
			action = "jump"
		}
		items = append(items, menuItem{r.menuLabel(), "PIMUX_CLIENT=" + shellQuote(a.client) + " " +
			shellQuote(a.exe) + " action " + action + " " + shellQuote(r.ID)})
	}
	return a.menu("pimux", items)
}

// A menu row: the state's icon and label, the name and its owner, plainly,
// since tmux draws the menu.
func (r row) menuLabel() string {
	_, _, label := stateDisplay(r.State)
	label = cmp.Or(r.Status, label)
	icon := map[agentState]string{wait: "◆", busy: "◌", done: "✤", "stopped": "○"}[r.State]
	text := fmt.Sprintf("%s %-8s %s", cmp.Or(icon, "▢"), label, truncate(r.Name, 32))
	if r.Owner != "" {
		text += "  @" + r.Owner
	}
	return text
}

type menuItem struct{ name, shell string }

// tmux display-menu expands formats in item names and commands, and
// run-shell expands its command again, so each layer escapes # for its own.
// Commands are parsed by tmux itself, so their shell text is quoted for it.
func menuArgs(title string, items []menuItem) []string {
	args := []string{"-T", "#[align=centre]" + formatEscape(title), "-x", "C", "-y", "C"}
	keys := "123456789abcdefghijklmnopqrstuvwxyz"
	for i, item := range items {
		key := ""
		if i < len(keys) {
			key = keys[i : i+1]
		}
		args = append(args, formatEscape(item.name), key,
			formatEscape("run-shell -b "+tmuxQuote(formatEscape(item.shell))))
	}
	return args
}

func (a *app) menu(title string, items []menuItem) error {
	// tmux shows no menu at all if it is taller than the client.
	text, _ := a.output("tmux", a.clientArgs("display-message", "-p", "#{client_height}")...)
	if height, err := strconv.Atoi(text); err == nil && height > 2 && len(items) > height-2 {
		items = items[:height-2]
	}
	return a.run("tmux", a.clientArgs("display-menu", menuArgs(title, items)...)...)
}

// Text a tmux format shows as it is.
func formatEscape(s string) string { return strings.ReplaceAll(s, "#", "##") }

// A double-quoted tmux command argument: tmux would otherwise expand $
// variables and ~, and end it at a quote.
func tmuxQuote(s string) string {
	return `"` + strings.NewReplacer(`\`, `\\`, `"`, `\"`, `$`, `\$`).Replace(s) + `"`
}
