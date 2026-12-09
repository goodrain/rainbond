package offlineupgrade

import (
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.registry-routing
func TestNamespacedRegistryKeepsCredentialAndPublicCARouting(t *testing.T) {
	ctx := context.Background()
	credential := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "registry-pull", Namespace: "rbd-system"}, Data: map[string][]byte{corev1.DockerConfigJsonKey: []byte(`{"auths":{"https://goodrain.me:443/":{}}}`)}}
	cert := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "hub-image-repository", Namespace: "rbd-system"}, Data: map[string][]byte{"cert": []byte("public-certificate-fixture")}}
	s := NewService(fake.NewSimpleClientset(credential, cert), nil, Config{Namespace: "rbd-system", Registry: "goodrain.me:443/platform"})
	got, err := s.registryCredential(ctx, []corev1.LocalObjectReference{{Name: credential.Name}})
	if err != nil || got != credential.Name {
		t.Fatalf("namespaced registry lost credentials: %q %v", got, err)
	}
	ca, err := s.registryCertificates(ctx)
	if err != nil || string(ca) != "\npublic-certificate-fixture" {
		t.Fatalf("namespaced registry lost public CA: %q %v", ca, err)
	}
	s.Config.Registry = "goodrain.me.attacker.invalid/platform"
	got, err = s.registryCredential(ctx, []corev1.LocalObjectReference{{Name: credential.Name}})
	if err != nil || got != "" {
		t.Fatal("registry hostname boundary crossed")
	}
	ca, err = s.registryCertificates(ctx)
	if err != nil || len(ca) != 0 {
		t.Fatal("registry CA hostname boundary crossed")
	}
}
