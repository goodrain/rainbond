package code

import (
	"strconv"
	"strings"

	"github.com/Masterminds/semver/v3"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// CNBVersion is sourced from the completed CNB release inventory.
type CNBVersion = constants.CNBVersion

// GetCNBVersions returns the supported CNB versions for a given language.
// Supports composite languages like "dockerfile,Node.js" by checking each part.
func GetCNBVersions(lang string) []CNBVersion {
	lower := strings.ToLower(lang)
	for _, part := range strings.Split(lower, ",") {
		switch strings.TrimSpace(part) {
		case "nodejs", "node", "node.js":
			return cnbruntime.CatalogVersions("nodejs")
		case "java", "openjdk", "java-maven", "java-war", "java-jar", "gradle", "java-gradle", "javagradle":
			return cnbruntime.CatalogVersions("java")
		case "go", "golang":
			return cnbruntime.CatalogVersions("golang")
		case "python":
			return cnbruntime.CatalogVersions("python")
		case "dotnet", "netcore", ".net", ".netcore":
			return cnbruntime.CatalogVersions("dotnet")
		case "php":
			return cnbruntime.CatalogVersions("php")
		}
	}
	return []CNBVersion{}
}

// GetDefaultCNBVersion returns the default from the completed release inventory.
func GetDefaultCNBVersion(lang string) string {
	for _, version := range GetCNBVersions(lang) {
		if version.Default {
			return version.Version
		}
	}
	return ""
}

// MatchCNBVersion never falls back to another language series for an explicit
// request. Numeric major requests retain their major; compound ranges must
// satisfy the complete semver constraint.
func MatchCNBVersion(lang, versionSpec string) string {
	return matchCNBVersions(lang, versionSpec, GetCNBVersions(lang))
}

// MatchCNBVersionFromInventory uses the supplied catalog for the same matching
// rules, without consulting a different global release inventory.
func MatchCNBVersionFromInventory(lang, versionSpec string, versions []CNBVersion) string {
	return matchCNBVersions(lang, versionSpec, versions)
}

// matchCNBVersions resolves a request against one explicit immutable catalog.
// Keeping selection separate lets parser tests use fixtures without pinning a
// production release's changing dependency inventory.
func matchCNBVersions(lang, versionSpec string, versions []CNBVersion) string {
	if len(versions) == 0 {
		return ""
	}
	versionSpec = strings.TrimSpace(versionSpec)
	if versionSpec == "" {
		for _, version := range versions {
			if version.Default {
				return version.Version
			}
		}
		return ""
	}
	for _, version := range versions {
		if version.Version == versionSpec {
			return version.Version
		}
	}
	if normalized, ok := normalizeCNBVersionSpec(lang, versionSpec); ok {
		for _, version := range versions {
			if version.Version == normalized {
				return version.Version
			}
		}
		return ""
	}
	constraint, err := semver.NewConstraint(versionSpec)
	if err != nil {
		return ""
	}
	requestedMajor := extractMajorFromSpec(versionSpec)
	// Only bare numeric/family selections pin a major. Comparators and compound
	// ranges retain semver semantics (>=18 can legitimately select Node 24/26).
	if strings.ContainsAny(versionSpec, "<>=^~|, ") {
		requestedMajor = 0
	}
	var selected *semver.Version
	matched := ""
	for _, version := range versions {
		parsed, parseErr := semver.NewVersion(version.Version)
		if parseErr != nil || (requestedMajor > 0 && int(parsed.Major()) != requestedMajor) || !constraint.Check(parsed) {
			continue
		}
		// A major/minor catalog entry represents an entire patch series, not
		// an actual .0 binary. Require the constraint to cover its upper end
		// too, so "<8.3.5" cannot approve an unknown 8.3 patch such as 8.3.36.
		if components := strings.Count(version.Version, "."); components < 2 {
			upper, upperErr := semver.NewVersion(version.Version + strings.Repeat(".18446744073709551615", 2-components))
			if upperErr != nil || !constraint.Check(upper) {
				continue
			}
		}
		if selected == nil || parsed.GreaterThan(selected) {
			selected, matched = parsed, version.Version
		}
	}
	return matched
}

func normalizeCNBVersionSpec(lang, spec string) (string, bool) {
	// Plain runtime/toolchain versions retain the platform's major.minor
	// representation. Constraints must reach semver intact; removing an
	// operator would turn e.g. "<3.14" into a request for precisely 3.14.
	if strings.ContainsAny(spec, "<>=^~|, *xX") {
		return "", false
	}
	switch strings.ToLower(strings.TrimSpace(lang)) {
	case "python":
		normalized, err := normalizePythonRuntimeVersion(trimVersionSpecPrefixes(spec))
		return normalized, err == nil
	case "go", "golang":
		normalized, err := normalizeGolangRuntimeVersion(trimVersionSpecPrefixes(spec))
		return normalized, err == nil
	default:
		return "", false
	}
}

// extractMajorFromSpec extracts the major version number from a version spec.
func extractMajorFromSpec(spec string) int {
	s := trimVersionSpecPrefixes(spec)
	// Take first segment before "."
	if idx := strings.Index(s, "."); idx > 0 {
		s = s[:idx]
	}
	m, err := strconv.Atoi(strings.TrimSpace(s))
	if err != nil {
		return 0
	}
	return m
}

func trimVersionSpecPrefixes(spec string) string {
	s := strings.TrimSpace(spec)
	for _, prefix := range []string{">=", "<=", ">", "<", "^", "~", "=", "v"} {
		s = strings.TrimPrefix(s, prefix)
	}
	return s
}
