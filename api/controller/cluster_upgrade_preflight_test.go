package controller

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/pkg/upgradepreflight"
	"github.com/goodrain/rainbond/pkg/upgradesupervisor"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	k8sfake "k8s.io/client-go/kubernetes/fake"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func TestListUpgradeStatusPlanningIncludesReadOnlyPreflightReport(t *testing.T) {
	h := &planningHTTPHandler{
		planning: &model.UpgradeTargetPlanning{
			ProtocolVersion: 1,
			Namespace:       "rbd-system",
			Components: []model.UpgradePlanningComponent{
				{Name: "rbd-api", CRPresent: true, WorkloadPresent: true, Ready: true},
				{Name: "rbd-worker", CRPresent: true, WorkloadPresent: true, Ready: true},
				{Name: "rbd-chaos", CRPresent: true, WorkloadPresent: true, Ready: true},
				{Name: "rbd-app-ui", CRPresent: true, WorkloadPresent: true, Ready: true},
			},
		},
	}

	ctrl := &ClusterController{
		upgradeStatusHandler: h,
		readOnlyPreflight: func(_ context.Context, _ client.Client, _ string, _ map[string]string) *upgradepreflight.PreflightReport {
			return &upgradepreflight.PreflightReport{
				Ready:   false,
				Status:  upgradepreflight.PreflightStatusFail,
				Code:    "NODE_DISK_PRESSURE",
				Message: "All schedulable Ready cluster nodes report DiskPressure",
				Checks: []upgradepreflight.PreflightCheckResult{
					{Name: "node_health", Status: upgradepreflight.PreflightStatusFail, Code: "NODE_DISK_PRESSURE"},
				},
			}
		},
	}

	w := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/v2/cluster/rbd-upgrade/status?planning=true", nil)
	ctrl.ListUpgradeStatus(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	var payload struct {
		Bean struct {
			TargetPlanning *model.UpgradeTargetPlanning  `json:"target_planning"`
			Preflight      *model.UpgradePreflightReport `json:"preflight"`
		} `json:"bean"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	if payload.Bean.TargetPlanning == nil || len(payload.Bean.TargetPlanning.Components) != 4 {
		t.Fatalf("expected target_planning preserved untouched, got %+v", payload.Bean.TargetPlanning)
	}
	if payload.Bean.Preflight == nil || payload.Bean.Preflight.Ready || payload.Bean.Preflight.Code != "NODE_DISK_PRESSURE" {
		t.Fatalf("expected preflight NODE_DISK_PRESSURE, got %+v", payload.Bean.Preflight)
	}
}

func TestUpgradeSupervisedModeLaunchesIndependentWatchdogAndExposesSupervisorState(t *testing.T) {
	t.Setenv("RBD_NAMESPACE", "rbd-system")
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := operator.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	cli := fake.NewClientBuilder().WithScheme(scheme).WithObjects(
		&operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: "rbd-api", Namespace: "rbd-system"}, Spec: operator.RbdComponentSpec{Image: "reg/rbd-api:v6.13.1"}},
		&operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: "rbd-app-ui", Namespace: "rbd-system"}, Spec: operator.RbdComponentSpec{Image: "reg/rainbond:v6.13.1"}},
	).Build()
	cs := k8sfake.NewSimpleClientset()

	ctrl := &ClusterController{
		upgradeClient:    cli,
		upgradeClientset: cs,
		upgradePreflight: allowUpgradeTestPreflight,
		upgradeStatusHandler: &planningHTTPHandler{
			planning: &model.UpgradeTargetPlanning{
				ProtocolVersion: 1,
				Namespace:       "rbd-system",
				Components: []model.UpgradePlanningComponent{
					{Name: "rbd-api", CRPresent: true, WorkloadPresent: true, Ready: true},
					{Name: "rbd-app-ui", CRPresent: true, WorkloadPresent: true, Ready: true},
				},
			},
		},
	}

	// Without X-Upgrade-Probe-Token, upgrading rbd-app-ui MUST fail closed before modifying any CR!
	failW := httptest.NewRecorder()
	failReq := httptest.NewRequest(http.MethodPost, "/v2/cluster/rbd-upgrade?supervised=true", strings.NewReader(`{"rbd-api":"reg/rbd-api:v6.13.2","rbd-app-ui":"reg/rainbond:v6.13.2"}`))
	ctrl.Upgrade(failW, failReq)
	if failW.Code != http.StatusBadGateway || !strings.Contains(failW.Body.String(), "SUPERVISOR_LAUNCH_FAILED") {
		t.Fatalf("expected 502 SUPERVISOR_LAUNCH_FAILED when X-Upgrade-Probe-Token is missing, got %d: %s", failW.Code, failW.Body.String())
	}

	w := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/v2/cluster/rbd-upgrade?supervised=true", strings.NewReader(`{"rbd-api":"reg/rbd-api:v6.13.2","rbd-app-ui":"reg/rainbond:v6.13.2"}`))
	req.Header.Set("X-Upgrade-Probe-Token", "ephemeral-probe-jwt-from-console")
	ctrl.Upgrade(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200 launching watchdog, got %d: %s", w.Code, w.Body.String())
	}

	var upgResp struct {
		Bean model.UpgradeResult `json:"bean"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &upgResp); err != nil {
		t.Fatal(err)
	}
	if !upgResp.Bean.Success || upgResp.Bean.WatchdogStatus != "launched" || upgResp.Bean.WatchdogJob == "" {
		t.Fatalf("expected launched watchdog metadata, got %+v", upgResp.Bean)
	}

	// Verify live RbdComponents were NOT patched directly before watchdog candidate verification!
	var uiComp operator.RbdComponent
	if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-app-ui"}, &uiComp); err != nil {
		t.Fatal(err)
	}
	if uiComp.Spec.Image != "reg/rainbond:v6.13.1" {
		t.Fatalf("expected live rbd-app-ui untouched until watchdog runs, got %s", uiComp.Spec.Image)
	}

	// Verify Kubernetes Job was actually created!
	jobs, err := cs.BatchV1().Jobs("rbd-system").List(context.Background(), metav1.ListOptions{})
	if err != nil || len(jobs.Items) != 1 || jobs.Items[0].Name != upgResp.Bean.WatchdogJob {
		t.Fatalf("expected 1 watchdog job %q, got %+v err=%v", upgResp.Bean.WatchdogJob, jobs.Items, err)
	}

	// Verify GetUpgradeSupervisorState AND ListUpgradeStatus?planning=true both expose watchdog state
	// AND CandidateVerifying suppresses false "!desiredMatches" Failed statuses!
	sw := httptest.NewRecorder()
	ctrl.GetUpgradeSupervisorState(sw, httptest.NewRequest(http.MethodGet, "/v2/cluster/rbd-upgrade/supervisor", nil))
	if sw.Code != http.StatusOK || !strings.Contains(sw.Body.String(), upgradesupervisor.PhaseCandidateVerifying) {
		t.Fatalf("expected supervisor endpoint to return CandidateVerifying state, got %d %s", sw.Code, sw.Body.String())
	}

	pw := httptest.NewRecorder()
	ctrl.ListUpgradeStatus(pw, httptest.NewRequest(http.MethodGet, "/v2/cluster/rbd-upgrade/status?planning=true", nil))
	if pw.Code != http.StatusOK || !strings.Contains(pw.Body.String(), `"supervisor_state"`) {
		t.Fatalf("expected planning status to include supervisor_state, got %d %s", pw.Code, pw.Body.String())
	}
}
