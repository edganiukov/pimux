package pimux

import (
	"errors"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

func vimDashboard() *dashboard {
	d := loadedDashboard()
	d.setKeymap("vim")
	return d
}

// Keys typed one at a time, as the terminal sends them.
func typeKeys(d *dashboard, text string) effect {
	var e effect
	for _, r := range text {
		e = d.update(key{name: string(r), text: string(r)})
	}
	return e
}

func TestVimKeymapOption(t *testing.T) {
	// Unset or any other value is the default keymap: keys type.
	for _, value := range []string{"", "emacs", "Vim"} {
		d := loadedDashboard()
		d.update(d.refresh(false))
		d.update(rowsResult{rows: dashboardRows(), keymap: &value})
		typeText(d, "jd")
		if d.vim || d.input != "jd" {
			t.Fatalf("%q: vim %v, input %q", value, d.vim, d.input)
		}
	}
	// An explicit refresh's result turns it on, in NORMAL, and off again.
	d := loadedDashboard()
	vim, off := "vim", ""
	d.update(d.refresh(false))
	d.update(rowsResult{rows: dashboardRows(), keymap: &vim})
	if !d.vim || d.insert || !strings.HasPrefix(d.hint(), "NORMAL") {
		t.Fatalf("on: vim %v, insert %v, hint %q", d.vim, d.insert, d.hint())
	}
	// A tick's result does not say, and changes nothing.
	d.update(d.refresh(true))
	if d.update(rowsResult{rows: dashboardRows()}); !d.vim {
		t.Fatal("a tick turned it off")
	}
	d.update(d.refresh(false))
	if d.update(rowsResult{rows: dashboardRows(), keymap: &off}); d.vim || d.hint() != "? for shortcuts" {
		t.Fatalf("off: %v, %q", d.vim, d.hint())
	}
}

func TestVimNormalAndInsert(t *testing.T) {
	d := vimDashboard()
	// NORMAL by default: printable keys and pastes never reach the input.
	typeKeys(d, "qwetyuQ!1 ")
	d.update(key{text: "pasted"})
	press(d, "backspace", "shift+enter", "ctrl+u")
	if d.input != "" || d.insert || d.mode != promptMode || d.prompt != noPrompt || len(d.queue) != 0 {
		t.Fatalf("normal typed: input %q, insert %v, mode %v", d.input, d.insert, d.mode)
	}
	if d.hint() != "NORMAL · i task · o name · / search · ? keys" {
		t.Fatalf("hint = %q", d.hint())
	}
	if _, ghost := d.inputLine(); ghost != "i to describe a task · o name · / search" {
		t.Fatalf("ghost = %q", ghost)
	}
	// i types a task; esc keeps it for i to resume, at its end.
	typeKeys(d, "i")
	if !d.insert || !strings.HasPrefix(d.hint(), "INSERT") {
		t.Fatalf("i: insert %v, hint %q", d.insert, d.hint())
	}
	typeKeys(d, "fix jk")
	press(d, "esc")
	if d.insert || d.input != "fix jk" {
		t.Fatalf("esc: insert %v, input %q", d.insert, d.input)
	}
	typeKeys(d, "jx")
	if d.input != "fix jk" {
		t.Fatalf("normal typed into the kept task: %q", d.input)
	}
	typeKeys(d, "a")
	typeKeys(d, "!")
	if !d.insert || d.input != "fix jk!" {
		t.Fatalf("a: %q", d.input)
	}
	// Ctrl-U clears; up and down still move the list.
	press(d, "ctrl+u")
	selected := d.selected
	press(d, "down")
	if d.input != "" || d.selected == selected || !d.insert {
		t.Fatalf("ctrl-u, down: input %q, selected %q", d.input, d.selected)
	}
	// Enter starts the task's session, then NORMAL.
	typeKeys(d, "a task")
	press(d, "enter")
	if d.insert || len(d.queue) != 1 || d.queue[0].action.prompt != "a task" || d.queue[0].action.noWorktree {
		t.Fatalf("enter: insert %v, queue %+v", d.insert, d.queue)
	}
	// Alt-enter: without a worktree; shift-enter a new line.
	typeKeys(d, "i")
	typeKeys(d, "one")
	press(d, "shift+enter")
	typeKeys(d, "two")
	press(d, "alt+enter")
	if d.insert || len(d.queue) != 2 || d.queue[1].action.prompt != "one\ntwo" || !d.queue[1].action.noWorktree {
		t.Fatalf("alt-enter: %+v", d.queue)
	}
	// In NORMAL, enter opens the row even with a task kept.
	d = vimDashboard()
	typeKeys(d, "i")
	typeKeys(d, "kept")
	press(d, "esc")
	if e := press(d, "enter"); e.kind != "jump" || e.target != "%1" || d.input != "kept" {
		t.Fatalf("normal enter = %+v, input %q", e, d.input)
	}
	// Esc in NORMAL goes back, keeping the task.
	if e := press(d, "esc"); e.kind != "last" || d.input != "kept" {
		t.Fatalf("normal esc = %+v", e)
	}
}

func TestVimNameAndSearch(t *testing.T) {
	d := vimDashboard()
	// o: a session by name, in INSERT.
	typeKeys(d, "o")
	if !d.insert || d.mode != nameMode {
		t.Fatalf("o: insert %v, mode %v", d.insert, d.mode)
	}
	typeKeys(d, "fix@main")
	press(d, "enter")
	if d.insert || d.mode != promptMode || len(d.queue) != 1 || d.queue[0].action.target != "fix@main" {
		t.Fatalf("o enter: %+v", d.queue)
	}
	// Ctrl-N does the same.
	if press(d, "ctrl+n"); !d.insert || d.mode != nameMode {
		t.Fatal("ctrl-n")
	}
	press(d, "esc")
	if d.insert || d.mode != nameMode {
		t.Fatal("esc left the name")
	}
	press(d, "esc")
	if d.mode != promptMode {
		t.Fatal("esc in normal kept the name")
	}

	// /: a search, typed; enter opens the match, then NORMAL.
	d = vimDashboard()
	typeKeys(d, "i")
	typeKeys(d, "task")
	press(d, "esc")
	typeKeys(d, "/")
	if !d.insert || d.mode != searchMode || d.hint() != "INSERT · type to search · enter open · esc end search" {
		t.Fatalf("/: %v, %v, %q", d.insert, d.mode, d.hint())
	}
	typeKeys(d, "docs")
	if e := press(d, "enter"); e.kind != "jump" || e.target != "%2" || d.insert {
		t.Fatalf("search enter = %+v, insert %v", e, d.insert)
	}
	// Esc ends the search back to NORMAL, and the task stays.
	typeKeys(d, "/")
	press(d, "esc")
	if d.insert || d.mode != promptMode || d.filter != "" || d.input != "task" {
		t.Fatalf("search esc: %v %v %q %q", d.insert, d.mode, d.filter, d.input)
	}
	// So does backspace on an empty search.
	typeKeys(d, "/")
	press(d, "backspace")
	if d.insert || d.mode != promptMode || d.input != "task" {
		t.Fatal("backspace on an empty search")
	}
	// A search kept in NORMAL ends with esc too, and i ends it for the task.
	typeKeys(d, "/")
	typeKeys(d, "old")
	press(d, "enter")
	if d.mode != searchMode || d.insert {
		t.Fatal("the search did not stay after enter")
	}
	typeKeys(d, "i")
	if d.mode != promptMode || d.filter != "" || !d.insert || d.input != "task" {
		t.Fatal("i in a search")
	}
}

func TestVimNormalKeys(t *testing.T) {
	// j, k, gg and G move; a g or z before any other key does nothing.
	d := vimDashboard()
	typeKeys(d, "jj")
	if d.selected != "group:Completed" {
		t.Fatalf("jj = %q", d.selected)
	}
	typeKeys(d, "k")
	if d.selected != "group:Working" {
		t.Fatalf("k = %q", d.selected)
	}
	typeKeys(d, "G")
	if d.selected != "$4" {
		t.Fatalf("G = %q", d.selected)
	}
	typeKeys(d, "g")
	if d.hint() != "NORMAL · g…" {
		t.Fatalf("g hint = %q", d.hint())
	}
	typeKeys(d, "g")
	if d.selected != "group:Needs input" || d.seq != "" {
		t.Fatalf("gg = %q", d.selected)
	}
	for _, seq := range []string{"gj", "gx", "zj", "zd", "zz"} {
		d.selected = "%1"
		if e := typeKeys(d, seq); e.kind != "" || d.selected != "%1" || d.seq != "" || d.prompt != noPrompt || d.byDirectory {
			t.Fatalf("%s = %+v, %q", seq, e, d.selected)
		}
	}
	if press(d, "down"); d.selected != "group:Working" {
		t.Fatalf("down = %q", d.selected)
	}

	effects := []struct {
		keys string
		want effect
	}{
		{"x", effect{kind: "ask-stop", target: "%1"}},
		{"s", effect{kind: "shell", target: "%1"}},
		{"p", effect{kind: "prs", count: 1, pulls: prTarget{dir: "/src/api"}}},
		{"P", effect{kind: "scope"}},
		{"R", effect{kind: "rows"}},
	}
	for _, c := range effects {
		d := vimDashboard()
		d.selected = "%1"
		e := typeKeys(d, c.keys)
		e.request = nil
		if !reflect.DeepEqual(e, c.want) && !(c.want.kind == "shell" && len(d.queue) == 1 && d.queue[0].action.kind == "shell") {
			t.Fatalf("%s = %+v", c.keys, e)
		}
	}
	d = vimDashboard()
	if typeKeys(d, "R"); !d.reload {
		t.Fatal("R did not reload the details")
	}
	d.rows[0].Path, d.rows[0].PiID = "/src/api", "one"
	if e := typeKeys(d, "m"); e.kind != "pins" || !d.pins["pi:one"] {
		t.Fatalf("m = %+v", d.pins)
	}
	// r renames, in a prompt that takes text.
	d = vimDashboard()
	d.rows[0].PiID = "abc"
	typeKeys(d, "r")
	if d.prompt != renamePrompt || d.input != "fix-auth" {
		t.Fatalf("r = %v, %q", d.prompt, d.input)
	}
	press(d, "ctrl+u")
	typeKeys(d, "auth")
	if press(d, "enter"); len(d.queue) != 1 || d.queue[0].action.rename != "auth" || d.insert {
		t.Fatalf("rename = %+v", d.queue)
	}
	// gs groups by directory; za folds the selected heading, or a row's.
	d = vimDashboard()
	if typeKeys(d, "gs"); !d.byDirectory {
		t.Fatal("gs")
	}
	typeKeys(d, "gs")
	typeKeys(d, "za")
	if !d.folded["group:Needs input"] || d.selected != "group:Needs input" {
		t.Fatalf("za on a row = %v, %q", d.folded, d.selected)
	}
	typeKeys(d, "za")
	if d.folded["group:Needs input"] {
		t.Fatal("za did not unfold")
	}
	// Enter on a heading folds it too; ? the help, with the vim keys.
	press(d, "enter")
	if !d.folded["group:Needs input"] {
		t.Fatal("enter on a heading")
	}
	typeKeys(d, "?")
	if !d.help || !reflect.DeepEqual(d.shortcuts(), vimKeys) {
		t.Fatal("?")
	}
	press(d, "esc")
	if d.help {
		t.Fatal("esc kept the help")
	}
	// Ctrl keys still work in NORMAL.
	d = vimDashboard()
	if e := press(d, "ctrl+x"); e.kind != "ask-stop" {
		t.Fatalf("ctrl-x = %+v", e)
	}
	d = vimDashboard()
	if press(d, "ctrl+s"); !d.byDirectory {
		t.Fatal("ctrl-s")
	}
	if e := press(d, "ctrl+y"); e.kind != "rows" {
		t.Fatalf("ctrl-y = %+v", e)
	}
}

func TestVimRemoveKeys(t *testing.T) {
	// d waits for a second d, saying so; alone, the timeout asks to remove.
	d := vimDashboard()
	if e := typeKeys(d, "d"); e.kind != "" || d.hint() != "NORMAL · d…" {
		t.Fatalf("d = %+v, %q", e, d.hint())
	}
	if e := d.update(keyTimeout(d.seqDue.Add(-time.Millisecond))); e.kind != "" || d.seq != "d" {
		t.Fatalf("early timeout = %+v", e)
	}
	if e := d.update(keyTimeout(d.seqDue)); e.kind != "ask-remove" || e.target != "%1" || e.request.confirmForce {
		t.Fatalf("d alone = %+v", e)
	}
	if d.seqDue.Sub(time.Now()) > seqTimeout {
		t.Fatal("the wait is too long")
	}
	// Then another key: a single d, and the key goes.
	d = vimDashboard()
	typeKeys(d, "d")
	if e := typeKeys(d, "j"); e.kind != "ask-remove" || e.target != "%1" || d.selected != "%1" || e.request.confirmForce {
		t.Fatalf("dj = %+v, %q", e, d.selected)
	}
	// Esc cancels the d, as in Vim, and the timeout then does nothing.
	d = vimDashboard()
	typeKeys(d, "d")
	if e := press(d, "esc"); e.kind != "" || d.seq != "" || d.prompt != noPrompt {
		t.Fatalf("d esc = %+v", e)
	}
	if e := d.update(keyTimeout(time.Now().Add(time.Second))); e.kind != "" {
		t.Fatalf("timeout after d esc = %+v", e)
	}
	// dd: the force prompt.
	d = vimDashboard()
	e := typeKeys(d, "dd")
	if e.kind != "ask-remove" || !e.request.confirmForce || d.seq != "" {
		t.Fatalf("dd = %+v", e)
	}
	if late := d.update(keyTimeout(time.Now().Add(time.Second))); late.kind != "" {
		t.Fatalf("timeout after dd = %+v", late)
	}
	w := workspace{Path: "/src/api", Main: "/src/api", Name: "fix-auth"}
	r := removal{w: w, stopPane: "%1", refused: errors.New("Pi is waiting"), force: []string{"stops Pi (waiting)"}}
	d.rows[0].Path = w.Path
	e.request.path = w.Path
	d.update(askResult{request: e.request, kind: removePrompt, target: "%1", removal: r})
	if d.prompt != removePrompt || !d.forcing {
		t.Fatalf("force prompt: %v %v", d.prompt, d.forcing)
	}
	want := []note{{titleTone, "Force: Stop Pi and remove fix-auth"}, {detailTone, "/src/api · branch fix-auth"},
		{cautionTone, "✗ safe removal refused: Pi is waiting"},
		{dangerTone, "⚠ forced, without the safety checks: stops Pi (waiting)"}}
	if !reflect.DeepEqual(d.notes(), want) || d.hint() != "FORCE · y/yes or fix-auth · enter force remove · esc cancel" {
		t.Fatalf("force prompt = %+v, %q", d.notes(), d.hint())
	}
	// It wants an answer, even refused.
	typeKeys(d, "n")
	if press(d, "enter"); len(d.queue) != 0 || d.prompt != noPrompt || d.insert {
		t.Fatalf("declined = %+v", d.queue)
	}
	d.update(askResult{kind: removePrompt, target: "%1", removal: r, request: nil})
	if d.forcing {
		t.Fatal("a plain removal prompt is forced")
	}
	press(d, "esc")
	for _, answer := range []string{"y", "fix-auth"} {
		d.pending = &promptRequest{key: "ctrl+d", target: "%1", path: w.Path, piID: d.rows[0].PiID, confirmForce: true}
		d.update(askResult{request: d.pending, kind: removePrompt, target: "%1", removal: r})
		typeKeys(d, answer)
		press(d, "enter")
		if len(d.queue) != 1 || !d.queue[0].action.force || d.queue[0].action.kind != "remove" {
			t.Fatalf("%q: %+v", answer, d.queue)
		}
		d.queue = nil
	}
	// Esc cancels it, back to NORMAL.
	d.pending = &promptRequest{key: "ctrl+d", target: "%1", path: w.Path, piID: d.rows[0].PiID, confirmForce: true}
	d.update(askResult{request: d.pending, kind: removePrompt, target: "%1", removal: r})
	if press(d, "esc"); d.prompt != noPrompt || d.forcing || d.insert || len(d.queue) != 0 {
		t.Fatal("esc")
	}
	// The default keymap's prompt and its second ctrl-d are unchanged.
	d = vimDashboard()
	d.update(askResult{kind: removePrompt, target: "%1", removal: r})
	if d.notes()[3] != (note{dangerTone, "⚠ force: stops Pi (waiting)"}) {
		t.Fatalf("plain = %+v", d.notes())
	}
	if press(d, "ctrl+d"); len(d.queue) != 1 || !d.queue[0].action.force {
		t.Fatal("ctrl-d in the prompt")
	}
	// A manual session's force prompt takes y/yes only.
	if !(removal{w: workspace{Manual: true, Name: "m"}}).forceConfirmed("yes") || (removal{w: workspace{Manual: true, Name: "m"}}).forceConfirmed("m") {
		t.Fatal("manual force confirmation")
	}
	// x asks to stop; a prompt answered goes back to NORMAL.
	d = vimDashboard()
	typeKeys(d, "i")
	press(d, "ctrl+x")
	if d.insert {
		t.Fatal("ctrl-x in INSERT stayed in INSERT")
	}
	d.pending = nil
	d.update(askResult{kind: stopPrompt, target: "%1", pane: pane{ID: "%1"}})
	typeKeys(d, "y")
	if press(d, "enter"); len(d.queue) != 1 || d.queue[0].action.kind != "stop" || d.insert {
		t.Fatalf("stop = %+v", d.queue)
	}
}

func TestVimPeek(t *testing.T) {
	d := vimDashboard()
	typeKeys(d, "l")
	if !d.peek.open || d.peek.name != "fix-auth" || d.hint() != "NORMAL · i reply · j/k move · h close" {
		t.Fatalf("l = %+v, %q", d.peek, d.hint())
	}
	// j and k move, and the peek follows.
	typeKeys(d, "jjj")
	if d.selected != "%2" || d.peek.name != "docs" {
		t.Fatalf("jjj = %q, %q", d.selected, d.peek.name)
	}
	// i replies; enter sends, then NORMAL.
	typeKeys(d, "i")
	typeKeys(d, "/ok")
	if !d.insert || d.input != "/ok" || d.mode != promptMode {
		t.Fatalf("reply: %q, %v", d.input, d.mode)
	}
	if e := press(d, "enter"); e.kind != "send" || e.target != "%2" || e.prompt != "/ok" || d.insert {
		t.Fatalf("send = %+v", e)
	}
	// h closes, as esc does.
	typeKeys(d, "h")
	if d.peek.open {
		t.Fatal("h")
	}
	press(d, "right")
	press(d, "esc")
	if d.peek.open {
		t.Fatal("esc")
	}
}

func TestVimPullRequestPanel(t *testing.T) {
	d := vimDashboard()
	d.a.dir = "/home/me/repo"
	e := typeKeys(d, "p")
	d.update(prsResult{token: e.count, target: e.pulls, list: testPulls(t)})
	if !d.prs.open || d.hint() != "NORMAL · enter open in browser · / filter · p close · R reload" {
		t.Fatalf("p: %v, %q", d.prs.open, d.hint())
	}
	// j and k move in the panel, not the list; enter opens in the browser.
	selected := d.selected
	typeKeys(d, "jjk")
	if d.selected != selected || d.prs.index != 1 {
		t.Fatalf("jjk: %q, %d", d.selected, d.prs.index)
	}
	if e := press(d, "enter"); e.kind != "browse" || e.count != 121 {
		t.Fatalf("enter = %+v", e)
	}
	typeKeys(d, "G")
	if d.prs.index != 5 {
		t.Fatalf("G = %d", d.prs.index)
	}
	// List keys other than the panel's do nothing.
	if e := typeKeys(d, "xsrmloza"); e.kind != "" || d.prompt != noPrompt || d.peek.open || d.mode != promptMode || len(d.queue) != 0 {
		t.Fatalf("list keys = %+v", e)
	}
	// / and i type the filter; esc keeps it, back in NORMAL.
	typeKeys(d, "/")
	typeKeys(d, "draft")
	if !d.insert || d.prs.filter != "draft" || len(d.prs.matches()) != 2 {
		t.Fatalf("filter %q", d.prs.filter)
	}
	press(d, "esc")
	typeKeys(d, "i")
	typeKeys(d, "x")
	if d.prs.filter != "draftx" {
		t.Fatalf("i: %q", d.prs.filter)
	}
	press(d, "backspace", "esc")
	// Esc in NORMAL clears the filter, then closes.
	press(d, "esc")
	if !d.prs.open || d.prs.filter != "" {
		t.Fatal("esc did not clear")
	}
	if e := typeKeys(d, "R"); e.kind != "prs" {
		t.Fatalf("R = %+v", e)
	}
	press(d, "esc")
	if d.prs.open {
		t.Fatal("esc did not close")
	}
	// p closes too.
	typeKeys(d, "p")
	typeKeys(d, "p")
	if d.prs.open {
		t.Fatal("p did not close")
	}
}

func TestVimView(t *testing.T) {
	m := &dashboardModel{d: *vimDashboard(), width: 70, height: 40}
	// A block cursor in NORMAL, once.
	if first := m.frame(); !strings.HasSuffix(first, "\x1b[2 q") {
		t.Fatalf("first frame: %q", first)
	}
	if again := m.frame(); again != "" {
		t.Fatalf("again: %q", again)
	}
	_, plain, x := viewLines(t, m)
	if x >= 0 || !slices.Contains(plain, "  NORMAL · i task · o name · / search · ? keys") || !slices.Contains(plain, "❯ i to describe a task · o name · / search") {
		t.Fatalf("normal screen: cursor %d\n%s", x, strings.Join(plain, "\n"))
	}
	// A bar in INSERT, with the drawn cursor.
	typeKeys(&m.d, "i")
	if frame := m.frame(); !strings.Contains(frame, "\x1b[6 q") {
		t.Fatalf("insert frame: %q", frame)
	}
	typeKeys(&m.d, "task")
	if _, plain, x := viewLines(t, m); x != 6 || !slices.Contains(plain, "  INSERT · enter worktree · alt-enter no worktree · esc normal") {
		t.Fatalf("insert screen: cursor %d\n%s", x, strings.Join(plain, "\n"))
	}
	// Back in NORMAL the task stays, dimmed, without a cursor; d… shows.
	press(&m.d, "esc")
	typeKeys(&m.d, "d")
	styled, plain, x := viewLines(t, m)
	if x >= 0 || !slices.Contains(plain, "❯ task") || !slices.Contains(plain, "  NORMAL · d…") || !slices.Contains(styled, "\x1b[1m❯\x1b[m "+dimStyle.render("task")) {
		t.Fatalf("normal task: cursor %d\n%q", x, styled)
	}
	if frame := m.frame(); !strings.Contains(frame, "\x1b[2 q") {
		t.Fatalf("normal frame: %q", frame)
	}
	// The help lists the vim keys.
	m.d.seq = ""
	typeKeys(&m.d, "?")
	if _, plain, _ := viewLines(t, m); !slices.Contains(plain, "  dd        force the removal, once confirmed") {
		t.Fatalf("help:\n%s", strings.Join(plain, "\n"))
	}
	// Off again: the terminal's own cursor.
	m.d.setKeymap("")
	if frame := m.frame(); !strings.HasSuffix(frame, "\x1b[0 q") {
		t.Fatalf("off frame: %q", frame)
	}
	if frame := m.frame(); frame != "" {
		t.Fatalf("again: %q", frame)
	}
	// The default keymap never sets a shape.
	m = &dashboardModel{d: *loadedDashboard(), width: 70, height: 40}
	if frame := m.frame(); strings.Contains(frame, " q") {
		t.Fatalf("default frame: %q", frame)
	}
}
