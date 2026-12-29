package tui

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const (
	bannerSep      = " · "
	branchCacheTTL = 5 * time.Second
	branchCacheMax = 8
)

// BannerState is the snapshot rendered into the pinned 1-line bottom banner.
// When Branch is empty, FormatBanner auto-detects the branch from Cwd via .git/HEAD.
type BannerState struct {
	Model            string
	Effort           string
	Cwd              string
	PromptTokens     int
	MaxContextTokens int
	BgCount          int
	Branch           string
}

type branchCacheEntry struct {
	fetchedAt time.Time
	branch    string
}

var (
	branchCacheMu sync.Mutex
	branchCache   = make(map[string]branchCacheEntry)
)

// FormatTokensCompact formats token counts compactly:
// 0 -> "0", 500 -> "500", 12400 -> "12.4k", 1000000 -> "1.0M".
func FormatTokensCompact(n int) string {
	if n < 0 {
		n = 0
	}
	if n >= 1_000_000 {
		return fmt.Sprintf("%.1fM", float64(n)/1_000_000.0)
	}
	if n >= 1_000 {
		return fmt.Sprintf("%.1fk", float64(n)/1_000.0)
	}
	return fmt.Sprintf("%d", n)
}

func shortPath(path string) string {
	if path == "" {
		return ""
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return path
	}
	cleanPath := filepath.Clean(path)
	cleanHome := filepath.Clean(home)
	if cleanPath == cleanHome {
		return "~"
	}
	if strings.HasPrefix(cleanPath, cleanHome+string(os.PathSeparator)) {
		return "~" + cleanPath[len(cleanHome):]
	}
	return path
}

func truncateLeft(s string, maxCells int) string {
	if CellWidth(s) <= maxCells {
		return s
	}
	if maxCells <= 0 {
		return ""
	}
	if maxCells == 1 {
		return "…"
	}
	budget := maxCells - 1
	runes := []rune(s)
	used := 0
	start := len(runes)
	for i := len(runes) - 1; i >= 0; i-- {
		w := runeWidth(runes[i])
		if used+w > budget {
			break
		}
		used += w
		start = i
	}
	return "…" + string(runes[start:])
}

func sanitizeBranch(branch string) string {
	text := strings.TrimSpace(branch)
	if text == "" {
		return ""
	}
	for _, r := range text {
		if r < 32 || r == 127 || r == ' ' || r == '\t' || r == '\n' || r == '\r' {
			return ""
		}
	}
	return text
}

func readGitBranch(cwd string) string {
	if cwd == "" {
		return ""
	}
	dir, err := filepath.Abs(cwd)
	if err != nil {
		return ""
	}
	for {
		dotGit := filepath.Join(dir, ".git")
		info, err := os.Stat(dotGit)
		if err == nil {
			var headPath string
			if info.IsDir() {
				headPath = filepath.Join(dotGit, "HEAD")
			} else {
				// Linked worktree: .git is a file containing "gitdir: <path>".
				data, err := os.ReadFile(dotGit)
				if err != nil {
					return ""
				}
				pointer := strings.TrimSpace(string(data))
				if !strings.HasPrefix(pointer, "gitdir:") {
					return ""
				}
				target := strings.TrimSpace(strings.TrimPrefix(pointer, "gitdir:"))
				if !filepath.IsAbs(target) {
					target = filepath.Join(dir, target)
				}
				headPath = filepath.Join(target, "HEAD")
			}
			headData, err := os.ReadFile(headPath)
			if err != nil {
				return ""
			}
			head := strings.TrimSpace(string(headData))
			if strings.HasPrefix(head, "ref:") {
				ref := strings.TrimSpace(strings.TrimPrefix(head, "ref:"))
				if strings.HasPrefix(ref, "refs/heads/") {
					return sanitizeBranch(strings.TrimPrefix(ref, "refs/heads/"))
				}
			}
			return ""
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return ""
		}
		dir = parent
	}
}

// BranchFor returns the current git branch for cwd ("" when none), reading
// .git/HEAD directly with a 5-second cache and zero subprocesses.
func BranchFor(cwd string) string {
	if cwd == "" {
		return ""
	}
	now := time.Now()
	branchCacheMu.Lock()
	if entry, ok := branchCache[cwd]; ok && now.Sub(entry.fetchedAt) < branchCacheTTL {
		branchCacheMu.Unlock()
		return entry.branch
	}
	branchCacheMu.Unlock()

	branch := readGitBranch(cwd)

	branchCacheMu.Lock()
	if len(branchCache) >= branchCacheMax {
		if _, exists := branchCache[cwd]; !exists {
			for k := range branchCache {
				delete(branchCache, k)
				break
			}
		}
	}
	branchCache[cwd] = branchCacheEntry{fetchedAt: now, branch: branch}
	branchCacheMu.Unlock()
	return branch
}

func modelLabel(state BannerState) string {
	model := state.Model
	effort := strings.TrimSpace(state.Effort)
	if effort == "" {
		return model
	}
	if strings.HasSuffix(strings.ToLower(model), "-"+strings.ToLower(effort)) {
		return model
	}
	return model + bannerSep + effort
}

func buildBannerLeft(cwdText, branch string, pal Palette) (styled string, plain string) {
	if branch == "" {
		return cwdText, cwdText
	}
	return cwdText + StyleText(pal.Muted, bannerSep) + StyleText(pal.Brand, branch),
		cwdText + bannerSep + branch
}

func buildBannerRight(state BannerState, pal Palette) (styled string, plain string) {
	var styledParts []string
	var plainParts []string

	ml := modelLabel(state)
	if ml != "" {
		styledParts = append(styledParts, StyleText(pal.Accent, ml))
		plainParts = append(plainParts, ml)
	}
	if state.PromptTokens > 0 {
		var tok string
		if state.MaxContextTokens > 0 {
			tok = FormatTokensCompact(state.PromptTokens) + "/" + FormatTokensCompact(state.MaxContextTokens)
		} else {
			tok = FormatTokensCompact(state.PromptTokens)
		}
		styledParts = append(styledParts, StyleText(pal.Muted, tok))
		plainParts = append(plainParts, tok)
	}
	if state.BgCount > 0 {
		bg := fmt.Sprintf("%d bg", state.BgCount)
		styledParts = append(styledParts, StyleText(pal.Warning, bg))
		plainParts = append(plainParts, bg)
	}

	sepStyled := StyleText(pal.Muted, bannerSep)
	return strings.Join(styledParts, sepStyled), strings.Join(plainParts, bannerSep)
}

func padBetween(leftStyled, rightStyled string, leftW, rightW, width int) string {
	gap := width - leftW - rightW
	if gap <= 0 {
		return leftStyled + rightStyled
	}
	return leftStyled + strings.Repeat(" ", gap) + rightStyled
}

// FormatBanner renders the 1-line pinned bottom banner padded to width cells.
// Left:  ~/short/path · branch (truncates left with … when narrow).
// Right: model · effort · 12.4k/1.0M (plus · N bg when BgCount > 0).
// Reserves a 1-column trailing margin when width >= 2 so the final visible
// character is never clipped by terminal auto-wrap at the right edge.
func FormatBanner(state BannerState, width int, pal Palette) string {
	if width < 1 {
		width = 1
	}
	innerWidth := width
	trailingPad := ""
	if width >= 2 {
		innerWidth = width - 1
		trailingPad = " "
	}

	cwdText := shortPath(state.Cwd)
	branch := sanitizeBranch(state.Branch)
	if branch == "" && state.Branch == "" {
		branch = BranchFor(state.Cwd)
	}

	leftStyled, leftPlain := buildBannerLeft(cwdText, branch, pal)
	rightStyled, rightPlain := buildBannerRight(state, pal)

	if rightPlain == "" {
		if CellWidth(leftPlain) <= innerWidth {
			return leftStyled + strings.Repeat(" ", width-CellWidth(leftPlain))
		}
		return truncateLeft(leftPlain, innerWidth)
	}

	leftW := CellWidth(leftPlain)
	rightW := CellWidth(rightPlain)
	if leftW+rightW+1 <= innerWidth {
		return padBetween(leftStyled, rightStyled, leftW, rightW, innerWidth) + trailingPad
	}

	// Narrow terminal: drop branch first, then left-truncate cwd with ….
	avail := innerWidth - rightW - 1
	if avail >= 1 {
		sepW := CellWidth(bannerSep)
		branchW := 0
		if branch != "" {
			branchW = sepW + CellWidth(branch)
		}
		roomForCwd := avail - branchW
		if branch != "" && roomForCwd < 4 {
			branch = ""
			roomForCwd = avail
		}
		if roomForCwd >= 1 && CellWidth(cwdText) > roomForCwd {
			cwdText = truncateLeft(cwdText, roomForCwd)
		}
		leftStyled, leftPlain = buildBannerLeft(cwdText, branch, pal)
		leftW = CellWidth(leftPlain)
		if leftW+rightW+1 <= innerWidth {
			return padBetween(leftStyled, rightStyled, leftW, rightW, innerWidth) + trailingPad
		}
	}

	// Extreme narrow fallback: preserve right side (model end).
	joined := leftPlain + " " + rightPlain
	return StyleText(pal.Accent, truncateLeft(joined, innerWidth))
}
