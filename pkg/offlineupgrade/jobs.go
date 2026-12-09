package offlineupgrade

import (
	"context"
	"fmt"
	"os"
	"strings"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func (s *Service) sourcePod(ctx context.Context) (*corev1.Pod, error) {
	if s.Config.PodName != "" {
		return s.Kube.CoreV1().Pods(s.Config.Namespace).Get(ctx, s.Config.PodName, metav1.GetOptions{})
	}
	rows, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-api"})
	if err != nil {
		return nil, err
	}
	for i := range rows.Items {
		if rows.Items[i].Status.Phase == corev1.PodRunning {
			return &rows.Items[i], nil
		}
	}
	return nil, fmt.Errorf("running API pod unavailable")
}
func (s *Service) submitJob(ctx context.Context, op *Operation) error {
	pod, err := s.sourcePod(ctx)
	if err != nil {
		return err
	}
	image, err := s.runnerImage(ctx, pod)
	if err != nil {
		return err
	}
	if s.Config.Claim == "" {
		return fmt.Errorf("%w: persistent package claim is required", ErrUnavailable)
	}
	pullSecrets, err := s.registryPullSecrets(ctx, pod)
	if err != nil {
		return err
	}
	name := fmt.Sprintf("rbd-offline-%s-%d", op.ID, op.Attempt)
	if s.jobExists(ctx, name) {
		return nil
	}
	backoff := int32(2)
	ttl := int32(7 * 24 * 3600)
	deadline := int64(3 * 3600)
	env := []corev1.EnvVar{{Name: "OFFLINE_UPGRADE_ROOT", Value: s.Config.Root}, {Name: "OFFLINE_UPGRADE_PVC", Value: s.Config.Claim}, {Name: "RBD_NAMESPACE", Value: s.Config.Namespace}, {Name: "RELEASE_DESC", Value: s.Config.PlatformVersion}, {Name: "OFFLINE_UPGRADE_REGISTRY", Value: s.Config.Registry}, {Name: "POD_NAME", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"}}}}
	if ca := os.Getenv("OFFLINE_UPGRADE_REGISTRY_CA"); ca != "" {
		env = append(env, corev1.EnvVar{Name: "OFFLINE_UPGRADE_REGISTRY_CA", Value: ca})
	}
	if fixed := os.Getenv("OFFLINE_UPGRADE_RUNNER_IMAGE"); fixed != "" {
		env = append(env, corev1.EnvVar{Name: "OFFLINE_UPGRADE_RUNNER_IMAGE", Value: fixed})
	}
	// Registry auth is resolved from observed imagePullSecrets in the job; raw secret values are never copied to metadata or task arguments.
	volumes := []corev1.Volume{{Name: "offline-packages", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: s.Config.Claim}}}}
	mounts := []corev1.VolumeMount{{Name: "offline-packages", MountPath: s.Config.Root}}
	caPath := os.Getenv("OFFLINE_UPGRADE_REGISTRY_CA")
	for _, v := range pod.Spec.Volumes {
		if v.Secret == nil {
			continue
		}
		for _, m := range pod.Spec.Containers[0].VolumeMounts {
			if caPath != "" && m.Name == v.Name && (caPath == m.MountPath || strings.HasPrefix(caPath, strings.TrimSuffix(m.MountPath, "/")+"/")) {
				volumes = append(volumes, *v.DeepCopy())
				mounts = append(mounts, m)
			}
		}
	}
	aliases, err := s.hostAliases(ctx)
	if err != nil {
		return err
	}
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-operation": op.ID}}, Spec: batchv1.JobSpec{BackoffLimit: &backoff, TTLSecondsAfterFinished: &ttl, ActiveDeadlineSeconds: &deadline, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{NodeName: pod.Spec.NodeName, HostAliases: aliases, ServiceAccountName: pod.Spec.ServiceAccountName, ImagePullSecrets: pullSecrets, RestartPolicy: corev1.RestartPolicyNever, Containers: []corev1.Container{{Name: "upgrade", Image: image, ImagePullPolicy: corev1.PullIfNotPresent, Command: []string{"/run/rainbond-api"}, Args: []string{"offline-upgrade", "--operation", op.ID, "--attempt", fmt.Sprint(op.Attempt)}, Env: env, VolumeMounts: mounts}}, Volumes: volumes}}}}
	_, err = s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, job, metav1.CreateOptions{})
	if apierrors.IsAlreadyExists(err) {
		return nil
	}
	return err
}
func configFromEnvironment() Config {
	namespace := os.Getenv("RBD_NAMESPACE")
	if namespace == "" {
		namespace = "rbd-system"
	}
	root := os.Getenv("OFFLINE_UPGRADE_ROOT")
	if root == "" {
		root = "/offline-upgrades"
	}
	claim := os.Getenv("OFFLINE_UPGRADE_PVC")
	registry := os.Getenv("OFFLINE_UPGRADE_REGISTRY")
	if registry == "" {
		registry = os.Getenv("BUILD_IMAGE_REPOSTORY_DOMAIN")
	}
	if registry == "" {
		registry = "goodrain.me"
	}
	version := strings.TrimSpace(os.Getenv("RELEASE_DESC"))
	return Config{Namespace: namespace, Root: root, Claim: claim, Registry: registry, PlatformVersion: version, PodName: os.Getenv("POD_NAME")}
}

// ConfigFromEnvironment returns the installed offline-upgrade storage settings.
func ConfigFromEnvironment() Config { return configFromEnvironment() }
