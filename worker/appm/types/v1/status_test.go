package v1

import (
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	kubevirtv1 "kubevirt.io/api/core/v1"
)

func TestGetServiceStatusReturnsAbnormalForUnschedulablePod(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			ServiceType: TypeDeployment,
			Replicas:    1,
		},
		deployment: &appsv1.Deployment{
			Status: appsv1.DeploymentStatus{
				ReadyReplicas: 0,
			},
		},
		pods: []*corev1.Pod{
			{
				ObjectMeta: metav1.ObjectMeta{
					Name: "pending-pod",
				},
				Status: corev1.PodStatus{
					Phase: corev1.PodPending,
					Conditions: []corev1.PodCondition{
						{
							Type:    corev1.PodScheduled,
							Status:  corev1.ConditionFalse,
							Reason:  "Unschedulable",
							Message: "0/1 nodes are available: 1 Insufficient cpu.",
						},
					},
				},
			},
		},
	}

	if got := service.GetServiceStatus(); got != ABNORMAL {
		t.Fatalf("expected unschedulable deployment to be %q, got %q", ABNORMAL, got)
	}
}

func TestGetServiceStatusReturnsWaitingWhenCurrentVersionPodIsScheduling(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			ServiceType:   TypeDeployment,
			Replicas:      1,
			DeployVersion: "v1",
		},
		deployment: &appsv1.Deployment{
			Status: appsv1.DeploymentStatus{
				ReadyReplicas: 1,
			},
		},
		pods: []*corev1.Pod{
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "running-pod",
					Labels: map[string]string{"version": "v1"},
				},
				Status: corev1.PodStatus{
					Phase: corev1.PodRunning,
					Conditions: []corev1.PodCondition{
						{
							Type:   corev1.PodReady,
							Status: corev1.ConditionTrue,
						},
					},
				},
			},
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "scheduling-pod",
					Labels: map[string]string{"version": "v1"},
				},
				Status: corev1.PodStatus{
					Phase: corev1.PodPending,
					Conditions: []corev1.PodCondition{
						{
							Type:   corev1.PodScheduled,
							Status: corev1.ConditionFalse,
							Reason: "Scheduling",
						},
					},
				},
			},
		},
	}

	if got := service.GetServiceStatus(); got != WAITING {
		t.Fatalf("expected scheduling deployment to be %q, got %q", WAITING, got)
	}
}

func TestGetServiceStatusReturnsClosedForStoppedVirtualMachine(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			ServiceType: TypeVirtualMachine,
			Replicas:    1,
		},
		virtualmachine: &kubevirtv1.VirtualMachine{
			ObjectMeta: metav1.ObjectMeta{
				Name:            "demo-vm",
				Namespace:       "demo-ns",
				ResourceVersion: "1",
			},
			Status: kubevirtv1.VirtualMachineStatus{
				PrintableStatus: kubevirtv1.VirtualMachineStatusStopped,
			},
		},
	}

	if got := service.GetServiceStatus(); got != CLOSED {
		t.Fatalf("expected stopped vm to be %q, got %q", CLOSED, got)
	}
}

// capability_id: rainbond.worker.status.daemonset
func TestGetServiceStatusReturnsRunningForReadyDaemonSet(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			ServiceType:   TypeDaemonSet,
			DeployVersion: "v1",
		},
		daemonset: &appsv1.DaemonSet{
			ObjectMeta: metav1.ObjectMeta{
				ResourceVersion: "1",
				Labels:          map[string]string{"version": "v1"},
			},
			Status: appsv1.DaemonSetStatus{
				DesiredNumberScheduled: 2,
				NumberReady:            2,
			},
		},
		pods: []*corev1.Pod{
			{
				ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"version": "v1"}},
				Status: corev1.PodStatus{
					Phase: corev1.PodRunning,
					Conditions: []corev1.PodCondition{{
						Type:   corev1.PodReady,
						Status: corev1.ConditionTrue,
					}},
				},
			},
			{
				ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"version": "v1"}},
				Status: corev1.PodStatus{
					Phase: corev1.PodRunning,
					Conditions: []corev1.PodCondition{{
						Type:   corev1.PodReady,
						Status: corev1.ConditionTrue,
					}},
				},
			},
		},
	}

	if got := service.GetServiceStatus(); got != RUNNING {
		t.Fatalf("expected ready daemonset to be %q, got %q", RUNNING, got)
	}
}

func TestGetServiceStatusReturnsAbnormalForUnschedulableDaemonSetPod(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			ServiceType:   TypeDaemonSet,
			DeployVersion: "v1",
		},
		daemonset: &appsv1.DaemonSet{
			ObjectMeta: metav1.ObjectMeta{ResourceVersion: "1"},
			Status: appsv1.DaemonSetStatus{
				DesiredNumberScheduled: 1,
				NumberReady:            0,
			},
		},
		pods: []*corev1.Pod{
			{
				ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"version": "v1"}},
				Status: corev1.PodStatus{
					Phase: corev1.PodPending,
					Conditions: []corev1.PodCondition{{
						Type:   corev1.PodScheduled,
						Status: corev1.ConditionFalse,
						Reason: "Unschedulable",
					}},
				},
			},
		},
	}

	if got := service.GetServiceStatus(); got != ABNORMAL {
		t.Fatalf("expected unschedulable daemonset to be %q, got %q", ABNORMAL, got)
	}
}

func TestVirtualMachineStatusWithoutRunningPods(t *testing.T) {
	cases := []struct {
		name            string
		resourceVersion string
		printableStatus kubevirtv1.VirtualMachinePrintableStatus
		wantClosed      bool
		wantStatus      string
	}{
		{
			name:            "provisioning without pod is starting",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusProvisioning,
			wantClosed:      false,
			wantStatus:      STARTING,
		},
		{
			name:            "starting without pod is starting",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusStarting,
			wantClosed:      false,
			wantStatus:      STARTING,
		},
		{
			name:            "waiting for volume binding without pod is starting",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusWaitingForVolumeBinding,
			wantClosed:      false,
			wantStatus:      STARTING,
		},
		{
			name:            "data volume error without pod is abnormal",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusDataVolumeError,
			wantClosed:      false,
			wantStatus:      ABNORMAL,
		},
		{
			name:            "crashloop without pod is abnormal",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusCrashLoopBackOff,
			wantClosed:      false,
			wantStatus:      ABNORMAL,
		},
		{
			name:            "unschedulable without pod is abnormal",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusUnschedulable,
			wantClosed:      false,
			wantStatus:      ABNORMAL,
		},
		{
			name:            "migrating without pod is running",
			resourceVersion: "1",
			printableStatus: kubevirtv1.VirtualMachineStatusMigrating,
			wantClosed:      false,
			wantStatus:      RUNNING,
		},
		{
			name:            "empty resource version without pod is closed",
			resourceVersion: "",
			printableStatus: kubevirtv1.VirtualMachineStatusProvisioning,
			wantClosed:      true,
			wantStatus:      CLOSED,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			service := &AppService{
				AppServiceBase: AppServiceBase{
					ServiceType: TypeVirtualMachine,
					Replicas:    1,
				},
				virtualmachine: &kubevirtv1.VirtualMachine{
					ObjectMeta: metav1.ObjectMeta{
						Name:            "demo-vm",
						Namespace:       "demo-ns",
						ResourceVersion: tc.resourceVersion,
					},
					Status: kubevirtv1.VirtualMachineStatus{
						PrintableStatus: tc.printableStatus,
					},
				},
			}
			if got := service.IsClosed(); got != tc.wantClosed {
				t.Fatalf("IsClosed() = %t, want %t", got, tc.wantClosed)
			}
			if got := service.GetServiceStatus(); got != tc.wantStatus {
				t.Fatalf("GetServiceStatus() = %q, want %q", got, tc.wantStatus)
			}
		})
	}
}

func TestGetServiceStatusHandlesPendingVMPods(t *testing.T) {
	t.Run("startup pending pod is starting", func(t *testing.T) {
		service := &AppService{
			AppServiceBase: AppServiceBase{ServiceType: TypeVirtualMachine, Replicas: 1},
			virtualmachine: &kubevirtv1.VirtualMachine{
				ObjectMeta: metav1.ObjectMeta{Name: "demo-vm", Namespace: "demo-ns", ResourceVersion: "1"},
			},
			pods: []*corev1.Pod{
				{Status: corev1.PodStatus{Phase: corev1.PodPending}},
			},
		}
		if got := service.GetServiceStatus(); got != STARTING {
			t.Fatalf("expected startup pending vm pod to be %q, got %q", STARTING, got)
		}
	})

	t.Run("migration target pending alongside running pod stays running", func(t *testing.T) {
		service := &AppService{
			AppServiceBase: AppServiceBase{ServiceType: TypeVirtualMachine, Replicas: 1},
			virtualmachine: &kubevirtv1.VirtualMachine{
				ObjectMeta: metav1.ObjectMeta{Name: "demo-vm", Namespace: "demo-ns", ResourceVersion: "1"},
				Status:     kubevirtv1.VirtualMachineStatus{PrintableStatus: kubevirtv1.VirtualMachineStatusRunning},
			},
			pods: []*corev1.Pod{
				{Status: corev1.PodStatus{Phase: corev1.PodRunning}},
				{Status: corev1.PodStatus{Phase: corev1.PodPending}},
			},
		}
		if got := service.GetServiceStatus(); got != RUNNING {
			t.Fatalf("expected migrating vm with running+pending pods to be %q, got %q", RUNNING, got)
		}
	})

	t.Run("unschedulable pending pod is abnormal", func(t *testing.T) {
		service := &AppService{
			AppServiceBase: AppServiceBase{ServiceType: TypeVirtualMachine, Replicas: 1},
			virtualmachine: &kubevirtv1.VirtualMachine{
				ObjectMeta: metav1.ObjectMeta{Name: "demo-vm", Namespace: "demo-ns", ResourceVersion: "1"},
			},
			pods: []*corev1.Pod{
				{
					Status: corev1.PodStatus{
						Phase: corev1.PodPending,
						Conditions: []corev1.PodCondition{{
							Type:   corev1.PodScheduled,
							Status: corev1.ConditionFalse,
							Reason: "Unschedulable",
						}},
					},
				},
			},
		}
		if got := service.GetServiceStatus(); got != ABNORMAL {
			t.Fatalf("expected unschedulable vm pod to be %q, got %q", ABNORMAL, got)
		}
	})
}

func TestDeploymentStatusIgnoresEvictedTerminalPods(t *testing.T) {
	service := &AppService{
		AppServiceBase: AppServiceBase{
			DeployVersion: "20261203011654",
			Replicas:      1,
		},
		deployment: &appsv1.Deployment{
			ObjectMeta: metav1.ObjectMeta{Name: "rainbond-vm-virtvnc", ResourceVersion: "10"},
			Status: appsv1.DeploymentStatus{
				ReadyReplicas: 1,
			},
		},
		pods: []*corev1.Pod{
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "rainbond-vm-virtvnc-running",
					Labels: map[string]string{"version": "20261203011654"},
				},
				Status: corev1.PodStatus{
					Phase: corev1.PodRunning,
					Conditions: []corev1.PodCondition{{
						Type:   corev1.PodReady,
						Status: corev1.ConditionTrue,
					}},
				},
			},
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "rainbond-vm-virtvnc-evicted-current",
					Labels: map[string]string{"version": "20261203011654"},
				},
				Status: corev1.PodStatus{
					Phase:  corev1.PodFailed,
					Reason: "Evicted",
				},
			},
			{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "rainbond-vm-virtvnc-evicted-old",
					Labels: map[string]string{"version": "20261101000000"},
				},
				Status: corev1.PodStatus{
					Phase:  corev1.PodFailed,
					Reason: "Evicted",
				},
			},
		},
	}

	if got := service.GetServiceStatus(); got != RUNNING {
		t.Fatalf("expected ready deployment with historical Evicted pods to be %q, got %q", RUNNING, got)
	}
}
