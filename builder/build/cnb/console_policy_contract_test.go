package cnb

import (
	"encoding/json"
	"os"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
)

// The fixture is produced by Console's real policy serializer from fixed
// inventory inputs. It is not a completed release or an online build result.
func TestConsolePolicyContractAcrossLanguages(t *testing.T) {
	data, err := os.ReadFile("testdata/console_policy_contract.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name        string                 `json:"name"`
		Lang        code.Lang              `json:"lang"`
		EnvKey      string                 `json:"env_key"`
		Requested   string                 `json:"requested"`
		Inventory   []code.CNBVersion      `json:"inventory"`
		Policy      build.CNBVersionPolicy `json:"policy"`
		ExpectError bool                   `json:"expect_error"`
		Expected    string                 `json:"expected"`
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			re := &build.Request{Lang: tc.Lang, SourceDir: t.TempDir(), BuildEnvs: map[string]string{tc.EnvKey: tc.Requested}, CNBVersionPolicy: &tc.Policy}
			rule, ok := versionPolicyRules[tc.Lang]
			if !ok {
				t.Fatalf("fixture language not dispatched: %q", tc.Lang)
			}
			actual, err := resolveVersionWithInventory(re, rule, tc.Inventory)
			if tc.ExpectError {
				if err == nil {
					t.Fatalf("forbidden/default-less policy succeeded: %+v", actual)
				}
				return
			}
			if err != nil || actual.actual != tc.Expected {
				t.Fatalf("actual=%+v error=%v, want %s", actual, err, tc.Expected)
			}
		})
	}
}
