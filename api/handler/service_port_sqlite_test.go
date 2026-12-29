package handler

import (
	"fmt"
	"path/filepath"
	"sync"
	"testing"
	"time"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/db"
	dbconfig "github.com/goodrain/rainbond/db/config"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/db/mysql"
	"github.com/stretchr/testify/require"
)

// Reproduces the P0 standalone SQLite regression where CreatePorts (with
// K8sServiceName) and PortVar("update") deadlocked under SetMaxOpenConns(1),
// and verifies concurrent port mutations + normal reads all return cleanly.
func TestSQLitePortOperationsWithConcurrentReadsDoNotDeadlock(t *testing.T) {
	sqlitePath := filepath.Join(t.TempDir(), "region.sqlite3")
	t.Setenv("SQLITE_DB_PATH", sqlitePath)

	mgr, err := mysql.CreateManager(dbconfig.Config{DBType: "sqlite"})
	require.NoError(t, err)
	defer mgr.CloseManager()

	db.SetTestManager(mgr)
	defer db.SetTestManager(nil)

	gateway := &portCreateGateway{}
	oldGateway := defaultGatewayHandler
	defaultGatewayHandler = gateway
	defer func() { defaultGatewayHandler = oldGateway }()

	const (
		tenantID  = "tenant-sqlite-1"
		serviceID = "service-sqlite-1"
	)

	require.NoError(t, mgr.TenantServiceDao().AddModel(&dbmodel.TenantServices{
		TenantID:     tenantID,
		ServiceID:    serviceID,
		ServiceAlias: "web-demo",
		ServiceName:  "web-demo",
	}))

	action := &ServiceAction{}

	// 1. CreatePorts with K8sServiceName must not hang.
	createDone := make(chan error, 1)
	go func() {
		createDone <- action.CreatePorts(tenantID, serviceID, &apimodel.ServicePorts{
			Port: []*apimodel.TenantServicesPort{
				{
					ContainerPort:  8080,
					MappingPort:    8080,
					Protocol:       "http",
					PortAlias:      "WEB_8080",
					K8sServiceName: "web-demo-svc",
					IsInnerService: true,
					IsOuterService: false,
				},
			},
		})
	}()
	select {
	case err = <-createDone:
		require.NoError(t, err)
	case <-time.After(5 * time.Second):
		t.Fatal("CreatePorts with K8sServiceName deadlocked on SQLite")
	}

	// 2. PortVar("update") must not hang and must persist inside its transaction.
	updateDone := make(chan error, 1)
	go func() {
		updateDone <- action.PortVar("update", tenantID, serviceID, &apimodel.ServicePorts{
			Port: []*apimodel.TenantServicesPort{
				{
					ContainerPort:  8080,
					MappingPort:    8080,
					Protocol:       "tcp",
					PortAlias:      "WEB_TCP",
					K8sServiceName: "web-demo-tcp",
					IsInnerService: true,
					IsOuterService: false,
				},
			},
		}, 8080)
	}()
	select {
	case err = <-updateDone:
		require.NoError(t, err)
	case <-time.After(5 * time.Second):
		t.Fatal("PortVar(update) deadlocked on SQLite")
	}

	updated, err := mgr.TenantServicesPortDao().GetPort(serviceID, 8080)
	require.NoError(t, err)
	require.Equal(t, "tcp", updated.Protocol)
	require.Equal(t, "web-demo-tcp", updated.K8sServiceName)

	// 2b. PortOuter & PortInner with an inbound stream plugin relation must not deadlock.
	require.NoError(t, mgr.TenantServicePluginRelationDao().AddModel(&dbmodel.TenantServicePluginRelation{
		ServiceID:   serviceID,
		PluginID:    "plugin-inbound-1",
		VersionID:   "ver-1",
		PluginModel: dbmodel.InBoundNetPlugin,
		Switch:      true,
	}))
	outerReq := &apimodel.ServicePortInnerOrOuter{}
	outerReq.Body.Operation = "open"
	_, _, err = action.PortOuter("demo-tenant", serviceID, 8080, outerReq)
	require.NoError(t, err)
	require.NoError(t, action.PortInner("demo-tenant", serviceID, "close", 8080))
	require.NoError(t, action.PortInner("demo-tenant", serviceID, "open", 8080))

	// 3. Concurrent CreatePorts + PortVar("update") + ordinary reads must all finish cleanly.
	var wg sync.WaitGroup
	errs := make(chan error, 64)

	// Concurrent CreatePorts for distinct ports.
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			portNum := 9000 + idx
			if cErr := action.CreatePorts(tenantID, serviceID, &apimodel.ServicePorts{
				Port: []*apimodel.TenantServicesPort{
					{
						ContainerPort:  portNum,
						MappingPort:    portNum,
						Protocol:       "http",
						PortAlias:      fmt.Sprintf("P_%d", portNum),
						K8sServiceName: fmt.Sprintf("svc-port-%d", portNum),
						IsInnerService: false,
						IsOuterService: false,
					},
				},
			}); cErr != nil {
				errs <- fmt.Errorf("concurrent CreatePorts %d: %w", portNum, cErr)
			}
		}(i)
	}

	// Concurrent PortVar("update") on port 8080.
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			if uErr := action.PortVar("update", tenantID, serviceID, &apimodel.ServicePorts{
				Port: []*apimodel.TenantServicesPort{
					{
						ContainerPort:  8080,
						MappingPort:    8080,
						Protocol:       "tcp",
						PortAlias:      fmt.Sprintf("WEB_TCP_%d", idx),
						K8sServiceName: fmt.Sprintf("web-demo-tcp-%d", idx),
						IsInnerService: true,
						IsOuterService: false,
					},
				},
			}, 8080); uErr != nil {
				errs <- fmt.Errorf("concurrent PortVar %d: %w", idx, uErr)
			}
		}(i)
	}

	// Concurrent ordinary read queries hitting the pool simultaneously.
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			for j := 0; j < 10; j++ {
				if _, rErr := mgr.TenantServicesPortDao().GetPortsByServiceID(serviceID); rErr != nil {
					errs <- fmt.Errorf("concurrent read %d/%d: %w", idx, j, rErr)
					return
				}
			}
		}(i)
	}

	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("concurrent SQLite port mutations and reads timed out")
	}
	close(errs)
	for e := range errs {
		require.NoError(t, e)
	}
}
