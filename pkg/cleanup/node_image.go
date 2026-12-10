package cleanup

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"sort"
	"strings"

	"github.com/docker/distribution/reference"
)

// NodeImageMetadata has the same canonical fingerprint as the native CRI
// collector. The helper rechecks it against CRI immediately before deletion.
type NodeImageMetadata struct {
	Protocol int      `json:"protocol"`
	ID       string   `json:"id"`
	Tags     []string `json:"tags"`
	Digests  []string `json:"digests"`
	Size     uint64   `json:"size"`
}

func (m NodeImageMetadata) Fingerprint() (string, error) {
	if m.Protocol != 1 || !registryDeletionDigest.MatchString(m.ID) || len(m.Tags) > 1000 || len(m.Digests) > 1000 {
		return "", ErrCoordinationChanged
	}
	for _, names := range [][]string{m.Tags, m.Digests} {
		for _, name := range names {
			if name == "" || len(name) > 512 || strings.ContainsRune(name, 0) {
				return "", ErrCoordinationChanged
			}
		}
	}
	m.Tags = append([]string(nil), m.Tags...)
	m.Digests = append([]string(nil), m.Digests...)
	sort.Strings(m.Tags)
	sort.Strings(m.Digests)
	raw, err := json.Marshal(m)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:]), nil
}

func DecodeNodeImageMetadata(raw, entry, fingerprint string) (NodeImageMetadata, error) {
	var m NodeImageMetadata
	if len(raw) == 0 || len(raw) > 65536 {
		return m, ErrCoordinationChanged
	}
	d := json.NewDecoder(bytes.NewBufferString(raw))
	d.DisallowUnknownFields()
	if d.Decode(&m) != nil || d.Decode(new(any)) != io.EOF || m.ID != "sha256:"+entry {
		return m, ErrCoordinationChanged
	}
	f, err := m.Fingerprint()
	if err != nil || f != fingerprint {
		return NodeImageMetadata{}, ErrCoordinationChanged
	}
	return m, nil
}

func imageAliasKeys(name string) []string {
	for _, prefix := range []string{"docker-pullable://", "containerd://", "docker://", "cri-o://"} {
		name = strings.TrimPrefix(name, prefix)
	}
	keys := []string{name}
	if named, err := reference.ParseNormalizedNamed(name); err == nil {
		keys = append(keys, reference.TagNameOnly(named).String())
		if digested, ok := named.(reference.Digested); ok {
			keys = append(keys, digested.Digest().String())
		}
	}
	return keys
}

// NodeImageReferenced includes desired, paused and historical platform image
// references. A CRI image ID can be a config digest, so tags and repository
// manifest digests must also be compared rather than equating the two IDs.
func NodeImageReferenced(m NodeImageMetadata, refs RegionReferenceInventory) (bool, error) {
	if !refs.Complete {
		return false, ErrCoordinationUnavailable
	}
	aliases := map[string]bool{}
	for _, name := range append(append([]string{m.ID}, m.Tags...), m.Digests...) {
		for _, key := range imageAliasKeys(name) {
			aliases[key] = true
		}
	}
	for _, name := range refs.Images {
		for _, key := range imageAliasKeys(name) {
			if aliases[key] {
				return true, nil
			}
		}
	}
	return false, nil
}
