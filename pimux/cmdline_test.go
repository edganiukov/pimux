package pimux

import (
	"errors"
	"reflect"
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

func TestShiftTabKey(t *testing.T) {
	for _, seq := range []string{"\x1b[Z", "\x1b[9;2u", "\x1b[27;2;9~"} {
		if events, _ := parseInput([]byte(seq), false); len(events) != 1 || events[0] != (key{name: "shift+tab"}) {
			t.Errorf("%q = %v", seq, events)
		}
	}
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
	press(d, "esc")
}

// The completions shown, as the words and the one picked.
func menu(d *dashboard) string {
	if !d.cmd.menu {
		return ""
	}
	words := slices.Clone(d.cmd.words)
	words[d.cmd.tab] = "[" + words[d.cmd.tab] + "]"
	return strings.Join(words, " ")
}

func TestCommandLineCompletion(t *testing.T) {
	d := vimDashboard()
	typeKeys(d, ":")
	// One: it fills in, with no list.
	typeKeys(d, "gr")
	if press(d, "ctrl+i"); d.cmd.text != "group" || d.cmd.menu || d.cursor != 5 {
		t.Fatalf("one: %q %v", d.cmd.text, d.cmd.menu)
	}
	// None: a notice, the text as it was.
	press(d, "ctrl+u")
	typeKeys(d, "zz")
	if press(d, "ctrl+i"); d.cmd.text != "zz" || d.cmd.menu || d.hint() != "COMMAND · no completions" {
		t.Fatalf("none: %q %q", d.cmd.text, d.hint())
	}
	// Several: listed, the first picked and filled in.
	press(d, "ctrl+u")
	typeKeys(d, "p")
	if press(d, "ctrl+i"); menu(d) != "[pin] prs project" || d.cmd.text != "pin" ||
		d.hint() != "COMMAND · ←/→ select · enter accept · esc back" {
		t.Fatalf("several: %q %q %q", menu(d), d.cmd.text, d.hint())
	}
	// Tab and → go on, shift-tab and ← back, wrapping round.
	for _, step := range []struct{ key, menu string }{
		{"ctrl+i", "pin [prs] project"}, {"right", "pin prs [project]"}, {"ctrl+i", "[pin] prs project"},
		{"shift+tab", "pin prs [project]"}, {"left", "pin [prs] project"}, {"left", "[pin] prs project"},
	} {
		press(d, step.key)
		if menu(d) != step.menu || d.cmd.text != d.cmd.words[d.cmd.tab] || d.cursor != len(d.cmd.text) {
			t.Fatalf("%s: %q %q", step.key, menu(d), d.cmd.text)
		}
	}
	// Esc puts back the text before tab; the command line stays.
	if press(d, "esc"); d.cmd.menu || !d.cmd.open || d.cmd.text != "p" {
		t.Fatalf("esc: %v %v %q", d.cmd.menu, d.cmd.open, d.cmd.text)
	}
	// Enter takes the one picked without running; a second enter runs it.
	press(d, "ctrl+i", "right")
	if e := press(d, "enter"); e.kind != "" || d.cmd.menu || !d.cmd.open || d.cmd.text != "prs" {
		t.Fatalf("enter: %+v %q", e, d.cmd.text)
	}
	if e := press(d, "enter"); e.kind != "prs" || d.cmd.open {
		t.Fatalf("second enter: %+v", e)
	}
	press(d, "esc")
	// Shift-tab first picks the last.
	typeKeys(d, ":")
	typeKeys(d, "p")
	if press(d, "shift+tab"); menu(d) != "pin prs [project]" {
		t.Fatalf("shift-tab: %q", menu(d))
	}
	// Typing takes the text and goes on; so does backspace.
	typeKeys(d, "x")
	if d.cmd.menu || d.cmd.text != "projectx" {
		t.Fatalf("typed: %v %q", d.cmd.menu, d.cmd.text)
	}
	press(d, "ctrl+u")
	typeKeys(d, "p")
	press(d, "ctrl+i", "backspace")
	if d.cmd.menu || d.cmd.text != "pi" {
		t.Fatalf("backspace: %v %q", d.cmd.menu, d.cmd.text)
	}
	// Up and down close it, and recall.
	d.cmd.history = []string{"help"}
	press(d, "ctrl+u")
	typeKeys(d, "p")
	press(d, "ctrl+i")
	if press(d, "up"); d.cmd.menu || d.cmd.text != "help" {
		t.Fatalf("up: %v %q", d.cmd.menu, d.cmd.text)
	}
	if press(d, "down"); d.cmd.text != "pin" {
		t.Fatalf("down: %q", d.cmd.text)
	}
	// Session names for :open, and the groupings for :group.
	press(d, "ctrl+u")
	typeKeys(d, "o ")
	if press(d, "ctrl+i"); menu(d) != "[fix-auth] docs old shell" || d.cmd.text != "o fix-auth" {
		t.Fatalf("open: %q %q", menu(d), d.cmd.text)
	}
	press(d, "esc", "ctrl+u")
	typeKeys(d, "o d")
	if press(d, "ctrl+i"); d.cmd.menu || d.cmd.text != "o docs" {
		t.Fatalf("open d: %q", d.cmd.text)
	}
	press(d, "ctrl+u")
	typeKeys(d, "group ")
	if press(d, "ctrl+i", "right"); menu(d) != "status [dir]" || d.cmd.text != "group dir" {
		t.Fatalf("group: %q %q", menu(d), d.cmd.text)
	}
}

func TestCommandLineMenuLine(t *testing.T) {
	c := cmdLine{words: []string{"alpha", "beta", "gamma", "delta", "epsilon"}}
	plain := func(s string) string { return s }
	picked := func(s string) string { return "[" + s + "]" }
	if got := c.menuLine(80, plain, picked); got != "[alpha]  beta  gamma  delta  epsilon" {
		t.Fatalf("wide: %q", got)
	}
	// Narrow, it scrolls to keep the picked one in view, marking the cuts.
	for tab, want := range []string{
		"[alpha]  beta >", "< [beta]  gamma >", "< [gamma]  delta >", "< [delta]  epsilon", "< delta  [epsilon]",
	} {
		c.tab = tab
		if got := c.menuLine(18, plain, picked); got != want {
			t.Fatalf("narrow %d: %q, want %q", tab, got, want)
		}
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
	// Tab's completions take a line above the input, from the list.
	press(&m.d, "ctrl+u")
	typeKeys(&m.d, "p")
	_, before, _ := viewLines(t, m)
	press(&m.d, "ctrl+i", "right")
	styled, plain, _ := viewLines(t, m)
	rule := slices.Index(plain, "❯ :prs") - 1
	if rule < 1 || plain[rule-1] != "  pin  prs  project" || slices.Index(before, "❯ :p")-1 != rule ||
		!strings.Contains(styled[rule-1], selectStyle.render("prs")) ||
		!slices.Contains(plain, "  COMMAND · ←/→ select · enter accept · esc back") {
		t.Fatalf("menu:\n%s", strings.Join(plain, "\n"))
	}
	// The list gives up the line: at a height where its last row is just
	// above the input, it goes.
	for m.height = 12; m.height < 40; m.height++ {
		press(&m.d, "esc")
		_, before, _ := viewLines(t, m)
		if r := slices.Index(before, "❯ :p") - 1; strings.Contains(before[r-1], "○ shell") {
			break
		}
		press(&m.d, "ctrl+i")
	}
	press(&m.d, "ctrl+i")
	if _, after, _ := viewLines(t, m); m.height == 40 || strings.Contains(strings.Join(after, "\n"), "○ shell") {
		t.Fatalf("height %d: the list kept its last row", m.height)
	}
	m.height = 40
	press(&m.d, "right")
	// Narrow, it scrolls, with < and >; with the peek or the pull request
	// panel open too.
	m.width = 16
	if _, plain, _ := viewLines(t, m); !slices.Contains(plain, "  pin  prs >") {
		t.Fatalf("narrow:\n%s", strings.Join(plain, "\n"))
	}
	press(&m.d, "right")
	if _, plain, _ := viewLines(t, m); !slices.Contains(plain, "  < project") {
		t.Fatalf("narrow last:\n%s", strings.Join(plain, "\n"))
	}
	m.width = 70
	press(&m.d, "esc", "esc")
	for _, open := range []string{"l", "p"} {
		typeKeys(&m.d, open)
		typeKeys(&m.d, ":")
		typeKeys(&m.d, "p")
		press(&m.d, "ctrl+i")
		if _, plain, _ := viewLines(t, m); !slices.Contains(plain, "  pin  prs  project") || !slices.Contains(plain, "❯ :pin") {
			t.Fatalf("%s:\n%s", open, strings.Join(plain, "\n"))
		}
		press(&m.d, "esc", "esc", "esc")
	}
	// ? lists the keys, with one line for the command line and none for
	// its commands.
	press(&m.d, "esc")
	m.width = 120
	typeKeys(&m.d, "?")
	_, plain, _ = viewLines(t, m)
	if !slices.Contains(plain, "  :         command line: enter runs, tab completes, up/down recall; :help lists the commands") {
		t.Fatalf("help:\n%s", strings.Join(plain, "\n"))
	}
	for _, line := range plain {
		if strings.HasPrefix(line, "  :") && !strings.HasPrefix(line, "  : ") {
			t.Fatalf("? lists a command: %q", line)
		}
	}
	press(&m.d, "esc")
	// :help lists every command instead, drawn as the keys are, and closes
	// as they do; ? after it shows the keys again.
	command(&m.d, "help")
	styled, plain, _ = viewLines(t, m)
	if !m.d.help || len(commandHelp()) != len(exCommands) || slices.Contains(plain, "  x         stop Pi") {
		t.Fatalf(":help:\n%s", strings.Join(plain, "\n"))
	}
	for i, c := range exCommands {
		at := slices.IndexFunc(plain, func(line string) bool {
			return strings.HasPrefix(line, "  :"+c.names[0]) && strings.HasSuffix(line, " "+c.about)
		})
		if c.about == "" || at < 0 || !strings.HasPrefix(styled[at], "  \x1b[1m:"+c.names[0]) || !strings.HasSuffix(styled[at], dimStyle.render(c.about)) {
			t.Fatalf("command %d, %s:\n%s", i, c.names[0], strings.Join(plain, "\n"))
		}
	}
	for _, want := range []string{"  :new [name[@[base]]] ", "  :task[!] <task> ", "  :open [name], :o ", "  :rename <name>, :ren ", "  :stop[!] ",
		"  :remove[!], :rm ", "  :clean[!] ", "  :shell, :sh ", "  :group [status or dir] by status", "  :help, :h ", "  :quit[!], :q "} {
		if !slices.ContainsFunc(plain, func(line string) bool { return strings.HasPrefix(line, want) }) {
			t.Fatalf(":help lacks %q:\n%s", want, strings.Join(plain, "\n"))
		}
	}
	if press(&m.d, "esc"); m.d.help {
		t.Fatal("esc kept :help")
	}
	command(&m.d, "h")
	typeKeys(&m.d, "?")
	typeKeys(&m.d, "?")
	if !m.d.help || !reflect.DeepEqual(m.d.shortcuts(), vimKeys) {
		t.Fatal("? after :help")
	}
}
