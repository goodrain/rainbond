package component

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
)

// capability_id: rainbond.cnb.api-startup-isolation
func TestCNBPreparationDoesNotBlockBaseAPI(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	release := make(chan struct{})
	done := make(chan struct{})
	start := time.Now()
	startCNBPreparation(context.Background(), func(context.Context) error {
		defer close(done)
		<-release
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
