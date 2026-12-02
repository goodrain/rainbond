package exector

import (
	"errors"
	"testing"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
)

type deniedVMActivationServices struct {
	dao.TenantServiceDao
	calls int
}

func (s *deniedVMActivationServices) UpdateDeployVersion(string, string) error {
	s.calls++
	return errors.New("retired version")
}

type vmActivationEvents struct {
	dao.EventDao
	created int
}

func (e *vmActivationEvents) AddModel(model.Interface) error {
	e.created++
	return errors.New("unexpected deployment dispatch")
}

type vmActivationDB struct {
	db.Manager
	events   *vmActivationEvents
	services *deniedVMActivationServices
}

func (m vmActivationDB) TenantServiceDao() dao.TenantServiceDao { return m.services }
func (m vmActivationDB) ServiceEventDao() dao.EventDao          { return m.events }

type vmActivationLogs struct{ stubEventManager }

func (vmActivationLogs) GetLogger(id string) event.Logger {
	return event.NewLogger(id, make(chan []byte, 20))
}

// capability_id: rainbond.cleanup.vm-activation-dispatch
func TestVMBuildCannotDispatchAfterActivationRejected(t *testing.T) {
	f := fixtureExistingVM(t, "team:source")
	f.state.failActivation = true
	// An already-built image first records its own artifact under producer
	// admission. Rejected activation still must never dispatch deployment.
	f.executor.buildFromVM(f.task)
	if len(f.state.order) != 2 || f.state.order[0] != "version:success" || f.state.order[1] != "activate" {
		t.Fatal("test did not persist the version before rejected activation")
	}
	var upgrades int
	f.state.database.Model(&model.ServiceEvent{}).Where("opt_type = ?", "upgrade").Count(&upgrades)
	if upgrades != 0 || f.state.dispatched != 0 {
		t.Fatal("deployment was dispatched after activation rejection")
	}
}
