package handler

import (
	"fmt"
	"strings"

	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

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
	version, err := resolveCNBSelection(selected, request.CodeInfo.Lang, request.Arch, request.CodeInfo.Runtime, request.BuildENVs)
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

func resolveCNBSelection(selected *cnbruntime.Selection, language, arch, runtime string, envs map[string]string) (string, error) {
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
	if requested != "" {
		resolved := code.MatchCNBVersionFromInventory(key, requested, inventory)
		if resolved != "" {
			return resolved, nil
		}
		if cnbVersionSource(envs) != "default" {
			return "", fmt.Errorf("CNB %s requested version %s is unavailable", key, requested)
		}
	}
	for _, v := range inventory {
		if v.Default {
			return v.Version, nil
		}
	}
	return "", fmt.Errorf("CNB %s has no default version for %s", key, arch)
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
	inventory := map[string][]constants.CNBVersion{}
	if selected == nil {
		return inventory
	}
	for key, l := range selected.Catalog() {
		inventory[key] = append([]constants.CNBVersion(nil), l.Versions...)
	}
	return inventory
}
