package component

import (
	"context"
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

// capability_id: rainbond.cnb.api-startup-isolation
func TestCNBPreparationDoesNotBlockBaseAPI(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	release := make(chan struct{})
	done := make(chan struct{})
	var called atomic.Bool
	start := time.Now()
	startCNBPreparation(ctx, func(context.Context) error {
		if called.CompareAndSwap(false, true) {
			defer close(done)
			<-release
		}
		return errors.New("selected source unreachable")
	})
	if time.Since(start) > time.Second {
		t.Fatal("base API waited for registry")
	}
	if _, err := cnbruntime.CurrentSelection(); err == nil {
		t.Fatal("partial environment marked ready")
	}
	close(release)
	<-done
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		_, err := cnbruntime.CurrentSelection()
		if err != nil && err.Error() == "selected source unreachable" {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("preparation failure was not exposed")
}

func TestCNBPreparationRetriesTransientFailureAndPublishesReady(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var attempts atomic.Int32
	firstFailureObserved := make(chan struct{})
	allowRecovery := make(chan struct{})
	builderRef := "goodrain.me/ubuntu-noble-builder:0.0.1@sha256:" + strings.Repeat("a", 64)
	runRef := "goodrain.me/ubuntu-noble-run:0.0.1@sha256:" + strings.Repeat("b", 64)

	loopDone := startCNBPreparationWithRetry(ctx, func(context.Context) error {
		n := attempts.Add(1)
		if n == 1 {
			return errors.New("transient registry unavailable")
		}
		if n == 2 {
			select {
			case <-firstFailureObserved:
			case <-ctx.Done():
				return ctx.Err()
			}
			select {
			case <-allowRecovery:
			case <-ctx.Done():
				return ctx.Err()
			}
			return errors.New("second transient failure")
		}
		return cnbruntime.PublishSelection(&cnbruntime.Selection{
			Images: cnbruntime.Images{Builder: builderRef, Run: runRef},
			Architectures: map[string]map[string][]constants.CNBVersion{
				"amd64": {"python": {{Version: "3.12", Default: true}}},
			},
		})
	}, 5*time.Second, []time.Duration{5 * time.Millisecond, 10 * time.Millisecond})

	// Wait until first failure is exposed in cnbruntime.
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		_, err := cnbruntime.CurrentSelection()
		if err != nil && err.Error() == "transient registry unavailable" {
			close(firstFailureObserved)
			break
		}
		time.Sleep(time.Millisecond)
	}
	select {
	case <-firstFailureObserved:
	default:
		t.Fatal("first transient failure was not marked unavailable")
	}

	close(allowRecovery)

	select {
	case <-loopDone:
	case <-time.After(2 * time.Second):
		t.Fatal("background reconcile loop did not exit after succeeding")
	}

	sel, err := cnbruntime.CurrentSelection()
	if err != nil {
		t.Fatalf("expected ready selection after retry recovery, got error: %v", err)
	}
	if sel.Images.Builder != builderRef || sel.Images.Run != runRef {
		t.Fatalf("unexpected recovered images: %+v", sel.Images)
	}
	if got := attempts.Load(); got != 3 {
		t.Fatalf("expected 3 attempts before stopping, got %d", got)
	}
}

func TestCNBPreparationStopsOnContextCancellation(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	ctx, cancel := context.WithCancel(context.Background())

	firstAttemptDone := make(chan struct{})
	var attempts atomic.Int32
	loopDone := startCNBPreparationWithRetry(ctx, func(context.Context) error {
		if attempts.Add(1) == 1 {
			close(firstAttemptDone)
		}
		return errors.New("registry down")
	}, 5*time.Second, []time.Duration{10 * time.Second})

	<-firstAttemptDone
	cancel()

	select {
	case <-loopDone:
	case <-time.After(time.Second):
		t.Fatal("background reconcile loop ignored context cancellation")
	}
	if got := attempts.Load(); got != 1 {
		t.Fatalf("expected loop to stop after cancellation with 1 attempt, got %d", got)
	}
}

func TestCNBRetryDelayProgression(t *testing.T) {
	expected := []time.Duration{
		5 * time.Second,
		10 * time.Second,
		20 * time.Second,
		40 * time.Second,
		60 * time.Second,
		2 * time.Minute,
		2 * time.Minute,
	}
	for i, want := range expected {
		if got := cnbRetryDelay(i, cnbPrepareBackoffSchedule); got != want {
			t.Fatalf("attempt %d: got %s, want %s", i, got, want)
		}
	}
}

func TestCNBRegistryResponseHeaderTimeout(t *testing.T) {
	if cnbRegistryResponseHeaderTimeout != 2*time.Minute {
		t.Fatalf("cnbRegistryResponseHeaderTimeout = %s, want 2m0s", cnbRegistryResponseHeaderTimeout)
	}
}
