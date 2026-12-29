//go:build darwin

package mailboxproxy

import (
	"fmt"
	"net"

	"golang.org/x/sys/unix"
)

// PeerUID returns the UID of the peer process on a Unix domain socket via LOCAL_PEERCRED.
func PeerUID(conn net.Conn) (int, error) {
	uc, ok := conn.(*net.UnixConn)
	if !ok {
		return -1, fmt.Errorf("connection is not a Unix socket (%T)", conn)
	}
	raw, err := uc.SyscallConn()
	if err != nil {
		return -1, err
	}
	var (
		xu      *unix.Xucred
		sockErr error
	)
	if err := raw.Control(func(fd uintptr) {
		xu, sockErr = unix.GetsockoptXucred(int(fd), unix.SOL_LOCAL, unix.LOCAL_PEERCRED)
	}); err != nil {
		return -1, err
	}
	if sockErr != nil {
		return -1, sockErr
	}
	return int(xu.Uid), nil
}
