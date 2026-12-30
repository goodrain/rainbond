//go:build !windows

package mysql

import (
	"os"
	"sync"
	"syscall"
)

var sqliteInitMu sync.Mutex

// acquireSQLiteInitLock serializes standalone SQLite schema initialization across
// both goroutines and sibling processes (rbd-api, rbd-worker, rbd-chaos) that
// start concurrently against the same /db/region.sqlite3 file during upgrades.
func acquireSQLiteInitLock(dbPath string) (func(), error) {
	sqliteInitMu.Lock()
	f, err := os.OpenFile(dbPath+".init.lock", os.O_CREATE|os.O_RDWR, 0666)
	if err != nil {
		sqliteInitMu.Unlock()
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		_ = f.Close()
		sqliteInitMu.Unlock()
		return nil, err
	}
	return func() {
		_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		_ = f.Close()
		sqliteInitMu.Unlock()
	}, nil
}
