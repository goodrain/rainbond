package handler

import (
	"errors"
	"testing"

	"github.com/golang/mock/gomock"
	"github.com/goodrain/rainbond/pkg/vmrestore"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	kv "kubevirt.io/api/core/v1"
	kubecli "kubevirt.io/client-go/kubecli"
)

// capability_id: rainbond.vm-runtime.native-storage-spec-sync
func TestRuntimeSyncCannotOverwriteAChangedSameUIDPersistentSource(t *testing.T) {
	for _, change := range []string{"source", "templates"} {
		t.Run(change, func(t *testing.T) {
			ctrl := gomock.NewController(t)
			defer ctrl.Finish()
			client := kubecli.NewMockKubevirtClient(ctrl)
			vms := kubecli.NewMockVirtualMachineInterface(ctrl)
			observed := &kv.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "vm", Namespace: "team", UID: "same-vm", ResourceVersion: "1"}, Spec: kv.VirtualMachineSpec{Template: &kv.VirtualMachineInstanceTemplateSpec{Spec: kv.VirtualMachineInstanceSpec{Volumes: []kv.Volume{{Name: "root", VolumeSource: kv.VolumeSource{PersistentVolumeClaim: &kv.PersistentVolumeClaimVolumeSource{}}}}}}}}
			observed.Spec.Template.Spec.Volumes[0].PersistentVolumeClaim.ClaimName = "source-A"
			latest := observed.DeepCopy()
			latest.ResourceVersion = "2"
			if change == "source" {
				latest.Spec.Template.Spec.Volumes[0].PersistentVolumeClaim.ClaimName = "source-B"
			} else {
				latest.Spec.DataVolumeTemplates = []kv.DataVolumeTemplateSpec{{ObjectMeta: metav1.ObjectMeta{Name: "changed-template"}}}
			}
			desired := observed.DeepCopy()
			desired.Spec.Template.Spec.Hostname = "updated-config"
			client.EXPECT().VirtualMachine("team").Return(vms)
			vms.EXPECT().Get(gomock.Any(), "vm", gomock.Any()).Return(latest, nil)
			// No Update/DynamicClient expectation: a stale render must stop before write.
			action := &ServiceAction{kubevirtClient: client}
			if err := action.syncVirtualMachineSpec(observed, desired); !errors.Is(err, vmrestore.ErrConflict) {
				t.Fatalf("stale same-UID render allowed: %v", err)
			}
		})
	}
}
