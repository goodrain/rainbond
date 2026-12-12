package handler

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

var cnbPolicyLangNames = map[string]string{
	"java":   "openJDK",
	"nodejs": "node",
	"python": "python",
	"golang": "golang",
	"dotnet": "dotnet",
	"php":    "php",
}

var cnbRuntimeKeys = map[string][]string{
	"nodejs": {"CNB_NODE_VERSION", "BP_NODE_VERSION", "BUILD_RUNTIMES", "RUNTIMES"},
	"java":   {"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"},
	"python": {"BP_CPYTHON_VERSION", "BUILD_RUNTIMES", "RUNTIMES"},
	"golang": {"BP_GO_VERSION", "BUILD_GOVERSION", "GOVERSION"},
	"dotnet": {"BP_DOTNET_FRAMEWORK_VERSION"},
	"php":    {"BP_PHP_VERSION", "BUILD_RUNTIMES", "RUNTIMES"},
}

func cnbLanguageKey(language string) string {
	for _, part := range strings.Split(strings.ToLower(language), ",") {
		switch strings.TrimSpace(part) {
		case "nodejs", "node", "node.js", "static":
			return "nodejs"
		case "java", "openjdk", "java-maven", "java-war", "java-jar", "gradle", "java-gradle", "javagradle":
			return "java"
		case "go", "golang":
			return "golang"
		case "python":
			return "python"
		case "dotnet", "netcore", ".net", ".netcore":
			return "dotnet"
		case "php":
			return "php"
		}
	}
	return ""
}

func prepareCNBBuild(body map[string]interface{}, request *model.ComponentBuildReq) error {
	selected, err := cnbruntime.CurrentSelection()
	if err != nil {
		return fmt.Errorf("build environment is not ready: %w", err)
	}
	request.Arch = normalizeCNBArchitecture(request.Arch)
	key := cnbLanguageKey(request.CodeInfo.Lang)
	policies, err := db.GetManager().LongVersionDao().ListVersionByLanguageAndStrategy(cnbPolicyLangNames[key], "", "cnb")
	if err != nil {
		return fmt.Errorf("build environment version policy is unavailable")
	}
	version, err := resolveCNBSelection(selected, request.CodeInfo.Lang, request.Arch, request.CodeInfo.Runtime, request.BuildENVs, policies)
	if err != nil {
		return err
	}
	body["runtime"] = version
	body["cnb_builder_image"] = selected.Images.Builder
	body["cnb_run_image"] = selected.Images.Run
	if nginxVersion := strings.TrimSpace(selected.NginxBuildpackVersion); nginxVersion != "" {
		body["cnb_nginx_buildpack_version"] = nginxVersion
	}
	// Retained records protect the exact pair while queued and after completion.
	record, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(request.DeployVersion, request.ServiceID)
	if err != nil {
		return fmt.Errorf("retain selected build environment: %w", err)
	}
	record.CNBBuilderImage = selected.Images.Builder
	record.CNBRunImage = selected.Images.Run
	if err := db.GetManager().VersionInfoDao().UpdateModel(record); err != nil {
		return fmt.Errorf("retain selected build environment: %w", err)
	}
	if body["envs"] == nil {
		body["envs"] = map[string]string{}
	}
	envs := body["envs"].(map[string]string)
	if version != "" {
		for _, key := range cnbRuntimeKeys[key] {
			envs[key] = version
		}
		envs["CNB_RUNTIME_RESOLVED"] = version
	}
	return nil
}

func resolveCNBSelection(selected *cnbruntime.Selection, language, arch, runtime string, envs map[string]string, policy []*dbmodel.EnterpriseLanguageVersion) (string, error) {
	arch = normalizeCNBArchitecture(arch)
	key := cnbLanguageKey(language)
	inventory := selected.Architectures[arch][key]
	if len(inventory) == 0 {
		return "", fmt.Errorf("selected build environment does not support %s on %s", language, arch)
	}
	if strings.Contains(strings.ToLower(language), "static") && !strings.Contains(strings.ToLower(language), "node") {
		return "", nil
	}
	requested := ""
	for _, envKey := range cnbRuntimeKeys[key] {
		if value := strings.TrimSpace(envs[envKey]); value != "" {
			requested = value
			break
		}
	}
	if requested == "" {
		requested = strings.TrimSpace(runtime)
	}
	allowed := func(version string) bool {
		for _, p := range policy {
			if p.Version == version {
				return p.IsAllowed
			}
		}
		return false
	}
	if requested != "" {
		resolved := code.MatchCNBVersionFromInventory(key, requested, inventory)
		if resolved != "" {
			if !allowed(resolved) {
				return "", fmt.Errorf("CNB %s version %s is not allowed", key, resolved)
			}
			return resolved, nil
		}
		if cnbVersionSource(envs) != "default" {
			return "", fmt.Errorf("CNB %s requested version %s is unavailable", key, requested)
		}
	}
	preferred := ""
	for _, p := range policy {
		if p.FirstChoice {
			preferred = p.Version
			break
		}
	}
	if preferred != "" {
		for _, v := range inventory {
			if v.Version == preferred {
				for _, p := range policy {
					if p.Version == preferred && p.IsAllowed && p.Show {
						return preferred, nil
					}
				}
				return "", fmt.Errorf("CNB %s default is not allowed", key)
			}
		}
	}
	if preferred == "" {
		return "", fmt.Errorf("CNB %s has no administrator default", key)
	}
	// A real per-architecture default may differ from the global admin row.
	for _, v := range inventory {
		if v.Default && allowed(v.Version) {
			for _, p := range policy {
				if p.Version == v.Version && p.Show {
					return v.Version, nil
				}
			}
		}
	}
	return "", fmt.Errorf("CNB %s has no allowed default for %s", key, arch)
}

func normalizeCNBArchitecture(arch string) string {
	switch strings.ToLower(strings.TrimSpace(arch)) {
	case "x86_64", "x64":
		return "amd64"
	case "aarch64":
		return "arm64"
	default:
		return strings.ToLower(strings.TrimSpace(arch))
	}
}
func cnbVersionSource(envs map[string]string) string {
	for _, key := range []string{"CNB_RUNTIME_VERSION_SOURCE", "BUILD_NODE_VERSION_SOURCE", "BUILD_RUNTIMES_SOURCE"} {
		if envs[key] != "" {
			return envs[key]
		}
	}
	return ""
}

func buildServiceCheckCNBInventory(selected *cnbruntime.Selection) map[string][]constants.CNBVersion {
	var listPolicy func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error)
	if mgr := db.GetManager(); mgr != nil && mgr.LongVersionDao() != nil {
		listPolicy = func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
			return mgr.LongVersionDao().ListVersionByLanguageAndStrategy(lang, "", "cnb")
		}
	}
	return buildServiceCheckCNBInventoryWithPolicy(selected, listPolicy)
}

func buildServiceCheckCNBInventoryWithPolicy(
	selected *cnbruntime.Selection,
	listPolicy func(lang string) ([]*dbmodel.EnterpriseLanguageVersion, error),
) map[string][]constants.CNBVersion {
	inventory := map[string][]constants.CNBVersion{}
	for key, l := range selected.Catalog() {
		versions := append([]constants.CNBVersion(nil), l.Versions...)
		if listPolicy != nil {
			if langName := cnbPolicyLangNames[key]; langName != "" {
				if policies, err := listPolicy(langName); err == nil && len(policies) > 0 {
					versions = applyCNBPolicyDefaultToInventory(versions, policies)
				}
			}
		}
		inventory[key] = versions
	}
	return inventory
}

// applyCNBPolicyDefaultToInventory keeps all available versions in the catalog
// (so explicit project constraints still match and are validated against policy)
// while adjusting only the Default flag used for automatic (source=="default")
// selection to respect the cluster's allowed CNB runtime versions.
func applyCNBPolicyDefaultToInventory(versions []constants.CNBVersion, policies []*dbmodel.EnterpriseLanguageVersion) []constants.CNBVersion {
	result := append([]constants.CNBVersion(nil), versions...)
	if len(result) == 0 || len(policies) == 0 {
		return result
	}
	policyByVersion := make(map[string]*dbmodel.EnterpriseLanguageVersion, len(policies))
	for _, p := range policies {
		if p == nil || strings.TrimSpace(p.Version) == "" {
			continue
		}
		policyByVersion[p.Version] = p
	}
	chosen := selectAllowedCNBDefaultFromInventory(result, policyByVersion, true)
	if chosen == "" {
		chosen = selectAllowedCNBDefaultFromInventory(result, policyByVersion, false)
	}
	if chosen == "" {
		// Zero versions are allowed+available: never bypass policy.
		return result
	}
	for i := range result {
		result[i].Default = result[i].Version == chosen
	}
	return result
}

func selectAllowedCNBDefaultFromInventory(
	versions []constants.CNBVersion,
	policyByVersion map[string]*dbmodel.EnterpriseLanguageVersion,
	requireVisible bool,
) string {
	eligible := func(version string) (*dbmodel.EnterpriseLanguageVersion, bool) {
		p, ok := policyByVersion[version]
		if !ok || p == nil || !p.IsAllowed {
			return nil, false
		}
		if requireVisible && !p.Show {
			return nil, false
		}
		return p, true
	}

	// 1. Prefer the administrator's unique first_choice=true allowed+available version.
	adminDefault := ""
	adminDefaultCount := 0
	for _, v := range versions {
		if p, ok := eligible(v.Version); ok && p.FirstChoice {
			adminDefault = v.Version
			adminDefaultCount++
		}
	}
	if adminDefaultCount == 1 {
		return adminDefault
	}

	// 2. Fall back to the Builder's declared default if allowed+available.
	for _, v := range versions {
		if v.Default {
			if _, ok := eligible(v.Version); ok {
				return v.Version
			}
		}
	}

	// 3. Fall back to the highest allowed+available version.
	highest := ""
	for _, v := range versions {
		if _, ok := eligible(v.Version); !ok {
			continue
		}
		if highest == "" || compareNumericVersionStrings(v.Version, highest) > 0 {
			highest = v.Version
		}
	}
	return highest
}

func compareNumericVersionStrings(a, b string) int {
	aParts := strings.Split(strings.TrimSpace(a), ".")
	bParts := strings.Split(strings.TrimSpace(b), ".")
	maxLen := len(aParts)
	if len(bParts) > maxLen {
		maxLen = len(bParts)
	}
	for i := 0; i < maxLen; i++ {
		var ai, bi int
		var aNum, bNum bool
		if i < len(aParts) {
			if n, err := strconv.Atoi(aParts[i]); err == nil {
				ai, aNum = n, true
			}
		} else {
			ai, aNum = 0, true
		}
		if i < len(bParts) {
			if n, err := strconv.Atoi(bParts[i]); err == nil {
				bi, bNum = n, true
			}
		} else {
			bi, bNum = 0, true
		}
		if aNum && bNum {
			if ai != bi {
				if ai > bi {
					return 1
				}
				return -1
			}
			continue
		}
		if aNum != bNum {
			if aNum {
				return 1
			}
			return -1
		}
		if aParts[i] != bParts[i] {
			if aParts[i] > bParts[i] {
				return 1
			}
			return -1
		}
	}
	return 0
}
