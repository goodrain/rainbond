package handler

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	mqclient "github.com/goodrain/rainbond/mq/client"
	workerclient "github.com/goodrain/rainbond/worker/client"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

type vmPredispatchManager struct {
	db.Manager
	versions *vmPredispatchVersions
	services *vmPredispatchServices
	events   *vmPredispatchEventDAO
}

func (m vmPredispatchManager) VersionInfoDao() dao.VersionInfoDao     { return m.versions }
func (m vmPredispatchManager) TenantServiceDao() dao.TenantServiceDao { return m.services }
func (m vmPredispatchManager) ServiceEventDao() dao.EventDao          { return m.events }
func (m vmPredispatchManager) TenantServiceLabelDao() dao.TenantServiceLabelDao {
	return vmPredispatchLabels{}
}

type vmPredispatchLabels struct{ dao.TenantServiceLabelDao }

func (vmPredispatchLabels) GetLabelByNodeSelectorKey(string, string) (*dbmodel.TenantServiceLable, error) {
	return nil, nil
}

type vmPredispatchServices struct{ dao.TenantServiceDao }

func (*vmPredispatchServices) GetServiceByID(sid string) (*dbmodel.TenantServices, error) {
	return &dbmodel.TenantServices{ServiceID: sid, TenantID: "tenant", ExtendMethod: "vm"}, nil
}

type vmPredispatchVersions struct {
	dao.VersionInfoDao
	inserted     []dbmodel.VersionInfo
	updates      []dbmodel.VersionInfo
	updateErrors []error
	addError     error
	database     *gorm.DB
}

func (d *vmPredispatchVersions) AddModel(value dbmodel.Interface) error {
	if d.addError != nil {
		return d.addError
	}
	v := value.(*dbmodel.VersionInfo)
	v.ID = 71
	if d.database != nil {
		if err := d.database.Create(v).Error; err != nil {
			return err
		}
	}
	d.inserted = append(d.inserted, *v)
	return nil
}
func (d *vmPredispatchVersions) UpdateModel(value dbmodel.Interface) error {
	d.updates = append(d.updates, *value.(*dbmodel.VersionInfo))
	if len(d.updateErrors) >= len(d.updates) && d.updateErrors[len(d.updates)-1] != nil {
		return d.updateErrors[len(d.updates)-1]
	}
	if d.database != nil {
		return d.database.Save(value).Error
	}
	return nil
}

type vmPredispatchEventDAO struct {
	dao.EventDao
	err error
}

func (d *vmPredispatchEventDAO) FinalizeVMPredispatchFailure(dbmodel.VersionInfo, string, time.Time) error {
	return d.err
}

type vmPredispatchQueue struct {
	mqclient.MQClient
	calls     int
	sendError error
}

func (q *vmPredispatchQueue) SendBuilderTopic(mqclient.TaskStruct) error {
	q.calls++
	return q.sendError
}

type vmPredispatchEvents struct {
	event.Manager
	records  chan []byte
	released int
	ids      []string
	persist  *vmPredispatchEventDAO
}

func (m *vmPredispatchEvents) GetLogger(id string) event.Logger {
	m.ids = append(m.ids, id)
	return event.NewLogger(id, m.records)
}
func (m *vmPredispatchEvents) ReleaseLogger(event.Logger) { m.released++ }
func fixtureVMPredispatch(t *testing.T) (*OperationHandler, *vmPredispatchVersions, *vmPredispatchQueue, *vmPredispatchEvents) {
	t.Helper()
	d := &vmPredispatchVersions{}
	q := &vmPredispatchQueue{}
	e := &vmPredispatchEvents{records: make(chan []byte, 10), persist: &vmPredispatchEventDAO{}}
	oldDB, oldEvents := db.GetManager(), event.GetManager()
	db.SetTestManager(vmPredispatchManager{versions: d, services: &vmPredispatchServices{}, events: e.persist})
	event.NewTestManager(e)
	t.Cleanup(func() { db.SetTestManager(oldDB); event.NewTestManager(oldEvents) })
	return &OperationHandler{mqCli: q}, d, q, e
}
func requestVMPredispatch(image string) *apimodel.ComponentBuildReq {
	return &apimodel.ComponentBuildReq{ComponentOpGeneralReq: apimodel.ComponentOpGeneralReq{ServiceID: "task-vm", EventID: "new-event"}, Kind: apimodel.FromVMBuildKing, Arch: "amd64", ImageInfo: apimodel.BuildImageInfo{ImageURL: image}}
}
func assertVMPredispatchFailure(t *testing.T, d *vmPredispatchVersions, q *vmPredispatchQueue, e *vmPredispatchEvents, r *apimodel.ComponentBuildReq) {
	t.Helper()
	if q.calls != 0 {
		t.Fatal("pre-dispatch failure reached queue")
	}
	if len(d.inserted) != 1 || len(d.updates) == 0 {
		t.Fatal("missing exact attempt version finalization")
	}
	v := d.updates[len(d.updates)-1]
	if v.ID != 71 || v.EventID != r.EventID || v.ServiceID != r.ServiceID || v.BuildVersion != r.DeployVersion || v.FinalStatus != "failure" || v.FinishTime.IsZero() {
		t.Fatalf("wrong version finalization: %#v", v)
	}
	if len(e.records) != 1 || len(e.ids) != 1 || e.ids[0] != r.EventID || e.released != 1 {
		t.Fatal("normal failure logger not scoped/released")
	}
	var callback map[string]string
	if err := json.Unmarshal(<-e.records, &callback); err != nil {
		t.Fatal(err)
	}
	if callback["event_id"] != r.EventID || callback["step"] != "callback" || callback["status"] != "failure" {
		t.Fatal("missing normal failure callback")
	}
	if strings.Contains(callback["message"], "sensitive-detail") || strings.Contains(callback["message"], r.ImageInfo.VMImageSource) && r.ImageInfo.VMImageSource != "" {
		t.Fatal("raw input or database error leaked to callback")
	}
}

// capability_id: rainbond.vm-build.definite-predispatch-failure
func TestVMMissingImageFinalizesExactAttemptBeforeDispatch(t *testing.T) {
	for _, wrapped := range []bool{false, true} {
		t.Run(map[bool]string{false: "shared build", true: "single wrapper"}[wrapped], func(t *testing.T) {
			h, d, q, e := fixtureVMPredispatch(t)
			r := requestVMPredispatch("")
			if wrapped {
				result, err := h.Build(r)
				if err != nil || result.Status != apimodel.BatchOpResultItemStatusFailure || result.ErrMsg == "" {
					t.Fatal("single per-item failure changed")
				}
			} else if err := h.build(r); err == nil {
				t.Fatal("missing image accepted")
			}
			assertVMPredispatchFailure(t, d, q, e, r)
		})
	}
}
func TestVMMetadataUpdateFailureStopsDispatchAndClosesAttempt(t *testing.T) {
	h, d, q, e := fixtureVMPredispatch(t)
	cause := errors.New("sensitive-detail metadata write failed")
	d.updateErrors = []error{cause, nil}
	r := requestVMPredispatch("registry.example/task:vm")
	r.ImageInfo.VMImageSource = "/task/upload/source.vmdk"
	err := h.build(r)
	if !errors.Is(err, cause) {
		t.Fatal("initial metadata error chain was lost", err)
	}
	assertVMPredispatchFailure(t, d, q, e, r)
	if len(d.updates) != 2 || d.updates[1].ImageName != d.inserted[0].ImageName {
		t.Fatal("failed metadata was persisted again instead of original inserted version")
	}
}
func TestVMFailureFinalizationReportsUnconfirmedPersistence(t *testing.T) {
	h, d, q, e := fixtureVMPredispatch(t)
	initial := errors.New("metadata unavailable")
	record := errors.New("finalization unavailable")
	d.updateErrors = []error{initial, record}
	r := requestVMPredispatch("registry.example/task:vm")
	err := h.build(r)
	if !errors.Is(err, initial) || !errors.Is(err, record) {
		t.Fatal("failed finalization hid an error cause", err)
	}
	assertVMPredispatchFailure(t, d, q, e, r)
	if !strings.Contains(err.Error(), "record") {
		t.Fatal("failure persistence not reported as unconfirmed")
	}
}

func TestVMEventFinalizationFailurePreservesCausesWithoutUnsafeCallback(t *testing.T) {
	h, d, q, e := fixtureVMPredispatch(t)
	metadata := errors.New("metadata write failed")
	versionWrite := errors.New("version finalization failed")
	eventWrite := errors.New("event finalization failed")
	d.updateErrors = []error{metadata, versionWrite}
	e.persist.err = eventWrite
	err := h.build(requestVMPredispatch("registry.example/task:vm"))
	if !errors.Is(err, metadata) || !errors.Is(err, versionWrite) || !errors.Is(err, eventWrite) {
		t.Fatalf("lost an unconfirmed persistence cause: %v", err)
	}
	if q.calls != 0 || len(e.records) != 0 || len(e.ids) != 0 {
		t.Fatal("unconfirmed or foreign event reached queue or asynchronous callback")
	}
}
func TestVMQueueUnknownAndNormalBuildDoNotFinalizeLocally(t *testing.T) {
	for _, sendErr := range []error{nil, context.DeadlineExceeded} {
		t.Run(map[bool]string{true: "unknown queue", false: "accepted queue"}[sendErr != nil], func(t *testing.T) {
			h, d, q, e := fixtureVMPredispatch(t)
			q.sendError = sendErr
			r := requestVMPredispatch("registry.example/task:vm")
			err := h.build(r)
			if !errors.Is(err, sendErr) {
				t.Fatal("queue result changed", err)
			}
			if q.calls != 1 || len(d.updates) != 1 || d.updates[0].FinalStatus != "" || len(e.records) != 0 {
				t.Fatal("queue acceptance/unknown was incorrectly finalized or replayed")
			}
		})
	}
}
func TestNonVMAndVersionInsertFailureKeepExistingPath(t *testing.T) {
	t.Run("container missing image", func(t *testing.T) {
		h, d, q, e := fixtureVMPredispatch(t)
		r := requestVMPredispatch("")
		r.Kind = apimodel.FromImageBuildKing
		if h.build(r) == nil {
			t.Fatal("missing container image accepted")
		}
		if q.calls != 0 || len(d.updates) != 0 || len(e.records) != 0 {
			t.Fatal("container path entered VM finalization")
		}
	})
	t.Run("version not inserted", func(t *testing.T) {
		h, d, q, e := fixtureVMPredispatch(t)
		d.addError = errors.New("version unavailable")
		if h.build(requestVMPredispatch("")) == nil {
			t.Fatal("insert failure accepted")
		}
		if q.calls != 0 || len(d.updates) != 0 || len(e.records) != 0 {
			t.Fatal("uninserted version was finalized")
		}
	})
}

type vmPredispatchBatchManager struct {
	vmBatchStopManager
	versions *vmPredispatchVersions
}

func (m vmPredispatchBatchManager) VersionInfoDao() dao.VersionInfoDao { return m.versions }
func (m vmPredispatchBatchManager) TenantServiceLabelDao() dao.TenantServiceLabelDao {
	return vmPredispatchLabels{}
}
func TestVMBatchMissingImageReturnsFailureAndNormalCallback(t *testing.T) {
	_, d, q, e := fixtureVMPredispatch(t)
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "batch.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	database.LogMode(false)
	if err := database.AutoMigrate(&dbmodel.TenantServices{}, &dbmodel.ServiceEvent{}, &dbmodel.TenantServiceRelation{}, &dbmodel.VersionInfo{}).Error; err != nil {
		t.Fatal(err)
	}
	d.database = database
	if err := database.Create(&dbmodel.TenantServices{ServiceID: "task-vm", TenantID: "tenant", ExtendMethod: "vm"}).Error; err != nil {
		t.Fatal(err)
	}
	db.SetTestManager(vmPredispatchBatchManager{vmBatchStopManager: vmBatchStopManager{database: database}, versions: d})
	batch := &BatchOperationHandler{operationHandler: &OperationHandler{mqCli: q}, statusCli: &workerclient.AppRuntimeSyncClient{AppRuntimeSyncClient: vmBatchResourceClient{}}}
	r := requestVMPredispatch("")
	result, err := batch.Build(context.Background(), &dbmodel.Tenants{UUID: "tenant", LimitMemory: 65536}, "tester", apimodel.BatchOpRequesters{r})
	if err != nil || len(result) != 1 || result[0].Status != apimodel.BatchOpResultItemStatusFailure || result[0].ErrMsg == "" {
		t.Fatal("batch per-item failure contract changed", err, result)
	}
	assertVMPredispatchFailure(t, d, q, e, r)
	var ev dbmodel.ServiceEvent
	if err := database.Where("event_id = ?", r.EventID).Take(&ev).Error; err != nil {
		t.Fatal(err)
	}
	if ev.Status != "failure" || ev.FinalStatus != "complete" || ev.EndTime == "" || ev.Message != "VM build request failed before dispatch" {
		t.Fatal("batch predispatch rejection was not durably finalized")
	}
}
