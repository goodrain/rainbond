package controller

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/pkg/upgradepreflight"
	"sigs.k8s.io/controller-runtime/pkg/client"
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
