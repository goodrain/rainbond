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
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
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

type failingAppUIGetClient struct {
	client.Client
	deployErr error
	crErr     error
}

func (f failingAppUIGetClient) Get(ctx context.Context, key types.NamespacedName, obj client.Object, opts ...client.GetOption) error {
	if key.Name == "rbd-app-ui" {
		if _, ok := obj.(*appsv1.Deployment); ok && f.deployErr != nil {
			return f.deployErr
		}
		if _, ok := obj.(*v1alpha1.RbdComponent); ok && f.crErr != nil {
			return f.crErr
		}
	}
	return f.Client.Get(ctx, key, obj, opts...)
}

func int32Ptr(v int32) *int32 { return &v }

// capability_id: rainbond.upgradepreflight.console-rollout-protection
func TestEvaluateOperatorCapabilityConsoleRolloutProtection(t *testing.T) {
	op := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: "rainbond-operator", Namespace: "rbd-system"},
		Spec: appsv1.DeploymentSpec{
			Template: corev1.PodTemplateSpec{
				Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "rainbond-operator", Image: "reg/operator:v6.13.2"}}},
			},
		},
		Status: appsv1.DeploymentStatus{ReadyReplicas: 1},
	}

	makeUI := func(replicas *int32, strategy appsv1.DeploymentStrategy, withStartup bool) *appsv1.Deployment {
		var probe *corev1.Probe
		if withStartup {
			probe = &corev1.Probe{}
		}
		return &appsv1.Deployment{
			ObjectMeta: metav1.ObjectMeta{Name: "rbd-app-ui", Namespace: "rbd-system"},
			Spec: appsv1.DeploymentSpec{
				Replicas: replicas,
				Strategy: strategy,
				Template: corev1.PodTemplateSpec{
					Spec: corev1.PodSpec{
						Containers: []corev1.Container{{Name: "rbd-app-ui", StartupProbe: probe}},
					},
				},
			},
		}
	}

	rolling := func(maxUnavail *intstr.IntOrString, maxSurge *intstr.IntOrString) appsv1.DeploymentStrategy {
		return appsv1.DeploymentStrategy{
			Type: appsv1.RollingUpdateDeploymentStrategyType,
			RollingUpdate: &appsv1.RollingUpdateDeployment{
				MaxUnavailable: maxUnavail,
				MaxSurge:       maxSurge,
			},
		}
	}

	v0 := intstr.FromInt(0)
	v1 := intstr.FromInt(1)
	v2 := intstr.FromInt(2)
	vNeg := intstr.FromInt(-1)
	p0 := intstr.FromString("0%")
	p25 := intstr.FromString("25%")
	p50 := intstr.FromString("50%")
	p100 := intstr.FromString("100%")
	pBad := intstr.FromString("invalid")
	pNeg := intstr.FromString("-10%")

	cases := []struct {
		name       string
		ui         *appsv1.Deployment
		wantStatus string
		wantCode   string
	}{
		{"single nil replicas maxUnavailable=0 passes", makeUI(nil, rolling(&v0, nil), true), PreflightStatusPass, ""},
		{"single 1 replica maxUnavailable=0 passes", makeUI(int32Ptr(1), rolling(&v0, &v1), true), PreflightStatusPass, ""},
		{"single 1 replica maxUnavailable=0% passes", makeUI(int32Ptr(1), rolling(&p0, nil), true), PreflightStatusPass, ""},
		{"single 1 replica maxUnavailable=25% rounds down to 0 and passes", makeUI(int32Ptr(1), rolling(&p25, nil), true), PreflightStatusPass, ""},
		{"single 1 replica maxUnavailable=1 stops all and is unknown", makeUI(int32Ptr(1), rolling(&v1, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single nil replicas maxUnavailable=100% stops all and is unknown", makeUI(nil, rolling(&p100, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica maxUnavailable=100% stops all and is unknown", makeUI(int32Ptr(1), rolling(&p100, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica missing rollingUpdate is unknown", makeUI(int32Ptr(1), appsv1.DeploymentStrategy{Type: appsv1.RollingUpdateDeploymentStrategyType}, true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica missing maxUnavailable is unknown", makeUI(int32Ptr(1), rolling(nil, &v1), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica recreate strategy is unknown", makeUI(int32Ptr(1), appsv1.DeploymentStrategy{Type: appsv1.RecreateDeploymentStrategyType}, true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica missing startupProbe is unknown", makeUI(int32Ptr(1), rolling(&v0, &v1), false), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica invalid percent string is unknown", makeUI(int32Ptr(1), rolling(&pBad, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica negative percent string is unknown", makeUI(int32Ptr(1), rolling(&pNeg, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica negative int is unknown", makeUI(int32Ptr(1), rolling(&vNeg, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"single 1 replica maxUnavailable=0 and maxSurge=0 deadlocks and is unknown", makeUI(int32Ptr(1), rolling(&v0, &v0), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"zero replicas cannot keep console online", makeUI(int32Ptr(0), rolling(&v0, &v1), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"multi 2 replicas maxUnavailable=1 keeps 1 online and passes", makeUI(int32Ptr(2), rolling(&v1, nil), true), PreflightStatusPass, ""},
		{"multi 2 replicas maxUnavailable=50% keeps 1 online and passes", makeUI(int32Ptr(2), rolling(&p50, nil), true), PreflightStatusPass, ""},
		{"multi 2 replicas maxUnavailable=2 stops all and is unknown", makeUI(int32Ptr(2), rolling(&v2, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"multi 2 replicas maxUnavailable=100% stops all and is unknown", makeUI(int32Ptr(2), rolling(&p100, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
		{"multi 4 replicas maxUnavailable=25% keeps 3 online and passes", makeUI(int32Ptr(4), rolling(&p25, nil), true), PreflightStatusPass, ""},
		{"multi 4 replicas maxUnavailable=100% stops all and is unknown", makeUI(int32Ptr(4), rolling(&p100, nil), true), PreflightStatusUnknown, "LEGACY_OPERATOR_LIMITED_PROTECTION"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cli := nodeClient(t, op, tc.ui)
			res := evaluateOperatorCapability(context.Background(), cli, "rbd-system")
			if res.Status != tc.wantStatus || res.Code != tc.wantCode {
				t.Fatalf("got status=%q code=%q msg=%q; want status=%q code=%q", res.Status, res.Code, res.Message, tc.wantStatus, tc.wantCode)
			}
		})
	}

	t.Run("external console without deployment or CR passes with external message", func(t *testing.T) {
		cli := nodeClient(t, op)
		res := evaluateOperatorCapability(context.Background(), cli, "rbd-system")
		if res.Status != PreflightStatusPass || res.Code != "" {
			t.Fatalf("expected external console pass, got %+v", res)
		}
	})

	t.Run("built-in console CR present but deployment missing is unknown", func(t *testing.T) {
		uiCR := &v1alpha1.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: "rbd-app-ui", Namespace: "rbd-system"}}
		cli := nodeClient(t, op, uiCR)
		res := evaluateOperatorCapability(context.Background(), cli, "rbd-system")
		if res.Status != PreflightStatusUnknown || res.Code != "CONSOLE_DEPLOYMENT_MISSING" {
			t.Fatalf("expected unknown/CONSOLE_DEPLOYMENT_MISSING, got %+v", res)
		}
	})

	t.Run("error reading rbd-app-ui deployment is unknown instead of false pass", func(t *testing.T) {
		base := nodeClient(t, op)
		cli := failingAppUIGetClient{
			Client:    base,
			deployErr: apierrors.NewForbidden(schema.GroupResource{Group: "apps", Resource: "deployments"}, "rbd-app-ui", errors.New("rbac denied")),
		}
		res := evaluateOperatorCapability(context.Background(), cli, "rbd-system")
		if res.Status != PreflightStatusUnknown || res.Code != "CONSOLE_PROTECTION_UNCHECKED" {
			t.Fatalf("expected unknown/CONSOLE_PROTECTION_UNCHECKED, got %+v", res)
		}
	})

	t.Run("error reading rbd-app-ui CR after deployment NotFound is unknown", func(t *testing.T) {
		base := nodeClient(t, op)
		cli := failingAppUIGetClient{
			Client: base,
			crErr:  errors.New("apiserver timeout"),
		}
		res := evaluateOperatorCapability(context.Background(), cli, "rbd-system")
		if res.Status != PreflightStatusUnknown || res.Code != "CONSOLE_PROTECTION_UNCHECKED" {
			t.Fatalf("expected unknown/CONSOLE_PROTECTION_UNCHECKED, got %+v", res)
		}
	})
}
