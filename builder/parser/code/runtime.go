// Copyright (C) 2014-2018 Goodrain Co., Ltd.
// RAINBOND, Application Management Platform

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package code

import (
	"fmt"
	"os"
	"path"
	"path/filepath"
	"strings"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/jinzhu/gorm"

	simplejson "github.com/bitly/go-simplejson"

	"github.com/goodrain/rainbond/util"
)

// ErrRuntimeNotSupport runtime not support
var ErrRuntimeNotSupport = fmt.Errorf("runtime version not support")

// CheckRuntime CheckRuntime
func CheckRuntime(buildPath string, lang Lang) (map[string]string, error) {
	return checkRuntime(buildPath, lang, "")
}

// CheckRuntimeByStrategy checks runtime information under a specific build strategy.
func CheckRuntimeByStrategy(buildPath string, lang Lang, buildStrategy string) (map[string]string, error) {
	return checkRuntime(buildPath, lang, buildStrategy)
}

func splitLangParts(lang Lang) []Lang {
	parts := strings.Split(string(lang), ",")
	res := make([]Lang, 0, len(parts))
	for _, part := range parts {
		trimmed := strings.TrimSpace(part)
		if trimmed != "" {
			res = append(res, Lang(trimmed))
		}
	}
	return res
}

func hasLangPart(lang Lang, target Lang) bool {
	targetLower := strings.ToLower(string(target))
	for _, part := range splitLangParts(lang) {
		if strings.ToLower(string(part)) == targetLower {
			return true
		}
	}
	return false
}

// PrimaryRuntimeLang extracts the primary non-Dockerfile language from a possibly
// composite language string (e.g., "dockerfile,Python" -> "Python", "Node.js,static" -> "Node.js").
func PrimaryRuntimeLang(lang Lang) Lang {
	parts := splitLangParts(lang)
	if len(parts) == 0 {
		return lang
	}
	var staticFallback Lang
	for _, part := range parts {
		lower := strings.ToLower(string(part))
		if lower == strings.ToLower(string(Dockerfile)) {
			continue
		}
		if lower == strings.ToLower(string(Static)) {
			staticFallback = Static
			continue
		}
		switch lower {
		case "nodejs", "node", "node.js":
			return Nodejs
		case "php":
			return PHP
		case "python":
			return Python
		case "java-maven":
			return JavaMaven
		case "java-war":
			return JaveWar
		case "java-jar":
			return JavaJar
		case "gradle":
			return Gradle
		case "go", "golang":
			return Golang
		case ".netcore", "netcore", "dotnet":
			return NetCore
		default:
			return part
		}
	}
	if staticFallback != "" {
		return staticFallback
	}
	return parts[0]
}

func checkRuntime(buildPath string, lang Lang, buildStrategy string, catalogs ...map[string][]constants.CNBVersion) (map[string]string, error) {
	// Handle combined language types (e.g., "dockerfile,Python", "Node.js,static")
	switch PrimaryRuntimeLang(lang) {
	case Nodejs:
		if buildStrategy == "cnb" {
			return readNodeRuntimeInfoForCNB(buildPath, catalogs...)
		}
		return readNodeRuntimeInfo(buildPath)
	case PHP:
		if buildStrategy == "cnb" {
			return readPHPRuntimeInfoForCNB(buildPath, catalogs...)
		}
		return readPHPRuntimeInfo(buildPath)
	case Python:
		if buildStrategy == "cnb" {
			return readPythonRuntimeInfoForCNB(buildPath)
		}
		return readPythonRuntimeInfo(buildPath)
	case JavaMaven, JaveWar, JavaJar, Gradle:
		if buildStrategy == "cnb" {
			return readJavaRuntimeInfoForCNB(buildPath)
		}
		return readJavaRuntimeInfo(buildPath)
	case Golang:
		if buildStrategy == "cnb" {
			return readGolangRuntimeInfoForCNB(buildPath)
		}
		return nil, nil
	case NetCore:
		if buildStrategy == "cnb" {
			return readDotnetRuntimeInfoForCNB(buildPath)
		}
		return nil, nil
	case Static:
		return map[string]string{}, nil
	default:
		return nil, nil
	}
}

func readPHPRuntimeInfoForCNB(buildPath string, catalogs ...map[string][]constants.CNBVersion) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	if ok, _ := util.FileExists(path.Join(buildPath, "composer.json")); !ok {
		return runtimeInfo, nil
	}
	body, err := os.ReadFile(path.Join(buildPath, "composer.json"))
	if err != nil {
		return runtimeInfo, nil
	}
	json, err := simplejson.NewJson(body)
	if err != nil {
		return runtimeInfo, nil
	}
	if json.Get("require") == nil {
		return runtimeInfo, nil
	}
	phpVersion := json.Get("require").Get("php")
	if phpVersion == nil {
		return runtimeInfo, nil
	}
	version, _ := phpVersion.String()
	version = strings.TrimSpace(version)
	if version == "" {
		return runtimeInfo, nil
	}
	normalized, err := normalizePHPRuntimeVersion(version, catalogs...)
	if err != nil {
		return nil, err
	}
	runtimeInfo["RUNTIMES"] = normalized
	return runtimeInfo, nil
}

func readPythonRuntimeInfoForCNB(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	runtimeInfo["PACKAGE_TOOL"] = DetectPythonPackageManager(buildPath)
	if startCmd, source := DetectPythonStartCommand(buildPath, runtimeInfo["PACKAGE_TOOL"]); startCmd != "" {
		runtimeInfo["START_CMD"] = startCmd
		runtimeInfo["START_CMD_SOURCE"] = source
	}
	return runtimeInfo, nil
}

func readJavaRuntimeInfoForCNB(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	ok, err := util.FileExists(path.Join(buildPath, "system.properties"))
	if !ok || err != nil {
		return runtimeInfo, nil
	}
	cmd := fmt.Sprintf(`grep -i "java.runtime.version" %s | grep  -E -o "[0-9]+(.[0-9]+)?(.[0-9]+)?"`, path.Join(buildPath, "system.properties"))
	runtime, err := util.CmdExec(cmd)
	if err != nil {
		return runtimeInfo, nil
	}
	runtime = strings.TrimSpace(runtime)
	if runtime == "" {
		return runtimeInfo, nil
	}
	normalized, err := normalizeJavaRuntimeVersion(runtime)
	if err != nil {
		return nil, err
	}
	runtimeInfo["RUNTIMES"] = normalized
	return runtimeInfo, nil
}

func readGolangRuntimeInfoForCNB(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	body, err := os.ReadFile(path.Join(buildPath, "go.mod"))
	if err != nil {
		return runtimeInfo, nil
	}
	lines := strings.Split(string(body), "\n")
	for _, line := range lines {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "go ") {
			normalized, err := normalizeGolangRuntimeVersion(strings.TrimSpace(strings.TrimPrefix(line, "go ")))
			if err != nil {
				return nil, err
			}
			runtimeInfo["GOVERSION"] = normalized
			return runtimeInfo, nil
		}
		if strings.HasPrefix(line, "toolchain ") {
			normalized, err := normalizeGolangRuntimeVersion(strings.TrimSpace(strings.TrimPrefix(line, "toolchain ")))
			if err != nil {
				return nil, err
			}
			runtimeInfo["GOVERSION"] = normalized
			return runtimeInfo, nil
		}
	}
	return runtimeInfo, nil
}

func readDotnetRuntimeInfoForCNB(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	projectFiles, err := filepath.Glob(path.Join(buildPath, "*.csproj"))
	if err != nil || len(projectFiles) == 0 {
		return runtimeInfo, nil
	}

	for _, projectFile := range projectFiles {
		body, err := os.ReadFile(projectFile)
		if err != nil {
			continue
		}
		content := string(body)
		for _, tag := range []string{"TargetFramework", "TargetFrameworks"} {
			value := extractXMLTag(content, tag)
			if value == "" {
				continue
			}
			if tag == "TargetFrameworks" && strings.Contains(value, ";") {
				value = strings.Split(value, ";")[0]
			}
			normalized, err := normalizeDotnetRuntimeVersion(value)
			if err != nil {
				return nil, err
			}
			if normalized != "" {
				runtimeInfo["RUNTIMES"] = normalized
				return runtimeInfo, nil
			}
		}
	}
	return runtimeInfo, nil
}

func extractXMLTag(content, tag string) string {
	openTag := "<" + tag + ">"
	closeTag := "</" + tag + ">"
	start := strings.Index(content, openTag)
	if start == -1 {
		return ""
	}
	start += len(openTag)
	end := strings.Index(content[start:], closeTag)
	if end == -1 {
		return ""
	}
	return strings.TrimSpace(content[start : start+end])
}

func readNodeRuntimeInfoForCNB(buildPath string, catalogs ...map[string][]constants.CNBVersion) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	if ok, _ := util.FileExists(path.Join(buildPath, "package.json")); !ok {
		return runtimeInfo, nil
	}
	body, err := os.ReadFile(path.Join(buildPath, "package.json"))
	if err != nil {
		return runtimeInfo, nil
	}
	json, err := simplejson.NewJson(body)
	if err != nil {
		return runtimeInfo, nil
	}
	if engines, present := json.CheckGet("engines"); present {
		if v, declared := engines.CheckGet("node"); declared {
			nodeVersion, valueErr := v.String()
			if valueErr != nil {
				return nil, ErrRuntimeNotSupport
			}
			nodeVersion = strings.TrimSpace(nodeVersion)
			if nodeVersion != "" {
				if !strings.ContainsAny(nodeVersion, "0123456789") {
					return nil, ErrRuntimeNotSupport
				}
				resolved := matchRuntimeInventory("nodejs", nodeVersion, catalogs...)
				if resolved == "" {
					return nil, ErrRuntimeNotSupport
				}
				runtimeInfo["RUNTIMES"] = resolved
				runtimeInfo["NODE_VERSION_ORIGINAL"] = nodeVersion
				runtimeInfo["NODE_VERSION_SOURCE"] = "engines.node"
			}
		}
	}
	if runtimeInfo["RUNTIMES"] == "" {
		runtimeInfo["RUNTIMES"] = matchRuntimeInventory("nodejs", "", catalogs...)
		runtimeInfo["NODE_VERSION_SOURCE"] = "default"
	}
	if runtimeInfo["RUNTIMES"] == "" {
		return nil, ErrRuntimeNotSupport
	}
	populateNodeRuntimeMetadata(buildPath, runtimeInfo)
	return runtimeInfo, nil
}

func normalizeJavaRuntimeVersion(version string) (string, error) {
	version = strings.TrimSpace(version)
	if version == "" {
		return "", ErrRuntimeNotSupport
	}
	if strings.HasPrefix(version, "1.") {
		version = version[2:]
	}
	parts := strings.Split(version, ".")
	if len(parts) < 1 || parts[0] == "" {
		return "", ErrRuntimeNotSupport
	}
	return parts[0], nil
}

func normalizePythonRuntimeVersion(version string) (string, error) {
	version = strings.TrimSpace(version)
	if strings.HasPrefix(version, "python-") {
		version = version[len("python-"):]
	}
	parts := strings.Split(version, ".")
	if len(parts) < 2 {
		return "", ErrRuntimeNotSupport
	}
	return strings.Join(parts[:2], "."), nil
}

func normalizeGolangRuntimeVersion(version string) (string, error) {
	version = strings.TrimSpace(version)
	if strings.HasPrefix(version, "go") {
		version = version[2:]
	}
	parts := strings.Split(version, ".")
	if len(parts) < 2 {
		return "", ErrRuntimeNotSupport
	}
	return strings.Join(parts[:2], "."), nil
}

func normalizeDotnetRuntimeVersion(version string) (string, error) {
	version = strings.TrimSpace(strings.ToLower(version))
	if strings.HasPrefix(version, "net") {
		version = strings.TrimPrefix(version, "net")
	}
	parts := strings.Split(version, ".")
	if len(parts) < 2 {
		return "", ErrRuntimeNotSupport
	}
	return strings.Join(parts[:2], "."), nil
}

func normalizePHPRuntimeVersion(version string, catalogs ...map[string][]constants.CNBVersion) (string, error) {
	version = strings.TrimSpace(version)
	if strings.ContainsAny(version, "<>=^~|, *xX") {
		resolved := matchRuntimeInventory("php", version, catalogs...)
		if resolved == "" {
			return "", ErrRuntimeNotSupport
		}
		return resolved, nil
	}
	parts := strings.Split(version, ".")
	if len(parts) < 2 {
		return "", ErrRuntimeNotSupport
	}
	return strings.Join(parts[:2], "."), nil
}

func readPHPRuntimeInfo(buildPath string) (map[string]string, error) {
	var phpRuntimeInfo = make(map[string]string, 1)
	if ok, _ := util.FileExists(path.Join(buildPath, "composer.json")); !ok {
		return phpRuntimeInfo, nil
	}
	body, err := os.ReadFile(path.Join(buildPath, "composer.json"))
	if err != nil {
		return phpRuntimeInfo, nil
	}
	json, err := simplejson.NewJson(body)
	if err != nil {
		return phpRuntimeInfo, nil
	}
	getPhpNewVersion := func(v string) string {
		version := v
		vv, err := db.GetManager().LongVersionDao().GetVersionByLanguageAndVersion("php", version)
		if (err != nil && err == gorm.ErrRecordNotFound) || !vv.Show {
			ver, err := db.GetManager().LongVersionDao().GetDefaultVersionByLanguageAndVersion("php")
			if err != nil {
				return version
			}
			return ver.Version
		}
		return version
	}
	if json.Get("require") != nil {
		if phpVersion := json.Get("require").Get("php"); phpVersion != nil {
			version, _ := phpVersion.String()
			if version != "" {
				if len(version) < 4 || (version[0:2] == ">=" && len(version) < 5) {
					return nil, ErrRuntimeNotSupport
				}
				if version[0:2] == ">=" {
					if !util.StringArrayContains([]string{"7.1", "8.1", "8.2"}, version[2:3]) {
						return nil, ErrRuntimeNotSupport
					}
					version = getPhpNewVersion(version[2:3])
				}
				if version[0] == '~' {
					if !util.StringArrayContains([]string{"7.1", "8.1", "8.2"}, version[1:3]) {
						return nil, ErrRuntimeNotSupport
					}
					version = getPhpNewVersion(version[1:3])
				} else {
					if !util.StringArrayContains([]string{"7.1", "8.1", "8.2"}, version[0:3]) {
						return nil, ErrRuntimeNotSupport
					}
					version = getPhpNewVersion(version[0:3])
				}
				phpRuntimeInfo["RUNTIMES"] = version
			}
		}
		if hhvmVersion := json.Get("require").Get("hhvm"); hhvmVersion != nil {
			phpRuntimeInfo["RUNTIMES_HHVM"], _ = hhvmVersion.String()
		}
	}
	return phpRuntimeInfo, nil
}

func readPythonRuntimeInfo(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	runtimeInfo["PACKAGE_TOOL"] = DetectPythonPackageManager(buildPath)
	if startCmd, source := DetectPythonStartCommand(buildPath, runtimeInfo["PACKAGE_TOOL"]); startCmd != "" {
		runtimeInfo["START_CMD"] = startCmd
		runtimeInfo["START_CMD_SOURCE"] = source
	}
	if ok, _ := util.FileExists(path.Join(buildPath, "runtime.txt")); !ok {
		return runtimeInfo, nil
	}
	body, err := os.ReadFile(path.Join(buildPath, "runtime.txt"))
	if err != nil {
		return runtimeInfo, nil
	}
	version := string(body)
	v, err := db.GetManager().LongVersionDao().GetVersionByLanguageAndVersion("python", version)
	if (err != nil && err == gorm.ErrRecordNotFound) || !v.Show {
		ver, err := db.GetManager().LongVersionDao().GetDefaultVersionByLanguageAndVersion("python")
		if err != nil {
			return runtimeInfo, nil
		}
		version = ver.Version
	}
	runtimeInfo["RUNTIMES"] = version
	return runtimeInfo, nil
}

func readJavaRuntimeInfo(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	ok, err := util.FileExists(path.Join(buildPath, "system.properties"))
	if !ok || err != nil {
		return runtimeInfo, nil
	}
	cmd := fmt.Sprintf(`grep -i "java.runtime.version" %s | grep  -E -o "[0-9]+(.[0-9]+)?(.[0-9]+)?"`, path.Join(buildPath, "system.properties"))
	runtime, err := util.CmdExec(cmd)
	if err != nil {
		return runtimeInfo, nil
	}
	if runtime != "" {
		vv, err := db.GetManager().LongVersionDao().GetVersionByLanguageAndVersion("openJDK", runtime)
		if (err != nil && err == gorm.ErrRecordNotFound) && !vv.Show {
			ver, err := db.GetManager().LongVersionDao().GetDefaultVersionByLanguageAndVersion("openJDK")
			if err != nil {
				return runtimeInfo, nil
			}
			runtime = ver.Version
		}
		runtimeInfo["RUNTIMES"] = runtime
	}
	return runtimeInfo, nil
}

func readNodeRuntimeInfo(buildPath string) (map[string]string, error) {
	var runtimeInfo = make(map[string]string, 1)
	if ok, _ := util.FileExists(path.Join(buildPath, "package.json")); !ok {
		return runtimeInfo, nil
	}
	body, err := os.ReadFile(path.Join(buildPath, "package.json"))
	if err != nil {
		return runtimeInfo, nil
	}
	json, err := simplejson.NewJson(body)
	if err != nil {
		return runtimeInfo, nil
	}

	// Parse Node.js version using enhanced version resolver
	if json.Get("engines") != nil {
		if v := json.Get("engines").Get("node"); v != nil {
			nodeVersion, _ := v.String()
			if nodeVersion != "" {
				// Use the new version resolver
				versionInfo := ResolveNodeVersion(nodeVersion)

				// Try to get version from database first (for backward compatibility)
				if strings.HasPrefix(nodeVersion, ">") || strings.HasPrefix(nodeVersion, "*") || strings.HasPrefix(nodeVersion, "^") {
					vv, err := db.GetManager().LongVersionDao().GetVersionByLanguageAndVersion("node", nodeVersion)
					if (err != nil && err == gorm.ErrRecordNotFound) || !vv.Show {
						// Database doesn't have this version, use resolved version
						nodeVersion = versionInfo.Resolved
					}
				} else {
					// For non-range versions, use the resolved version
					nodeVersion = versionInfo.Resolved
				}

				runtimeInfo["RUNTIMES"] = nodeVersion
				runtimeInfo["NODE_VERSION_ORIGINAL"] = versionInfo.Original
				runtimeInfo["NODE_VERSION_SOURCE"] = versionInfo.Source
			}
		}
	}

	// If no version specified, use default
	if runtimeInfo["RUNTIMES"] == "" {
		runtimeInfo["RUNTIMES"] = DefaultNodeVersion
		runtimeInfo["NODE_VERSION_SOURCE"] = "default"
	}

	populateNodeRuntimeMetadata(buildPath, runtimeInfo)

	return runtimeInfo, nil
}

func populateNodeRuntimeMetadata(buildPath string, runtimeInfo map[string]string) {
	// Detect package manager (replaces hardcoded npm)
	pmInfo := DetectPackageManager(buildPath)
	runtimeInfo["PACKAGE_TOOL"] = string(pmInfo.Manager)
	if pmInfo.LockFile != "" {
		runtimeInfo["PACKAGE_LOCK_FILE"] = pmInfo.LockFile
	}
	if pmInfo.Version != "" {
		runtimeInfo["PACKAGE_MANAGER_VERSION"] = pmInfo.Version
	}

	// Detect framework
	if framework := DetectFramework(buildPath); framework != nil {
		runtimeInfo["FRAMEWORK"] = framework.Name
		runtimeInfo["FRAMEWORK_DISPLAY_NAME"] = framework.DisplayName
		if framework.Version != "" {
			runtimeInfo["FRAMEWORK_VERSION"] = framework.Version
		}
		runtimeInfo["RUNTIME_TYPE"] = framework.RuntimeType
		if framework.OutputDir != "" {
			runtimeInfo["OUTPUT_DIR"] = framework.OutputDir
		}
		if framework.BuildCmd != "" {
			runtimeInfo["BUILD_CMD"] = framework.BuildCmd
		}
		if framework.StartCmd != "" {
			runtimeInfo["START_CMD"] = framework.StartCmd
		}
	} else {
		// Fallback: no specific framework detected, default to other-static
		runtimeInfo["FRAMEWORK"] = "other-static"
		runtimeInfo["FRAMEWORK_DISPLAY_NAME"] = "Other"
		runtimeInfo["RUNTIME_TYPE"] = "static"
		runtimeInfo["OUTPUT_DIR"] = "dist"
		runtimeInfo["BUILD_CMD"] = "build"
	}

	// Detect config files
	configFiles := DetectConfigFiles(buildPath)
	runtimeInfo["HAS_NPMRC"] = boolToString(configFiles.HasNpmrc)
	runtimeInfo["HAS_YARNRC"] = boolToString(configFiles.HasYarnrc)
}

// boolToString converts a boolean to "true" or "false" string
func boolToString(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

// CheckRuntimeByInventory detects project requirements using only the API inventory.
func CheckRuntimeByInventory(buildPath string, lang Lang, buildStrategy string, catalog map[string][]constants.CNBVersion) (map[string]string, error) {
	strategy := strings.ToLower(strings.TrimSpace(buildStrategy))
	if strategy != "cnb" {
		return checkRuntime(buildPath, lang, strategy)
	}
	primaryLang := PrimaryRuntimeLang(lang)
	hasDockerfile := hasLangPart(lang, Dockerfile)
	if primaryLang == Static || primaryLang == Dockerfile {
		return checkRuntime(buildPath, lang, strategy, catalog)
	}
	if len(catalog) == 0 {
		if hasDockerfile {
			return nil, nil
		}
		return nil, ErrRuntimeNotSupport
	}
	info, err := checkRuntime(buildPath, lang, strategy, catalog)
	if err != nil {
		if hasDockerfile && err == ErrRuntimeNotSupport {
			return nil, nil
		}
		return nil, err
	}
	language := RuntimeLanguageKey(lang)
	inventory := catalog[language]
	if len(inventory) == 0 {
		if hasDockerfile {
			return nil, nil
		}
		return nil, ErrRuntimeNotSupport
	}
	if info == nil {
		info = map[string]string{}
	}
	field := "RUNTIMES"
	if language == "golang" {
		field = "GOVERSION"
	}
	requested := info[field]
	actual := MatchCNBVersionFromInventory(language, requested, inventory)
	if actual == "" {
		if hasDockerfile {
			return nil, nil
		}
		return nil, ErrRuntimeNotSupport
	}
	info[field] = actual
	if info["NODE_VERSION_SOURCE"] == "" && info["RUNTIMES_SOURCE"] == "" {
		info["RUNTIMES_SOURCE"] = "default"
		if requested != "" {
			info["RUNTIMES_SOURCE"] = "project"
		}
	}
	return info, nil
}

// RuntimeLanguageKey normalizes parser languages to the capability Label keys.
// Supports composite languages like "dockerfile,Python" by resolving each comma-separated part.
func RuntimeLanguageKey(lang Lang) string {
	var fallback string
	hasStatic := false
	for _, part := range splitLangParts(lang) {
		value := strings.ToLower(string(part))
		if value == strings.ToLower(string(Dockerfile)) {
			continue
		}
		switch value {
		case "nodejs", "node", "node.js":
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
		case "static":
			hasStatic = true
		default:
			if strings.Contains(value, "node.js") {
				return "nodejs"
			}
			if strings.Contains(value, "java") {
				return "java"
			}
			if fallback == "" {
				fallback = value
			}
		}
	}
	if fallback != "" {
		return fallback
	}
	if hasStatic {
		return "nodejs"
	}
	return strings.ToLower(strings.TrimSpace(lang.String()))
}

func matchRuntimeInventory(language, spec string, catalogs ...map[string][]constants.CNBVersion) string {
	if len(catalogs) > 0 {
		return MatchCNBVersionFromInventory(language, spec, catalogs[0][language])
	}
	return MatchCNBVersion(language, spec)
}

func runtimeLanguageDisplayName(languageKey string, lang Lang) string {
	switch strings.ToLower(strings.TrimSpace(languageKey)) {
	case "dotnet":
		return ".NET"
	case "nodejs":
		return "Node.js"
	case "java":
		return "Java"
	case "golang":
		return "Go"
	case "python":
		return "Python"
	case "php":
		return "PHP"
	default:
		if trimmed := strings.TrimSpace(string(PrimaryRuntimeLang(lang))); trimmed != "" {
			return trimmed
		}
		return strings.TrimSpace(string(lang))
	}
}

func detectDeclaredRuntimeVersion(buildPath string, lang Lang) string {
	if strings.TrimSpace(buildPath) == "" {
		return ""
	}
	switch PrimaryRuntimeLang(lang) {
	case NetCore:
		projectFiles, err := filepath.Glob(path.Join(buildPath, "*.csproj"))
		if err != nil {
			return ""
		}
		for _, projectFile := range projectFiles {
			body, err := os.ReadFile(projectFile)
			if err != nil {
				continue
			}
			content := string(body)
			for _, tag := range []string{"TargetFramework", "TargetFrameworks"} {
				value := extractXMLTag(content, tag)
				if value == "" {
					continue
				}
				if tag == "TargetFrameworks" && strings.Contains(value, ";") {
					value = strings.TrimSpace(strings.Split(value, ";")[0])
				}
				if normalized, err := normalizeDotnetRuntimeVersion(value); err == nil && normalized != "" {
					return normalized
				}
				return value
			}
		}
	case Nodejs:
		body, err := os.ReadFile(path.Join(buildPath, "package.json"))
		if err != nil {
			return ""
		}
		parsed, err := simplejson.NewJson(body)
		if err != nil {
			return ""
		}
		if engines, present := parsed.CheckGet("engines"); present {
			if nodeVal, declared := engines.CheckGet("node"); declared {
				if v, err := nodeVal.String(); err == nil {
					return strings.TrimSpace(v)
				}
				if raw, err := nodeVal.Encode(); err == nil {
					return strings.TrimSpace(string(raw))
				}
			}
		}
	case Golang:
		body, err := os.ReadFile(path.Join(buildPath, "go.mod"))
		if err != nil {
			return ""
		}
		for _, line := range strings.Split(string(body), "\n") {
			line = strings.TrimSpace(line)
			if strings.HasPrefix(line, "go ") {
				raw := strings.TrimSpace(strings.TrimPrefix(line, "go "))
				if normalized, err := normalizeGolangRuntimeVersion(raw); err == nil && normalized != "" {
					return normalized
				}
				return raw
			}
			if strings.HasPrefix(line, "toolchain ") {
				raw := strings.TrimSpace(strings.TrimPrefix(line, "toolchain "))
				if normalized, err := normalizeGolangRuntimeVersion(raw); err == nil && normalized != "" {
					return normalized
				}
				return raw
			}
		}
	case PHP:
		body, err := os.ReadFile(path.Join(buildPath, "composer.json"))
		if err != nil {
			return ""
		}
		parsed, err := simplejson.NewJson(body)
		if err != nil {
			return ""
		}
		if req, present := parsed.CheckGet("require"); present {
			if phpVal, declared := req.CheckGet("php"); declared {
				if v, err := phpVal.String(); err == nil {
					return strings.TrimSpace(v)
				}
			}
		}
	case JavaMaven, JaveWar, JavaJar, Gradle:
		body, err := os.ReadFile(path.Join(buildPath, "system.properties"))
		if err != nil {
			return ""
		}
		for _, line := range strings.Split(string(body), "\n") {
			line = strings.TrimSpace(line)
			if strings.HasPrefix(strings.ToLower(line), "java.runtime.version") {
				if _, val, ok := strings.Cut(line, "="); ok {
					return strings.TrimSpace(val)
				}
			}
		}
	case Python:
		for _, filename := range []string{"runtime.txt", ".python-version"} {
			if body, err := os.ReadFile(path.Join(buildPath, filename)); err == nil {
				if v := strings.TrimSpace(string(body)); v != "" {
					return v
				}
			}
		}
	}
	return ""
}

// FormatRuntimeNotSupportDetail builds user-facing error info and remediation
// advice when source detection fails with ErrRuntimeNotSupport.
func FormatRuntimeNotSupportDetail(buildPath string, lang Lang, buildStrategy string, catalog map[string][]constants.CNBVersion) (string, string) {
	const (
		defaultError  = "代码选择的运行时版本不支持"
		defaultAdvice = "请参考文档查看平台各语言支持的Runtime版本"
	)
	if !strings.EqualFold(strings.TrimSpace(buildStrategy), "cnb") {
		return defaultError, defaultAdvice
	}
	languageKey := RuntimeLanguageKey(lang)
	displayName := runtimeLanguageDisplayName(languageKey, lang)
	declared := detectDeclaredRuntimeVersion(buildPath, lang)
	var supported []string
	seen := map[string]struct{}{}
	for _, v := range catalog[languageKey] {
		ver := strings.TrimSpace(v.Version)
		if ver == "" {
			continue
		}
		if _, exists := seen[ver]; exists {
			continue
		}
		seen[ver] = struct{}{}
		supported = append(supported, ver)
	}
	supportedList := strings.Join(supported, "、")

	switch {
	case declared != "" && supportedList != "":
		return fmt.Sprintf("%s：检测到 %s 项目声明版本 %s（当前构建环境支持：%s）", defaultError, displayName, declared, supportedList),
			fmt.Sprintf("请将项目配置中的 %s 运行时版本调整为当前构建环境支持的版本（%s），或改用 Dockerfile 构建", displayName, supportedList)
	case declared != "" && supportedList == "":
		return fmt.Sprintf("%s：检测到 %s 项目声明版本 %s，当前构建环境暂无可用的 %s 运行时版本", defaultError, displayName, declared, displayName),
			"请检查构建环境镜像与目标架构支持情况，或改用 Dockerfile 构建"
	case supportedList != "":
		return fmt.Sprintf("%s：%s 项目声明的运行时配置无法匹配当前构建环境支持的版本（%s）", defaultError, displayName, supportedList),
			fmt.Sprintf("请检查项目运行时版本配置并调整为当前构建环境支持的版本（%s），或改用 Dockerfile 构建", supportedList)
	default:
		if displayName != "" {
			return fmt.Sprintf("%s：当前构建环境暂无可用的 %s 运行时版本", defaultError, displayName),
				"请检查构建环境镜像与目标架构支持情况，或改用 Dockerfile 构建"
		}
		return defaultError, defaultAdvice
	}
}
