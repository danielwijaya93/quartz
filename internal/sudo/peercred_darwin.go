//go:build darwin

package sudo

import (
	"errors"
	"net"

	"golang.org/x/sys/unix"
)

const (
	DefaultRunDir    = "/var/run/quartz-sudo"
	DefaultWebRunDir = "/var/run/quartz-sudo-web"
	DefaultExecCWD   = "/var/root"
)

// GetPeerCred returns (pid, uid, gid) of the connected Unix domain socket peer via LOCAL_PEERCRED/LOCAL_PEERPID.
func GetPeerCred(conn net.Conn) (int, uint32, uint32, error) {
	uc, ok := conn.(*net.UnixConn)
	if !ok {
		return 0, 0, 0, errors.New("not a unix socket connection")
	}
	raw, err := uc.SyscallConn()
	if err != nil {
		return 0, 0, 0, err
	}
	var (
		xu      *unix.Xucred
		pid     int
		credErr error
	)
	err = raw.Control(func(fd uintptr) {
		xu, credErr = unix.GetsockoptXucred(int(fd), unix.SOL_LOCAL, unix.LOCAL_PEERCRED)
		if credErr == nil {
			if p, perr := unix.GetsockoptInt(int(fd), unix.SOL_LOCAL, unix.LOCAL_PEERPID); perr == nil {
				pid = p
			}
		}
	})
	if err != nil {
		return 0, 0, 0, err
	}
	if credErr != nil {
		return 0, 0, 0, credErr
	}
	var gid uint32
	if xu.Ngroups > 0 {
		gid = xu.Groups[0]
	}
	return pid, xu.Uid, gid, nil
}
