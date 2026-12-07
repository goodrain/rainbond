package exector

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	eventconf "github.com/goodrain/rainbond/api/eventlog/conf"
	eventstore "github.com/goodrain/rainbond/api/eventlog/store"

	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	mysqldao "github.com/goodrain/rainbond/db/mysql/dao"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	mqclient "github.com/goodrain/rainbond/mq/client"
	guard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/goodrain/rainbond/pkg/component/storage"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
	"github.com/sirupsen/logrus"
)

type existingVMState struct {
	database           *gorm.DB
	order              []string
	successWrites      int
	failStore          bool
	failActivation     bool
	activeProducerSeen bool
	dispatched         int
	sendError          error
	eventWrites        chan string
	records            chan []byte
}

type existingVMDB struct {
	db.Manager
	state *existingVMState
}

func (m existingVMDB) DB() *gorm.DB { return m.state.database }
func (m existingVMDB) VersionInfoDao() dao.VersionInfoDao {
	return m.VersionInfoDaoTransactions(m.DB())
}
func (m existingVMDB) VersionInfoDaoTransactions(tx *gorm.DB) dao.VersionInfoDao {
	return &existingVMVersions{VersionInfoDao: &mysqldao.VersionInfoDaoImpl{DB: tx}, state: m.state}
}
func (m existingVMDB) TenantServiceDao() dao.TenantServiceDao {
	return m.TenantServiceDaoTransactions(m.DB())
}
func (m existingVMDB) TenantServiceDaoTransactions(tx *gorm.DB) dao.TenantServiceDao {
	return &existingVMServices{TenantServiceDao: &mysqldao.TenantServicesDaoImpl{DB: tx}, state: m.state}
}
func (m existingVMDB) ServiceEventDao() dao.EventDao {
	return &existingVMEvents{EventDao: &mysqldao.EventDaoImpl{DB: m.DB()}, state: m.state}
}

type existingVMEvents struct {
	dao.EventDao
	state *existingVMState
}

func (d *existingVMEvents) UpdateModel(value model.Interface) error {
	err := d.EventDao.UpdateModel(value)
	d.state.eventWrites <- value.(*model.ServiceEvent).EventID
	return err
}

type existingVMVersions struct {
	dao.VersionInfoDao
	state *existingVMState
}

func (d *existingVMVersions) UpdateModel(value model.Interface) error {
	version := value.(*model.VersionInfo)
	d.state.order = append(d.state.order, "version:"+version.FinalStatus)
	if version.FinalStatus == "success" {
		d.state.successWrites++
		var operation model.CleanupOperation
		if d.state.database.Where("owner = ? AND state = ?", "native-vm-builder", "active").Take(&operation).Error == nil {
			d.state.activeProducerSeen = true
		}
		if d.state.failStore {
			return errors.New("test persistence unavailable")
		}
	}
	return d.VersionInfoDao.UpdateModel(value)
}

type existingVMServices struct {
	dao.TenantServiceDao
	state *existingVMState
}

func (d *existingVMServices) UpdateDeployVersion(sid, version string) error {
	d.state.order = append(d.state.order, "activate")
	if d.state.failActivation {
		return errors.New("retired version")
	}
	return d.TenantServiceDao.UpdateDeployVersion(sid, version)
}

type existingVMQueue struct {
	mqclient.MQClient
	state *existingVMState
}

func (q existingVMQueue) SendBuilderTopic(task mqclient.TaskStruct) error {
	q.state.order = append(q.state.order, "dispatch")
	q.state.dispatched++
	if task.Topic != mqclient.WorkerTopic || task.TaskType != "rolling_upgrade" {
		return errors.New("unexpected task")
	}
	return q.state.sendError
}

type existingVMLogs struct {
	stubEventManager
	records chan []byte
}

func (m existingVMLogs) GetLogger(id string) event.Logger { return event.NewLogger(id, m.records) }

type existingVMFixture struct {
	state    *existingVMState
	executor *exectorManager
	task     *pb.TaskMessage
	source   model.VersionInfo
	own      model.VersionInfo
	store    guard.StoreIdentity
}

func fixtureExistingVM(t *testing.T, image string) *existingVMFixture {
	t.Helper()
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "existing.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	if err := database.AutoMigrate(&model.CleanupStorage{}, &model.CleanupOperation{}, &model.KeyValue{}, &model.VersionInfo{}, &model.TenantServices{}, &model.ServiceEvent{}).Error; err != nil {
		t.Fatal(err)
	}
	state := &existingVMState{database: database, records: make(chan []byte, 50), eventWrites: make(chan string, 50)}
	oldDB, oldEvents, oldDomain := db.GetManager(), event.GetManager(), builder.REGISTRYDOMAIN
	db.SetTestManager(existingVMDB{state: state})
	event.NewTestManager(&existingVMLogs{records: state.records})
	builder.REGISTRYDOMAIN = "goodrain.me"
	t.Cleanup(func() {
		db.SetTestManager(oldDB)
		event.NewTestManager(oldEvents)
		builder.REGISTRYDOMAIN = oldDomain
		database.Close()
	})
	store, err := guard.ProvisionRegistryStorage(database, "owned-volume", "/registry")
	if err != nil {
		t.Fatal(err)
	}
	if err := database.Model(&model.CleanupStorage{}).Where("storage_id = ?", store.StorageID).Update("mode", "ready").Error; err != nil {
		t.Fatal(err)
	}
	source := model.VersionInfo{ServiceID: "source-vm", EventID: "source-event", BuildVersion: "source-build", ImageName: image, DeliveredType: "image", DeliveredPath: "goodrain.me/team:source", RepoURL: "https://fixture.invalid/source.qcow2", FinalStatus: "success"}
	own := model.VersionInfo{ServiceID: "own-vm", EventID: "own-event", BuildVersion: "own-build", ImageName: image, Kind: "build_from_vm", FinishTime: time.Now()}
	for _, v := range []*model.VersionInfo{&source, &own} {
		if err := database.Create(v).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := database.Create(&model.ServiceEvent{EventID: "own-event", ServiceID: "own-vm", TenantID: "tenant", Target: model.TargetTypeService, TargetID: "own-vm", OptType: "build-service", SynType: model.ASYNEVENTTYPE, CreateTime: time.Now().Format(time.RFC3339)}).Error; err != nil {
		t.Fatal(err)
	}
	// Compare the original persisted values, avoiding SQLite timestamp-location
	// conversion differences between the insertion object and a later read.
	if err := database.Where("ID = ?", source.ID).Take(&source).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.Create(&model.TenantServices{ServiceID: "own-vm", TenantID: "tenant", ExtendMethod: "vm"}).Error; err != nil {
		t.Fatal(err)
	}
	body, _ := json.Marshal(map[string]interface{}{"service_id": "own-vm", "event_id": "own-event", "deploy_version": "own-build", "tenant_id": "tenant", "image": image, "action": "upgrade", "arch": "amd64"})
	task := &pb.TaskMessage{TaskId: "existing-task", TaskType: "build_from_vm", TaskBody: body}
	if err := guard.ReserveQueuedNativeTask(database, "vm", task.TaskId, body); err != nil {
		t.Fatal(err)
	}
	return &existingVMFixture{state: state, executor: &exectorManager{mqClient: existingVMQueue{state: state}}, task: task, source: source, own: own, store: guard.StoreIdentity{StorageID: store.StorageID, Generation: store.Generation}}
}
func (f *existingVMFixture) ownVersion(t *testing.T) model.VersionInfo {
	t.Helper()
	var v model.VersionInfo
	if err := f.state.database.Where("ID = ?", f.own.ID).Take(&v).Error; err != nil {
		t.Fatal(err)
	}
	return v
}
func (f *existingVMFixture) assertSourceUnchanged(t *testing.T) {
	t.Helper()
	var v model.VersionInfo
	if err := f.state.database.Where("ID = ?", f.source.ID).Take(&v).Error; err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(v, f.source) {
		t.Fatal("source version changed")
	}
}
func (f *existingVMFixture) operation(t *testing.T) model.CleanupOperation {
	t.Helper()
	var operation model.CleanupOperation
	r := guard.QueuedNativeRequest(f.store, "vm", f.task.TaskId, f.task.TaskBody)
	if err := f.state.database.Where("operation_id = ?", r.OperationID).Take(&operation).Error; err != nil {
		t.Fatal(err)
	}
	return operation
}
func (f *existingVMFixture) callbackCounts() (int, int) {
	successes, failures := 0, 0
	for len(f.state.records) > 0 {
		var record map[string]string
		json.Unmarshal(<-f.state.records, &record)
		if record["step"] == "last" && record["status"] == "success" {
			successes++
		}
		if record["step"] == "callback" && record["status"] == "failure" {
			failures++
		}
	}
	return successes, failures
}

// capability_id: rainbond.vm-build.existing-asset-version
func TestExistingVMAssetPersistsOwnVersionBeforeActivation(t *testing.T) {
	for _, tc := range []struct{ image, want string }{
		{"team:source", "goodrain.me/team:source"},
		{"goodrain.me/team:source", "goodrain.me/team:source"},
		{"registry.example.com/team/source:v1", "registry.example.com/team/source:v1"},
		{"docker.io/team/source@sha256:" + strings.Repeat("a", 64), "docker.io/team/source@sha256:" + strings.Repeat("a", 64)},
		{"localhost:5000/team/source:v1", "localhost:5000/team/source:v1"},
	} {
		t.Run(tc.image, func(t *testing.T) {
			f := fixtureExistingVM(t, tc.image)
			f.executor.buildFromVM(f.task)
			v := f.ownVersion(t)
			if v.ID != f.own.ID || v.EventID != "own-event" || v.ServiceID != "own-vm" || v.BuildVersion != "own-build" || v.FinalStatus != "success" || v.DeliveredType != "image" || v.DeliveredPath != tc.want || v.RepoURL != tc.want || v.ImageName != tc.image || v.FinishTime.IsZero() {
				t.Fatalf("missing/wrong own artifact metadata: %#v", v)
			}
			if !reflect.DeepEqual(f.state.order, []string{"version:success", "activate", "dispatch"}) || f.state.dispatched != 1 {
				t.Fatalf("activation preceded persistence: %#v", f.state.order)
			}
			if !f.state.activeProducerSeen || f.operation(t).State != "finished" {
				t.Fatal("existing asset bypassed producer admission")
			}
			f.assertSourceUnchanged(t)
			// A completed native task must not be replayed or gain another ledger.
			f.executor.buildFromVM(f.task)
			if f.state.dispatched != 1 || f.state.successWrites != 1 {
				t.Fatal("existing task replayed")
			}
		})
	}
}
func TestExistingVMAssetPersistenceFailureNeverActivates(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	f.state.failStore = true
	f.executor.buildFromVM(f.task)
	v := f.ownVersion(t)
	if v.FinalStatus != "failure" || v.FinishTime.IsZero() || f.state.dispatched != 0 {
		t.Fatalf("persistence failure leaked deployment: %#v, %#v", v, f.state.order)
	}
	for _, step := range f.state.order {
		if step == "activate" {
			t.Fatal("failed artifact was activated")
		}
	}
	success, failure := f.callbackCounts()
	if success != 0 || failure != 1 {
		t.Fatal("wrong failure callback", success, failure)
	}
	if f.operation(t).State != "uncertain" {
		t.Fatal("failed native outcome lost its protective ledger")
	}
	f.assertSourceUnchanged(t)
}
func TestExistingVMAssetCannotPublishDuringCleanupDrain(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	// This late task has no original queue reservation and must not be admitted.
	f.task.TaskId = "late-unreserved-task"
	gc := guard.CoordinationRequest{StorageID: f.store.StorageID, Generation: f.store.Generation, OperationID: "maintenance", Owner: "executor", Kind: "gc", Scope: "*", Fingerprint: "confirmed"}
	if _, err := guard.RequestMaintenance(f.state.database, gc); err != nil {
		t.Fatal(err)
	}
	f.executor.buildFromVM(f.task)
	if f.ownVersion(t).FinalStatus != "" || f.state.dispatched != 0 || len(f.state.order) != 0 {
		t.Fatal("existing path bypassed drain")
	}
}

func TestExistingVMAssetCompletesOriginalQueuedReferenceDuringDrain(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	gc := guard.CoordinationRequest{StorageID: f.store.StorageID, Generation: f.store.Generation, OperationID: "maintenance", Owner: "executor", Kind: "gc", Scope: "*", Fingerprint: "confirmed"}
	if _, err := guard.RequestMaintenance(f.state.database, gc); err != nil {
		t.Fatal(err)
	}
	f.executor.buildFromVM(f.task)
	if f.ownVersion(t).FinalStatus != "success" || !f.state.activeProducerSeen || f.state.dispatched != 1 || f.operation(t).State != "finished" {
		t.Fatal("original queued producer did not retain its guarded write during drain")
	}
	if err := guard.EnterMaintenance(f.state.database, gc); err != nil {
		t.Fatal("completed task left an unnecessary active producer", err)
	}
}

func TestExistingVMAssetNeverCompletesForeignOrDeletedVersion(t *testing.T) {
	for _, mode := range []string{"foreign-event", "foreign-kind", "deleted-version"} {
		t.Run(mode, func(t *testing.T) {
			f := fixtureExistingVM(t, "team:source")
			if mode == "foreign-event" {
				var body map[string]interface{}
				json.Unmarshal(f.task.TaskBody, &body)
				body["event_id"] = "other-event"
				f.task.TaskBody, _ = json.Marshal(body)
				f.task.TaskId = "other-task"
			} else if mode == "foreign-kind" {
				if err := f.state.database.Model(&f.own).UpdateColumn("kind", "build_from_image").Error; err != nil {
					t.Fatal(err)
				}
			} else if err := f.state.database.Delete(&f.own).Error; err != nil {
				t.Fatal(err)
			}
			f.executor.buildFromVM(f.task)
			if f.state.dispatched != 0 || len(f.state.order) != 0 {
				t.Fatal("unverified version reached persistence, activation or deployment")
			}
			_, failures := f.callbackCounts()
			if failures != 0 {
				t.Fatal("unverified task completed an unrelated callback event")
			}
			var count int
			f.state.database.Model(&model.VersionInfo{}).Where("ID = ?", f.own.ID).Count(&count)
			if mode == "deleted-version" && count != 0 {
				t.Fatal("deleted version was recreated")
			}
			f.assertSourceUnchanged(t)
		})
	}
}

func TestVMSourceVersionStoreKeepsOriginalSourceURI(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	var body map[string]interface{}
	json.Unmarshal(f.task.TaskBody, &body)
	body["vm_image_source"] = "https://fixture.invalid/original.qcow2"
	input, _ := json.Marshal(body)
	admission, err := admitBuild(f.state.database, "vm", "normal-source-task", input)
	if err != nil {
		t.Fatal(err)
	}
	defer admission.finish(true)
	v := NewVMBuildItem(input)
	v.cleanupAdmission = admission
	if err := v.storeVersionInfo("goodrain.me/team:source"); err != nil {
		t.Fatal(err)
	}
	stored := f.ownVersion(t)
	if stored.RepoURL != body["vm_image_source"] || stored.DeliveredPath != "goodrain.me/team:source" || stored.FinalStatus != "success" {
		t.Fatal("normal file-source version semantics changed")
	}
}

func TestVMSourceBuildFailureStillStopsBeforeActivation(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	var body map[string]interface{}
	json.Unmarshal(f.task.TaskBody, &body)
	body["vm_image_source"] = "/grdata/not-a-managed-package"
	f.task.TaskBody, _ = json.Marshal(body)
	f.task.TaskId = "normal-source-task"
	f.executor.buildFromVM(f.task)
	stored := f.ownVersion(t)
	if stored.FinalStatus != "failure" || stored.RepoURL != body["vm_image_source"] || f.state.dispatched != 0 {
		t.Fatal("normal source failure semantics changed")
	}
	_, failures := f.callbackCounts()
	if failures != 1 {
		t.Fatal("normal source failure callback missing")
	}
}

func TestExistingVMAssetUnknownUpgradeSendKeepsReceiptAndNeverReplays(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	f.state.sendError = context.DeadlineExceeded
	f.executor.buildFromVM(f.task)
	if f.ownVersion(t).FinalStatus != "success" || f.state.dispatched != 1 || f.operation(t).State != "uncertain" {
		t.Fatal("unknown deployment send rewrote the real artifact or released its producer")
	}
	f.executor.buildFromVM(f.task)
	if f.state.dispatched != 1 || f.state.successWrites != 1 {
		t.Fatal("unknown send was replayed")
	}
	f.assertSourceUnchanged(t)
}

func TestExistingVMInstallerWithBlankRootDoesNotRunDiskBindingValidation(t *testing.T) {
	f := fixtureExistingVM(t, "registry.example.com/team/installer:v1")
	var body map[string]interface{}
	json.Unmarshal(f.task.TaskBody, &body)
	body["configs"] = map[string]string{"vm_boot_source_format": "iso", "blank_root": "preserve-existing-layout"}
	f.task.TaskBody, _ = json.Marshal(body)
	f.task.TaskId = "existing-installer-task"
	// No kubeClient/imageClient or disk-import DAO is supplied: this reuses a
	// published artifact, rather than applying normal source disk prechecks.
	f.executor.buildFromVM(f.task)
	if f.ownVersion(t).FinalStatus != "success" || f.state.dispatched != 1 {
		t.Fatal("existing installer layout was revalidated as a newly uploaded disk")
	}
}

func TestExistingVMArtifactReferenceUsesWorkerImportSemantics(t *testing.T) {
	old := builder.REGISTRYDOMAIN
	builder.REGISTRYDOMAIN = "goodrain.me"
	t.Cleanup(func() { builder.REGISTRYDOMAIN = old })
	for _, tc := range []struct{ input, want string }{
		{"team:source", "goodrain.me/team:source"},
		{"team/disk:source", "goodrain.me/team/disk:source"},
		{"docker://registry.example.com/team/disk:v1", "registry.example.com/team/disk:v1"},
		{"localhost/team/disk:v1", "localhost/team/disk:v1"},
	} {
		got, err := (&VMBuildItem{Image: tc.input}).existingImageName()
		if err != nil || got != tc.want {
			t.Fatalf("reference = %q, %v; want %q", got, err, tc.want)
		}
	}
	for _, image := range []string{"", "https://example.invalid/disk.qcow2", "team//disk:v1", "team/../disk:v1", "team/disk:bad(tag)"} {
		if _, err := (&VMBuildItem{Image: image}).existingImageName(); err == nil {
			t.Fatal("invalid artifact accepted", image)
		}
	}
}

// Pass the actual emitted JSON through the production event receiver and SQLite
// DAO. A final sentinel callback is a barrier, not a mocked terminal verdict.
func (f *existingVMFixture) deliverEventLogs(t *testing.T) []string {
	t.Helper()
	storage.New().StorageCli = &storage.LocalStorage{}
	manager, err := eventstore.NewManager(eventconf.EventStoreConf{StorageHomePath: t.TempDir(), MessageType: "json", PeerEventMaxLogNumber: 100, PeerEventMaxCacheLogNumber: 50, HandleMessageCoreNumber: 1}, logrus.NewEntry(logrus.New()))
	if err != nil {
		t.Fatal(err)
	}
	if err := manager.Run(); err != nil {
		t.Fatal(err)
	}
	defer manager.Stop()
	callbacks := 0
	for len(f.state.records) > 0 {
		record := <-f.state.records
		var fields map[string]string
		if err := json.Unmarshal(record, &fields); err != nil {
			t.Fatal(err)
		}
		if fields["step"] == "callback" || fields["step"] == "last" {
			callbacks++
		}
		manager.ReceiveMessageChan() <- record
	}
	if err := f.state.database.Create(&model.ServiceEvent{EventID: "flush-event", CreateTime: time.Now().Format(time.RFC3339)}).Error; err != nil {
		t.Fatal(err)
	}
	event.NewLogger("flush-event", manager.ReceiveMessageChan()).Info("barrier", map[string]string{"step": "last", "status": "success"})
	writes := make([]string, 0, callbacks+1)
	deadline := time.NewTimer(5 * time.Second)
	defer deadline.Stop()
	for len(writes) < callbacks+1 {
		select {
		case id := <-f.state.eventWrites:
			writes = append(writes, id)
		case <-deadline.C:
			t.Fatalf("event receiver did not finish: got %v, want %d writes", writes, callbacks+1)
		}
	}
	return writes
}

func TestExistingVMInvalidImageCannotFinalizeForeignEventInRealEventStore(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	foreign := model.ServiceEvent{EventID: "foreign-event", ServiceID: "foreign-vm", TenantID: "tenant", Target: "service", TargetID: "foreign-vm", OptType: "build-service", Status: "checking", CreateTime: time.Now().Format(time.RFC3339)}
	if err := f.state.database.Create(&foreign).Error; err != nil {
		t.Fatal(err)
	}
	var body map[string]interface{}
	json.Unmarshal(f.task.TaskBody, &body)
	body["event_id"], body["image"] = foreign.EventID, "https://invalid.example/disk.qcow2"
	f.task.TaskBody, _ = json.Marshal(body)
	f.task.TaskId = "foreign-invalid-task"
	f.executor.buildFromVM(f.task)
	writes := f.deliverEventLogs(t)
	var actual model.ServiceEvent
	if err := f.state.database.Where("ID = ?", foreign.ID).Take(&actual).Error; err != nil {
		t.Fatal(err)
	}
	if actual.Status != foreign.Status || actual.FinalStatus != "" || actual.EndTime != "" || actual.Message != "" || !reflect.DeepEqual(writes, []string{"flush-event"}) {
		t.Fatalf("foreign event mutated by actual receiver: status=%q final=%q end=%q writes=%v", actual.Status, actual.FinalStatus, actual.EndTime, writes)
	}
	if f.state.dispatched != 0 || len(f.state.order) != 0 {
		t.Fatal("foreign task reached persistence/deployment")
	}
}

func TestExistingVMDuplicateAdmissionCannotRewriteTerminalOrUnknownEvent(t *testing.T) {
	for _, mode := range []string{"finished", "unknown", "finished-pending-version", "unknown-pending-version"} {
		t.Run(mode, func(t *testing.T) {
			f := fixtureExistingVM(t, "team:source")
			if strings.HasPrefix(mode, "unknown") {
				f.state.sendError = context.DeadlineExceeded
			}
			f.executor.buildFromVM(f.task)
			if strings.HasSuffix(mode, "pending-version") {
				// A stale unfinished row must not turn rejected producer admission
				// into proof of failure for the original task/event.
				if err := f.state.database.Model(&f.own).Updates(map[string]interface{}{"final_status": "", "finish_time": time.Now()}).Error; err != nil {
					t.Fatal(err)
				}
			}
			// Deliver only the duplicate's messages. The canonical SQL event is
			// the immutable observed state before duplicate delivery.
			for len(f.state.records) > 0 {
				<-f.state.records
			}
			updates := map[string]interface{}{"message": "original outcome", "status": "success", "final_status": "complete", "end_time": "2026-12-02T05:00:00Z"}
			if strings.HasPrefix(mode, "unknown") {
				updates["status"], updates["final_status"], updates["end_time"] = "checking", "", ""
			}
			if err := f.state.database.Model(&model.ServiceEvent{}).Where("event_id = ?", "own-event").Updates(updates).Error; err != nil {
				t.Fatal(err)
			}
			f.executor.buildFromVM(f.task)
			writes := f.deliverEventLogs(t)
			var actual model.ServiceEvent
			if err := f.state.database.Where("event_id = ?", "own-event").Take(&actual).Error; err != nil {
				t.Fatal(err)
			}
			if actual.Status != updates["status"] || actual.FinalStatus != updates["final_status"] || actual.EndTime != updates["end_time"] || actual.Message != updates["message"] || !reflect.DeepEqual(writes, []string{"flush-event"}) {
				t.Fatalf("duplicate rewrote %s actual SQL event: status=%q final=%q writes=%v", mode, actual.Status, actual.FinalStatus, writes)
			}
			if f.state.dispatched != 1 {
				t.Fatal("duplicate dispatched")
			}
		})
	}
}

func TestExistingVMPendingVersionCannotFinalizeForeignOrTerminalServiceEvent(t *testing.T) {
	for _, mode := range []string{"foreign-service", "foreign-tenant", "wrong-operation", "already-terminal", "duplicate-event"} {
		t.Run(mode, func(t *testing.T) {
			f := fixtureExistingVM(t, "https://invalid.example/disk.qcow2")
			var before model.ServiceEvent
			if err := f.state.database.Where("event_id = ?", "own-event").Take(&before).Error; err != nil {
				t.Fatal(err)
			}
			switch mode {
			case "foreign-service":
				before.ServiceID = "other-vm"
			case "foreign-tenant":
				before.TenantID = "other-tenant"
			case "wrong-operation":
				before.OptType = "upgrade"
			case "already-terminal":
				before.Status, before.FinalStatus, before.EndTime = "success", "complete", "2026-12-02T05:00:00Z"
			case "duplicate-event":
				duplicate := before
				duplicate.ID, duplicate.ServiceID = 0, "other-vm"
				if err := f.state.database.Create(&duplicate).Error; err != nil {
					t.Fatal(err)
				}
			}
			if err := f.state.database.Save(&before).Error; err != nil {
				t.Fatal(err)
			}
			f.executor.buildFromVM(f.task)
			writes := f.deliverEventLogs(t)
			var after model.ServiceEvent
			if err := f.state.database.Where("ID = ?", before.ID).Take(&after).Error; err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(before, after) || !reflect.DeepEqual(writes, []string{"flush-event"}) || f.state.dispatched != 0 || len(f.state.order) != 0 {
				t.Fatalf("unowned/terminal event was changed: %s writes=%v", mode, writes)
			}
		})
	}
}

func TestExistingVMUnknownSendDoesNotQueueConflictingFailureCallback(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	f.state.sendError = context.DeadlineExceeded
	f.executor.buildFromVM(f.task)
	writes := f.deliverEventLogs(t)
	var actual model.ServiceEvent
	if err := f.state.database.Where("event_id = ?", "own-event").Take(&actual).Error; err != nil {
		t.Fatal(err)
	}
	if actual.Status != "success" || actual.FinalStatus != "complete" || len(writes) != 2 || f.operation(t).State != "uncertain" || f.state.dispatched != 1 {
		t.Fatalf("unknown send emitted conflicting terminal result: status=%s writes=%v", actual.Status, writes)
	}
}

func TestExistingVMInvalidOwnImageFinalizesOnlyItsPendingEvent(t *testing.T) {
	f := fixtureExistingVM(t, "https://invalid.example/disk.qcow2")
	f.executor.buildFromVM(f.task)
	writes := f.deliverEventLogs(t)
	var actual model.ServiceEvent
	if err := f.state.database.Where("event_id = ?", "own-event").Take(&actual).Error; err != nil {
		t.Fatal(err)
	}
	if actual.Status != "failure" || actual.FinalStatus != "complete" || actual.EndTime == "" || actual.Message != "Existing VM artifact version could not be recorded; deployment was not dispatched" || len(writes) != 2 || f.ownVersion(t).FinalStatus != "failure" || f.state.dispatched != 0 {
		t.Fatalf("own undispatched failure was not finalized: %#v writes=%v", actual, writes)
	}
	f.assertSourceUnchanged(t)
}
