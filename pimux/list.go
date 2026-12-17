package pimux

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type row struct {
	Rank        int
	Since       int64
	ID, Display string
	// The same columns as fields, for the dashboard to lay out itself, with
	// the workspace and Pi's latest action for its main text and details, and
	// the main checkout of its repository (outside Git its own directory) to
	// group by.
	State                                       agentState
	Name, Location, Project, Status, Age, Title string
	Path, Activity, Root                        string
	Session, Branch, PiID                       string // tmux session and stopped worktree ref, respectively
	Owner                                       string // the named dashboard owning the session, if any
}

// The rank groups the list: waiting first, then busy, done, idle and stopped.
func stateDisplay(state agentState) (rank int, icon, label string) {
	switch state {
	case wait:
		return 0, stateIcon(boldStyle+";"+errorStyle, "◆"), "blocked"
	case busy:
		return 1, stateIcon(cautionStyle, "◌"), "working"
	case done:
		return 2, stateIcon(okStyle, "✤"), "done"
	case "stopped":
		return 4, stateIcon(dimStyle, "○"), "stopped"
	default:
		return 3, stateIcon(okStyle, "▢"), "idle"
	}
}

// A state's icon in its colour, from the dashboard's palette. The reset is
// spelled out, as the lists' rows have always had it.
func stateIcon(colour style, glyph string) string {
	return "\x1b[" + string(colour) + "m" + glyph + "\x1b[0m"
}

func truncate(text string, width int) string {
	runes := []rune(text)
	if len(runes) > width {
		return string(runes[:width-1]) + "…"
	}
	return text
}

func stateAge(since string, now time.Time) string {
	timestamp, err := strconv.ParseInt(since, 10, 64)
	if err != nil {
		return ""
	}
	seconds := now.Unix() - timestamp
	switch {
	case seconds < 60:
		return fmt.Sprintf("%ds", seconds)
	case seconds < 3600:
		return fmt.Sprintf("%dm", seconds/60)
	case seconds < 86400:
		return fmt.Sprintf("%dh", seconds/3600)
	default:
		return fmt.Sprintf("%dd", seconds/86400)
	}
}

// An empty status keeps the state's own label; stopped rows pass the reason
// they can or cannot be removed instead.
func makeRow(id, name, location, project string, state agentState, status, age, title string) row {
	if title == name {
		title = ""
	}

	rank, _, _ := stateDisplay(state)
	r := row{Rank: rank, ID: id}
	r.State, r.Name, r.Location, r.Project, r.Status, r.Age, r.Title = state, name, location, project, status, age, title
	r.Display = r.display()
	return r
}

// The fzf list's line: the owner, if any, is a dim tag in the name's column.
func (r row) display() string {
	_, icon, label := stateDisplay(r.State)
	if r.Status != "" {
		label = r.Status
	}
	name := fmt.Sprintf("%-20s", truncate(r.Name, 20))
	if r.Owner != "" {
		tag := truncate("@"+r.Owner, 12)
		short := truncate(r.Name, max(20-1-len([]rune(tag)), 1))
		gap := strings.Repeat(" ", max(20-len([]rune(short))-1-len([]rune(tag)), 0))
		name = short + " \x1b[2m" + tag + "\x1b[0m" + gap
	}
	return fmt.Sprintf("%s %s %-5s %-14s %-8s %4s  %s",
		icon, name, r.Location, truncate(r.Project, 14), label, r.Age, truncate(r.Title, 40))
}

// Sets the row's owner dashboard, which its line shows.
func (r *row) own(owner string) {
	r.Owner = owner
	r.Display = r.display()
}

// A named dashboard lists only the sessions it owns; the unnamed one, all.
func ownedBy(rows []row, name string) []row {
	if name == "" {
		return rows
	}
	var owned []row
	for _, r := range rows {
		if r.Owner == name {
			owned = append(owned, r)
		}
	}
	return owned
}

var managedDirectory = regexp.MustCompile(`^(.*)/\.worktrees/[^/]+(/.*)?$`)

// Pi's editor sits between the bottom two rule lines, above its footer.
// Their indexes: top is -1 with only one rule, and bottom too with none.
func editorRules(lines []string) (top, bottom int) {
	top, bottom = -1, -1
	for i := len(lines) - 1; i >= 0; i-- {
		if strings.Contains(lines[i], "──") {
			if bottom >= 0 {
				return i, bottom
			}
			bottom = i
		}
	}
	return top, bottom
}

// Pi's blocking prompt replaces the editor between the bottom two rule lines.
// Its first nonblank line is the question, not the choices, hints or footer.
func promptQuestion(screen string) string {
	lines := strings.Split(screen, "\n")
	top, bottom := editorRules(lines)
	if bottom < 0 {
		return ""
	}
	for _, line := range lines[top+1 : bottom] {
		if strings.TrimSpace(line) != "" {
			return strings.TrimSpace(line)
		}
	}
	return ""
}
