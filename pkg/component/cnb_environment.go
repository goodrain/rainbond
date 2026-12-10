package component

import (
	"context"
	"errors"
	"fmt"

	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"k8s.io/client-go/kubernetes"
)

// The environment source is installed only after Kubernetes initialization,
// before later components can parse source code or expose language choices.
type cnbK8sComponent struct{ *k8s.Component }

func (c *cnbK8sComponent) Start(ctx context.Context) error {
	if err := c.Component.Start(ctx); err != nil {
		return err
	}
	// Retain legacy offline/history lookups without using them as source-build authority.
	snapshots := cnbruntime.NewSnapshotStore(c.Clientset, configs.RbdNamespace())
	cnbruntime.SetSnapshotSource(func(ctx context.Context) (*cnbruntime.Snapshot, error) {
		snapshot, _, err := snapshots.Active(ctx)
		return snapshot, err
	}, snapshots.Get)
	return nil
}

// initializeCNBEnvironmentSource binds startup catalog synchronization to durable
// cluster state before later components expose runtime choices or accept builds.
func initializeCNBEnvironmentSource(ctx context.Context, client kubernetes.Interface, syncCatalog func() error) error {
	snapshots := cnbruntime.NewSnapshotStore(client, configs.RbdNamespace())
	// Recover only the original pending ID recorded by the interrupted first
	// activation. A lost committed pointer remains an error; process defaults
	// must never replace persisted environment history during startup.
	_, _, err := snapshots.Active(ctx)
	if errors.Is(err, cnbruntime.ErrInitialActivationPending) {
		_, _, err = snapshots.EnsureBootstrap(ctx, nil, "*")
	}
	if err != nil {
		return fmt.Errorf("current CNB environment is unavailable during startup: %w", err)
	}
	restore := cnbruntime.SetSnapshotSource(func(ctx context.Context) (*cnbruntime.Snapshot, error) {
		snapshot, _, err := snapshots.Active(ctx)
		return snapshot, err
	}, snapshots.Get)
	if syncCatalog != nil {
		if err := syncCatalog(); err != nil {
			restore()
			return fmt.Errorf("current CNB environment catalog is unavailable: %w", err)
		}
	}
	return nil
}
