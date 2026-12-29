package upgradesupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	k8sfake "k8s.io/client-go/kubernetes/fake"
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
	fn func(ctx context.Context, expectedVersion string) ([]EndpointCheckResult, error)
}

func (s stubLive) VerifyLivePlatform(ctx context.Context, expectedVersion string) ([]EndpointCheckResult, error) {
	return s.fn(ctx, expectedVersion)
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

type failingConfigMapClient struct {
	client.Client
}

func (f failingConfigMapClient) Create(ctx context.Context, obj client.Object, opts ...client.CreateOption) error {
	if _, ok := obj.(*corev1.ConfigMap); ok {
		return errors.New("configmap quota exceeded")
	}
	return f.Client.Create(ctx, obj, opts...)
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

func TestHTTPLiveVerifierStrictGeneralMessageAuthAndCandidateVersion(t *testing.T) {
	// 1. Rejects legacy top-level bean payload (real ConfigRUDView uses general_message data.bean)
	topLevelSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]interface{}{"bean": map[string]interface{}{"version": "v6.13.2"}})
	}))
	defer topLevelSrv.Close()
	v := &HTTPLiveVerifier{
		ConsoleBase:   topLevelSrv.URL,
		LoginUsername: "admin",
		LoginPassword: "secret",
		CoreAPIHealth: topLevelSrv.URL + "/console/update/record",
	}
	if _, err := v.VerifyLivePlatform(context.Background(), "v6.13.2"); err == nil {
		t.Fatal("must reject top-level bean without general_message code=200 + data.bean")
	}

	// 2. Rejects missing login credentials and empty CoreAPIHealth (never lets 401/405 pass!)
	noAuthSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/config/info":
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"version": map[string]interface{}{"value": "v6.13.2-release"}}},
			})
		case "/console/users/login":
			w.WriteHeader(http.StatusUnauthorized)
		default:
			w.WriteHeader(http.StatusMethodNotAllowed)
		}
	}))
	defer noAuthSrv.Close()
	if _, err := (&HTTPLiveVerifier{ConsoleBase: noAuthSrv.URL}).VerifyLivePlatform(context.Background(), "v6.13.2"); err == nil {
		t.Fatal("must reject empty login credentials and empty CoreAPIHealth")
	}
	if _, err := (&HTTPLiveVerifier{
		ConsoleBase:   noAuthSrv.URL,
		LoginUsername: "admin",
		LoginPassword: "wrong",
		CoreAPIHealth: noAuthSrv.URL + "/console/update/record",
	}).VerifyLivePlatform(context.Background(), "v6.13.2"); err == nil {
		t.Fatal("must reject HTTP 401 on login endpoint")
	}

	// 3. Rejects hitting the OLD instance version even when HTTP 200 + login succeed!
	var currentVersion = "v6.13.1-release-old"
	realSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/config/info":
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"msg":  "success",
				"data": map[string]interface{}{
					"bean": map[string]interface{}{
						"version": map[string]interface{}{"enable": true, "value": currentVersion},
					},
				},
			})
		case "/console/users/login":
			if err := r.ParseForm(); err != nil || r.FormValue("nick_name") != "admin" || r.FormValue("password") != "Pass123!" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"msg":  "success",
				"data": map[string]interface{}{
					"bean": map[string]interface{}{"token": "jwt-live-token-xyz"},
				},
			})
		case "/console/update/record":
			if r.Header.Get("Authorization") != "GRJWT jwt-live-token-xyz" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"record": nil}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer realSrv.Close()

	strictV := &HTTPLiveVerifier{
		ConsoleBase:   realSrv.URL,
		LoginUsername: "admin",
		LoginPassword: "Pass123!",
		CoreAPIHealth: realSrv.URL + "/console/update/record",
	}
	if _, err := strictV.VerifyLivePlatform(context.Background(), "v6.13.2"); err == nil || !strings.Contains(err.Error(), "version mismatch") {
		t.Fatalf("must reject old version instance when verifying v6.13.2, got: %v", err)
	}

	// 4. Succeeds ONLY when candidate version matches AND JWT auth + authenticated Core API return code 200!
	currentVersion = "v6.13.2-release-new"
	checks, err := strictV.VerifyLivePlatform(context.Background(), "v6.13.2")
	if err != nil {
		t.Fatalf("expected strict verification to pass on matching v6.13.2 + real JWT auth, got: %v", err)
	}
	if len(checks) != 3 || !checks[0].Passed || !checks[1].Passed || !checks[2].Passed {
		t.Fatalf("expected all 3 checks passed, got %+v", checks)
	}
}

func TestSupervisorAbortsBeforeCutoverIfConfigMapWriteFails(t *testing.T) {
	baseCli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-app-ui": "reg/rainbond:v6.13.1",
	})
	patched := false
	sup := &Supervisor{
		Client:    failingConfigMapClient{Client: baseCli},
		Candidate: stubCandidate{err: nil},
		Patcher: func(context.Context, *UpgradeTargetSpec) error {
			patched = true
			return nil
		},
		Config: Config{PollInterval: time.Millisecond, ObservationInterval: time.Millisecond, ObservationChecks: 1},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:      "upg-cm-fail",
		Namespace:      "rbd-system",
		TargetVersion:  "v6.13.2",
		Targets:        map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages: map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-app-ui": "reg/rainbond:v6.13.1"},
	})
	if state.Phase != PhaseAbortedBeforeCutover || !state.OldVersionAvailable || state.StatePersistError == "" {
		t.Fatalf("expected AbortedBeforeCutover with StatePersistError, got %+v", state)
	}
	if patched {
		t.Fatal("must NOT patch live components when initial ConfigMap write fails")
	}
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
		LiveVerifier: stubLive{fn: func(_ context.Context, expectedVersion string) ([]EndpointCheckResult, error) {
			if ExtractSemver(expectedVersion) != "6.13.1" {
				return nil, errors.New("rollback must verify previous version v6.13.1")
			}
			return []EndpointCheckResult{{Name: "console_login", StatusCode: 200, Passed: true}}, nil
		}},
		Config: Config{PollInterval: time.Millisecond, RolloutTimeout: time.Second, RollbackTimeout: time.Second, ObservationChecks: 2, ObservationInterval: time.Millisecond},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:         "upg-pull-fail",
		Namespace:         "rbd-system",
		TargetVersion:     "v6.13.2",
		PreviousVersion:   "v6.13.1",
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
	readBack, err := ReadSupervisorState(context.Background(), cli, "rbd-system")
	if err != nil || readBack == nil || readBack.Phase != PhaseRolledBack {
		t.Fatalf("expected ReadSupervisorState RolledBack, got %+v err=%v", readBack, err)
	}
}

func TestSupervisorAutoRollsBackWhenConfigProbePassesButLoginReturns500AndProtectsNewWrites(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-app-ui": "reg/rainbond:v6.13.2",
	})
	loginBroken := true
	activeVersion := "v6.13.2-release-candidate"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/config/info":
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{
					"bean": map[string]interface{}{
						"version": map[string]interface{}{"enable": true, "value": activeVersion},
					},
				},
			})
		case "/console/users/login":
			if loginBroken {
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"token": "old-jwt-token"}},
			})
		case "/console/update/record":
			if r.Header.Get("Authorization") != "GRJWT old-jwt-token" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"record": nil}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()

	dbGuard := &stubDBGuard{unmodified: false, reason: "detected post-cutover user writes"}
	sup := &Supervisor{
		Client:    cli,
		Candidate: stubCandidate{err: nil},
		Rollout: stubRollout{fn: func(_ context.Context, _ string, desired map[string]string) (RolloutObservation, error) {
			if desired["rbd-app-ui"] == "reg/rainbond:v6.13.1" {
				// Simulate old version coming back online with working login and old version identity!
				loginBroken = false
				activeVersion = "v6.13.1-release-old"
			}
			return RolloutObservation{AllCompleted: true}, nil
		}},
		LiveVerifier: &HTTPLiveVerifier{
			ConsoleBase:   server.URL,
			LoginUsername: "admin",
			LoginPassword: "test",
			CoreAPIHealth: server.URL + "/console/update/record",
		},
		DBGuard: dbGuard,
		Config:  Config{PollInterval: time.Millisecond, RolloutTimeout: time.Second, RollbackTimeout: time.Second, ObservationChecks: 2, ObservationInterval: time.Millisecond},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:         "upg-login-500",
		Namespace:         "rbd-system",
		TargetVersion:     "v6.13.2",
		PreviousVersion:   "v6.13.1",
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

func TestBuildCandidateVerifyJobSpecAlignsDataDirSQLitePathAndFailsClosedOnMissingDB(t *testing.T) {
	job := BuildCandidateVerifyJobSpec("rbd-system", "upg-20261229", "reg/rainbond:v6.13.2", "", "v6.13.2")
	container := job.Spec.Template.Spec.Containers[0]
	mounts := container.VolumeMounts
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
	envMap := map[string]string{}
	for _, e := range container.Env {
		envMap[e.Name] = e.Value
	}
	if envMap["DATA_DIR"] != "/staging/data" || envMap["SQLITE_DB_PATH"] != "/staging/data/db.sqlite3" {
		t.Fatalf("DATA_DIR and SQLITE_DB_PATH must point to the exact same isolated clone, got %+v", envMap)
	}
	script := container.Command[2]
	if !strings.Contains(script, "refusing to verify against an empty DB") || !strings.Contains(script, "Django DB path mismatch") {
		t.Fatalf("candidate verify script must fail closed on missing source DB and verify Django DB path alignment")
	}
}

func TestLaunchWatchdogJobAndRunFromConfigMapEndToEndAutoRollback(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-worker": "reg/rbd-worker:v6.13.1",
	})
	replicas := int32(1)
	cs := k8sfake.NewSimpleClientset(
		&appsv1.Deployment{
			ObjectMeta: metav1.ObjectMeta{Name: "rbd-api", Namespace: "rbd-system", Generation: 2},
			Spec: appsv1.DeploymentSpec{
				Replicas: &replicas,
				Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"name": "rbd-api"}},
				Template: corev1.PodTemplateSpec{
					Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "rbd-api", Image: "reg/rbd-api:v6.13.1"}}},
				},
			},
			Status: appsv1.DeploymentStatus{
				ObservedGeneration: 2, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1, AvailableReplicas: 1,
			},
		},
		&appsv1.Deployment{
			ObjectMeta: metav1.ObjectMeta{Name: "rbd-worker", Namespace: "rbd-system", Generation: 2},
			Spec: appsv1.DeploymentSpec{
				Replicas: &replicas,
				Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"name": "rbd-worker"}},
				Template: corev1.PodTemplateSpec{
					Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "rbd-worker", Image: "reg/rbd-worker:v6.13.2"}}},
				},
			},
			Status: appsv1.DeploymentStatus{
				ObservedGeneration: 2, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 0, AvailableReplicas: 0, UnavailableReplicas: 1,
			},
		},
		&corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: "rbd-worker-bad", Namespace: "rbd-system", Labels: map[string]string{"name": "rbd-worker"}},
			Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "rbd-worker", Image: "reg/rbd-worker:v6.13.2"}}},
			Status: corev1.PodStatus{
				ContainerStatuses: []corev1.ContainerStatus{{
					Name: "rbd-worker",
					State: corev1.ContainerState{
						Waiting: &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff", Message: "manifest unknown"},
					},
				}},
			},
		},
	)

	launched, err := LaunchWatchdogJob(context.Background(), cli, cs, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      "upg-e2e-1",
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage:      "reg/rbd-api:v6.13.1",
		ServiceAccountName: "rainbond-operator",
	})
	if err != nil {
		t.Fatalf("LaunchWatchdogJob failed: %v", err)
	}
	job, err := cs.BatchV1().Jobs("rbd-system").Get(context.Background(), launched.JobName, metav1.GetOptions{})
	if err != nil || job == nil {
		t.Fatalf("expected watchdog job created in k8s, got err=%v", err)
	}
	if len(job.Spec.Template.Spec.Containers[0].Command) < 2 || job.Spec.Template.Spec.Containers[0].Command[1] != "upgrade-watchdog" {
		t.Fatalf("unexpected watchdog command: %v", job.Spec.Template.Spec.Containers[0].Command)
	}

	// Simulate operator reconciling worker back to v6.13.1 once watchdog patches it back!
	go func() {
		for i := 0; i < 50; i++ {
			var comp v1alpha1.RbdComponent
			if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-worker"}, &comp); err == nil && comp.Spec.Image == "reg/rbd-worker:v6.13.1" {
				dep, _ := cs.AppsV1().Deployments("rbd-system").Get(context.Background(), "rbd-worker", metav1.GetOptions{})
				if dep != nil {
					dep.Spec.Template.Spec.Containers[0].Image = "reg/rbd-worker:v6.13.1"
					dep.Status.ReadyReplicas = 1
					dep.Status.AvailableReplicas = 1
					dep.Status.UnavailableReplicas = 0
					_, _ = cs.AppsV1().Deployments("rbd-system").Update(context.Background(), dep, metav1.UpdateOptions{})
					_ = cs.CoreV1().Pods("rbd-system").Delete(context.Background(), "rbd-worker-bad", metav1.DeleteOptions{})
				}
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
	}()

	state, err := RunWatchdogFromConfigMap(context.Background(), cli, cs, "rbd-system", launched.SpecConfigMap, Config{
		PollInterval:        10 * time.Millisecond,
		RolloutTimeout:      2 * time.Second,
		RollbackTimeout:     2 * time.Second,
		ObservationChecks:   1,
		ObservationInterval: 10 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("RunWatchdogFromConfigMap failed: %v", err)
	}
	if state.Phase != PhaseRolledBack || !state.AutoRollbackTriggered || !state.OldVersionAvailable {
		t.Fatalf("expected RolledBack after worker ImagePullBackOff, got %+v", state)
	}
	for name, want := range map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-worker": "reg/rbd-worker:v6.13.1"} {
		var comp v1alpha1.RbdComponent
		if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: name}, &comp); err != nil {
			t.Fatal(err)
		}
		if comp.Spec.Image != want {
			t.Fatalf("expected %s rolled back to %s, got %s", name, want, comp.Spec.Image)
		}
	}
}
