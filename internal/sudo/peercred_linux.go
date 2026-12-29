//go:build linux || android

package sudo

import (
	"errors"
	"net"
	"syscall"
)

const (
	DefaultRunDir    = "/run/quartz-sudo"
	DefaultWebRunDir = "/run/quartz-sudo-web"
	DefaultExecCWD   = "/root"
)

// GetPeerCred returns (pid, uid, gid) of the connected Unix domain socket peer via SO_PEERCRED.
func GetPeerCred(conn net.Conn) (int, uint32, uint32, error) {
	uc, ok := conn.(*net.UnixConn)
	if !ok {
		return 0, 0, 0, errors.New("not a unix socket connection")
	}
	raw, err := uc.SyscallConn()
	if err != nil {
		return 0, 0, 0, err
	}
	var ucred *syscall.Ucred
	var credErr error
	err = raw.Control(func(fd uintptr) {
		ucred, credErr = syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
	})
	if err != nil {
		return 0, 0, 0, err
	}
	if credErr != nil {
		return 0, 0, 0, credErr
	}
	return int(ucred.Pid), ucred.Uid, ucred.Gid, nil
}
