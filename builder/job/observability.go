package job

import (
	"fmt"
	"io"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"

	corev1 "k8s.io/api/core/v1"
)

const buildSilenceInterval = time.Minute

var diagnosticURL = regexp.MustCompile(`https?://[^\s"<>]+`)
var diagnosticCredential = regexp.MustCompile(`(?i)(authorization\s*[:=]\s*(?:bearer\s+|basic\s+)?|(?:password|token|api[_-]?key|secret)\s*[:=]\s*)[^\s,;]+`)
var logANSI = regexp.MustCompile(`\x1b\[[0-?]*[ -/]*[@-~]`)

// buildLogWriter serializes build output and platform diagnostics. Platform
// status messages never count as fresh output from the build process.
type buildLogWriter struct {
	mu           sync.Mutex
	writer       io.Writer
	lastOutput   time.Time
	lastReminder time.Time
	stage        string
	stageStarted time.Time
	podState     string
	terminal     bool
	terminalSent sync.Once
	seenEvents   map[string]bool
}

func newBuildLogWriter(writer io.Writer, now time.Time) *buildLogWriter {
	if writer == nil {
		writer = io.Discard
	}
	return &buildLogWriter{writer: writer, lastOutput: now, stage: "waiting for build container", stageStarted: now, seenEvents: make(map[string]bool)}
}

func (w *buildLogWriter) Write(data []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	n, err := w.writer.Write(data)
	if n > 0 {
		now := time.Now()
		w.lastOutput = now
		for _, line := range strings.Split(string(data[:n]), "\n") {
			line = strings.TrimSpace(logANSI.ReplaceAllString(line, ""))
			stage := ""
			switch line {
			case "[BUILD STAGE] Preparing source directory permissions":
				stage = "preparing source directory permissions"
			case "[BUILD STAGE] Starting CNB lifecycle":
				stage = "starting CNB lifecycle; waiting for its first phase log"
			case "===> ANALYZING", "===> DETECTING", "===> RESTORING", "===> BUILDING", "===> EXPORTING":
				stage = strings.TrimPrefix(line, "===> ")
			}
			if stage != "" && stage != w.stage {
				w.stage, w.stageStarted = stage, now
			}
		}
	}
	return n, err
}

func (w *buildLogWriter) message(message string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.messageLocked(message)
}

func (w *buildLogWriter) messageLocked(message string) {
	if _, err := fmt.Fprintf(w.writer, "[BUILD STATUS] %s\n", sanitizeBuildDiagnostic(message)); err != nil {
		// The caller still tracks the real build outcome when its log sink fails.
		return
	}
}

func (w *buildLogWriter) reportSilence(now time.Time) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.terminal || now.Sub(w.lastOutput) < buildSilenceInterval || (!w.lastReminder.IsZero() && now.Sub(w.lastReminder) < buildSilenceInterval) {
		return
	}
	w.lastReminder = now
	w.messageLocked(fmt.Sprintf("no new build output for %s; last confirmed stage: %s (elapsed %s); container state: %s. Build execution is still being monitored", now.Sub(w.lastOutput).Round(time.Second), w.stage, now.Sub(w.stageStarted).Round(time.Second), w.podState))
}

func (w *buildLogWriter) observePod(pod *corev1.Pod, now time.Time) {
	w.mu.Lock()
	defer w.mu.Unlock()
	state := string(pod.Status.Phase)
	if state == "" {
		state = "Pending"
	}
	var details []string
	if pod.Status.Reason != "" {
		details = append(details, pod.Status.Reason)
	}
	for _, condition := range pod.Status.Conditions {
		if condition.Type == corev1.PodScheduled && condition.Status == corev1.ConditionFalse {
			details = append(details, condition.Reason+": "+condition.Message)
		}
	}
	for _, container := range append(append([]corev1.ContainerStatus{}, pod.Status.InitContainerStatuses...), pod.Status.ContainerStatuses...) {
		if waiting := container.State.Waiting; waiting != nil {
			details = append(details, container.Name+": "+waiting.Reason+": "+waiting.Message)
		}
		if terminated := container.State.Terminated; terminated != nil {
			details = append(details, fmt.Sprintf("%s: %s (exit code %d)", container.Name, terminated.Reason, terminated.ExitCode))
		}
	}
	if len(details) > 0 {
		state += "; " + strings.Join(details, "; ")
	}
	state = sanitizeBuildDiagnostic(state)
	if state != w.podState {
		w.podState = state
		w.messageLocked("build container state: " + state)
	}
	if pod.Status.Phase == corev1.PodRunning && w.stage == "waiting for build container" {
		w.stage, w.stageStarted = "container started; waiting for build process output", now
	}
	w.terminal = pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded
}

func (w *buildLogWriter) observeEvents(events []corev1.Event) {
	w.mu.Lock()
	defer w.mu.Unlock()
	for _, e := range events {
		if e.Type != corev1.EventTypeWarning && e.Reason != "Pulling" && e.Reason != "Pulled" && e.Reason != "Failed" {
			continue
		}
		message := sanitizeBuildDiagnostic(e.Reason + ": " + e.Message)
		if w.seenEvents[message] {
			continue
		}
		// Events are bounded per build so repeated cluster errors cannot grow memory forever.
		if len(w.seenEvents) >= 100 {
			return
		}
		w.seenEvents[message] = true
		w.messageLocked("Kubernetes event: " + message)
	}
}

func sanitizeBuildDiagnostic(message string) string {
	message = diagnosticURL.ReplaceAllStringFunc(message, func(raw string) string {
		u, err := url.Parse(raw)
		if err != nil {
			return "[invalid URL omitted]"
		}
		u.User, u.RawQuery, u.Fragment = nil, "", ""
		return u.String()
	})
	message = diagnosticCredential.ReplaceAllString(message, "${1}[redacted]")
	message = strings.ReplaceAll(strings.ReplaceAll(message, "\r", " "), "\n", " ")
	if len(message) > 2048 {
		message = strings.ToValidUTF8(message[:2048], "") + "..."
	}
	return message
}
