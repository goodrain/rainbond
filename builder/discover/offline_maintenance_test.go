package discover

import (
	"context"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"github.com/goodrain/rainbond/mq/client"
	"google.golang.org/grpc"
)

type observedQueue struct {
	client.MQClient
	calls atomic.Int32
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
