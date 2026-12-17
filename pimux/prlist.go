package pimux

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"slices"
	"strconv"
	"strings"
)

// The keys that open and close the pull request panel, and that refresh
// the list and its details (in the panel, its pull requests), as the
// terminal layer names them.
const (
	pullsKey   = "ctrl+e"
	refreshKey = "ctrl+y"
)

// A key as the help and hints name it.
func keyName(k string) string { return strings.ReplaceAll(k, "+", "-") }

// The pull request panel, opened by pullsKey: from gh, in the peek panel's
// place under the list, a worktree's branch's pull requests, whatever their
// state, or else a project's open ones. While it is open the input line
// filters it, up and down move in it and enter opens the selected one in
// the browser.

// A pull request, as the panel lists it.
type openPull struct {
	number int
	title  string
	state  string // OPEN, MERGED or CLOSED; "" when only open ones were asked for
	draft  bool
	review string // approved, changes requested, review required, or ""
	checks string // ✓, ✗ or …, or "" without checks
	url    string
}

// What the panel lists, fixed when it opens: a project's open pull
// requests, or with a branch, that branch's. A worktree whose branch the
// details have not told yet has its path, for the first fetch to find it.
type prTarget struct {
	dir    string // the project's main checkout, where gh runs
	path   string // the worktree, until its branch is known
	branch string
}

type prView struct {
	open bool
	prTarget
	name    string // the project's, for the rule
	token   int    // the fetch whose answer is wanted
	loading bool
	fetched bool // gh has answered at least once
	list    []openPull
	err     string
	filter  string
	index   int // the selection among the matches
	offset  int // the first match shown
	height  int // the panel's lines for the list, as last drawn
}

// The question gh's pull request list answers, and its answer, with the
// target as the fetch settled it.
type prsResult struct {
	token  int
	target prTarget
	list   []openPull
	err    error
}

// What gh pr view --web did.
type browseResult struct {
	number int
	err    error
}

var reviewStates = map[string]string{
	"APPROVED":          "approved",
	"CHANGES_REQUESTED": "changes requested",
	"REVIEW_REQUIRED":   "review required",
}

// Pull requests, newest first, from gh pr list --json.
func parseOpenPulls(text string) ([]openPull, error) {
	var list []struct {
		Number            int
		Title             string
		State             string
		IsDraft           bool
		ReviewDecision    string
		StatusCheckRollup []check
		URL               string
	}
	if err := json.Unmarshal([]byte(text), &list); err != nil {
		return nil, fmt.Errorf("gh: unexpected output: %w", err)
	}
	var pulls []openPull
	for _, p := range list {
		pulls = append(pulls, openPull{p.Number, strings.Join(strings.Fields(p.Title), " "), p.State, p.IsDraft,
			reviewStates[p.ReviewDecision], rollup(p.StatusCheckRollup), p.URL})
	}
	slices.SortStableFunc(pulls, func(a, b openPull) int { return b.number - a.number })
	return pulls, nil
}

// The most pull requests the panel lists: gh returns the newest.
const pullsLimit = 32

// Lists a target's pull requests with gh, in its project's directory: a
// branch's in every state, else the project's open ones. A worktree's
// branch is found first; without one, it is the project's.
func (a app) openPulls(t prTarget) (prTarget, []openPull, error) {
	if t.path != "" {
		t.branch, t.path = a.worktreeBranch(t.path, t.dir), ""
	}
	a.dir = t.dir
	args := []string{"pr", "list", "--state", "open", "--limit", strconv.Itoa(pullsLimit),
		"--json", "number,title,isDraft,reviewDecision,statusCheckRollup,url"}
	if t.branch != "" {
		args = []string{"pr", "list", "--head", t.branch, "--state", "all", "--limit", strconv.Itoa(pullsLimit),
			"--json", "number,title,state,isDraft,reviewDecision,statusCheckRollup,url"}
	}
	text, err := a.output("gh", args...)
	if err != nil {
		return t, nil, ghError(err)
	}
	list, err := parseOpenPulls(text)
	return t, list, err
}

// gh's failure in one line: missing, not logged in, not a GitHub
// repository, else the first line it said.
func ghError(err error) error {
	text := err.Error()
	switch {
	case errors.Is(err, exec.ErrNotFound):
		return errors.New("gh not found: install the GitHub CLI to list pull requests")
	case strings.Contains(text, "gh auth login") || strings.Contains(text, "not logged in"):
		return errors.New("gh is not authenticated: run gh auth login")
	case strings.Contains(text, "not a git repository") || strings.Contains(text, "no git remotes") ||
		strings.Contains(text, "none of the git remotes") || strings.Contains(text, "could not determine base repo"):
		return errors.New("not a GitHub repository")
	}
	line, _, _ := strings.Cut(text, "\n")
	return errors.New(line)
}

// What a pull request's line says at its end: merged or closed, else its
// checks, then draft or its review state, coloured.
func (p openPull) status() []note {
	switch p.state {
	case "MERGED":
		return []note{{mergedTone, "merged"}}
	case "CLOSED":
		return []note{{detailTone, "closed"}}
	}
	var notes []note
	if tone, ok := map[string]tone{"✓": okTone, "✗": dangerTone, "…": cautionTone}[p.checks]; ok {
		notes = append(notes, note{tone, p.checks})
	}
	word, tone := p.review, detailTone
	switch {
	case p.draft:
		word = "draft"
	case word == "approved":
		tone = okTone
	case word == "changes requested":
		tone = dangerTone
	}
	if word != "" {
		if len(notes) > 0 {
			word = " " + word
		}
		notes = append(notes, note{tone, word})
	}
	return notes
}

// A pull request's line: the marker, its number in a column of a width,
// its title cut with … to fit, and its status against the right edge.
func prLine(p openPull, selected bool, numbers, width int) string {
	marker, number := "    ", plainStyle
	if selected {
		marker, number = "  "+selectStyle.render("❯")+" ", selectStyle
	}
	status := notesText(p.status())
	line := marker + pad(number.render("#"+strconv.Itoa(p.number)), numbers) + "  "
	room := width - textWidth(line) - textWidth(status)
	if status != "" {
		room -= 2
	}
	if room > 0 {
		line += lightStyle.render(cut(p.title, room))
	}
	return pad(line, width-textWidth(status)) + status
}

// The pull requests the filter matches: each of its words, ignoring case,
// in the number or the title.
func (v *prView) matches() []openPull {
	var shown []openPull
	terms := strings.Fields(strings.ToLower(v.filter))
	for _, p := range v.list {
		text := strings.ToLower(fmt.Sprintf("#%d %s", p.number, p.title))
		if !slices.ContainsFunc(terms, func(t string) bool { return !strings.Contains(text, t) }) {
			shown = append(shown, p)
		}
	}
	return shown
}

func (v *prView) clamp() {
	v.index = min(max(v.index, 0), max(len(v.matches())-1, 0))
}

// Opens the panel. On a worktree's row, live or stopped, its branch's pull
// requests, the branch as the details found it, else as the first fetch
// finds it; on any other row its project's open ones, as on a directory
// heading, and with nothing selected the dashboard's. It closes the peek.
func (d *dashboard) openPulls() effect {
	// Only a session has a project and maybe a branch; a heading has neither.
	r, ok := d.current()
	if !ok {
		d.notice = "select a session for its pull requests"
		return effect{}
	}
	t := prTarget{dir: cmp.Or(r.Root, d.a.dir)}
	// A session's own row, a new session's and the main checkout's have
	// no branch of their own.
	if r.Path != "" && r.Path != r.Root && !strings.HasPrefix(r.ID, "$") && !strings.HasPrefix(r.ID, "new:") {
		if c, known := d.changes[r.Path]; known && c.main != "" {
			t.branch = c.branch
		} else {
			t.path = r.Path
		}
	}
	d.peek.open, d.help = false, false
	d.prs = prView{open: true, prTarget: t, name: tildeBase(t.dir), height: d.prs.height}
	d.cursor = 0
	return d.fetchPulls()
}

// Asks gh again, for the same target; only the newest answer counts.
func (d *dashboard) fetchPulls() effect {
	d.prSerial++
	d.prs.token, d.prs.loading = d.prSerial, true
	return effect{kind: "prs", count: d.prSerial, pulls: d.prs.prTarget}
}

// The project's name, for the panel's rule.
func tildeBase(dir string) string {
	if i := strings.LastIndex(dir, "/"); i >= 0 && i < len(dir)-1 {
		return dir[i+1:]
	}
	return tilde(dir)
}

// Keys while the panel is open: up and down move in it, enter opens the
// selected pull request in the browser, esc clears the filter, then
// closes; refreshKey asks gh again, pullsKey closes. Ctrl-p and ctrl-s still
// change the list above; other keys edit the filter.
func (d *dashboard) prKey(k key) effect {
	v := &d.prs
	switch k.name {
	case "up", "ctrl+k":
		v.index--
		v.clamp()
	case "down", "ctrl+j":
		v.index++
		v.clamp()
	case "enter":
		shown := v.matches()
		if v.index < len(shown) {
			p := shown[v.index]
			return effect{kind: "browse", target: v.dir, count: p.number, name: "#" + strconv.Itoa(p.number)}
		}
	case "esc":
		if v.filter != "" {
			v.filter, v.index = "", 0
			d.cursor = 0
			break
		}
		d.closePulls()
	case pullsKey:
		d.closePulls()
	case refreshKey:
		return d.fetchPulls()
	case "ctrl+p", "ctrl+s":
		return d.listKey(k)
	default:
		d.editField(k)
	}
	return effect{}
}

func (d *dashboard) closePulls() {
	d.prs = prView{height: d.prs.height}
	d.cursor = len(d.field())
}

// The rule's title: the project, and the branch if any, and how many pull
// requests it has (open, for a project), or how many of them the filter
// matches.
func (v *prView) title() string {
	title, open := "pull requests · "+v.name, " open"
	if v.branch != "" {
		title, open = title+" · "+v.branch, ""
	}
	switch {
	case v.fetched && v.err == "" && v.filter != "":
		title += fmt.Sprintf(" · %d of %d%s", len(v.matches()), len(v.list), open)
	case v.fetched && v.err == "":
		title += fmt.Sprintf(" · %d%s", len(v.list), open)
	}
	if v.loading && v.fetched {
		title += " · loading…"
	}
	return title
}

// The panel's lines under its rule, at most n, keeping the selection in
// view.
func (v *prView) lines(n, width int) []string {
	v.height = n
	switch {
	case v.err != "":
		return []string{"  " + errorStyle.render(cut(v.err, width-2))}
	case !v.fetched:
		return []string{"  " + dimStyle.render("loading…")}
	case len(v.list) == 0 && v.branch != "":
		return []string{"  " + dimStyle.render(cut("no pull requests for "+v.branch, width-2))}
	case len(v.list) == 0:
		return []string{"  " + dimStyle.render("no open pull requests")}
	}
	shown := v.matches()
	if len(shown) == 0 {
		return []string{"  " + dimStyle.render("no matches")}
	}
	v.clamp()
	numbers := 0
	for _, p := range shown {
		numbers = max(numbers, len(strconv.Itoa(p.number))+1)
	}
	v.offset = min(v.offset, v.index)
	v.offset = max(v.offset, v.index-n+1, 0)
	var lines []string
	for i := v.offset; i < len(shown) && i < v.offset+n; i++ {
		lines = append(lines, prLine(shown[i], i == v.index, numbers, width))
	}
	return lines
}
