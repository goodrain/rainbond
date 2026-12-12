package cnbruntime

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sort"
	"sync"

	"github.com/goodrain/rainbond/util/constants"
)

// Selection is published by the API only after both image copies and all
// architecture-specific image config inventories have been verified.
type Selection struct {
	Images                Images                                       `json:"images"`
	NginxBuildpackVersion string                                       `json:"nginx_buildpack_version,omitempty"`
	Architectures         map[string]map[string][]constants.CNBVersion `json:"architectures"`
}

var memory struct {
	sync.RWMutex
	enabled   bool
	selection *Selection
	reason    error
}

// EnableMemory isolates online source builds from legacy offline evidence/CMs.
// The restore function is intended for tests; processes enable it once at startup.
func EnableMemory() func() {
	memory.Lock()
	oldEnabled, oldSelection, oldReason := memory.enabled, memory.selection, memory.reason
	memory.enabled = true
	memory.selection = nil
	memory.reason = fmt.Errorf("build environment is preparing")
	memory.Unlock()
	return func() {
		memory.Lock()
		memory.enabled, memory.selection, memory.reason = oldEnabled, oldSelection, oldReason
		memory.Unlock()
	}
}

// MemoryEnabled reports whether this process uses the API-owned selection.
func MemoryEnabled() bool { memory.RLock(); defer memory.RUnlock(); return memory.enabled }

// CurrentSelection returns an isolated view without network or Kubernetes IO.
func CurrentSelection() (*Selection, error) {
	memory.RLock()
	defer memory.RUnlock()
	if memory.selection == nil {
		if memory.reason != nil {
			return nil, memory.reason
		}
		return nil, fmt.Errorf("build environment is not prepared")
	}
	return cloneSelection(memory.selection), nil
}

func cloneSelection(value *Selection) *Selection {
	b, _ := json.Marshal(value)
	var result Selection
	_ = json.Unmarshal(b, &result)
	return &result
}

// MarkSelectionUnavailable never exposes half a newly prepared image pair.
func MarkSelectionUnavailable(reason error) {
	memory.Lock()
	defer memory.Unlock()
	memory.selection = nil
	memory.reason = reason
}

// PublishSelection atomically replaces the complete in-memory environment.
func PublishSelection(selection *Selection) error {
	if selection == nil || digest(selection.Images.Builder) == "" || digest(selection.Images.Run) == "" || len(selection.Architectures) == 0 {
		return fmt.Errorf("incomplete prepared build environment")
	}
	for arch, languages := range selection.Architectures {
		if (arch != "amd64" && arch != "arm64") || len(languages) == 0 {
			return fmt.Errorf("invalid prepared architecture inventory")
		}
		for _, versions := range languages {
			defaults := 0
			for _, v := range versions {
				if v.Default {
					defaults++
				}
			}
			if len(versions) == 0 || defaults != 1 {
				return fmt.Errorf("invalid prepared runtime defaults")
			}
		}
	}
	memory.Lock()
	defer memory.Unlock()
	memory.selection = cloneSelection(selection)
	memory.reason = nil
	return nil
}

// Catalog merges only versions present in real target architecture configs.
func (s *Selection) Catalog() map[string]Language {
	result := map[string]Language{}
	archs := make([]string, 0, len(s.Architectures))
	for arch := range s.Architectures {
		archs = append(archs, arch)
	}
	sort.Strings(archs)
	for _, arch := range archs {
		for key, versions := range s.Architectures[arch] {
			l := result[key]
			l.State = "verified"
			l.BuilderDigest = digest(s.Images.Builder)
			l.RunDigest = digest(s.Images.Run)
			images := s.Images
			l.Images = &images
			hash := sha256.Sum256([]byte(l.BuilderDigest + "/" + l.RunDigest + "/" + key))
			l.Identity = hex.EncodeToString(hash[:])
			l.SupportedArchitectures = append(l.SupportedArchitectures, arch)
			for _, v := range versions {
				exists := false
				for _, old := range l.Versions {
					if v.Version == old.Version {
						exists = true
						break
					}
				}
				if !exists {
					if len(l.Versions) > 0 {
						for _, old := range l.Versions {
							if old.Default {
								v.Default = false
							}
						}
					}
					l.Versions = append(l.Versions, v)
				}
			}
			result[key] = l
		}
	}
	return result
}

// VersionArchitectures reports actual support, including architecture-specific PHP.
func (s *Selection) VersionArchitectures(language, version string) []string {
	result := []string{}
	for arch, languages := range s.Architectures {
		for _, v := range languages[language] {
			if v.Version == version {
				result = append(result, arch)
				break
			}
		}
	}
	sort.Strings(result)
	return result
}
