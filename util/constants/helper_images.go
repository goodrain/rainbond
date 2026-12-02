package constants

// Shared helper identities keep runtime defaults and reference protection aligned.
const (
	// VMQCOW2ConverterImage is the default VM conversion executor.
	VMQCOW2ConverterImage = "quay.io/kubevirt/cdi-importer:v1.65.0"
	// VMHTTPArtifactImage is the default VM artifact server image.
	VMHTTPArtifactImage = "registry.cn-hangzhou.aliyuncs.com/zhangqihang/nginx:1.25-alpine"
)
