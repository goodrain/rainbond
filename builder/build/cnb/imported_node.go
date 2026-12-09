package cnb

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/goodrain/rainbond/builder/build"
)

var importedNodeRoot = "/grdata/cnb"

// A newly added build node must be provisioned before it consumes an activated
// environment. Merely pulling its builder image does not install dependencies.
func validateImportedNode(re *build.Request) error {
	if re.CNBSnapshot == nil || re.CNBSnapshot.Bootstrap != nil {
		return nil
	}
	id, arch := re.CNBSnapshot.ID, re.Arch
	marker := filepath.Join(importedNodeRoot, ".ready-"+id+"-"+arch)
	info, err := os.Lstat(marker)
	if err != nil || !info.Mode().IsRegular() {
		return fmt.Errorf("CNB environment %s is not provisioned on this build node", re.CNBSnapshot.Version)
	}
	ready, err := os.ReadFile(marker)
	if err != nil {
		return err
	}
	stored, err := os.ReadFile(filepath.Join(importedNodeRoot, "releases", id, arch, ".offline-sha256"))
	if err != nil || len(strings.TrimSpace(string(ready))) != 64 || strings.TrimSpace(string(ready)) != strings.TrimSpace(string(stored)) {
		return fmt.Errorf("CNB environment dependencies on this node are incomplete; import resources before building")
	}
	return nil
}
