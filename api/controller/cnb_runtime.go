package controller

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

func loadBuilderRuntime(ctx context.Context) *cnbruntime.Capabilities {
	proxy := handler.GetBuilderProxy()
	if proxy == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://builder/v2/builder/cnb-runtime", nil)
	if err != nil {
		return nil
	}
	response, err := proxy.Do(request)
	if err != nil {
		return nil
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil
	}
	var envelope struct {
		Bean cnbruntime.Capabilities `json:"bean"`
	}
	if json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(&envelope) != nil || envelope.Bean.Version != 1 {
		return nil
	}
	return &envelope.Bean
}

func bindBuilderRuntime(rows []*languageVersionResponse, capability *cnbruntime.Capabilities) {
	snapshot, err := cnbruntime.CurrentSnapshot()
	bindBuilderRuntimeForSnapshot(rows, capability, snapshot, err)
}

func bindBuilderRuntimeForSnapshot(rows []*languageVersionResponse, capability *cnbruntime.Capabilities, snapshot *cnbruntime.Snapshot, snapshotErr error) {
	expectedManifest, expectedLock := constants.CNBReleaseManifestSHA256, constants.CNBReleaseLockSHA256
	if snapshot != nil {
		expectedManifest, expectedLock = snapshot.ManifestSHA256, snapshot.LockSHA256
	}
	for _, row := range rows {
		if row == nil || row.IsAvailable == nil {
			continue
		}
		metadata := cnbruntime.Language{State: "unknown"}
		if capability != nil {
			key := cnbLanguageKey(row.Lang)
			if actual, exists := capability.Languages[key]; exists {
				metadata = actual
				if actual.State == "verified" {
					available := false
					for _, version := range actual.Versions {
						if version.Version == row.Version {
							available = true
							break
						}
					}
					row.IsAvailable = &available
					architectures := append([]string{}, actual.SupportedArchitectures...)
					row.SupportedArchitectures = &architectures
					if snapshotErr != nil || capability.ManifestSHA256 != expectedManifest || capability.LockSHA256 != expectedLock {
						metadata.State = "updating"
					}
				}
			}
		}
		row.CNBRuntime = &metadata
	}
}

// bindAPISelection uses the same atomic view for availability and runtime metadata.
func bindAPISelection(rows []*languageVersionResponse, selected *cnbruntime.Selection, architectures ...string) {
	preferredVersions := map[string]string{}
	for _, row := range rows {
		if row != nil && row.FirstChoice {
			preferredVersions[row.Lang] = row.Version
		}
	}
	catalog := selected.Catalog()
	arch := ""
	if len(architectures) > 0 {
		arch = architectures[0]
	}
	switch arch {
	case "x86_64", "x64":
		arch = "amd64"
	case "aarch64":
		arch = "arm64"
	}
	for _, row := range rows {
		if row == nil || row.IsAvailable == nil {
			continue
		}
		key := cnbLanguageKey(row.Lang)
		metadata := catalog[key]
		archs := selected.VersionArchitectures(key, row.Version)
		available := len(archs) > 0
		row.IsAvailable = &available
		row.SupportedArchitectures = &archs
		row.CNBRuntime = &metadata
		if arch != "" {
			// Return a response copy; target defaults do not change global admin policy.
			copied := *row.EnterpriseLanguageVersion
			row.EnterpriseLanguageVersion = &copied
			preferred := preferredVersions[row.Lang]
			supportedPreferred := false
			for _, v := range selected.Architectures[arch][key] {
				if v.Version == preferred {
					supportedPreferred = true
				}
			}
			if preferred != "" && !supportedPreferred {
				copied.FirstChoice = false
				for _, v := range selected.Architectures[arch][key] {
					if v.Version == row.Version && v.Default {
						copied.FirstChoice = true
					}
				}
			}
		}
	}
}
