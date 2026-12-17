package pimux

import (
	"bytes"
	"cmp"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Renaming a session changes the names it goes by: its Pi session's and its
// tmux session's. Its branch, worktree, @pimux_workspace and owner stay.
//
// A running Pi takes its new name from the pimux extension, as /name does.
// The extension publishes its process ID in @agent_pid once it can; pimux
// then sets @pimux_rename on the pane and sends the process SIGUSR2, and the
// extension reads and clears the option and calls pi.setSessionName. That
// republishes @agent_session, which pimux waits for, and saves the session.
// Nothing is typed into the pane, so it works while Pi is busy or asking.

const (
	renameOption = "@pimux_rename" // the name pimux asks a running Pi to take
	pidOption    = "@agent_pid"    // the Pi process, published by the extension
)

var (
	errOldExtension = errors.New("Pi's pimux extension cannot rename sessions yet; run /reload in Pi")
	errNoPiSession  = errors.New("this workspace has no Pi session to rename")
)

// What a rename acts on, resolved from an action target.
type renameSubject struct {
	current  string    // the name the list shows: Pi's, else the tmux session's
	pane     pane      // the running Pi, if any
	saved    workspace // the stopped session's saved entry, if any
	key      string    // its registry key, if any
	session  string    // the live tmux session the rename also applies to, if any
	tmuxName string    // its current name, or a stopped session's saved one
	piID     string
	note     string // why the tmux session keeps its name
}

// Whether the other panes of a tmux session include another Pi.
func sharedSession(id, except string, panes []pane) bool {
	for _, p := range panes {
		if p.Pi && p.SessionID == id && p.ID != except {
			return true
		}
	}
	return false
}

func keepsName(session string, shared bool) string {
	if isDashboardSession(session) {
		return "tmux session " + session + " belongs to a dashboard and keeps its name"
	}
	if shared {
		return "tmux session " + session + " is shared with other Pi sessions and keeps its name"
	}
	return ""
}

func (a *app) renameSubject(target string) (renameSubject, error) {
	switch {
	case target == "":
		return renameSubject{}, fmt.Errorf("no session selected")
	case strings.HasPrefix(target, "local:"):
		return renameSubject{}, errNoPiID
	case filepath.IsAbs(target):
		return renameSubject{}, errNoPiSession
	}
	panes, err := a.panes()
	if err != nil {
		return renameSubject{}, err
	}
	switch {
	case strings.HasPrefix(target, "%"):
		p, err := a.paneInfo(target)
		if err != nil {
			return renameSubject{}, err
		}
		if !validPiID.MatchString(p.PiID) {
			return renameSubject{}, errNoPiID
		}
		s := renameSubject{current: cmp.Or(p.Title, p.Session), pane: p, key: "pi:" + p.PiID, piID: p.PiID}
		if s.note = keepsName(p.Session, sharedSession(p.SessionID, p.ID, panes)); s.note == "" {
			s.session, s.tmuxName = p.SessionID, p.Session
		}
		return s, nil
	case strings.HasPrefix(target, "$"):
		p, err := a.sessionInfo(target)
		if err != nil {
			return renameSubject{}, err
		}
		if sharedSession(p.SessionID, "", panes) {
			return renameSubject{}, fmt.Errorf("Pi is running in this session; select its row")
		}
		return renameSubject{current: p.Session, session: p.SessionID, tmuxName: p.Session}, nil
	}
	registered, err := loadRegistry()
	if err != nil {
		return renameSubject{}, err
	}
	w, ok := registered[target]
	if !ok || w.PiID == "" {
		return renameSubject{}, fmt.Errorf("not a known session: %s", target)
	}
	for _, p := range panes {
		if p.Pi && p.PiID == w.PiID {
			return renameSubject{}, fmt.Errorf("Pi session is running; select it again")
		}
	}
	s := renameSubject{current: cmp.Or(w.PiName, w.sessionName()), saved: w, key: target, piID: w.PiID,
		tmuxName: w.sessionName()}
	// Resuming opens the session's live tmux session, if it has one, so
	// that one takes the name, unless it is not the session's alone.
	session, err := a.workspaceSession(w, panes)
	if err != nil {
		return renameSubject{}, err
	}
	if session != "" {
		name := ""
		for _, p := range panes {
			if p.SessionID == session {
				name = p.Session
			}
		}
		if name == "" {
			name = w.sessionName() // a dashboard's, whose pane is never listed
		}
		if s.note = keepsName(name, sharedSession(session, "", panes)); s.note == "" {
			s.session, s.tmuxName = session, name
		}
	}
	return s, nil
}

// Refuses a name another tmux session has, or another saved session would
// take on resume. The subject's own tmux session and entry do not count.
func (a *app) checkRenameFree(name string, s renameSubject) error {
	if !validName.MatchString(name) {
		return fmt.Errorf("use letters, digits, _ or -, starting with a letter or digit")
	}
	if isDashboardSession(name) {
		return fmt.Errorf("%s is the dashboard's tmux session name", name)
	}
	if id, err := a.output("tmux", "display-message", "-p", "-t", "="+name+":", "#{session_id}"); err == nil && id != "" && id != s.session {
		return fmt.Errorf("tmux session already exists: %s", name)
	}
	registered, err := loadRegistry()
	if err != nil {
		return err
	}
	return renameCollision(registered, name, s.key, s.session)
}

// Whether another saved session would open a tmux session of that name.
func renameCollision(registered map[string]workspace, name, key, session string) error {
	for k, w := range registered {
		if k == key || (session != "" && w.TmuxID == session) {
			continue
		}
		if w.sessionName() == name {
			return fmt.Errorf("a saved session already uses the tmux name %s", name)
		}
	}
	return nil
}

// Renames a session (an action target) and says what it did. A Pi ID, from
// the dashboard, must still be the target's.
func (a *app) rename(target, name, piID string) (string, error) {
	if !validName.MatchString(name) {
		return "", fmt.Errorf("use letters, digits, _ or -, starting with a letter or digit")
	}
	s, err := a.renameSubject(target)
	if err != nil {
		return "", err
	}
	if piID != "" && s.piID != piID {
		return "", fmt.Errorf("Pi session has changed; select it again")
	}
	if name == s.current {
		return "already named " + name, nil
	}
	piChange := s.piID != ""
	if s.pane.ID != "" {
		piChange = s.pane.Title != name
	}
	tmuxChange := (s.session != "" || s.saved.PiID != "" && s.note == "") && s.tmuxName != name
	if err := a.checkRenameFree(name, s); err != nil {
		return "", err
	}
	message := "renamed " + s.current + " to " + name
	if s.piID == "" {
		message = "renamed tmux session " + s.current + " to " + name
	} else if s.note != "" {
		message = "renamed Pi session " + s.current + " to " + name + "; " + s.note
	}
	var pid int
	if s.pane.ID != "" && piChange {
		// Before changing anything: an old extension would die of the signal.
		if pid, err = a.piProcess(s.pane); err != nil {
			return "", err
		}
	}
	renamed := false
	if s.session != "" && s.tmuxName != name {
		if err := a.run("tmux", "rename-session", "-t", s.session, name); err != nil {
			return "", err
		}
		renamed = true
	}
	undo := func(err error) error {
		if renamed {
			err = errors.Join(err, a.run("tmux", "rename-session", "-t", s.session, s.tmuxName))
		}
		return err
	}
	if s.pane.ID != "" && piChange {
		if err := a.askPi(s.pane.ID, pid, name); err != nil {
			return "", undo(err)
		}
	}
	err = a.saveRename(s, name, piChange, tmuxChange)
	if err != nil && s.pane.ID == "" {
		return "", undo(err)
	}
	return message, err
}

// Saves the new names, so that discovery shows them and resume uses them.
// A stopped session must not have changed since it was resolved.
func (a *app) saveRename(s renameSubject, name string, piChange, tmuxChange bool) error {
	var err error
	writeErr := changeRegistry(func(registry map[string]workspace) {
		if s.key == "" {
			// A shell-only session: its workspace's stopped Pi sessions
			// resume into it, under its new name.
			for key, w := range registry {
				if w.PiID != "" && !w.Manual && w.TmuxID == s.session {
					w.TmuxName = name
					registry[key] = w
				}
			}
			return
		}
		w, ok := registry[s.key]
		if !ok {
			if s.pane.ID == "" {
				err = fmt.Errorf("not a known session: %s", s.key)
			}
			return // startup has yet to save a running Pi; it will save the new name
		}
		if s.pane.ID == "" && w != s.saved {
			err = fmt.Errorf("session has changed; select it again")
			return
		}
		if piChange {
			w.PiName = name
		}
		if tmuxChange {
			w.TmuxName = name
		}
		registry[s.key] = w
	})
	return errors.Join(writeErr, err)
}

// The running Pi's process, as its extension published it, if it is still
// that pane's. Only an extension that handles the rename signal publishes it.
func (a *app) piProcess(p pane) (int, error) {
	text, err := a.output("tmux", "display-message", "-p", "-t", p.ID, "#{pane_pid}"+sep+"#{"+pidOption+"}")
	if err != nil {
		return 0, err
	}
	root, published, _ := strings.Cut(text, sep)
	pid, err := strconv.Atoi(published)
	if published == "" || err != nil || pid <= 1 {
		return 0, errOldExtension
	}
	top, err := strconv.Atoi(root)
	if err != nil || !a.descends(pid, top) {
		return 0, fmt.Errorf("Pi's process is no longer in its pane; run /reload in Pi")
	}
	return pid, nil
}

// Whether a process is root or runs under it.
func (a *app) descends(pid, root int) bool {
	for range 32 {
		if pid == root {
			return true
		}
		if pid <= 1 {
			return false
		}
		var err error
		if pid, err = a.parentPID(pid); err != nil {
			return false
		}
	}
	return false
}

// A process's parent: from /proc where there is one, else from ps.
func (a *app) parentPID(pid int) (int, error) {
	if stat, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat"); err == nil {
		// The command, in parentheses, may itself contain spaces or parentheses.
		at := bytes.LastIndexByte(stat, ')')
		if fields := strings.Fields(string(stat[at+1:])); at >= 0 && len(fields) >= 2 {
			return strconv.Atoi(fields[1])
		}
		return 0, fmt.Errorf("unexpected /proc/%d/stat", pid)
	}
	text, err := a.output("ps", "-o", "ppid=", "-p", strconv.Itoa(pid))
	if err != nil {
		return 0, err
	}
	return strconv.Atoi(strings.TrimSpace(text))
}

// How long a running Pi has to take its new name.
var renameTimeout = 5 * time.Second

// Asks the Pi in a pane to take a name, and waits until it has.
func (a *app) askPi(id string, pid int, name string) error {
	if err := a.run("tmux", "set-option", "-p", "-t", id, renameOption, name); err != nil {
		return err
	}
	if err := syscall.Kill(pid, syscall.SIGUSR2); err != nil {
		_ = a.run("tmux", "set-option", "-pu", "-t", id, renameOption)
		return fmt.Errorf("could not reach Pi: %w", err)
	}
	deadline := time.Now().Add(renameTimeout)
	for {
		if title, err := a.output("tmux", "display-message", "-p", "-t", id, "#{@agent_session}"); err == nil && title == name {
			return nil
		}
		if time.Now().After(deadline) || a.ctx.Err() != nil {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	// Withdraw the request, unless Pi has just taken it.
	if pending, _ := a.output("tmux", "show-option", "-pqv", "-t", id, renameOption); pending == name {
		_ = a.run("tmux", "set-option", "-pu", "-t", id, renameOption)
	}
	if err := a.ctx.Err(); err != nil {
		return err
	}
	return fmt.Errorf("Pi did not take the new name; run /reload in Pi and try again")
}

// The current name of a rename target, to start the prompt with.
func (a *app) currentName(target string) (string, error) {
	s, err := a.renameSubject(target)
	return s.current, err
}

// What Ctrl-R in the list runs: asks for the name, then renames. A note
// about what kept its name is shown before going back to the list.
func (a *app) renameFromList(target string) (outcome, error) {
	current, err := a.currentName(target)
	if err != nil {
		return backToList, err
	}
	name, err := a.askName("Rename "+current+" (Pi and tmux session):", current)
	if errors.Is(err, Err) || (err == nil && name == "") {
		return backToList, nil
	}
	if err != nil {
		return backToList, err
	}
	message, err := a.rename(target, name, "")
	if err != nil {
		return backToList, err
	}
	if strings.Contains(message, "keeps its name") {
		if err := a.pause(message+"\n", "enter/esc back to list"); err != nil {
			return backToList, err
		}
	}
	return backToList, nil
}

// A line of text, started with a value: fzf's prompt, or without fzf, the
// built-in one.
func (a *app) askName(question, value string) (string, error) {
	if _, err := exec.LookPath("fzf"); err != nil {
		answer, ok, err := runLinePrompt(a.ctx, &linePrompt{header: question, prompt: "> ", footer: hints("enter rename", "esc back"),
			text: value, cursor: len(value)})
		if err == nil && !ok {
			err = Err
		}
		return answer, err
	}
	return a.ask(question, hints("enter rename", "esc back"), "--query="+value)
}
