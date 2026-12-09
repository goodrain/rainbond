package offlineupgrade

import (
	"context"
	"fmt"

	"github.com/goodrain/rainbond/pkg/upgradepreflight"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// checkRegistryCoordination applies the same read-only prerequisite gate as the
// online upgrade path. Independent runners construct an uncached client from
// their existing Kubernetes configuration; missing access never disables checks.
func (s *Service) checkRegistryCoordination(ctx context.Context) error {
	inspection := s.CoordinationClient
	if inspection == nil {
		if s.RESTConfig == nil {
			return fmt.Errorf("%w: registry coordination inspection client is unavailable", ErrUnavailable)
		}
		var err error
		inspection, err = client.New(s.RESTConfig, client.Options{})
		if err != nil {
			return fmt.Errorf("%w: cannot initialize registry coordination inspection", ErrUnavailable)
		}
	}
	return upgradepreflight.CheckRegistryCoordination(ctx, inspection, s.Config.Namespace)
}
