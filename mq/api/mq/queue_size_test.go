package mq

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/goodrain/rainbond/config/configs/rbdcomponent"
)

func newQueueSizeTestQueue(prefix string) *etcdQueue {
	return &etcdQueue{client: NewKeyValueStore(), mqConfig: &rbdcomponent.MQConfig{KeyPrefix: prefix}}
}

// capability_id: rainbond.mq.prefixed-message-queue-size
func TestMessageQueueSizeUsesConfiguredPrefixAndTopic(t *testing.T) {
	for _, prefix := range []string{"/mq", "/custom/installation/mq", "", "/trailing/"} {
		t.Run(fmt.Sprintf("prefix=%q", prefix), func(t *testing.T) {
			queue := newQueueSizeTestQueue(prefix)
			for topic, count := range map[string]int{"worker": 3, "builder": 2, "worker-health": 1} {
				for i := 0; i < count; i++ {
					if err := queue.Enqueue(context.Background(), topic, "queued message"); err != nil {
						t.Fatal(err)
					}
				}
			}
			// A key without the configured prefix is not this queue's backlog.
			queue.client.Put("worker", "unrelated key")
			for topic, want := range map[string]int64{"worker": 3, "builder": 2, "worker-health": 1, "unknown": 0, "": 0} {
				if got := queue.MessageQueueSize(topic); got != want {
					t.Errorf("size(%q)=%d, want %d", topic, got, want)
				}
			}
		})
	}
}

// capability_id: rainbond.mq.prefixed-message-queue-size
func TestMessageQueueSizeDoesNotConsumeAndTracksDequeue(t *testing.T) {
	queue := newQueueSizeTestQueue("/custom/mq")
	for _, message := range []string{"first", "second"} {
		if err := queue.Enqueue(context.Background(), "worker", message); err != nil {
			t.Fatal(err)
		}
	}
	if err := queue.Enqueue(context.Background(), "builder", "build"); err != nil {
		t.Fatal(err)
	}
	for read := 0; read < 3; read++ {
		if got := queue.MessageQueueSize("worker"); got != 2 {
			t.Fatalf("read %d changed queue size to %d, want 2", read, got)
		}
		if got := queue.MessageQueueSize("unknown"); got != 0 {
			t.Fatalf("unknown queue size=%d, want 0", got)
		}
		if got := queue.MessageQueueSize(""); got != 0 {
			t.Fatalf("empty topic size=%d, want 0", got)
		}
	}
	for i, want := range []string{"first", "second"} {
		got, err := queue.Dequeue(context.Background(), "worker")
		if err != nil || got != want {
			t.Fatalf("read consumed or reordered a message: got %q, error %v, want %q", got, err, want)
		}
		if remaining := queue.MessageQueueSize("worker"); remaining != int64(1-i) {
			t.Fatalf("size after dequeue=%d, want %d", remaining, 1-i)
		}
	}
	if got := queue.MessageQueueSize("builder"); got != 1 {
		t.Fatalf("worker inspection changed builder backlog to %d", got)
	}
	got, err := queue.Dequeue(context.Background(), "builder")
	if err != nil || got != "build" {
		t.Fatalf("other topic changed: got %q, error %v", got, err)
	}
}

// capability_id: rainbond.mq.prefixed-message-queue-size
func TestMessageQueueSizeConcurrentWithQueueOperations(t *testing.T) {
	queue := newQueueSizeTestQueue("/concurrent/mq")
	if err := queue.Enqueue(context.Background(), "worker", "first"); err != nil {
		t.Fatal(err)
	}
	if got := queue.MessageQueueSize("worker"); got != 1 {
		t.Fatalf("initial queue size=%d, want 1", got)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		got, err := queue.Dequeue(ctx, "worker")
		if err != nil || got != "first" {
			done <- fmt.Errorf("initial dequeue returned %q: %v", got, err)
			return
		}
		for i := 0; i < 256; i++ {
			want := fmt.Sprintf("message-%d", i)
			if err := queue.Enqueue(ctx, "worker", want); err != nil {
				done <- err
				return
			}
			got, err := queue.Dequeue(ctx, "worker")
			if err != nil || got != want {
				done <- fmt.Errorf("dequeue %d returned %q: %v", i, got, err)
				return
			}
		}
		done <- nil
	}()
	for {
		select {
		case err := <-done:
			if err != nil {
				t.Fatal(err)
			}
			if got := queue.MessageQueueSize("worker"); got != 0 {
				t.Fatalf("drained queue size=%d, want 0", got)
			}
			return
		case <-ctx.Done():
			t.Fatalf("concurrent queue operations did not finish: %v", ctx.Err())
		default:
			if got := queue.MessageQueueSize("worker"); got < 0 || got > 1 {
				t.Fatalf("concurrent size=%d, outside queued range", got)
			}
		}
	}
}
