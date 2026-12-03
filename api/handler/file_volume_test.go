package handler

import (
	"strings"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.file-manager.authoritative-volume-scope
func TestResolveMountedFileScope(t *testing.T) {
	volumes := []*dbmodel.TenantServiceVolume{{VolumeName: "data", VolumePath: "/data"}}
	pod := &corev1.Pod{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "app", VolumeMounts: []corev1.VolumeMount{{Name: "manual1", MountPath: "/data"}, {Name: "other", MountPath: "/data/nested", ReadOnly: true}}}}}}
	for _, scenario := range []string{"allowed", "wrong name", "outside", "prefix sibling", "traversal", "wrong container", "unmounted", "read only", "read only source"} {
		t.Run(scenario, func(t *testing.T) {
			name, target, container := "data", "/data/sub", "app"
			copy := pod.DeepCopy()
			switch scenario {
			case "wrong name":
				name = "other"
			case "outside":
				target = "/etc"
			case "prefix sibling":
				target = "/data-other"
			case "traversal":
				target = "/data/sub/../../etc"
			case "wrong container":
				container = "sidecar"
			case "unmounted":
				copy.Spec.Containers[0].VolumeMounts = nil
			case "read only":
				copy.Spec.Containers[0].VolumeMounts[0].ReadOnly = true
			case "read only source":
				copy.Spec.Volumes = []corev1.Volume{{Name: "manual1", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ReadOnly: true}}}}
			}
			scope, err := resolveMountedFileScope(volumes, copy, container, name, target)
			allowed := scenario == "allowed" || strings.HasPrefix(scenario, "read only")
			if (err == nil) != allowed {
				t.Fatalf("scope=%+v err=%v", scope, err)
			}
			if allowed && (scope.Root != "/data" || scope.Directory != "sub" || len(scope.NestedMounts) != 1 || scope.ReadOnly != strings.HasPrefix(scenario, "read only")) {
				t.Fatalf("incorrect scope: %+v", scope)
			}
		})
	}
}
