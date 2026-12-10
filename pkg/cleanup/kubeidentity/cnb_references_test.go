package kubeidentity

import (
	"errors"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.cnb.reference-protection
func TestAPIHelperIncludesExplicitCNBSourcesWithoutLeakingEnvironment(t *testing.T) {
	builder := "sources.example/custom:builder-v1"
	run := "sources.example/custom:run-v1"
	result := platformHelperEnvironmentReferences("rbd-api", []corev1.EnvVar{{Name: "CNB_BUILDER_IMAGE", Value: builder}, {Name: "CNB_RUN_IMAGE", Value: run}, {Name: "UNRELATED_AUTH", Value: "fixture-private-value"}}, nil)
	joined := "\n" + strings.Join(result.Images, "\n") + "\n"
	if !result.Complete || !strings.Contains(joined, "\n"+builder+"\n") || !strings.Contains(joined, "\n"+run+"\n") || strings.Contains(joined, "fixture-private-value") {
		t.Fatalf("API CNB sources lost or environment leaked: %#v", result)
	}
	unresolved := platformHelperEnvironmentReferences("rbd-api", []corev1.EnvVar{{Name: "CNB_BUILDER_IMAGE", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "image"}}}}, nil)
	if unresolved.Complete {
		t.Fatal("unresolved source image became complete inventory")
	}
}

// capability_id: rainbond.cnb.reference-protection
func TestAPIHelperProtectsPreparedDigestsAndFailsClosedWhilePreparing(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	if platformHelperEnvironmentReferences("rbd-api", nil, nil).Complete {
		t.Fatal("unprepared API selection became complete reference inventory")
	}
	builder := "registry.example:5000/space/ubuntu-noble-builder:0.1.2@sha256:" + strings.Repeat("a", 64)
	run := "registry.example:5000/space/ubuntu-noble-run:0.1.1@sha256:" + strings.Repeat("b", 64)
	if err := cnbruntime.PublishSelection(&cnbruntime.Selection{Images: cnbruntime.Images{Builder: builder, Run: run}, Architectures: map[string]map[string][]constants.CNBVersion{"amd64": {"nodejs": {{Version: "99.1.2", Default: true}}}}}); err != nil {
		t.Fatal(err)
	}
	result := platformHelperEnvironmentReferences("rbd-api", nil, nil)
	joined := strings.Join(result.Images, " ")
	if !result.Complete || !strings.Contains(joined, builder) || !strings.Contains(joined, run) {
		t.Fatalf("prepared target digests are unprotected: %#v", result)
	}
	cnbruntime.MarkSelectionUnavailable(errors.New("preparation failed"))
	if platformHelperEnvironmentReferences("rbd-api", nil, nil).Complete {
		t.Fatal("failed API preparation permitted incomplete cleanup reference audit")
	}
	if !platformHelperEnvironmentReferences("rbd-worker", nil, nil).Complete {
		t.Fatal("worker tried to consume API process memory")
	}
}
