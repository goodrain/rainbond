package offlineupgrade

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"encoding/xml"
	"go/parser"
	"go/token"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

// verifierAPIServer exercises real REST serialization and Kubernetes resource
// creation. Its explicit Job observations do not claim containers were built.
type verifierAPIServer struct {
	mu                                            sync.Mutex
	jobs                                          map[string]batchv1.Job
	configMaps                                    map[string]corev1.ConfigMap
	api                                           corev1.Pod
	node                                          corev1.Pod
	log                                           string
	failBuild, failRun, neverComplete, logFailure bool
	credentialUnavailable                         bool
	runPods                                       int
}

func verifierSnapshot() *cnbruntime.Snapshot {
	sha := strings.Repeat("a", 64)
	s := &cnbruntime.Snapshot{SchemaVersion: 1, ID: sha, Version: "verified-test-environment", PlatformRange: ">=6.12.0 <7.0.0", Protocol: 1, ManifestSHA256: sha, LockSHA256: sha,
		Images: map[string]string{"builder": "goodrain.me/builder@sha256:" + sha, "run": "goodrain.me/run@sha256:" + sha, "php_builder": "goodrain.me/php-builder@sha256:" + sha, "php_run": "goodrain.me/php-run@sha256:" + sha}, Languages: map[string][]constants.CNBVersion{}, Architectures: map[string][]string{}, DependencyMirrors: map[string]string{"amd64": "file://../../../../grdata/cnb/releases/" + sha + "/amd64"}, NginxBuildpackVersion: "1.3.8"}
	for lang, version := range map[string]string{"nodejs": "22.1.0", "java": "17", "python": "3.13", "golang": "1.26", "dotnet": "8.0", "php": "8.3"} {
		s.Languages[lang] = []constants.CNBVersion{{Version: version, Default: true}}
		s.Architectures[lang] = []string{"amd64"}
	}
	return s
}

func newVerifierClient(t *testing.T) (*Service, *verifierAPIServer, chaosNode) {
	t.Helper()
	a := &verifierAPIServer{jobs: map[string]batchv1.Job{}, configMaps: map[string]corev1.ConfigMap{}, log: "offline-smoke-ok\n", runPods: 1}
	a.api = corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "api", Namespace: "rbd-system"}, Spec: corev1.PodSpec{NodeName: "control-node", Containers: []corev1.Container{{Name: "api", Image: "goodrain.me/api@sha256:" + strings.Repeat("b", 64)}}, ImagePullSecrets: []corev1.LocalObjectReference{{Name: "hub-registry-auth"}}, HostAliases: []corev1.HostAlias{{IP: "10.0.0.20", Hostnames: []string{"goodrain.me"}}}}}
	a.node = corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", Labels: map[string]string{"name": "rbd-chaos"}}, Spec: corev1.PodSpec{NodeName: "build-node", Containers: []corev1.Container{{Name: "chaos", VolumeMounts: []corev1.VolumeMount{{Name: "grdata", MountPath: "/grdata"}, {Name: "customer-source", MountPath: "/customer"}}}}, Volumes: []corev1.Volume{{Name: "grdata", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/opt/rainbond/grdata"}}}, {Name: "customer-source", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/customer/source"}}}, {Name: "customer-secret", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "customer-database"}}}}}}
	server := httptest.NewServer(http.HandlerFunc(a.serveHTTP))
	t.Cleanup(server.Close)
	client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL, ContentConfig: rest.ContentConfig{ContentType: "application/json", AcceptContentTypes: "application/json"}})
	if err != nil {
		t.Fatal(err)
	}
	s := NewService(client, nil, Config{Namespace: "rbd-system", Root: t.TempDir(), PodName: "api", PlatformVersion: "v6.12.0", Registry: "goodrain.me"})
	return s, a, chaosNode{Name: "build-node", Arch: "amd64", Pod: a.node}
}

func (a *verifierAPIServer) serveHTTP(w http.ResponseWriter, r *http.Request) {
	a.mu.Lock()
	defer a.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	write := func(v interface{}) { _ = json.NewEncoder(w).Encode(v) }
	notFound := func() {
		w.WriteHeader(http.StatusNotFound)
		write(metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: "Failure", Reason: metav1.StatusReasonNotFound, Code: 404})
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/api/v1/namespaces/rbd-system/pods/api":
		write(&a.api)
	case r.Method == http.MethodGet && r.URL.Path == "/api/v1/nodes/build-node":
		write(&corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "build-node"}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{Architecture: "amd64"}}})
	case r.Method == http.MethodGet && r.URL.Path == "/api/v1/namespaces/rbd-system/pods":
		selector := r.URL.Query().Get("labelSelector")
		if selector == "name=rbd-chaos" {
			write(&corev1.PodList{Items: []corev1.Pod{a.node}})
			return
		}
		if selector == "name=rbd-gateway" {
			write(&corev1.PodList{})
			return
		}
		if strings.HasPrefix(selector, "job-name=") {
			job := strings.TrimPrefix(selector, "job-name=")
			pods := []corev1.Pod{}
			for i := 0; i < a.runPods; i++ {
				pods = append(pods, corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: job + "-pod"}, Status: corev1.PodStatus{Phase: corev1.PodSucceeded}})
			}
			write(&corev1.PodList{Items: pods})
			return
		}
		write(&corev1.PodList{})
	case r.Method == http.MethodGet && len(parts) == 7 && parts[4] == "pods" && parts[6] == "log":
		if a.logFailure {
			w.WriteHeader(500)
			write(metav1.Status{Status: "Failure", Reason: metav1.StatusReasonInternalError, Code: 500})
			return
		}
		w.Header().Set("Content-Type", "text/plain")
		_, _ = io.WriteString(w, a.log)
	case r.Method == http.MethodGet && len(parts) >= 5 && parts[4] == "secrets":
		if len(parts) == 6 && parts[5] == "hub-registry-auth" && !a.credentialUnavailable {
			write(&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "hub-registry-auth"}, Type: corev1.SecretTypeDockerConfigJson, Data: map[string][]byte{corev1.DockerConfigJsonKey: []byte(`{"auths":{"goodrain.me":{}}}`)}})
			return
		}
		notFound()
	case r.Method == http.MethodPost && r.URL.Path == "/api/v1/namespaces/rbd-system/configmaps":
		var cm corev1.ConfigMap
		if json.NewDecoder(r.Body).Decode(&cm) != nil {
			w.WriteHeader(400)
			return
		}
		a.configMaps[cm.Name] = cm
		w.WriteHeader(201)
		write(&cm)
	case r.Method == http.MethodGet && len(parts) == 6 && parts[4] == "configmaps":
		cm, ok := a.configMaps[parts[5]]
		if !ok {
			notFound()
			return
		}
		write(&cm)
	case r.Method == http.MethodPut && len(parts) == 6 && parts[4] == "configmaps":
		var cm corev1.ConfigMap
		if json.NewDecoder(r.Body).Decode(&cm) != nil {
			w.WriteHeader(400)
			return
		}
		a.configMaps[cm.Name] = cm
		write(&cm)
	case r.Method == http.MethodPost && r.URL.Path == "/apis/batch/v1/namespaces/rbd-system/jobs":
		var job batchv1.Job
		if json.NewDecoder(r.Body).Decode(&job) != nil {
			w.WriteHeader(400)
			return
		}
		a.jobs[job.Name] = job
		w.WriteHeader(201)
		write(&job)
	case r.Method == http.MethodGet && len(parts) == 7 && parts[5] == "jobs":
		job, ok := a.jobs[parts[6]]
		if !ok {
			notFound()
			return
		}
		run := strings.HasSuffix(job.Name, "-run")
		if a.failBuild && !run || a.failRun && run {
			job.Status.Failed = 1
		} else if !a.neverComplete {
			job.Status.Succeeded = 1
		}
		write(&job)
	default:
		notFound()
	}
}

// capability_id: rainbond.offline.native-verification-protocol
func TestVerifierCreatesIsolatedNativeBuildAndRunJobs(t *testing.T) {
	for _, language := range []string{"nodejs", "java", "python", "golang", "dotnet", "php"} {
		t.Run(language, func(t *testing.T) {
			s, server, node := newVerifierClient(t)
			snapshot := verifierSnapshot()
			op := &Operation{ID: newID(), Attempt: 1}
			if err := s.verifyLanguage(context.Background(), op, snapshot, node, language); err != nil {
				t.Fatal(err)
			}
			server.mu.Lock()
			defer server.mu.Unlock()
			if len(server.jobs) != 2 {
				t.Fatalf("expected build and actual run verification specs, got %d", len(server.jobs))
			}
			for _, job := range server.jobs {
				spec := job.Spec.Template.Spec
				if spec.NodeName != "build-node" {
					t.Fatal("verification left the target architecture node")
				}
				if len(spec.Containers) != 1 {
					t.Fatal("unexpected verification sidecar")
				}
				if spec.AutomountServiceAccountToken == nil || *spec.AutomountServiceAccountToken {
					t.Error("sample receives an unnecessary Kubernetes service account token")
				}
				for _, volume := range spec.Volumes {
					if volume.Name == "customer-source" || volume.Name == "customer-secret" {
						t.Fatal("business resources leaked into sample verification")
					}
					if volume.Secret != nil && volume.Secret.SecretName != "hub-registry-auth" {
						t.Fatal("sample receives a business secret")
					}
					if volume.HostPath != nil && volume.HostPath.Path != "/opt/rainbond/grdata/cnb/releases/"+snapshot.ID+"/amd64" {
						t.Fatalf("whole shared business data mounted: %s", volume.HostPath.Path)
					}
				}
				if strings.HasSuffix(job.Name, "-run") {
					continue
				}
				creator := spec.Containers[0]
				role := "builder"
				if language == "php" {
					role = "php_builder"
				}
				if creator.Image != snapshot.Images[role] || len(creator.Command) != 1 || creator.Command[0] != "/lifecycle/creator" {
					t.Fatal("verification did not select the target lifecycle image")
				}
				readOnlyDeps := false
				for _, mount := range creator.VolumeMounts {
					if mount.Name == "grdata" {
						readOnlyDeps = mount.ReadOnly
					}
				}
				if !readOnlyDeps {
					t.Fatal("sample can mutate imported dependencies")
				}
				if len(spec.InitContainers) != 1 || strings.Contains(strings.Join(spec.InitContainers[0].Command, " "), "curl") {
					t.Fatal("sample source preparation depends on external downloads")
				}
			}
		})
	}
}

// capability_id: rainbond.offline.native-verification-protocol
func TestVerifierRejectsFailedMissingAndUnprovenRunResults(t *testing.T) {
	for _, test := range []struct {
		name  string
		setup func(*verifierAPIServer)
	}{
		{"build failed", func(s *verifierAPIServer) { s.failBuild = true }},
		{"run failed", func(s *verifierAPIServer) { s.failRun = true }},
		{"wrong output", func(s *verifierAPIServer) { s.log = "program failed before returning a result\n" }},
		{"missing run pod", func(s *verifierAPIServer) { s.runPods = 0 }},
		{"ambiguous run pods", func(s *verifierAPIServer) { s.runPods = 2 }},
		{"logs unavailable", func(s *verifierAPIServer) { s.logFailure = true }},
		{"no successful job observation", func(s *verifierAPIServer) { s.neverComplete = true }},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, server, node := newVerifierClient(t)
			test.setup(server)
			ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
			defer cancel()
			if err := s.verifyLanguage(ctx, &Operation{ID: newID(), Attempt: 1}, verifierSnapshot(), node, "nodejs"); err == nil {
				t.Fatal("unverified sample result accepted")
			}
		})
	}
}

// capability_id: rainbond.offline.native-verification-protocol
func TestVerifierEnvironmentRecordsOnlySuccessfulProtocolObservations(t *testing.T) {
	s, server, _ := newVerifierClient(t)
	ctx := context.Background()
	snapshot := verifierSnapshot()
	op := &Operation{ID: newID(), Attempt: 1, Status: "running"}
	if err := s.create(ctx, "operation", op.ID, storedOperation{Operation: *op}); err != nil {
		t.Fatal(err)
	}
	if err := s.verifyEnvironment(ctx, op, snapshot); err != nil {
		t.Fatal(err)
	}
	server.mu.Lock()
	defer server.mu.Unlock()
	if len(server.jobs) != 12 {
		t.Fatalf("expected separate build/run verification requests for six supported languages, got %d", len(server.jobs))
	}
	var record storedOperation
	if err := json.Unmarshal([]byte(server.configMaps[recordName("operation", op.ID)].Data["record"]), &record); err != nil {
		t.Fatal(err)
	}
	if record.Phase != "sample_builds_verified" || len(record.Steps) != 1 {
		t.Fatal("verified protocol observations did not produce durable progress")
	}
}

// capability_id: rainbond.offline.native-verification-protocol
func TestVerifierRefusesMissingCredentialsOrUnsupportedDependencyMount(t *testing.T) {
	for _, test := range []struct {
		name  string
		alter func(*verifierAPIServer, *chaosNode, *cnbruntime.Snapshot)
	}{
		{"declared registry credential unavailable", func(s *verifierAPIServer, _ *chaosNode, _ *cnbruntime.Snapshot) { s.credentialUnavailable = true }},
		{"business root instead of build data", func(_ *verifierAPIServer, node *chaosNode, _ *cnbruntime.Snapshot) {
			node.Pod.Spec.Containers[0].VolumeMounts = nil
		}},
		{"unretained dependency URL", func(_ *verifierAPIServer, _ *chaosNode, s *cnbruntime.Snapshot) {
			s.DependencyMirrors["amd64"] = "https://public.invalid/remote-dependencies"
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, server, node := newVerifierClient(t)
			snapshot := verifierSnapshot()
			test.alter(server, &node, snapshot)
			if err := s.verifyLanguage(context.Background(), &Operation{ID: newID(), Attempt: 1}, snapshot, node, "nodejs"); err == nil {
				t.Fatal("unprepared verification environment accepted")
			}
			if len(server.jobs) != 0 {
				t.Fatal("invalid verifier prerequisites created a workload")
			}
		})
	}
}

// capability_id: rainbond.offline.native-verification-protocol
func TestSampleSourcesAvoidBusinessDependenciesAndExposeRunnableEntrypoints(t *testing.T) {
	snapshot := verifierSnapshot()
	for _, language := range []string{"nodejs", "java", "python", "golang", "dotnet", "php"} {
		files, binaries, err := sampleSource(language, snapshot)
		if err != nil {
			t.Fatal(err)
		}
		for name := range files {
			if filepath.Base(name) != name {
				t.Fatal("sample references external source paths")
			}
		}
		switch language {
		case "nodejs":
			var pkg map[string]interface{}
			if json.Unmarshal([]byte(files["package.json"]), &pkg) != nil || pkg["dependencies"] != nil || pkg["devDependencies"] != nil || !strings.Contains(files["Procfile"], "smoke.js") {
				t.Fatal("Node sample requires application packages or has no runnable entrypoint")
			}
		case "python":
			if files["requirements.txt"] != "" || !strings.Contains(files["Procfile"], "smoke.py") {
				t.Fatal("Python sample requires app dependencies or lacks entrypoint")
			}
		case "golang":
			if _, err := parser.ParseFile(token.NewFileSet(), "main.go", files["main.go"], parser.AllErrors); err != nil || strings.Contains(files["go.mod"], "require") {
				t.Fatal("Go sample is invalid or needs external modules")
			}
		case "dotnet":
			var project struct {
				PropertyGroup struct {
					TargetFramework string `xml:"TargetFramework"`
				} `xml:"PropertyGroup"`
				Items []struct{} `xml:"ItemGroup"`
			}
			if xml.Unmarshal([]byte(files["smoke.csproj"]), &project) != nil || project.PropertyGroup.TargetFramework != "net8.0" || len(project.Items) > 0 {
				t.Fatal(".NET sample does not match the target framework or introduces packages")
			}
		case "php":
			var composer map[string]interface{}
			if json.Unmarshal([]byte(files["composer.json"]), &composer) != nil || !strings.Contains(files["Procfile"], "smoke.php") {
				t.Fatal("PHP sample has invalid metadata or no entrypoint")
			}
		case "java":
			jar, err := zip.NewReader(bytes.NewReader(binaries["smoke.jar"]), int64(len(binaries["smoke.jar"])))
			if err != nil {
				t.Fatal(err)
			}
			foundClass, foundMain := false, false
			for _, file := range jar.File {
				r, err := file.Open()
				if err != nil {
					t.Fatal(err)
				}
				data, err := io.ReadAll(r)
				r.Close()
				if err != nil {
					t.Fatal(err)
				}
				if file.Name == "Main.class" {
					foundClass = len(data) > 8 && binary.BigEndian.Uint32(data[:4]) == 0xcafebabe && binary.BigEndian.Uint16(data[6:8]) <= 52
				}
				if file.Name == "META-INF/MANIFEST.MF" {
					foundMain = strings.Contains(string(data), "Main-Class: Main")
				}
			}
			if !foundClass || !foundMain {
				t.Fatal("Java sample is not a runnable Java 8 compatible JAR")
			}
		}
	}
	if _, _, err := sampleSource("unknown-language", snapshot); err == nil {
		t.Fatal("unsupported sample language was accepted")
	}
}
