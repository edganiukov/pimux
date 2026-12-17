package pimux

import (
	"errors"
	"slices"
	"strings"
	"testing"
)

// Opens the command line, types a command, and presses enter.
func command(d *dashboard, line string) effect {
	typeKeys(d, ":")
	d.update(key{text: line})
	return press(d, "enter")
}

func TestParseCommand(t *testing.T) {
	for _, tc := range []struct {
		line, name string
		bang       bool
		arg        string
	}{
		{"q", "q", false, ""},
		{"q!", "q", true, ""},
		{" :rm! ", "rm", true, ""},
		{"task! fix the  login page", "task", true, "fix the  login page"},
		{"task fix it", "task", false, "fix it"},
		{"new fix-auth@main", "new", false, "fix-auth@main"},
		{"ren  other ", "ren", false, "other"},
		{"o", "o", false, ""},
		{"", "", false, ""},
	} {
		name, bang, arg := parseCommand(tc.line)
		if name != tc.name || bang != tc.bang || arg != tc.arg {
			t.Errorf("%q = %q %v %q", tc.line, name, bang, arg)
		}
	}
	for _, short := range [][2]string{{"o", "open"}, {"ren", "rename"}, {"rm", "remove"}, {"sh", "shell"}, {"h", "help"}, {"q", "quit"}} {
		if c, ok := findCommand(short[0]); !ok || c.names[0] != short[1] {
			t.Errorf("%s: %v", short[0], c.names)
		}
	}
}

func TestCommandLineEditing(t *testing.T) {
	d := vimDashboard()
	// : opens it, with a cursor, as in INSERT.
	typeKeys(d, ":")
	if !d.cmd.open || d.normal() || d.hint() != "COMMAND · enter run · tab complete · up/down history · esc cancel" {
		t.Fatalf(": = %+v, %q", d.cmd, d.hint())
	}
	typeKeys(d, "stop")
	if text, ghost := d.inputLine(); text != ":stop" || ghost != "" || d.inputCursor() != 5 {
		t.Fatalf("line %q %q %d", text, ghost, d.inputCursor())
	}
	// Esc cancels, back to NORMAL, running nothing.
	if e := press(d, "esc"); e.kind != "" || d.cmd.open || d.insert || d.pending != nil || !strings.HasPrefix(d.hint(), "NORMAL") {
		t.Fatalf("esc = %+v", e)
	}
	// Backspace on an empty line closes it too; a task typed before stays.
	typeKeys(d, "i")
	typeKeys(d, "draft")
	press(d, "esc")
	typeKeys(d, ":")
	if press(d, "backspace"); d.cmd.open || d.input != "draft" {
		t.Fatalf("backspace: %v %q", d.cmd.open, d.input)
	}
	// An unknown command is a notice, in NORMAL.
	if e := command(d, "foo bar"); e.kind != "" || d.hint() != "NORMAL · not a command: foo" {
		t.Fatalf("foo = %+v, %q", e, d.hint())
	}
	// Bad or missing arguments, and a ! where none goes, show the usage.
	for line, want := range map[string]string{
		"rename":      "usage: :rename <name>",
		"rename a b":  "usage: :rename <name>",
		"task":        "usage: :task[!] <task>",
		"pin now":     "usage: :pin",
		"open!":       "usage: :open [name]",
		"group lines": "usage: :group [status or dir]",
	} {
		if e := command(d, line); e.kind != "" || d.notice != want || d.cmd.open || d.insert {
			t.Errorf("%q = %+v, %q", line, e, d.notice)
		}
	}
	// In the default keymap, : just types.
	d = loadedDashboard()
	typeText(d, ":q")
	if d.input != ":q" || d.cmd.open {
		t.Fatalf("default keymap: %q", d.input)
	}
}

func TestCommandLineHistoryAndCompletion(t *testing.T) {
	d := vimDashboard()
	command(d, "group")
	command(d, "group")
	command(d, "help")
	command(d, "pin")
	if got := strings.Join(d.cmd.history, ","); got != "pin,help,group" {
		t.Fatalf("history = %q", got)
	}
	// Up goes back, down forward, then to what was typed.
	typeKeys(d, ":")
	typeKeys(d, "gr")
	for _, step := range []struct{ key, want string }{
		{"up", "pin"}, {"up", "help"}, {"up", "group"}, {"up", "group"}, {"down", "help"},
		{"down", "pin"}, {"down", "gr"}, {"down", "gr"},
	} {
		if press(d, step.key); d.cmd.text != step.want || d.cursor != len(step.want) {
			t.Fatalf("%s: %q", step.key, d.cmd.text)
		}
	}
	// Tab completes a command, and cycles through several.
	press(d, "ctrl+i")
	if d.cmd.text != "group" {
		t.Fatalf("tab = %q", d.cmd.text)
	}
	press(d, "ctrl+u")
	typeKeys(d, "p")
	for _, want := range []string{"pin", "prs", "project", "pin"} {
		if press(d, "ctrl+i"); d.cmd.text != want {
			t.Fatalf("tab = %q, want %q", d.cmd.text, want)
		}
	}
	// And a session's name, for :open.
	press(d, "ctrl+u")
	typeKeys(d, "o d")
	if press(d, "ctrl+i"); d.cmd.text != "o docs" {
		t.Fatalf("tab = %q", d.cmd.text)
	}
	press(d, "ctrl+u")
	typeKeys(d, "zz")
	if press(d, "ctrl+i"); d.cmd.text != "zz" {
		t.Fatalf("tab = %q", d.cmd.text)
	}
}

func TestCommands(t *testing.T) {
	d := vimDashboard()
	d.rows[0].PiID, d.rows[0].Path = "pi-1", "/src/api"
	// :new: a name, with a worktree or not, as the name input's enter.
	for _, name := range []string{"notes", "fix@", "fix@main"} {
		if e := command(d, "new "+name); e.kind != "" || d.queue[len(d.queue)-1].action.target != name {
			t.Fatalf("new %s: %+v", name, d.queue)
		}
	}
	// Alone, it opens the name input.
	if command(d, "new"); d.mode != nameMode || !d.insert {
		t.Fatalf(":new: %v %v", d.mode, d.insert)
	}
	press(d, "esc", "esc")
	// :task, :task!.
	d.queue = nil
	command(d, "task fix the login")
	command(d, "task! write notes")
	if len(d.queue) != 2 || d.queue[0].action.prompt != "fix the login" || d.queue[0].action.noWorktree ||
		d.queue[1].action.prompt != "write notes" || !d.queue[1].action.noWorktree {
		t.Fatalf("task: %+v", d.queue)
	}
	d.queue = nil
	// :open, :o: the selected row.
	if e := command(d, "o"); e.kind != "jump" || e.target != "%1" {
		t.Fatalf(":o = %+v", e)
	}
	// :rename renames at once; the same name is a notice.
	if e := command(d, "ren other"); e.kind != "" || len(d.queue) != 1 || d.queue[0].action.kind != "rename" ||
		d.queue[0].action.rename != "other" || d.queue[0].action.target != "%1" || d.prompt != noPrompt {
		t.Fatalf("rename = %+v", d.queue)
	}
	d.queue = nil
	if command(d, "rename fix-auth"); len(d.queue) != 0 || d.notice != "already named fix-auth" {
		t.Fatalf("same name: %q", d.notice)
	}
	// What the rename prompt refuses, it refuses too.
	d.selected = "/repo/.worktrees/old"
	if command(d, "rename x"); d.selected != "/repo/.worktrees/old" || len(d.queue) != 0 || d.notice != errNoPiSession.Error() {
		t.Fatalf("no Pi session: %q", d.notice)
	}
	d.selected = "group:Working"
	if command(d, "rename x"); len(d.queue) != 0 || d.notice != "no session selected" {
		t.Fatalf("heading: %q", d.notice)
	}
	d.selected = "%1"
	// :stop, :remove: their prompts' questions.
	if e := command(d, "stop"); e.kind != "ask-stop" || e.request.confirm {
		t.Fatalf("stop = %+v", e)
	}
	d.pending = nil
	if e := command(d, "rm"); e.kind != "ask-remove" || e.request.confirm || e.request.confirmForce {
		t.Fatalf("rm = %+v", e)
	}
	d.pending = nil
	// :shell, :pin, :prs, :project, :refresh, :help, :group.
	if command(d, "sh"); len(d.queue) != 1 || d.queue[0].action.kind != "shell" || d.queue[0].action.target != "%1" {
		t.Fatalf("sh = %+v", d.queue)
	}
	d.queue = nil
	if e := command(d, "pin"); e.kind != "pins" {
		t.Fatalf("pin = %+v", e)
	}
	if e := command(d, "project"); e.kind != "scope" {
		t.Fatalf("project = %+v", e)
	}
	if e := command(d, "refresh"); e.kind != "rows" {
		t.Fatalf("refresh = %+v", e)
	}
	d.loading = false
	if command(d, "h"); !d.help {
		t.Fatal(":h")
	}
	for _, step := range []struct {
		line string
		want bool
	}{{"group", true}, {"group dir", true}, {"group status", false}, {"group status", false}, {"group", true}} {
		if command(d, step.line); d.byDirectory != step.want {
			t.Fatalf("%s: %v", step.line, d.byDirectory)
		}
	}
	command(d, "group status")
	if e := command(d, "prs"); e.kind != "prs" || !d.prs.open {
		t.Fatalf("prs = %+v", e)
	}
	// In the panel, : still opens; session commands are a notice.
	for _, line := range []string{"rename x", "stop", "rm!", "sh", "pin", "clean", "new"} {
		if e := command(d, line); e.kind != "" || d.prompt != noPrompt || len(d.queue) != 0 ||
			d.notice != "not in the pull request panel: p closes it" {
			t.Fatalf("panel %s: %+v, %q", line, e, d.notice)
		}
	}
	if command(d, "prs"); d.prs.open {
		t.Fatal(":prs did not close")
	}
	// :clean with nothing merged.
	if command(d, "clean"); d.prompt != noPrompt || d.notice != "no merged workspaces to remove" {
		t.Fatalf("clean: %q", d.notice)
	}
	// :q leaves, as esc does; :q! quits, as ctrl-c does.
	if e := command(d, "q"); e.kind != "last" {
		t.Fatalf(":q = %+v", e)
	}
	if e := command(d, "q!"); e.kind != "quit" {
		t.Fatalf(":q! = %+v", e)
	}
	command(d, "task queued")
	if e := command(d, "q!"); e.kind != "" || d.prompt != quitPrompt {
		t.Fatalf(":q! queued = %+v", e)
	}
	if e := press(d, "ctrl+c"); e.kind != "quit" {
		t.Fatalf("confirmed = %+v", e)
	}
}

func TestCommandOpenByName(t *testing.T) {
	d := vimDashboard()
	d.rows = append(d.rows, makeRow("%5", "docs-old", "5.0", "site", done, "", "1h", ""))
	// Exact first, though docs also begins docs-old.
	if e := command(d, "open docs"); e.kind != "jump" || e.target != "%2" || d.selected != "%2" {
		t.Fatalf("exact = %+v", e)
	}
	// A unique prefix.
	if e := command(d, "open fix"); e.kind != "jump" || e.target != "%1" || d.selected != "%1" {
		t.Fatalf("prefix = %+v", e)
	}
	// A stopped one resumes, in the queue.
	if command(d, "o ol"); len(d.queue) != 1 || d.queue[0].action.kind != "resume" || d.queue[0].action.target != "/repo/.worktrees/old" {
		t.Fatalf("stopped = %+v", d.queue)
	}
	d.queue = nil
	// Ambiguous, and none.
	if e := command(d, "open do"); e.kind != "" || d.notice != "ambiguous: docs, docs-old" {
		t.Fatalf("ambiguous = %+v, %q", e, d.notice)
	}
	if e := command(d, "open zz"); e.kind != "" || d.notice != "no session: zz" {
		t.Fatalf("none = %+v, %q", e, d.notice)
	}
}

func TestCommandBang(t *testing.T) {
	d := vimDashboard()
	d.rows[0].PiID = "pi-1"
	// :stop! asks only for the facts, then stops without a prompt.
	e := command(d, "stop!")
	if e.kind != "ask-stop" || !e.request.confirm {
		t.Fatalf("stop! = %+v", e)
	}
	d.update(askResult{request: e.request, kind: stopPrompt, target: "%1", pane: pane{ID: "%1", PiID: "pi-1"}})
	if d.prompt != noPrompt || len(d.queue) != 1 || d.queue[0].action.kind != "stop" ||
		d.queue[0].action.target != "%1" || d.queue[0].action.piID != "pi-1" {
		t.Fatalf("stop!: %v %+v", d.prompt, d.queue)
	}
	d.queue = nil
	// :rm! removes without a prompt, safely: never forced.
	w := workspace{Path: "/src/api", Main: "/src/api", Name: "fix-auth", PiID: "pi-1"}
	d.rows[0].Path = w.Path
	safe := removal{w: w, stopPane: "%1", force: []string{"discards changes"}}
	// Another key meanwhile cancels it, as it does a prompt's question:
	// a ctrl-d never turns it into a forced removal.
	e = command(d, "rm!")
	press(d, "ctrl+d")
	d.update(askResult{request: e.request, kind: removePrompt, target: "%1", removal: safe})
	if d.prompt != noPrompt || len(d.queue) != 0 || d.pending.confirm {
		t.Fatalf("rm! ctrl-d: %v %+v", d.prompt, d.queue)
	}
	d.pending = nil
	for _, line := range []string{"rm!", "remove!"} {
		e = command(d, line)
		if e.kind != "ask-remove" || !e.request.confirm || e.request.confirmForce {
			t.Fatalf("%s = %+v", line, e)
		}
		d.update(askResult{request: e.request, kind: removePrompt, target: "%1", removal: safe})
		if d.prompt != noPrompt || len(d.queue) != 1 || d.queue[0].action.kind != "remove" || d.queue[0].action.force {
			t.Fatalf("%s: %v %+v", line, d.prompt, d.queue)
		}
		d.queue = nil
	}
	// A removal safety refuses fails with the reason, rather than ask to force.
	refused := removal{w: w, stopPane: "%1", refused: errors.New("Pi is waiting")}
	e = command(d, "rm!")
	d.update(askResult{request: e.request, kind: removePrompt, target: "%1", removal: refused})
	if len(d.queue) != 0 || d.prompt != failure || d.forcing || !strings.Contains(d.failed[1].text, "Pi is waiting") {
		t.Fatalf("refused: %v %+v %+v", d.prompt, d.queue, d.failed)
	}
	press(d, "esc")
	// :clean! removes the merged ones without the prompt.
	d.rows = append(d.rows, row{ID: "/repo/.worktrees/done", Name: "done", Path: "/repo/.worktrees/done",
		Root: "/repo", Branch: "done", State: "stopped", Status: "merged", Rank: 4})
	if command(d, "clean!"); d.prompt != noPrompt || len(d.queue) != 1 || d.queue[0].action.kind != "remove" ||
		d.queue[0].action.force || d.queue[0].action.removal.w.Path != "/repo/.worktrees/done" {
		t.Fatalf("clean!: %v %+v", d.prompt, d.queue)
	}
	d.queue = nil
	if command(d, "clean"); d.prompt != cleanPrompt {
		t.Fatalf("clean: %v", d.prompt)
	}
}

func TestCommandLineView(t *testing.T) {
	m := &dashboardModel{d: *vimDashboard(), width: 70, height: 40}
	m.frame()
	// A bar cursor, at the end of :text, and the command line's hint.
	typeKeys(&m.d, ":")
	typeKeys(&m.d, "ren x")
	if frame := m.frame(); !strings.Contains(frame, "\x1b[6 q") {
		t.Fatalf("frame: %q", frame)
	}
	if _, plain, x := viewLines(t, m); x != 8 || !slices.Contains(plain, "❯ :ren x") ||
		!slices.Contains(plain, "  COMMAND · enter run · tab complete · up/down history · esc cancel") {
		t.Fatalf("screen: cursor %d\n%s", x, strings.Join(plain, "\n"))
	}
	// The help lists the commands.
	press(&m.d, "esc")
	typeKeys(&m.d, "?")
	if _, plain, _ := viewLines(t, m); !slices.Contains(plain, "  :q :q!    go back to the previous session; quit the dashboard") {
		t.Fatalf("help:\n%s", strings.Join(plain, "\n"))
	}
}
