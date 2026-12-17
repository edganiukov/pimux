package pimux

import (
	"reflect"
	"strings"
	"testing"
)

func testPicker() *picker {
	return &picker{prompt: "pimux > ", footer: "enter pick · esc close", width: 40, height: 8,
		expect: []string{"ctrl-o"}, items: []pickItem{
			newPickItem("%1", "\x1b[1;38;5;167m◆\x1b[0m Fix-Auth  blocked"),
			newPickItem("%2", "\x1b[38;5;214m◌\x1b[0m docs      working"),
			newPickItem("pi:3", "\x1b[38;5;245m○\x1b[0m old-auth  stopped"),
		}}
}

func typeInto(p *picker, text string) {
	for _, r := range text {
		p.update(key{string(r), string(r)})
	}
}

func TestPickerFilters(t *testing.T) {
	p := testPicker()
	// Case-insensitive substring, never matching inside colour codes.
	typeInto(p, "AUTH")
	if got := p.matches(); len(got) != 2 || got[0].id != "%1" || got[1].id != "pi:3" {
		t.Fatalf("matches = %+v", got)
	}
	p.update(key{name: "down"})
	if r, done := p.update(key{name: "enter"}); !done || r != (pickResult{"enter", "pi:3"}) {
		t.Fatalf("enter = %+v, %v", r, done)
	}
	// Editing the filter starts again from the top.
	p.update(key{name: "backspace"})
	if p.filter != "AUT" || p.cursor != 0 {
		t.Fatalf("filter %q, cursor %d", p.filter, p.cursor)
	}
	typeInto(p, "38;5")
	if len(p.matches()) != 0 {
		t.Fatal("matched an escape sequence")
	}
	// Nothing matching is nothing to pick.
	if _, done := p.update(key{name: "enter"}); done {
		t.Fatal("picked from no matches")
	}
	p.update(key{name: "ctrl+u"})
	if p.filter != "" || len(p.matches()) != 3 {
		t.Fatalf("ctrl-u left %q", p.filter)
	}
}

func TestPickerMovesAndPicks(t *testing.T) {
	p := testPicker()
	for _, k := range []string{"up", "down", "ctrl+j", "ctrl+j", "ctrl+j", "ctrl+k"} {
		p.update(key{name: k})
	}
	if p.cursor != 1 {
		t.Fatalf("cursor = %d", p.cursor)
	}
	if r, done := p.update(key{name: "ctrl+o"}); !done || r != (pickResult{"ctrl-o", "%2"}) {
		t.Fatalf("ctrl-o = %+v, %v", r, done)
	}
	// Keys not expected do nothing.
	if _, done := p.update(key{name: "ctrl+x"}); done {
		t.Fatal("ctrl-x picked")
	}
	for _, k := range []string{"esc", "ctrl+c"} {
		if r, done := p.update(key{name: k}); !done || r.key != "" {
			t.Fatalf("%s = %+v, %v", k, r, done)
		}
	}
}

func TestPickerKeepsSelectionOnRefresh(t *testing.T) {
	p := testPicker()
	p.update(key{name: "down"})
	items := testPicker().items
	p.setItems([]pickItem{newPickItem("new", "new row"), items[0], items[1]})
	if p.cursor != 2 {
		t.Fatalf("cursor = %d", p.cursor)
	}
	p.setItems(items[:1])
	if p.cursor != 0 {
		t.Fatalf("cursor after shrinking = %d", p.cursor)
	}
	p.setItems(nil)
	if r, done := p.update(key{name: "enter"}); done {
		t.Fatalf("picked %+v from nothing", r)
	}
}

func TestPickerView(t *testing.T) {
	p := testPicker()
	p.update(key{name: "down"})
	lines := p.view()
	if len(lines) != p.height {
		t.Fatalf("%d lines", len(lines))
	}
	plain := make([]string, len(lines))
	for i, line := range lines {
		plain[i] = sgrSequence.ReplaceAllString(line, "")
		if w := textWidth(line); w > p.width {
			t.Fatalf("line %d is %d wide: %q", i, w, line)
		}
	}
	if !strings.HasPrefix(plain[0], "pimux > ") || !strings.HasSuffix(plain[0], "3/3") {
		t.Fatalf("prompt = %q", plain[0])
	}
	if plain[1] != strings.Repeat("─", 40) || plain[2] != "  ◆ Fix-Auth  blocked" ||
		!strings.HasPrefix(plain[3], "❯ ◌ docs") || plain[4] != "  ○ old-auth  stopped" {
		t.Fatalf("rows = %q", plain[1:5])
	}
	// The current row keeps its background through the colours' resets.
	if !strings.Contains(lines[3], "\x1b[0;"+pickBackground+"m docs") || textWidth(lines[3]) != p.width {
		t.Fatalf("current row = %q", lines[3])
	}
	if plain[6] != strings.Repeat("─", 40) || plain[7] != "  enter pick · esc close" {
		t.Fatalf("footer = %q", plain[6:])
	}
	// The pointer is the dashboard's marker in the accent, on the band.
	if !strings.HasPrefix(lines[3], (selectStyle + ";" + pickBackground).render("❯")) {
		t.Fatalf("pointer = %q", lines[3])
	}
	// A footer too long for the width takes more lines, whole hints on each.
	p.footer, p.height = hints("enter jump/resume", "ctrl-n new", "ctrl-o shell", "ctrl-r rename", "esc close"), 10
	lines = p.view()
	for i, want := range []string{strings.Repeat("─", 40), "  enter jump/resume · ctrl-n new", "  ctrl-o shell · ctrl-r rename", "  esc close"} {
		if got := sgrSequence.ReplaceAllString(lines[6+i], ""); len(lines) != 10 || got != want {
			t.Fatalf("wrapped footer line %d = %q", i, got)
		}
	}
}

func TestFooterLines(t *testing.T) {
	footer := hints("enter open", "ctrl-n new", "esc close")
	for width, want := range map[int][]string{
		80: {"enter open · ctrl-n new · esc close"},
		23: {"enter open · ctrl-n new", "esc close"},
		5:  {"enter open", "ctrl-n new", "esc close"},
	} {
		if got := footerLines(footer, width); !reflect.DeepEqual(got, want) {
			t.Errorf("width %d: %q", width, got)
		}
	}
}

// fzf is themed from the palette, with the dashboard's marker.
func TestFzfLook(t *testing.T) {
	look := strings.Join(fzfLook(), " ")
	for _, want := range []string{"--pointer=❯", "pointer:" + blue, "bg+:" + bandGrey, "footer:" + dimGrey, "separator:" + ruleGrey} {
		if !strings.Contains(look, want) {
			t.Errorf("fzf look lacks %q: %s", want, look)
		}
	}
}

func TestPickerSmallScreens(t *testing.T) {
	for _, size := range [][2]int{{0, 0}, {1, 1}, {3, 2}, {5, 3}, {12, 4}, {80, 1}} {
		p := testPicker()
		p.width, p.height = size[0], size[1]
		typeInto(p, strings.Repeat("x", 30))
		p.update(key{name: "ctrl+u"})
		for range 5 {
			p.update(key{name: "down"})
		}
		lines := p.view()
		if size[0] == 0 && lines != nil || size[0] > 0 && len(lines) != size[1] {
			t.Fatalf("%v: %q", size, lines)
		}
		for _, line := range lines {
			if textWidth(line) > p.width {
				t.Fatalf("%v: %q is too wide", size, line)
			}
		}
	}
	// With room for one row, the current row scrolls into view.
	p := testPicker()
	p.width, p.height = 30, 2
	p.update(key{name: "down"})
	p.update(key{name: "down"})
	if lines := p.view(); !strings.Contains(lines[1], "old-auth") {
		t.Fatalf("scrolled = %q", lines)
	}
	// A long filter keeps its end in view.
	p.width = 20
	typeInto(p, "abcdefghijklmnopqrstuvwxyz")
	if line := sgrSequence.ReplaceAllString(p.view()[0], ""); !strings.Contains(line, "xyz") {
		t.Fatalf("prompt = %q", line)
	}
}
