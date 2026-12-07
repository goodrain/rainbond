package constants

import "testing"

// capability_id: rainbond.cnb-release.architecture-catalog
func TestCNBArchitectureCatalogIsImmutableAndRejectsUnknowns(t *testing.T) {
	architectures := CNBArchitectures("java")
	if len(architectures) == 0 {
		t.Fatal("Java has no architecture inventory")
	}
	original := architectures[0]
	architectures[0] = "mutated"
	if got := CNBArchitectures("java")[0]; got != original {
		t.Fatal("caller changed release architecture catalog")
	}
	if !SupportsCNBArchitecture("java", original) {
		t.Fatal("declared Java architecture is rejected")
	}
	if SupportsCNBArchitecture("java", "s390x") || SupportsCNBArchitecture("unknown", "amd64") || SupportsCNBArchitecture("java", "") {
		t.Fatal("unknown architecture/language was guessed")
	}
	if CNBReleaseVersion == "legacy-bootstrap" {
		if !SupportsCNBArchitecture("php", "amd64") || SupportsCNBArchitecture("php", "arm64") {
			t.Fatal("legacy PHP must declare its real amd64-only builder")
		}
	}
}
