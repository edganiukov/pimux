package pimux

import (
	"errors"
	"fmt"
	"os/exec"
	"reflect"
	"strings"
	"testing"
)

const ghPulls = `[
 {"number": 118, "title": "Draft docs", "isDraft": true, "reviewDecision": "REVIEW_REQUIRED",
  "statusCheckRollup": [{"status": "IN_PROGRESS"}], "url": "u118"},
 {"number": 123, "title": "Fix auth  token\nrefresh", "isDraft": false, "reviewDecision": "APPROVED",
  "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}], "url": "u123"},
 {"number": 9, "title": "Bump deps", "isDraft": false, "reviewDecision": "",
  "statusCheckRollup": [], "url": "u9"},
 {"number": 120, "title": "Rework list", "isDraft": false, "reviewDecision": "CHANGES_REQUESTED",
  "statusCheckRollup": [{"state": "FAILURE"}], "url": "u120"},
 {"number": 121, "title": "Old draft", "isDraft": true, "reviewDecision": "",
  "statusCheckRollup": [{"state": "PENDING"}], "url": "u121"},
 {"number": 119, "title": "Review me", "isDraft": false, "reviewDecision": "REVIEW_REQUIRED",
  "statusCheckRollup": [{"state": "SUCCESS"}], "url": "u119"}
]`

func testPulls(t *testing.T) []openPull {
	t.Helper()
	list, err := parseOpenPulls(ghPulls)
	if err != nil {
		t.Fatal(err)
	}
	return list
}

func TestParseOpenPulls(t *testing.T) {
	// Newest first; the status says the checks, then draft or the review.
	var got []string
	for _, p := range testPulls(t) {
		got = append(got, fmt.Sprintf("#%d %s|%s|%s", p.number, p.title, notesText(p.status()), p.url))
	}
	green, red, yellow, dim := "\x1b[38;5;142m", "\x1b[38;5;167m", "\x1b[38;5;214m", "\x1b[38;5;245m"
	want := []string{
		"#123 Fix auth token refresh|" + green + "✓\x1b[m" + green + " approved\x1b[m|u123",
		"#121 Old draft|" + yellow + "…\x1b[m" + dim + " draft\x1b[m|u121",
		"#120 Rework list|" + red + "✗\x1b[m" + red + " changes requested\x1b[m|u120",
		"#119 Review me|" + green + "✓\x1b[m" + dim + " review required\x1b[m|u119",
		"#118 Draft docs|" + yellow + "…\x1b[m" + dim + " draft\x1b[m|u118",
		"#9 Bump deps||u9",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got\n%q\nwant\n%q", got, want)
	}
	if _, err := parseOpenPulls("not json"); err == nil {
		t.Fatal("bad output parsed")
	}
}

func TestGhError(t *testing.T) {
	for _, tc := range []struct {
		err  error
		want string
	}{
		{fmt.Errorf("gh: %w", exec.ErrNotFound), "gh not found: install the GitHub CLI to list pull requests"},
		{errors.New("gh: To get started with GitHub CLI, please run:  gh auth login: exit status 4"), "gh is not authenticated: run gh auth login"},
		{errors.New("gh: none of the git remotes configured for this repository point to a known GitHub host"), "not a GitHub repository"},
		{errors.New("gh: failed to run git: fatal: not a git repository (or any parent)"), "not a GitHub repository"},
		{errors.New("gh: HTTP 502\nmore"), "gh: HTTP 502"},
	} {
		if got := ghError(tc.err).Error(); got != tc.want {
			t.Errorf("%v = %q, want %q", tc.err, got, tc.want)
		}
	}
}

func TestPullRequestLine(t *testing.T) {
	p := openPull{number: 123, title: "Fix auth token refresh", review: "approved", checks: "✓"}
	for _, tc := range []struct {
		width int
		want  string
	}{
		{60, flush("    #123  Fix auth token refresh", "✓ approved", 60)},
		{40, "    #123  Fix auth token re…  ✓ approved"},
		{26, "    #123  Fix…  ✓ approved"},
	} {
		line := prLine(p, false, 4, tc.width)
		if plain := sgr.ReplaceAllString(line, ""); plain != tc.want || textWidth(line) != tc.width {
			t.Errorf("width %d: %q, want %q", tc.width, plain, tc.want)
		}
	}
	// Without a status the title has the room; selected, it is marked; a
	// narrower number keeps the column.
	p = openPull{number: 9, title: "Bump deps"}
	if got := sgr.ReplaceAllString(prLine(p, true, 4, 30), ""); got != "  ❯ #9    Bump deps"+strings.Repeat(" ", 11) {
		t.Errorf("selected: %q", got)
	}
}

// A dashboard whose pull request panel is open on a project with gh's list.
func pullsDashboard(t *testing.T) (*dashboard, effect) {
	d := loadedDashboard()
	d.a.dir = "/home/me/repo"
	e := press(d, "ctrl+e")
	d.update(prsResult{token: e.count, target: e.pulls, list: testPulls(t)})
	return d, e
}

func TestDashboardPullRequestPanel(t *testing.T) {
	// The selected row's project.
	d, e := pullsDashboard(t)
	if !reflect.DeepEqual(e, effect{kind: "prs", count: 1, pulls: prTarget{dir: "/src/api"}}) || !d.prs.open {
		t.Fatalf("ctrl-e = %+v", e)
	}
	// Up and down move in it, not the list; enter opens the selected one.
	selected := d.selected
	press(d, "down", "ctrl+j", "ctrl+k", "down")
	if d.selected != selected {
		t.Fatal("the list moved")
	}
	if e := press(d, "enter"); !reflect.DeepEqual(e, effect{kind: "browse", target: "/src/api", count: 120, name: "#120"}) {
		t.Fatalf("enter = %+v", e)
	}
	press(d, "up", "up", "up")
	if e := press(d, "enter"); e.count != 123 {
		t.Fatalf("top = %+v", e)
	}
	// Typing filters on number and title, ignoring case; backspace edits.
	typeText(d, "DRAFT")
	if got := d.prs.matches(); len(got) != 2 || got[0].number != 121 || d.input != "" || d.prs.title() != "pull requests · api · 2 of 6 open" {
		t.Fatalf("draft = %+v, %q", got, d.prs.title())
	}
	if text, _ := d.inputLine(); text != "DRAFT" || d.hint() != "enter open in browser · esc clear · ctrl-y reload" {
		t.Fatalf("input %q, hint %q", text, d.hint())
	}
	press(d, "down")
	if e := press(d, "enter"); e.count != 118 {
		t.Fatalf("filtered enter = %+v", e)
	}
	press(d, "ctrl+u")
	typeText(d, "12")
	press(d, "backspace")
	if got := d.prs.matches(); len(got) != 5 {
		t.Fatalf("1 = %d", len(got))
	}
	typeText(d, "19")
	if got := d.prs.matches(); len(got) != 1 || got[0].number != 119 {
		t.Fatalf("119 = %+v", got)
	}
	// Esc clears the filter, then closes; the task typed before stays.
	press(d, "esc")
	if !d.prs.open || d.prs.filter != "" || d.hint() != "enter open in browser · esc back · ctrl-y reload" {
		t.Fatal("esc did not clear the filter")
	}
	press(d, "esc")
	if d.prs.open {
		t.Fatal("esc did not close")
	}
	if e := press(d, "esc"); e.kind != "last" {
		t.Fatalf("closed, esc = %+v", e)
	}

	// Without a row selected, the dashboard's own project.
	d = loadedDashboard()
	d.a.dir = "/home/me/repo"
	typeText(d, "/zz")
	press(d, "enter") // nothing
	d.setMode(promptMode)
	d.selected = ""
	if e := press(d, "ctrl+e"); e.pulls != (prTarget{dir: "/home/me/repo"}) || d.prs.title() != "pull requests · repo" {
		t.Fatalf("no row = %+v", e)
	}
	// By directory, a directory heading's project.
	d = loadedDashboard()
	press(d, "ctrl+s")
	d.selected = "dir:/src/site"
	if e := press(d, "ctrl+e"); e.pulls != (prTarget{dir: "/src/site"}) {
		t.Fatalf("heading = %+v", e)
	}
}

func TestDashboardPullRequestFetches(t *testing.T) {
	d, first := pullsDashboard(t)
	// Ctrl-Y asks again; the earlier answer is stale.
	reload := press(d, "ctrl+y")
	if reload.kind != "prs" || reload.count != first.count+1 || !d.prs.loading || !strings.HasSuffix(d.prs.title(), "· loading…") {
		t.Fatalf("ctrl-y reload = %+v, %q", reload, d.prs.title())
	}
	d.update(prsResult{token: first.count, target: first.pulls})
	if len(d.prs.list) != 6 || !d.prs.loading {
		t.Fatal("a stale answer replaced the list")
	}
	d.update(prsResult{token: reload.count, target: reload.pulls, err: errors.New("gh is not authenticated: run gh auth login")})
	if d.prs.err == "" || d.prs.loading {
		t.Fatal("the error did not show")
	}
	// Closed and opened on another project, the old answer is dropped.
	press(d, "esc")
	d.selected = "%2"
	other := press(d, "ctrl+e")
	if other.pulls != (prTarget{dir: "/src/site"}) || d.prs.fetched {
		t.Fatalf("reopened = %+v", other)
	}
	d.update(prsResult{token: reload.count, target: reload.pulls, list: testPulls(t)})
	if d.prs.fetched {
		t.Fatal("an answer for the closed panel counted")
	}
	d.update(prsResult{token: other.count, target: other.pulls})
	if !d.prs.fetched || len(d.prs.list) != 0 {
		t.Fatal("the empty list did not count")
	}
	// Opening the browser reports back; its failure shows.
	d.update(browseResult{number: 7})
	if d.status != "✓ opened #7 in the browser" {
		t.Fatalf("status %q", d.status)
	}
	d.update(browseResult{number: 7, err: errors.New("gh: no browser")})
	if d.prompt != failure || d.failed[0].text != "✗ Could not open #7" {
		t.Fatalf("failure %+v", d.failed)
	}
}

func TestDashboardPullRequestPanelKeys(t *testing.T) {
	// Ctrl-P still narrows the list to the project, from the panel too.
	d, _ := pullsDashboard(t)
	if e := press(d, "ctrl+p"); e.kind != "scope" || !d.prs.open {
		t.Fatalf("ctrl-p = %+v", e)
	}
	// Ctrl-E closes it again; the peek and the panel close each other.
	press(d, "ctrl+e")
	if d.prs.open {
		t.Fatal("ctrl-e did not close")
	}
	press(d, "right")
	if !d.peek.open {
		t.Fatal("no peek")
	}
	press(d, "ctrl+e")
	if d.peek.open || !d.prs.open {
		t.Fatal("the peek stayed open")
	}
	// Row keys do not reach the list meanwhile.
	for _, name := range []string{"ctrl+x", "ctrl+d", "ctrl+o", "ctrl+r", "ctrl+n"} {
		if e := press(d, name); e.kind != "" || d.prompt != noPrompt || d.mode != promptMode {
			t.Fatalf("%s = %+v", name, e)
		}
	}
}

func TestDashboardViewPullRequests(t *testing.T) {
	m := &dashboardModel{d: *loadedDashboard(), width: 60, height: 30}
	e := press(&m.d, "ctrl+e")
	// Like the peek: the lower half of the list's room, under a rule
	// naming it; loading until gh answers.
	_, plain, _ := viewLines(t, m)
	if plain[16] != "── pull requests · api "+strings.Repeat("─", 37) || plain[17] != "  loading…" ||
		plain[6] != "    Needs input" || plain[len(plain)-1] != "  enter open in browser · esc back · ctrl-y reload" ||
		plain[len(plain)-3] != "❯ filter pull requests" {
		t.Fatalf("loading:\n%s", strings.Join(plain, "\n"))
	}
	m.d.update(prsResult{token: e.count, target: e.pulls, list: testPulls(t)})
	_, plain, _ = viewLines(t, m)
	want := []string{"── pull requests · api · 6 open " + strings.Repeat("─", 28),
		flush("  ❯ #123  Fix auth token refresh", "✓ approved", 60),
		flush("    #121  Old draft", "… draft", 60),
		flush("    #120  Rework list", "✗ changes requested", 60),
		flush("    #119  Review me", "✓ review required", 60),
		flush("    #118  Draft docs", "… draft", 60),
		"    #9    Bump deps"}
	if got := plain[16 : 16+len(want)]; !reflect.DeepEqual(got, want) {
		t.Fatalf("list:\n%s", strings.Join(plain[16:], "\n"))
	}
	// On a short screen it keeps what room there is and scrolls to the selection.
	m.height = 14
	press(&m.d, "down", "down", "down", "down", "down")
	if _, plain, _ = viewLines(t, m); plain[6] != want[0] || plain[7] != want[4] || plain[9] != "  ❯ #9    Bump deps" {
		t.Fatalf("short:\n%s", strings.Join(plain, "\n"))
	}
	m.height = 30
	typeText(&m.d, "zz")
	if _, plain, _ = viewLines(t, m); plain[17] != "  no matches" {
		t.Fatalf("no matches:\n%s", strings.Join(plain, "\n"))
	}
	press(&m.d, "ctrl+y")
	m.d.update(prsResult{token: m.d.prs.token, target: m.d.prs.prTarget, err: errors.New("not a GitHub repository")})
	if _, plain, _ = viewLines(t, m); plain[17] != "  not a GitHub repository" {
		t.Fatalf("error:\n%s", strings.Join(plain, "\n"))
	}
	press(&m.d, "ctrl+y")
	m.d.update(prsResult{token: m.d.prs.token, target: m.d.prs.prTarget})
	press(&m.d, "esc")
	if _, plain, _ = viewLines(t, m); plain[17] != "  no open pull requests" || plain[16] != "── pull requests · api · 0 open "+strings.Repeat("─", 28) {
		t.Fatalf("empty:\n%s", strings.Join(plain, "\n"))
	}
	// Closed, the list has its room back.
	press(&m.d, "esc")
	if _, plain, _ = viewLines(t, m); strings.Contains(strings.Join(plain, "\n"), "pull requests") {
		t.Fatalf("closed:\n%s", strings.Join(plain, "\n"))
	}
}

func TestDashboardPullRequestTargets(t *testing.T) {
	rows := dashboardRows()
	rows[0].Path = "/src/api/.worktrees/fix-auth" // a live worktree, its branch not known yet
	rows[1].Path = "/src/site"                    // a session in the main checkout
	rows[2].Path = "/repo/.worktrees/old"         // a stopped worktree, known from its details
	rows[3].Path = "/repo/.worktrees/old"         // a shell-only session
	details := map[string]changes{"/repo/.worktrees/old": {main: "/repo", branch: "old"},
		"/src/site": {main: "/src/site"}}
	for _, tc := range []struct {
		selected string
		want     prTarget
	}{
		{"%1", prTarget{dir: "/src/api", path: "/src/api/.worktrees/fix-auth"}},
		{"%2", prTarget{dir: "/src/site"}},
		{"/repo/.worktrees/old", prTarget{dir: "/repo", branch: "old"}},
		{"$4", prTarget{dir: "/repo"}},
		{"group:Working", prTarget{dir: "/home/me/repo"}},
		{"", prTarget{dir: "/home/me/repo"}},
	} {
		d := &dashboard{a: app{dir: "/home/me/repo"}}
		d.update(d.refresh(false))
		d.update(rowsResult{rows: rows})
		d.update(detailsResult{changes: details})
		d.selected = tc.selected
		if e := press(d, "ctrl+e"); e.pulls != tc.want {
			t.Errorf("%q: %+v, want %+v", tc.selected, e.pulls, tc.want)
		}
	}
	// A session in a subdirectory of the main checkout has no branch of its own.
	d := &dashboard{}
	d.update(d.refresh(false))
	rows[1].Path = "/src/site/docs"
	d.update(rowsResult{rows: rows})
	d.update(detailsResult{changes: map[string]changes{"/src/site/docs": {main: "/src/site"}}})
	d.selected = "%2"
	if e := press(d, "ctrl+e"); e.pulls != (prTarget{dir: "/src/site"}) {
		t.Errorf("subdirectory: %+v", e.pulls)
	}
}

func TestDashboardBranchPullRequests(t *testing.T) {
	d := loadedDashboard()
	rows := dashboardRows()
	rows[0].Path = "/src/api/.worktrees/fix-auth"
	d.update(rowsResult{rows: rows})
	e := press(d, "ctrl+e")
	if d.prs.title() != "pull requests · api" {
		t.Fatalf("loading: %q", d.prs.title())
	}
	// The first fetch finds the branch; reloads keep it, for the same target.
	found := prTarget{dir: "/src/api", branch: "fix-auth"}
	list, err := parseOpenPulls(`[{"number": 5, "title": "Old try", "state": "CLOSED"},
		{"number": 8, "title": "Fix auth", "state": "MERGED", "statusCheckRollup": [{"state": "SUCCESS"}]},
		{"number": 9, "title": "Fix auth again", "state": "OPEN", "isDraft": true}]`)
	if err != nil {
		t.Fatal(err)
	}
	d.update(prsResult{token: e.count, target: found, list: list})
	if d.prs.title() != "pull requests · api · fix-auth · 3" {
		t.Fatalf("title %q", d.prs.title())
	}
	first := press(d, "ctrl+y")
	if first.pulls != found {
		t.Fatalf("reload %+v", first.pulls)
	}
	d.update(prsResult{token: first.count, target: found, list: list})
	// Merged and closed say so in place of checks and review.
	purple, dim := "\x1b[38;5;175m", "\x1b[38;5;245m"
	got := d.prs.lines(10, 50)
	want := []string{
		"  \x1b[38;5;153m❯\x1b[m \x1b[38;5;153m#9\x1b[m  \x1b[38;5;249mFix auth again\x1b[m" + strings.Repeat(" ", 23) + dim + "draft\x1b[m",
		"    #8  \x1b[38;5;249mFix auth\x1b[m" + strings.Repeat(" ", 28) + purple + "merged\x1b[m",
		"    #5  \x1b[38;5;249mOld try\x1b[m" + strings.Repeat(" ", 29) + dim + "closed\x1b[m",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("lines\n%q\nwant\n%q", got, want)
	}
	typeText(d, "again")
	if d.prs.title() != "pull requests · api · fix-auth · 1 of 3" {
		t.Fatalf("filtered title %q", d.prs.title())
	}
	// None: the branch says so.
	press(d, "esc")
	reload := press(d, "ctrl+y")
	d.update(prsResult{token: reload.count, target: found})
	if lines := d.prs.lines(10, 50); len(lines) != 1 || sgr.ReplaceAllString(lines[0], "") != "  no pull requests for fix-auth" ||
		d.prs.title() != "pull requests · api · fix-auth · 0" {
		t.Fatalf("empty: %q, %q", lines, d.prs.title())
	}
}
