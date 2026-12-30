package mysql

import (
	"fmt"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/goodrain/rainbond/db/config"
	"github.com/goodrain/rainbond/db/model"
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

// Verifies that standalone SQLite does not pin MaxOpenConns=1 (which deadlocks
// concurrent reads and any transaction that issues a pool read) and that
// concurrent read-then-write transactions serialize cleanly via busy_timeout.
func TestSQLiteConcurrentTransactionsAndReadsDoNotDeadlock(t *testing.T) {
	sqlitePath := filepath.Join(t.TempDir(), "region.sqlite3")
	t.Setenv("SQLITE_DB_PATH", sqlitePath)

	mgr, err := CreateManager(config.Config{DBType: "sqlite"})
	if err != nil {
		t.Fatalf("CreateManager failed: %v", err)
	}
	defer mgr.CloseManager()

	// 1. An open write transaction must NOT block ordinary reads on the pool.
	tx := mgr.Begin()
	if tx.Error != nil {
		t.Fatalf("begin tx: %v", tx.Error)
	}
	readDone := make(chan error, 1)
	go func() {
		_, readErr := mgr.TenantServicesPortDao().GetPortsByServiceID("svc-open-tx")
		readDone <- readErr
	}()
	select {
	case readErr := <-readDone:
		if readErr != nil {
			tx.Rollback()
			t.Fatalf("ordinary read while tx is open failed: %v", readErr)
		}
	case <-time.After(3 * time.Second):
		tx.Rollback()
		t.Fatal("ordinary read deadlocked while another transaction was open")
	}
	tx.Rollback()

	// 2. Multiple concurrent read-then-write transactions + concurrent reads
	// must all complete without SQLITE_BUSY or pool starvation.
	const writerCount = 4
	const readerCount = 4
	const iterations = 10

	var wg sync.WaitGroup
	errs := make(chan error, (writerCount+readerCount)*iterations)

	for w := 0; w < writerCount; w++ {
		wg.Add(1)
		go func(workerID int) {
			defer wg.Done()
			for i := 0; i < iterations; i++ {
				wtx := mgr.Begin()
				if wtx.Error != nil {
					errs <- fmt.Errorf("writer %d iter %d begin: %w", workerID, i, wtx.Error)
					return
				}
				serviceID := fmt.Sprintf("svc-%d", workerID)
				portNum := 8000 + workerID*100 + i
				if _, qErr := mgr.TenantServicesPortDaoTransactions(wtx).GetByTenantAndName("tenant-1", fmt.Sprintf("k8s-svc-%d-%d", workerID, i)); qErr != nil && qErr.Error() != "record not found" {
					wtx.Rollback()
					errs <- fmt.Errorf("writer %d iter %d query: %w", workerID, i, qErr)
					return
				}
				inner, outer := true, false
				rec := &model.TenantServicesPort{
					TenantID:       "tenant-1",
					ServiceID:      serviceID,
					ContainerPort:  portNum,
					MappingPort:    portNum,
					Protocol:       "http",
					PortAlias:      fmt.Sprintf("P%d_%d", workerID, i),
					K8sServiceName: fmt.Sprintf("k8s-svc-%d-%d", workerID, i),
					IsInnerService: &inner,
					IsOuterService: &outer,
				}
				if addErr := mgr.TenantServicesPortDaoTransactions(wtx).AddModel(rec); addErr != nil {
					wtx.Rollback()
					errs <- fmt.Errorf("writer %d iter %d add: %w", workerID, i, addErr)
					return
				}
				if commitErr := wtx.Commit().Error; commitErr != nil {
					wtx.Rollback()
					errs <- fmt.Errorf("writer %d iter %d commit: %w", workerID, i, commitErr)
					return
				}
			}
		}(w)
	}

	for r := 0; r < readerCount; r++ {
		wg.Add(1)
		go func(readerID int) {
			defer wg.Done()
			for i := 0; i < iterations*2; i++ {
				if _, rErr := mgr.TenantServicesPortDao().GetPortsByServiceID(fmt.Sprintf("svc-%d", readerID%writerCount)); rErr != nil {
					errs <- fmt.Errorf("reader %d iter %d: %w", readerID, i, rErr)
					return
				}
			}
		}(r)
	}

	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("concurrent SQLite transactions and reads timed out (possible deadlock)")
	}
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent SQLite operation failed: %v", err)
	}
}
