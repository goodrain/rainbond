package health

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/goodrain/rainbond/db"
	"github.com/jinzhu/gorm"
)

type healthDBManager struct {
	db.Manager
	database *gorm.DB
}

func (m *healthDBManager) DB() *gorm.DB { return m.database }

func installHealthDB(t *testing.T) sqlmock.Sqlmock {
	t.Helper()
	previous := db.GetManager()
	raw, mock, err := sqlmock.New(sqlmock.MonitorPingsOption(true))
	if err != nil {
		t.Fatal(err)
	}
	mock.ExpectPing()
	database, err := gorm.Open("mysql", raw)
	if err != nil {
		t.Fatal(err)
	}
	db.SetTestManager(&healthDBManager{database: database})
	t.Cleanup(func() {
		db.SetTestManager(previous)
		if err := mock.ExpectationsWereMet(); err != nil {
			t.Error(err)
		}
		raw.Close()
	})
	return mock
}

// capability_id: rainbond.platform.database-readiness
func TestLivenessDoesNotRequireDatabase(t *testing.T) {
	previous := db.GetManager()
	db.SetTestManager(nil)
	t.Cleanup(func() { db.SetTestManager(previous) })
	response := httptest.NewRecorder()
	Liveness(response, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if response.Code != http.StatusOK || response.Body.String() != "ok" {
		t.Fatalf("liveness depends on database: %d %s", response.Code, response.Body.String())
	}
}

// capability_id: rainbond.platform.database-readiness
func TestReadinessRejectsUnavailableDatabaseWithoutLeakingError(t *testing.T) {
	mock := installHealthDB(t)
	mock.ExpectPing().WillReturnError(errors.New("database unavailable: $DB_PASSWORD"))
	called := false
	response := httptest.NewRecorder()
	WithDatabase(func(http.ResponseWriter, *http.Request) { called = true })(response, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if response.Code != http.StatusServiceUnavailable || called {
		t.Fatalf("unavailable database reached downstream handler: status=%d called=%v", response.Code, called)
	}
	if strings.Contains(response.Body.String(), "$DB_PASSWORD") {
		t.Fatal("readiness leaked an internal database error")
	}
}

// capability_id: rainbond.platform.database-readiness
func TestReadinessRecoversWhenDatabaseReturns(t *testing.T) {
	mock := installHealthDB(t)
	mock.ExpectPing().WillReturnError(errors.New("database unavailable"))
	mock.ExpectPing()
	for _, expected := range []int{http.StatusServiceUnavailable, http.StatusOK} {
		response := httptest.NewRecorder()
		Readiness(response, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		if response.Code != expected {
			t.Fatalf("readiness failed to recover: got %d, want %d", response.Code, expected)
		}
	}
}

// capability_id: rainbond.platform.database-readiness
func TestDatabaseProbeHonorsRequestDeadline(t *testing.T) {
	mock := installHealthDB(t)
	mock.ExpectPing().WillDelayFor(time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	response := httptest.NewRecorder()
	started := time.Now()
	Readiness(response, httptest.NewRequest(http.MethodGet, "/readyz", nil).WithContext(ctx))
	if response.Code != http.StatusServiceUnavailable || time.Since(started) > 500*time.Millisecond {
		t.Fatal("database probe exceeded the caller deadline")
	}
}

// capability_id: rainbond.platform.database-readiness
func TestReadinessHandlesUninitializedDatabase(t *testing.T) {
	previous := db.GetManager()
	t.Cleanup(func() { db.SetTestManager(previous) })
	for _, manager := range []db.Manager{nil, &healthDBManager{}} {
		db.SetTestManager(manager)
		response := httptest.NewRecorder()
		Readiness(response, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		if response.Code != http.StatusServiceUnavailable {
			t.Fatal("uninitialized database reported ready")
		}
	}
}
