package component

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/mysql"
	"github.com/goodrain/rainbond/grctl/clients"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/rainbond"
	"github.com/goodrain/rainbond/util/cnbprepare"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/sirupsen/logrus"
	"k8s.io/apimachinery/pkg/types"
)

// CNBEnvironment prepares resources independently of base API availability.
// Offline installers can populate the registry, then restart the API once.
func CNBEnvironment() rainbond.FuncComponent {
	return func(ctx context.Context) error { startCNBPreparation(ctx, prepareAPIEnvironment); return nil }
}

func startCNBPreparation(ctx context.Context, prepare func(context.Context) error) {
	cnbruntime.MarkSelectionUnavailable(fmt.Errorf("build environment is preparing"))
	go func() {
		ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
		defer cancel()
		if err := prepare(ctx); err != nil {
			cnbruntime.MarkSelectionUnavailable(err)
			logrus.Errorf("CNB build environment is not ready: %v", err)
		}
	}()
}

func prepareAPIEnvironment(ctx context.Context) error {
	var cluster operator.RainbondCluster
	if err := clients.RainbondKubeClient.Get(ctx, types.NamespacedName{Namespace: configs.RbdNamespace(), Name: "rainbondcluster"}, &cluster); err != nil {
		return fmt.Errorf("platform image registry configuration is unavailable")
	}
	hub := cluster.Spec.ImageHub
	prefix, insecure, err := cnbRegistryPrefix(hub.Domain, hub.Namespace)
	if err != nil {
		return err
	}
	registry := strings.Split(prefix, "/")[0]
	keychain := &cnbRegistryKeychain{registry: registry, auth: authn.FromConfig(authn.AuthConfig{Username: hub.Username, Password: hub.Password})}
	builderSource, runSource := os.Getenv("CNB_BUILDER_IMAGE"), os.Getenv("CNB_RUN_IMAGE")
	explicitBuilder, explicitRun := builderSource != "", runSource != ""
	if !explicitBuilder {
		builderSource = constants.CNBBuilderImage
	}
	if !explicitRun {
		runSource = constants.CNBRunImage
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.ResponseHeaderTimeout = 30 * time.Second
	registryTransport, err := cnbRegistryHTTPTransport(ctx, k8s.Default().Clientset, configs.RbdNamespace(), registry, transport)
	if err != nil {
		return err
	}
	prepared, err := cnbprepare.Prepare(ctx, cnbprepare.Config{BuilderSource: builderSource, RunSource: runSource, ExplicitBuilder: explicitBuilder, ExplicitRun: explicitRun, RegistryPrefix: prefix, Keychain: keychain, Transport: registryTransport, Insecure: insecure, Architectures: []string{"amd64", "arm64"}})
	if err != nil {
		return fmt.Errorf("selected CNB images could not be prepared: %w", err)
	}
	selection := &cnbruntime.Selection{Images: cnbruntime.Images{Builder: prepared.BuilderImage, Run: prepared.RunImage}, Architectures: map[string]map[string][]constants.CNBVersion{}}
	for arch, languages := range prepared.Architectures {
		selection.Architectures[arch] = map[string][]constants.CNBVersion{}
		for language, versions := range languages {
			for _, v := range versions {
				selection.Architectures[arch][language] = append(selection.Architectures[arch][language], constants.CNBVersion{Version: v.Version, Default: v.Default})
			}
		}
	}
	if manager := db.GetManager(); manager != nil {
		if err := mysql.SyncCNBSelection(manager.DB(), selection); err != nil {
			return fmt.Errorf("build environment version policy synchronization failed")
		}
	}
	return cnbruntime.PublishSelection(selection)
}

// cnbRegistryPrefix keeps the existing ImageHub namespace and explicit port.
func cnbRegistryPrefix(domain, namespace string) (string, bool, error) {
	insecure := false
	if strings.Contains(domain, "://") {
		u, err := url.Parse(domain)
		if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Scheme != "http" && u.Scheme != "https") {
			return "", false, fmt.Errorf("invalid platform image registry")
		}
		domain = u.Host + strings.TrimSuffix(u.Path, "/")
		insecure = u.Scheme == "http"
	}
	prefix := strings.TrimSuffix(domain, "/")
	if namespace != "" {
		prefix += "/" + strings.Trim(namespace, "/")
	}
	if prefix == "" || strings.ContainsAny(prefix, "\r\n\x00@") {
		return "", false, fmt.Errorf("invalid platform image registry")
	}
	if _, err := name.NewRepository(prefix+"/ubuntu-noble-builder", name.StrictValidation); err != nil {
		return "", false, fmt.Errorf("invalid platform image registry prefix")
	}
	return prefix, insecure, nil
}

type cnbRegistryKeychain struct {
	registry string
	auth     authn.Authenticator
}

func (k *cnbRegistryKeychain) Resolve(resource authn.Resource) (authn.Authenticator, error) {
	normalized, err := name.NewRegistry(k.registry, name.StrictValidation)
	if err != nil {
		return nil, fmt.Errorf("invalid platform image registry")
	}
	if resource.RegistryStr() == normalized.RegistryStr() {
		return k.auth, nil
	}
	return authn.DefaultKeychain.Resolve(resource)
}
