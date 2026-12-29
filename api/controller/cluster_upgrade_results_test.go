package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/spf13/pflag"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type upgradeFailureClient struct {
	client.Client
	getFailure, patchFailure string
	patches                  int
	gets                     int
}

func (c *upgradeFailureClient) Get(ctx context.Context, key types.NamespacedName, obj client.Object, opts ...client.GetOption) error {
	c.gets++
	if key.Name == c.getFailure {
		return fmt.Errorf("get denied")
	}
	return c.Client.Get(ctx, key, obj, opts...)
}
func (c *upgradeFailureClient) Patch(ctx context.Context, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
	c.patches++
	if obj.GetName() == c.patchFailure {
		return fmt.Errorf("patch denied")
	}
	return c.Client.Patch(ctx, obj, patch, opts...)
}
func upgradeHTTPClient(t *testing.T) *upgradeFailureClient {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := operator.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	objects := []client.Object{}
	for _, name := range []string{"rbd-api", "rbd-worker"} {
		objects = append(objects, &operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "rbd-system", Annotations: map[string]string{"preserve": "yes"}}, Spec: operator.RbdComponentSpec{Image: "example.com/rbd/old:v1"}})
	}
	return &upgradeFailureClient{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()}
}

// capability_id: rainbond.upgrade.http-component-results
func TestUpgradeHTTPComponentResults(t *testing.T) {
	for _, failure := range []string{"", "get", "patch"} {
		t.Run(failure, func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", "rbd-system")
			cli := upgradeHTTPClient(t)
			if failure == "get" {
				cli.getFailure = "rbd-worker"
			}
			if failure == "patch" {
				cli.patchFailure = "rbd-worker"
			}
			controller := &ClusterController{upgradeClient: cli, upgradePreflight: allowUpgradeTestPreflight}
			w := httptest.NewRecorder()
			controller.Upgrade(w, httptest.NewRequest(http.MethodPost, "/v2/cluster/rbd-upgrade", strings.NewReader(`{"rbd-worker":"example.com/rbd/worker:v2","rbd-api":"example.com/rbd/api:v2"}`)))
			var body struct {
				List []string `json:"list"`
				Bean struct {
					Success    bool `json:"success"`
					Components []struct {
						Name, Status, Message string
						TargetImage           string `json:"target_image"`
						PreviousImage         string `json:"previous_image"`
					} `json:"components"`
				} `json:"bean"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			wantCode := http.StatusOK
			if failure != "" {
				wantCode = http.StatusBadGateway
			}
			if w.Code != wantCode || body.Bean.Success != (failure == "") || len(body.Bean.Components) != 2 {
				t.Fatalf("unexpected upgrade result: HTTP %d %s", w.Code, w.Body.String())
			}
			if body.Bean.Components[0].Name != "rbd-api" || body.Bean.Components[0].Status != "Accepted" || body.Bean.Components[0].TargetImage != "example.com/rbd/api:v2" || body.Bean.Components[0].PreviousImage != "example.com/rbd/old:v1" {
				t.Fatalf("missing accepted target or previous_image: %s", w.Body.String())
			}
			if failure != "" && (len(body.List) != 1 || body.Bean.Components[1].Status != "Failed" || body.Bean.Components[1].Message == "") {
				t.Fatalf("partial failure hidden: %s", w.Body.String())
			}
			var updated operator.RbdComponent
			if err := cli.Client.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-api"}, &updated); err != nil {
				t.Fatal(err)
			}
			if updated.Spec.Image != "example.com/rbd/api:v2" || updated.Annotations["preserve"] != "yes" {
				t.Fatal("valid component was not safely patched")
			}
		})
	}
}

// capability_id: rainbond.upgrade.http-invalid-targets
func TestUpgradeHTTPRejectsInvalidTargetsBeforeMutation(t *testing.T) {
	for _, body := range []string{`{}`, `null`, `[]`, `{"rbd-api":""}`, `{"../bad":"example.com/rbd/api:v2"}`, `{"rbd-api":"https://example.com/api:v2"}`, `{"rbd-api":"example.com/api:v2"} {}`, `{"rbd-api":"example.com/api:v2","rbd-worker":1}`} {
		t.Run(body, func(t *testing.T) {
			cli := upgradeHTTPClient(t)
			w := httptest.NewRecorder()
			(&ClusterController{upgradeClient: cli, upgradePreflight: allowUpgradeTestPreflight}).Upgrade(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(body)))
			if w.Code != http.StatusBadRequest || cli.patches != 0 {
				t.Fatalf("invalid input mutated resources: HTTP %d patches %d", w.Code, cli.patches)
			}
		})
	}
}

type upgradeStatusHTTPHandler struct {
	handler.ClusterHandler
	targets map[string]string
	calls   int
}

func (h *upgradeStatusHTTPHandler) ListUpgradeStatus(targets ...map[string]string) ([]model.ComponentStatus, error) {
	h.calls++
	if len(targets) > 0 {
		h.targets = targets[0]
	}
	return []model.ComponentStatus{{Name: "rbd-api", Status: "Upgrading", TargetImage: h.targets["rbd-api"]}}, nil
}

// capability_id: rainbond.upgrade.http-status-targets
func TestUpgradeHTTPStatusTargets(t *testing.T) {
	for _, query := range []string{"", "?targets=" + url.QueryEscape(`{"rbd-api":"example.com/api:v2"}`), "?targets={}", "?targets=null", "?targets=not-json", "?targets=%7B%7D&targets=%7B%7D"} {
		t.Run(query, func(t *testing.T) {
			h := &upgradeStatusHTTPHandler{}
			w := httptest.NewRecorder()
			(&ClusterController{upgradeStatusHandler: h}).ListUpgradeStatus(w, httptest.NewRequest(http.MethodGet, "/status"+query, nil))
			valid := query == "" || strings.Contains(query, "example.com")
			if !valid {
				if w.Code != http.StatusBadRequest || h.calls != 0 {
					t.Fatalf("invalid status targets accepted: %d", w.Code)
				}
				return
			}
			if w.Code != http.StatusOK || h.calls != 1 {
				t.Fatalf("valid status query failed: %d", w.Code)
			}
			if query != "" && h.targets["rbd-api"] != "example.com/api:v2" {
				t.Fatal("original upgrade target was lost")
			}
		})
	}
}

// capability_id: rainbond.upgrade.http-preflight-blocks-images
func TestUpgradeHTTPPreflightBlocksAllImages(t *testing.T) {
	t.Run("default real registry gate", func(t *testing.T) {
		cli := upgradeHTTPClient(t)
		cli.getFailure = "rbd-hub"
		w := httptest.NewRecorder()
		(&ClusterController{upgradeClient: cli}).Upgrade(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"rbd-api":"example.com/api:v2"}`)))
		if w.Code != http.StatusConflict || cli.patches != 0 || !strings.Contains(w.Body.String(), "COORDINATION_INSPECTION_FAILED") || strings.Contains(w.Body.String(), "get denied") {
			t.Fatalf("default registry gate was not safely enforced: %d %s", w.Code, w.Body.String())
		}
	})

	cli := upgradeHTTPClient(t)
	preflightCalls := 0
	w := httptest.NewRecorder()
	c := &ClusterController{upgradeClient: cli, upgradePreflight: func(ctx context.Context, received client.Client, namespace string) error {
		preflightCalls++
		if cli.gets != 0 {
			t.Fatal("component read before preflight")
		}
		if received != cli {
			t.Fatal("preflight used a different cluster client")
		}
		return fmt.Errorf("private diagnostic sentinel")
	}}
	c.Upgrade(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"rbd-api":"example.com/api:v2","rbd-worker":"example.com/worker:v2"}`)))
	if w.Code != http.StatusConflict || preflightCalls != 1 || cli.patches != 0 {
		t.Fatalf("preflight failed to block images: HTTP%d preflights%d patches%d", w.Code, preflightCalls, cli.patches)
	}
	if strings.Contains(w.Body.String(), "private diagnostic sentinel") {
		t.Fatal("unexpected diagnostic exposed")
	}
	var response struct {
		Bean model.UpgradeResult `json:"bean"`
		List []string            `json:"list"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &response); err != nil {
		t.Fatal(err)
	}
	if response.Bean.Success || len(response.Bean.Components) != 2 || len(response.List) != 2 {
		t.Fatalf("preflight failure lost targets: %s", w.Body.String())
	}
	for _, component := range response.Bean.Components {
		if component.Status != "Failed" || component.Message == "" {
			t.Fatal("preflight target marked accepted")
		}
	}
}

func allowUpgradeTestPreflight(context.Context, client.Client, string) error { return nil }

// capability_id: rainbond.upgrade.configured-namespace-isolation
func TestUpgradeUsesConfiguredNamespaceForPreflightAndImages(t *testing.T) {
	for _, envNamespace := range []string{"", "rbd-system"} {
		t.Run("env="+envNamespace, func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", envNamespace)
			configuration := configs.Default()
			previous := *configuration.PublicConfig
			t.Cleanup(func() { *configuration.PublicConfig = previous })
			flags := pflag.NewFlagSet("upgrade", pflag.ContinueOnError)
			configs.AddPublicFlags(flags, configuration.PublicConfig)
			if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
				t.Fatal(err)
			}
			cli := upgradeHTTPClient(t)
			target := &operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: "rbd-api", Namespace: "custom-system"}, Spec: operator.RbdComponentSpec{Image: "example.com/old:v1"}}
			if err := cli.Client.Create(context.Background(), target); err != nil {
				t.Fatal(err)
			}
			inspected := ""
			controller := &ClusterController{upgradeClient: cli, upgradePreflight: func(_ context.Context, received client.Client, namespace string) error {
				inspected = namespace
				if cli.gets != 0 || received != cli {
					t.Fatal("wrong client or component read before preflight")
				}
				return nil
			}}
			w := httptest.NewRecorder()
			controller.Upgrade(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"rbd-api":"example.com/new:v2"}`)))
			if w.Code != http.StatusOK || inspected != "custom-system" {
				t.Fatalf("upgrade inspected wrong installation: HTTP%d namespace %q", w.Code, inspected)
			}
			for namespace, image := range map[string]string{"custom-system": "example.com/new:v2", "rbd-system": "example.com/rbd/old:v1"} {
				var actual operator.RbdComponent
				if err := cli.Client.Get(context.Background(), types.NamespacedName{Namespace: namespace, Name: "rbd-api"}, &actual); err != nil {
					t.Fatal(err)
				}
				if actual.Spec.Image != image {
					t.Fatalf("wrong installation image changed: namespace %s image %s", namespace, actual.Spec.Image)
				}
			}
		})
	}
}

// capability_id: rainbond.upgrade.mq-replacement-requires-maintenance
func TestUpgradeBlocksActualMQReplacementBeforeAnyImagePatch(t *testing.T) {
	for _, test := range []struct {
		name, target string
		getDenied    bool
		wantCode     int
	}{
		{name: "different MQ image", target: "example.com/mq:v2", wantCode: http.StatusConflict},
		{name: "unknown current MQ image", target: "example.com/mq:v2", getDenied: true, wantCode: http.StatusBadGateway},
		{name: "same MQ image", target: "example.com/mq:v1", wantCode: http.StatusOK},
		{name: "same normalized MQ reference", target: "docker.io/library/busybox:latest", wantCode: http.StatusOK},
	} {
		t.Run(test.name, func(t *testing.T) {
			cli := upgradeHTTPClient(t)
			originalImage := "example.com/mq:v1"
			if test.name == "same normalized MQ reference" {
				originalImage = "busybox"
			}
			if err := cli.Client.Create(context.Background(), &operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: "rbd-mq", Namespace: "rbd-system"}, Spec: operator.RbdComponentSpec{Image: originalImage}}); err != nil {
				t.Fatal(err)
			}
			if test.getDenied {
				cli.getFailure = "rbd-mq"
			}
			body, _ := json.Marshal(map[string]string{"rbd-api": "example.com/api:v2", "rbd-mq": test.target})
			w := httptest.NewRecorder()
			(&ClusterController{upgradeClient: cli, upgradePreflight: allowUpgradeTestPreflight}).Upgrade(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(string(body))))
			if w.Code != test.wantCode {
				t.Fatalf("unsafe MQ outcome: HTTP%d %s", w.Code, w.Body.String())
			}
			wantPatches := 0
			if test.wantCode == http.StatusOK {
				wantPatches = 1
			}
			if cli.patches != wantPatches {
				t.Fatalf("MQ or earlier image was patched before safe decision: %d", cli.patches)
			}
			var actual operator.RbdComponent
			if err := cli.Client.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-mq"}, &actual); err != nil {
				t.Fatal(err)
			}
			if actual.Spec.Image != originalImage {
				t.Fatal("MQ image reference changed despite volatile queued messages")
			}
			if test.wantCode == http.StatusConflict && !strings.Contains(w.Body.String(), "MQ_REPLACEMENT_REQUIRES_MAINTENANCE") {
				t.Fatal("missing actionable MQ maintenance refusal")
			}
			if test.wantCode != http.StatusOK {
				var api operator.RbdComponent
				if err := cli.Client.Get(context.Background(), types.NamespacedName{Namespace: "rbd-system", Name: "rbd-api"}, &api); err != nil {
					t.Fatal(err)
				}
				if api.Spec.Image != "example.com/rbd/old:v1" {
					t.Fatal("another image was changed before MQ safety decision")
				}
			}
		})
	}
}
