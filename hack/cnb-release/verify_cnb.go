//go:build ignore

package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"github.com/rainbond/rainbond-offline-installer/pkg/config/v1alpha1"
	"github.com/rainbond/rainbond-offline-installer/pkg/packages"
)

type bundleRecord struct {
	SchemaVersion     int    `json:"schema_version"`
	InputMode         string `json:"input_contract_mode"`
	TestOnly          bool   `json:"test_only"`
	FormalRelease     bool   `json:"formal_release"`
	Architecture      string `json:"architecture"`
	PlatformTag       string `json:"platform_tag"`
	Snapshot          string `json:"cnb_snapshot"`
	DescriptorRelease string `json:"cnb_descriptor_release"`
	ManifestSHA       string `json:"cnb_manifest_sha256"`
}

type selectionConfig struct {
	SchemaVersion   int    `json:"schema_version"`
	Kind            string `json:"kind"`
	RKE2Version     string `json:"rke2_version"`
	RainbondVersion string `json:"rainbond_version"`
	CNI             string `json:"cni"`
	NFSStorageClass bool   `json:"nfs_storage_class"`
	MySQL           bool   `json:"mysql"`
}

func sdkPlan(arch string, data []byte) ([]packages.Package, error) {
	if arch != "amd64" && arch != "arm64" {
		return nil, fmt.Errorf("unsupported SDK architecture")
	}
	var selected selectionConfig
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&selected); err != nil {
		return nil, err
	}
	if selected.SchemaVersion != 1 || selected.Kind != "rainbond-offline-selection-config" ||
		!regexp.MustCompile(`^v[0-9]+[.][0-9]+[.][0-9]+[+]rke2r[0-9]+$`).MatchString(selected.RKE2Version) ||
		!regexp.MustCompile(`^v[0-9]+[.][0-9]+[.][0-9]+-release$`).MatchString(selected.RainbondVersion) || selected.CNI == "" {
		return nil, fmt.Errorf("fixed original ROI selection config required")
	}
	cluster := &v1alpha1.Cluster{}
	cluster.ApplyDefaults()
	cluster.Kubernetes.Version = selected.RKE2Version
	cluster.Kubernetes.CNI = selected.CNI
	cluster.Rainbond.Version = selected.RainbondVersion
	cluster.Storage.NFS.Enabled = selected.NFSStorageClass
	cluster.Storage.NFS.StorageClass.Enabled = selected.NFSStorageClass
	cluster.Database.MySQL.Enabled = selected.MySQL
	analyzer := packages.NewAnalyzer(cluster)
	analyzer.SetArch(arch)
	manifest, err := analyzer.AnalyzeComponents([]string{"rke2", "storage", "mysql"})
	if err != nil {
		return nil, err
	}
	return manifest.Packages, nil
}

func main() {
	if len(os.Args) == 7 && os.Args[1] == "--sdk-plan" && os.Args[3] == "--selection-config" && os.Args[5] == "--selection-sha256" {
		data, err := os.ReadFile(os.Args[4])
		if err != nil {
			fail(err)
		}
		checksum := sha256.Sum256(data)
		if len(data) > 65536 || hex.EncodeToString(checksum[:]) != os.Args[6] {
			fail(fmt.Errorf("selection config bytes differ"))
		}
		plan, err := sdkPlan(os.Args[2], data)
		if err != nil {
			fail(err)
		}
		if err := json.NewEncoder(os.Stdout).Encode(plan); err != nil {
			fail(err)
		}
		return
	}

	if len(os.Args) == 4 && os.Args[1] == "--check-config" {
		if err := verifyBundle(os.Args[2]); err != nil {
			fail(err)
		}
		data, err := os.ReadFile(filepath.Join(os.Args[2], "test-bundle.json"))
		if err != nil {
			fail(err)
		}
		var record bundleRecord
		if err = json.Unmarshal(data, &record); err != nil {
			fail(err)
		}
		cluster, err := v1alpha1.LoadConfig(os.Args[3])
		if err != nil {
			fail(err)
		}
		if err := verifyCluster(cluster, record); err != nil {
			fail(err)
		}
		fmt.Println("Original ROI configuration validated; only the declared native test cluster is allowed")
		return
	}
	if len(os.Args) == 3 && os.Args[1] == "--bundle" {
		if err := verifyBundle(os.Args[2]); err != nil {
			fail(err)
		}
		fmt.Println("Complete native test bundle and original ROI CNB checksums verified")
		return
	}
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: verify-cnb DIRECTORY ORIGINAL_DESCRIPTOR_RELEASE | --bundle BUNDLE_DIRECTORY")
		os.Exit(2)
	}
	if err := verifyResources(os.Args[1], os.Args[2]); err != nil {
		fail(err)
	}
	fmt.Println("Original ROI descriptor, native dependencies and all images checksums verified")
}

func verifyCluster(cluster *v1alpha1.Cluster, record bundleRecord) error {
	if cluster.Rainbond.Version != record.DescriptorRelease {
		return fmt.Errorf("keep the original internal CNB descriptor key; actual dev images are independently pinned by the test chart")
	}
	if filepath.Clean(cluster.InstallMode.OfflinePkgDir) != "offline-packages" {
		return fmt.Errorf("isolated test installation must use this bundle's ./offline-packages")
	}
	for _, host := range cluster.Hosts {
		if host.Arch != record.Architecture {
			return fmt.Errorf("this native test bundle does not support mixed or other node architectures; declare every host.arch explicitly")
		}
	}
	return nil
}

func verifyResources(dir, expected string) error {
	return verifyResourcesForArch(dir, expected, runtime.GOARCH)
}

func verifyResourcesForArch(dir, expected, arch string) error {
	if (arch != "amd64" && arch != "arm64") || arch != runtime.GOARCH {
		return fmt.Errorf("resource verification requires the actual native bundle architecture")
	}
	release, err := packages.LoadCNBRelease(dir, expected)
	if err != nil {
		return err
	}
	for _, selector := range [][2]string{{"dependencies", arch}, {"images", "all"}} {
		archive, err := release.Package(selector[0], selector[1])
		if err != nil {
			return err
		}
		if err := release.VerifyPackage(dir, *archive); err != nil {
			return err
		}
	}
	return nil
}

func digest(path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	sum := sha256.New()
	if _, err = io.Copy(sum, file); err != nil {
		return "", err
	}
	return hex.EncodeToString(sum.Sum(nil)), nil
}

func verifyBundle(dir string) error {
	root, err := filepath.Abs(dir)
	if err != nil {
		return err
	}
	sums, err := os.Open(filepath.Join(root, "SHA256SUMS"))
	if err != nil {
		return err
	}
	defer sums.Close()
	scanner := bufio.NewScanner(sums)
	seen := map[string]bool{}
	for scanner.Scan() {
		fields := strings.SplitN(scanner.Text(), "  ", 2)
		if len(fields) != 2 || !regexp.MustCompile(`^[a-f0-9]{64}$`).MatchString(fields[0]) {
			return fmt.Errorf("invalid test checksum entry")
		}
		name := fields[1]
		clean := filepath.Clean(name)
		if filepath.IsAbs(name) || clean != name || strings.HasPrefix(clean, "..") || strings.Contains(name, `\`) || seen[name] {
			return fmt.Errorf("unsafe or duplicate test checksum path")
		}
		seen[name] = true
		current := root
		for _, part := range strings.Split(filepath.ToSlash(name), "/") {
			current = filepath.Join(current, part)
			info, err := os.Lstat(current)
			if err != nil {
				return err
			}
			if info.Mode()&os.ModeSymlink != 0 {
				return fmt.Errorf("linked test bundle file")
			}
		}
		info, err := os.Stat(current)
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() {
			return fmt.Errorf("test checksum path is not a regular file")
		}
		actual, err := digest(current)
		if err != nil {
			return err
		}
		if actual != fields[0] {
			return fmt.Errorf("test bundle checksum mismatch: %s", name)
		}
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	for _, name := range []string{"test-bundle.json", "roi", "verify-cnb", "test-install.sh", "offline-packages/cnb-release.json", "offline-packages/cnb-release.json.sha256"} {
		if !seen[name] {
			return fmt.Errorf("required test bundle file absent: %s", name)
		}
	}
	data, err := os.ReadFile(filepath.Join(root, "test-bundle.json"))
	if err != nil {
		return err
	}
	var record bundleRecord
	if err = json.Unmarshal(data, &record); err != nil {
		return err
	}
	mode := record.InputMode
	if mode == "" && record.TestOnly {
		mode = "test"
	}
	contractOK := (mode == "test" && record.TestOnly && strings.HasPrefix(record.PlatformTag, "dev-cnb-"+record.Snapshot+"-")) || (mode == "production" && !record.TestOnly && regexp.MustCompile(`^v[0-9]+[.][0-9]+[.][0-9]+-release$`).MatchString(record.PlatformTag))
	if record.SchemaVersion != 1 || !contractOK || record.FormalRelease || runtime.GOOS != "linux" || record.Architecture != runtime.GOARCH {
		return fmt.Errorf("not a matching native offline input contract")
	}
	actual, err := digest(filepath.Join(root, "offline-packages/cnb-release.json"))
	if err != nil {
		return err
	}
	if actual != record.ManifestSHA {
		return fmt.Errorf("original CNB descriptor differs from test bundle binding")
	}
	return verifyResourcesForArch(filepath.Join(root, "offline-packages"), record.DescriptorRelease, record.Architecture)
}
func fail(err error) { fmt.Fprintln(os.Stderr, err); os.Exit(1) }
