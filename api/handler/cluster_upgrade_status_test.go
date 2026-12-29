package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/stretchr/testify/require"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	runtimefake "sigs.k8s.io/controller-runtime/pkg/client/fake"
)

const upgradeTarget = "registry.local/rbd-api:v6.13.0"

func upgradeOwner(kind, name, uid string) metav1.OwnerReference {
	controller := true
	return metav1.OwnerReference{APIVersion: "apps/v1", Kind: kind, Name: name, UID: types.UID(uid), Controller: &controller}
}

type upgradeStatusFixture struct {
	action     *clusterAction
	deployment *appsv1.Deployment
	replicaSet *appsv1.ReplicaSet
	pods       []*corev1.Pod
	component  *operator.RbdComponent
	failPath   string
	daemonSet  *appsv1.DaemonSet
}

func newUpgradeStatusFixture() *upgradeStatusFixture {
	replicas := int32(1)
	deployment := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: ComponentRBDAPI, Namespace: "rbd-system", UID: "deployment", Generation: 2},
		Spec:       appsv1.DeploymentSpec{Replicas: &replicas, Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"component": ComponentRBDAPI}}, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: ComponentRBDAPI, Image: upgradeTarget}}}}},
		Status:     appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1, AvailableReplicas: 1},
	}
	rs := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: "api-new", Namespace: "rbd-system", UID: "replicaset", OwnerReferences: []metav1.OwnerReference{upgradeOwner("Deployment", ComponentRBDAPI, "deployment")}}}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "api-new-pod", Namespace: "rbd-system", UID: "pod", Labels: map[string]string{"component": ComponentRBDAPI}, OwnerReferences: []metav1.OwnerReference{upgradeOwner("ReplicaSet", rs.Name, string(rs.UID))}},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: ComponentRBDAPI, Image: upgradeTarget}}},
		Status:     corev1.PodStatus{Phase: corev1.PodRunning, Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}, ContainerStatuses: []corev1.ContainerStatus{{Name: ComponentRBDAPI, Image: upgradeTarget, ImageID: "containerd://sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", ContainerID: "containerd://dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd", Ready: true, State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{}}}}},
	}
	return &upgradeStatusFixture{deployment: deployment, replicaSet: rs, pods: []*corev1.Pod{pod}, component: &operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: ComponentRBDAPI, Namespace: "rbd-system"}, Spec: operator.RbdComponentSpec{Image: upgradeTarget}}}
}

func (f *upgradeStatusFixture) build(t *testing.T) *clusterAction {
	t.Helper()
	scheme := runtime.NewScheme()
	require.NoError(t, operator.AddToScheme(scheme))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if f.failPath != "" && r.URL.Path == f.failPath {
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(metav1.Status{TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"}, Status: "Failure", Message: "forbidden", Reason: metav1.StatusReasonForbidden, Code: 403})
			return
		}
		var result interface{}
		switch r.URL.Path {
		case "/apis/apps/v1/namespaces/rbd-system/deployments/" + ComponentRBDAPI:
			result = f.deployment
		case "/apis/apps/v1/namespaces/rbd-system/replicasets/" + f.replicaSet.Name:
			result = f.replicaSet
		case "/apis/apps/v1/namespaces/rbd-system/daemonsets/" + ComponentRBDChaos:
			result = f.daemonSet
		case "/api/v1/namespaces/rbd-system/pods":
			pods := corev1.PodList{Items: []corev1.Pod{}}
			for _, pod := range f.pods {
				pods.Items = append(pods.Items, *pod)
			}
			result = pods
		default:
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(metav1.Status{TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"}, Status: "Failure", Message: "not found", Reason: metav1.StatusReasonNotFound, Code: 404})
			return
		}
		_ = json.NewEncoder(w).Encode(result)
	}))
	t.Cleanup(server.Close)
	clientset, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	require.NoError(t, err)
	f.action = &clusterAction{namespace: "rbd-system", clientset: clientset, client: runtimefake.NewClientBuilder().WithScheme(scheme).WithObjects(f.component).Build()}
	return f.action
}

// capability_id: rainbond.upgrade.target-rollout-status
func TestUpgradeDeploymentStatusRequiresTargetRollout(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*upgradeStatusFixture)
		want   string
	}{
		{name: "ready target completed", want: "Completed"},
		{name: "operator reconcile delayed", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Spec.Template.Spec.Containers[0].Image = "registry.local/rbd-api:v6.12.0"
		}, want: "Upgrading"},
		{name: "unobserved generation", mutate: func(f *upgradeStatusFixture) { f.deployment.Status.ObservedGeneration = 1 }, want: "Upgrading"},
		{name: "old healthy pod", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Spec.Containers[0].Image = "registry.local/rbd-api:v6.12.0"
			f.pods[0].Status.ContainerStatuses[0].Image = "registry.local/rbd-api:v6.12.0"
		}, want: "Upgrading"},
		{name: "old version crashloop waits for replacement", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Spec.Containers[0].Image = "registry.local/rbd-api:v6.12.0"
			f.pods[0].Status.ContainerStatuses[0].Image = "registry.local/rbd-api:v6.12.0"
			f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}}
		}, want: "Upgrading"},
		{name: "old version termination waits for replacement", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Spec.Containers[0].Image = "registry.local/rbd-api:v6.12.0"
			f.pods[0].Status.ContainerStatuses[0].Image = "registry.local/rbd-api:v6.12.0"
			f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1}}
		}, want: "Upgrading"},
		{name: "no pods", mutate: func(f *upgradeStatusFixture) { f.pods = nil }, want: "Upgrading"},
		{name: "zero desired", mutate: func(f *upgradeStatusFixture) {
			*f.deployment.Spec.Replicas = 0
			f.deployment.Status = appsv1.DeploymentStatus{ObservedGeneration: 2}
		}, want: "Upgrading"},
		{name: "missing replica count", mutate: func(f *upgradeStatusFixture) { f.deployment.Spec.Replicas = nil }, want: "Upgrading"},
		{name: "missing image ID", mutate: func(f *upgradeStatusFixture) { f.pods[0].Status.ContainerStatuses[0].ImageID = "" }, want: "Upgrading"},
		{name: "not ready", mutate: func(f *upgradeStatusFixture) { f.pods[0].Status.ContainerStatuses[0].Ready = false }, want: "Upgrading"},
		{name: "unavailable", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Status.AvailableReplicas = 0
			f.deployment.Status.UnavailableReplicas = 1
		}, want: "Upgrading"},
		{name: "deadline exceeded", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Status.Conditions = []appsv1.DeploymentCondition{{Type: appsv1.DeploymentProgressing, Status: corev1.ConditionFalse, Reason: "ProgressDeadlineExceeded"}}
		}, want: "Failed"},
		{name: "previous generation deadline exceeded", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Generation = 3
			f.deployment.Status.Conditions = []appsv1.DeploymentCondition{{Type: appsv1.DeploymentProgressing, Status: corev1.ConditionFalse, Reason: "ProgressDeadlineExceeded", Message: "previous rollout failed"}}
		}, want: "Upgrading"},
		{name: "replica failure", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Status.Conditions = []appsv1.DeploymentCondition{{Type: appsv1.DeploymentReplicaFailure, Status: corev1.ConditionTrue, Reason: "FailedCreate"}}
		}, want: "Failed"},
		{name: "previous generation replica failure", mutate: func(f *upgradeStatusFixture) {
			f.deployment.Generation = 3
			f.deployment.Status.Conditions = []appsv1.DeploymentCondition{{Type: appsv1.DeploymentReplicaFailure, Status: corev1.ConditionTrue, Reason: "FailedCreate", Message: "previous rollout failed"}}
		}, want: "Upgrading"},
		{name: "image pull failure", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff", Message: "image unavailable"}}
		}, want: "Failed"},
		{name: "target pull failure before runtime image exists", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Status.ContainerStatuses[0].Image = ""
			f.pods[0].Status.ContainerStatuses[0].ImageID = ""
			f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ErrImagePull"}}
		}, want: "Failed"},
		{name: "foreign pod", mutate: func(f *upgradeStatusFixture) { f.pods[0].OwnerReferences = nil }, want: "Upgrading"},
		{name: "old RS same label", mutate: func(f *upgradeStatusFixture) { f.replicaSet.OwnerReferences[0].UID = "unrelated" }, want: "Upgrading"},
		{name: "pod terminating", mutate: func(f *upgradeStatusFixture) {
			now := metav1.Now()
			f.pods[0].DeletionTimestamp = &now
			f.pods[0].Finalizers = []string{"test"}
		}, want: "Upgrading"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f := newUpgradeStatusFixture()
			if tt.mutate != nil {
				tt.mutate(f)
			}
			action := f.build(t)
			got, err := action.checkDeploymentStatus(ComponentRBDAPI)
			require.NoError(t, err)
			require.Equal(t, tt.want, got.Status)
			if f.deployment.Status.ObservedGeneration < f.deployment.Generation && tt.want == "Upgrading" {
				require.Contains(t, got.Message, "observe the current generation")
			}
			if tt.want != "Completed" {
				require.Less(t, got.Progress, int64(100))
				require.NotEmpty(t, got.Message)
			}
		})
	}
}

// capability_id: rainbond.upgrade.target-rollout-status
func TestUpgradeDeploymentStatusDoesNotHideAPIFailure(t *testing.T) {
	f := newUpgradeStatusFixture()
	f.failPath = "/apis/apps/v1/namespaces/rbd-system/deployments/" + ComponentRBDAPI
	action := f.build(t)
	_, err := action.checkDeploymentStatus(ComponentRBDAPI)
	require.ErrorContains(t, err, "forbidden")
}

// capability_id: rainbond.upgrade.target-rollout-status
func TestUpgradeStatusBindsRequestedTargets(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*upgradeStatusFixture)
		target string
		want   string
	}{
		{name: "accepted target", target: upgradeTarget, want: "Completed"},
		{name: "failed CR patch old pods healthy", target: "registry.local/rbd-api:v6.14.0", want: "Failed"},
		{name: "CR no longer matches target", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) { f.component.Spec.Image = "registry.local/rbd-api:v6.12.0" }, want: "Failed"},
		{name: "CR mismatch still fails before current generation observed", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) {
			f.component.Spec.Image = "registry.local/rbd-api:v6.12.0"
			f.deployment.Generation = 3
		}, want: "Failed"},
		{name: "mixed versions", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) {
			old := f.pods[0].DeepCopy()
			old.Name = "api-old-pod"
			old.Spec.Containers[0].Image = "registry.local/rbd-api:v6.12.0"
			old.Status.ContainerStatuses[0].Image = old.Spec.Containers[0].Image
			f.pods = append(f.pods, old)
			*f.deployment.Spec.Replicas = 2
			f.deployment.Status.Replicas = 2
			f.deployment.Status.ReadyReplicas = 2
			f.deployment.Status.UpdatedReplicas = 2
			f.deployment.Status.AvailableReplicas = 2
		}, want: "Upgrading"},
		{name: "sidecar does not change target", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) {
			sidecar := corev1.Container{Name: "sidecar", Image: "registry.local/proxy:v1"}
			f.deployment.Spec.Template.Spec.Containers = append(f.deployment.Spec.Template.Spec.Containers, sidecar)
			f.pods[0].Spec.Containers = append(f.pods[0].Spec.Containers, sidecar)
		}, want: "Completed"},
		{name: "runtime still reports old image", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Status.ContainerStatuses[0].Image = "registry.local/rbd-api:v6.12.0"
		}, want: "Upgrading"},
		{name: "pod list forbidden", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) { f.failPath = "/api/v1/namespaces/rbd-system/pods" }, want: "Failed"},
		{name: "RS read forbidden", target: upgradeTarget, mutate: func(f *upgradeStatusFixture) {
			f.failPath = "/apis/apps/v1/namespaces/rbd-system/replicasets/" + f.replicaSet.Name
		}, want: "Failed"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f := newUpgradeStatusFixture()
			if tt.mutate != nil {
				tt.mutate(f)
			}
			action := f.build(t)
			got, err := action.ListUpgradeStatus(map[string]string{ComponentRBDAPI: tt.target})
			require.NoError(t, err)
			require.Len(t, got, 1)
			require.Equal(t, ComponentRBDAPI, got[0].Name)
			require.Equal(t, tt.want, got[0].Status)
			require.Equal(t, tt.target, got[0].TargetImage)
			if tt.want == "Completed" {
				require.Equal(t, int64(2), got[0].Generation)
				require.Equal(t, int64(2), got[0].ObservedGeneration)
				require.Len(t, got[0].PodImages, 1)
				require.Equal(t, upgradeTarget, got[0].PodImages[0].Image)
				require.NotEmpty(t, got[0].PodImages[0].ImageID)
			} else {
				require.NotEmpty(t, got[0].Message)
				require.Less(t, got[0].Progress, int64(100))
			}
		})
	}
	t.Run("requested optional component missing is a failure", func(t *testing.T) {
		got, err := newUpgradeStatusFixture().build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPPUI: "registry.local/ui:v6.13.0"})
		require.NoError(t, err)
		require.Len(t, got, 1)
		require.Equal(t, "Failed", got[0].Status)
	})
	t.Run("legacy missing required components are visible", func(t *testing.T) {
		got, err := newUpgradeStatusFixture().build(t).ListUpgradeStatus()
		require.NoError(t, err)
		byName := map[string]string{}
		for _, status := range got {
			byName[status.Name] = status.Status
		}
		require.Equal(t, "Failed", byName[ComponentRBDWorker])
		require.Equal(t, "Failed", byName[ComponentRainbondOperator])
		require.Equal(t, "Completed", byName[ComponentRBDAPI])
		_, optional := byName[ComponentRBDAPPUI]
		require.False(t, optional)
	})
}

func newUpgradeDaemonSetFixture() *upgradeStatusFixture {
	f := newUpgradeStatusFixture()
	f.component.Name = ComponentRBDChaos
	f.component.Spec.Image = "registry.local/rbd-chaos:v6.13.0"
	f.daemonSet = &appsv1.DaemonSet{ObjectMeta: metav1.ObjectMeta{Name: ComponentRBDChaos, Namespace: "rbd-system", UID: "daemonset", Generation: 3}, Spec: appsv1.DaemonSetSpec{Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"component": ComponentRBDChaos}}, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: ComponentRBDChaos, Image: f.component.Spec.Image}}}}}, Status: appsv1.DaemonSetStatus{ObservedGeneration: 3, CurrentNumberScheduled: 1, DesiredNumberScheduled: 1, UpdatedNumberScheduled: 1, NumberReady: 1, NumberAvailable: 1}}
	f.pods[0].Name = "chaos-new"
	f.pods[0].Labels = map[string]string{"component": ComponentRBDChaos}
	f.pods[0].OwnerReferences = []metav1.OwnerReference{upgradeOwner("DaemonSet", ComponentRBDChaos, "daemonset")}
	f.pods[0].Spec.Containers = f.daemonSet.Spec.Template.Spec.Containers
	f.pods[0].Status.ContainerStatuses[0].Name = ComponentRBDChaos
	f.pods[0].Status.ContainerStatuses[0].Image = f.component.Spec.Image
	return f
}

// capability_id: rainbond.upgrade.target-rollout-status
func TestUpgradeDaemonSetStatusRequiresTargetRollout(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*upgradeStatusFixture)
		want   string
	}{
		{name: "complete", want: "Completed"},
		{name: "old healthy pod", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Spec.Containers = []corev1.Container{{Name: ComponentRBDChaos, Image: "registry.local/rbd-chaos:v6.12.0"}}
			f.pods[0].Status.ContainerStatuses[0].Image = "registry.local/rbd-chaos:v6.12.0"
		}, want: "Upgrading"},
		{name: "operator delay", mutate: func(f *upgradeStatusFixture) {
			f.daemonSet.Spec.Template.Spec.Containers = []corev1.Container{{Name: ComponentRBDChaos, Image: "registry.local/rbd-chaos:v6.12.0"}}
		}, want: "Upgrading"},
		{name: "unobserved generation", mutate: func(f *upgradeStatusFixture) { f.daemonSet.Status.ObservedGeneration = 2 }, want: "Upgrading"},
		{name: "no scheduled nodes", mutate: func(f *upgradeStatusFixture) { f.daemonSet.Status = appsv1.DaemonSetStatus{ObservedGeneration: 3} }, want: "Upgrading"},
		{name: "not all ready", mutate: func(f *upgradeStatusFixture) { f.daemonSet.Status.NumberReady = 0 }, want: "Upgrading"},
		{name: "foreign owner", mutate: func(f *upgradeStatusFixture) { f.pods[0].OwnerReferences[0].UID = "unrelated" }, want: "Upgrading"},
		{name: "runtime failure", mutate: func(f *upgradeStatusFixture) {
			f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1}}
		}, want: "Failed"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f := newUpgradeDaemonSetFixture()
			if tt.mutate != nil {
				tt.mutate(f)
			}
			action := f.build(t)
			got, err := action.checkDaemonSetStatus(ComponentRBDChaos, f.component.Spec.Image)
			require.NoError(t, err)
			require.Equal(t, tt.want, got.Status)
			require.Equal(t, f.component.Spec.Image, got.TargetImage)
			if tt.want != "Completed" {
				require.Less(t, got.Progress, int64(100))
				require.NotEmpty(t, got.Message)
			}
		})
	}
}

// capability_id: rainbond.upgrade.target-rollout-status
func TestUpgradeRuntimeImageEvidence(t *testing.T) {
	digest := "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	target := "registry.local/rbd-api@" + digest
	f := newUpgradeStatusFixture()
	pod := f.pods[0]
	pod.Spec.Containers[0].Image = target
	pod.Status.ContainerStatuses[0].Image = target
	pod.Status.ContainerStatuses[0].ImageID = "containerd://sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	// Index and child/config digests differ for legitimate multi-architecture pulls.
	ready, _, failed, evidence := upgradePodImage(*pod, ComponentRBDAPI, target)
	require.True(t, ready)
	require.False(t, failed)
	require.NotEmpty(t, evidence.ImageID)
	pod.Status.ContainerStatuses[0].Image = "registry.local/rbd-api@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
	ready, message, failed, _ := upgradePodImage(*pod, ComponentRBDAPI, target)
	require.False(t, ready)
	require.False(t, failed)
	require.Contains(t, message, "target image")
	require.True(t, upgradeImagesMatch("registry.local/rbd-api:v6.13.0@"+digest, target))
	require.True(t, upgradeImagesMatch("docker.io/library/nginx:1.28", "nginx:1.28"))
	require.False(t, upgradeImagesMatch("nginx:1.27", "nginx:1.28"))
}

// capability_id: rainbond.upgrade.desired-image-read-failure
func TestUpgradeStatusCannotCompleteWithoutDesiredImage(t *testing.T) {
	t.Run("desired image read failed", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		action := f.build(t)
		require.NoError(t, action.client.Delete(context.Background(), f.component))
		statuses, err := action.ListUpgradeStatus(map[string]string{ComponentRBDAPI: upgradeTarget})
		require.NoError(t, err)
		require.Len(t, statuses, 1)
		require.Equal(t, "Failed", statuses[0].Status)
		require.Contains(t, statuses[0].Message, "desired image")
	})
	t.Run("desired image absent", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.component.Spec.Image = ""
		_, err := f.build(t).checkDeploymentStatus(ComponentRBDAPI)
		require.ErrorContains(t, err, "no desired image")
	})
	t.Run("pod lookup error preserves rollout evidence", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.failPath = "/api/v1/namespaces/rbd-system/pods"
		statuses, err := f.build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPI: upgradeTarget})
		require.NoError(t, err)
		require.Equal(t, "Failed", statuses[0].Status)
		require.Equal(t, int64(2), statuses[0].Generation)
		require.Equal(t, int64(2), statuses[0].ObservedGeneration)
	})
}

func TestUpgradeStatusDiagnosticsCaptureReasonsAndRedactSecrets(t *testing.T) {
	t.Run("ImagePullBackOff includes sanitized message", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.pods[0].Status.ContainerStatuses[0].Ready = false
		f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{
				Reason:  "ImagePullBackOff",
				Message: "Back-off pulling image https://user:secret@registry.local/rbd-api:v6.13.0",
			},
		}
		statuses, err := f.build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPI: upgradeTarget})
		require.NoError(t, err)
		require.Equal(t, "Failed", statuses[0].Status)
		require.Contains(t, statuses[0].Message, "ImagePullBackOff")
		require.Contains(t, statuses[0].Message, "https://***@registry.local/rbd-api:v6.13.0")
		require.NotContains(t, statuses[0].Message, "secret")
	})

	t.Run("CrashLoopBackOff surfaces last exit OOMKilled", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.pods[0].Status.ContainerStatuses[0].Ready = false
		f.pods[0].Status.ContainerStatuses[0].State = corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"},
		}
		f.pods[0].Status.ContainerStatuses[0].LastTerminationState = corev1.ContainerState{
			Terminated: &corev1.ContainerStateTerminated{ExitCode: 137, Reason: "OOMKilled"},
		}
		statuses, err := f.build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPI: upgradeTarget})
		require.NoError(t, err)
		require.Equal(t, "Failed", statuses[0].Status)
		require.Contains(t, statuses[0].Message, "CrashLoopBackOff")
		require.Contains(t, statuses[0].Message, "OOMKilled")
		require.Contains(t, statuses[0].Message, "137")
	})

	t.Run("Pending unschedulable pod surfaces scheduling message without premature Failed", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.deployment.Status.ReadyReplicas = 0
		f.deployment.Status.AvailableReplicas = 0
		f.deployment.Status.UnavailableReplicas = 1
		f.pods[0].Status.Phase = corev1.PodPending
		f.pods[0].Status.ContainerStatuses = nil
		f.pods[0].Status.Conditions = []corev1.PodCondition{
			{Type: corev1.PodScheduled, Status: corev1.ConditionFalse, Reason: corev1.PodReasonUnschedulable, Message: "0/1 nodes are available: 1 Insufficient memory."},
		}
		statuses, err := f.build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPI: upgradeTarget})
		require.NoError(t, err)
		require.Equal(t, "Upgrading", statuses[0].Status)
		require.Contains(t, statuses[0].Message, "Insufficient memory")
	})

	t.Run("planning query with new target still reports pre-upgrade current_image before CR patch", func(t *testing.T) {
		f := newUpgradeStatusFixture()
		f.component.Spec.Image = "registry.local/rbd-api:v6.13.1"
		f.deployment.Spec.Template.Spec.Containers[0].Image = "registry.local/rbd-api:v6.13.1"
		statuses, err := f.build(t).ListUpgradeStatus(map[string]string{ComponentRBDAPI: "registry.local/rbd-api:v6.13.2"})
		require.NoError(t, err)
		require.Len(t, statuses, 1)
		require.Equal(t, "registry.local/rbd-api:v6.13.2", statuses[0].TargetImage)
		require.Equal(t, "registry.local/rbd-api:v6.13.1", statuses[0].CurrentImage)
		require.Equal(t, "Failed", statuses[0].Status)
	})
}
