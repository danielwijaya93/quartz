package tui

import (
	"regexp"
	"strings"
	"unicode"
)

// DefaultTheme is the default terminal 16-color theme name matching palette.py.
const DefaultTheme = "quartz-ansi"

// Palette holds ANSI escape sequences for Quartz's semantic colour roles.
// The default quartz-ansi theme maps roles onto the terminal's 16-color palette;
// named quartz-* themes use 24-bit truecolor foreground accents while letting
// the terminal own the background canvas.
type Palette struct {
	Name      string
	Brand     string
	Primary   string
	Secondary string
	Accent    string
	Muted     string
	Success   string
	Warning   string
	Error     string
	Reset     string
	Inverse   string
}

const (
	ansiReset   = "\x1b[0m"
	ansiInverse = "\x1b[7m"
	ansiBold    = "\x1b[1m"
	ansiDim     = "\x1b[2m"
)

var quartzThemeOrder = []string{
	"quartz-ansi",
	"quartz-teal",
	"quartz-blue",
	"quartz-violet",
	"quartz-rose",
	"quartz-amber",
	"quartz-emerald",
	"quartz-mono",
}

func fgRGB(r, g, b int, bold bool) string {
	if bold {
		return "\x1b[1;38;2;" + itoa(r) + ";" + itoa(g) + ";" + itoa(b) + "m"
	}
	return "\x1b[38;2;" + itoa(r) + ";" + itoa(g) + ";" + itoa(b) + "m"
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := false
	if n < 0 {
		neg = true
		n = -n
	}
	var buf [20]byte
	i := len(buf)
	for n > 0 {
		i--
		buf[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		buf[i] = '-'
	}
	return string(buf[i:])
}

func hexPalette(name string, primary, secondary, accent, success, warning, errColor [3]int) Palette {
	return Palette{
		Name:      name,
		Brand:     ansiBold,
		Primary:   fgRGB(primary[0], primary[1], primary[2], false),
		Secondary: fgRGB(secondary[0], secondary[1], secondary[2], false),
		Accent:    fgRGB(accent[0], accent[1], accent[2], true),
		Muted:     ansiDim,
		Success:   fgRGB(success[0], success[1], success[2], false),
		Warning:   fgRGB(warning[0], warning[1], warning[2], true),
		Error:     fgRGB(errColor[0], errColor[1], errColor[2], true),
		Reset:     ansiReset,
		Inverse:   ansiInverse,
	}
}

// ANSIPalette is the default terminal 16-color palette.
var ANSIPalette = Palette{
	Name:      DefaultTheme,
	Brand:     ansiBold,
	Primary:   "\x1b[34m",
	Secondary: "\x1b[35m",
	Accent:    "\x1b[1;36m",
	Muted:     ansiDim,
	Success:   "\x1b[32m",
	Warning:   "\x1b[1;33m",
	Error:     "\x1b[1;31m",
	Reset:     ansiReset,
	Inverse:   ansiInverse,
}

var namedPalettes = map[string]Palette{
	"quartz-ansi": ANSIPalette,
	"quartz-teal": hexPalette(
		"quartz-teal",
		[3]int{0x2d, 0xd4, 0xbf}, // #2dd4bf
		[3]int{0x5e, 0xea, 0xd4}, // #5eead4
		[3]int{0x2d, 0xd4, 0xbf}, // #2dd4bf
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-blue": hexPalette(
		"quartz-blue",
		[3]int{0x60, 0xa5, 0xfa}, // #60a5fa
		[3]int{0x93, 0xc5, 0xfd}, // #93c5fd
		[3]int{0x60, 0xa5, 0xfa}, // #60a5fa
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-violet": hexPalette(
		"quartz-violet",
		[3]int{0xa7, 0x8b, 0xfa}, // #a78bfa
		[3]int{0xc4, 0xb5, 0xfd}, // #c4b5fd
		[3]int{0xa7, 0x8b, 0xfa}, // #a78bfa
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-rose": hexPalette(
		"quartz-rose",
		[3]int{0xfb, 0x71, 0x85}, // #fb7185
		[3]int{0xfd, 0xa4, 0xaf}, // #fda4af
		[3]int{0xfb, 0x71, 0x85}, // #fb7185
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-amber": hexPalette(
		"quartz-amber",
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xfc, 0xd3, 0x4d}, // #fcd34d
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xf5, 0x9e, 0x0b}, // #f59e0b
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-emerald": hexPalette(
		"quartz-emerald",
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0x6e, 0xe7, 0xb7}, // #6ee7b7
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
	"quartz-mono": hexPalette(
		"quartz-mono",
		[3]int{0xa1, 0xa1, 0xaa}, // #a1a1aa
		[3]int{0x71, 0x71, 0x7a}, // #71717a
		[3]int{0xe4, 0xe7, 0xec}, // #e4e7ec
		[3]int{0x34, 0xd3, 0x99}, // #34d399
		[3]int{0xfb, 0xbf, 0x24}, // #fbbf24
		[3]int{0xf8, 0x71, 0x71}, // #f87171
	),
}

// PaletteForName resolves a theme name to a Palette, defaulting to ANSIPalette.
func PaletteForName(name string) Palette {
	key := strings.TrimSpace(strings.ToLower(name))
	if p, ok := namedPalettes[key]; ok {
		return p
	}
	return ANSIPalette
}

// ThemeNames returns the 8 Quartz theme names in display order.
func ThemeNames() []string {
	out := make([]string, len(quartzThemeOrder))
	copy(out, quartzThemeOrder)
	return out
}

// StyleText wraps s in the given ANSI style prefix and resets afterward.
// Empty style or empty string returns s unchanged.
func StyleText(style, s string) string {
	if style == "" || s == "" {
		return s
	}
	return style + s + ansiReset
}

var ansiEscapeRe = regexp.MustCompile(`\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])`)

// StripANSI removes terminal ANSI escape sequences from s.
func StripANSI(s string) string {
	if !strings.ContainsRune(s, '\x1b') {
		return s
	}
	return ansiEscapeRe.ReplaceAllString(s, "")
}

// CellWidth returns the terminal display cell width of s after stripping ANSI escapes.
func CellWidth(s string) int {
	plain := StripANSI(s)
	width := 0
	for _, r := range plain {
		width += runeWidth(r)
	}
	return width
}

// ClipCells truncates a plain string to at most maxCells terminal display cells.
func ClipCells(s string, maxCells int) string {
	if maxCells <= 0 {
		return ""
	}
	var b strings.Builder
	used := 0
	for _, r := range s {
		w := runeWidth(r)
		if used+w > maxCells {
			break
		}
		b.WriteRune(r)
		used += w
	}
	return b.String()
}

// runeWidth returns the approximate wcwidth for terminal layout (0, 1, or 2).
func runeWidth(r rune) int {
	if r == 0 || r == '\r' || r == '\n' {
		return 0
	}
	if r < 0x20 || (r >= 0x7f && r < 0xa0) {
		return 0
	}
	if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Cf, r) {
		return 0
	}
	if isWideRune(r) {
		return 2
	}
	return 1
}

// isWideRune reports East Asian Wide/Fullwidth and common emoji blocks.
func isWideRune(r rune) bool {
	if r < 0x1100 {
		return false
	}
	return (r >= 0x1100 && r <= 0x115f) || // Hangul Jamo init. consonants
		r == 0x2329 || r == 0x232a ||
		(r >= 0x2e80 && r <= 0x303e) || // CJK Radicals .. CJK Symbols
		(r >= 0x3040 && r <= 0xa4cf) || // Hiragana .. Yi
		(r >= 0xac00 && r <= 0xd7a3) || // Hangul Syllables
		(r >= 0xf900 && r <= 0xfaff) || // CJK Compatibility Ideographs
		(r >= 0xfe10 && r <= 0xfe19) || // Vertical Forms
		(r >= 0xfe30 && r <= 0xfe6f) || // CJK Compatibility Forms
		(r >= 0xff00 && r <= 0xff60) || // Fullwidth Forms
		(r >= 0xffe0 && r <= 0xffe6) ||
		(r >= 0x1f300 && r <= 0x1f64f) || // Misc Symbols & Pictographs, Emoticons
		(r >= 0x1f680 && r <= 0x1f6ff) || // Transport & Map Symbols
		(r >= 0x1f900 && r <= 0x1f9ff) || // Supplemental Symbols & Pictographs
		(r >= 0x20000 && r <= 0x2fffd) || // CJK Ext B..
		(r >= 0x30000 && r <= 0x3fffd) // CJK Ext G..
}
