package cleanup

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestNodeImageMetadataAndDesiredReferences(t *testing.T) {
	m := NodeImageMetadata{Protocol: 1, ID: "sha256:" + strings.Repeat("a", 64), Tags: []string{"example/app:old"}, Digests: []string{"example/app@sha256:" + strings.Repeat("b", 64)}, Size: 123}
	f, err := m.Fingerprint()
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(m)
	if _, err := DecodeNodeImageMetadata(string(raw), strings.Repeat("a", 64), f); err != nil {
		t.Fatal(err)
	}
	if _, err := DecodeNodeImageMetadata(string(raw), strings.Repeat("c", 64), f); err == nil {
		t.Fatal("changed native image accepted")
	}
	for _, name := range []string{m.ID, "docker.io/example/app:old", "mirror.test/app@sha256:" + strings.Repeat("b", 64)} {
		found, err := NodeImageReferenced(m, RegionReferenceInventory{Complete: true, Images: []string{name}})
		if err != nil || !found {
			t.Fatal("desired image reference lost", name, err)
		}
	}
	if found, err := NodeImageReferenced(m, RegionReferenceInventory{Complete: true, Images: []string{"example/app:new"}}); err != nil || found {
		t.Fatal("unrelated tag incorrectly protected")
	}
	if _, err := NodeImageReferenced(m, RegionReferenceInventory{}); err == nil {
		t.Fatal("incomplete references treated as empty")
	}
}
