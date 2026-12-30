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
	"quartz-ansi-light",
	"quartz-teal",
	"quartz-blue",
	"quartz-violet",
	"quartz-rose",
	"quartz-amber",
	"quartz-emerald",
	"quartz-mono",
	"ansi-dark",
	"ansi-light",
	"catppuccin-latte",
	"catppuccin-mocha",
	"dracula",
	"gruvbox",
	"monokai",
	"nord",
	"rose-pine",
	"solarized-dark",
	"solarized-light",
	"tokyo-night",
}

var terminalPaletteNames = map[string]bool{
	"quartz-ansi":       true,
	"quartz-ansi-light": true,
	"ansi-dark":         true,
	"ansi-light":        true,
}

func ansiPaletteNamed(name string) Palette {
	p := ANSIPalette
	p.Name = name
	return p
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
	"quartz-ansi":       ANSIPalette,
	"quartz-ansi-light": ansiPaletteNamed("quartz-ansi-light"),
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
	"ansi-dark":  ansiPaletteNamed("ansi-dark"),
	"ansi-light": ansiPaletteNamed("ansi-light"),
	"catppuccin-mocha": hexPalette(
		"catppuccin-mocha",
		[3]int{0x89, 0xb4, 0xfa}, // #89b4fa
		[3]int{0xcb, 0xa6, 0xf7}, // #cba6f7
		[3]int{0x94, 0xe2, 0xd5}, // #94e2d5
		[3]int{0xa6, 0xe3, 0xa1}, // #a6e3a1
		[3]int{0xf9, 0xe2, 0xaf}, // #f9e2af
		[3]int{0xf3, 0x8b, 0xa8}, // #f38ba8
	),
	"catppuccin-latte": hexPalette(
		"catppuccin-latte",
		[3]int{0x1e, 0x66, 0xf5}, // #1e66f5
		[3]int{0x88, 0x39, 0xef}, // #8839ef
		[3]int{0x17, 0x92, 0x99}, // #179299
		[3]int{0x40, 0xa0, 0x2b}, // #40a02b
		[3]int{0xdf, 0x8e, 0x1d}, // #df8e1d
		[3]int{0xd2, 0x0f, 0x39}, // #d20f39
	),
	"dracula": hexPalette(
		"dracula",
		[3]int{0xbd, 0x93, 0xf9}, // #bd93f9
		[3]int{0xff, 0x79, 0xc6}, // #ff79c6
		[3]int{0x8b, 0xe9, 0xfd}, // #8be9fd
		[3]int{0x50, 0xfa, 0x7b}, // #50fa7b
		[3]int{0xf1, 0xfa, 0x8c}, // #f1fa8c
		[3]int{0xff, 0x55, 0x55}, // #ff5555
	),
	"gruvbox": hexPalette(
		"gruvbox",
		[3]int{0x83, 0xa5, 0x98}, // #83a598
		[3]int{0xd3, 0x86, 0x9b}, // #d3869b
		[3]int{0x8e, 0xc0, 0x7c}, // #8ec07c
		[3]int{0xb8, 0xbb, 0x26}, // #b8bb26
		[3]int{0xfa, 0xbd, 0x2f}, // #fabd2f
		[3]int{0xfb, 0x49, 0x34}, // #fb4934
	),
	"monokai": hexPalette(
		"monokai",
		[3]int{0x66, 0xd9, 0xef}, // #66d9ef
		[3]int{0xae, 0x81, 0xff}, // #ae81ff
		[3]int{0xa6, 0xe2, 0x2e}, // #a6e22e
		[3]int{0xa6, 0xe2, 0x2e}, // #a6e22e
		[3]int{0xe6, 0xdb, 0x74}, // #e6db74
		[3]int{0xf9, 0x26, 0x72}, // #f92672
	),
	"nord": hexPalette(
		"nord",
		[3]int{0x88, 0xc0, 0xd0}, // #88c0d0
		[3]int{0x81, 0xa1, 0xc1}, // #81a1c1
		[3]int{0x8f, 0xbc, 0xbb}, // #8fbcbb
		[3]int{0xa3, 0xbe, 0x8c}, // #a3be8c
		[3]int{0xeb, 0xcb, 0x8b}, // #ebcb8b
		[3]int{0xbf, 0x61, 0x6a}, // #bf616a
	),
	"rose-pine": hexPalette(
		"rose-pine",
		[3]int{0x31, 0x74, 0x8f}, // #31748f
		[3]int{0xc4, 0xa7, 0xe7}, // #c4a7e7
		[3]int{0x9c, 0xcf, 0xd8}, // #9ccfd8
		[3]int{0x9c, 0xcf, 0xd8}, // #9ccfd8
		[3]int{0xf6, 0xc1, 0x77}, // #f6c177
		[3]int{0xeb, 0x6f, 0x92}, // #eb6f92
	),
	"solarized-dark": hexPalette(
		"solarized-dark",
		[3]int{0x26, 0x8b, 0xd2}, // #268bd2
		[3]int{0x6c, 0x71, 0xc4}, // #6c71c4
		[3]int{0x2a, 0xa1, 0x98}, // #2aa198
		[3]int{0x85, 0x99, 0x00}, // #859900
		[3]int{0xb5, 0x89, 0x00}, // #b58900
		[3]int{0xdc, 0x32, 0x2f}, // #dc322f
	),
	"solarized-light": hexPalette(
		"solarized-light",
		[3]int{0x26, 0x8b, 0xd2}, // #268bd2
		[3]int{0x6c, 0x71, 0xc4}, // #6c71c4
		[3]int{0x2a, 0xa1, 0x98}, // #2aa198
		[3]int{0x85, 0x99, 0x00}, // #859900
		[3]int{0xb5, 0x89, 0x00}, // #b58900
		[3]int{0xdc, 0x32, 0x2f}, // #dc322f
	),
	"tokyo-night": hexPalette(
		"tokyo-night",
		[3]int{0x7a, 0xa2, 0xf7}, // #7aa2f7
		[3]int{0xbb, 0x9a, 0xf7}, // #bb9af7
		[3]int{0x7d, 0xcf, 0xff}, // #7dcfff
		[3]int{0x9e, 0xce, 0x6a}, // #9ece6a
		[3]int{0xe0, 0xaf, 0x68}, // #e0af68
		[3]int{0xf7, 0x76, 0x8e}, // #f7768e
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

// ThemeNames returns all selectable theme names in display order,
// matching Python palette.py native_theme_names().
func ThemeNames() []string {
	out := make([]string, len(quartzThemeOrder))
	copy(out, quartzThemeOrder)
	return out
}

// UsesTerminalPalette reports whether name draws its colours from the
// terminal's own 16-color palette rather than truecolor hex values.
func UsesTerminalPalette(name string) bool {
	key := strings.TrimSpace(strings.ToLower(name))
	return terminalPaletteNames[key]
}

// SwatchANSI returns the colored "■" swatch for the given theme name.
func SwatchANSI(name string) string {
	return StyleText(PaletteForName(name).Accent, "■")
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

// ClipCells truncates a string (preserving ANSI CSI/OSC sequences at 0 cell width)
// to at most maxCells terminal display cells. If clipping cuts off trailing text
// after an ANSI escape sequence was seen, it appends "\x1b[0m" so styles do not bleed.
func ClipCells(s string, maxCells int) string {
	head, _, _ := splitANSICells(s, maxCells)
	return head
}

// splitANSICells splits s at maxCells display columns while treating ANSI escape
// sequences as 0-width. When clipped after an ANSI escape, head ends with "\x1b[0m"
// and clipped is true.
func splitANSICells(s string, maxCells int) (head, tail string, clipped bool) {
	if maxCells <= 0 {
		return "", s, s != ""
	}
	var b strings.Builder
	used := 0
	sawANSI := false
	i := 0
	n := len(s)
	for i < n {
		if s[i] == '\x1b' {
			if loc := ansiEscapeRe.FindStringIndex(s[i:]); loc != nil && loc[0] == 0 {
				b.WriteString(s[i : i+loc[1]])
				sawANSI = true
				i += loc[1]
				continue
			}
		}
		r, size := decodeRuneAt(s, i)
		w := runeWidth(r)
		if used+w > maxCells {
			out := b.String()
			if sawANSI {
				out += ansiReset
			}
			return out, s[i:], true
		}
		b.WriteString(s[i : i+size])
		used += w
		i += size
	}
	return b.String(), "", false
}

func decodeRuneAt(s string, i int) (rune, int) {
	if s[i] < 0x80 {
		return rune(s[i]), 1
	}
	for _, r := range s[i:] {
		return r, len(string(r))
	}
	return 0, 1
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
