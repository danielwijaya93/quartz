package tui

import (
	"io"
	"sync"

	"golang.org/x/sys/unix"
)

const (
	bracketedPasteOn  = "\x1b[?2004h"
	bracketedPasteOff = "\x1b[?2004l"
	kittyKeysOn       = "\x1b[>1u"
	kittyKeysOff      = "\x1b[<u"
	showCursorSeq     = "\x1b[?25h"
)

// TerminalSession manages raw-mode termios state, bracketed paste, and Kitty
// keyboard protocol on a POSIX terminal, restoring everything on Close.
type TerminalSession struct {
	mu      sync.Mutex
	inFD    int
	out     io.Writer
	oldTerm *unix.Termios
	raw     bool
	pasteOn bool
}

// NewTerminalSession constructs a TerminalSession bound to input file
// descriptor inFD and output writer out.
func NewTerminalSession(inFD int, out io.Writer) *TerminalSession {
	return &TerminalSession{
		inFD: inFD,
		out:  out,
	}
}

// Enter switches inFD into raw mode (if it is a TTY) and enables bracketed
// paste and Kitty CSI-u key reporting on out.
func (s *TerminalSession) Enter() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.raw {
		return nil
	}
	if IsTTY(s.inFD) {
		orig, err := unix.IoctlGetTermios(s.inFD, ioctlReadTermios)
		if err != nil {
			return err
		}
		raw := *orig
		raw.Iflag &^= unix.ICRNL | unix.IXON
		raw.Lflag &^= unix.ECHO | unix.ICANON | unix.ISIG | unix.IEXTEN
		raw.Cc[unix.VMIN] = 1
		raw.Cc[unix.VTIME] = 0
		if err := unix.IoctlSetTermios(s.inFD, ioctlWriteTermios, &raw); err != nil {
			return err
		}
		s.oldTerm = orig
		s.raw = true
	}
	if s.out != nil && s.raw {
		_, _ = io.WriteString(s.out, bracketedPasteOn+kittyKeysOn)
		s.pasteOn = true
	}
	return nil
}

// IsRaw reports whether the session currently holds raw terminal state.
func (s *TerminalSession) IsRaw() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.raw
}

// Close unconditionally disables Kitty keys and bracketed paste, shows the
// cursor, and restores the original termios settings. Safe to call multiple times.
func (s *TerminalSession) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()

	if s.out != nil && (s.pasteOn || s.raw) {
		_, _ = io.WriteString(s.out, kittyKeysOff+bracketedPasteOff+showCursorSeq)
		s.pasteOn = false
	} else if s.out != nil {
		_, _ = io.WriteString(s.out, bracketedPasteOff+showCursorSeq)
	}

	var restoreErr error
	if s.oldTerm != nil {
		restoreErr = unix.IoctlSetTermios(s.inFD, ioctlWriteTermios, s.oldTerm)
		s.oldTerm = nil
	}
	s.raw = false
	return restoreErr
}

// TerminalSize returns the terminal size (cols, rows) for fd via TIOCGWINSZ,
// falling back to (80, 24) if unavailable or invalid.
func TerminalSize(fd int) (cols, rows int) {
	ws, err := unix.IoctlGetWinsize(fd, unix.TIOCGWINSZ)
	if err == nil && ws.Col > 0 && ws.Row > 0 {
		return int(ws.Col), int(ws.Row)
	}
	return 80, 24
}

// IsTTY reports whether fd refers to a terminal device.
func IsTTY(fd int) bool {
	_, err := unix.IoctlGetTermios(fd, ioctlReadTermios)
	return err == nil
}
