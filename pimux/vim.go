package pimux

import "time"

// The dashboard's Vim keymap, opted into with `set -g @pimux-keys vim`. It
// is modal: in NORMAL, the default, printable keys run commands and never
// reach the input; INSERT is the default keymap's input. Ctrl keys, arrows,
// enter and esc work in both. Prompts take text as in the default keymap.
//
// Each NORMAL key names a command, and each command is a function, which
// the command line (: in NORMAL, cmdline.go) runs too.

const keymapOption = "@pimux-keys"

// How long d waits for a second d (dd) before it is a single d.
const seqTimeout = 500 * time.Millisecond

// The event loop's tick for a d waiting for a second: the time it fired.
type keyTimeout time.Time

// The commands NORMAL keys run, by name.
var commands = map[string]func(*dashboard) effect{
	"down":         (*dashboard).cmdDown,
	"up":           (*dashboard).cmdUp,
	"top":          (*dashboard).cmdTop,
	"bottom":       (*dashboard).cmdBottom,
	"open":         (*dashboard).cmdOpen,
	"peek":         (*dashboard).cmdPeek,
	"close":        (*dashboard).cmdClose,
	"insert":       (*dashboard).cmdInsert,
	"name":         (*dashboard).cmdName,
	"search":       (*dashboard).cmdSearch,
	"remove":       (*dashboard).cmdRemove,
	"force-remove": (*dashboard).cmdForceRemove,
	"stop":         (*dashboard).cmdStop,
	"rename":       (*dashboard).cmdRename,
	"shell":        (*dashboard).cmdShell,
	"pin":          (*dashboard).cmdPin,
	"pulls":        (*dashboard).cmdPulls,
	"scope":        (*dashboard).cmdScope,
	"group":        (*dashboard).cmdGroup,
	"fold":         (*dashboard).cmdFold,
	"refresh":      (*dashboard).cmdRefresh,
	"help":         (*dashboard).cmdHelp,
	"command":      (*dashboard).cmdCommand,
	"clean":        (*dashboard).cmdClean,
	"leave":        (*dashboard).cmdLeave,
	"quit":         (*dashboard).cmdQuit,
}

// NORMAL's keys and key sequences, and the commands they run.
var normalKeys = map[string]string{
	"j": "down", "k": "up", "gg": "top", "G": "bottom",
	"l": "peek", "h": "close",
	"i": "insert", "a": "insert", "o": "name", "/": "search",
	"d": "remove", "dd": "force-remove", "x": "stop", "r": "rename", "s": "shell", "m": "pin",
	"p": "pulls", "P": "scope", "gs": "group", "za": "fold", "R": "refresh", "?": "help",
	":": "command",
}

// The keys that begin a sequence: d waits for a second d, g and z for
// their next key.
var sequenceKeys = map[string]bool{"d": true, "g": true, "z": true}

// The commands that apply while the pull request panel is open.
var panelCommands = map[string]bool{
	"down": true, "up": true, "top": true, "bottom": true, "open": true, "insert": true,
	"search": true, "pulls": true, "scope": true, "group": true, "refresh": true,
	"command": true,
}

var vimKeys = [][2]string{
	{"j/k  gg/G", "select; the top, the bottom"},
	{"enter", "open or resume the session; fold a heading"},
	{"i/a", "type a task (INSERT): enter worktree, alt-enter no worktree; esc keeps it"},
	{"o", "type a session name: name (no worktree), name@ or name@base (worktree)"},
	{"/", "search the list: enter opens the match, esc ends the search"},
	{"l/h", "peek at the selected agent (i replies), close the peek"},
	{"x", "stop Pi"},
	{"d", "remove the workspace or manual session"},
	{"dd", "force the removal, once confirmed"},
	{"r", "rename the session: Pi and tmux"},
	{"s", "shell in the agent's worktree"},
	{"m", "pin the session, or unpin it"},
	{"p", "pull requests; again to close"},
	{"P", "this project only, or all projects"},
	{"gs", "by status or by directory"},
	{"za", "fold or unfold the group or directory"},
	{"R", "refresh"},
	{":", "command line: enter runs, tab lists completions (←/→ pick), up/down recall"},
	{":new", "[name, name@ or name@base], or the name input; :task[!] <task> (! no worktree)"},
	{":o :ren", ":o [name] opens the selected session or the one named; :ren <name> renames it"},
	{":stop :rm", "after the prompt; ! skips it (:rm! only if safe); :clean[!] the merged"},
	{":sh :pin", "and :prs :project :refresh :h, as s m p P R ?; :group [status or dir]"},
	{":q :q!", "go back to the previous session; quit the dashboard"},
	{"esc", "back to NORMAL; then close the peek, end the search, or go back"},
	{"ctrl-u", "clear the input, in INSERT"},
	{"ctrl keys", "the default keymap's still work, as ctrl-l to clean up"},
	{"ctrl-c", "quit the dashboard"},
}

// The help's shortcuts, for the keymap in use.
func (d *dashboard) shortcuts() [][2]string {
	if d.vim {
		return vimKeys
	}
	return dashboardKeys
}

// Turns the Vim keymap on or off, as @pimux-keys says, in NORMAL.
func (d *dashboard) setKeymap(value string) {
	if on := value == "vim"; on != d.vim {
		d.vim, d.insert, d.seq = on, false, ""
		d.cmd.open, d.cmd.text = false, ""
	}
}

// Whether the Vim keymap is in NORMAL with no prompt open.
func (d *dashboard) normal() bool {
	return d.vim && !d.insert && !d.cmd.open && d.prompt == noPrompt
}

func (d *dashboard) vimKey(k key) effect {
	if d.cmd.open {
		return d.commandKey(k)
	}
	if d.insert {
		return d.insertKey(k)
	}
	return d.normalKey(k)
}

// INSERT: the default keymap's input, but esc goes back to NORMAL, keeping
// the text, and starting an action does too.
func (d *dashboard) insertKey(k key) effect {
	search := d.mode == searchMode && !d.prs.open
	if k.name == "esc" || (search && d.filter == "" && k.name == "backspace") {
		d.insert = false
		if search {
			d.endSearch()
		}
		return effect{}
	}
	var e effect
	if d.prs.open {
		e = d.prKey(k)
	} else {
		e = d.listKey(k)
	}
	switch e.kind {
	case "new", "jump", "resume", "shell", "send", "browse", "ask-stop", "ask-remove":
		d.insert = false
	}
	return e
}

// NORMAL: printable keys run commands, or begin a sequence; other
// printable keys and pastes do nothing. Other keys are the default
// keymap's, but for those that edit the input.
func (d *dashboard) normalKey(k key) effect {
	typed := k.text != "" && k.name != ""
	if seq := d.seq; seq != "" {
		d.seq = ""
		if name, ok := normalKeys[seq+k.text]; ok && typed {
			return d.run(name)
		}
		// Esc cancels, as in Vim. Any other key means a single d; after g or
		// z, nothing.
		if seq == "d" && k.name != "esc" {
			return d.run("remove")
		}
		return effect{}
	}
	if typed {
		if sequenceKeys[k.text] {
			d.seq = k.text
			if k.text == "d" {
				d.seqDue = time.Now().Add(seqTimeout)
			}
			return effect{}
		}
		if name, ok := normalKeys[k.text]; ok {
			return d.run(name)
		}
		return effect{}
	}
	switch k.name {
	case "", "left", "backspace", "delete", "home", "end", "ctrl+a", "ctrl+u", "ctrl+w",
		"ctrl+left", "ctrl+right", "shift+enter", "alt+enter":
		return effect{}
	case "esc":
		return d.normalEsc()
	case "enter":
		return d.run("open")
	case "right":
		return d.run("peek")
	case "ctrl+n":
		return d.run("name")
	}
	if d.prs.open {
		return d.prKey(k)
	}
	return d.listKey(k)
}

// A d's wait for a second d is over: it is a single d.
func (d *dashboard) keyTimeout(now time.Time) effect {
	if d.seq != "d" || now.Before(d.seqDue) || d.prompt != noPrompt {
		return effect{}
	}
	d.seq = ""
	return d.run("remove")
}

// Runs a command by name, unless the pull request panel has no use for it.
func (d *dashboard) run(name string) effect {
	command, ok := commands[name]
	if !ok || (d.prs.open && !panelCommands[name]) {
		return effect{}
	}
	return command(d)
}

// Esc in NORMAL: in the pull request panel as in the default keymap; else
// it closes the peek or the help, ends a search or a name, or goes back to
// the previous session, keeping any task typed.
func (d *dashboard) normalEsc() effect {
	switch {
	case d.prs.open:
		return d.prKey(key{name: "esc"})
	case d.peek.open:
		d.peek.open = false
	case d.help:
		d.help = false
	case d.mode == searchMode:
		d.endSearch()
	case d.mode == nameMode:
		d.setMode(promptMode)
	default:
		return d.cmdLeave()
	}
	return effect{}
}

// Ends a search, keeping the task typed.
func (d *dashboard) endSearch() {
	d.mode, d.filter = promptMode, ""
	d.track()
	d.cursor = len(d.input)
}

func (d *dashboard) cmdDown() effect {
	if d.prs.open {
		d.prs.index++
		d.prs.clamp()
	} else {
		d.move(1)
	}
	return effect{}
}

func (d *dashboard) cmdUp() effect {
	if d.prs.open {
		d.prs.index--
		d.prs.clamp()
	} else {
		d.move(-1)
	}
	return effect{}
}

func (d *dashboard) cmdTop() effect {
	if d.prs.open {
		d.prs.index = 0
	} else if ids := d.entries(); len(ids) > 0 {
		d.index, d.selected = 0, ids[0]
	}
	return effect{}
}

func (d *dashboard) cmdBottom() effect {
	if d.prs.open {
		d.prs.index = len(d.prs.matches()) - 1
		d.prs.clamp()
	} else if ids := d.entries(); len(ids) > 0 {
		d.index, d.selected = len(ids)-1, ids[len(ids)-1]
	}
	return effect{}
}

// Opens or resumes the selected session, folds a heading, or in the pull
// request panel opens the pull request in the browser.
func (d *dashboard) cmdOpen() effect {
	switch {
	case d.prs.open:
		return d.prKey(key{name: "enter"})
	case isHeading(d.selected):
		d.toggleFold()
		return effect{}
	}
	return d.rowAction("enter", false)
}

func (d *dashboard) cmdPeek() effect {
	d.openPeek()
	return effect{}
}

func (d *dashboard) cmdClose() effect {
	d.peek.open = false
	return effect{}
}

// INSERT, at the end of the task, a reply in the peek, or the pull request
// panel's filter. A search ends.
func (d *dashboard) cmdInsert() effect {
	if !d.prs.open && d.mode == searchMode {
		d.endSearch()
	}
	d.insert, d.help = true, false
	d.cursor = len(d.field())
	return effect{}
}

// INSERT, for a new session's name.
func (d *dashboard) cmdName() effect {
	d.setMode(nameMode)
	d.insert, d.help, d.cursor = true, false, 0
	return effect{}
}

// INSERT, for a search, or the pull request panel's filter.
func (d *dashboard) cmdSearch() effect {
	if !d.prs.open {
		if d.mode == nameMode {
			d.setMode(promptMode)
		}
		d.mode = searchMode
	}
	d.insert, d.help = true, false
	d.cursor = len(d.field())
	return effect{}
}

func (d *dashboard) cmdRemove() effect      { return d.rowAction("ctrl+d", false) }
func (d *dashboard) cmdForceRemove() effect { return d.rowAction("ctrl+d", true) }
func (d *dashboard) cmdStop() effect        { return d.rowAction("ctrl+x", false) }
func (d *dashboard) cmdShell() effect       { return d.rowAction("ctrl+o", false) }
func (d *dashboard) cmdPin() effect         { return d.togglePin() }
func (d *dashboard) cmdScope() effect       { return d.toggleScope() }

func (d *dashboard) cmdRename() effect {
	d.startRename()
	return effect{}
}

func (d *dashboard) cmdPulls() effect {
	if d.prs.open {
		d.closePulls()
		return effect{}
	}
	return d.openPulls()
}

func (d *dashboard) cmdGroup() effect {
	d.toggleGrouping()
	return effect{}
}

// Folds or unfolds the selected heading, or the group or directory of the
// selected row.
func (d *dashboard) cmdFold() effect {
	if !isHeading(d.selected) {
		for _, s := range d.sections() {
			for _, r := range s.rows {
				if r.ID == d.selected {
					d.selected = s.id
				}
			}
		}
	}
	if isHeading(d.selected) {
		d.toggleFold()
	}
	return effect{}
}

func (d *dashboard) cmdRefresh() effect {
	if d.prs.open {
		return d.fetchPulls()
	}
	return d.refreshNow()
}

func (d *dashboard) cmdHelp() effect {
	d.help = !d.help
	return effect{}
}

// The hint while no prompt is open: the mode first, and in NORMAL a key
// sequence begun.
func (d *dashboard) vimHint() string {
	switch {
	case d.cmd.open && d.cmd.menu:
		return "COMMAND · ←/→ select · enter accept · esc back"
	case d.cmd.open && d.notice != "":
		return "COMMAND · " + d.notice
	case d.cmd.open:
		return "COMMAND · enter run · tab complete · up/down history · esc cancel"
	}
	if d.insert {
		switch {
		case d.notice != "":
			return "INSERT · " + d.notice
		case d.prs.open:
			return "INSERT · type to filter · enter open in browser · esc normal"
		case d.mode == searchMode:
			return "INSERT · type to search · enter open · esc end search"
		case d.peek.open && d.peek.pane != "" && d.mode == promptMode:
			return "INSERT · enter send · esc normal"
		}
		if hint := d.listHint(); hint != "? for shortcuts" {
			return "INSERT · " + hint + " · esc normal"
		}
		return "INSERT · esc normal"
	}
	switch {
	case d.seq != "":
		return "NORMAL · " + d.seq + "…"
	case d.notice != "":
		return "NORMAL · " + d.notice
	case d.pending != nil:
		return "NORMAL · checking… · esc cancel"
	case d.prs.open:
		return "NORMAL · enter open in browser · / filter · p close · R reload"
	case d.peek.open:
		return "NORMAL · i reply · j/k move · h close"
	case d.mode == searchMode:
		return "NORMAL · / search · esc end search"
	}
	return "NORMAL · i task · o name · / search · ? keys"
}

// The input line's ghost text in NORMAL, with nothing typed.
func (d *dashboard) normalGhost() string {
	switch {
	case d.peek.open && d.peek.pane != "":
		return "i to reply to " + d.peek.name
	case d.peek.open:
		return d.peek.note + " · h close"
	}
	return "i to describe a task · o name · / search"
}
