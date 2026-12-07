package exector

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/db/model"
)

// capability_id: rainbond.vm-build.trusted-source-media
func TestVMSourceMediaComesFromInspectedBytes(t *testing.T) {
	for _, tc := range []struct {
		name, file, want string
		bytes            []byte
	}{
		{"renamed ISO", "installer.img", "iso", mediaISOFixture()},
		{"raw", "system.raw", "disk", make([]byte, 512)},
		{"legacy unknown ISO", "installer.iso", "", make([]byte, 512)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, tc.file), tc.bytes, 0600); err != nil {
				t.Fatal(err)
			}
			_, _, media, err := renderVMSourceDockerfileWithMedia(dir, tc.file)
			if err != nil || media != tc.want {
				t.Fatalf("media=%q err=%v", media, err)
			}
		})
	}
	// A task body cannot provide the server-only result.
	_ = fixtureExistingVM(t, "team:source")
	item := NewVMBuildItem([]byte(`{"vm_source_media":"iso","actual_media":"iso"}`))
	if item.sourceMedia != "" {
		t.Fatal("request supplied trusted media")
	}
}

func mediaISOFixture() []byte {
	data := make([]byte, 18*2048)
	data[16*2048] = 1
	copy(data[16*2048+1:], "CD001")
	data[16*2048+6] = 1
	data[17*2048] = 255
	copy(data[17*2048+1:], "CD001")
	data[17*2048+6] = 1
	return data
}

// capability_id: rainbond.vm-build.trusted-source-media
func TestExistingVMInheritsOnlyCurrentSameTenantSuccessfulArtifactMedia(t *testing.T) {
	for _, tc := range []struct {
		name, tenant, status, kind, path, media string
		active, want                            bool
	}{
		{"trusted", "tenant", "success", "build_from_vm", "goodrain.me/team:source", "iso", true, true},
		{"foreign tenant", "other", "success", "build_from_vm", "goodrain.me/team:source", "iso", true, false},
		{"failed", "tenant", "failure", "build_from_vm", "goodrain.me/team:source", "iso", true, false},
		{"different artifact", "tenant", "success", "build_from_vm", "goodrain.me/team:other", "iso", true, false},
		{"legacy", "tenant", "success", "build_from_vm", "goodrain.me/team:source", "", true, false},
		{"retired", "tenant", "success", "build_from_vm", "goodrain.me/team:source", "iso", false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := fixtureExistingVM(t, "team:source")
			source := f.source
			source.Kind = tc.kind
			source.FinalStatus = tc.status
			source.DeliveredPath = tc.path
			source.VMSourceMedia = tc.media
			if err := f.state.database.Save(&source).Error; err != nil {
				t.Fatal(err)
			}
			current := "other-version"
			if tc.active {
				current = source.BuildVersion
			}
			if err := f.state.database.Create(&model.TenantServices{ServiceID: source.ServiceID, TenantID: tc.tenant, DeployVersion: current, ExtendMethod: "vm"}).Error; err != nil {
				t.Fatal(err)
			}
			f.executor.buildFromVM(f.task)
			own := f.ownVersion(t)
			want := ""
			if tc.want {
				want = "iso"
			}
			if own.FinalStatus != "success" || own.VMSourceMedia != want {
				t.Fatalf("own=%#v", own)
			}
			var original model.VersionInfo
			if err := f.state.database.Where("ID = ?", source.ID).Take(&original).Error; err != nil {
				t.Fatal(err)
			}
			before, _ := json.Marshal(source)
			after, _ := json.Marshal(original)
			if string(before) != string(after) {
				t.Fatal("source version was rewritten")
			}
		})
	}
}

// capability_id: rainbond.vm-build.trusted-source-media
func TestVMSourceMediaAndArtifactCommitTogether(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprint(fail), func(t *testing.T) {
			f := fixtureExistingVM(t, "team:source")
			body := map[string]interface{}{}
			if err := json.Unmarshal(f.task.TaskBody, &body); err != nil {
				t.Fatal(err)
			}
			body["vm_image_source"] = "https://fixture.invalid/installer.img"
			input, _ := json.Marshal(body)
			admission, err := admitBuild(f.state.database, "vm", "media-store-task", input)
			if err != nil {
				t.Fatal(err)
			}
			defer admission.finish(true)
			v := NewVMBuildItem(input)
			v.cleanupAdmission = admission
			v.sourceMedia = "iso"
			f.state.failStore = fail
			err = v.storeVersionInfo("goodrain.me/team:source")
			own := f.ownVersion(t)
			if fail {
				if err == nil || own.VMSourceMedia != "" || own.FinalStatus != "" || own.DeliveredPath != "" {
					t.Fatal("failed persistence exposed media/artifact")
				}
			} else if err != nil || own.VMSourceMedia != "iso" || own.FinalStatus != "success" || own.DeliveredPath != "goodrain.me/team:source" || own.RepoURL != body["vm_image_source"] {
				t.Fatalf("media commit failed: %v %#v", err, own)
			}
		})
	}
}
