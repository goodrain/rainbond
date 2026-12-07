package monitor

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	mqclient "github.com/goodrain/rainbond/mq/client"
	mqcomponent "github.com/goodrain/rainbond/pkg/component/mq"
	"github.com/jinzhu/gorm"
	"google.golang.org/grpc"
)

type monitorHealthDB struct {
	db.Manager
	database *gorm.DB
}

func (m *monitorHealthDB) DB() *gorm.DB { return m.database }

type monitorHealthMQ struct{ pb.TaskQueueClient }

func (m *monitorHealthMQ) Enqueue(context.Context, *pb.EnqueueRequest, ...grpc.CallOption) (*pb.TaskReply, error) {
	return &pb.TaskReply{}, nil
}

func (m *monitorHealthMQ) Dequeue(context.Context, *pb.DequeueRequest, ...grpc.CallOption) (*pb.TaskMessage, error) {
	return &pb.TaskMessage{TaskBody: []byte("healthy")}, nil
}

func (m *monitorHealthMQ) SendBuilderTopic(mqclient.TaskStruct) error { return nil }
func (m *monitorHealthMQ) Close()                                     {}

// capability_id: rainbond.platform.database-readiness
func TestWorkerHealthRoutesSeparateProcessAndDatabase(t *testing.T) {
	previous := db.GetManager()
	db.SetTestManager(nil)
	t.Cleanup(func() { db.SetTestManager(previous) })
	mux := http.NewServeMux()
	registerHealthRoutes(mux)
	for path, expected := range map[string]int{"/worker/healthz": http.StatusOK, "/worker/readyz": http.StatusServiceUnavailable} {
		response := httptest.NewRecorder()
		mux.ServeHTTP(response, httptest.NewRequest(http.MethodGet, path, nil))
		if response.Code != expected {
			t.Errorf("%s returned %d, want %d", path, response.Code, expected)
		}
	}
}

// capability_id: rainbond.platform.database-readiness
func TestWorkerReadinessStillRequiresMQAfterDatabaseRecovery(t *testing.T) {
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
	db.SetTestManager(&monitorHealthDB{database: database})
	component := mqcomponent.Default()
	if component == nil {
		component = mqcomponent.New()
	}
	previousMQ := component.MqClient
	t.Cleanup(func() {
		db.SetTestManager(previous)
		component.MqClient = previousMQ
		if err := mock.ExpectationsWereMet(); err != nil {
			t.Error(err)
		}
		raw.Close()
	})
	mux := http.NewServeMux()
	registerHealthRoutes(mux)
	for _, healthy := range []bool{false, true} {
		component.MqClient = nil
		expected := http.StatusServiceUnavailable
		if healthy {
			component.MqClient = &monitorHealthMQ{}
			expected = http.StatusOK
		}
		mock.ExpectPing()
		response := httptest.NewRecorder()
		mux.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/worker/readyz", nil))
		if response.Code != expected {
			t.Fatalf("MQ healthy=%v: got %d, want %d", healthy, response.Code, expected)
		}
	}
}
