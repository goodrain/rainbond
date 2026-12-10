package cleanup

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestNodeImageIntentSeparatesDirectoryAdmission(t *testing.T) {
	var image, directory NodeJobIntent
	raw := `{"node_uid":"node-uid","entry":"` + strings.Repeat("a", 64) + `","fingerprint":"` + strings.Repeat("b", 64) + `","resource_type":"images"}`
	if err := json.Unmarshal([]byte(raw), &image); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(strings.Replace(raw, `,"resource_type":"images"`, "", 1)), &directory); err != nil {
		t.Fatal(err)
	}
	if nodeJobScope(image) == nodeJobScope(directory) || nodeJobTarget(image) == nodeJobTarget(directory) {
		t.Fatal("image deletion must not reuse directory admission identity")
	}
}
