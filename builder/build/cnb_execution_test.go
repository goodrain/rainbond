package build

import (
	"strings"
	"testing"

	"github.com/goodrain/rainbond/builder/parser/code"
)

// capability_id: rainbond.cnb.api-selected-execution
func TestValidateCNBExecutionRequiresAPISelection(t *testing.T) {
	pinned := "registry.example:5443/team/ubuntu-noble-builder:0.1.2@sha256:" + strings.Repeat("a", 64)
	for _, tc := range []struct {
		name, builder, run, runtime string
		valid                       bool
	}{
		{"selected", pinned, pinned, "99.1.2", true},
		{"missing builder", "", pinned, "99.1.2", false},
		{"missing run", pinned, "", "99.1.2", false},
		{"mutable builder", "registry.example/builder:0.1.2", pinned, "99.1.2", false},
		{"invalid digest", pinned + "x", pinned, "99.1.2", false},
		{"missing runtime", pinned, pinned, "", false},
		{"runtime constraint", pinned, pinned, ">=20", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			re := &Request{Lang: code.Nodejs, CNBBuilderImage: tc.builder, CNBRunImage: tc.run, Runtime: tc.runtime}
			if err := ValidateCNBExecution(re); (err == nil) != tc.valid {
				t.Fatalf("validation = %v, valid = %v", err, tc.valid)
			}
		})
	}
}

// capability_id: rainbond.cnb.static-runtime-free
func TestValidateCNBExecutionStaticLanguageAliases(t *testing.T) {
	pinned := "registry.example/ubuntu-noble-builder:0.1.2@sha256:" + strings.Repeat("a", 64)
	for _, tc := range []struct {
		language code.Lang
		valid    bool
	}{
		{code.Static, true},
		{code.Lang("dockerfile,static"), true},
		{code.Lang("Node.js,static"), false},
		{code.Lang("dockerfile,Node.js,static"), false},
	} {
		t.Run(string(tc.language), func(t *testing.T) {
			re := &Request{Lang: tc.language, CNBBuilderImage: pinned, CNBRunImage: pinned}
			if err := ValidateCNBExecution(re); (err == nil) != tc.valid {
				t.Fatalf("runtime-free validation of %q = %v, valid=%v", tc.language, err, tc.valid)
			}
		})
	}
}
