package cnb

import (
	"fmt"

	"github.com/goodrain/rainbond/builder/build"
)

// applyAPISelection translates the API's final selection into lifecycle inputs.
// Worker source files, policy snapshots and compiled catalogs cannot reselect it.
func applyAPISelection(re *build.Request) error {
	if err := build.ValidateCNBExecution(re); err != nil {
		return err
	}
	if getDependencyMirror() == "" {
		return fmt.Errorf("CNB dependency mirror is unavailable: invalid local dependency marker")
	}
	rule, ok := versionPolicyRules[effectiveVersionPolicyLanguage(re.Lang)]
	if !ok {
		return nil
	}
	ensureBuildEnvs(re)
	if re.BuildEnvs["CNB_RUNTIME_REQUESTED"] == "" {
		re.BuildEnvs["CNB_RUNTIME_REQUESTED"] = firstNonEmptyEnv(re.BuildEnvs, rule.explicitKeys...)
	}
	for _, key := range append(append([]string{rule.bpKey}, rule.setKeys...), rule.explicitKeys...) {
		re.BuildEnvs[key] = re.Runtime
	}
	re.BuildEnvs["CNB_RUNTIME_RESOLVED"] = re.Runtime
	if re.Logger != nil {
		re.Logger.Info(fmt.Sprintf("CNB %s runtime selected by API: actual=%s", rule.policyKey, re.Runtime), map[string]string{"step": "build-code", "language": rule.policyKey, "requested_version": re.BuildEnvs["CNB_RUNTIME_REQUESTED"], "actual_version": re.Runtime})
	}
	return nil
}
