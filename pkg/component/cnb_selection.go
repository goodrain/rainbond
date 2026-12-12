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
// Transient startup failures are retried in the background with exponential
// backoff until preparation succeeds or the process context is canceled.
func CNBEnvironment() rainbond.FuncComponent {
	return func(ctx context.Context) error { startCNBPreparation(ctx, prepareAPIEnvironment); return nil }
}

const cnbRegistryResponseHeaderTimeout = 2 * time.Minute

var (
	cnbPrepareAttemptTimeout  = 30 * time.Minute
	cnbPrepareBackoffSchedule = []time.Duration{
		5 * time.Second,
		10 * time.Second,
		20 * time.Second,
		40 * time.Second,
		60 * time.Second,
		2 * time.Minute,
	}
)

func startCNBPreparation(ctx context.Context, prepare func(context.Context) error) {
	startCNBPreparationWithRetry(ctx, prepare, cnbPrepareAttemptTimeout, cnbPrepareBackoffSchedule)
}

func startCNBPreparationWithRetry(ctx context.Context, prepare func(context.Context) error, attemptTimeout time.Duration, backoff []time.Duration) <-chan struct{} {
	cnbruntime.MarkSelectionUnavailable(fmt.Errorf("build environment is preparing"))
	done := make(chan struct{})
	go func() {
		defer close(done)
		attempt := 0
		for {
			if ctx.Err() != nil {
				return
			}
			attemptCtx, cancel := context.WithTimeout(ctx, attemptTimeout)
			err := prepare(attemptCtx)
			cancel()
			if err == nil {
				return
			}
			cnbruntime.MarkSelectionUnavailable(err)
			if ctx.Err() != nil {
				return
			}
			delay := cnbRetryDelay(attempt, backoff)
			attempt++
			logrus.Errorf("CNB build environment is not ready (attempt %d, retrying in %s): %v", attempt, delay, err)
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
		}
	}()
	return done
}

func cnbRetryDelay(attempt int, backoff []time.Duration) time.Duration {
	if len(backoff) == 0 {
		return 5 * time.Second
	}
	if attempt < 0 {
		attempt = 0
	}
	if attempt >= len(backoff) {
		return backoff[len(backoff)-1]
	}
	return backoff[attempt]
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
	transport.ResponseHeaderTimeout = cnbRegistryResponseHeaderTimeout
	rbdHub := cnbInClusterHubAddress()
	registryTransport, err := cnbRegistryHTTPTransportWithHub(ctx, k8s.Default().Clientset, configs.RbdNamespace(), registry, rbdHub, transport)
	if err != nil {
		return err
	}
	prepared, err := cnbprepare.Prepare(ctx, cnbprepare.Config{BuilderSource: builderSource, RunSource: runSource, ExplicitBuilder: explicitBuilder, ExplicitRun: explicitRun, RegistryPrefix: prefix, Keychain: keychain, Transport: registryTransport, Insecure: insecure, SyncJobs: 1})
	if err != nil {
		return fmt.Errorf("selected CNB images could not be prepared: %w", err)
	}
	nginxVersion := prepared.NginxBuildpackVersion
	if nginxVersion == "" && !explicitBuilder {
		nginxVersion = constants.CNBNginxBuildpackVersion
	}
	selection := &cnbruntime.Selection{
		Images:                cnbruntime.Images{Builder: prepared.BuilderImage, Run: prepared.RunImage},
		NginxBuildpackVersion: nginxVersion,
		Architectures:         map[string]map[string][]constants.CNBVersion{},
	}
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

func cnbInClusterHubAddress() string {
	if cfg := configs.Default(); cfg != nil && cfg.ServerConfig != nil {
		if addr := strings.TrimSpace(cfg.ServerConfig.RbdHub); addr != "" {
			return addr
		}
	}
	return "http://rbd-hub:5000"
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
