package cnb

import (
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/eapache/channels"
	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/event"
	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.cnb.build-startup-observability
func TestCNBStartupReportsPermissionPreparationAndPreservesExit(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(map[bool]string{false: "success", true: "permission failure"}[fail], func(t *testing.T) {
			dir := t.TempDir()
			chown := "#!/bin/sh\nexit 0\n"
			if fail {
				chown = "#!/bin/sh\nexit 17\n"
			}
			if err := os.WriteFile(filepath.Join(dir, "chown"), []byte(chown), 0755); err != nil {
				t.Fatal(err)
			}
			command := exec.Command("sh", "-c", cnbStartupScript, "--", "sh", "-c", "echo lifecycle-started")
			command.Env = append(os.Environ(), "PATH="+dir+":"+os.Getenv("PATH"))
			output, err := command.CombinedOutput()
			if !strings.Contains(string(output), "Preparing source directory permissions") {
				t.Fatalf("missing startup log: %s", output)
			}
			if fail {
				if err == nil || command.ProcessState.ExitCode() != 17 || strings.Contains(string(output), "lifecycle-started") || !strings.Contains(string(output), "failed") {
					t.Fatalf("permission failure was hidden: %s, %v", output, err)
				}
			} else if err != nil || !strings.Contains(string(output), "Starting CNB lifecycle") || !strings.Contains(string(output), "elapsed") || !strings.Contains(string(output), "lifecycle-started") {
				t.Fatalf("missing stage transition: %s, %v", output, err)
			}
		})
	}
}

// capability_id: rainbond.cnb.build-startup-observability
func TestCNBWaitingRespectsCancellationAndClosedResults(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	result := channels.NewRingChannel(1)
	defer result.Close()
	if err := (&Builder{}).waitingComplete(&build.Request{Ctx: ctx, Logger: event.GetTestLogger()}, result); err != context.Canceled {
		t.Fatalf("cancellation not propagated: %v", err)
	}
	closed := channels.NewRingChannel(1)
	closed.Close()
	if err := (&Builder{}).waitingComplete(&build.Request{Logger: event.GetTestLogger()}, closed); err == nil {
		t.Fatal("closed result channel must not wait for the build timeout")
	}
}

// capability_id: rainbond.cnb.build-startup-observability
func TestCNBJobInheritsCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	ctrl := &mockJobCtrl{execJobFn: func(jobCtx context.Context, _ *corev1.Pod, _ io.Writer, _ *channels.RingChannel) error {
		if jobCtx.Err() != context.Canceled {
			t.Fatal("build pod context detached from the request")
		}
		return jobCtx.Err()
	}}
	err := newTestBuilder(ctrl).runCNBBuildJob(selectedExecution(&build.Request{Ctx: ctx, ServiceID: "svc", DeployVersion: "v1", SourceDir: newNodeDir(t), Lang: code.Nodejs, BuildEnvs: map[string]string{}, Logger: event.GetTestLogger()}), "registry.example/app:v1")
	if err == nil {
		t.Fatal("canceled build must not continue")
	}
}
