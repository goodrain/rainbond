package controller

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net/http"
	"sync"
	"time"

	"github.com/sirupsen/logrus"
)

// logStreamReader lets the reader worker and request cancellation both close
// the stream without closing the underlying transport more than once.
type logStreamReader struct {
	io.ReadCloser
	once sync.Once
}

func (r *logStreamReader) Close() error {
	var err error
	r.once.Do(func() { err = r.ReadCloser.Close() })
	return err
}

// streamPodLogs serializes log lines and SSE comments on one response writer.
// Heartbeats must not race with log writes or become application log messages.
func streamPodLogs(w http.ResponseWriter, r *http.Request, containers []string, heartbeat <-chan time.Time,
	open func(context.Context, string) (io.ReadCloser, error),
) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "Streaming not supported", http.StatusInternalServerError)
		return
	}
	ctx, cancel := context.WithCancel(r.Context())
	observableHeartbeat := r.URL.Query().Get("heartbeat") == "event"
	heartbeatFrame := ": heartbeat\n\n"
	if observableHeartbeat {
		heartbeatFrame = "event: heartbeat\ndata: alive\n\n"
	}
	var workers sync.WaitGroup
	var streams []io.ReadCloser
	defer func() {
		cancel()
		for _, stream := range streams {
			stream.Close()
		}
		workers.Wait()
	}()

	// Each container opens independently: a quiet sidecar may not send its
	// upstream headers until it has a log line. It must not block other logs.
	type openedLogStream struct {
		stream io.ReadCloser
		err    error
	}
	opened := make(chan openedLogStream)
	lines := make(chan string, 100)
	for _, name := range containers {
		workers.Add(1)
		go func(name string) {
			defer workers.Done()
			stream, err := open(ctx, name)
			if stream != nil {
				stream = &logStreamReader{ReadCloser: stream}
				defer stream.Close()
			}
			select {
			case opened <- openedLogStream{stream: stream, err: err}:
			case <-ctx.Done():
				return
			}
			if err != nil {
				if !isExpectedLogStreamClose(ctx, err) {
					logrus.Warningf("Error opening log stream for container %s: %v", name, err)
				}
				return
			}
			scanner := bufio.NewScanner(stream)
			scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)
			for scanner.Scan() {
				line := sanitizeLogLine(scanner.Text())
				if len(containers) > 1 {
					line = fmt.Sprintf("[%s] %s", name, line)
				}
				select {
				case lines <- line:
				case <-ctx.Done():
					return
				}
			}
			if err := scanner.Err(); err != nil && !isExpectedLogStreamClose(ctx, err) {
				logrus.Warningf("Error reading log stream for container %s: %v", name, err)
			}
		}(name)
	}
	go func() { workers.Wait(); close(lines) }()

	for {
		var frame string
		select {
		case <-ctx.Done():
			return
		case result := <-opened:
			if result.err != nil {
				continue
			}
			streams = append(streams, result.stream)
			if len(streams) == 1 {
				// Keep upstream errors as HTTP errors until one stream opens.
				w.Header().Set("Content-Type", "text/event-stream")
				w.Header().Set("Cache-Control", "no-cache, no-transform")
				w.Header().Set("X-Accel-Buffering", "no")
				flusher.Flush()
				// Announce heartbeat support immediately. Older callers keep
				// comment heartbeats; finite log reads keep data-only frames.
				if !observableHeartbeat || heartbeat == nil {
					continue
				}
				frame = heartbeatFrame
			} else {
				continue
			}
		case <-heartbeat:
			if len(streams) == 0 {
				continue
			}
			frame = heartbeatFrame
		case line, ok := <-lines:
			if !ok {
				if len(streams) == 0 {
					http.Error(w, "Error opening log stream", http.StatusInternalServerError)
				}
				return
			}
			frame = "data: " + line + "\n\n"
		}
		if _, err := io.WriteString(w, frame); err != nil {
			if !isExpectedLogStreamClose(ctx, err) && !isTransportError(err) {
				logrus.Warningf("Error writing pod log stream: %v", err)
			}
			return
		}
		flusher.Flush()
	}
}
