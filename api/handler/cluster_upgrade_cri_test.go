package handler

import (
	"context"
	"fmt"
	"testing"

	"github.com/stretchr/testify/require"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
)

const (
	criWorkerRepository   = "registry.local/goodrain/rbd-worker"
	criManifestA          = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	criConfigB            = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	criChildC             = "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
	criContainerID        = "containerd://dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
	criWorkerPinnedTarget = criWorkerRepository + ":zqh-codex@" + criManifestA
)

func criWorkerFixture(specImage, runtimeImage, imageID string) *upgradePlanningFixture {
	f := newUpgradePlanningFixture()
	f.addInstallation("rbd-system", false)
	f.crs[types.NamespacedName{Namespace: "rbd-system", Name: ComponentRBDWorker}].Spec.Image = specImage
	f.objects[planningWorkloadPath("rbd-system", ComponentRBDWorker)].(*appsv1.Deployment).Spec.Template.Spec.Containers[0].Image = specImage
	// The original fixture shares template and Pod spec slices. Detach this Pod
	// so old-Pod regressions cannot accidentally change the workload template.
	for i := range f.pods["rbd-system"] {
		if f.pods["rbd-system"][i].Spec.Containers[0].Name != ComponentRBDWorker {
			continue
		}
		pod := f.pods["rbd-system"][i].DeepCopy()
		pod.Spec.Containers[0].Image = specImage
		pod.Status.ContainerStatuses[0].Image = runtimeImage
		pod.Status.ContainerStatuses[0].ImageID = imageID
		pod.Status.ContainerStatuses[0].ContainerID = criContainerID
		f.pods["rbd-system"][i] = *pod
	}
	return f
}

func criWorkerPod(f *upgradePlanningFixture) *corev1.Pod {
	for i := range f.pods["rbd-system"] {
		if f.pods["rbd-system"][i].Spec.Containers[0].Name == ComponentRBDWorker {
			return &f.pods["rbd-system"][i]
		}
	}
	panic("Worker Pod missing from CRI fixture")
}

// capability_id: rainbond.upgrade.cri-runtime-image-evidence
func TestUpgradePodImageCRIDigestEvidence(t *testing.T) {
	for _, test := range []struct {
		name, target, runtimeImage, imageID string
		mutate                              func(*corev1.Pod)
		ready                               bool
	}{
		{name: "bare config image with named target manifest ID", target: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criManifestA, ready: true},
		{name: "docker pullable named target manifest ID", target: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: "docker-pullable://" + criWorkerRepository + "@" + criManifestA, ready: true},
		{name: "named runtime index with named child manifest ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criChildC, ready: true},
		{name: "named runtime index with containerd config ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: "containerd://" + criConfigB, ready: true},
		{name: "named runtime index with bare config ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criConfigB, ready: true},
		{name: "child digest cannot prove requested index", target: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criChildC},
		{name: "bare runtime cannot prove requested mutable tag", target: criWorkerRepository + ":zqh-codex", runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criManifestA},
		{name: "explicit old runtime ref contradicts target", target: criWorkerPinnedTarget, runtimeImage: criWorkerRepository + ":old@" + criChildC, imageID: criWorkerRepository + "@" + criManifestA},
		{name: "wrong repository ID cannot resolve bare runtime", target: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: "registry.local/other/rbd-worker@" + criManifestA},
		{name: "wrong repository ID contradicts named runtime", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: "registry.local/other/rbd-worker@" + criManifestA},
		{name: "bare ID cannot associate bare runtime with target repository", target: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criManifestA},
		{name: "malformed bare runtime digest", target: criWorkerPinnedTarget, runtimeImage: "sha256:not-a-digest", imageID: criWorkerRepository + "@" + criManifestA},
		{name: "missing image ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget},
		{name: "unknown image ID format", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: "unknown://" + criConfigB},
		{name: "malformed image ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: "unresolved"},
		{name: "missing container ID", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) { p.Status.ContainerStatuses[0].ContainerID = "" }},
		{name: "not running", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ContainerCreating"}}
		}},
		{name: "completed container is not running", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 0}}
		}},
		{name: "running and waiting state conflict", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State.Waiting = &corev1.ContainerStateWaiting{Reason: "ContainerCreating"}
		}},
		{name: "running and terminated state conflict", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State.Terminated = &corev1.ContainerStateTerminated{ExitCode: 0}
		}},
		{name: "container not ready", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) { p.Status.ContainerStatuses[0].Ready = false }},
		{name: "Pod not ready", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) { p.Status.Conditions[0].Status = corev1.ConditionFalse }},
		{name: "old Pod spec", target: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criManifestA, mutate: func(p *corev1.Pod) { p.Spec.Containers[0].Image = criWorkerRepository + ":old@" + criChildC }},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := criWorkerFixture(test.target, test.runtimeImage, test.imageID)
			pod := criWorkerPod(f)
			if test.mutate != nil {
				test.mutate(pod)
			}
			ready, message, failed, evidence := upgradePodImage(*pod, ComponentRBDWorker, test.target)
			require.Equal(t, test.ready, ready, message)
			if test.ready {
				require.False(t, failed)
				require.Equal(t, test.runtimeImage, evidence.RuntimeImage)
				require.Equal(t, test.imageID, evidence.ImageID)
			} else {
				require.NotEmpty(t, message)
			}
		})
	}
}

// capability_id: rainbond.upgrade.cri-runtime-image-evidence
func TestUpgradeCRIWorkerPlanningAndCompletion(t *testing.T) {
	for _, test := range []struct {
		name, specImage, runtimeImage, imageID string
		currentReady                           bool
		completion                             string
	}{
		{name: "actual pinned Worker bare config and exact manifest ID", specImage: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criManifestA, currentReady: true, completion: "Completed"},
		{name: "current tag healthy but requested tag digest unresolved", specImage: criWorkerRepository + ":zqh-codex", runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criManifestA, currentReady: true, completion: "Upgrading"},
		{name: "current index healthy but child cannot prove future index", specImage: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criWorkerRepository + "@" + criChildC, currentReady: true, completion: "Upgrading"},
		{name: "named runtime proves index despite child ID", specImage: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: criWorkerRepository + "@" + criChildC, currentReady: true, completion: "Completed"},
		{name: "explicit old named runtime cannot pass current planning", specImage: criWorkerPinnedTarget, runtimeImage: criWorkerRepository + ":old@" + criChildC, imageID: criWorkerRepository + "@" + criManifestA, completion: "Upgrading"},
		{name: "wrong repository ID cannot pass current planning", specImage: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: "registry.local/other/rbd-worker@" + criManifestA, completion: "Upgrading"},
		{name: "wrong repository ID contradicts exact named runtime in planning", specImage: criWorkerPinnedTarget, runtimeImage: criWorkerPinnedTarget, imageID: "registry.local/other/rbd-worker@" + criManifestA, completion: "Upgrading"},
		{name: "bare ID with bare runtime cannot establish current repository", specImage: criWorkerPinnedTarget, runtimeImage: criConfigB, imageID: criManifestA, completion: "Upgrading"},
		{name: "malformed bare runtime cannot pass current planning", specImage: criWorkerPinnedTarget, runtimeImage: "sha256:not-a-digest", imageID: criWorkerRepository + "@" + criManifestA, completion: "Upgrading"},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := criWorkerFixture(test.specImage, test.runtimeImage, test.imageID)
			action := f.action(t, "rbd-system")
			plan, err := action.GetUpgradeTargetPlanning(context.Background(), map[string]string{ComponentRBDWorker: criWorkerPinnedTarget})
			require.NoError(t, err)
			worker := planningByName(t, plan)[ComponentRBDWorker]
			require.True(t, worker.CRPresent)
			require.True(t, worker.WorkloadPresent)
			require.Equal(t, test.currentReady, worker.Ready)
			statuses, err := action.ListUpgradeStatus(map[string]string{ComponentRBDWorker: test.specImage})
			require.NoError(t, err)
			require.Len(t, statuses, 1)
			require.Equal(t, ComponentRBDWorker, statuses[0].Name)
			require.Equal(t, test.completion, statuses[0].Status, statuses[0].Message)
			if test.completion == "Completed" {
				require.Equal(t, int64(100), statuses[0].Progress)
				require.Len(t, statuses[0].PodImages, 1)
				require.Equal(t, test.imageID, statuses[0].PodImages[0].ImageID)
			} else {
				require.Less(t, statuses[0].Progress, int64(100))
			}
		})
	}
}

// capability_id: rainbond.upgrade.cri-runtime-image-evidence
func TestUpgradeCRIWorkerRejectsIncompleteOrForeignRuntimeState(t *testing.T) {
	for _, test := range []struct {
		name   string
		mutate func(*upgradePlanningFixture)
	}{
		{name: "missing image ID", mutate: func(f *upgradePlanningFixture) { criWorkerPod(f).Status.ContainerStatuses[0].ImageID = "" }},
		{name: "unknown image ID", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Status.ContainerStatuses[0].ImageID = "unknown://" + criConfigB
		}},
		{name: "missing container ID", mutate: func(f *upgradePlanningFixture) { criWorkerPod(f).Status.ContainerStatuses[0].ContainerID = "" }},
		{name: "runtime not running", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "ContainerCreating"}}
		}},
		{name: "runtime completed", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 0}}
		}},
		{name: "runtime running and waiting conflict", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Status.ContainerStatuses[0].State.Waiting = &corev1.ContainerStateWaiting{Reason: "ContainerCreating"}
		}},
		{name: "runtime running and terminated conflict", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Status.ContainerStatuses[0].State.Terminated = &corev1.ContainerStateTerminated{ExitCode: 0}
		}},
		{name: "runtime not ready", mutate: func(f *upgradePlanningFixture) { criWorkerPod(f).Status.ContainerStatuses[0].Ready = false }},
		{name: "old Pod spec", mutate: func(f *upgradePlanningFixture) {
			criWorkerPod(f).Spec.Containers[0].Image = criWorkerRepository + ":old@" + criChildC
		}},
		{name: "unobserved generation", mutate: func(f *upgradePlanningFixture) {
			f.objects[planningWorkloadPath("rbd-system", ComponentRBDWorker)].(*appsv1.Deployment).Status.ObservedGeneration = 1
		}},
		{name: "Pod owner mismatch", mutate: func(f *upgradePlanningFixture) { criWorkerPod(f).OwnerReferences[0].UID = "another-rs" }},
		{name: "ReplicaSet owner mismatch", mutate: func(f *upgradePlanningFixture) {
			f.objects["/apis/apps/v1/namespaces/rbd-system/replicasets/rbd-worker-new"].(*appsv1.ReplicaSet).OwnerReferences[0].UID = "another-deployment"
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := criWorkerFixture(criWorkerPinnedTarget, criWorkerPinnedTarget, criWorkerRepository+"@"+criManifestA)
			test.mutate(f)
			action := f.action(t, "rbd-system")
			plan, err := action.GetUpgradeTargetPlanning(context.Background(), nil)
			require.NoError(t, err)
			worker := planningByName(t, plan)[ComponentRBDWorker]
			require.True(t, worker.CRPresent)
			require.True(t, worker.WorkloadPresent)
			require.False(t, worker.Ready)
			statuses, err := action.ListUpgradeStatus(map[string]string{ComponentRBDWorker: criWorkerPinnedTarget})
			require.NoError(t, err)
			require.Len(t, statuses, 1)
			require.NotEqual(t, "Completed", statuses[0].Status)
			require.Less(t, statuses[0].Progress, int64(100))
		})
	}
}

// capability_id: rainbond.upgrade.cri-runtime-image-evidence
func TestUpgradeCRIManagedRolesActualLayout(t *testing.T) {
	f := newUpgradePlanningFixture()
	f.addInstallation("rbd-system", true)
	targets := map[string]string{}
	configImages := map[string]string{}
	runtimeIDs := map[string]string{}
	// API/UI report their index digest and Worker/Chaos their manifest digest.
	// The status wire format carries these all as exact named spec digests;
	// ContainerStatus.Image separately carries a bare config digest.
	for i, name := range []string{ComponentRBDAPI, ComponentRBDAPPUI, ComponentRBDWorker, ComponentRBDChaos} {
		repository := "registry.local/goodrain/" + name
		manifestDigest := fmt.Sprintf("sha256:%064x", i+1)
		configDigest := fmt.Sprintf("sha256:%064x", i+17)
		target := repository + ":zqh-codex@" + manifestDigest
		targets[name] = target
		configImages[name] = configDigest
		runtimeIDs[name] = repository + "@" + manifestDigest
		f.crs[types.NamespacedName{Namespace: "rbd-system", Name: name}].Spec.Image = target
		if name == ComponentRBDChaos {
			f.objects[planningWorkloadPath("rbd-system", name)].(*appsv1.DaemonSet).Spec.Template.Spec.Containers[0].Image = target
		} else {
			f.objects[planningWorkloadPath("rbd-system", name)].(*appsv1.Deployment).Spec.Template.Spec.Containers[0].Image = target
		}
		for podIndex := range f.pods["rbd-system"] {
			if f.pods["rbd-system"][podIndex].Spec.Containers[0].Name != name {
				continue
			}
			pod := f.pods["rbd-system"][podIndex].DeepCopy()
			pod.Spec.Containers[0].Image = target
			pod.Status.ContainerStatuses[0].Image = configDigest
			pod.Status.ContainerStatuses[0].ImageID = runtimeIDs[name]
			pod.Status.ContainerStatuses[0].ContainerID = fmt.Sprintf("containerd://%064x", i+33)
			f.pods["rbd-system"][podIndex] = *pod
		}
	}
	action := f.action(t, "rbd-system")
	plan, err := action.GetUpgradeTargetPlanning(context.Background(), targets)
	require.NoError(t, err)
	require.Len(t, plan.Components, 4)
	planned := planningByName(t, plan)
	for name := range targets {
		require.True(t, planned[name].CRPresent, name)
		require.True(t, planned[name].WorkloadPresent, name)
		require.True(t, planned[name].Ready, name)
	}
	statuses, err := action.ListUpgradeStatus(targets)
	require.NoError(t, err)
	require.Len(t, statuses, 4)
	for _, status := range statuses {
		require.Equal(t, "Completed", status.Status, status.Name+": "+status.Message)
		require.Equal(t, int64(100), status.Progress, status.Name)
		require.Equal(t, targets[status.Name], status.TargetImage)
		require.Len(t, status.PodImages, 1)
		require.Equal(t, targets[status.Name], status.PodImages[0].Image)
		require.Equal(t, configImages[status.Name], status.PodImages[0].RuntimeImage, "raw config evidence changed")
		require.Equal(t, runtimeIDs[status.Name], status.PodImages[0].ImageID, "raw manifest/index evidence changed")
	}
}
