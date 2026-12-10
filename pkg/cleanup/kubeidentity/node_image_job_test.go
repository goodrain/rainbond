package kubeidentity

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"strings"
	"testing"

	guard "github.com/goodrain/rainbond/pkg/cleanup"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

func TestNodeImageJobUsesObservedRuntimeAndImageDescriptor(t *testing.T) {
	_, _, pvc, pv := bindingObjects()
	pod := gcCleanerFixture()
	pod.Spec.NodeName = "node"
	socket := corev1.HostPathSocket
	pod.Spec.Volumes = []corev1.Volume{{Name: "cache", VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvc.Name}}}, {Name: "runtime", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/run/containerd/containerd.sock", Type: &socket}}}}
	pod.Spec.Containers[0].VolumeMounts = []corev1.VolumeMount{{Name: "cache", MountPath: "/cache", SubPath: "owned"}, {Name: "runtime", MountPath: "/run/containerd/containerd.sock"}}
	node := &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: "node", UID: "node-uid"}}
	state := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "state", Namespace: "system", UID: "state-uid"}, Spec: corev1.PersistentVolumeClaimSpec{VolumeName: "state-pv"}, Status: corev1.PersistentVolumeClaimStatus{Phase: corev1.ClaimBound}}
	statePV := &corev1.PersistentVolume{ObjectMeta: metav1.ObjectMeta{Name: "state-pv", UID: "state-pv-uid"}, Spec: corev1.PersistentVolumeSpec{ClaimRef: &corev1.ObjectReference{Name: state.Name, Namespace: state.Namespace, UID: state.UID}}}
	client := fake.NewSimpleClientset(pod, pvc, pv, node, state, statePV)
	volume := volumeIdentity("pvc", "system", string(pvc.UID), string(pv.UID), "owned/build")
	id := sha256.Sum256([]byte("managed-build-cache\x00" + volume))
	binding := guard.StorageRegistration{StorageID: hex.EncodeToString(id[:]), Generation: "one", RootPath: "/cache/build", VolumeUID: volume}
	var intent guard.NodeJobIntent
	raw := `{"namespace":"system","node_name":"node","node_uid":"node-uid","entry":"` + strings.Repeat("a", 64) + `","fingerprint":"` + strings.Repeat("b", 64) + `","resource_type":"images"}`
	if err := json.Unmarshal([]byte(raw), &intent); err != nil {
		t.Fatal(err)
	}
	meta := guard.NodeImageMetadata{Protocol: 1, ID: "sha256:" + intent.Entry, Tags: []string{"example/app:old"}, Size: 123}
	encoded, _ := json.Marshal(meta)
	intent.ImageMetadata = string(encoded)
	intent.Fingerprint, _ = meta.Fingerprint()
	request, err := guard.ManagedNodeRequest(binding, "owner", "operation", "plan", intent)
	if err != nil {
		t.Fatal(err)
	}
	settings := NodeJobSettings{Region: "rainbond", Image: "example.test/plugin@sha256:" + strings.Repeat("c", 64), Endpoint: "https://core.internal:8443", CredentialSecret: "control", StateClaim: state.Name}
	job, err := BuildManagedNodeJob(context.Background(), client, pod.Name, string(pod.UID), binding, request, intent, settings)
	if err != nil {
		t.Fatal(err)
	}
	data, err := base64.StdEncoding.DecodeString(job.Spec.Template.Spec.Containers[0].Env[0].Value)
	if err != nil {
		t.Fatal(err)
	}
	var descriptor struct {
		Config struct {
			RuntimeEndpoint string `json:"runtimeEndpoint"`
		}
		Resource struct {
			ResourceType string `json:"resourceType"`
		}
	}
	if err := json.Unmarshal(data, &descriptor); err != nil {
		t.Fatal(err)
	}
	if descriptor.Config.RuntimeEndpoint != "unix:///runtime/containerd.sock" || descriptor.Resource.ResourceType != "images" {
		t.Fatal("node image job must describe CRI execution, not cache deletion")
	}
	seen := false
	for _, mount := range job.Spec.Template.Spec.Containers[0].VolumeMounts {
		if mount.MountPath == "/runtime/containerd.sock" {
			seen = true
		}
	}
	if !seen {
		t.Fatal("observed runtime socket is not mounted")
	}
	pod.Spec.Containers[0].VolumeMounts = pod.Spec.Containers[0].VolumeMounts[:1]
	if _, err := client.CoreV1().Pods(pod.Namespace).Update(context.Background(), pod, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, err := BuildManagedNodeJob(context.Background(), client, pod.Name, string(pod.UID), binding, request, intent, settings); err == nil {
		t.Fatal("image job accepted an unobserved runtime socket")
	}
}
