package share

import (
	"testing"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/builder"
	"github.com/stretchr/testify/require"
)

func TestArtifactShareUsesPublishedOutputWithoutSourceComponent(t *testing.T) {
	request := apimodel.ArtifactShareRequest{ServiceKey: "template-web", Version: "1.0.0", SourceImage: "source.local/team/web:fixed"}
	request.ImageInfo.HubURL = "market.local"
	request.ImageInfo.Namespace = "catalog"
	task, result, err := prepareArtifactShare(request)
	require.NoError(t, err)
	require.Equal(t, "share-image", task.TaskType)
	require.Equal(t, "market.local/catalog/template-web:1.0.0", result.ImageName)
	require.Equal(t, request.SourceImage, task.TaskBody.(map[string]interface{})["local_image_name"])
}

func TestArtifactShareRejectsAmbiguousOrMissingArtifact(t *testing.T) {
	for _, request := range []apimodel.ArtifactShareRequest{
		{}, {ServiceKey: "web", Version: "1", SourceImage: "registry/web:fixed", SourceSlug: "/grdata/build/tenant/file.tgz"},
	} {
		_, _, err := prepareArtifactShare(request)
		require.Error(t, err)
	}
}

// capability_id: rainbond.delivery.default-publish-registry
func TestArtifactShareUsesConfiguredRegistryInsteadOfSourceHost(t *testing.T) {
	previous := builder.REGISTRYDOMAIN
	t.Cleanup(func() { builder.REGISTRYDOMAIN = previous })
	for _, tc := range []struct {
		name            string
		source          string
		defaultRegistry string
		hub             string
		namespace       string
		want            string
	}{
		{name: "read mirror is not a publish destination", source: "mirror.local/old/web:fixed", defaultRegistry: "registry.local/managed", want: "registry.local/managed/template-web:1.0.0"},
		{name: "docker hub source stays read only", source: "redis:alpine", defaultRegistry: "registry.local/managed", want: "registry.local/managed/template-web:1.0.0"},
		{name: "default registry has no namespace", source: "mirror.local/old/web:fixed", defaultRegistry: "registry.local:5000/", want: "registry.local:5000/template-web:1.0.0"},
		{name: "nested default namespace is preserved", source: "mirror.local/old/web:fixed", defaultRegistry: "registry.local/team/releases/", want: "registry.local/team/releases/template-web:1.0.0"},
		{name: "explicit namespace overrides default", source: "mirror.local/old/web:fixed", defaultRegistry: "registry.local/managed", namespace: "catalog", want: "registry.local/catalog/template-web:1.0.0"},
		{name: "explicit market takes precedence", source: "mirror.local/old/web:fixed", defaultRegistry: "registry.local/managed", hub: "market.local", namespace: "catalog", want: "market.local/catalog/template-web:1.0.0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			builder.REGISTRYDOMAIN = tc.defaultRegistry
			request := apimodel.ArtifactShareRequest{ServiceKey: "template-web", Version: "1.0.0", SourceImage: tc.source}
			request.ImageInfo.HubURL = tc.hub
			request.ImageInfo.Namespace = tc.namespace
			task, result, err := prepareArtifactShare(request)
			require.NoError(t, err)
			require.Equal(t, tc.want, result.ImageName)
			body := task.TaskBody.(map[string]interface{})
			require.Equal(t, tc.source, body["local_image_name"])
			require.Equal(t, tc.want, body["image_name"])
		})
	}
}

// capability_id: rainbond.delivery.default-publish-registry
func TestArtifactShareDefaultRegistryDoesNotChangeSlugDestinations(t *testing.T) {
	for _, tc := range []struct {
		host    string
		source  string
		want    string
		invalid bool
	}{
		{source: "/grdata/build/tenant/source/retained.tgz", want: "/grdata/build/tenant/catalog/template-web/1.0.0.tgz"},
		{host: "slug.local", source: "/grdata/build/tenant/source/retained.tgz", want: "catalog/template-web/1.0.0.tgz"},
		{source: "/tmp/outside.tgz", invalid: true},
	} {
		request := apimodel.ArtifactShareRequest{ServiceKey: "template-web", Version: "1.0.0", SourceSlug: tc.source}
		request.SlugInfo.FTPHost, request.SlugInfo.Namespace = tc.host, "catalog"
		task, result, err := prepareArtifactShare(request)
		if tc.invalid {
			require.Error(t, err)
			continue
		}
		require.NoError(t, err)
		require.Equal(t, "share-slug", task.TaskType)
		require.Equal(t, tc.want, result.SlugPath)
	}
}
