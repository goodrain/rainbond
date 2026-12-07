package controller

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// capability_id: rainbond.pod-logs.proxy-keepalive
func TestPodLogStreamFlushesIdleHeartbeatAndClosesReaders(t *testing.T) {
	for _, containers := range [][]string{{"main"}, {"main", "sidecar"}} {
		t.Run(strings.Join(containers, "+"), func(t *testing.T) {
			readers := make([]*io.PipeReader, len(containers))
			for i := range readers {
				readers[i], _ = io.Pipe()
			}
			closed := make(chan struct{}, len(containers))
			open := func(_ context.Context, container string) (io.ReadCloser, error) {
				for i, name := range containers {
					if name == container {
						return &trackedLogReader{ReadCloser: readers[i], closed: closed}, nil
					}
				}
				return nil, errors.New("unknown container")
			}
			ticks := make(chan time.Time)
			done := make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(done)
				streamPodLogs(w, r, containers, ticks, open)
			}))
			defer server.Close()
			response, err := server.Client().Get(server.URL)
			if err != nil {
				t.Fatal(err)
			}
			defer response.Body.Close()
			if response.Header.Get("X-Accel-Buffering") != "no" {
				t.Error("proxy buffering is not disabled")
			}
			if !strings.Contains(response.Header.Get("Cache-Control"), "no-transform") {
				t.Error("proxy transformations are not disabled")
			}
			received := make(chan string, 1)
			go func() { line, _ := bufio.NewReader(response.Body).ReadString('\n'); received <- line }()
			ticks <- time.Now()
			select {
			case frame := <-received:
				if frame != ": heartbeat\n" {
					t.Errorf("unexpected heartbeat: %q", frame)
				}
			case <-time.After(time.Second):
				t.Fatal("idle heartbeat was not flushed")
			}
			response.Body.Close()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("client disconnect did not stop stream")
			}
			for range containers {
				select {
				case <-closed:
				case <-time.After(time.Second):
					t.Fatal("reader leaked after disconnect")
				}
			}
		})
	}
}

type trackedLogReader struct {
	io.ReadCloser
	closed chan<- struct{}
}

func (r *trackedLogReader) Close() error {
	err := r.ReadCloser.Close()
	r.closed <- struct{}{}
	return err
}

// capability_id: rainbond.pod-logs.proxy-keepalive
func TestPodLogStreamPreservesLogsAndFinishesAtEOF(t *testing.T) {
	for _, containers := range [][]string{{"main"}, {"main", "sidecar"}} {
		t.Run(strings.Join(containers, "+"), func(t *testing.T) {
			recorder := httptest.NewRecorder()
			open := func(_ context.Context, container string) (io.ReadCloser, error) {
				return io.NopCloser(strings.NewReader(container + " 中\xff\n")), nil
			}
			done := make(chan struct{})
			go func() {
				defer close(done)
				streamPodLogs(recorder, httptest.NewRequest("GET", "/logs", nil), containers, nil, open)
			}()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("finite logs did not finish at EOF")
			}
			for _, name := range containers {
				want := "data: " + name + " 中�\n\n"
				if len(containers) > 1 {
					want = "data: [" + name + "] " + name + " 中�\n\n"
				}
				if !strings.Contains(recorder.Body.String(), want) {
					t.Errorf("missing log frame %q: %q", want, recorder.Body.String())
				}
			}
			if strings.Contains(recorder.Body.String(), ": heartbeat") {
				t.Error("finite logs contain heartbeat")
			}
		})
	}
}

// capability_id: rainbond.pod-logs.proxy-keepalive
func TestPodLogStreamReturnsOpenErrorBeforeStreaming(t *testing.T) {
	recorder := httptest.NewRecorder()
	open := func(context.Context, string) (io.ReadCloser, error) { return nil, errors.New("unavailable") }
	streamPodLogs(recorder, httptest.NewRequest("GET", "/logs", nil), []string{"main"}, nil, open)
	if recorder.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", recorder.Code)
	}
}

// capability_id: rainbond.pod-logs.concurrent-cleanup
func TestPodLogStreamCleansUpWhenWriterFails(t *testing.T) {
	closed := make(chan struct{}, 1)
	open := func(context.Context, string) (io.ReadCloser, error) {
		return &trackedLogReader{ReadCloser: io.NopCloser(strings.NewReader(strings.Repeat("line\n", 1000))), closed: closed}, nil
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		streamPodLogs(&failingLogWriter{httptest.NewRecorder()}, httptest.NewRequest("GET", "/logs", nil), []string{"main"}, nil, open)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("blocked producer leaked on write failure")
	}
	select {
	case <-closed:
	default:
		t.Fatal("reader not closed")
	}
}

type failingLogWriter struct{ *httptest.ResponseRecorder }

func (w *failingLogWriter) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }

// capability_id: rainbond.pod-logs.concurrent-cleanup
func TestPodLogStreamContinuesAfterSidecarOpenFailure(t *testing.T) {
	recorder := httptest.NewRecorder()
	open := func(_ context.Context, name string) (io.ReadCloser, error) {
		if name == "sidecar" {
			return nil, errors.New("sidecar not running")
		}
		return io.NopCloser(strings.NewReader("main output\n")), nil
	}
	streamPodLogs(recorder, httptest.NewRequest("GET", "/logs", nil), []string{"main", "sidecar"}, nil, open)
	if recorder.Code != 200 || recorder.Body.String() != "data: [main] main output\n\n" {
		t.Fatalf("healthy container output lost: %d %q", recorder.Code, recorder.Body.String())
	}
}

// capability_id: rainbond.pod-logs.concurrent-cleanup
func TestPodLogStreamDoesNotWaitForIdleSidecarToOpen(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	recorder := httptest.NewRecorder()
	wrote := make(chan struct{}, 1)
	ready := make(chan struct{}, 1)
	writer := &observedLogWriter{ResponseRecorder: recorder, wrote: wrote, ready: ready}
	open := func(ctx context.Context, name string) (io.ReadCloser, error) {
		if name == "sidecar" {
			<-ctx.Done()
			return nil, ctx.Err()
		}
		reader, _ := io.Pipe()
		return reader, nil
	}
	ticks := make(chan time.Time, 1)
	done := make(chan struct{})
	go func() {
		defer close(done)
		streamPodLogs(writer, httptest.NewRequest("GET", "/logs", nil).WithContext(ctx), []string{"main", "sidecar"}, ticks, open)
	}()
	select {
	case <-ready:
	case <-time.After(time.Second):
		cancel()
		t.Fatal("healthy stream did not open")
	}
	ticks <- time.Now()
	select {
	case <-wrote:
	case <-time.After(time.Second):
		cancel()
		t.Fatal("idle sidecar blocked healthy container heartbeat")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("pending stream open leaked")
	}
}

type observedLogWriter struct {
	*httptest.ResponseRecorder
	wrote chan<- struct{}
	ready chan<- struct{}
}

func (w *observedLogWriter) Write(p []byte) (int, error) {
	n, err := w.ResponseRecorder.Write(p)
	w.wrote <- struct{}{}
	return n, err
}

func (w *observedLogWriter) Flush() {
	w.ResponseRecorder.Flush()
	select {
	case w.ready <- struct{}{}:
	default:
	}
}
func (w *observedLogWriter) WriteString(s string) (int, error) { return w.Write([]byte(s)) }
func (w *failingLogWriter) WriteString(s string) (int, error)  { return w.Write([]byte(s)) }

// capability_id: rainbond.pod-logs.reader-release
func TestPodLogStreamClosesFinishedReaderWhileOtherContainerRuns(t *testing.T) {
	cases := []struct {
		name   string
		reader io.Reader
	}{
		{name: "EOF", reader: strings.NewReader("last sidecar line\n")},
		{name: "read error", reader: failedLogReader{}},
		{name: "oversized line", reader: strings.NewReader(strings.Repeat("x", 1024*1024+1))},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			quiet, quietWriter := io.Pipe()
			defer quietWriter.Close()
			ended := &countedLogReader{Reader: tc.reader, closed: make(chan struct{})}
			open := func(_ context.Context, name string) (io.ReadCloser, error) {
				if name == "sidecar" {
					return ended, nil
				}
				return quiet, nil
			}
			done := make(chan struct{})
			go func() {
				defer close(done)
				streamPodLogs(httptest.NewRecorder(), httptest.NewRequest("GET", "/logs", nil).WithContext(ctx),
					[]string{"main", "sidecar"}, nil, open)
			}()
			select {
			case <-ended.closed:
			case <-time.After(time.Second):
				t.Error("finished container reader retained by active container")
			}
			select {
			case <-done:
				t.Error("finishing one container closed the other container's stream")
			default:
			}
			cancel()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("client cancellation failed to release readers")
			}
			if got := ended.closeCount.Load(); got != 1 {
				t.Errorf("reader closed %d times, want once", got)
			}
		})
	}
}

type countedLogReader struct {
	io.Reader
	closed     chan struct{}
	closeCount atomic.Int32
	once       sync.Once
}

func (r *countedLogReader) Close() error {
	r.closeCount.Add(1)
	r.once.Do(func() { close(r.closed) })
	return nil
}

type failedLogReader struct{}

func (failedLogReader) Read([]byte) (int, error) { return 0, errors.New("log transport interrupted") }

// capability_id: rainbond.pod-logs.observable-heartbeat
func TestPodLogStreamOptInHeartbeatIsObservableWithoutLogMessages(t *testing.T) {
	reader, writer := io.Pipe()
	defer writer.Close()
	ticks := make(chan time.Time)
	done := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(done)
		streamPodLogs(w, r, []string{"main"}, ticks, func(context.Context, string) (io.ReadCloser, error) { return reader, nil })
	}))
	defer server.Close()
	response, err := server.Client().Get(server.URL + "?heartbeat=event")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	frames := bufio.NewReader(response.Body)
	readFrame := func() string {
		t.Helper()
		result := make(chan string, 1)
		go func() {
			var frame strings.Builder
			for {
				line, err := frames.ReadString('\n')
				frame.WriteString(line)
				if err != nil || line == "\n" {
					result <- frame.String()
					return
				}
			}
		}()
		select {
		case frame := <-result:
			return frame
		case <-time.After(time.Second):
			response.Body.Close()
			t.Fatal("observable heartbeat was not flushed")
			return ""
		}
	}
	want := "event: heartbeat\ndata: alive\n\n"
	if got := readFrame(); got != want {
		t.Fatalf("initial frame=%q, want %q", got, want)
	}
	ticks <- time.Now()
	if got := readFrame(); got != want {
		t.Fatalf("periodic frame=%q, want %q", got, want)
	}
	response.Body.Close()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("heartbeat stream did not close")
	}
}

// capability_id: rainbond.pod-logs.observable-heartbeat
func TestPodLogStreamFiniteOptInHasNoHeartbeatEvents(t *testing.T) {
	recorder := httptest.NewRecorder()
	streamPodLogs(recorder, httptest.NewRequest("GET", "/logs?heartbeat=event&follow=false", nil), []string{"main"}, nil,
		func(context.Context, string) (io.ReadCloser, error) {
			return io.NopCloser(strings.NewReader("finite output\n")), nil
		})
	if recorder.Body.String() != "data: finite output\n\n" {
		t.Fatalf("finite log framing changed: %q", recorder.Body.String())
	}
}
