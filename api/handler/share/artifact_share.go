package share

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path"
	"regexp"
	"strings"
	"time"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/config/configs"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/grctl/clients"
	"github.com/goodrain/rainbond/mq/client"
	"github.com/goodrain/rainbond/pkg/component/hubregistry"
	"github.com/google/uuid"
	"k8s.io/apimachinery/pkg/types"
)

var artifactKey = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$`)

// ErrDeliveryRegistryUnavailable means no safe image destination could be resolved.
var ErrDeliveryRegistryUnavailable = errors.New("delivery image registry is unavailable")

// The API may not receive the registry environment variable injected into the
// builders. Read the cluster's image prefix, never the source mirror or the
// internal HTTP endpoint used by the registry client.
func deliveryRegistry(ctx context.Context) (string, error) {
	domain := os.Getenv("BUILD_IMAGE_REPOSTORY_DOMAIN")
	var namespace string
	if domain == "" {
		if clients.RainbondKubeClient == nil {
			return "", ErrDeliveryRegistryUnavailable
		}
		ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		var cluster operator.RainbondCluster
		key := types.NamespacedName{Namespace: configs.RbdNamespace(), Name: "rainbondcluster"}
		if err := clients.RainbondKubeClient.Get(ctx, key, &cluster); err != nil {
			return "", fmt.Errorf("%w: read RainbondCluster: %w", ErrDeliveryRegistryUnavailable, err)
		}
		hub := cluster.Spec.ImageHub
		if hub == nil || hub.Domain == "" {
			return "", ErrDeliveryRegistryUnavailable
		}
		domain, namespace = hub.Domain, hub.Namespace
	}
	prefix, _, err := hubregistry.ImagePrefix(domain, namespace)
	if err != nil {
		return "", fmt.Errorf("%w: %w", ErrDeliveryRegistryUnavailable, err)
	}
	return prefix, nil
}

// ShareArtifact reuses the existing asynchronous artifact executors.
func (s *ServiceShareHandle) ShareArtifact(ctx context.Context, req apimodel.ArtifactShareRequest) (*APIResult, error) {
	task, result, err := prepareArtifactShare(ctx, req)
	if err != nil {
		return nil, err
	}
	if err := s.MQClient.SendBuilderTopic(task); err != nil {
		return nil, err
	}
	return result, nil
}

func prepareArtifactShare(ctx context.Context, req apimodel.ArtifactShareRequest) (client.TaskStruct, *APIResult, error) {
	var task client.TaskStruct
	if !artifactKey.MatchString(req.ServiceKey) || !artifactKey.MatchString(req.Version) ||
		(req.SourceImage == "") == (req.SourceSlug == "") {
		return task, nil, fmt.Errorf("a component key, version and exactly one artifact are required")
	}
	if req.EventID == "" {
		req.EventID = uuid.New().String()
	}
	shareID := uuid.New().String()
	result := &APIResult{EventID: req.EventID, ShareID: shareID}
	info := map[string]interface{}{"service_id": req.ServiceKey, "share_id": shareID,
		"share_info": map[string]interface{}{"service_key": req.ServiceKey, "app_version": req.Version,
			"event_id": req.EventID, "share_user": req.Actor, "share_scope": "delivery",
			"image_info": req.ImageInfo, "slug_info": req.SlugInfo}, "source_auth": req.SourceAuth}
	if req.SourceImage != "" {
		image := dbmodel.ParseImage(req.SourceImage)
		if req.ImageInfo.HubURL != "" {
			image.Host = req.ImageInfo.HubURL
		} else {
			prefix, err := deliveryRegistry(ctx)
			if err != nil {
				return task, nil, err
			}
			image.Host, image.Namespace, _ = strings.Cut(prefix, "/")
		}
		if req.ImageInfo.Namespace != "" {
			image.Namespace = req.ImageInfo.Namespace
		}
		image.Name = req.ServiceKey + ":" + req.Version
		result.ImageName = image.String()
		info["image_name"], info["local_image_name"] = result.ImageName, req.SourceImage
		task.TaskType = "share-image"
	} else {
		clean := path.Clean(req.SourceSlug)
		if !strings.HasPrefix(clean, "/grdata/build/tenant/") || !strings.HasSuffix(clean, ".tgz") {
			return task, nil, fmt.Errorf("a retained local slug package is required")
		}
		result.SlugPath = path.Join(req.SlugInfo.Namespace, req.ServiceKey, req.Version+".tgz")
		if req.SlugInfo.FTPHost == "" {
			result.SlugPath = path.Join("/grdata/build/tenant", result.SlugPath)
		}
		info["slug_path"], info["local_slug_path"] = result.SlugPath, clean
		task.TaskType = "share-slug"
	}
	task.Topic, task.TaskBody = client.BuilderTopic, info
	return task, result, nil
}
