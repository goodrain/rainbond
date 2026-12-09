package job

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	k8sErrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

type buildLogOpener func(context.Context, *corev1.PodLogOptions) (io.ReadCloser, error)

// followBuildLogs retries log collection, never the build itself. Timestamps and
// occurrence counts reconcile only the replay boundary, preserving real repeats.
func followBuildLogs(ctx context.Context, open buildLogOpener, finished func(context.Context) bool, writer io.Writer, notice func(string), wait func(context.Context, time.Duration) bool) error {
	var last time.Time
	counts := make(map[string]int)
	var lastErr error
	for attempt := 1; attempt <= 3; attempt++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		opts := &corev1.PodLogOptions{Follow: true, Timestamps: true}
		if !last.IsZero() {
			since := metav1.NewTime(last)
			opts.SinceTime = &since
		}
		budget := make(map[string]int, len(counts))
		for line, count := range counts {
			budget[line] = count
		}
		streamCtx, cancel := context.WithCancel(ctx)
		opening := time.AfterFunc(15*time.Second, cancel)
		reader, err := open(streamCtx, opts)
		opening.Stop()
		if err == nil {
			if attempt > 1 {
				notice("build log connection restored")
			}
			buffer := bufio.NewReader(reader)
			for {
				line, readErr := buffer.ReadString('\n')
				if line != "" {
					stamp, body, timestamped := strings.Cut(line, " ")
					timestamp, parseErr := time.Parse(time.RFC3339Nano, stamp)
					if !timestamped || parseErr != nil {
						body = line
					} else {
						if timestamp.Before(last) {
							if readErr != nil {
								err = readErr
								break
							}
							continue
						}
						if timestamp.Equal(last) && budget[body] > 0 {
							budget[body]--
							if readErr != nil {
								err = readErr
								break
							}
							continue
						}
						if timestamp.After(last) {
							last = timestamp
							counts = make(map[string]int)
							budget = make(map[string]int)
						}
						counts[body]++
					}
					if !strings.HasSuffix(body, "\n") {
						body += "\n"
					}
					if _, err = io.WriteString(writer, body); err != nil {
						reader.Close()
						cancel()
						return fmt.Errorf("write build log: %w", err)
					}
				}
				if readErr != nil {
					err = readErr
					break
				}
			}
			reader.Close()
		}
		cancel()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if err == io.EOF && finished(ctx) {
			return nil
		}
		lastErr = err
		notice(fmt.Sprintf("build log connection interrupted (attempt %d/3): %v", attempt, err))
		if k8sErrors.IsForbidden(err) || k8sErrors.IsUnauthorized(err) {
			return err
		}
		if attempt < 3 && !wait(ctx, time.Duration(attempt)*time.Second) {
			return ctx.Err()
		}
	}
	return fmt.Errorf("build logs unavailable after 3 attempts: %w", lastErr)
}

func waitForLogRetry(ctx context.Context, delay time.Duration) bool {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
