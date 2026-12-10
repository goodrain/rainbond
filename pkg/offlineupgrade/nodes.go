package offlineupgrade

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/goodrain/rainbond/pkg/offlinebundle"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/tools/remotecommand"
)

func (s *Service) stageNode(ctx context.Context, op *Operation, node chaosNode, archive, sha, id string) error {
	apiPod, err := s.sourcePod(ctx)
	if err != nil {
		return err
	}
	image, err := s.runnerImage(ctx, apiPod)
	if err != nil {
		return err
	}
	pullSecrets, err := s.registryPullSecrets(ctx, apiPod)
	if err != nil {
		return err
	}
	var hostRoot string
	for _, c := range node.Pod.Spec.Containers {
		for _, m := range c.VolumeMounts {
			if m.MountPath != "/grdata" || m.SubPath != "" {
				continue
			}
			for _, v := range node.Pod.Spec.Volumes {
				if v.Name == m.Name && v.HostPath != nil {
					hostRoot = filepath.Join(v.HostPath.Path, "cnb")
				}
			}
		}
	}
	if hostRoot == "" || !filepath.IsAbs(hostRoot) {
		return fmt.Errorf("build node %s does not expose a supported grdata host mount", node.Name)
	}
	jobName := "rbd-offline-node-" + fingerprint(op.ID + node.Name)[:24] + fmt.Sprintf("-%d", op.Attempt)
	zero := int32(0)
	deadline := int64(30 * 60)
	dirType := corev1.HostPathDirectoryOrCreate
	no := false
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: jobName, Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-operation": op.ID}}, Spec: batchv1.JobSpec{BackoffLimit: &zero, ActiveDeadlineSeconds: &deadline, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{NodeName: node.Name, RestartPolicy: corev1.RestartPolicyNever, AutomountServiceAccountToken: &no, ImagePullSecrets: pullSecrets, Containers: []corev1.Container{{Name: "stage", Image: image, Command: []string{"/run/rainbond-api"}, Args: []string{"offline-upgrade-node", "--wait", id, "--arch", node.Arch, "--sha256", sha}, VolumeMounts: []corev1.VolumeMount{{Name: "cnb", MountPath: "/node-cnb"}}}}, Volumes: []corev1.Volume{{Name: "cnb", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: hostRoot, Type: &dirType}}}}}}}}
	if _, err = s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, job, metav1.CreateOptions{}); err != nil && !apierrors.IsAlreadyExists(err) {
		return err
	}
	var podName string
	if err = waitUntil(ctx, 5*time.Minute, func() (bool, error) {
		pods, e := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "job-name=" + jobName})
		if e != nil {
			return false, e
		}
		for _, p := range pods.Items {
			if p.Status.Phase == corev1.PodFailed {
				return false, fmt.Errorf("node staging pod failed on %s", node.Name)
			}
			if p.Status.Phase == corev1.PodRunning {
				podName = p.Name
				return true, nil
			}
			if p.Status.Phase == corev1.PodSucceeded {
				return true, nil
			}
		}
		return false, nil
	}); err != nil {
		return err
	}
	if podName == "" {
		return nil
	}
	if s.RESTConfig == nil {
		return ErrUnavailable
	}
	request := s.Kube.CoreV1().RESTClient().Post().Resource("pods").Name(podName).Namespace(s.Config.Namespace).SubResource("exec").VersionedParams(&corev1.PodExecOptions{Container: "stage", Command: []string{"/run/rainbond-api", "offline-upgrade-node", "--extract", id, "--arch", node.Arch, "--sha256", sha}, Stdin: true, Stdout: true, Stderr: true}, scheme.ParameterCodec)
	executor, err := remotecommand.NewSPDYExecutor(s.RESTConfig, "POST", request.URL())
	if err != nil {
		return err
	}
	f, err := os.Open(archive)
	if err != nil {
		return err
	}
	defer f.Close()
	// Package bytes stream over the authenticated Kubernetes exec channel; no public HTTP server or SSH credentials.
	var diagnostics boundedDiagnostics
	if err = executor.StreamWithContext(ctx, remotecommand.StreamOptions{Stdin: f, Stdout: io.Discard, Stderr: &diagnostics}); err != nil {
		return fmt.Errorf("dependency staging failed on %s: %w (%s)", node.Name, err, diagnostics.String())
	}
	return waitUntil(ctx, 5*time.Minute, func() (bool, error) {
		j, e := s.Kube.BatchV1().Jobs(s.Config.Namespace).Get(ctx, jobName, metav1.GetOptions{})
		if e != nil {
			return false, e
		}
		if j.Status.Failed > 0 {
			return false, fmt.Errorf("node staging failed on %s", node.Name)
		}
		return j.Status.Succeeded == 1, nil
	})
}
func runNodeCommand(args []string) error {
	return runNodeCommandWithIO(context.Background(), "/node-cnb", os.Stdin, args)
}

// runNodeCommandWithIO keeps the production command's fixed mount/stdin defaults
// while allowing real filesystem and cancellation tests without host mounts.
func runNodeCommandWithIO(parentCtx context.Context, root string, input io.Reader, args []string) error {
	if !filepath.IsAbs(root) || input == nil {
		return ErrInvalid
	}
	ctx, cancel := context.WithTimeout(parentCtx, 25*time.Minute)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return err
	}
	flags := flag.NewFlagSet("offline-upgrade-node", flag.ContinueOnError)
	wait := flags.String("wait", "", "snapshot to await")
	verify := flags.String("verify", "", "retained snapshot to verify without mutation")
	extract := flags.String("extract", "", "snapshot to stage")
	arch := flags.String("arch", "", "node architecture")
	sum := flags.String("sha256", "", "verified dependency archive digest")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if *arch != "amd64" && *arch != "arm64" {
		return ErrInvalid
	}
	modes := 0
	for _, value := range []string{*wait, *extract, *verify} {
		if value != "" {
			modes++
		}
	}
	if modes != 1 {
		return ErrInvalid
	}
	if *verify != "" {
		return verifyNodeDependencies(root, *verify, *arch, *sum)
	}
	id := *wait
	if id == "" {
		id = *extract
	}
	if !shaPattern.MatchString(id) {
		return ErrInvalid
	}
	marker := filepath.Join(root, ".ready-"+id+"-"+*arch)
	if *wait != "" {
		if !shaPattern.MatchString(*sum) {
			return ErrInvalid
		}
		return waitUntil(ctx, 24*time.Minute, func() (bool, error) {
			data, err := os.ReadFile(marker)
			if os.IsNotExist(err) {
				return false, nil
			}
			return err == nil && strings.TrimSpace(string(data)) == *sum, err
		})
	}
	if !shaPattern.MatchString(*sum) {
		return ErrInvalid
	}
	parent := filepath.Join(root, "releases", id)
	target := filepath.Join(parent, *arch)
	if data, err := os.ReadFile(filepath.Join(target, ".offline-sha256")); err == nil && strings.TrimSpace(string(data)) == *sum {
		return os.WriteFile(marker, []byte(*sum), 0600)
	}
	if err := os.MkdirAll(parent, 0755); err != nil {
		return err
	}
	f, err := os.CreateTemp("", "offline-dependencies-*.tar.gz")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	hash := sha256.New()
	n, err := io.Copy(io.MultiWriter(f, hash), io.LimitReader(nodeArchiveInput{ctx: ctx, reader: input}, MaxPackageBytes+1))
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil || n > MaxPackageBytes || hex.EncodeToString(hash.Sum(nil)) != *sum {
		return fmt.Errorf("dependency stream digest mismatch")
	}
	stage := filepath.Join(parent, "."+*arch+"-"+newID())
	defer os.RemoveAll(stage)
	available, err := freeBytes(root)
	if err != nil || available < freeSpaceReserve {
		return fmt.Errorf("insufficient node space for verified dependencies")
	}
	if err = offlinebundle.ExtractTar(ctx, f.Name(), stage, offlinebundle.Limits{MaxExpandedBytes: int64(available - freeSpaceReserve)}); err != nil {
		return err
	}
	if err = makeDependenciesReadable(stage); err != nil {
		return err
	}
	if err = writeDependencyInventory(stage, *sum); err != nil {
		return err
	}
	if err = os.WriteFile(filepath.Join(stage, ".offline-sha256"), []byte(*sum), 0644); err != nil {
		return err
	}
	if err = os.Rename(stage, target); err != nil {
		return fmt.Errorf("commit immutable dependency directory: %w", err)
	}
	return os.WriteFile(marker, []byte(*sum), 0600)
}

type nodeArchiveInput struct {
	ctx    context.Context
	reader io.Reader
}

func (r nodeArchiveInput) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	return r.reader.Read(p)
}

type boundedDiagnostics struct{ bytes.Buffer }

func (b *boundedDiagnostics) Write(p []byte) (int, error) {
	n := len(p)
	remaining := 4096 - b.Len()
	if remaining > 0 {
		if len(p) > remaining {
			p = p[:remaining]
		}
		_, _ = b.Buffer.Write(p)
	}
	return n, nil
}

func makeDependenciesReadable(root string) error {
	return filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("dependency link is not allowed")
		}
		mode := os.FileMode(0644)
		if entry.IsDir() {
			mode = 0755
		}
		return os.Chmod(path, mode)
	})
}
