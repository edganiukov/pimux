package pimux

import (
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
)

// Named dashboards (pimux --name foo) each list the sessions they created.
// This file holds what moves between them: prefix + Left and the dashboard
// picker (pimux dashboards).

// A running dashboard the picker offers, with how many of its agents are
// blocked and working.
type dashboardEntry struct {
	name             string // "" for the unnamed dashboard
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
	text := e.session()
	if len(parts) > 0 {
		text = fmt.Sprintf("%-20s %s", text, strings.Join(parts, " · "))
	}
	return text
}

func (a *app) dashboardEntries() ([]dashboardEntry, error) {
	text, err := a.output("tmux", "list-sessions", "-F", "#{session_name}"+sep+"#{@pimux_dashboard}")
	if err != nil {
		if os.Getenv("TMUX") == "" && exitCode(err) == 1 {
			return nil, nil // no server yet: no running dashboards
		}
		return nil, err
	}
	var entries []dashboardEntry
	if a.dashboardPane("").ID != "" {
		entries = append(entries, dashboardEntry{})
	}
	for _, line := range strings.Split(text, "\n") {
		session, marker, _ := strings.Cut(line, sep)
		if name, ok := dashboardName(session); ok && name != "" && marker == "1" {
			entries = append(entries, dashboardEntry{name: name})
		}
	}
	if len(entries) == 0 {
		return nil, nil
	}
	slices.SortFunc(entries, func(x, y dashboardEntry) int { return strings.Compare(x.name, y.name) })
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

// What prefix + Left runs: inside a dashboard, offer the running dashboards,
// even if only this one runs, to pick another; else go to the dashboard
// owning the pane's session. From any other pane, open the sole running
// dashboard (or start the unnamed one if none run), or offer the running
// dashboards when more than one runs. Esc, or :q in the Vim keymap, leaves a
// dashboard.
func (a *app) toggle() error {
	caller := a.callerPane()
	if caller.Native {
		entries, err := a.dashboardEntries()
		if err != nil || len(entries) == 0 {
			return err
		}
		return a.showEntries(entries)
	}
	if caller.Owner != "" {
		a.name = caller.Owner
		return a.openDashboard()
	}
	entries, err := a.dashboardEntries()
	if err != nil || len(entries) <= 1 {
		if err == nil && len(entries) == 1 {
			a.name = entries[0].name
		}
		return a.openDashboard()
	}
	return a.showEntries(entries)
}

// pimux dashboards: the picker, in a popup on the client, or in the terminal
// outside tmux.
func (a *app) showDashboards() error {
	entries, err := a.dashboardEntries()
	if err != nil {
		return err
	}
	if len(entries) == 0 {
		_, err := fmt.Fprintln(a.out, "pimux: no running dashboards")
		return err
	}
	return a.showEntries(entries)
}

func (a *app) showEntries(entries []dashboardEntry) error {
	if len(entries) == 0 {
		return nil
	}
	if os.Getenv("TMUX") == "" {
		return a.pickFrom(entries)
	}
	if a.client == "" {
		a.client, _ = a.output("tmux", "display-message", "-p", "#{client_name}")
	}
	// The popup's command runs as it is; the env tells it the caller. fzf
	// or the built-in picker runs in it, at the same size.
	env := "TMUX_PANE=" + shellQuote(os.Getenv("TMUX_PANE")) + " PIMUX_CLIENT=" + shellQuote(a.client) + " "
	args := append([]string{"-E", "-T", " pimux dashboards "}, a.popupSize()...)
	return a.run("tmux", a.clientArgs("display-popup", append(args, env+shellQuote(a.exe)+" dashboards --pick")...)...)
}

// The picker in the popup: fzf, else the built-in one. For fzf each line is
// rank, session and label, as in the agent list, so that it reads the same.
func (a *app) pickDashboard() error {
	entries, err := a.dashboardEntries()
	if err != nil {
		return err
	}
	return a.pickFrom(entries)
}

func (a *app) pickFrom(entries []dashboardEntry) error {
	if len(entries) == 0 {
		_, err := fmt.Fprintln(a.out, "pimux: no running dashboards")
		return err
	}
	if _, err := exec.LookPath("fzf"); err != nil {
		var items []pickItem
		for _, e := range entries {
			items = append(items, newPickItem(e.session(), e.label()))
		}
		result, err := runPicker(a.ctx, &picker{prompt: "dashboard > ", footer: hints("enter open", "esc close"), items: items}, nil)
		if err != nil || result.key == "" {
			return err
		}
		return a.openPicked(result.id)
	}
	var lines strings.Builder
	for i, e := range entries {
		fmt.Fprintf(&lines, "%d%s%s%s%s\n", i, sep, e.session(), sep, e.label())
	}
	cmd := a.command("fzf", append([]string{"--delimiter=" + sep, "--with-nth=3", "--no-sort", "--reverse",
		"--info=hidden", "--prompt=dashboard > ", "--footer=" + hints("enter open", "esc close")}, fzfLook()...)...)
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
	return a.openPicked(fields[1])
}

// Opens the dashboard a picker chose, by its session name.
func (a *app) openPicked(session string) error {
	name, ok := dashboardName(session)
	if !ok {
		return fmt.Errorf("not a dashboard: %s", session)
	}
	a.name = name
	return a.openDashboard()
}

// Text a tmux format shows as it is.
func formatEscape(s string) string { return strings.ReplaceAll(s, "#", "##") }

// Both popups, the agent list and the dashboard picker, have one size,
// whether fzf or the built-in picker runs in them.
func (a *app) popupSize() []string {
	return []string{"-w", a.option("@pimux-width", "40%"), "-h", a.option("@pimux-height", "30%")}
}
