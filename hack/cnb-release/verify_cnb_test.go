//go:build ignore

package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"github.com/rainbond/rainbond-offline-installer/pkg/config/v1alpha1"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestOriginalROILoaderSelectsOnlyNativeDependenciesAndAllImages(t *testing.T) {
	root := t.TempDir()
	native := runtime.GOARCH
	other := "amd64"
	if native == other {
		other = "arm64"
	}
	content := map[string][]byte{"dependencies-" + native: []byte("actual native SDK fixture"), "dependencies-" + other: []byte("unused opposite SDK fixture"), "images-all": []byte("actual shared image fixture")}
	sum := func(data []byte) string { value := sha256.Sum256(data); return hex.EncodeToString(value[:]) }
	records := []map[string]string{}
	for _, selector := range [][2]string{{"dependencies", "amd64"}, {"dependencies", "arm64"}, {"images", "all"}} {
		key := selector[0] + "-" + selector[1]
		name := key + ".tar.gz"
		data := content[key]
		records = append(records, map[string]string{"name": name, "url": "https://example.invalid/" + name, "kind": selector[0], "architecture": selector[1], "sha256": sum(data)})
		if selector[1] != other {
			if err := os.WriteFile(filepath.Join(root, name), data, 0644); err != nil {
				t.Fatal(err)
			}
		}
	}
	manifest := map[string]interface{}{"schema_version": 1, "release": "v0.0.0-release", "images": map[string]string{"builder": "docker.io/rainbond/builder:test@sha256:" + sum([]byte("builder")), "run": "docker.io/rainbond/run:test@sha256:" + sum([]byte("run"))}, "packages": records}
	raw, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "cnb-release.json"), raw, 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "cnb-release.json.sha256"), []byte(sum(raw)+"  cnb-release.json\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := verifyResources(root, "v0.0.0-release"); err != nil {
		t.Fatal("opposite architecture file must not be required by the original loader:", err)
	}
	if err := verifyResourcesForArch(root, "v0.0.0-release", other); err == nil {
		t.Fatal("wrong native architecture accepted")
	}
	for _, name := range []string{"dependencies-" + native + ".tar.gz", "images-all.tar.gz"} {
		path := filepath.Join(root, name)
		original, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("changed actual package"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := verifyResources(root, "v0.0.0-release"); err == nil {
			t.Fatal("corrupted matching package accepted:", name)
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err := verifyResources(root, "v0.0.0-release"); err == nil {
			t.Fatal("missing matching package accepted:", name)
		}
		if err := os.WriteFile(path, original, 0644); err != nil {
			t.Fatal(err)
		}
	}
	after, err := os.ReadFile(filepath.Join(root, "cnb-release.json"))
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(raw) {
		t.Fatal("the original three-declaration descriptor changed")
	}
}

func TestSDKPlanUsesFixedSelectionRatherThanTestRecipe(t *testing.T) {
	config := selectionConfig{SchemaVersion: 1, Kind: "rainbond-offline-selection-config", RKE2Version: "v1.31.6+rke2r1", RainbondVersion: "v6.10.1-release", CNI: "canal", NFSStorageClass: true, MySQL: true}
	data, err := json.Marshal(config)
	if err != nil {
		t.Fatal(err)
	}
	for _, arch := range []string{"amd64", "arm64"} {
		plan, err := sdkPlan(arch, data)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, item := range plan {
			if item.Name == "rke2.linux-"+arch+".tar.gz" {
				found = true
				if item.Version != config.RKE2Version {
					t.Fatal("test recipe version leaked into original SDK plan")
				}
			}
		}
		if !found {
			t.Fatal("original native RKE2 package missing")
		}
	}
	if _, err := sdkPlan("amd64", []byte(`{"schema_version":1,"kind":"rainbond-offline-selection-config"}`)); err == nil {
		t.Fatal("missing fixed version accepted")
	}
}

func TestNativeOnlyAndOriginalDescriptorConfig(t *testing.T) {
	record := bundleRecord{Architecture: "amd64", DescriptorRelease: "v0.0.0-release"}
	cluster := &v1alpha1.Cluster{Hosts: []v1alpha1.HostConfig{{Arch: "amd64"}}, Rainbond: v1alpha1.RainbondConfig{Version: "v0.0.0-release"}, InstallMode: v1alpha1.InstallModeConfig{OfflinePkgDir: "./offline-packages"}}
	if err := verifyCluster(cluster, record); err != nil {
		t.Fatal(err)
	}
	cluster.Hosts = append(cluster.Hosts, v1alpha1.HostConfig{Arch: "arm64"})
	if err := verifyCluster(cluster, record); err == nil {
		t.Fatal("mixed test cluster accepted")
	}
	cluster.Hosts = cluster.Hosts[:1]
	cluster.Rainbond.Version = "dev-cnb-test"
	if err := verifyCluster(cluster, record); err == nil {
		t.Fatal("internal descriptor rewritten to dev tag")
	}
	cluster.Rainbond.Version = record.DescriptorRelease
	cluster.InstallMode.OfflinePkgDir = "/other/unchecked"
	if err := verifyCluster(cluster, record); err == nil {
		t.Fatal("other assets accepted")
	}
}

func TestOriginalROILoaderFeedsNativeGuard(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cluster.yaml")
	yaml := `hosts:
- name: test-node
  address: 192.0.2.10
  internalAddress: 192.0.2.10
  user: root
  password: ${SSH_PASSWORD}
  arch: amd64
roleGroups:
  etcd: [test-node]
  master: [test-node]
  worker: [test-node]
installMode:
  offlinePkgDir: ./offline-packages
kubernetes:
  version: v1.30.4+rke2r1
rainbond:
  version: v0.0.0-release
`
	if err := os.WriteFile(path, []byte(yaml), 0600); err != nil {
		t.Fatal(err)
	}
	cluster, err := v1alpha1.LoadConfig(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := verifyCluster(cluster, bundleRecord{Architecture: "amd64", DescriptorRelease: "v0.0.0-release"}); err != nil {
		t.Fatal(err)
	}
	cluster.Hosts = append(cluster.Hosts, v1alpha1.HostConfig{Name: "other", Arch: "arm64"})
	if err := verifyCluster(cluster, bundleRecord{Architecture: "amd64", DescriptorRelease: "v0.0.0-release"}); err == nil {
		t.Fatal("mixed config was not blocked before ROI")
	}
}
