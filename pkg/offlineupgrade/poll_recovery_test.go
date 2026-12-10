package offlineupgrade

import (
	"context"
	"crypto/ed25519"
	"strings"
	"testing"
	"time"
)

// capability_id: rainbond.offline.poll-recovery
func TestListPollingResumesParsingAfterAPIProcessRecreation(t *testing.T) {
	data, receipt, key := signedUploadFixture(t)
	s := testService(t)
	ctx := context.Background()
	s.Config.TrustedKeys = map[string]ed25519.PublicKey{"fixture-publisher": key}
	p, err := s.CreatePackage(ctx, CreatePackageRequest{Name: "update.tar", Size: int64(len(data)), SHA256: receipt.SHA256})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Upload(ctx, p.ID, 0, int64(len(data)), strings.NewReader(string(data))); err != nil {
		t.Fatal(err)
	}
	if err = s.update(ctx, "package", p.ID, func(string) (interface{}, error) { p.Status = "parsing"; p.Offset = int64(len(data)); return p, nil }); err != nil {
		t.Fatal(err)
	}
	restarted := NewService(s.Kube, s.Dynamic, s.Config)
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		rows, e := restarted.ListPackages(ctx)
		if e != nil {
			t.Fatal(e)
		}
		if len(rows) == 1 && rows[0].Status == "ready" {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("the page's list polling never resumed the durable parsing state")
}

// capability_id: rainbond.offline.poll-recovery
func TestListPollingResumesPendingSubmissionExactlyOnce(t *testing.T) {
	s := testService(t)
	ctx := context.Background()
	plan := recoveryPlan(t, s)
	id := newID()
	op := storedOperation{Operation: Operation{ID: id, PackageID: plan.PackageID, Plan: *plan, Action: "platform", Attempt: 1, Status: "pending", Phase: "pending"}}
	if err := s.create(ctx, "operation", id, op); err != nil {
		t.Fatal(err)
	}
	calls := 0
	s.Submit = func(context.Context, *Operation) error { calls++; fakeOperationJob(t, s, id, 1, false); return nil }
	for i := 0; i < 2; i++ {
		if _, err := s.ListOperations(ctx); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 1 {
		t.Fatalf("polling submitted %d executions, want exactly one", calls)
	}
}
