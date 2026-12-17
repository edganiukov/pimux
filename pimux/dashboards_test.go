package pimux

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRegistryKeepsOwners(t *testing.T) {
	state := t.TempDir()
	t.Setenv("XDG_STATE_HOME", state)
	path := filepath.Join(state, "pimux", "sessions.json")
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	// A registry written before owners existed still loads, unchanged.
	old := `{"pi:one": {"path": "/repo/.worktrees/one", "main": "/repo", "name": "one", "clone": false, "pi_id": "one"}}`
	if err := os.WriteFile(path, []byte(old), 0600); err != nil {
		t.Fatal(err)
	}
	registry, err := loadRegistry()
	if err != nil || registry["pi:one"].Owner != "" || registry["pi:one"].PiID != "one" {
		t.Fatalf("old registry = %+v, %v", registry, err)
	}
	owned := workspace{Path: "/repo/.worktrees/two", Main: "/repo", Name: "two", PiID: "two", Owner: "foo"}
	// A worktree whose Pi has not registered keeps its owner too.
	tree := workspace{Path: "/repo/.worktrees/three", Main: "/repo", Name: "three", Owner: "foo"}
	if tree.treeOnly() != tree {
		t.Fatalf("treeOnly dropped the owner: %+v", tree.treeOnly())
	}
	if err := updateRegistry([]workspace{owned, tree}, nil); err != nil {
		t.Fatal(err)
	}
	registry, err = loadRegistry()
	if err != nil || registry["pi:two"] != owned || registry[tree.Path] != tree || registry["pi:one"].Owner != "" {
		t.Fatalf("registry = %+v, %v", registry, err)
	}
	var raw map[string]map[string]any
	data, _ := os.ReadFile(path)
	if err := json.Unmarshal(data, &raw); err != nil || raw["pi:two"]["owner"] != "foo" {
		t.Fatalf("saved = %s, %v", data, err)
	}
	if _, ok := raw["pi:one"]["owner"]; ok {
		t.Fatalf("unowned session saved an owner: %s", data)
	}
	bad := strings.Replace(old, `"pi_id": "one"`, `"pi_id": "one", "owner": "no good"`, 1)
	if err := os.WriteFile(path, []byte(bad), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadRegistry(); err == nil {
		t.Fatal("accepted an invalid owner")
	}
}

func TestObserveKeepsOwner(t *testing.T) {
	w := workspace{Path: "/repo/.worktrees/task", Main: "/repo", Name: "task", PiID: "one", Owner: "foo"}
	// A pane whose session lost its option (tmux restarted) keeps the saved owner.
	w.observe(pane{ID: "%1", Session: "task", Pi: true, PiID: "one"})
	if w.Owner != "foo" {
		t.Fatalf("owner = %q", w.Owner)
	}
	w.observe(pane{ID: "%1", Session: "task", Pi: true, PiID: "one", Owner: "bar"})
	if w.Owner != "bar" {
		t.Fatalf("owner = %q", w.Owner)
	}
	// Startup snapshots start from a fresh workspace; the saved owner survives.
	base := workspace{Path: w.Path, Main: w.Main, Name: w.Name}
	p := pane{ID: "%2", Path: w.Path, Pi: true, PiID: "one"}
	if got := base.observed(p, []workspace{w}); got.Owner != "bar" {
		t.Fatalf("observed owner = %q", got.Owner)
	}
}

func TestOwnedRows(t *testing.T) {
	mine := makeRow("%1", "mine", "0.0", "repo", busy, "", "1m", "")
	mine.own("foo")
	other := makeRow("%2", "other", "0.0", "repo", busy, "", "1m", "")
	other.own("bar")
	manual := makeRow("pi:x", "manual", "-", "repo", "stopped", "manual", "", "")
	rows := []row{mine, other, manual}
	if got := ownedBy(rows, ""); len(got) != 3 {
		t.Fatalf("unnamed dashboard rows = %+v", got)
	}
	if got := ownedBy(rows, "foo"); len(got) != 1 || got[0].ID != "%1" {
		t.Fatalf("named dashboard rows = %+v", got)
	}
	if got := ownedBy(rows, "none"); len(got) != 0 {
		t.Fatalf("empty dashboard rows = %+v", got)
	}
	// The owner tag stays in the name's column, so that the columns line up.
	plain := makeRow("%1", "mine", "0.0", "repo", busy, "", "1m", "")
	if !strings.Contains(mine.Display, "mine \x1b[2m@foo\x1b[0m") ||
		textWidth(mine.Display) != textWidth(plain.Display) {
		t.Fatalf("display = %q, plain %q", mine.Display, plain.Display)
	}
	long := makeRow("%1", strings.Repeat("n", 30), "0.0", "repo", busy, "", "1m", "")
	long.own("dashboard")
	if textWidth(long.Display) != textWidth(plain.Display) || !strings.Contains(long.Display, "@dashboard") {
		t.Fatalf("long display = %q", long.Display)
	}
	if !matches(mine, "@foo") || matches(other, "@foo") {
		t.Fatal("search ignores the owner")
	}
}

func TestDashboardNames(t *testing.T) {
	for _, tc := range []struct {
		session, name string
		ok            bool
	}{
		{"pimux", "", true},
		{"foo@pimux", "foo", true},
		{"@pimux", "", false},
		{"a b@pimux", "", false},
		{"a@b@pimux", "", false},
		{"pimux@foo", "", false},
		{"pimuxfoo", "", false},
		{"task", "", false},
	} {
		if name, ok := dashboardName(tc.session); name != tc.name && tc.ok || ok != tc.ok {
			t.Errorf("dashboardName(%q) = %q, %v", tc.session, name, ok)
		}
	}
	if dashboardSessionName("") != "pimux" || dashboardSessionName("foo") != "foo@pimux" {
		t.Fatal("dashboard session names")
	}
	if nativeOption("") != "@pimux_native_pane" || nativeOption("foo") != "@pimux_native_pane_foo" {
		t.Fatal("dashboard pane options")
	}
}

func TestFormatEscape(t *testing.T) {
	if got := formatEscape("/a#b/#{x}"); got != "/a##b/##{x}" {
		t.Fatal(got)
	}
}

func TestNameFlag(t *testing.T) {
	a := &app{}
	for _, args := range [][]string{{"--name", "bad name"}, {"--name", "foo", "list"}, {"--name", "foo", "back"}} {
		if _, err := a.dispatch(args); err == nil {
			t.Errorf("dispatch(%q) succeeded", args)
		}
	}
}

func TestDashboardEntriesHelpers(t *testing.T) {
	for _, tc := range []struct {
		entry dashboardEntry
		want  string
	}{
		{dashboardEntry{}, "pimux"},
		{dashboardEntry{blocked: 1}, "pimux                1 blocked"},
		{dashboardEntry{blocked: 1, working: 2}, "pimux                1 blocked · 2 working"},
		{dashboardEntry{name: "mono", working: 1}, "mono@pimux           1 working"},
		{dashboardEntry{name: "foo"}, "foo@pimux"},
	} {
		if got := tc.entry.label(); got != tc.want {
			t.Errorf("%+v.label() = %q, want %q", tc.entry, got, tc.want)
		}
	}
	var out bytes.Buffer
	a := &app{out: &out}
	if err := a.pickFrom(nil); err != nil {
		t.Fatalf("pickFrom(nil) = %v", err)
	}
	if got := out.String(); got != "pimux: no running dashboards\n" {
		t.Fatalf("pickFrom(nil) output = %q", got)
	}
}
