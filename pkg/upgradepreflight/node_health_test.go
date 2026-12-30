package upgradepreflight

import (
	"context"
	"errors"
	"path/filepath"
	"testing"

	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type failingNodeListClient struct {
	client.Client
	listErr error
}

func (f failingNodeListClient) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	if _, ok := list.(*corev1.NodeList); ok && f.listErr != nil {
		return f.listErr
	}
	return f.Client.List(ctx, list, opts...)
}

func nodeForPreflight(name string, ready, diskPressure, unschedulable bool) *corev1.Node {
	readyStatus := corev1.ConditionFalse
	if ready {
		readyStatus = corev1.ConditionTrue
	}
	diskStatus := corev1.ConditionFalse
	if diskPressure {
		diskStatus = corev1.ConditionTrue
	}
	return &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec:       corev1.NodeSpec{Unschedulable: unschedulable},
		Status: corev1.NodeStatus{
			NodeInfo: corev1.NodeSystemInfo{
				OperatingSystem: "linux",
				Architecture:    "amd64",
			},
			Conditions: []corev1.NodeCondition{
				{Type: corev1.NodeReady, Status: readyStatus},
				{Type: corev1.NodeDiskPressure, Status: diskStatus},
			},
		},
	}
}

func nodeClient(t *testing.T, objects ...client.Object) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := v1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := appsv1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()
}

func TestCheckClusterNodeHealth(t *testing.T) {
	t.Run("no nodes listed marked unknown rather than pass", func(t *testing.T) {
		res := EvaluateClusterNodeHealth(context.Background(), nodeClient(t))
		if res.Status != PreflightStatusUnknown || res.Code != "NODE_LIST_EMPTY" {
			t.Fatalf("expected unknown/NODE_LIST_EMPTY, got %+v", res)
		}
		if err := CheckClusterNodeHealth(context.Background(), nodeClient(t)); err != nil {
			t.Fatalf("expected non-blocking write-time nil for empty node list, got %v", err)
		}
	})

	t.Run("forbidden node list marked unknown while hard API error fails", func(t *testing.T) {
		base := nodeClient(t)
		forbidden := failingNodeListClient{
			Client:  base,
			listErr: apierrors.NewForbidden(schema.GroupResource{Resource: "nodes"}, "", errors.New("rbac denied")),
		}
		res := EvaluateClusterNodeHealth(context.Background(), forbidden)
		if res.Status != PreflightStatusUnknown || res.Code != "NODE_LIST_FORBIDDEN" {
			t.Fatalf("expected unknown/NODE_LIST_FORBIDDEN, got %+v", res)
		}

		hardErr := failingNodeListClient{
			Client:  base,
			listErr: errors.New("apiserver dial timeout"),
		}
		res = EvaluateClusterNodeHealth(context.Background(), hardErr)
		if res.Status != PreflightStatusFail || res.Code != "NODE_HEALTH_CHECK_FAILED" {
			t.Fatalf("expected fail/NODE_HEALTH_CHECK_FAILED, got %+v", res)
		}
		if err := CheckClusterNodeHealth(context.Background(), hardErr); err == nil {
			t.Fatal("expected write-time CheckClusterNodeHealth to refuse hard API error")
		}
	})

	t.Run("healthy ready node passes with architecture info", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-a", true, true, false),
			nodeForPreflight("node-b", true, false, false),
		)
		res := EvaluateClusterNodeHealth(context.Background(), cli)
		if res.Status != PreflightStatusPass {
			t.Fatalf("expected pass, got %+v", res)
		}
		if err := CheckClusterNodeHealth(context.Background(), cli); err != nil {
			t.Fatalf("expected healthy node to pass, got %v", err)
		}
	})

	t.Run("all schedulable ready nodes under disk pressure refused", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-a", true, true, false),
			nodeForPreflight("node-cordoned", true, false, true),
		)
		err := CheckClusterNodeHealth(context.Background(), cli)
		var preflightErr *RegistryCoordinationError
		if !errors.As(err, &preflightErr) || preflightErr.Code != "NODE_DISK_PRESSURE" {
			t.Fatalf("expected NODE_DISK_PRESSURE refusal, got %v", err)
		}
	})

	t.Run("no schedulable ready nodes refused", func(t *testing.T) {
		cli := nodeClient(t,
			nodeForPreflight("node-not-ready", false, false, false),
			nodeForPreflight("node-cordoned", true, false, true),
		)
		err := CheckClusterNodeHealth(context.Background(), cli)
		var preflightErr *RegistryCoordinationError
		if !errors.As(err, &preflightErr) || preflightErr.Code != "CLUSTER_NODES_NOT_READY" {
			t.Fatalf("expected CLUSTER_NODES_NOT_READY refusal, got %v", err)
		}
	})
}

func TestEvaluateReadOnlyPreflightAndSQLiteStorage(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "region.sqlite3")
	okRes := CheckSQLiteStorageHealth(dbPath, 1024)
	if okRes.Status != PreflightStatusPass {
		t.Fatalf("expected sqlite storage check pass, got %+v", okRes)
	}
	lowRes := CheckSQLiteStorageHealth(dbPath, ^uint64(0)/2)
	if lowRes.Status != PreflightStatusFail || lowRes.Code != "DATABASE_DISK_LOW" {
		t.Fatalf("expected DATABASE_DISK_LOW fail, got %+v", lowRes)
	}

	mqComp := &v1alpha1.RbdComponent{
		ObjectMeta: metav1.ObjectMeta{Name: "rbd-mq", Namespace: "rbd-system"},
		Spec:       v1alpha1.RbdComponentSpec{Image: "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:v6.13.1"},
	}
	cli := nodeClient(t, nodeForPreflight("node-a", true, true, false), mqComp)
	report := EvaluateReadOnlyPreflight(
		context.Background(),
		cli,
		"rbd-system",
		map[string]string{
			"rbd-api": "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:v6.13.2",
			"rbd-mq":  "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:v6.13.2",
		},
		func(context.Context) PreflightCheckResult {
			return PreflightCheckResult{Name: "database_writable", Status: PreflightStatusPass}
		},
	)
	if report.Ready || report.Status != PreflightStatusFail {
		t.Fatalf("expected read-only preflight failure, got %+v", report)
	}
	seenCodes := map[string]bool{}
	for _, check := range report.Checks {
		if check.Code != "" {
			seenCodes[check.Code] = true
		}
	}
	if !seenCodes["NODE_DISK_PRESSURE"] || !seenCodes["MQ_REPLACEMENT_REQUIRES_MAINTENANCE"] {
		t.Fatalf("expected both NODE_DISK_PRESSURE and MQ_REPLACEMENT_REQUIRES_MAINTENANCE in checks, got %+v", report.Checks)
	}
}
