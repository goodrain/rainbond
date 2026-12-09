package handler

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/spf13/pflag"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
)

// capability_id: rainbond.offline.build-maintenance-admission
func TestOfflineMaintenanceRejectsOnlyNewBuildAdmission(t *testing.T) {
	ctx := context.Background()
	client := fake.NewSimpleClientset()
	if err := checkOfflineBuildAdmissionWithClient(ctx, client, "rbd-system"); err != nil {
		t.Fatal(err)
	}
	_, err := client.CoreV1().ConfigMaps("rbd-system").Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance"}, Data: map[string]string{"paused": "true", "operation_id": "upgrade-1"}}, metav1.CreateOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err = checkOfflineBuildAdmissionWithClient(ctx, client, "rbd-system"); err == nil {
		t.Fatal("new build was admitted during platform maintenance")
	}
}

type offlineAdmissionTransport func(*http.Request) (*http.Response, error)

func (f offlineAdmissionTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

// capability_id: rainbond.offline.build-maintenance-admission
func TestOfflineBuildAdmissionUsesParsedNamespaceDespiteConflictingEnvironment(t *testing.T) {
	for _, paused := range []bool{true, false} {
		t.Run(map[bool]string{true: "configured namespace paused", false: "other namespace paused"}[paused], func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", "rbd-system")
			previous := configs.Default().PublicConfig
			public := &configs.PublicConfig{}
			flags := pflag.NewFlagSet("offline-admission", pflag.ContinueOnError)
			configs.AddPublicFlags(flags, public)
			if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
				t.Fatal(err)
			}
			configs.Default().PublicConfig = public
			t.Cleanup(func() { configs.Default().PublicConfig = previous })
			var requested []string
			client, err := kubernetes.NewForConfig(&rest.Config{Host: "https://namespace.invalid", Transport: offlineAdmissionTransport(func(r *http.Request) (*http.Response, error) {
				namespace := strings.Split(r.URL.Path, "/")[4]
				requested = append(requested, namespace)
				active := paused
				if namespace != "custom-system" {
					active = !paused
				}
				value := &corev1.ConfigMap{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"}, ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: namespace}, Data: map[string]string{"paused": map[bool]string{true: "true", false: "false"}[active]}}
				body, err := json.Marshal(value)
				if err != nil {
					return nil, err
				}
				return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
			})})
			if err != nil {
				t.Fatal(err)
			}
			component := k8s.Default()
			if component == nil {
				component = k8s.New()
			}
			previousClient := component.Clientset
			component.Clientset = client
			t.Cleanup(func() { component.Clientset = previousClient })
			if err := checkOfflineBuildAdmission(context.Background()); (err != nil) != paused {
				t.Fatalf("admission followed another installation's maintenance state: paused=%v err=%v", paused, err)
			}
			if len(requested) != 1 || requested[0] != "custom-system" {
				t.Fatalf("admission read another installation's ConfigMap: %v", requested)
			}
		})
	}
}
