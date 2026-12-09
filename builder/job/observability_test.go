package job

import (
	"bytes"
	"context"
	"errors"
	"io"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/eapache/channels"
	corev1 "k8s.io/api/core/v1"
	k8sErrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

// capability_id: rainbond.builder.build-observability
func TestBuildObservationReportsSilenceWithoutFailingBuild(t *testing.T) {
	var output bytes.Buffer
	now := time.Unix(100, 0)
	w := newBuildLogWriter(&output, now)
	w.observePod(&corev1.Pod{Status: corev1.PodStatus{Phase: corev1.PodRunning}}, now)
	w.Write([]byte("\x1b[36m===> RESTORING\x1b[0m\n"))
	w.mu.Lock()
	w.lastOutput = now
	w.stageStarted = now
	w.mu.Unlock()
	w.reportSilence(now.Add(59 * time.Second))
	if strings.Contains(output.String(), "no new build output") {
		t.Fatal("silence warning was emitted before the threshold")
	}
	w.reportSilence(now.Add(time.Minute))
	w.reportSilence(now.Add(61 * time.Second))
	if strings.Count(output.String(), "no new build output") != 1 || !strings.Contains(output.String(), "RESTORING") || !strings.Contains(output.String(), "1m0s") {
		t.Fatalf("missing or repeated silence warning: %s", output.String())
	}
	if strings.Contains(output.String(), "failed") {
		t.Fatal("silence must not imply build failure")
	}
	w.reportSilence(now.Add(2 * time.Minute))
	if strings.Count(output.String(), "no new build output") != 2 {
		t.Fatal("status messages incorrectly reset the last build output time")
	}
	w.observePod(&corev1.Pod{Status: corev1.PodStatus{Phase: corev1.PodSucceeded}}, now.Add(2*time.Minute))
	w.reportSilence(now.Add(3 * time.Minute))
	if strings.Count(output.String(), "no new build output") != 2 {
		t.Fatal("completed builds must not keep emitting silence warnings")
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildObservationPreservesFailureAndDeduplicatesEvents(t *testing.T) {
	var output bytes.Buffer
	w := newBuildLogWriter(&output, time.Now())
	pod := &corev1.Pod{Status: corev1.PodStatus{Phase: corev1.PodPending, ContainerStatuses: []corev1.ContainerStatus{{Name: "build", State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff", Message: "Get https://registry.example/v2/: connection timed out"}}}}}}
	w.observePod(pod, time.Now())
	w.observePod(pod, time.Now())
	if strings.Count(output.String(), "ImagePullBackOff") != 1 || !strings.Contains(output.String(), "registry.example") {
		t.Fatalf("missing or duplicate waiting reason: %s", output.String())
	}
	e := corev1.Event{ObjectMeta: metav1.ObjectMeta{UID: "event"}, Reason: "Failed", Message: "registry connection timed out"}
	w.observeEvents([]corev1.Event{e, e})
	if strings.Count(output.String(), "registry connection timed out") != 1 {
		t.Fatal("duplicate Kubernetes events must be suppressed")
	}
	pod.Status = corev1.PodStatus{Phase: corev1.PodFailed, ContainerStatuses: []corev1.ContainerStatus{{Name: "build", State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{Reason: "OOMKilled", ExitCode: 137}}}}}
	w.observePod(pod, time.Now())
	if !strings.Contains(output.String(), "OOMKilled") || !strings.Contains(output.String(), "137") {
		t.Fatalf("missing container failure evidence: %s", output.String())
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildDiagnosticRemovesSensitiveURLParts(t *testing.T) {
	message := sanitizeBuildDiagnostic("Get https://$REGISTRY_USER:$REGISTRY_PASSWORD@registry.example/v2/?token=$REGISTRY_TOKEN: timeout")
	for _, placeholder := range []string{"$REGISTRY_USER", "$REGISTRY_PASSWORD", "$REGISTRY_TOKEN"} {
		if strings.Contains(message, placeholder) {
			t.Fatal("diagnostic exposed a sensitive URL component")
		}
	}
	if !strings.Contains(message, "registry.example") || !strings.Contains(message, "timeout") {
		t.Fatal("diagnostic removed the useful error context")
	}
	if len(sanitizeBuildDiagnostic(strings.Repeat("x", 10000))) > 2200 {
		t.Fatal("diagnostics must be bounded")
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildObservationSerializesWrites(t *testing.T) {
	var output bytes.Buffer
	w := newBuildLogWriter(&output, time.Now())
	var group sync.WaitGroup
	for i := 0; i < 20; i++ {
		group.Add(1)
		go func() { defer group.Done(); w.Write([]byte("build output\n")); w.message("status update") }()
	}
	group.Wait()
	if strings.Count(output.String(), "build output\n") != 20 || strings.Count(output.String(), "status update") != 20 {
		t.Fatal("concurrent log messages were lost")
	}
}

type interruptedLogReader struct{ read bool }

func (r *interruptedLogReader) Read(p []byte) (int, error) {
	if r.read {
		return 0, io.ErrUnexpectedEOF
	}
	r.read = true
	return copy(p, "2026-12-08T01:00:00.123Z repeated line\n2026-12-08T01:00:00.123Z repeated line\n"), nil
}
func (*interruptedLogReader) Close() error { return nil }

// capability_id: rainbond.builder.build-observability
func TestBuildLogReconnectPreservesRepeatedLinesAndFinalError(t *testing.T) {
	var output bytes.Buffer
	var notices []string
	attempts := 0
	open := func(_ context.Context, opts *corev1.PodLogOptions) (io.ReadCloser, error) {
		attempts++
		if !opts.Timestamps || !opts.Follow {
			t.Fatal("reconnect requires timestamped follow logs")
		}
		if attempts == 1 {
			return &interruptedLogReader{}, nil
		}
		if opts.SinceTime == nil {
			t.Fatal("reconnect did not resume from the log cursor")
		}
		return io.NopCloser(strings.NewReader("2026-12-08T01:00:00.123Z repeated line\n2026-12-08T01:00:00.123Z repeated line\n2026-12-08T01:00:00.123Z repeated line\n2026-12-08T01:00:01Z final error without newline")), nil
	}
	err := followBuildLogs(context.Background(), open, func(context.Context) bool { return true }, &output, func(m string) { notices = append(notices, m) }, func(context.Context, time.Duration) bool { return true })
	if err != nil || attempts != 2 {
		t.Fatalf("attempts = %d, error = %v", attempts, err)
	}
	if strings.Count(output.String(), "repeated line") != 3 || !strings.HasSuffix(output.String(), "final error without newline\n") || strings.Contains(output.String(), "2026-") {
		t.Fatalf("replayed logs or final partial line were corrupted: %q", output.String())
	}
	if len(notices) == 0 {
		t.Fatal("log interruption was not reported to the user")
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildLogRetryIsBoundedAndCancelable(t *testing.T) {
	for _, canceled := range []bool{false, true} {
		t.Run(map[bool]string{false: "exhausted", true: "canceled"}[canceled], func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			attempts := 0
			err := followBuildLogs(ctx, func(context.Context, *corev1.PodLogOptions) (io.ReadCloser, error) {
				attempts++
				if canceled {
					cancel()
				}
				return nil, errors.New("log endpoint unavailable")
			}, func(context.Context) bool { return false }, io.Discard, func(string) {}, func(ctx context.Context, _ time.Duration) bool { return ctx.Err() == nil })
			if err == nil {
				t.Fatal("missing log collection failure")
			}
			if canceled && (attempts != 1 || !errors.Is(err, context.Canceled)) {
				t.Fatalf("cancellation ignored: %d, %v", attempts, err)
			}
			if !canceled && attempts != 3 {
				t.Fatalf("unbounded retry count: %d", attempts)
			}
		})
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildPodOutcomeReportsEvidenceBeforeResult(t *testing.T) {
	var output bytes.Buffer
	c := &controller{}
	result := channels.NewRingChannel(5)
	defer result.Close()
	c.subJobStatus.Store("build", result)
	c.jobLogs.Store("build", newBuildLogWriter(&output, time.Now()))
	ready := make(chan struct{}, 1)
	c.jobContainerStatus.Store("build", ready)
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "build"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "builder"}, {Name: "sidecar"}}}, Status: corev1.PodStatus{Phase: corev1.PodRunning, ContainerStatuses: []corev1.ContainerStatus{
		{Name: "sidecar", State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{}}},
		{Name: "builder", State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 137, Reason: "OOMKilled"}}},
	}}}
	c.publishPodState(pod)
	select {
	case state := <-result.Out():
		if state != "failed" {
			t.Fatalf("wrong outcome: %v", state)
		}
	case <-time.After(time.Second):
		t.Fatal("missing build outcome")
	}
	if !strings.Contains(output.String(), "OOMKilled") {
		t.Fatal("failure result arrived without user-visible evidence")
	}
	select {
	case <-ready:
	default:
		t.Fatal("terminated build did not wake log collection")
	}
	c.publishPodState(pod)
	select {
	case duplicate := <-result.Out():
		t.Fatalf("duplicate terminal result: %v", duplicate)
	default:
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildCleanupPreservesDiagnosticEvents(t *testing.T) {
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "build", Namespace: "ns", UID: "build-uid"}, Status: corev1.PodStatus{Phase: corev1.PodFailed, Reason: "Evicted"}}
	e := &corev1.Event{ObjectMeta: metav1.ObjectMeta{Name: "failure", Namespace: "ns"}, InvolvedObject: corev1.ObjectReference{Kind: "Pod", Name: "build", UID: pod.UID}, Type: corev1.EventTypeWarning, Reason: "Failed", Message: "registry.example connection timed out"}
	client := fake.NewSimpleClientset(pod, e)
	c := &controller{KubeClient: client, namespace: "ns"}
	var output bytes.Buffer
	c.jobLogs.Store(pod.Name, newBuildLogWriter(&output, time.Now()))
	c.DeleteJob(pod.Name)
	if !strings.Contains(output.String(), "Evicted") || !strings.Contains(output.String(), "registry.example connection timed out") {
		t.Fatalf("cleanup lost failure evidence: %s", output.String())
	}
	if _, err := client.CoreV1().Pods("ns").Get(context.Background(), pod.Name, metav1.GetOptions{}); !k8sErrors.IsNotFound(err) {
		t.Fatalf("cleanup did not remove pod: %v", err)
	}
	if _, ok := c.jobLogs.Load(pod.Name); ok {
		t.Fatal("cleanup leaked job observation")
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildExistingRunningPodStartsLogCollectionImmediately(t *testing.T) {
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "build", Namespace: "ns"}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "builder"}}}, Status: corev1.PodStatus{Phase: corev1.PodRunning}}
	client := fake.NewSimpleClientset(pod)
	factory := informers.NewSharedInformerFactory(client, 0)
	c := &controller{KubeClient: client, namespace: "ns", jobInformer: factory.Core().V1().Pods()}
	if err := c.jobInformer.Informer().GetIndexer().Add(pod); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := channels.NewRingChannel(10)
	if err := c.ExecJob(ctx, pod, io.Discard, result); err != nil {
		t.Fatal(err)
	}
	// Native fake client has no log REST endpoint; the observable open failure
	// proves log collection did not depend on a later informer update.
	select {
	case <-result.Out():
	case <-time.After(5 * time.Second):
		t.Fatal("existing running pod never started log collection")
	}
	cancel()
	result.Close()
}

// capability_id: rainbond.builder.build-observability
func TestBuildDeletionBeforeStartupWakesLogCollection(t *testing.T) {
	c := &controller{}
	result := channels.NewRingChannel(5)
	defer result.Close()
	c.subJobStatus.Store("build", result)
	ready := make(chan struct{}, 1)
	c.jobContainerStatus.Store("build", ready)
	c.jobLogs.Store("build", newBuildLogWriter(io.Discard, time.Now()))
	c.publishJobDeletion("build")
	select {
	case status := <-result.Out():
		if status != "cancel" {
			t.Fatal(status)
		}
	case <-time.After(time.Second):
		t.Fatal("missing cancellation")
	}
	select {
	case <-ready:
	default:
		t.Fatal("deletion before startup left log collection blocked")
	}
}

type observeNoticeWriter struct {
	buffer bytes.Buffer
	notice func(string)
}

func (w *observeNoticeWriter) Write(p []byte) (int, error) {
	n, err := w.buffer.Write(p)
	if w.notice != nil {
		w.notice(string(p))
	}
	return n, err
}

// capability_id: rainbond.builder.build-observability
func TestBuildMonitorTracksWaitingTerminalAndUnavailableState(t *testing.T) {
	for _, state := range []string{"waiting", "complete", "unavailable"} {
		t.Run(state, func(t *testing.T) {
			t.Parallel()
			ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
			defer cancel()
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "build", Namespace: "ns"}, Status: corev1.PodStatus{Phase: corev1.PodPending}}
			if state == "complete" {
				pod.Status.Phase = corev1.PodSucceeded
			}
			client := fake.NewSimpleClientset(pod)
			if state == "unavailable" {
				client.PrependReactor("get", "pods", func(k8stesting.Action) (bool, runtime.Object, error) {
					return true, nil, errors.New("state endpoint unavailable")
				})
			}
			var sink observeNoticeWriter
			sink.notice = func(message string) {
				if strings.Contains(message, "no new build output") || strings.Contains(message, "unable to refresh") {
					cancel()
				}
			}
			output := newBuildLogWriter(&sink, time.Now().Add(-2*time.Minute))
			c := &controller{KubeClient: client, namespace: "ns"}
			c.jobLogs.Store(pod.Name, output)
			c.monitorJob(ctx, pod.Name, output)
			if ctx.Err() == context.DeadlineExceeded {
				t.Fatal("monitor failed to emit the expected observation")
			}
			text := sink.buffer.String()
			if state == "waiting" && !strings.Contains(text, "no new build output") {
				t.Fatal("waiting build did not get a silence reminder")
			}
			if state == "complete" && !strings.Contains(text, "Succeeded") {
				t.Fatal("terminal state was not observed")
			}
			if state == "unavailable" && (!strings.Contains(text, "state endpoint unavailable") || strings.Contains(text, "build failed")) {
				t.Fatal("state refresh error was hidden or misreported as build failure")
			}
		})
	}
}

// capability_id: rainbond.builder.build-observability
func TestBuildLogPermissionErrorDoesNotRetry(t *testing.T) {
	attempts := 0
	err := followBuildLogs(context.Background(), func(context.Context, *corev1.PodLogOptions) (io.ReadCloser, error) {
		attempts++
		return nil, k8sErrors.NewUnauthorized("log access denied")
	}, func(context.Context) bool { return false }, io.Discard, func(string) {}, func(context.Context, time.Duration) bool { t.Fatal("permission error retried"); return false })
	if err == nil || attempts != 1 {
		t.Fatal("log permission error was ignored")
	}
}
