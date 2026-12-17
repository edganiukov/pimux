package pimux

import (
	"context"
	"strings"
	"testing"
)

func TestRenameRejectsInvalidNames(t *testing.T) {
	a := &app{ctx: context.Background()}
	for _, name := range []string{"", "-x", "_x", "a b", "a@pimux", "a:b", "x.y", "a;", "日本"} {
		if _, err := a.rename("%1", name, ""); err == nil || !strings.Contains(err.Error(), "use letters") {
			t.Errorf("rename to %q: %v", name, err)
		}
	}
	// The dashboard's own session name is taken, whatever tmux says.
	if err := a.checkRenameFree("pimux", renameSubject{}); err == nil || !strings.Contains(err.Error(), "dashboard") {
		t.Errorf("pimux: %v", err)
	}
}

func TestRenameCollision(t *testing.T) {
	registered := map[string]workspace{
		"pi:a":          {Path: "/repo/.worktrees/a", Main: "/repo", Name: "a", PiID: "a", TmuxName: "review", TmuxID: "$1"},
		"pi:b":          {Path: "/repo/.worktrees/b", Main: "/repo", Name: "b", PiID: "b"},
		"/repo/.wt/old": {Path: "/repo/.worktrees/old", Main: "/repo", Name: "old"},
		"pi:m":          {Path: "/src", Main: "/src", Manual: true, PiID: "m", TmuxName: "shared", TmuxID: "$7"},
	}
	for _, tc := range []struct {
		name, key, session string
		taken              bool
	}{
		{"review", "", "", true}, // a saved tmux name
		{"b", "", "", true},      // a workspace's own name, as resume would use it
		{"old", "", "", true},    // even without a Pi session: a shell opens it
		{"fresh", "", "", false},
		{"a", "", "", false},            // a's tmux session is named review
		{"review", "pi:a", "", false},   // its own entry
		{"shared", "pi:x", "$7", false}, // a sibling in the same tmux session
		{"shared", "pi:x", "$8", true},
	} {
		err := renameCollision(registered, tc.name, tc.key, tc.session)
		if (err != nil) != tc.taken {
			t.Errorf("%s from %s in %s: %v", tc.name, tc.key, tc.session, err)
		}
	}
}

func TestSavedRenameSurvivesDiscovery(t *testing.T) {
	t.Setenv("XDG_STATE_HOME", t.TempDir())
	w := workspace{Path: "/repo/.worktrees/task", Main: "/repo", Name: "task", Branch: "task", PiID: "task-id",
		PiName: "task", TmuxName: "task", TmuxID: "$1", Owner: "foo"}
	if err := updateRegistry([]workspace{w}, nil); err != nil {
		t.Fatal(err)
	}
	// A discovery snapshot taken before the rename.
	before, err := loadRegistry()
	if err != nil {
		t.Fatal(err)
	}
	a := &app{ctx: context.Background()}
	s := renameSubject{current: "task", saved: w, key: w.key(), piID: w.PiID, tmuxName: "task"}
	if err := a.saveRename(s, "auth-fix", true, true); err != nil {
		t.Fatal(err)
	}
	// Discovery records the stopped session as it saw it, which must not
	// undo the rename.
	stale := before[w.key()]
	if err := reconcileRegistry(before, []workspace{stale}, nil); err != nil {
		t.Fatal(err)
	}
	saved, err := loadRegistry()
	got := saved[w.key()]
	want := w
	want.PiName, want.TmuxName = "auth-fix", "auth-fix"
	if err != nil || got != want {
		t.Fatalf("registry = %+v, %v", got, err)
	}
	// Resume opens a tmux session under the new name, and Pi gets it too;
	// the worktree, branch and owner stay, and the legacy convention no
	// longer adopts a session named for the worktree.
	if got.sessionName() != "auth-fix" || got.Name != "task" || got.Branch != "task" || got.Owner != "foo" ||
		got.canAdopt(pane{Session: "task", Path: got.Path}) {
		t.Fatalf("renamed = %+v", got)
	}
	// A running Pi's later observation keeps the name it published.
	live := got.treeOnly().observed(pane{ID: "%1", Pi: true, PiID: "task-id", Title: "auth-fix", Session: "auth-fix", Path: got.Path},
		[]workspace{got})
	if live.PiName != "auth-fix" || live.TmuxName != "auth-fix" {
		t.Fatalf("observed = %+v", live)
	}
	// A stopped session that changed since it was resolved is not renamed.
	if err := a.saveRename(s, "other", true, true); err == nil || !strings.Contains(err.Error(), "changed") {
		t.Fatalf("stale rename: %v", err)
	}
	if saved, _ := loadRegistry(); saved[w.key()] != want {
		t.Fatalf("stale rename saved %+v", saved[w.key()])
	}
}

func TestLinePrompt(t *testing.T) {
	p := &linePrompt{header: "Rename task (Pi and tmux session):", prompt: "> ", footer: "enter rename · esc back",
		text: "task", cursor: 4, width: 40, height: 6}
	for _, k := range []key{{name: "backspace"}, {"s", "s"}, {name: "home"}, {"x", "x"}, {name: "end"}, {text: "-a\nb "}} {
		if done, _ := p.update(k); done {
			t.Fatalf("%+v ended the prompt", k)
		}
	}
	if p.text != "xtass-a b" || p.cursor != len(p.text) {
		t.Fatalf("text %q at %d", p.text, p.cursor)
	}
	p.update(key{name: "ctrl+w"})
	p.update(key{name: "ctrl+e"}) // not a key here
	if p.text != "xtass-a " {
		t.Fatalf("ctrl-w = %q", p.text)
	}
	lines := p.view()
	plain := make([]string, len(lines))
	for i, line := range lines {
		plain[i] = sgrSequence.ReplaceAllString(line, "")
		if textWidth(line) > p.width {
			t.Fatalf("line %d too wide: %q", i, line)
		}
	}
	if len(lines) != 6 || plain[0] != "  Rename task (Pi and tmux session):" || plain[1] != "> xtass-a  " ||
		plain[5] != "  enter rename · esc back" {
		t.Fatalf("view = %q", plain)
	}
	// On one line, the input still shows.
	p.height = 1
	if lines := p.view(); len(lines) != 1 || !strings.HasPrefix(sgrSequence.ReplaceAllString(lines[0], ""), "> xtass") {
		t.Fatalf("small = %q", lines)
	}
	if done, answered := p.update(key{name: "enter"}); !done || !answered {
		t.Fatal("enter did not answer")
	}
	for _, name := range []string{"esc", "ctrl+c"} {
		if done, answered := p.update(key{name: name}); !done || answered {
			t.Fatalf("%s did not cancel", name)
		}
	}
}
