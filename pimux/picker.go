package pimux

import (
	"context"
	"fmt"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
	"golang.org/x/term"
)

// A small fzf stand-in for when fzf is not installed: the agent list and the
// dashboard picker run it full-screen in the same popup fzf would get. It
// draws like fzf --reverse: the prompt and filter on top, then the rows with
// their colours, the current one highlighted, and a footer at the bottom.
// Typing filters by case-insensitive substring, as the dashboard's search.

type pickItem struct {
	id, text string // text may hold SGR colours
	plain    string // text without them, lower-cased, for the filter
}

var sgrSequence = regexp.MustCompile("\x1b\\[[0-9;]*m")

func newPickItem(id, text string) pickItem {
	return pickItem{id: id, text: text, plain: strings.ToLower(sgrSequence.ReplaceAllString(text, ""))}
}

type picker struct {
	prompt, footer string
	items          []pickItem
	expect         []string // keys that also pick, as fzf's --expect
	filter         string
	cursor         int // in the matches
	offset         int // the first match shown
	width, height  int
}

// What ended the picker: enter or an expected key, and the current item's
// ID, if any. A cancelled picker has no key.
type pickResult struct{ key, id string }

func (p *picker) matches() []pickItem {
	query := strings.ToLower(p.filter)
	var found []pickItem
	for _, item := range p.items {
		if strings.Contains(item.plain, query) {
			found = append(found, item)
		}
	}
	return found
}

// Replaces the items after a refresh, keeping the current one where it can.
func (p *picker) setItems(items []pickItem) {
	current := ""
	if found := p.matches(); p.cursor < len(found) {
		current = found[p.cursor].id
	}
	p.items = items
	found := p.matches()
	if at := slices.IndexFunc(found, func(item pickItem) bool { return item.id == current }); at >= 0 {
		p.cursor = at
	}
	p.cursor = max(min(p.cursor, len(found)-1), 0)
}

// Applies a key, and says whether picking is over.
func (p *picker) update(k key) (pickResult, bool) {
	found := p.matches()
	id := ""
	if p.cursor < len(found) {
		id = found[p.cursor].id
	}
	switch {
	case k.name == "esc" || k.name == "ctrl+c":
		return pickResult{}, true
	case k.name == "enter":
		// As in fzf, nothing matching is nothing to pick.
		return pickResult{"enter", id}, id != ""
	case slices.Contains(p.expect, strings.Replace(k.name, "+", "-", 1)):
		return pickResult{strings.Replace(k.name, "+", "-", 1), id}, true
	case k.name == "up" || k.name == "ctrl+k":
		p.cursor = max(p.cursor-1, 0)
	case k.name == "down" || k.name == "ctrl+j":
		p.cursor = max(min(p.cursor+1, len(found)-1), 0)
	case k.name == "backspace" || k.name == "ctrl+h":
		if r := []rune(p.filter); len(r) > 0 {
			p.setFilter(string(r[:len(r)-1]))
		}
	case k.name == "ctrl+u":
		p.setFilter("")
	case k.text != "":
		// A paste is one line of filter.
		p.setFilter(p.filter + strings.Join(strings.Fields(k.text), " "))
	}
	return pickResult{}, false
}

func (p *picker) setFilter(filter string) {
	p.filter, p.cursor, p.offset = filter, 0, 0
}

// The current row's background, a subtle band, the one fill in the UI, and
// its pointer, the dashboard's marker in the accent. fzf gets the same
// look from fzfLook.
const pickBackground = "48;5;" + bandGrey

var pickPointer = selectStyle + ";" + pickBackground

// A footer's hints, as every list separates them.
func hints(hint ...string) string { return strings.Join(hint, " · ") }

// A footer on as many lines as its hints need to fit a width, so that none
// is cut off in a narrow popup.
func footerLines(footer string, width int) []string {
	var lines []string
	for _, hint := range strings.Split(footer, " · ") {
		if n := len(lines) - 1; n >= 0 && textWidth(lines[n])+3+textWidth(hint) <= width {
			lines[n] += " · " + hint
		} else {
			lines = append(lines, hint)
		}
	}
	return lines
}

// The options that make fzf look like the built-in picker and the
// dashboard: the palette's greys, the accent for the pointer and the
// matches, a bold prompt, and nothing of fzf's own theme.
func fzfLook() []string {
	return []string{"--pointer=❯", "--gutter= ", "--color=dark,fg:-1,bg:-1,fg+:-1:regular,bg+:" + bandGrey + ",gutter:-1," +
		"hl:" + blue + ",hl+:" + blue + ",query:-1:regular,disabled:-1:regular,ghost:" + dimGrey + "," +
		"prompt:-1:bold,pointer:" + blue + ",marker:" + blue + ",info:" + dimGrey + ",spinner:" + dimGrey + "," +
		"separator:" + ruleGrey + ",scrollbar:" + ruleGrey + ",border:" + ruleGrey + ",header:-1:regular," +
		"footer:" + dimGrey + ":regular,footer-border:" + ruleGrey}
}

// The screen's lines, exactly its height, none wider than it.
func (p *picker) view() []string {
	if p.width <= 0 || p.height <= 0 {
		return nil
	}
	found := p.matches()
	count := dimStyle.render(fmt.Sprintf("%d/%d", len(found), len(p.items)))
	room := p.width - textWidth(p.prompt) - 1
	prompt := boldStyle.render(p.prompt) + lastPart(p.filter, max(room-textWidth(count)-1, 1)) + cursorStyle.render(" ")
	if gap := p.width - textWidth(prompt) - textWidth(count); gap > 0 {
		prompt += strings.Repeat(" ", gap) + count
	}
	lines := []string{prompt}
	// fzf's separator and footer, each under a rule, only where they
	// leave room for rows.
	var bottom []string
	if p.height >= 5 {
		lines = append(lines, ruleStyle.render(strings.Repeat("─", p.width)))
	}
	if p.footer != "" && p.height >= 4 {
		bottom = footerView(p.footer, p.width, p.height-3)
	}
	top := len(lines)
	rows := max(p.height-top-len(bottom), 0)
	p.offset = min(p.offset, p.cursor)
	p.offset = max(p.offset, p.cursor-rows+1, 0)
	for i := p.offset; i < len(found) && len(lines) < top+rows; i++ {
		text := found[i].text
		if i != p.cursor {
			lines = append(lines, "  "+text)
			continue
		}
		// Resets inside the row's colours keep its background.
		text = strings.NewReplacer("\x1b[0m", "\x1b[0;"+pickBackground+"m", "\x1b[m", "\x1b[0;"+pickBackground+"m").Replace(text)
		line := pickPointer.render("❯") + "\x1b[" + pickBackground + "m " + clip(text, p.width-2)
		lines = append(lines, pad(line, p.width)+"\x1b[m")
	}
	for len(lines) < top+rows {
		lines = append(lines, "")
	}
	lines = append(lines, bottom...)
	lines = lines[:min(len(lines), p.height)]
	for i := range lines {
		lines[i] = clip(lines[i], p.width)
	}
	return lines
}

// A footer under its rule, dim, on at most a number of lines.
func footerView(footer string, width, most int) []string {
	lines := []string{ruleStyle.render(strings.Repeat("─", width))}
	for _, line := range footerLines(footer, max(width-3, 1)) {
		if len(lines) > most {
			break
		}
		lines = append(lines, "  "+dimStyle.render(line))
	}
	return lines
}

// Runs the picker on the terminal until it picks or is cancelled. A refresh,
// if any, replaces the items every second, in the background.
func runPicker(ctx context.Context, p *picker, refresh func() ([]pickItem, error)) (pickResult, error) {
	var t terminal
	if err := t.take(); err != nil {
		return pickResult{}, err
	}
	defer t.release()
	resized := make(chan os.Signal, 1)
	signal.Notify(resized, syscall.SIGWINCH)
	defer signal.Stop(resized)
	var shown []string
	size := func() {
		p.width, p.height, _ = term.GetSize(1)
		shown = nil
		os.Stdout.WriteString("\x1b[2J")
	}
	size()
	var tick <-chan time.Time
	if refresh != nil {
		ticker := time.NewTicker(time.Second)
		defer ticker.Stop()
		tick = ticker.C
	}
	type refreshResult struct {
		items []pickItem
		err   error
	}
	refreshed := make(chan refreshResult, 1)
	loading := false
	for {
		os.Stdout.WriteString(redraw(p.view(), &shown))
		select {
		case <-ctx.Done():
			return pickResult{}, ctx.Err()
		case <-resized:
			size()
		case event, ok := <-t.input:
			if !ok {
				return pickResult{}, nil // the terminal is gone
			}
			if k, isKey := event.(key); isKey {
				if result, done := p.update(k); done {
					return result, nil
				}
			}
		case <-tick:
			if !loading {
				loading = true
				go func() {
					items, err := refresh()
					refreshed <- refreshResult{items, err}
				}()
			}
		case result := <-refreshed:
			loading = false
			// A failed refresh keeps what the picker shows.
			if result.err == nil {
				p.setItems(result.items)
			}
		}
	}
}

// Shows a message until Enter, Esc or Ctrl-C, as pause does with fzf.
func waitForKey(footer string) error {
	fmt.Fprint(os.Stdout, "\r\n"+dimStyle.render(footer))
	raw, err := term.MakeRaw(0)
	if err != nil {
		return err
	}
	defer term.Restore(0, raw)
	buf := make([]byte, 64)
	for {
		n, err := unix.Read(0, buf)
		if err == unix.EINTR {
			continue
		}
		if n <= 0 || err != nil {
			return nil
		}
		events, _ := parseInput(buf[:n], true)
		for _, event := range events {
			if k, ok := event.(key); ok && (k.name == "enter" || k.name == "esc" || k.name == "ctrl+c" || k.name == "q") {
				return nil
			}
		}
	}
}

// A one-line text prompt, the built-in stand-in for fzf's: a question above,
// the text started with a value, and a footer. Enter answers, Esc or Ctrl-C
// cancels; the text is edited as the dashboard's input is.
type linePrompt struct {
	header, prompt, footer string
	text                   string
	cursor                 int // a byte offset in text
	width, height          int
}

// Applies a key, and says whether the prompt is over and, if so, answered.
func (p *linePrompt) update(k key) (done, answered bool) {
	switch k.name {
	case "esc", "ctrl+c":
		return true, false
	case "enter":
		return true, true
	}
	p.cursor = min(max(p.cursor, 0), len(p.text))
	if k.text != "" {
		// A pasted name is one line.
		k = key{name: k.name, text: strings.Join(strings.Fields(k.text), " ")}
	}
	p.text, p.cursor = edit(p.text, p.cursor, k)
	return false, false
}

// The screen's lines, exactly its height, none wider than it.
func (p *linePrompt) view() []string {
	if p.width <= 0 || p.height <= 0 {
		return nil
	}
	var lines []string
	for _, line := range strings.Split(wrap(p.header, max(p.width-2, 1)), "\n") {
		lines = append(lines, "  "+line)
	}
	at := min(max(p.cursor, 0), len(p.text))
	under, rest := " ", ""
	if at < len(p.text) {
		r := []rune(p.text[at:])
		under, rest = string(r[0]), string(r[1:])
	}
	lines = append(lines, boldStyle.render(p.prompt)+p.text[:at]+cursorStyle.render(under)+rest)
	// The input line stays on screen however small it is.
	if len(lines) > p.height {
		lines = lines[len(lines)-p.height:]
	}
	var bottom []string
	if p.footer != "" && p.height >= len(lines)+2 {
		bottom = footerView(p.footer, p.width, p.height-len(lines)-1)
	}
	for len(lines)+len(bottom) < p.height {
		lines = append(lines, "")
	}
	lines = append(lines, bottom...)
	for i := range lines {
		lines[i] = clip(lines[i], p.width)
	}
	return lines
}

// Runs a line prompt on the terminal, and returns its text and whether it
// was answered rather than cancelled.
func runLinePrompt(ctx context.Context, p *linePrompt) (string, bool, error) {
	var t terminal
	if err := t.take(); err != nil {
		return "", false, err
	}
	defer t.release()
	resized := make(chan os.Signal, 1)
	signal.Notify(resized, syscall.SIGWINCH)
	defer signal.Stop(resized)
	var shown []string
	size := func() {
		p.width, p.height, _ = term.GetSize(1)
		shown = nil
		os.Stdout.WriteString("\x1b[2J")
	}
	size()
	for {
		os.Stdout.WriteString(redraw(p.view(), &shown))
		select {
		case <-ctx.Done():
			return "", false, ctx.Err()
		case <-resized:
			size()
		case event, ok := <-t.input:
			if !ok {
				return "", false, nil // the terminal is gone
			}
			if k, isKey := event.(key); isKey {
				if done, answered := p.update(k); done {
					return p.text, answered, nil
				}
			}
		}
	}
}
