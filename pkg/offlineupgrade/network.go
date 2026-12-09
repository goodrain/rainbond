package offlineupgrade

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strings"

	"github.com/google/go-containerregistry/pkg/name"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func (s *Service) registryPullSecrets(ctx context.Context, pod *corev1.Pod) ([]corev1.LocalObjectReference, error) {
	refs := append([]corev1.LocalObjectReference(nil), pod.Spec.ImagePullSecrets...)
	for _, ref := range refs {
		if ref.Name == "rbd-hub-credentials" {
			return refs, nil
		}
	}
	secret, err := s.Kube.CoreV1().Secrets(s.Config.Namespace).Get(ctx, "rbd-hub-credentials", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return refs, nil
	}
	if err != nil {
		return nil, err
	}
	if len(secret.Data[corev1.DockerConfigJsonKey]) > 0 {
		refs = append(refs, corev1.LocalObjectReference{Name: secret.Name})
	}
	return refs, nil
}
func (s *Service) registryCredential(ctx context.Context, refs []corev1.LocalObjectReference) (string, error) {
	for _, ref := range refs {
		secret, err := s.Kube.CoreV1().Secrets(s.Config.Namespace).Get(ctx, ref.Name, metav1.GetOptions{})
		if err != nil {
			return "", err
		}
		var value struct {
			Auths map[string]json.RawMessage `json:"auths"`
		}
		if len(secret.Data[corev1.DockerConfigJsonKey]) == 0 {
			continue
		}
		if err = json.Unmarshal(secret.Data[corev1.DockerConfigJsonKey], &value); err != nil {
			return "", fmt.Errorf("invalid registry credential format")
		}
		for host := range value.Auths {
			host = strings.TrimSuffix(strings.TrimPrefix(strings.TrimPrefix(host, "https://"), "http://"), "/")
			if host == registryHost(s.Config.Registry) {
				return ref.Name, nil
			}
		}
	}
	return "", nil
}

func (s *Service) registryCertificates(ctx context.Context) ([]byte, error) {
	var data []byte
	if file := os.Getenv("OFFLINE_UPGRADE_REGISTRY_CA"); file != "" {
		raw, err := os.ReadFile(file)
		if err != nil {
			return nil, fmt.Errorf("registry CA file unavailable")
		}
		data = append(data, raw...)
	}
	// This is a public certificate. Never project the corresponding TLS private key.
	if host := registryHost(s.Config.Registry); host == "goodrain.me" || strings.HasPrefix(host, "goodrain.me:") {
		secret, err := s.Kube.CoreV1().Secrets(s.Config.Namespace).Get(ctx, "hub-image-repository", metav1.GetOptions{})
		if err != nil && !apierrors.IsNotFound(err) {
			return nil, err
		}
		if err == nil {
			cert := secret.Data["cert"]
			if len(cert) == 0 {
				cert = secret.Data["tls.crt"]
			}
			data = append(data, '\n')
			data = append(data, cert...)
		}
	}
	return data, nil
}
func (s *Service) hostAliases(ctx context.Context) ([]corev1.HostAlias, error) {
	result := []corev1.HostAlias{}
	seen := map[string]bool{}
	add := func(aliases []corev1.HostAlias) {
		for _, alias := range aliases {
			if net.ParseIP(alias.IP) == nil {
				continue
			}
			for _, host := range alias.Hostnames {
				if !seen[host] {
					result = append(result, corev1.HostAlias{IP: alias.IP, Hostnames: []string{host}})
					seen[host] = true
				}
			}
		}
	}
	if source, err := s.sourcePod(ctx); err == nil {
		add(source.Spec.HostAliases)
	}
	builders, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-chaos"})
	if err != nil {
		return nil, err
	}
	for _, pod := range builders.Items {
		add(pod.Spec.HostAliases)
	}
	if !seen["goodrain.me"] && registryHost(s.Config.Registry) == "goodrain.me" {
		gateways, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "name=rbd-gateway"})
		if err != nil {
			return nil, err
		}
		for _, pod := range gateways.Items {
			ip := net.ParseIP(pod.Status.HostIP)
			if ip != nil && ip.To4() != nil {
				add([]corev1.HostAlias{{IP: ip.String(), Hostnames: []string{"goodrain.me", "maven.goodrain.me", "lang.goodrain.me"}}})
				break
			}
		}
	}
	return result, nil
}

// registryHost compares registry authorities, while Config.Registry may include
// a repository namespace used for destination images.
func registryHost(prefix string) string {
	ref, err := name.NewRepository(strings.TrimSuffix(prefix, "/")+"/offline-probe", name.StrictValidation)
	if err != nil {
		return ""
	}
	return ref.RegistryStr()
}
