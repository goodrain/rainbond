package controller

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/goodrain/rainbond/api/handler"
	dbmodel "github.com/goodrain/rainbond/db/model"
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

var cnbCanonicalLanguages = []struct {
	key  string
	name string
}{
	{key: "java", name: "openJDK"},
	{key: "nodejs", name: "node"},
	{key: "python", name: "python"},
	{key: "golang", name: "golang"},
	{key: "dotnet", name: "dotnet"},
	{key: "php", name: "php"},
}

func normalizeCNBArchParam(arch string) string {
	switch strings.ToLower(strings.TrimSpace(arch)) {
	case "x86_64", "x64":
		return "amd64"
	case "aarch64":
		return "arm64"
	default:
		return strings.ToLower(strings.TrimSpace(arch))
	}
}

// selectionLangVersionResponses synthesizes the compatible /v2/cluster/langVersion
// payload directly from the prepared CNB selection without reading or writing the
// legacy enterprise_language_version table.
func selectionLangVersionResponses(selected *cnbruntime.Selection, language, show, architecture string) []*languageVersionResponse {
	result := []*languageVersionResponse{}
	if selected == nil {
		return result
	}
	// Preserve legacy ListVersionByLanguageAndStrategy semantics: any non-empty
	// `show` query parameter filters to visible (Show == true) entries.
	onlyShown := strings.TrimSpace(show) != ""
	arch := normalizeCNBArchParam(architecture)
	catalog := selected.Catalog()

	requestedKey := ""
	if strings.TrimSpace(language) != "" {
		requestedKey = cnbLanguageKey(language)
		if requestedKey == "" {
			return result
		}
	}

	for _, entry := range cnbCanonicalLanguages {
		if requestedKey != "" && entry.key != requestedKey {
			continue
		}
		metadata, exists := catalog[entry.key]
		if !exists || len(metadata.Versions) == 0 {
			continue
		}

		if arch != "" {
			archVersions := selected.Architectures[arch][entry.key]
			if len(archVersions) > 0 {
				// Emit only versions actually supported on the requested architecture,
				// with first_choice and embedded cnb_runtime.versions strictly derived
				// from that architecture.
				archRuntimeMeta := metadata
				archRuntimeMeta.Versions = append([]constants.CNBVersion(nil), archVersions...)
				for _, v := range archVersions {
					archs := selected.VersionArchitectures(entry.key, v.Version)
					available := true
					runtimeMeta := archRuntimeMeta
					result = append(result, &languageVersionResponse{
						EnterpriseLanguageVersion: &dbmodel.EnterpriseLanguageVersion{
							Lang:          entry.name,
							Version:       v.Version,
							BuildStrategy: dbmodel.LongVersionBuildStrategyCNB,
							FirstChoice:   v.Default,
							System:        true,
							Show:          true,
							IsAllowed:     true,
						},
						IsAvailable:            &available,
						SupportedArchitectures: &archs,
						CNBRuntime:             &runtimeMeta,
					})
				}
			} else if !onlyShown {
				// Language exists only on other architectures (e.g. amd64-only PHP queried for arm64).
				// Expose non-selectable metadata rows when unfiltered so Console/UI see the real
				// supported architectures and verified runtime state without offering any selectable
				// version for this arch.
				for _, v := range metadata.Versions {
					archs := selected.VersionArchitectures(entry.key, v.Version)
					available := len(archs) > 0
					runtimeMeta := metadata
					result = append(result, &languageVersionResponse{
						EnterpriseLanguageVersion: &dbmodel.EnterpriseLanguageVersion{
							Lang:          entry.name,
							Version:       v.Version,
							BuildStrategy: dbmodel.LongVersionBuildStrategyCNB,
							FirstChoice:   false,
							System:        true,
							Show:          false,
							IsAllowed:     false,
						},
						IsAvailable:            &available,
						SupportedArchitectures: &archs,
						CNBRuntime:             &runtimeMeta,
					})
				}
			}
			continue
		}

		// No specific architecture requested: return the merged catalog with exact
		// per-version supported architectures.
		for _, v := range metadata.Versions {
			archs := selected.VersionArchitectures(entry.key, v.Version)
			available := len(archs) > 0
			runtimeMeta := metadata
			result = append(result, &languageVersionResponse{
				EnterpriseLanguageVersion: &dbmodel.EnterpriseLanguageVersion{
					Lang:          entry.name,
					Version:       v.Version,
					BuildStrategy: dbmodel.LongVersionBuildStrategyCNB,
					FirstChoice:   v.Default,
					System:        true,
					Show:          true,
					IsAllowed:     true,
				},
				IsAvailable:            &available,
				SupportedArchitectures: &archs,
				CNBRuntime:             &runtimeMeta,
			})
		}
	}
	return result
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
