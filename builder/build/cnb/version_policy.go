package cnb

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/BurntSushi/toml"
	"github.com/Masterminds/semver/v3"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

type versionPolicyRule struct {
	policyKey    string
	explicitKeys []string
	bpKey        string
	setKeys      []string
}

var versionPolicyRules = map[code.Lang]versionPolicyRule{
	code.JavaMaven: {policyKey: "java", explicitKeys: []string{"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_JVM_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_JVM_VERSION"}},
	code.JaveWar:   {policyKey: "java", explicitKeys: []string{"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_JVM_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_JVM_VERSION"}},
	code.JavaJar:   {policyKey: "java", explicitKeys: []string{"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_JVM_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_JVM_VERSION"}},
	code.Gradle:    {policyKey: "java", explicitKeys: []string{"BP_JVM_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_JVM_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_JVM_VERSION"}},
	code.Python:    {policyKey: "python", explicitKeys: []string{"BP_CPYTHON_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_CPYTHON_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_CPYTHON_VERSION"}},
	code.Golang:    {policyKey: "golang", explicitKeys: []string{"BP_GO_VERSION", "BUILD_GOVERSION", "GOVERSION"}, bpKey: "BP_GO_VERSION", setKeys: []string{"BUILD_GOVERSION", "BP_GO_VERSION"}},
	code.NetCore:   {policyKey: "dotnet", explicitKeys: []string{"BP_DOTNET_FRAMEWORK_VERSION"}, bpKey: "BP_DOTNET_FRAMEWORK_VERSION", setKeys: []string{"BP_DOTNET_FRAMEWORK_VERSION"}},
	code.PHP:       {policyKey: "php", explicitKeys: []string{"BP_PHP_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_PHP_VERSION", setKeys: []string{"BUILD_RUNTIMES", "BP_PHP_VERSION"}},
	code.Nodejs:    {policyKey: "nodejs", explicitKeys: []string{"CNB_NODE_VERSION", "BP_NODE_VERSION", "BUILD_RUNTIMES", "RUNTIMES"}, bpKey: "BP_NODE_VERSION", setKeys: []string{"CNB_NODE_VERSION", "BP_NODE_VERSION"}},
}

func applyVersionPolicy(re *build.Request) error {
	if !strings.EqualFold(strings.TrimSpace(re.BuildStrategy), "cnb") {
		return nil
	}

	if re.CNBSnapshot == nil && !re.CNBLegacySnapshot {
		snapshot, err := cnbruntime.CurrentSnapshot()
		if err != nil {
			return fmt.Errorf("load current CNB environment: %w", err)
		}
		re.CNBSnapshot = snapshot
	}
	rule, ok := versionPolicyRules[effectiveVersionPolicyLanguage(re.Lang)]
	architectureLanguage := rule.policyKey
	if re.Lang == code.Static {
		architectureLanguage = "nodejs"
	}
	supportedArchitectures := constants.CNBArchitectures(architectureLanguage)
	if re.CNBSnapshot != nil {
		supportedArchitectures = re.CNBSnapshot.Architectures[architectureLanguage]
	}
	if re.CNBBootstrap != nil {
		supportedArchitectures = re.CNBBootstrap.Catalog[architectureLanguage].SupportedArchitectures
	}
	supportsArchitecture := false
	for _, candidate := range supportedArchitectures {
		if candidate == re.Arch {
			supportsArchitecture = true
		}
	}
	if arch := strings.TrimSpace(re.Arch); arch != "" && architectureLanguage != "" && !supportsArchitecture {
		return fmt.Errorf("CNB %s builds do not support target architecture %s in this release (supported: %s)", architectureLanguage, arch, strings.Join(supportedArchitectures, ", "))
	}
	if !ok {
		return nil
	}
	capability := capabilityForRequest(re, rule.policyKey)
	inventory := constants.CNBVersions(rule.policyKey)
	if re.CNBSnapshot != nil {
		inventory = re.CNBSnapshot.Languages[rule.policyKey]
	}
	if re.CNBBootstrap != nil {
		inventory = re.CNBBootstrap.Catalog[rule.policyKey].Versions
	}

	resolution, err := resolveVersionWithInventory(re, rule, inventory)
	resolved := resolution.actual
	if err != nil {
		return err
	}
	if re.CNBSnapshot != nil && re.CNBSnapshot.Bootstrap == nil && resolution.fallback {
		return fmt.Errorf("CNB %s selection %s is unavailable in environment %s; select a supported runtime before rebuilding", rule.policyKey, resolution.requested, re.CNBSnapshot.Version)
	}
	if err := guardRuntimeCapability(re, rule.policyKey, capability, resolution.usesDefault); err != nil {
		return err
	}
	if resolved == "" {
		return nil
	}

	if re.BuildEnvs == nil {
		re.BuildEnvs = map[string]string{}
	}
	re.Runtime = resolved
	re.CNBDefaultUsed = resolution.usesDefault
	for _, key := range append(append([]string{rule.bpKey}, rule.setKeys...), rule.explicitKeys...) {
		re.BuildEnvs[key] = resolved
	}
	re.BuildEnvs["CNB_RUNTIME_REQUESTED"] = resolution.requested
	re.BuildEnvs["CNB_RUNTIME_RESOLVED"] = resolved
	if re.Logger != nil {
		requested := resolution.requested
		if requested == "" {
			requested = "<default>"
		}
		message := fmt.Sprintf("CNB %s runtime: requested=%s, actual=%s", rule.policyKey, requested, resolved)
		if resolution.fallback {
			message = fmt.Sprintf("原版本 %s 不在当前构建环境，已自动使用默认版本 %s。%s", requested, resolved, message)
		}
		re.Logger.Info(message, map[string]string{
			"step": "build-code", "language": rule.policyKey, "requested_version": resolution.requested, "actual_version": resolved,
		})
	}
	return nil
}

// The CNB dispatcher treats composite language types (e.g. "dockerfile,Python", "Node.js,static")
// by resolving the primary non-Dockerfile language.
func effectiveVersionPolicyLanguage(lang code.Lang) code.Lang {
	return code.PrimaryRuntimeLang(lang)
}

type runtimeVersionResolution struct {
	requested   string
	actual      string
	fallback    bool
	usesDefault bool
}

func resolveVersionWithInventory(re *build.Request, rule versionPolicyRule, inventory []code.CNBVersion) (runtimeVersionResolution, error) {
	policy := getLanguagePolicy(re.CNBVersionPolicy, rule.policyKey)
	if re.CNBVersionPolicy != nil && (policy == nil || policy.AllowedVersions == nil) {
		return runtimeVersionResolution{}, fmt.Errorf("CNB %s policy must include its allowed_versions", rule.policyKey)
	}
	requested := firstNonEmptyEnv(re.BuildEnvs, rule.explicitKeys...)
	constraint, err := projectVersionConstraint(re)
	if err != nil {
		return runtimeVersionResolution{}, err
	}
	if requested == "" {
		if constraint != "" {
			requested = code.MatchCNBVersionFromInventory(rule.policyKey, constraint, inventory)
			if requested == "" {
				return runtimeVersionResolution{}, fmt.Errorf("CNB %s project constraint %q has no supported runtime", rule.policyKey, constraint)
			}
		}
	}
	fallback := requested != ""
	if requested != "" {
		lang := effectiveVersionPolicyLanguage(re.Lang)
		var normalized string
		var err error
		if lang == code.Nodejs {
			normalized, err = normalizeNodeVersionFromInventory(requested, inventory)
		} else {
			normalized, err = normalizeVersionByLanguage(lang, requested)
		}
		if err != nil {
			return runtimeVersionResolution{}, err
		}
		if normalized != "" {
			if _, err := semver.NewVersion(normalized); err != nil {
				return runtimeVersionResolution{}, fmt.Errorf("invalid %s CNB version %q", rule.policyKey, requested)
			}
			for _, version := range inventory {
				if version.Version == normalized {
					if validateProjectConstraint(rule.policyKey, normalized, constraint) != nil {
						// A changed project may invalidate an otherwise available saved
						// version. Only an allowed default satisfying it may replace it.
						fallback = false
						break
					}
					if err := ensureAllowedByPolicy(rule.policyKey, normalized, policy); err != nil {
						return runtimeVersionResolution{}, err
					}
					return runtimeVersionResolution{requested: requested, actual: normalized}, nil
				}
			}
		}
	}
	// Missing selections and versions invalidated by a changed project reach
	// default selection. An available, compatible but forbidden request does not.
	candidate := ""
	if policy != nil {
		candidate = strings.TrimSpace(policy.DefaultVersion)
	} else {
		for _, version := range inventory {
			if version.Default {
				if candidate != "" {
					return runtimeVersionResolution{}, fmt.Errorf("CNB %s environment has no unambiguous current default", rule.policyKey)
				}
				candidate = version.Version
			}
		}
	}
	available := false
	for _, version := range inventory {
		if version.Version == candidate {
			available = true
			break
		}
	}
	if candidate == "" || !available {
		return runtimeVersionResolution{}, fmt.Errorf("CNB %s environment has no supported current default for requested version %q", rule.policyKey, requested)
	}
	if policy != nil && policy.VisibleVersions != nil {
		visible := false
		for _, version := range policy.VisibleVersions {
			if version == candidate {
				visible = true
				break
			}
		}
		if !visible {
			return runtimeVersionResolution{}, fmt.Errorf("CNB %s environment default %s is not visible in the current policy", rule.policyKey, candidate)
		}
	}
	if err := ensureAllowedByPolicy(rule.policyKey, candidate, policy); err != nil {
		return runtimeVersionResolution{}, fmt.Errorf("CNB %s environment has no allowed current default: %w", rule.policyKey, err)
	}
	if err := validateProjectConstraint(rule.policyKey, candidate, constraint); err != nil {
		return runtimeVersionResolution{}, err
	}
	return runtimeVersionResolution{requested: requested, actual: candidate, fallback: fallback, usesDefault: true}, nil
}

func guardRuntimeCapability(re *build.Request, key string, capability cnbruntime.Language, usesDefault bool) error {
	policy := getLanguagePolicy(re.CNBVersionPolicy, key)
	if policy != nil && policy.RuntimeIdentity != "" && (capability.State != "verified" || policy.RuntimeIdentity != capability.Identity) {
		return fmt.Errorf("CNB runtime is updating: reload the current build configuration before submitting")
	}
	if usesDefault && capability.State != "verified" {
		return fmt.Errorf("CNB automatic runtime capability is unknown: the configured Builder/Run images have no matching release evidence")
	}
	return nil
}

func projectVersionConstraint(re *build.Request) (string, error) {
	lang := effectiveVersionPolicyLanguage(re.Lang)
	if lang == code.Nodejs || lang == code.PHP {
		file, section, name := "package.json", "engines", "node"
		if lang == code.PHP {
			file, section, name = "composer.json", "require", "php"
		}
		body, err := os.ReadFile(filepath.Join(re.SourceDir, file))
		if os.IsNotExist(err) {
			return "", nil
		}
		if err != nil {
			return "", err
		}
		var pkg map[string]json.RawMessage
		if err := json.Unmarshal(body, &pkg); err != nil {
			return "", err
		}
		var requirements map[string]json.RawMessage
		if raw, present := pkg[section]; present {
			if err := json.Unmarshal(raw, &requirements); err != nil {
				return "", err
			}
		}
		if raw, ok := requirements[name]; ok {
			var spec string
			if err := json.Unmarshal(raw, &spec); err != nil {
				return "", fmt.Errorf("invalid project %s.%s constraint", section, name)
			}
			return strings.TrimSpace(spec), nil
		}
		return "", nil
	}
	if lang == code.Python {
		// runtime.txt is a legacy slug input, deliberately ignored by CNB.
		for _, file := range []string{".python-version"} {
			body, err := os.ReadFile(filepath.Join(re.SourceDir, file))
			if os.IsNotExist(err) {
				continue
			}
			if err != nil {
				return "", err
			}
			return strings.TrimPrefix(strings.TrimSpace(string(body)), "python-"), nil
		}
		body, err := os.ReadFile(filepath.Join(re.SourceDir, "pyproject.toml"))
		if os.IsNotExist(err) {
			return "", nil
		}
		if err != nil {
			return "", err
		}
		var project struct {
			Project struct {
				RequiresPython string `toml:"requires-python"`
			}
			Tool struct {
				Poetry struct{ Dependencies map[string]interface{} }
			}
		}
		if err := toml.Unmarshal(body, &project); err != nil {
			return "", err
		}
		if project.Project.RequiresPython != "" {
			return project.Project.RequiresPython, nil
		}
		if value, ok := project.Tool.Poetry.Dependencies["python"].(string); ok {
			return value, nil
		}
		return "", nil
	}
	if lang == code.Golang {
		body, err := os.ReadFile(filepath.Join(re.SourceDir, "go.mod"))
		if err != nil && !os.IsNotExist(err) {
			return "", err
		}
		for _, line := range strings.Split(string(body), "\n") {
			fields := strings.Fields(line)
			if len(fields) >= 2 && fields[0] == "go" {
				return ">=" + fields[1], nil
			}
		}
	}
	constraint, err := detectVersionFromSource(re)
	if effectiveVersionPolicyLanguage(re.Lang) == code.Golang && constraint != "" {
		// A go directive declares the minimum required toolchain, not an exact pin.
		constraint = ">=" + constraint
	}
	return constraint, err
}

func validateProjectConstraint(language, version, constraint string) error {
	if constraint != "" && code.MatchCNBVersionFromInventory(language, constraint, []code.CNBVersion{{Version: version}}) == "" {
		return fmt.Errorf("CNB %s runtime %s does not satisfy project constraint %q", language, version, constraint)
	}
	return nil
}

func detectVersionFromSource(re *build.Request) (string, error) {
	runtimeInfo, err := code.CheckRuntimeByStrategy(re.SourceDir, effectiveVersionPolicyLanguage(re.Lang), "cnb")
	if err != nil {
		return "", err
	}
	if runtimeInfo["NODE_VERSION_SOURCE"] == "default" {
		return "", nil
	}
	switch effectiveVersionPolicyLanguage(re.Lang) {
	case code.Golang:
		return strings.TrimSpace(runtimeInfo["GOVERSION"]), nil
	case code.NetCore:
		return strings.TrimSpace(runtimeInfo["RUNTIMES"]), nil
	default:
		return strings.TrimSpace(runtimeInfo["RUNTIMES"]), nil
	}
}

func getLanguagePolicy(policy *build.CNBVersionPolicy, key string) *build.CNBLanguagePolicy {
	if policy == nil || len(policy.Languages) == 0 {
		return nil
	}
	langPolicy, ok := policy.Languages[key]
	if !ok {
		return nil
	}
	return &langPolicy
}

func firstNonEmptyEnv(envs map[string]string, keys ...string) string {
	for _, key := range keys {
		if value := strings.TrimSpace(envs[key]); value != "" {
			return value
		}
	}
	return ""
}

func ensureAllowedByPolicy(policyKey, version string, policy *build.CNBLanguagePolicy) error {
	if policy == nil || policy.AllowedVersions == nil || version == "" {
		return nil
	}
	for _, item := range policy.AllowedVersions {
		if item == version {
			return nil
		}
	}
	return fmt.Errorf("%s version %s is not allowed by cnb version policy", policyKey, version)
}

func normalizeVersionByLanguage(lang code.Lang, version string) (string, error) {
	version = strings.TrimSpace(version)
	if version == "" {
		return "", nil
	}

	switch lang {
	case code.JavaMaven, code.JaveWar, code.JavaJar, code.Gradle:
		if strings.HasPrefix(version, "1.") {
			version = version[2:]
		}
		parts := strings.Split(version, ".")
		if len(parts) < 1 || parts[0] == "" {
			return "", fmt.Errorf("invalid java cnb version %q", version)
		}
		return parts[0], nil
	case code.Python:
		if strings.HasPrefix(version, "python-") {
			version = version[len("python-"):]
		}
		parts := strings.Split(version, ".")
		if len(parts) < 2 {
			return "", fmt.Errorf("invalid python cnb version %q", version)
		}
		return strings.Join(parts[:2], "."), nil
	case code.Golang:
		if strings.HasPrefix(version, "go") {
			version = version[2:]
		}
		parts := strings.Split(version, ".")
		if len(parts) < 2 {
			return "", fmt.Errorf("invalid golang cnb version %q", version)
		}
		return strings.Join(parts[:2], "."), nil
	case code.PHP:
		parts := strings.Split(version, ".")
		if len(parts) < 2 {
			return "", fmt.Errorf("invalid php cnb version %q", version)
		}
		return strings.Join(parts[:2], "."), nil
	case code.NetCore:
		version = strings.TrimPrefix(strings.ToLower(version), "net")
		parts := strings.Split(version, ".")
		if len(parts) < 2 {
			return "", fmt.Errorf("invalid dotnet cnb version %q", version)
		}
		return strings.Join(parts[:2], "."), nil
	case code.Nodejs:
		return normalizeNodeVersion(version)
	default:
		return version, nil
	}
}

func normalizeNodeVersion(version string) (string, error) {
	return normalizeNodeVersionFromInventory(version, code.GetCNBVersions("nodejs"))
}

func normalizeNodeVersionFromInventory(version string, inventory []code.CNBVersion) (string, error) {
	if strings.TrimSpace(version) == "" {
		return "", nil
	}
	if !strings.ContainsAny(version, "0123456789") {
		return "", fmt.Errorf("invalid nodejs cnb version %q", version)
	}
	if _, err := semver.NewConstraint(version); err != nil {
		return "", fmt.Errorf("invalid nodejs cnb version %q", version)
	}
	return code.MatchCNBVersionFromInventory("nodejs", version, inventory), nil
}
