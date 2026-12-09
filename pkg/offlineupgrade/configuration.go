package offlineupgrade

import (
	"context"
	"fmt"
	"sort"
	"strings"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func (s *Service) environmentConfiguration(ctx context.Context) error {
	workload, err := s.Kube.AppsV1().DaemonSets(s.Config.Namespace).Get(ctx, "rbd-chaos", metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	owned := map[string]bool{"CNB_BUILDER_IMAGE": true, "CNB_RUN_IMAGE": true, "BP_DEPENDENCY_MIRROR": true, "CNB_NGINX_BUILDPACK_VERSION": true}
	conflicts := map[string]bool{}
	for _, container := range workload.Spec.Template.Spec.Containers {
		for _, env := range container.Env {
			if owned[env.Name] && (env.Value != "" || env.ValueFrom != nil) {
				conflicts[env.Name] = true
			}
		}
	}
	if len(conflicts) == 0 {
		return nil
	}
	names := make([]string, 0, len(conflicts))
	for name := range conflicts {
		names = append(names, name)
	}
	sort.Strings(names)
	return fmt.Errorf("remove conflicting legacy build environment overrides before activation: %s; the imported environment controls matching images and dependencies", strings.Join(names, ", "))
}
