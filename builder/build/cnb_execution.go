package build

import (
	"fmt"
	"strings"

	"github.com/Masterminds/semver/v3"
	"github.com/google/go-containerregistry/pkg/name"
)

// ValidateCNBExecution checks the selection supplied by API without selecting a
// different image, runtime or architecture from worker configuration.
func ValidateCNBExecution(re *Request) error {
	for role, reference := range map[string]string{"builder": re.CNBBuilderImage, "run": re.CNBRunImage} {
		if len(reference) > 1024 || strings.TrimSpace(reference) != reference || strings.ContainsAny(reference, "\x00\r\n\t ") {
			return fmt.Errorf("invalid API-selected CNB %s image", role)
		}
		parsed, err := name.NewDigest(reference, name.StrictValidation)
		if err != nil || !strings.HasPrefix(parsed.DigestStr(), "sha256:") || len(parsed.DigestStr()) != 71 {
			return fmt.Errorf("API-selected CNB %s image with SHA256 digest is required; resubmit the build", role)
		}
	}
	// A pure static build has no language runtime; combined Node/static builds do.
	language := strings.ToLower(string(re.Lang))
	if strings.Contains(language, "static") && !strings.Contains(language, "node") {
		return nil
	}
	if re.Runtime == "" || strings.TrimSpace(re.Runtime) != re.Runtime {
		return fmt.Errorf("API-selected CNB runtime is required; resubmit the build")
	}
	if _, err := semver.NewVersion(re.Runtime); err != nil {
		return fmt.Errorf("API-selected CNB runtime must be a resolved version")
	}
	return nil
}
