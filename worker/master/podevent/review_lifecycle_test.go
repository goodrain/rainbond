package podevent

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

// lifecycleListener models the store's locked, nonblocking pod update delivery.
type lifecycleListener struct {
	sync.Mutex
	queue        chan<- *corev1.Pod
	registered   chan struct{}
	unregistered chan struct{}
}

func newLifecycleListener() *lifecycleListener {
	return &lifecycleListener{registered: make(chan struct{}, 10), unregistered: make(chan struct{}, 10)}
}
func (l *lifecycleListener) RegistPodUpdateListener(_ string, ch chan<- *corev1.Pod) {
	l.Lock()
	defer l.Unlock()
	l.queue = ch
	l.registered <- struct{}{}
}
func (l *lifecycleListener) UnRegistPodUpdateListener(_ string) {
	l.Lock()
	defer l.Unlock()
	l.queue = nil
	l.unregistered <- struct{}{}
}
func (l *lifecycleListener) send(pod *corev1.Pod) bool {
	l.Lock()
	defer l.Unlock()
	select {
	case l.queue <- pod:
		return true
	default:
		return false
	}
}

type lifecycleDB struct {
	db.Manager
	events dao.EventDao
}

func (m lifecycleDB) ServiceEventDao() dao.EventDao { return m.events }

type lifecycleEvents struct {
	dao.EventDao
	processed chan string
}

func (e lifecycleEvents) LatestFailurePodEvent(name string) (*model.ServiceEvent, error) {
	e.processed <- name
	return nil, gorm.ErrRecordNotFound
}

// capability_id: rainbond.worker.pod-check-leader-lifecycle
func TestHandleCancelsUpdateRequestsAndReplacesListener(t *testing.T) {
	for _, resource := range []string{"pods", "events"} {
		t.Run(resource, func(t *testing.T) {
			processed := make(chan string, 110)
			previousDB := db.GetManager()
			db.SetTestManager(lifecycleDB{events: lifecycleEvents{processed: processed}})
			defer db.SetTestManager(previousDB)
			started, canceled, listed := make(chan struct{}), make(chan struct{}), make(chan struct{}, 1)
			release := make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/api/v1/pods" {
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, `{"apiVersion":"v1","kind":"PodList","items":[]}`)
					listed <- struct{}{}
					return
				}
				if r.URL.Path != "/api/v1/namespaces/default/"+resource {
					t.Errorf("unexpected request: %s", r.URL.Path)
				}
				close(started)
				select {
				case <-r.Context().Done():
					close(canceled)
				case <-release:
				}
			}))
			defer server.Close()
			defer close(release)
			client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			p := &PodEvent{clientset: client, stopCh: make(chan struct{}), healthStateCache: NewHealthStateCache()}
			defer close(p.stopCh)
			listener := newLifecycleListener()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan struct{})
			go func() { defer close(done); p.handle(ctx, nil, listener) }()
			waitForLifecycleSignal(t, listener.registered, "first listener")
			listener.Lock()
			oldQueue := listener.queue
			listener.Unlock()
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "blocked", Namespace: "default", CreationTimestamp: metav1.Now(), Labels: map[string]string{"tenant_id": "tenant", "service_id": "service"}}, Status: corev1.PodStatus{Phase: corev1.PodRunning}}
			if resource == "events" {
				// Enter the synchronous status/exception Events lookup in recordUpdateEvent.
				pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionFalse}}
				pod.Status.ContainerStatuses = []corev1.ContainerStatus{{Name: "app", State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}}}}
			}
			if !listener.send(pod) {
				t.Fatal("first listener did not accept update")
			}
			waitForLifecycleSignal(t, started, "event-triggered Kubernetes request")
			// Fill the old queue while its consumer is blocked; no stale update should
			// be replayed in the new term or displace a fresh recovery update.
			for i := 0; i < 100; i++ {
				if !listener.send(&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "stale", CreationTimestamp: metav1.Now()}}) {
					t.Fatal("queue filled early")
				}
			}
			cancel()
			waitForLifecycleSignal(t, canceled, "event-triggered HTTP cancellation")
			waitForLifecycleSignal(t, done, "old handler cleanup")
			waitForLifecycleSignal(t, listener.unregistered, "old listener removal")
			if listener.send(pod) {
				t.Fatal("old listener still subscribed")
			}
			if got := <-processed; got != "blocked" {
				t.Fatalf("processed %q, want blocked", got)
			}
			nextCtx, cancelNext := context.WithCancel(context.Background())
			defer cancelNext()
			nextTicks, nextDone := make(chan time.Time, 1), make(chan struct{})
			go func() { defer close(nextDone); p.handle(nextCtx, nextTicks, listener) }()
			waitForLifecycleSignal(t, listener.registered, "new listener")
			listener.Lock()
			newQueue := listener.queue
			listener.Unlock()
			if oldQueue == newQueue {
				t.Fatal("leader terms share an event queue")
			}
			if !listener.send(&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "fresh", CreationTimestamp: metav1.Now()}}) {
				t.Fatal("new update dropped")
			}
			select {
			case got := <-processed:
				if got != "fresh" {
					t.Fatalf("replayed old update %q", got)
				}
			case <-time.After(2 * time.Second):
				t.Fatal("new update not processed")
			}
			nextTicks <- time.Now()
			waitForLifecycleSignal(t, listed, "new leader probe check")
			cancelNext()
			waitForLifecycleSignal(t, nextDone, "new handler cleanup")
			waitForLifecycleSignal(t, listener.unregistered, "new listener removal")
			if len(processed) != 0 {
				t.Fatal("old queue was replayed")
			}
		})
	}
}

// capability_id: rainbond.worker.pod-check-leader-lifecycle
func TestHandleCancelsNestedProbeEventsRequest(t *testing.T) {
	pod := &corev1.Pod{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Pod"},
		ObjectMeta: metav1.ObjectMeta{Name: "example", Namespace: "default", CreationTimestamp: metav1.Now(), Labels: map[string]string{"tenant_id": "tenant", "service_id": "service"}},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "app", LivenessProbe: &corev1.Probe{}}}},
		Status:     corev1.PodStatus{Phase: corev1.PodRunning, ContainerStatuses: []corev1.ContainerStatus{{Name: "app", RestartCount: 1, LastTerminationState: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{Reason: "Error", ExitCode: 137}}}}},
	}
	started, canceled, listed := make(chan struct{}), make(chan struct{}), make(chan struct{}, 1)
	release := make(chan struct{})
	var eventCalls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v1/namespaces/default/pods/example":
			json.NewEncoder(w).Encode(pod)
		case "/api/v1/namespaces/default/events":
			if eventCalls.Add(1) == 1 {
				close(started)
				select {
				case <-r.Context().Done():
					close(canceled)
				case <-release:
				}
				return
			}
			io.WriteString(w, `{"apiVersion":"v1","kind":"EventList","items":[]}`)
		case "/api/v1/pods":
			io.WriteString(w, `{"apiVersion":"v1","kind":"PodList","items":[]}`)
			listed <- struct{}{}
		default:
			t.Errorf("unexpected request: %s", r.URL.Path)
		}
	}))
	defer server.Close()
	defer close(release)
	client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	p := &PodEvent{clientset: client, stopCh: make(chan struct{}), healthStateCache: NewHealthStateCache()}
	defer close(p.stopCh)
	p.recentPods.Store("default/example", pod)
	p.healthStateCache.Update("default/example/app", corev1.ContainerStatus{Name: "app"})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ticks, done := make(chan time.Time, 1), make(chan struct{})
	go func() { defer close(done); p.handle(ctx, ticks, newLifecycleListener()) }()
	ticks <- time.Now()
	waitForLifecycleSignal(t, started, "nested Events LIST after cached pod GET")
	cancel()
	waitForLifecycleSignal(t, canceled, "nested Events HTTP cancellation")
	waitForLifecycleSignal(t, done, "old probe handler exit")
	if got := p.healthStateCache.Get("default/example/app").LastRestartCount; got != 0 {
		t.Fatalf("canceled probe updated health state to %d", got)
	}
	nextCtx, cancelNext := context.WithCancel(context.Background())
	defer cancelNext()
	nextTicks, nextDone := make(chan time.Time, 1), make(chan struct{})
	go func() { defer close(nextDone); p.handle(nextCtx, nextTicks, newLifecycleListener()) }()
	nextTicks <- time.Now()
	waitForLifecycleSignal(t, listed, "next term to finish probe detection and list pods")
	cancelNext()
	waitForLifecycleSignal(t, nextDone, "next handler exit")
	if got := eventCalls.Load(); got != 2 {
		t.Fatalf("got %d Events requests, want 2", got)
	}
}
