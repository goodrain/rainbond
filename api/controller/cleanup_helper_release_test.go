package controller

import "testing"

// capability_id: rainbond.cleanup.installation-coordinator
func TestCleanupHelperUsesExplicitPlatformReleaseAfterImageOnlyUpgrade(t *testing.T) {
	for _, test := range []struct{ name, image, expected string }{
		{"image upgrade", "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api:v6.10.4-disk-dev5", "v6.10.4-disk-dev5"},
		{"mirrored API preserves external helper repository", "goodrain.me/rbd-api:v6.10.4-disk-dev5", "v6.10.4-disk-dev5"},
		{"default platform", "", "v6.7.1-release"},
		{"digest without release", "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "v6.7.1-release"},
		{"custom overlay", "goodrain.me/enterprise-cleanup-api:local-fix", "v6.7.1-release"},
	} {
		t.Run(test.name, func(t *testing.T) {
			actual, err := cleanupInstallationHelperCandidate("", "v6.7.1-release", test.image)
			if err != nil || actual != "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-registry-gc:"+test.expected {
				t.Fatalf("helper selected from obsolete platform metadata: %q, %v", actual, err)
			}
		})
	}
}
