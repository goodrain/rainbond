package mysql

import (
	"path/filepath"
	"sync"
	"testing"

	"github.com/goodrain/rainbond/db/config"
)

// Simulates rbd-api, rbd-worker and rbd-chaos starting simultaneously on the
// same standalone SQLite database during an in-place upgrade.
func TestSQLiteConcurrentManagerStartupAvoidsLockFailure(t *testing.T) {
	sqlitePath := filepath.Join(t.TempDir(), "region.sqlite3")
	t.Setenv("SQLITE_DB_PATH", sqlitePath)

	const workers = 3
	var wg sync.WaitGroup
	errs := make(chan error, workers)
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			mgr, err := CreateManager(config.Config{DBType: "sqlite"})
			if err != nil {
				errs <- err
				return
			}
			_ = mgr.CloseManager()
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent SQLite startup failed: %v", err)
	}
}
