package controller

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/api/model"
	"github.com/stretchr/testify/require"
)

// capability_id: rainbond.upgrade.http-target-planning
func TestUpgradePlanningFlagIsStrictAndLegacyStatusUnchanged(t *testing.T) {
	for _, query := range []string{"?planning=", "?planning=1", "?planning=TRUE", "?planning=yes", "?planning=false&planning=true", "?planning=%ZZ", "?planning=true;invalid"} {
		t.Run(query, func(t *testing.T) {
			h := &upgradeStatusHTTPHandler{}
			w := httptest.NewRecorder()
			(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status"+query, nil))
			if w.Code != http.StatusBadRequest || h.calls != 0 {
				t.Fatalf("invalid planning flag invoked status: HTTP%d calls%d", w.Code, h.calls)
			}
		})
	}
	for _, query := range []string{"", "?planning=false"} {
		t.Run("legacy"+query, func(t *testing.T) {
			h := &upgradeStatusHTTPHandler{}
			w := httptest.NewRecorder()
			(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status"+query, nil))
			var body map[string]json.RawMessage
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			if w.Code != http.StatusOK || h.calls != 1 || len(body["list"]) == 0 || body["bean"] != nil {
				t.Fatalf("legacy status changed: HTTP%d %s", w.Code, w.Body.String())
			}
		})
	}
}

type planningHTTPHandler struct {
	handler.ClusterHandler
	planning        *model.UpgradeTargetPlanning
	planningErr     error
	statusErr       error
	planningCalls   int
	statusCalls     int
	planningTargets map[string]string
	statusTargets   map[string]string
}

func (h *planningHTTPHandler) GetUpgradeTargetPlanning(_ context.Context, targets map[string]string) (*model.UpgradeTargetPlanning, error) {
	h.planningCalls++
	h.planningTargets = targets
	return h.planning, h.planningErr
}
func (h *planningHTTPHandler) ListUpgradeStatus(targets ...map[string]string) ([]model.ComponentStatus, error) {
	h.statusCalls++
	if len(targets) > 0 {
		h.statusTargets = targets[0]
	}
	return []model.ComponentStatus{{Name: "rbd-api", Status: "Failed", TargetImage: h.statusTargets["rbd-api"]}}, h.statusErr
}

func planningHTTPFixture() *model.UpgradeTargetPlanning {
	return &model.UpgradeTargetPlanning{ProtocolVersion: 1, Namespace: "custom-system", Components: []model.UpgradePlanningComponent{{Name: "rbd-api", CRPresent: true, WorkloadPresent: true, Ready: true}, {Name: "rbd-worker", CRPresent: true, WorkloadPresent: true, Ready: true}, {Name: "rbd-chaos", CRPresent: true, WorkloadPresent: true, Ready: true}, {Name: "rbd-app-ui"}}}
}

// capability_id: rainbond.upgrade.http-target-planning
func TestUpgradePlanningHTTPIncludesVersionedMetadataAndOriginalList(t *testing.T) {
	for _, targets := range []string{"", `{"rbd-api":"registry.local/rbd-api:v6.13.0"}`} {
		t.Run(targets, func(t *testing.T) {
			h := &planningHTTPHandler{planning: planningHTTPFixture()}
			query := "?planning=true"
			if targets != "" {
				query += "&targets=" + url.QueryEscape(targets)
			}
			w := httptest.NewRecorder()
			(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status"+query, nil))
			require.Equal(t, http.StatusOK, w.Code, w.Body.String())
			require.Equal(t, 1, h.planningCalls)
			require.Equal(t, 1, h.statusCalls)
			var body struct {
				List []model.ComponentStatus `json:"list"`
				Bean struct {
					TargetPlanning *model.UpgradeTargetPlanning `json:"target_planning"`
				} `json:"bean"`
			}
			require.NoError(t, json.Unmarshal(w.Body.Bytes(), &body))
			require.Equal(t, h.planning, body.Bean.TargetPlanning)
			require.Len(t, body.List, 1)
			require.Equal(t, "Failed", body.List[0].Status, "future-target status must remain truthful")
			if targets != "" {
				require.Len(t, h.planningTargets, 1, "planning added unrequested targets")
				require.Len(t, h.statusTargets, 1, "status added unrequested targets")
				require.Equal(t, "registry.local/rbd-api:v6.13.0", h.planningTargets["rbd-api"])
				require.Equal(t, h.planningTargets, h.statusTargets)
			}
		})
	}
}

// capability_id: rainbond.upgrade.http-target-planning
func TestUpgradePlanningHTTPFailsSafelyOnUnknownObservation(t *testing.T) {
	for _, test := range []struct {
		name                   string
		planning               *model.UpgradeTargetPlanning
		planningErr, statusErr error
		wantStatusCalls        int
	}{
		{name: "observation error", planningErr: errors.New("unsafe upstream details")},
		{name: "empty result"},
		{name: "status error", planning: planningHTTPFixture(), statusErr: errors.New("unsafe upstream details"), wantStatusCalls: 1},
	} {
		t.Run(test.name, func(t *testing.T) {
			h := &planningHTTPHandler{planning: test.planning, planningErr: test.planningErr, statusErr: test.statusErr}
			w := httptest.NewRecorder()
			(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status?planning=true", nil))
			require.Equal(t, http.StatusBadGateway, w.Code, w.Body.String())
			require.NotContains(t, w.Body.String(), "unsafe upstream details")
			require.Equal(t, test.wantStatusCalls, h.statusCalls)
			require.NotContains(t, w.Body.String(), "target_planning")
		})
	}
	h := &planningHTTPHandler{planning: planningHTTPFixture()}
	w := httptest.NewRecorder()
	(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status?planning=true&targets=%7B%7D", nil))
	require.Equal(t, http.StatusBadRequest, w.Code)
	require.Zero(t, h.planningCalls)
	require.Zero(t, h.statusCalls)
}
