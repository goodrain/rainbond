package handler

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.bootstrap-enqueue-admission
func TestFreezeCNBEnvironmentRefusesUnavailableLegacyConfiguration(t *testing.T) {
	body := map[string]interface{}{}
	err := freezeCNBEnvironmentWith(context.Background(), body, func() (*cnbruntime.Snapshot, error) { return nil, nil }, func(context.Context) (*cnbruntime.Bootstrap, error) { return nil, errors.New("builder unavailable") })
	if err == nil {
		t.Fatal("new CNB request admitted without its actual builder configuration")
	}
	if _, ok := body["cnb_snapshot_id"]; ok {
		t.Fatal("failed capture left a usable fallback identity")
	}
}

type cnbAdmissionProxy struct {
	response string
	status   int
}

func (p cnbAdmissionProxy) Proxy(http.ResponseWriter, *http.Request) {}
func (p cnbAdmissionProxy) UpdateEndpoints(...string)                {}
func (p cnbAdmissionProxy) Do(*http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: p.status, Body: io.NopCloser(strings.NewReader(p.response))}, nil
}

func enqueueBootstrapFixture() *cnbruntime.Bootstrap {
	return &cnbruntime.Bootstrap{SchemaVersion: 1, ReleaseVersion: cnbruntime.LegacyRelease,
		Catalog:        map[string]cnbruntime.Language{"nodejs": {Versions: []constants.CNBVersion{{Version: "22.1.0", Default: true}}, SupportedArchitectures: []string{"amd64"}}},
		ExpectedImages: map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/builder:v1", Run: "goodrain.me/run:v1"}}, ActualImages: map[string]cnbruntime.Images{"nodejs": {Builder: "goodrain.me/builder:v1", Run: "goodrain.me/run:v1"}}, DependencyMirror: "file://../../../../grdata/cnb", NginxBuildpackVersion: "1.3.8"}
}

// capability_id: rainbond.cnb.bootstrap-enqueue-admission
func TestFreezeCNBEnvironmentCapturesBuilderMetadataWithoutPromotingOverrides(t *testing.T) {
	oldProxy := builderProxy
	defer func() { builderProxy = oldProxy }()
	for _, custom := range []bool{false, true} {
		frozen := enqueueBootstrapFixture()
		if custom {
			images := frozen.ActualImages["nodejs"]
			images.Builder = "goodrain.me/custom:v2"
			frozen.ActualImages["nodejs"] = images
		}
		capability := frozen.Capability()
		capability.Bootstrap = frozen
		data, err := json.Marshal(map[string]interface{}{"bean": capability})
		if err != nil {
			t.Fatal(err)
		}
		builderProxy = cnbAdmissionProxy{response: string(data), status: http.StatusOK}
		body := map[string]interface{}{}
		if err := freezeCNBEnvironmentWith(context.Background(), body, func() (*cnbruntime.Snapshot, error) { return nil, nil }, loadCNBBootstrap); err != nil {
			t.Fatal(err)
		}
		captured, ok := body["cnb_bootstrap"].(*cnbruntime.Bootstrap)
		if !ok || body["cnb_snapshot_id"] != cnbruntime.LegacyRelease {
			t.Fatal("queue did not retain actual builder metadata")
		}
		got := captured.Capability().Languages["nodejs"]
		if custom && got.State != "unknown" {
			t.Fatal("unverified override became verified during admission")
		}
		if !custom && got.State != "verified" {
			t.Fatal("original capability was not retained")
		}
	}
}

// capability_id: rainbond.cnb.bootstrap-enqueue-admission
func TestFreezeCNBEnvironmentRejectsMissingOrInconsistentBuilderEvidence(t *testing.T) {
	oldProxy := builderProxy
	defer func() { builderProxy = oldProxy }()
	for _, response := range []string{`{}`, `{"bean":{"version":1}}`, `invalid JSON`} {
		builderProxy = cnbAdmissionProxy{response: response, status: http.StatusOK}
		if _, err := loadCNBBootstrap(context.Background()); err == nil {
			t.Fatal("builder without frozen metadata admitted")
		}
	}
	frozen := enqueueBootstrapFixture()
	capability := frozen.Capability()
	capability.Bootstrap = frozen
	capability.Languages = nil
	data, err := json.Marshal(map[string]interface{}{"bean": capability})
	if err != nil {
		t.Fatal(err)
	}
	builderProxy = cnbAdmissionProxy{response: string(data), status: http.StatusOK}
	if _, err := loadCNBBootstrap(context.Background()); err == nil {
		t.Fatal("inconsistent builder response admitted")
	}
	builderProxy = cnbAdmissionProxy{status: http.StatusServiceUnavailable}
	if _, err := loadCNBBootstrap(context.Background()); err == nil {
		t.Fatal("unavailable builder admitted")
	}
}

// capability_id: rainbond.cnb.bootstrap-enqueue-admission
func TestFreezeCNBEnvironmentUsesAcceptedImportedIdentity(t *testing.T) {
	body := map[string]interface{}{}
	err := freezeCNBEnvironmentWith(context.Background(), body, func() (*cnbruntime.Snapshot, error) { return &cnbruntime.Snapshot{ID: "accepted-id"}, nil }, func(context.Context) (*cnbruntime.Bootstrap, error) {
		t.Fatal("imported environments must use persistent snapshots")
		return nil, nil
	})
	if err != nil || body["cnb_snapshot_id"] != "accepted-id" {
		t.Fatalf("snapshot freeze = %v, %v", body, err)
	}
}
