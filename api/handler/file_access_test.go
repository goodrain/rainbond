package handler

import (
	"errors"
	"testing"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/worker/server/pb"
)

type fileAccessDB struct {
	db.Manager
	services dao.TenantServiceDao
	tenants  dao.TenantDao
}

func (d fileAccessDB) TenantServiceDao() dao.TenantServiceDao { return d.services }
func (d fileAccessDB) TenantDao() dao.TenantDao               { return d.tenants }

type fileAccessServiceDAO struct {
	dao.TenantServiceDao
	service *dbmodel.TenantServices
	err     error
}

func (d fileAccessServiceDAO) GetServiceByID(string) (*dbmodel.TenantServices, error) {
	return d.service, d.err
}

type fileAccessTenantDAO struct {
	dao.TenantDao
	tenant *dbmodel.Tenants
	err    error
}

func (d fileAccessTenantDAO) GetTenantByUUID(string) (*dbmodel.Tenants, error) {
	return d.tenant, d.err
}

// capability_id: rainbond.file-operate.component-target-authorization
func TestValidateFileTarget(t *testing.T) {
	for _, scenario := range []string{
		"allowed", "old pod", "foreign tenant", "foreign namespace", "foreign pod", "foreign container", "empty container",
		"no pods", "worker error", "database error", "tenant error", "missing service", "missing tenant", "custom namespace",
		"legacy namespace", "legacy image namespace", "image namespace forbidden", "legacy image namespace without tenant namespace",
	} {
		t.Run(scenario, func(t *testing.T) {
			service := &dbmodel.TenantServices{ServiceID: "component-a", TenantID: "team-a", Namespace: "team-a"}
			tenant := &dbmodel.Tenants{UUID: "team-a", Namespace: "namespace-a"}
			tenantID, namespace, podName, containerName := "team-a", "namespace-a", "pod-a", "app"
			pods := &pb.ServiceAppPodList{NewPods: []*pb.ServiceAppPod{{PodName: "pod-a", Containers: map[string]*pb.Container{"app": {}}}}}
			var databaseErr, workerErr, tenantErr error
			wantAllowed := scenario == "allowed" || scenario == "old pod" || scenario == "custom namespace" ||
				scenario == "legacy namespace" || scenario == "legacy image namespace" || scenario == "legacy image namespace without tenant namespace"
			switch scenario {
			case "foreign tenant":
				tenantID = "team-b"
			case "foreign namespace":
				namespace = "namespace-b"
			case "foreign pod":
				podName = "pod-b"
			case "foreign container":
				containerName = "other"
			case "empty container":
				containerName = ""
			case "no pods":
				pods = nil
			case "worker error":
				workerErr = errors.New("worker unavailable")
			case "database error":
				databaseErr = errors.New("database unavailable")
			case "tenant error":
				tenantErr = errors.New("tenant database unavailable")
			case "missing service":
				service = nil
			case "missing tenant":
				tenant = nil
			case "old pod":
				pods.OldPods, pods.NewPods = pods.NewPods, nil
			case "custom namespace":
				tenant.Namespace, namespace = "imported-namespace", "imported-namespace"
			case "legacy namespace":
				tenant.Namespace, namespace = "", "team-a"
			case "legacy image namespace":
				service.Namespace = "goodrain"
				tenant.Namespace, namespace = "ttaa", "ttaa"
			case "image namespace forbidden":
				service.Namespace, namespace = "goodrain", "goodrain"
			case "legacy image namespace without tenant namespace":
				service.Namespace = "goodrain"
				tenant.Namespace, namespace = "", "team-a"
			}
			action := &ServiceAction{dbmanager: fileAccessDB{services: fileAccessServiceDAO{service: service, err: databaseErr}, tenants: fileAccessTenantDAO{tenant: tenant, err: tenantErr}}, getServicePodsHook: func(id string) (*pb.ServiceAppPodList, error) {
				if id != "component-a" {
					t.Fatalf("queried unauthorized component %q", id)
				}
				return pods, workerErr
			}}
			err := action.ValidateFileTarget("component-a", tenantID, podName, namespace, containerName)
			if (err == nil) != wantAllowed {
				t.Fatalf("allowed=%v, error=%v", wantAllowed, err)
			}
		})
	}
}

func TestFileManageListRejectsForeignPodBeforeExec(t *testing.T) {
	service := &dbmodel.TenantServices{ServiceID: "component-a", TenantID: "team-a"}
	action := &ServiceAction{
		dbmanager: fileAccessDB{
			services: fileAccessServiceDAO{service: service},
			tenants:  fileAccessTenantDAO{tenant: &dbmodel.Tenants{UUID: "team-a", Namespace: "namespace-a"}},
		},
		getServicePodsHook: func(string) (*pb.ServiceAppPodList, error) {
			return &pb.ServiceAppPodList{}, nil
		},
	}
	// No Kubernetes executor is configured: reaching exec would panic.
	_, err := action.FileManageInfo("component-a", "foreign-pod", "/data", "app", "namespace-a")
	if !errors.Is(err, ErrFileTargetForbidden) {
		t.Fatalf("expected forbidden file listing, got %v", err)
	}
}
