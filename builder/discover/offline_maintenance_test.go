package discover

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"github.com/goodrain/rainbond/mq/client"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/spf13/pflag"
	"google.golang.org/grpc"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
)

type observedQueue struct {
	client.MQClient
	calls atomic.Int32
}

type offlineConsumerTransport func(*http.Request) (*http.Response, error)

func (f offlineConsumerTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

// capability_id: rainbond.offline.consumer-drain
func TestOfflineConsumerPauseUsesParsedNamespaceAndLeavesOtherInstallationUntouched(t *testing.T) {
	for _, paused := range []bool{true, false} {
		t.Run(map[bool]string{true: "configured namespace paused", false: "other namespace paused"}[paused], func(t *testing.T) {
			t.Setenv("RBD_NAMESPACE", "rbd-system")
			t.Setenv("POD_NAME", "chaos")
			previous := configs.Default().PublicConfig
			public := &configs.PublicConfig{}
			flags := pflag.NewFlagSet("offline-consumer", pflag.ContinueOnError)
			configs.AddPublicFlags(flags, public)
			if err := flags.Parse([]string{"--rbd-namespace=custom-system"}); err != nil {
				t.Fatal(err)
			}
			configs.Default().PublicConfig = public
			t.Cleanup(func() { configs.Default().PublicConfig = previous })
			ctx := context.Background()
			kube := fake.NewSimpleClientset(
				&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "custom-system", UID: "custom-uid"}},
				&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chaos", Namespace: "rbd-system", UID: "other-uid"}},
				&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: "custom-system"}, Data: map[string]string{"paused": map[bool]string{true: "true", false: "false"}[paused], "operation_id": "custom-operation"}},
				&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "rbd-offline-maintenance", Namespace: "rbd-system"}, Data: map[string]string{"paused": map[bool]string{true: "false", false: "true"}[paused], "operation_id": "other-operation"}},
			)
			var requested []string
			client, err := kubernetes.NewForConfig(&rest.Config{Host: "https://namespace.invalid", Transport: offlineConsumerTransport(func(r *http.Request) (*http.Response, error) {
				parts := strings.Split(r.URL.Path, "/")
				namespace := parts[4]
				requested = append(requested, namespace)
				var value interface{}
				var err error
				switch {
				case r.Method == http.MethodGet && parts[5] == "pods":
					value, err = kube.CoreV1().Pods(namespace).Get(ctx, parts[6], metav1.GetOptions{})
				case r.Method == http.MethodGet && parts[5] == "configmaps":
					value, err = kube.CoreV1().ConfigMaps(namespace).Get(ctx, parts[6], metav1.GetOptions{})
				case r.Method == http.MethodPost && parts[5] == "configmaps":
					var cm corev1.ConfigMap
					if err := json.NewDecoder(r.Body).Decode(&cm); err != nil {
						return nil, err
					}
					value, err = kube.CoreV1().ConfigMaps(namespace).Create(ctx, &cm, metav1.CreateOptions{})
				default:
					return nil, fmt.Errorf("unexpected consumer request %s %s", r.Method, r.URL.Path)
				}
				status := http.StatusOK
				if apierrors.IsNotFound(err) {
					status = http.StatusNotFound
					value = &metav1.Status{Status: metav1.StatusFailure, Reason: metav1.StatusReasonNotFound, Code: http.StatusNotFound}
				} else if err != nil {
					return nil, err
				}
				body, err := json.Marshal(value)
				if err != nil {
					return nil, err
				}
				return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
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
			actual, err := reportOfflineConsumer(ctx)
			if err != nil || actual != paused {
				t.Fatalf("consumer followed another installation's maintenance state: paused=%v actual=%v err=%v", paused, actual, err)
			}
			for _, namespace := range requested {
				if namespace != "custom-system" {
					t.Fatalf("consumer accessed another installation: %v", requested)
				}
			}
			current, err := kube.CoreV1().ConfigMaps("custom-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-consumer=true"})
			if err != nil || len(current.Items) != 1 || current.Items[0].Data["pod_uid"] != "custom-uid" || current.Items[0].Data["operation_id"] != "custom-operation" {
				t.Fatalf("consumer acknowledgment is not bound to the configured installation: %#v %v", current, err)
			}
			other, err := kube.CoreV1().ConfigMaps("rbd-system").List(ctx, metav1.ListOptions{LabelSelector: "rainbond.io/build-consumer=true"})
			if err != nil || len(other.Items) != 0 {
				t.Fatalf("consumer wrote an acknowledgment into another installation: %#v %v", other, err)
			}
		})
	}
}

func (q *observedQueue) Dequeue(context.Context, *pb.DequeueRequest, ...grpc.CallOption) (*pb.TaskMessage, error) {
	q.calls.Add(1)
	return nil, fmt.Errorf("unexpected dequeue")
}

// capability_id: rainbond.offline.consumer-drain
func TestDiscoverDoesNotDequeueDuringMaintenanceOrUnknownState(t *testing.T) {
	for _, test := range []struct {
		name   string
		paused bool
		err    error
	}{{"maintenance", true, nil}, {"unavailable state", false, fmt.Errorf("Kubernetes unavailable")}} {
		t.Run(test.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			queue := &observedQueue{}
			observed := make(chan struct{}, 1)
			original := offlineConsumerPauseReporter
			offlineConsumerPauseReporter = func(context.Context) (bool, error) {
				select {
				case observed <- struct{}{}:
				default:
				}
				return test.paused, test.err
			}
			defer func() { offlineConsumerPauseReporter = original }()
			manager := &TaskManager{discoverCtx: ctx, ctx: ctx, client: queue}
			done := make(chan struct{})
			go func() { defer close(done); manager.Do(make(chan error, 1)) }()
			select {
			case <-observed:
			case <-time.After(time.Second):
				t.Fatal("consumer did not verify maintenance state")
			}
			cancel()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("paused consumer did not stop")
			}
			if queue.calls.Load() != 0 {
				t.Fatal("paused consumer removed a durable queue message")
			}
		})
	}
}
