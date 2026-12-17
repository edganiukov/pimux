package pimux

import (
	"slices"
	"strings"
	"unicode"
)

// The Vim keymap's command line: : in NORMAL opens it in the input, where
// it is edited as in INSERT. Enter runs it, esc cancels it, up and down
// recall earlier commands, and tab completes a command's name, a session's
// for :open, or :group's grouping. With several, the completions show in a
// line above the input, Vim's wildmenu, to pick from. Running it, or failing to, goes back to NORMAL; a
// mistake is a notice in the hint.
//
// Commands run the NORMAL keys' functions (vim.go) and the dashboard's
// actions. A ! after a command skips its confirmation: :stop! stops and
// :rm! removes, but only safely, at once, and :clean! removes the merged
// workspaces. Forcing a removal is never without its prompt. Other
// commands refuse a !.

type cmdLine struct {
	open    bool
	text    string   // without its :
	history []string // run so far, the most recent first
	recall  int      // the history entry shown, or -1 for the draft
	draft   string   // what was typed before recalling
	menu    bool     // the completions are shown, to pick from
	stem    string   // the text before the word completed
	words   []string // the completions, each after stem
	tab     int      // the one picked
	before  string   // the text before tab, for esc
}

// What a command takes after its name.
type argKind int

const (
	noArg argKind = iota
	optionalArg
	neededArg
)

type exCommand struct {
	names []string // its name, then its short forms
	bang  bool     // takes a !
	arg   argKind
	usage string
	about string // what it does, for :help
	run   func(d *dashboard, bang bool, arg string) effect
}

// The commands, in the order tab offers them.
var exCommands = []exCommand{
	{names: []string{"new"}, arg: optionalArg, usage: ":new [name[@[base]]]", run: (*dashboard).exNew,
		about: "create a session: name (no worktree), name@ or name@base (worktree); alone, the name input"},
	{names: []string{"task"}, bang: true, arg: neededArg, usage: ":task[!] <task>", run: (*dashboard).exTask,
		about: "start a session for a task in a worktree; ! without a worktree"},
	{names: []string{"open", "o"}, arg: optionalArg, usage: ":open [name]", run: (*dashboard).exOpen,
		about: "open or resume the selected session, or the one named"},
	{names: []string{"rename", "ren"}, arg: neededArg, usage: ":rename <name>", run: (*dashboard).exRename,
		about: "rename the session: Pi and tmux"},
	{names: []string{"stop"}, bang: true, usage: ":stop[!]", run: (*dashboard).exStop,
		about: "stop Pi, after the prompt; ! skips the prompt"},
	{names: []string{"remove", "rm"}, bang: true, usage: ":remove[!]", run: (*dashboard).exRemove,
		about: "remove the workspace or manual session, after the prompt; ! skips it, only if safe"},
	{names: []string{"clean"}, bang: true, usage: ":clean[!]", run: (*dashboard).exClean,
		about: "remove the merged workspaces, after the prompt; ! skips the prompt"},
	{names: []string{"shell", "sh"}, usage: ":shell", run: session((*dashboard).cmdShell),
		about: "shell in the agent's worktree"},
	{names: []string{"pin"}, usage: ":pin", run: session((*dashboard).cmdPin),
		about: "pin the session, or unpin it"},
	{names: []string{"prs"}, usage: ":prs", run: plain((*dashboard).cmdPulls),
		about: "pull requests; again to close"},
	{names: []string{"project"}, usage: ":project", run: plain((*dashboard).cmdScope),
		about: "this project only, or all projects"},
	{names: []string{"group"}, arg: optionalArg, usage: ":group [status or dir]", run: (*dashboard).exGroup,
		about: "by status or by directory; alone, the other"},
	{names: []string{"refresh"}, usage: ":refresh", run: plain((*dashboard).cmdRefresh),
		about: "refresh"},
	{names: []string{"help", "h"}, usage: ":help", run: plain((*dashboard).exHelp),
		about: "list the commands; ? lists the keys"},
	{names: []string{"quit", "q"}, bang: true, usage: ":q[!]", run: (*dashboard).exQuit,
		about: "go back to the previous session; ! quits the dashboard"},
}

// :help's lines, one for each command: its name with its ! and arguments,
// then its short forms, and what it does.
func commandHelp() [][2]string {
	var lines [][2]string
	for _, c := range exCommands {
		form := ":" + c.names[0]
		if c.bang {
			form += "[!]"
		}
		if _, args, ok := strings.Cut(c.usage, " "); ok {
			form += " " + args
		}
		for _, short := range c.names[1:] {
			form += ", :" + short
		}
		lines = append(lines, [2]string{form, c.about})
	}
	return lines
}

func plain(f func(*dashboard) effect) func(*dashboard, bool, string) effect {
	return func(d *dashboard, _ bool, _ string) effect { return f(d) }
}

// A command on the selected session, which the pull request panel has no
// use for.
func session(f func(*dashboard) effect) func(*dashboard, bool, string) effect {
	return func(d *dashboard, _ bool, _ string) effect {
		if !d.onSession() {
			return effect{}
		}
		return f(d)
	}
}

// Whether a session is selected, outside the pull request panel; else a
// notice says why not.
func (d *dashboard) onSession() bool {
	if d.prs.open {
		d.notice = "not in the pull request panel: p closes it"
		return false
	}
	if _, ok := d.current(); !ok {
		d.notice = "no session selected"
		return false
	}
	return true
}

// A command line's name, its !, and the rest, trimmed: ":task! fix it" is
// task, true, "fix it".
func parseCommand(line string) (name string, bang bool, arg string) {
	line = strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(line), ":"))
	end := strings.IndexFunc(line, func(r rune) bool {
		return !(unicode.IsLetter(r) || unicode.IsDigit(r) || r == '-')
	})
	if end < 0 {
		end = len(line)
	}
	name, rest := line[:end], line[end:]
	rest, bang = strings.CutPrefix(rest, "!")
	return name, bang, strings.TrimSpace(rest)
}

func findCommand(name string) (exCommand, bool) {
	for _, c := range exCommands {
		if slices.Contains(c.names, name) {
			return c, true
		}
	}
	return exCommand{}, false
}

// : in NORMAL.
func (d *dashboard) cmdCommand() effect {
	d.cmd.open, d.cmd.text, d.cmd.recall, d.cmd.menu = true, "", -1, false
	d.help, d.cursor = false, 0
	return effect{}
}

// Closes the command line, back to NORMAL.
func (d *dashboard) closeCommand() {
	d.cmd.open, d.cmd.text, d.cmd.menu = false, "", false
	d.insert = false
	d.cursor = len(d.field())
}

// A key while the command line is open.
func (d *dashboard) commandKey(k key) effect {
	if d.cmd.menu && d.menuKey(k) {
		return effect{}
	}
	switch k.name {
	case "esc":
		d.closeCommand()
	case "backspace":
		if d.cmd.text == "" {
			d.closeCommand()
			break
		}
		d.editField(k)
	case "enter":
		line := d.cmd.text
		d.closeCommand()
		return d.runCommand(line)
	case "up", "down":
		d.recallCommand(k.name == "up")
	case "ctrl+i":
		d.complete(1)
	case "shift+tab":
		d.complete(-1)
	case "shift+enter", "alt+enter":
	default:
		// A command is one line.
		k.text = strings.Map(func(r rune) rune {
			if r == '\n' || r == '\r' || r == '\t' {
				return ' '
			}
			return r
		}, k.text)
		d.editField(k)
	}
	return effect{}
}

// Runs a command line, keeping it in the history.
func (d *dashboard) runCommand(line string) effect {
	line = strings.TrimSpace(line)
	if line == "" {
		return effect{}
	}
	if h := d.cmd.history; len(h) == 0 || h[0] != line {
		d.cmd.history = append([]string{line}, h...)
	}
	name, bang, arg := parseCommand(line)
	c, ok := findCommand(name)
	if !ok {
		word, _, _ := strings.Cut(strings.TrimPrefix(line, ":"), " ")
		d.notice = "not a command: " + word
		return effect{}
	}
	if (bang && !c.bang) || (arg != "" && c.arg == noArg) || (arg == "" && c.arg == neededArg) {
		d.notice = "usage: " + c.usage
		return effect{}
	}
	return c.run(d, bang, arg)
}

// Up shows the previous command, down the next, and past the most recent
// what was typed.
func (d *dashboard) recallCommand(up bool) {
	c := &d.cmd
	switch {
	case up && c.recall+1 < len(c.history):
		if c.recall < 0 {
			c.draft = c.text
		}
		c.recall++
		c.text = c.history[c.recall]
	case !up && c.recall >= 0:
		c.recall--
		c.text = c.draft
		if c.recall >= 0 {
			c.text = c.history[c.recall]
		}
	}
	d.cursor = len(c.text)
}

// Tab, or shift-tab: a single completion fills in; several show, the first
// (shift-tab: the last) picked and filled in.
func (d *dashboard) complete(by int) {
	c := &d.cmd
	stem, words := d.completions(c.text)
	switch len(words) {
	case 0:
		d.notice = "no completions"
		return
	case 1:
		c.text = stem + words[0]
	default:
		c.menu, c.stem, c.words, c.before = true, stem, words, c.text
		c.tab = 0
		if by < 0 {
			c.tab = len(words) - 1
		}
		c.text = stem + words[c.tab]
	}
	d.cursor = len(c.text)
}

// A key while the completions show: tab or → picks the next, shift-tab or
// ← the previous, enter takes the one picked and esc the text before tab,
// both without running it. Other keys take the text as it is and go on as
// usual. Whether the key is done with.
func (d *dashboard) menuKey(k key) bool {
	c := &d.cmd
	switch k.name {
	case "ctrl+i", "right", "shift+tab", "left":
		by := 1
		if k.name == "shift+tab" || k.name == "left" {
			by = len(c.words) - 1
		}
		c.tab = (c.tab + by) % len(c.words)
		c.text = c.stem + c.words[c.tab]
	case "esc":
		c.menu, c.text = false, c.before
	case "enter":
		c.menu = false
	default:
		c.menu = false
		return false
	}
	d.cursor = len(c.text)
	return true
}

// What tab offers for a text: the commands it begins, for :open the
// sessions whose name begins its argument, and for :group its groupings;
// each follows the stem.
func (d *dashboard) completions(text string) (stem string, words []string) {
	if !strings.ContainsAny(text, " !") {
		for _, c := range exCommands {
			if strings.HasPrefix(c.names[0], text) {
				words = append(words, c.names[0])
			}
		}
		return "", words
	}
	head, prefix, _ := strings.Cut(text, " ")
	prefix = strings.TrimLeft(prefix, " ")
	if strings.Contains(prefix, " ") {
		return "", nil
	}
	var all []string
	switch head {
	case "open", "o":
		for _, r := range d.sessionRows() {
			all = append(all, r.Name)
		}
	case "group":
		all = []string{"status", "dir"}
	}
	for _, word := range all {
		if strings.HasPrefix(word, prefix) && !slices.Contains(words, word) {
			words = append(words, word)
		}
	}
	return head + " ", words
}

// The completions' line, for a width: the words two spaces apart, the
// picked one in the selection's colour, scrolled to keep it in view, with < and > where
// words are cut off. It needs at least one word.
func (c *cmdLine) menuLine(width int, plain, picked func(string) string) string {
	w := func(s string) int { return narrow.StringWidth(s) }
	total := 0
	for i, word := range c.words {
		total += w(word) + 2*min(i, 1)
	}
	start, end := 0, len(c.words)
	if total > width {
		// From the picked word, as many to the right, then to the left, as
		// fit beside both markers.
		room := width - 4
		start, end = c.tab, c.tab+1
		used := w(c.words[c.tab])
		for end < len(c.words) && used+2+w(c.words[end]) <= room {
			used += 2 + w(c.words[end])
			end++
		}
		for start > 0 && used+2+w(c.words[start-1]) <= room {
			used += 2 + w(c.words[start-1])
			start--
		}
	}
	var b strings.Builder
	if start > 0 {
		b.WriteString(plain("< "))
	}
	for i := start; i < end; i++ {
		if i > start {
			b.WriteString(plain("  "))
		}
		if i == c.tab {
			b.WriteString(picked(c.words[i]))
		} else {
			b.WriteString(plain(c.words[i]))
		}
	}
	if end < len(c.words) {
		b.WriteString(plain(" >"))
	}
	return b.String()
}

// The sessions :open can open, whatever the search: the rows in scope,
// without the new ones still being created.
func (d *dashboard) sessionRows() []row {
	var rows []row
	for _, r := range d.listed() {
		if !strings.HasPrefix(r.ID, "new:") && r.Name != "" {
			rows = append(rows, r)
		}
	}
	return rows
}

// The session a name stands for: the one of that name, else the only one
// whose name it begins.
func (d *dashboard) sessionNamed(name string) (row, bool) {
	var exact, prefix []row
	for _, r := range d.sessionRows() {
		if r.Name == name {
			exact = append(exact, r)
		} else if strings.HasPrefix(r.Name, name) {
			prefix = append(prefix, r)
		}
	}
	found := exact
	if len(found) == 0 {
		found = prefix
	}
	switch len(found) {
	case 0:
		d.notice = "no session: " + name
		return row{}, false
	case 1:
		return found[0], true
	}
	var names []string
	for _, r := range found {
		names = append(names, r.Name)
	}
	d.notice = "ambiguous: " + strings.Join(names, ", ")
	return row{}, false
}

// :new name is the name input's enter; :new alone opens it.
func (d *dashboard) exNew(_ bool, name string) effect {
	if name != "" {
		return d.newSession(name)
	}
	if d.prs.open {
		d.notice = "not in the pull request panel: p closes it"
		return effect{}
	}
	return d.cmdName()
}

// :task starts a task in a worktree, :task! without one.
func (d *dashboard) exTask(bang bool, task string) effect { return d.newTask(task, bang) }

// :open is enter; :open name opens or resumes that session, and selects it.
func (d *dashboard) exOpen(_ bool, name string) effect {
	if name == "" {
		return d.cmdOpen()
	}
	r, ok := d.sessionNamed(name)
	if !ok {
		return effect{}
	}
	d.selected = r.ID
	d.track()
	return d.actOn(r, "enter", false, false)
}

// :rename name renames the selected session, as the rename prompt's enter.
func (d *dashboard) exRename(_ bool, name string) effect {
	if strings.ContainsFunc(name, unicode.IsSpace) {
		d.notice = "usage: :rename <name>"
		return effect{}
	}
	if !d.onSession() {
		return effect{}
	}
	r, ok := d.renamable()
	if !ok {
		return effect{}
	}
	if name == r.Name {
		d.notice = "already named " + name
		return effect{}
	}
	return d.renameTo(r, name)
}

// :stop is x's prompt; :stop! stops at once.
func (d *dashboard) exStop(bang bool, _ string) effect {
	if !d.onSession() {
		return effect{}
	}
	if !bang {
		return d.cmdStop()
	}
	r, _ := d.current()
	return d.actOn(r, "ctrl+x", false, true)
}

// :remove is d's prompt; :remove! removes at once, only as safely as the
// prompt's y would.
func (d *dashboard) exRemove(bang bool, _ string) effect {
	if !d.onSession() {
		return effect{}
	}
	if !bang {
		return d.cmdRemove()
	}
	r, _ := d.current()
	return d.actOn(r, "ctrl+d", false, true)
}

// :clean is ctrl-l's prompt; :clean! removes them at once, each checking
// again as it runs.
func (d *dashboard) exClean(bang bool, _ string) effect {
	if d.prs.open {
		d.notice = "not in the pull request panel: p closes it"
		return effect{}
	}
	if !bang {
		return d.cmdClean()
	}
	removals := d.finished()
	if len(removals) == 0 {
		d.notice = "no merged workspaces to remove"
	}
	for _, e := range removals {
		d.dispatch(e)
	}
	return effect{}
}

// :group toggles; :group status and :group dir choose.
func (d *dashboard) exGroup(_ bool, by string) effect {
	switch by {
	case "":
	case "status", "dir", "directory":
		if d.byDirectory == (by != "status") {
			return effect{}
		}
	default:
		d.notice = "usage: :group [status or dir]"
		return effect{}
	}
	return d.cmdGroup()
}

// :help lists the commands, where ? lists the keys.
func (d *dashboard) exHelp() effect {
	d.help, d.helpCommands = true, true
	return effect{}
}

// :q leaves the dashboard for the previous session, as esc does; :q! quits
// it, as ctrl-c does.
func (d *dashboard) exQuit(bang bool, _ string) effect {
	if bang {
		return d.cmdQuit()
	}
	return d.cmdLeave()
}

func (d *dashboard) cmdLeave() effect { return effect{kind: "last"} }

// A stop or removal asked for with a ! (:stop!, :rm!), once its facts are
// in: what its prompt's confirmation does, but a removal that safety
// refuses fails, with the reason, rather than asking to force.
func (d *dashboard) confirmed(msg askResult) effect {
	if msg.kind == stopPrompt {
		return d.dispatch(effect{kind: "stop", target: msg.pane.ID, piID: msg.pane.PiID})
	}
	e := effect{kind: "remove", target: msg.target, removal: msg.removal}
	if msg.removal.refused != nil {
		d.fail(e, msg.removal.refused, "")
		return effect{}
	}
	return d.dispatch(e)
}
