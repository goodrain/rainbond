package handler_test

import (
	"context"
	"net"
	"path/filepath"
	"testing"
	"time"

	eventpb "github.com/goodrain/rainbond/api/eventlog/entry/grpc/pb"
	"github.com/goodrain/rainbond/api/handler"
	apimodel "github.com/goodrain/rainbond/api/model"
	apiutil "github.com/goodrain/rainbond/api/util"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	mysqldao "github.com/goodrain/rainbond/db/mysql/dao"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type predispatchDeliveryDB struct {
	db.Manager
	database *gorm.DB
}

func (m predispatchDeliveryDB) DB() *gorm.DB { return m.database }
func (m predispatchDeliveryDB) TenantServiceDao() dao.TenantServiceDao {
	return &mysqldao.TenantServicesDaoImpl{DB: m.database}
}
func (m predispatchDeliveryDB) VersionInfoDao() dao.VersionInfoDao {
	return &mysqldao.VersionInfoDaoImpl{DB: m.database}
}
func (m predispatchDeliveryDB) ServiceEventDao() dao.EventDao {
	return &mysqldao.EventDaoImpl{DB: m.database}
}

// capability_id: rainbond.vm-build.durable-predispatch-event
func TestAPIVMPredispatchFailurePersistsWithoutEventDelivery(t *testing.T) {
	testAPIVMPredispatchFailureDelivery(t, nil, nil)
}

type unavailableAPIEventStream struct{ opened chan struct{} }

func (s unavailableAPIEventStream) Log(eventpb.EventLog_LogServer) error {
	select {
	case s.opened <- struct{}{}:
	default:
	}
	return status.Error(codes.Unavailable, "test event stream disconnected before callback")
}

func TestAPIVMPredispatchFailurePersistsWithDisconnectedEventStream(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer()
	opened := make(chan struct{}, 1)
	eventpb.RegisterEventLogServer(server, unavailableAPIEventStream{opened: opened})
	go server.Serve(listener)
	t.Cleanup(func() { server.Stop(); listener.Close() })
	testAPIVMPredispatchFailureDelivery(t, []string{listener.Addr().String()}, opened)
}

func testAPIVMPredispatchFailureDelivery(t *testing.T, eventServers []string, opened <-chan struct{}) {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "api-predispatch.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	database.LogMode(false)
	if err := database.AutoMigrate(&dbmodel.TenantServices{}, &dbmodel.ServiceEvent{}, &dbmodel.VersionInfo{},
		&dbmodel.CleanupStorage{}, &dbmodel.CleanupOperation{}, &dbmodel.KeyValue{}).Error; err != nil {
		t.Fatal(err)
	}
	previousDB, previousEvents := db.GetManager(), event.GetManager()
	db.SetTestManager(predispatchDeliveryDB{database: database})
	servers := configs.Default().ServerConfig.EventLogServers
	configs.Default().ServerConfig.EventLogServers = eventServers
	// Use the same initialization as cmd/api. An unavailable delivery channel
	// or rejected real gRPC stream must not own the terminal database state.
	if err := component.Event()(context.Background()); err != nil {
		t.Fatal(err)
	}
	if opened != nil {
		select {
		case <-opened:
		case <-time.After(5 * time.Second):
			t.Fatal("real event client did not open its stream")
		}
	}
	t.Cleanup(func() {
		event.CloseManager()
		event.NewTestManager(previousEvents)
		configs.Default().ServerConfig.EventLogServers = servers
		db.SetTestManager(previousDB)
	})
	if err := database.Create(&dbmodel.TenantServices{ServiceID: "task-vm", TenantID: "tenant", ExtendMethod: "vm"}).Error; err != nil {
		t.Fatal(err)
	}
	current, err := apiutil.CreateEvent("service", "build-service", "task-vm", "tenant", "{}", "tester", "", "", dbmodel.ASYNEVENTTYPE)
	if err != nil {
		t.Fatal(err)
	}
	historical := dbmodel.ServiceEvent{EventID: "historical-checking", ServiceID: "task-vm", Target: "service",
		TargetID: "task-vm", OptType: "build-service", Status: "checking", SynType: dbmodel.ASYNEVENTTYPE}
	if err := database.Create(&historical).Error; err != nil {
		t.Fatal(err)
	}
	request := &apimodel.ComponentBuildReq{ComponentOpGeneralReq: apimodel.ComponentOpGeneralReq{
		ServiceID: "task-vm", EventID: current.EventID}, Kind: apimodel.FromVMBuildKing, Arch: "amd64"}
	result, err := (&handler.OperationHandler{}).Build(request)
	if err != nil || result.Status != apimodel.BatchOpResultItemStatusFailure {
		t.Fatalf("expected definite predispatch rejection: %v, %#v", err, result)
	}
	var stored dbmodel.ServiceEvent
	if err := database.Where("ID = ?", current.ID).Take(&stored).Error; err != nil {
		t.Fatal(err)
	}
	if stored.Status != "failure" || stored.FinalStatus != "complete" || stored.EndTime == "" ||
		stored.Message != "VM build request failed before dispatch" {
		t.Fatalf("API event still depends on asynchronous log delivery: %#v", stored)
	}
	var version dbmodel.VersionInfo
	if err := database.Where("event_id = ? AND service_id = ?", current.EventID, "task-vm").Take(&version).Error; err != nil {
		t.Fatal(err)
	}
	if version.BuildVersion != request.DeployVersion || version.FinalStatus != "failure" {
		t.Fatalf("wrong attempt version: %#v", version)
	}
	var unchanged dbmodel.ServiceEvent
	if err := database.Where("ID = ?", historical.ID).Take(&unchanged).Error; err != nil || unchanged.Status != "checking" || unchanged.FinalStatus != "" {
		t.Fatalf("historical event changed: %v, %#v", err, unchanged)
	}
}
