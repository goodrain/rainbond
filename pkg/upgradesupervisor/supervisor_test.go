package upgradesupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type stubCandidate struct {
	err error
}

func (s stubCandidate) VerifyCandidate(context.Context, UpgradeTargetSpec) error { return s.err }

type stubRollout struct {
	fn func(ctx context.Context, ns string, desired map[string]string) (RolloutObservation, error)
}

func (s stubRollout) ObserveRollout(ctx context.Context, ns string, desired map[string]string) (RolloutObservation, error) {
	return s.fn(ctx, ns, desired)
}

type stubLive struct {
	fn func(ctx context.Context) ([]EndpointCheckResult, error)
}

func (s stubLive) VerifyLivePlatform(ctx context.Context) ([]EndpointCheckResult, error) {
	return s.fn(ctx)
}

type stubDBGuard struct {
	unmodified bool
	reason     string
	restored   bool
}

func (g *stubDBGuard) CanSafelyRestoreDatabase(context.Context) (bool, string) {
	return g.unmodified, g.reason
}
func (g *stubDBGuard) RestoreDatabase(context.Context) error {
	g.restored = true
	return nil
}

func newSupervisorClient(t *testing.T, comps map[string]string) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := v1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	objs := make([]client.Object, 0, len(comps))
	for name, img := range comps {
		objs = append(objs, &v1alpha1.RbdComponent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "rbd-system"},
			Spec:       v1alpha1.RbdComponentSpec{Image: img},
		})
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
}

func TestSupervisorCandidateFailureAbortsBeforeTouchingLiveComponents(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-app-ui": "reg/rainbond:v6.13.1",
	})
	patched := false
	sup := &Supervisor{
		Client:    cli,
		Candidate: stubCandidate{err: errors.New("isolated SQLite migration failed: column conflict")},
		Patcher: func(context.Context, *UpgradeTargetSpec) error {
			patched = true
			return nil
		},
		Config: Config{PollInterval: time.Millisecond, ObservationInterval: time.Millisecond, ObservationChecks: 2},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:      "upg-cand-fail",
		Namespace:      "rbd-system",
		TargetVersion:  "v6.13.2",
		Targets:        map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages: map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-app-ui": "reg/rainbond:v6.13.1"},
	})
	if state.Phase != PhaseAbortedBeforeCutover || !state.OldVersionAvailable {
		t.Fatalf("expected AbortedBeforeCutover with old version available, got %+v", state)
	}
	if patched {
		t.Fatal("live components must NOT be patched when isolated candidate verification fails")
	}
	var uiComp v1alpha1.RbdComponent
	if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-app-ui"}, &uiComp); err != nil {
		t.Fatal(err)
	}
	if uiComp.Spec.Image != "reg/rainbond:v6.13.1" {
		t.Fatalf("expected live rbd-app-ui untouched at v6.13.1, got %s", uiComp.Spec.Image)
	}
}

func TestSupervisorAutoRollsBackOnImagePullFailureAndNeverTouchesMQ(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.2",
		"rbd-app-ui": "reg/rainbond:v6.13.2",
		"rbd-mq":     "reg/rbd-mq:v6.13.1",
	})
	sup := &Supervisor{
		Client:    cli,
		Candidate: stubCandidate{err: nil},
		Rollout: stubRollout{fn: func(_ context.Context, _ string, desired map[string]string) (RolloutObservation, error) {
			if desired["rbd-app-ui"] == "reg/rainbond:v6.13.2" {
				return RolloutObservation{AnyFailed: true, Summary: "rbd-app-ui: ImagePullBackOff"}, nil
			}
			return RolloutObservation{AllCompleted: true}, nil
		}},
		LiveVerifier: stubLive{fn: func(context.Context) ([]EndpointCheckResult, error) {
			return []EndpointCheckResult{{Name: "console_login", StatusCode: 200, Passed: true}}, nil
		}},
		Config: Config{PollInterval: time.Millisecond, RolloutTimeout: time.Second, RollbackTimeout: time.Second, ObservationChecks: 2, ObservationInterval: time.Millisecond},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:         "upg-pull-fail",
		Namespace:         "rbd-system",
		TargetVersion:     "v6.13.2",
		Targets:           map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages:    map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-app-ui": "reg/rainbond:v6.13.1", "rbd-mq": "reg/rbd-mq:v6.13.0"},
		PatchedComponents: []string{"rbd-api", "rbd-app-ui", "rbd-mq"},
	})
	if state.Phase != PhaseRolledBack || !state.AutoRollbackTriggered || !state.OldVersionAvailable {
		t.Fatalf("expected RolledBack with old version verified available, got %+v", state)
	}
	for name, want := range map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-app-ui": "reg/rainbond:v6.13.1",
		"rbd-mq":     "reg/rbd-mq:v6.13.1",
	} {
		var comp v1alpha1.RbdComponent
		if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: name}, &comp); err != nil {
			t.Fatal(err)
		}
		if comp.Spec.Image != want {
			t.Fatalf("component %s expected %s, got %s", name, want, comp.Spec.Image)
		}
	}
	// Verify watchdog state persisted to cluster ConfigMap for Console/UI visibility.
	var cm corev1.ConfigMap
	if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: StateConfigMapName}, &cm); err != nil {
		t.Fatalf("expected watchdog ConfigMap persisted, got %v", err)
	}
}

func TestSupervisorAutoRollsBackWhenConfigProbePassesButLoginReturns500AndProtectsNewWrites(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-app-ui": "reg/rainbond:v6.13.2",
	})
	loginBroken := true
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/config/info":
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{"bean": map[string]interface{}{"version": "test"}})
		case "/console/users/login":
			if loginBroken {
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{"token": "ok"})
		default:
			w.WriteHeader(http.StatusOK)
		}
	}))
	defer server.Close()

	dbGuard := &stubDBGuard{unmodified: false, reason: "detected post-cutover user writes"}
	sup := &Supervisor{
		Client:    cli,
		Candidate: stubCandidate{err: nil},
		Rollout: stubRollout{fn: func(_ context.Context, _ string, desired map[string]string) (RolloutObservation, error) {
			if desired["rbd-app-ui"] == "reg/rainbond:v6.13.1" {
				// Simulate old version coming back online with working login!
				loginBroken = false
			}
			return RolloutObservation{AllCompleted: true}, nil
		}},
		LiveVerifier: &HTTPLiveVerifier{
			ConsoleBase:   server.URL,
			LoginPayload:  `{"nick_name":"admin","password":"test"}`,
			CoreAPIHealth: server.URL + "/console/update/record",
		},
		DBGuard: dbGuard,
		Config:  Config{PollInterval: time.Millisecond, RolloutTimeout: time.Second, RollbackTimeout: time.Second, ObservationChecks: 2, ObservationInterval: time.Millisecond},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:         "upg-login-500",
		Namespace:         "rbd-system",
		TargetVersion:     "v6.13.2",
		Targets:           map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages:    map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.1"},
		PatchedComponents: []string{"rbd-app-ui"},
	})
	if state.Phase != PhaseRolledBack || !state.OldVersionAvailable {
		t.Fatalf("expected RolledBack after login 500, got %+v", state)
	}
	if !state.DBRollbackBlockedDueToNewWrites || dbGuard.restored {
		t.Fatal("auto-rollback MUST NOT blindly overwrite database when post-cutover writes were detected")
	}
}

func TestBuildCandidateVerifyJobSpecUsesReadOnlyOperatorSubPaths(t *testing.T) {
	job := BuildCandidateVerifyJobSpec("rbd-system", "upg-20261229", "reg/rainbond:v6.13.2", "")
	mounts := job.Spec.Template.Spec.Containers[0].VolumeMounts
	bySubPath := map[string]corev1.VolumeMount{}
	for _, m := range mounts {
		if m.SubPath != "" {
			bySubPath[m.SubPath] = m
		}
	}
	for _, want := range []string{"data", "console/migrations", "www/migrations"} {
		m, ok := bySubPath[want]
		if !ok {
			t.Fatalf("missing required Operator PVC subPath %q in candidate verify job", want)
		}
		if !m.ReadOnly {
			t.Fatalf("candidate verify mount for subPath %q MUST be ReadOnly", want)
		}
	}
}
