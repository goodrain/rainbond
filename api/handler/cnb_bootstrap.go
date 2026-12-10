package handler

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func freezeCNBEnvironment(ctx context.Context, body map[string]interface{}) error {
	return freezeCNBEnvironmentWith(ctx, body, cnbruntime.CurrentSnapshot, loadCNBBootstrap)
}

func freezeCNBEnvironmentWith(ctx context.Context, body map[string]interface{}, loadSnapshot func() (*cnbruntime.Snapshot, error), loadBootstrap func(context.Context) (*cnbruntime.Bootstrap, error)) error {
	snapshot, err := loadSnapshot()
	if err != nil {
		return fmt.Errorf("current CNB environment is unavailable: %w", err)
	}
	if snapshot != nil {
		body["cnb_snapshot_id"] = snapshot.ID
		return nil
	}
	bootstrap, err := loadBootstrap(ctx)
	if err != nil {
		return fmt.Errorf("capture current CNB environment: %w", err)
	}
	if err := bootstrap.Validate(); err != nil {
		return err
	}
	body["cnb_snapshot_id"] = cnbruntime.LegacyRelease
	body["cnb_bootstrap"] = bootstrap
	return nil
}

func loadCNBBootstrap(ctx context.Context) (*cnbruntime.Bootstrap, error) {
	proxy := GetBuilderProxy()
	if proxy == nil {
		return nil, fmt.Errorf("builder capability source is unavailable")
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://builder/v2/builder/cnb-runtime", nil)
	if err != nil {
		return nil, err
	}
	response, err := proxy.Do(request)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("builder capability source is not ready")
	}
	var envelope struct {
		Bean cnbruntime.Capabilities `json:"bean"`
	}
	if err := json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(&envelope); err != nil || envelope.Bean.Version != 1 || envelope.Bean.Bootstrap == nil {
		return nil, fmt.Errorf("builder has no matching frozen bootstrap metadata; reload configuration")
	}
	bootstrap := envelope.Bean.Bootstrap
	if err := bootstrap.Validate(); err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(envelope.Bean.Languages, bootstrap.Capability().Languages) {
		return nil, fmt.Errorf("builder environment changed during capture; reload configuration")
	}
	return bootstrap, nil
}

// CaptureCNBBootstrap reads the trusted builder's actual current baseline for
// first-use offline upgrade initialization. It never infers an environment from
// the API process's own compiled defaults.
func CaptureCNBBootstrap(ctx context.Context) (*cnbruntime.Bootstrap, error) {
	if cnbruntime.MemoryEnabled() {
		selected, err := cnbruntime.CurrentSelection()
		if err != nil {
			return nil, err
		}
		images := map[string]cnbruntime.Images{}
		for language := range selected.Catalog() {
			images[language] = selected.Images
		}
		// This legacy evidence envelope does not claim producer release proof.
		baseline := &cnbruntime.Bootstrap{SchemaVersion: 1, ReleaseVersion: cnbruntime.LegacyRelease, Catalog: selected.Catalog(), ExpectedImages: images, ActualImages: images, DependencyMirror: constants.CNBDependencyMirror, NginxBuildpackVersion: constants.CNBNginxBuildpackVersion}
		if err := baseline.Validate(); err != nil {
			return nil, err
		}
		return baseline, nil
	}
	return loadCNBBootstrap(ctx)
}
