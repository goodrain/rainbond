package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/worker/server/pb"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/dynamic"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/yaml"
)

// capability_id: rainbond.resource-center.match-selector
func TestLabelsMatchSelector(t *testing.T) {
	assert.True(t, labelsMatchSelector(
		map[string]string{"app": "demo"},
		map[string]string{"app": "demo", "version": "v1"},
	))
	assert.False(t, labelsMatchSelector(
		map[string]string{"app": "demo", "component": "web"},
		map[string]string{"app": "demo"},
	))
	assert.False(t, labelsMatchSelector(
		map[string]string{"app": "demo"},
		map[string]string{"app": "other"},
	))
	assert.False(t, labelsMatchSelector(
		nil,
		map[string]string{"app": "demo"},
	))
}

// capability_id: rainbond.resource-center.collect-ingress-services
func TestCollectIngressServiceNames(t *testing.T) {
	ingress := networkingv1.Ingress{
		Spec: networkingv1.IngressSpec{
			DefaultBackend: &networkingv1.IngressBackend{
				Service: &networkingv1.IngressServiceBackend{Name: "default-svc"},
			},
			Rules: []networkingv1.IngressRule{
				{
					IngressRuleValue: networkingv1.IngressRuleValue{
						HTTP: &networkingv1.HTTPIngressRuleValue{
							Paths: []networkingv1.HTTPIngressPath{
								{
									Backend: networkingv1.IngressBackend{
										Service: &networkingv1.IngressServiceBackend{Name: "api-svc"},
									},
								},
								{
									Backend: networkingv1.IngressBackend{
										Service: &networkingv1.IngressServiceBackend{Name: "web-svc"},
									},
								},
							},
						},
					},
				},
			},
		},
	}

	assert.ElementsMatch(t, []string{"default-svc", "api-svc", "web-svc"}, collectIngressServiceNames(ingress))
}

// capability_id: rainbond.resource-center.event-summary
func TestToResourceEventInfo(t *testing.T) {
	lastTime := metav1.NewTime(time.Date(2026, 3, 18, 10, 0, 0, 0, time.UTC))
	event := corev1.Event{
		Type:           "Warning",
		Reason:         "FailedScheduling",
		Message:        "0/3 nodes are available",
		Count:          2,
		LastTimestamp:  lastTime,
		FirstTimestamp: lastTime,
	}

	info := toResourceEventInfo(event)
	assert.Equal(t, "Warning", info.Type)
	assert.Equal(t, "FailedScheduling", info.Reason)
	assert.Equal(t, "0/3 nodes are available", info.Message)
	assert.Equal(t, int32(2), info.Count)
	assert.Equal(t, "2026-03-18T10:00:00Z", info.LastTimestamp)
}

// capability_id: rainbond.resource-center.rfc3339-timestamps
func TestFormatResourceTimestamp(t *testing.T) {
	timestamp := metav1.NewTime(time.Date(2026, 10, 9, 10, 45, 55, 0, time.UTC))

	assert.Equal(t, "2026-10-09T10:45:55Z", formatResourceTimestamp(timestamp.Time))
	assert.Empty(t, formatResourceTimestamp(time.Time{}))

	resource := unstructured.Unstructured{}
	resource.SetName("demo")
	resource.SetKind("ConfigMap")
	resource.SetAPIVersion("v1")
	resource.SetCreationTimestamp(timestamp)

	assert.Equal(t, "2026-10-09T10:45:55Z", toNsResourceInfo(resource).CreatedAt)
}

type resourceCenterTestPodHandler struct{}

func (resourceCenterTestPodHandler) PodDetail(namespace, podName string) (*pb.PodDetail, error) {
	return &pb.PodDetail{Name: podName}, nil
}

// capability_id: rainbond.resource-center.pod-yaml-roundtrip
func TestGetPodDetailYAMLCanBeSaved(t *testing.T) {
	component := k8s.Default()
	if component == nil {
		component = k8s.New()
	}
	previousClient := component.Clientset
	previousPodHandler := defPodHandler
	previousManager := db.GetManager()
	previousDynamicClient := nsResourceDynamicClient
	t.Cleanup(func() {
		component.Clientset = previousClient
		defPodHandler = previousPodHandler
		db.SetTestManager(previousManager)
		nsResourceDynamicClient = previousDynamicClient
	})
	defPodHandler = resourceCenterTestPodHandler{}

	for _, ownerKind := range []string{"", "ReplicaSet", "DaemonSet"} {
		name := ownerKind
		if name == "" {
			name = "standalone"
		}
		t.Run(name, func(t *testing.T) {
			pod := &corev1.Pod{
				TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Pod"},
				ObjectMeta: metav1.ObjectMeta{
					Name: "demo-pod", Namespace: "team-namespace", ResourceVersion: "42",
					Annotations: map[string]string{"example.com/existing": "keep"},
				},
				Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "app", Image: "example/app:v1"}}},
				Status: corev1.PodStatus{
					Phase:             corev1.PodRunning,
					ContainerStatuses: []corev1.ContainerStatus{{Name: "app", Ready: true, RestartCount: 2}},
				},
			}
			if ownerKind != "" {
				pod.OwnerReferences = []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: ownerKind, Name: "controller"}}
			}
			podJSON, err := json.Marshal(pod)
			require.NoError(t, err)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/api/v1/namespaces/team-namespace/pods/demo-pod":
					_, _ = w.Write(podJSON)
				case "/api/v1/namespaces/team-namespace/services":
					_, _ = w.Write([]byte(`{"apiVersion":"v1","kind":"ServiceList","items":[]}`))
				default:
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			component.Clientset, err = kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			require.NoError(t, err)
			db.SetTestManager(testManager{
				Manager: workloadTestManager{database: namespaceAdmissionDB(t)},
				tenantDao: &testTenantDao{tenant: &dbmodel.Tenants{
					Name: "demo-team", UUID: "tenant-uuid", Namespace: pod.Namespace,
				}},
			})
			scheme := runtime.NewScheme()
			require.NoError(t, corev1.AddToScheme(scheme))
			client := dynamicfake.NewSimpleDynamicClient(scheme, pod.DeepCopy())
			nsResourceDynamicClient = func() dynamic.Interface { return client }

			detail, err := GetResourceCenterHandler().GetPodDetail("demo-team", pod.Name)
			require.NoError(t, err)
			responseJSON, err := json.Marshal(detail)
			require.NoError(t, err)
			var response struct {
				Pod map[string]interface{} `json:"pod"`
			}
			require.NoError(t, json.Unmarshal(responseJSON, &response))
			require.Equal(t, "v1", response.Pod["apiVersion"])
			require.Equal(t, "Pod", response.Pod["kind"])
			assert.Equal(t, pod.Spec, detail.Pod.Spec)
			assert.Equal(t, pod.Status, detail.Pod.Status)
			assert.Equal(t, pod.OwnerReferences, detail.Pod.OwnerReferences)

			// Match the UI flow: edit the returned object and serialize it as YAML.
			metadata := response.Pod["metadata"].(map[string]interface{})
			metadata["annotations"].(map[string]interface{})["example.com/edited"] = "true"
			yamlBody, err := yaml.Marshal(response.Pod)
			require.NoError(t, err)
			updated, err := GetNsResourceHandler().UpdateNsResource("demo-team", "", "v1", "pods", pod.Name, yamlBody)
			require.NoError(t, err)
			assert.Equal(t, "Pod", updated.GetKind())
			assert.Equal(t, "v1", updated.GetAPIVersion())
			assert.Equal(t, pod.Name, updated.GetName())
			assert.Equal(t, pod.Namespace, updated.GetNamespace())
			assert.Equal(t, pod.ResourceVersion, updated.GetResourceVersion())
			assert.Equal(t, map[string]string{"example.com/existing": "keep", "example.com/edited": "true"}, updated.GetAnnotations())
			assert.Equal(t, pod.OwnerReferences, updated.GetOwnerReferences())
			stored, err := client.Resource(corev1.SchemeGroupVersion.WithResource("pods")).Namespace(pod.Namespace).
				Get(context.Background(), pod.Name, metav1.GetOptions{})
			require.NoError(t, err)
			assert.Equal(t, "true", stored.GetAnnotations()["example.com/edited"])
		})
	}
}
