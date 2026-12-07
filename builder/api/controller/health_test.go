package controller

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"google.golang.org/grpc"
)

type builderHealthMQ struct {
	pb.TaskQueueClient
	enqueue func(context.Context) error
	dequeue func(context.Context) (*pb.TaskMessage, error)
}

func (m *builderHealthMQ) Enqueue(ctx context.Context, _ *pb.EnqueueRequest, _ ...grpc.CallOption) (*pb.TaskReply, error) {
	return &pb.TaskReply{}, m.enqueue(ctx)
}

func (m *builderHealthMQ) Dequeue(ctx context.Context, _ *pb.DequeueRequest, _ ...grpc.CallOption) (*pb.TaskMessage, error) {
	return m.dequeue(ctx)
}

// capability_id: rainbond.builder.bounded-readiness
func TestBuilderMQCheckHonorsCallerDeadline(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	mq := &builderHealthMQ{
		enqueue: func(context.Context) error { return nil },
		dequeue: func(ctx context.Context) (*pb.TaskMessage, error) {
			<-ctx.Done()
			return nil, ctx.Err()
		},
	}
	started := time.Now()
	if checkBuilderMQ(ctx, mq) || time.Since(started) > 500*time.Millisecond {
		t.Fatal("MQ probe ignored caller cancellation")
	}
}

// capability_id: rainbond.builder.bounded-readiness
func TestBuilderMQCheckAllowsTransientEmptyResponses(t *testing.T) {
	calls := 0
	mq := &builderHealthMQ{
		enqueue: func(ctx context.Context) error {
			deadline, ok := ctx.Deadline()
			if !ok || time.Until(deadline) > 2100*time.Millisecond {
				t.Error("MQ probe did not set a bounded deadline")
			}
			return nil
		},
		dequeue: func(context.Context) (*pb.TaskMessage, error) {
			calls++
			if calls == 1 {
				return nil, errors.New("temporary queue failure")
			}
			return &pb.TaskMessage{TaskBody: []byte("healthy")}, nil
		},
	}
	if !checkBuilderMQ(context.Background(), mq) || calls != 2 {
		t.Fatal("MQ probe failed to recover after a transient response")
	}
}

// capability_id: rainbond.builder.bounded-readiness
func TestBuilderMQCheckRejectsUnavailableClient(t *testing.T) {
	if checkBuilderMQ(context.Background(), nil) {
		t.Fatal("nil MQ client reported ready")
	}
	mq := &builderHealthMQ{enqueue: func(context.Context) error { return errors.New("unavailable") }}
	if checkBuilderMQ(context.Background(), mq) {
		t.Fatal("failed enqueue reported ready")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if checkBuilderMQ(ctx, mq) {
		t.Fatal("cancelled check reported ready")
	}
}

// capability_id: rainbond.builder.bounded-readiness
func TestBuilderHealthRejectsIncompleteInitialization(t *testing.T) {
	response := httptest.NewRecorder()
	CheckHealth(response, httptest.NewRequest(http.MethodGet, "/v2/builder/health", nil))
	if response.Code != http.StatusServiceUnavailable {
		t.Fatal("builder reported healthy before initialization")
	}
}
