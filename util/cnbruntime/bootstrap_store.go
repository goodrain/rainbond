package cnbruntime

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"

	"github.com/goodrain/rainbond/util/constants"
)

// SnapshotFromBootstrap persists the currently configured environment without
// downloading or changing its resources. Unpinned tags remain tags, and custom
// images retain their original unknown capability state. platformRange is a
// caller-supplied software protocol support boundary, not package evidence.
func SnapshotFromBootstrap(bootstrap *Bootstrap, platformRange string) (*Snapshot, error) {
	snapshot, err := bootstrapSnapshot(bootstrap, platformRange)
	if err != nil {
		return nil, err
	}
	if err := snapshot.Validate(); err != nil {
		return nil, err
	}
	return snapshot, nil
}

func bootstrapSnapshot(bootstrap *Bootstrap, platformRange string) (*Snapshot, error) {
	if err := bootstrap.Validate(); err != nil {
		return nil, err
	}
	data, err := json.Marshal(bootstrap)
	if err != nil {
		return nil, err
	}
	var frozen Bootstrap
	if err := json.Unmarshal(data, &frozen); err != nil {
		return nil, err
	}
	digest := sha256.Sum256(data)
	id := hex.EncodeToString(digest[:])
	snapshot := &Snapshot{SchemaVersion: 1, ID: id, Version: "bootstrap-" + id[:12], PlatformRange: platformRange, Protocol: 1,
		ManifestSHA256: frozen.ManifestSHA256, LockSHA256: frozen.LockSHA256,
		Images: map[string]string{}, Languages: map[string][]constants.CNBVersion{}, Architectures: map[string][]string{}, DependencyMirrors: map[string]string{},
		NginxBuildpackVersion: frozen.NginxBuildpackVersion, Bootstrap: &frozen}
	languages := make([]string, 0, len(frozen.Catalog))
	for language := range frozen.Catalog {
		languages = append(languages, language)
	}
	sort.Strings(languages)
	for _, language := range languages {
		capability := frozen.Catalog[language]
		snapshot.Languages[language] = append([]constants.CNBVersion{}, capability.Versions...)
		snapshot.Architectures[language] = append([]string{}, capability.SupportedArchitectures...)
		for _, architecture := range capability.SupportedArchitectures {
			snapshot.DependencyMirrors[architecture] = frozen.DependencyMirror
		}
		builder, run := "builder", "run"
		if language == "php" {
			builder, run = "php_builder", "php_run"
		}
		images := frozen.ActualImages[language]
		if existing := snapshot.Images[builder]; existing != "" && existing != images.Builder {
			return nil, fmt.Errorf("bootstrap language builders do not share the configured image role")
		}
		if existing := snapshot.Images[run]; existing != "" && existing != images.Run {
			return nil, fmt.Errorf("bootstrap language run images do not share the configured image role")
		}
		snapshot.Images[builder], snapshot.Images[run] = images.Builder, images.Run
	}
	return snapshot, nil
}

// EnsureBootstrap establishes a baseline once, before an independent platform
// update. It never replaces an already active imported or bootstrap environment.
// Missing historical active state remains an error rather than being repaired
// from whichever binary happens to be running now.
func (s *SnapshotStore) EnsureBootstrap(ctx context.Context, bootstrap *Bootstrap, platformRange string) (*Snapshot, string, error) {
	active, revision, err := s.Active(ctx)
	if errors.Is(err, ErrInitialActivationPending) {
		return s.resumeInitialActivation(ctx)
	}
	if err != nil {
		return nil, "", err
	}
	if active != nil {
		if err := s.commitInitialActivation(ctx, active.ID); err != nil {
			return nil, "", err
		}
		return active, revision, nil
	}
	baseline, err := SnapshotFromBootstrap(bootstrap, platformRange)
	if err != nil {
		return nil, "", err
	}
	if err = s.Save(ctx, baseline); err != nil {
		return nil, "", err
	}
	if _, err = s.Activate(ctx, baseline.ID, ""); err != nil {
		if errors.Is(err, ErrInitialActivationPending) {
			return s.resumeInitialActivation(ctx)
		}
		// A concurrent activation wins; it must never be overwritten by a fresh
		// baseline captured just before that activation completed.
		current, currentRevision, currentErr := s.Active(ctx)
		if currentErr == nil && current != nil {
			if commitErr := s.commitInitialActivation(ctx, current.ID); commitErr != nil {
				return nil, "", commitErr
			}
			return current, currentRevision, nil
		}
		return nil, "", err
	}
	return s.Active(ctx)
}
