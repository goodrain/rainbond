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
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/validation"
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
	fn func(ctx context.Context, expectedVersion string, isRollback bool) ([]EndpointCheckResult, error)
}

func (s stubLive) VerifyLivePlatform(ctx context.Context, expectedVersion string, isRollback bool) ([]EndpointCheckResult, error) {
	return s.fn(ctx, expectedVersion, isRollback)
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

func TestSupervisorFailsClosedBeforeCutoverWhenLiveVerifierIsNil(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-app-ui": "reg/rainbond:v6.13.1",
	})
	patched := false
	sup := &Supervisor{
		Client:       cli,
		Candidate:    stubCandidate{err: nil},
		LiveVerifier: nil,
		Patcher: func(context.Context, *UpgradeTargetSpec) error {
			patched = true
			return nil
		},
		Rollout: stubRollout{fn: func(context.Context, string, map[string]string) (RolloutObservation, error) {
			return RolloutObservation{AllCompleted: true}, nil
		}},
		Config: Config{PollInterval: time.Millisecond, ObservationInterval: time.Millisecond, ObservationChecks: 1},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:      "upg-no-verifier",
		Namespace:      "rbd-system",
		TargetVersion:  "v6.13.2",
		Targets:        map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages: map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-app-ui": "reg/rainbond:v6.13.1"},
	})
	if patched {
		t.Fatal("must NOT patch live components when LiveVerifier is nil")
	}
	if state.Phase != PhaseAbortedBeforeCutover || !state.OldVersionAvailable {
		t.Fatalf("expected AbortedBeforeCutover with OldVersionAvailable=true, got %+v", state)
	}
	if strings.Contains(state.Message, "正式完成") {
		t.Fatalf("must NEVER claim completion when LiveVerifier is nil, got: %s", state.Message)
	}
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
	if _, err := v.VerifyLivePlatform(context.Background(), "v6.13.2", false); err == nil {
		t.Fatal("must reject top-level bean without general_message code=200 + data.bean")
	}

	// 2. Rejects missing auth material and HTTP 401/405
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
	if _, err := (&HTTPLiveVerifier{ConsoleBase: noAuthSrv.URL}).VerifyLivePlatform(context.Background(), "v6.13.2", false); err == nil {
		t.Fatal("must reject empty auth material and empty CoreAPIHealth")
	}
	if _, err := (&HTTPLiveVerifier{
		ConsoleBase:   noAuthSrv.URL,
		LoginUsername: "admin",
		LoginPassword: "wrong",
		CoreAPIHealth: noAuthSrv.URL + "/console/update/record",
	}).VerifyLivePlatform(context.Background(), "v6.13.2", false); err == nil {
		t.Fatal("must reject HTTP 401 on login endpoint")
	}

	// 3. Default zero-config ProbeJWT mode: verifies version identity, auth-verify pipeline,
	//    authenticated core API, AND legacy 6.13.1 rollback fallback (when auth-verify is 404)!
	currentVersion := "v6.13.1-release-old"
	hasAuthVerifyRoute := true
	realSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/config/info":
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{
					"bean": map[string]interface{}{
						"version": map[string]interface{}{"enable": true, "value": currentVersion},
					},
				},
			})
		case "/console/update/auth-verify":
			if !hasAuthVerifyRoute {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			if r.Header.Get("Authorization") != "GRJWT probe-jwt-ephemeral" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{
					"bean": map[string]interface{}{
						"login_pipeline_ok": true,
						"token":             "fresh-verified-jwt",
					},
				},
			})
		case "/console/users/details":
			auth := r.Header.Get("Authorization")
			if auth != "GRJWT fresh-verified-jwt" && auth != "GRJWT probe-jwt-ephemeral" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"user_id": 1}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer realSrv.Close()

	probeV := &HTTPLiveVerifier{
		ConsoleBase:   realSrv.URL,
		ProbeJWT:      "probe-jwt-ephemeral",
		CoreAPIHealth: realSrv.URL + "/console/users/details",
	}
	// Rejects old version when expecting v6.13.2
	if _, err := probeV.VerifyLivePlatform(context.Background(), "v6.13.2", false); err == nil || !strings.Contains(err.Error(), "version mismatch") {
		t.Fatalf("must reject old version instance when verifying v6.13.2, got: %v", err)
	}
	// Passes when candidate version matches v6.13.2 + auth-verify + core API return code 200
	currentVersion = "v6.13.2-release-new"
	checks, err := probeV.VerifyLivePlatform(context.Background(), "v6.13.2", false)
	if err != nil || len(checks) != 3 {
		t.Fatalf("expected default ProbeJWT forward verify to pass with 3 checks, got checks=%+v err=%v", checks, err)
	}
	// Rollback to legacy 6.13.1 without /console/update/auth-verify still verifies real JWT on /console/users/details!
	currentVersion = "v6.13.1-release-old"
	hasAuthVerifyRoute = false
	rbChecks, err := probeV.VerifyLivePlatform(context.Background(), "v6.13.1", true)
	if err != nil || len(rbChecks) != 3 {
		t.Fatalf("expected legacy 6.13.1 rollback verify to pass with 3 checks, got checks=%+v err=%v", rbChecks, err)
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
		LiveVerifier: stubLive{fn: func(context.Context, string, bool) ([]EndpointCheckResult, error) {
			return []EndpointCheckResult{{Name: "ok", Passed: true}}, nil
		}},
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
		LiveVerifier: stubLive{fn: func(context.Context, string, bool) ([]EndpointCheckResult, error) {
			return []EndpointCheckResult{{Name: "ok", Passed: true}}, nil
		}},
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
		LiveVerifier: stubLive{fn: func(_ context.Context, expectedVersion string, isRollback bool) ([]EndpointCheckResult, error) {
			if !isRollback || ExtractSemver(expectedVersion) != "6.13.1" {
				return nil, errors.New("rollback must verify previous version v6.13.1 with isRollback=true")
			}
			return []EndpointCheckResult{{Name: "console_rollback_auth", StatusCode: 200, Passed: true}}, nil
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
}

func TestSupervisorAutoRollsBackWhenConfigProbePassesButAuthFailsAndProtectsNewWrites(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-app-ui": "reg/rainbond:v6.13.2",
	})
	authBroken := true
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
		case "/console/update/auth-verify":
			if authBroken {
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"login_pipeline_ok": true, "token": "old-jwt-token"}},
			})
		case "/console/users/details":
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]interface{}{
				"code": 200,
				"data": map[string]interface{}{"bean": map[string]interface{}{"user_id": 1}},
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
				authBroken = false
				activeVersion = "v6.13.1-release-old"
			}
			return RolloutObservation{AllCompleted: true}, nil
		}},
		LiveVerifier: &HTTPLiveVerifier{
			ConsoleBase:   server.URL,
			ProbeJWT:      "ephemeral-probe-jwt",
			CoreAPIHealth: server.URL + "/console/users/details",
		},
		DBGuard: dbGuard,
		Config:  Config{PollInterval: time.Millisecond, RolloutTimeout: time.Second, RollbackTimeout: time.Second, ObservationChecks: 2, ObservationInterval: time.Millisecond},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:         "upg-auth-500",
		Namespace:         "rbd-system",
		TargetVersion:     "v6.13.2",
		PreviousVersion:   "v6.13.1",
		Targets:           map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.2"},
		PreviousImages:    map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.1"},
		PatchedComponents: []string{"rbd-app-ui"},
	})
	if state.Phase != PhaseRolledBack || !state.OldVersionAvailable {
		t.Fatalf("expected RolledBack after auth-verify 500, got %+v", state)
	}
	if !state.DBRollbackBlockedDueToNewWrites || dbGuard.restored {
		t.Fatal("auto-rollback MUST NOT blindly overwrite database when post-cutover writes were detected")
	}
}

func TestBuildCandidateVerifyJobSpecCoversSQLiteAndMySQLWithRealEphemeralLogin(t *testing.T) {
	// SQLite mode: ReadOnly Operator PVC subPaths + DATA_DIR == SQLITE_DB_PATH + real login check
	sqliteJob := BuildCandidateVerifyJobSpec("rbd-system", "upg-sqlite-1", "reg/rainbond:v6.13.2", "", "v6.13.2", "sqlite3")
	container := sqliteJob.Spec.Template.Spec.Containers[0]
	bySubPath := map[string]corev1.VolumeMount{}
	for _, m := range container.VolumeMounts {
		if m.SubPath != "" {
			bySubPath[m.SubPath] = m
		}
	}
	for _, want := range []string{"data", "console/migrations", "www/migrations"} {
		m, ok := bySubPath[want]
		if !ok || !m.ReadOnly {
			t.Fatalf("missing or non-ReadOnly Operator PVC subPath %q", want)
		}
	}
	envMap := map[string]string{}
	for _, e := range container.Env {
		envMap[e.Name] = e.Value
	}
	if envMap["DATA_DIR"] != "/staging/data" || envMap["SQLITE_DB_PATH"] != "/staging/data/db.sqlite3" {
		t.Fatalf("DATA_DIR and SQLITE_DB_PATH mismatch: %+v", envMap)
	}
	script := container.Command[2]
	if !strings.Contains(script, "refusing to verify against an empty DB") ||
		!strings.Contains(script, "Django DB path mismatch") ||
		!strings.Contains(script, "/console/users/login") ||
		!strings.Contains(script, "GRJWT ") {
		t.Fatalf("SQLite candidate verify script must clone safely, align DB path, and execute real login + GRJWT check")
	}

	// MySQL mode: STILL runs isolated candidate verification Job (no PVC mount, zero live MySQL writes)
	mysqlJob := BuildCandidateVerifyJobSpec("rbd-system", "upg-mysql-1", "reg/rainbond:v6.13.2", "", "v6.13.2", "mysql")
	if mysqlJob.Labels["rainbond.io/candidate-dbmode"] != "mysql" {
		t.Fatalf("expected mysql dbmode label, got %+v", mysqlJob.Labels)
	}
	for _, v := range mysqlJob.Spec.Template.Spec.Volumes {
		if v.PersistentVolumeClaim != nil {
			t.Fatal("MySQL candidate verify job must use isolated EmptyDir, not SQLite PVC")
		}
	}
	if !strings.Contains(mysqlJob.Spec.Template.Spec.Containers[0].Command[2], "/console/users/login") {
		t.Fatal("MySQL candidate verify job must execute real candidate login verification")
	}
}

func TestLaunchWatchdogJobUsesSecretMountNeverEnvAndCleansUpSecretOnExit(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{
		"rbd-api":    "reg/rbd-api:v6.13.1",
		"rbd-worker": "reg/rbd-worker:v6.13.1",
	})
	// Fake rbd-api health server so default external-Console path runs real CoreAPILiveVerifier!
	healthSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	}))
	defer healthSrv.Close()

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

	// 1. Console upgrade WITHOUT ProbeAuth MUST fail closed at LaunchWatchdogJob!
	if _, err := LaunchWatchdogJob(context.Background(), cli, cs, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      "upg-no-auth",
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.2"},
			PreviousImages: map[string]string{"rbd-app-ui": "reg/rainbond:v6.13.1"},
		},
		WatchdogImage: "reg/rbd-api:v6.13.1",
	}); err == nil {
		t.Fatal("Console upgrade without ProbeAuth must fail closed at LaunchWatchdogJob")
	}

	// 2. With ProbeAuth, verify token is stored ONLY in Secret mounted mode 0400 (NEVER in Job Env or ConfigMap!)
	launched, err := LaunchWatchdogJob(context.Background(), cli, cs, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      "upg-e2e-1",
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-api": "reg/rbd-api:v6.13.2", "rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-api": "reg/rbd-api:v6.13.1", "rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage:      "reg/rbd-api:v6.13.1",
		ServiceAccountName: "rainbond-operator",
		CoreAPIHealth:      healthSrv.URL,
		ProbeAuth:          &ProbeAuthMaterial{ProbeJWT: "secret-probe-jwt-do-not-leak"},
	})
	if err != nil {
		t.Fatalf("LaunchWatchdogJob failed: %v", err)
	}
	job, err := cs.BatchV1().Jobs("rbd-system").Get(context.Background(), launched.JobName, metav1.GetOptions{})
	if err != nil || job == nil {
		t.Fatalf("expected watchdog job created, got err=%v", err)
	}
	jobJSON, _ := json.Marshal(job)
	if strings.Contains(string(jobJSON), "secret-probe-jwt-do-not-leak") {
		t.Fatal("auth secret value MUST NEVER appear inside Job spec or Env")
	}
	var specCM corev1.ConfigMap
	if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: launched.SpecConfigMap}, &specCM); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(specCM.Data["spec.json"], "secret-probe-jwt-do-not-leak") {
		t.Fatal("auth secret value MUST NEVER appear inside ConfigMap")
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
	// Verify ephemeral auth Secret was cleaned up on watchdog exit!
	if _, err := cs.CoreV1().Secrets("rbd-system").Get(context.Background(), launched.AuthSecret, metav1.GetOptions{}); !apierrors.IsNotFound(err) {
		t.Fatalf("expected ephemeral auth secret deleted on exit, got err=%v", err)
	}
}

func TestResolveDefaultCoreAPIHealthDiscovery(t *testing.T) {
	ctx := context.Background()

	t.Run("prefers real v2 rbd-api-api-inner over healthz and skips grpc port 6366", func(t *testing.T) {
		cs := k8sfake.NewSimpleClientset(
			&corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: ServiceRBDAPIInner, Namespace: "rbd-system"},
				Spec: corev1.ServiceSpec{
					Ports: []corev1.ServicePort{
						// Intentionally place grpc port first to verify port selection picks 8888!
						{Name: "eventlog-grpc-server", Port: 6366, TargetPort: intstr.FromInt(6366)},
						{Name: "https", Port: 8888, TargetPort: intstr.FromInt(8888)},
					},
				},
			},
			&corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: ServiceRBDAPIHealthz, Namespace: "rbd-system"},
				Spec: corev1.ServiceSpec{
					Ports: []corev1.ServicePort{{Name: "healthz", Port: 8889, TargetPort: intstr.FromInt(8889)}},
				},
			},
		)
		got, err := ResolveDefaultCoreAPIHealth(ctx, cs, "rbd-system")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if want := "http://rbd-api-api-inner.rbd-system.svc:8888/v2/health"; got != want {
			t.Fatalf("expected %q, got %q", want, got)
		}
	})

	t.Run("custom namespace and custom port on rbd-api-api-inner", func(t *testing.T) {
		cs := k8sfake.NewSimpleClientset(
			&corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: ServiceRBDAPIInner, Namespace: "custom-rbd"},
				Spec: corev1.ServiceSpec{
					Ports: []corev1.ServicePort{
						{Name: "eventlog-grpc-server", Port: 6366},
						{Name: "https", Port: 18888, TargetPort: intstr.FromInt(8888)},
					},
				},
			},
		)
		got, err := ResolveDefaultCoreAPIHealth(ctx, cs, "custom-rbd")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if want := "http://rbd-api-api-inner.custom-rbd.svc:18888/v2/health"; got != want {
			t.Fatalf("expected %q, got %q", want, got)
		}
	})

	t.Run("falls back to rbd-api-healthz when inner service is absent", func(t *testing.T) {
		cs := k8sfake.NewSimpleClientset(
			&corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: ServiceRBDAPIHealthz, Namespace: "custom-ns"},
				Spec: corev1.ServiceSpec{
					Ports: []corev1.ServicePort{{Name: "healthz", Port: 18889, TargetPort: intstr.FromInt(8889)}},
				},
			},
		)
		got, err := ResolveDefaultCoreAPIHealth(ctx, cs, "custom-ns")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if want := "http://rbd-api-healthz.custom-ns.svc:18889/healthz"; got != want {
			t.Fatalf("expected %q, got %q", want, got)
		}
	})

	t.Run("legacy environment with only rbd-api service", func(t *testing.T) {
		cs := k8sfake.NewSimpleClientset(
			&corev1.Service{
				ObjectMeta: metav1.ObjectMeta{Name: ComponentRBDAPI, Namespace: "rbd-system"},
				Spec: corev1.ServiceSpec{
					Ports: []corev1.ServicePort{
						{Name: "mtls", Port: 8443},
						{Name: "http", Port: 8888},
					},
				},
			},
		)
		got, err := ResolveDefaultCoreAPIHealth(ctx, cs, "rbd-system")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if want := "http://rbd-api.rbd-system.svc:8888/v2/health"; got != want {
			t.Fatalf("expected %q, got %q", want, got)
		}
	})

	t.Run("missing all rbd-api services fails closed instead of guessing non-existent host", func(t *testing.T) {
		cs := k8sfake.NewSimpleClientset()
		got, err := ResolveDefaultCoreAPIHealth(ctx, cs, "rbd-system")
		if err == nil || got != "" {
			t.Fatalf("expected fail-closed error when no health service exists, got url=%q err=%v", got, err)
		}
	})
}

func TestExplicitCoreAPIHealthOverridesDiscoveryAndMissingServicesAbortBeforeMutation(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"})
	emptyCS := k8sfake.NewSimpleClientset()

	// 1. Missing default health services AND no explicit CoreAPIHealth -> LaunchWatchdogJob fails BEFORE creating any Job!
	if _, err := LaunchWatchdogJob(context.Background(), cli, emptyCS, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      "upg-missing-svc",
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage: "reg/rbd-api:v6.13.1",
	}); err == nil {
		t.Fatal("expected LaunchWatchdogJob to fail closed when default health services are absent")
	}
	jobs, _ := emptyCS.BatchV1().Jobs("rbd-system").List(context.Background(), metav1.ListOptions{})
	if len(jobs.Items) != 0 {
		t.Fatalf("expected 0 jobs created on fail-closed discovery error, got %d", len(jobs.Items))
	}

	// 2. Explicit CoreAPIHealth overrides service discovery cleanly even without default Services!
	launched, err := LaunchWatchdogJob(context.Background(), cli, emptyCS, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      "upg-explicit-health",
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage: "reg/rbd-api:v6.13.1",
		CoreAPIHealth: "http://custom-health.internal:18888/v2/health",
	})
	if err != nil {
		t.Fatalf("explicit CoreAPIHealth must succeed without default Services, got: %v", err)
	}
	var specCM corev1.ConfigMap
	if err := cli.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: launched.SpecConfigMap}, &specCM); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(specCM.Data["spec.json"], "http://custom-health.internal:18888/v2/health") {
		t.Fatalf("expected explicit CoreAPIHealth persisted in spec configmap, got: %s", specCM.Data["spec.json"])
	}
}

func TestPreCutoverUnreachableOrUnhealthyCoreAPIAbortsBeforePatchingLiveComponents(t *testing.T) {
	cli := newSupervisorClient(t, map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"})

	// Closed test server simulates unreachable DNS / refused connection on health endpoint.
	deadSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	deadURL := deadSrv.URL + "/v2/health"
	deadSrv.Close()

	patched := false
	sup := &Supervisor{
		Client:       cli,
		Candidate:    stubCandidate{err: nil},
		LiveVerifier: &CoreAPILiveVerifier{HealthURL: deadURL},
		Patcher: func(context.Context, *UpgradeTargetSpec) error {
			patched = true
			return nil
		},
		Rollout: stubRollout{fn: func(context.Context, string, map[string]string) (RolloutObservation, error) {
			return RolloutObservation{AllCompleted: true}, nil
		}},
		Config: Config{PollInterval: time.Millisecond, ObservationInterval: time.Millisecond, ObservationChecks: 1},
	}

	state := sup.Execute(context.Background(), UpgradeTargetSpec{
		UpgradeID:      "upg-dead-health",
		Namespace:      "rbd-system",
		Targets:        map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.2"},
		PreviousImages: map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"},
	})
	if patched {
		t.Fatal("must NOT patch live components when pre-cutover health verification cannot reach endpoint")
	}
	if state.Phase != PhaseAbortedBeforeCutover || !state.OldVersionAvailable {
		t.Fatalf("expected AbortedBeforeCutover with OldVersionAvailable=true, got %+v", state)
	}

	// Verify /v2/health rejects unhealthy JSON payload and accepts real Rainbond {"bean":{"status":"health"}}!
	healthStatus := "unhealthy"
	v2Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]interface{}{
			"bean": map[string]interface{}{"status": healthStatus, "info": "api service health"},
		})
	}))
	defer v2Srv.Close()
	verifier := &CoreAPILiveVerifier{HealthURL: v2Srv.URL + "/v2/health"}
	if _, err := verifier.VerifyLivePlatform(context.Background(), "", false); err == nil {
		t.Fatal("expected /v2/health with bean.status=unhealthy to fail")
	}
	healthStatus = "health"
	if checks, err := verifier.VerifyLivePlatform(context.Background(), "", false); err != nil || len(checks) != 1 || !checks[0].Passed {
		t.Fatalf("expected real Rainbond /v2/health payload to pass, got checks=%+v err=%v", checks, err)
	}
}

func TestSanitizeJobSuffixAndShortIntervalRetriesNeverCollide(t *testing.T) {
	// Two upgrade IDs differing only after the first 12 characters (1ms / 1ns apart — previously collided!)
	id1 := "upg-1798554754000000001"
	id2 := "upg-1798554754000000002"
	s1 := sanitizeJobSuffix(id1)
	s2 := sanitizeJobSuffix(id2)
	if s1 == s2 {
		t.Fatalf("short-interval retry IDs MUST NOT collide after sanitizeJobSuffix: both produced %q", s1)
	}
	for _, prefix := range []string{WatchdogJobPrefix, SpecConfigMapPrefix, AuthSecretPrefix, CandidateVerifyJobPrefix} {
		for _, suffix := range []string{s1, s2} {
			name := prefix + suffix
			if len(name) > 63 {
				t.Fatalf("generated K8s name %q exceeds 63 chars (%d)", name, len(name))
			}
			if errs := validation.IsDNS1123Label(name); len(errs) > 0 {
				t.Fatalf("generated K8s name %q is not a valid DNS-1123 label: %v", name, errs)
			}
		}
	}

	// Launch two watchdog Jobs back-to-back within <1ms using default auto-generated IDs and same-prefix IDs.
	cli := newSupervisorClient(t, map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"})
	cs := k8sfake.NewSimpleClientset(&corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: ServiceRBDAPIInner, Namespace: "rbd-system"},
		Spec:       corev1.ServiceSpec{Ports: []corev1.ServicePort{{Name: "https", Port: 8888}}},
	})
	r1, err := LaunchWatchdogJob(context.Background(), cli, cs, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      id1,
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage: "reg/rbd-api:v6.13.1",
	})
	if err != nil {
		t.Fatalf("first LaunchWatchdogJob failed: %v", err)
	}
	r2, err := LaunchWatchdogJob(context.Background(), cli, cs, "rbd-system", WatchdogLaunchRequest{
		TargetSpec: UpgradeTargetSpec{
			UpgradeID:      id2,
			Namespace:      "rbd-system",
			Targets:        map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.2"},
			PreviousImages: map[string]string{"rbd-worker": "reg/rbd-worker:v6.13.1"},
		},
		WatchdogImage: "reg/rbd-api:v6.13.1",
	})
	if err != nil {
		t.Fatalf("second rapid retry LaunchWatchdogJob collided or failed: %v", err)
	}
	if r1.JobName == r2.JobName || r1.SpecConfigMap == r2.SpecConfigMap {
		t.Fatalf("rapid retries produced duplicate resource names: %+v vs %+v", r1, r2)
	}

	// Verify NewUpgradeID generates distinct IDs in tight loops without sleeping.
	seen := map[string]struct{}{}
	for i := 0; i < 64; i++ {
		uid := NewUpgradeID()
		suf := sanitizeJobSuffix(uid)
		if _, dup := seen[suf]; dup {
			t.Fatalf("NewUpgradeID/sanitizeJobSuffix collision at iteration %d: %s -> %s", i, uid, suf)
		}
		seen[suf] = struct{}{}
	}
}
