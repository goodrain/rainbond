//go:build windows

package mysql

import "sync"

var sqliteInitMu sync.Mutex

func acquireSQLiteInitLock(_ string) (func(), error) {
	sqliteInitMu.Lock()
	return func() {
		sqliteInitMu.Unlock()
	}, nil
}
