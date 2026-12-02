package model

import (
	"encoding/json"
	"testing"
)

// capability_id: rainbond.vm-build.trusted-source-media
func TestVersionMediaCannotBeImportedFromClientJSON(t *testing.T) {
	for _, media := range []string{"iso", "disk", "other"} {
		var version VersionInfo
		if err := json.Unmarshal([]byte(`{"service_id":"s","vm_source_media":"`+media+`","delivered_path":"host/image:v1"}`), &version); err != nil {
			t.Fatal(err)
		}
		if version.VMSourceMedia != "" || version.ServiceID != "s" || version.DeliveredPath != "host/image:v1" {
			t.Fatalf("untrusted media imported: %#v", version)
		}
	}
	version := VersionInfo{VMSourceMedia: "iso"}
	raw, err := json.Marshal(version)
	if err != nil {
		t.Fatal(err)
	}
	var response map[string]interface{}
	if err := json.Unmarshal(raw, &response); err != nil {
		t.Fatal(err)
	}
	if response["vm_source_media"] != "iso" {
		t.Fatal("trusted response media missing")
	}
}
