package exector

import (
	"strings"
	"testing"
	"time"

	"github.com/goodrain/rainbond/event"
)

type testEventManager struct{}

func (m *testEventManager) GetLogger(eventID string) event.Logger {
	return &testLogger{eventID: eventID}
}
func (m *testEventManager) Start() error               { return nil }
func (m *testEventManager) Close() error               { return nil }
func (m *testEventManager) ReleaseLogger(event.Logger) {}

type testLogger struct {
	eventID string
}

func (l *testLogger) Info(string, map[string]string)                  {}
func (l *testLogger) Error(string, map[string]string)                 {}
func (l *testLogger) Debug(string, map[string]string)                 {}
func (l *testLogger) Event() string                                   { return l.eventID }
func (l *testLogger) CreateTime() time.Time                           { return time.Now() }
func (l *testLogger) GetChan() chan []byte                            { return nil }
func (l *testLogger) SetChan(chan []byte)                             {}
func (l *testLogger) GetWriter(step, level string) event.LoggerWriter { return testLoggerWriter{} }

type testLoggerWriter struct{}

func (w testLoggerWriter) Write(p []byte) (int, error)      { return len(p), nil }
func (w testLoggerWriter) SetFormat(map[string]interface{}) {}

func TestNewSouceCodeBuildItemParsesCNBVersionPolicy(t *testing.T) {
	previousManager := event.GetManager()
	event.NewTestManager(&testEventManager{})
	defer event.NewTestManager(previousManager)

	item := NewSouceCodeBuildItem([]byte(`{
		"event_id":"evt-1",
		"tenant_id":"tenant-1",
		"service_id":"service-1",
		"tenant_name":"team-a",
		"service_alias":"demo",
		"repo_url":"https://example.com/demo.git",
		"server_type":"git",
		"branch":"main",
		"lang":"python",
		"build_type":"cnb",
		"build_strategy":"cnb",
		"envs":"{}",
		"configs":{},
		"cnb_version_policy":{
			"version":1,
			"languages":{
				"python":{
					"lang_key":"python",
					"allowed_versions":["3.11"],
					"default_version":"3.11"
				}
			}
		}
	}`))

	if item.BuildStrategy != "cnb" {
		t.Fatalf("expected build strategy cnb, got %q", item.BuildStrategy)
	}
	if item.CNBVersionPolicy == nil {
		t.Fatal("expected cnb version policy to be parsed")
	}
	if item.CNBVersionPolicy.Version != 1 {
		t.Fatalf("expected policy version 1, got %d", item.CNBVersionPolicy.Version)
	}
	policy, ok := item.CNBVersionPolicy.Languages["python"]
	if !ok {
		t.Fatal("expected python policy to be present")
	}
	if policy.LangKey != "python" {
		t.Fatalf("expected lang_key python, got %q", policy.LangKey)
	}
	if len(policy.AllowedVersions) != 1 || policy.AllowedVersions[0] != "3.11" {
		t.Fatalf("expected allowed_versions [3.11], got %#v", policy.AllowedVersions)
	}
}

// capability_id: rainbond.cnb.api-selected-execution
func TestSourceCodeBuildItemValidateCNBVersionPolicy(t *testing.T) {
	digest := "@sha256:" + strings.Repeat("a", 64)
	item := &SourceCodeBuildItem{BuildType: "cnb", BuildStrategy: "cnb", Lang: "python", Runtime: "3.15.2", CNBBuilderImage: "registry.example/team/builder:0.1.2" + digest, CNBRunImage: "registry.example/team/run:0.1.1" + digest}
	if err := item.validateCNBVersionPolicy(); err != nil {
		t.Fatalf("API-selected build rejected: %v", err)
	}
	item.CNBBuilderImage = ""
	if err := item.validateCNBVersionPolicy(); err == nil {
		t.Fatal("old payload without API images accepted")
	}
	item.BuildType = "slug"
	item.BuildStrategy = "slug"
	if err := item.validateCNBVersionPolicy(); err != nil {
		t.Fatalf("Slug admission changed: %v", err)
	}
}

// capability_id: rainbond.cnb.api-selected-execution
func TestSourceBuildParsesAPIImagesAndResolvedRuntime(t *testing.T) {
	previousManager := event.GetManager()
	event.NewTestManager(&testEventManager{})
	defer event.NewTestManager(previousManager)
	digest := "@sha256:" + strings.Repeat("a", 64)
	builderImage := "registry.example:5443/team/ubuntu-noble-builder:0.1.2" + digest
	runImage := "registry.example:5443/team/ubuntu-noble-run:0.1.1" + digest
	payload := `{"build_type":"cnb","lang":"python","runtime":"3.15.2","envs":"{}","cnb_builder_image":"` + builderImage + `","cnb_run_image":"` + runImage + `","cnb_nginx_buildpack_version":"1.4.1","cnb_snapshot_id":"ignored-old-cm","cnb_bootstrap":{"schema_version":99}}`
	item := NewSouceCodeBuildItem([]byte(payload))
	if item.Runtime != "3.15.2" || item.CNBBuilderImage != builderImage || item.CNBRunImage != runImage || item.CNBNginxBuildpackVersion != "1.4.1" {
		t.Fatalf("API selection was not parsed: %#v", item)
	}
	if err := item.validateCNBVersionPolicy(); err != nil {
		t.Fatal(err)
	}
	if item.CNBSnapshotID != "" || item.CNBBootstrap != nil {
		t.Fatal("worker still consumes legacy CM bootstrap request fields")
	}
}
