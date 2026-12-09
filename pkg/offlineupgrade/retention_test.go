package offlineupgrade

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// capability_id: rainbond.offline.resource-preflight
func TestRetainedSignedPackageLookupSurvivesBoundedPublicHistory(t *testing.T) {
	s := testService(t)
	ctx := context.Background()
	snapshotID := strings.Repeat("a", 64)
	retained := Package{ID: newID(), Status: "ready", Kind: offlinebundle.KindBuildEnvironment, ManifestSHA256: snapshotID}
	if err := s.create(ctx, "package", retained.ID, retained); err != nil {
		t.Fatal(err)
	}
	rows, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).List(ctx, metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	for _, cm := range rows.Items {
		cm.CreationTimestamp = metav1.NewTime(time.Now().Add(-time.Hour))
		if _, err := s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Update(ctx, &cm, metav1.UpdateOptions{}); err != nil {
			t.Fatal(err)
		}
	}
	for i := 0; i < 101; i++ {
		pkg := Package{ID: newID(), Status: "invalid"}
		if err := s.create(ctx, "package", pkg.ID, pkg); err != nil {
			t.Fatal(err)
		}
	}
	visible, err := s.ListPackages(ctx)
	if err != nil || len(visible) != 100 {
		t.Fatalf("bounded public history: %d %v", len(visible), err)
	}
	got, err := s.packageForSnapshot(ctx, snapshotID)
	if err != nil || got.ID != retained.ID {
		t.Fatalf("retained active package lost after newer uploads: %#v %v", got, err)
	}
}

// capability_id: rainbond.offline.resource-preflight
func TestOfflineMQReplacementIsRejectedBeforeEveryPatch(t *testing.T) {
	s := testService(t)
	ctx := context.Background()
	old := "registry.invalid/rbd-mq:v1"
	target := "registry.invalid/rbd-mq:v2"
	rows, err := s.Dynamic.Resource(components).Namespace(s.Config.Namespace).List(ctx, metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	mq := rows.Items[0].DeepCopy()
	mq.SetName("rbd-mq")
	mq.Object["spec"] = map[string]interface{}{"image": old}
	if _, err := s.Dynamic.Resource(components).Namespace(s.Config.Namespace).Create(ctx, mq, metav1.CreateOptions{}); err != nil {
		t.Fatal(err)
	}
	op := &Operation{ID: newID(), Action: "platform", Plan: Plan{Baseline: map[string]string{"rbd-mq": old}, Changes: []Change{{Component: "rbd-mq", Target: target}}}}
	if err := s.switchPlatform(ctx, op); err == nil {
		t.Fatal("in-memory MQ replacement accepted")
	}
	current, err := s.Dynamic.Resource(components).Namespace(s.Config.Namespace).Get(ctx, "rbd-mq", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if current.Object["spec"].(map[string]interface{})["image"] != old {
		t.Fatal("MQ image patched before maintenance refusal")
	}
}
