package sources

import (
	"errors"
	"fmt"
	"runtime"
	"sort"
	"strings"

	"github.com/containerd/containerd/platforms"
	"github.com/goodrain/rainbond/event"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
	"github.com/sirupsen/logrus"
)

// ErrImagePlatformMismatch indicates the source image does not include a manifest
// compatible with the target CPU architecture.
var ErrImagePlatformMismatch = errors.New("image platform mismatch")

// ImagePlatformMismatchError describes a verified mismatch between the target
// CPU architecture and the architectures actually published by an image.
type ImagePlatformMismatchError struct {
	Image          string
	TargetArch     string
	AvailableArchs []string
}

func (e *ImagePlatformMismatchError) Error() string {
	target := normalizeImageArch(e.TargetArch)
	if target == "" {
		target = runtime.GOARCH
	}
	if len(e.AvailableArchs) > 0 {
		return fmt.Sprintf("%s: 镜像 %s 仅支持 %s 架构，与当前目标架构 %s 不匹配",
			ErrImagePlatformMismatch.Error(), e.Image, strings.Join(e.AvailableArchs, "/"), target)
	}
	return fmt.Sprintf("%s: 镜像 %s 不支持当前目标架构 %s", ErrImagePlatformMismatch.Error(), e.Image, target)
}

func (e *ImagePlatformMismatchError) Unwrap() error {
	return ErrImagePlatformMismatch
}

// IsImagePlatformMismatchError reports whether err indicates an image/platform architecture mismatch.
func IsImagePlatformMismatchError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, ErrImagePlatformMismatch) {
		return true
	}
	return isPlatformMismatchMessage(err.Error())
}

// FormatImagePlatformMismatchCause returns a concise failure cause for component build events.
func FormatImagePlatformMismatchCause(image string) string {
	return formatImagePlatformMismatchCauseForArch(image, runtime.GOARCH)
}

func formatImagePlatformMismatchCauseForArch(image, arch string) string {
	arch = effectiveTargetArch(arch)
	return fmt.Sprintf("镜像架构不匹配（当前构建节点架构为 %s），请更换支持 %s 的镜像或在对应架构节点上构建: %s", arch, arch, image)
}

func normalizeImageArch(arch string) string {
	switch strings.ToLower(strings.TrimSpace(arch)) {
	case "", "unknown":
		return ""
	case "x86_64", "x64":
		return "amd64"
	case "aarch64":
		return "arm64"
	default:
		return strings.ToLower(strings.TrimSpace(arch))
	}
}

func effectiveTargetArch(arch string) string {
	if normalized := normalizeImageArch(arch); normalized != "" {
		return normalized
	}
	return normalizeImageArch(runtime.GOARCH)
}

func targetPlatformForArch(arch string) ocispec.Platform {
	targetOS := "linux"
	if runtime.GOOS == "windows" {
		targetOS = "windows"
	}
	return platforms.Normalize(ocispec.Platform{
		OS:           targetOS,
		Architecture: effectiveTargetArch(arch),
	})
}

func isAttestationDescriptor(desc ocispec.Descriptor) bool {
	if desc.Annotations != nil && desc.Annotations["vnd.docker.reference.type"] == "attestation-manifest" {
		return true
	}
	if desc.Platform != nil && strings.EqualFold(desc.Platform.OS, "unknown") && strings.EqualFold(desc.Platform.Architecture, "unknown") {
		return true
	}
	return false
}

func selectPlatformManifestFromIndex(index ocispec.Index, targetArch, image string) (*ocispec.Descriptor, error) {
	wantArch := effectiveTargetArch(targetArch)
	targetPlatform := targetPlatformForArch(wantArch)
	platformMatcher := platforms.NewMatcher(targetPlatform)

	archSet := make(map[string]struct{})
	var selectedDesc *ocispec.Descriptor

	for idx := range index.Manifests {
		manifestDesc := &index.Manifests[idx]
		if isAttestationDescriptor(*manifestDesc) || manifestDesc.Platform == nil {
			continue
		}
		descArch := normalizeImageArch(manifestDesc.Platform.Architecture)
		if descArch != "" {
			archSet[descArch] = struct{}{}
		}
		if selectedDesc == nil {
			if platformMatcher.Match(*manifestDesc.Platform) {
				selectedDesc = manifestDesc
			} else if descArch == wantArch && (manifestDesc.Platform.OS == "" || strings.EqualFold(manifestDesc.Platform.OS, targetPlatform.OS)) {
				selectedDesc = manifestDesc
			}
		}
	}

	if selectedDesc != nil {
		return selectedDesc, nil
	}

	if len(archSet) > 0 {
		available := make([]string, 0, len(archSet))
		for arch := range archSet {
			available = append(available, arch)
		}
		sort.Strings(available)
		return nil, &ImagePlatformMismatchError{
			Image:          image,
			TargetArch:     wantArch,
			AvailableArchs: available,
		}
	}
	return nil, fmt.Errorf("no manifest found for platform %s/%s", targetPlatform.OS, targetPlatform.Architecture)
}

func validateSingleManifestImageArch(ociImage ocispec.Image, targetArch, image string) error {
	wantArch := effectiveTargetArch(targetArch)
	imgArch := normalizeImageArch(ociImage.Architecture)
	if imgArch == "" || imgArch == wantArch {
		return nil
	}
	return &ImagePlatformMismatchError{
		Image:          image,
		TargetArch:     wantArch,
		AvailableArchs: []string{imgArch},
	}
}

func isPlatformMismatchMessage(errMsg string) bool {
	lower := strings.ToLower(errMsg)
	return strings.Contains(lower, "no match for platform in manifest") ||
		strings.Contains(lower, "no match for platform") ||
		strings.Contains(lower, "no matching manifest") ||
		strings.Contains(lower, "no manifest found for platform") ||
		strings.Contains(lower, "does not match the specified platform") ||
		strings.Contains(lower, "does not match the detected host platform") ||
		strings.Contains(lower, "image might be filtered out") ||
		strings.Contains(lower, "镜像架构不匹配")
}

func enhanceImagePullError(err error, image string, logger event.Logger) error {
	return enhanceImagePullErrorForArch(err, image, runtime.GOARCH, logger)
}

func enhanceImagePullErrorForArch(err error, image, arch string, logger event.Logger) error {
	errMsg := err.Error()
	arch = effectiveTargetArch(arch)

	var userFriendlyMsg string
	var logMsg string
	var adviceMsg string
	isPlatformMismatch := false

	// 检查是否是goodrain.me相关的错误
	isGoodrainRepo := strings.Contains(image, "goodrain.me")

	switch {
	case errors.Is(err, ErrImagePlatformMismatch) || isPlatformMismatchMessage(errMsg):
		isPlatformMismatch = true
		userFriendlyMsg = fmt.Sprintf("镜像架构不匹配（当前构建节点架构为 %s）", arch)
		logMsg = fmt.Sprintf("Pull image %s failed: image platform does not match %s/%s: %s", image, runtime.GOOS, arch, errMsg)
		adviceMsg = fmt.Sprintf("请更换支持 %s 的镜像（或多架构镜像），或在对应架构节点上构建部署", arch)

	case strings.Contains(errMsg, "EOF"):
		if isGoodrainRepo {
			userFriendlyMsg = "连接goodrain.me镜像仓库时连接被意外中断"
			logMsg = fmt.Sprintf("Pull image %s failed: connection terminated unexpectedly (EOF)", image)
			adviceMsg = "请检查: 1) 网络连接是否稳定; 2) goodrain.me服务是否可访问; 3) 是否需要配置代理或DNS; 4) 建议更换镜像仓库地址"
		} else {
			userFriendlyMsg = "镜像仓库连接被意外中断"
			logMsg = fmt.Sprintf("Pull image %s failed: connection terminated unexpectedly (EOF)", image)
			adviceMsg = "请检查网络连接和镜像仓库服务状态"
		}

	case strings.Contains(errMsg, "context deadline exceeded") || strings.Contains(errMsg, "timeout"):
		if isGoodrainRepo {
			userFriendlyMsg = "连接goodrain.me镜像仓库超时"
			logMsg = fmt.Sprintf("Pull image %s failed: connection timeout", image)
			adviceMsg = "请检查: 1) 网络连接速度; 2) goodrain.me的可访问性; 3) 防火墙设置; 4) 建议更换为国内镜像仓库"
		} else {
			userFriendlyMsg = "镜像拉取超时"
			logMsg = fmt.Sprintf("Pull image %s failed: connection timeout", image)
			adviceMsg = "请检查网络连接速度和镜像仓库可访问性"
		}

	case strings.Contains(errMsg, "no such host") || strings.Contains(errMsg, "Name or service not known"):
		if isGoodrainRepo {
			userFriendlyMsg = "无法解析goodrain.me域名"
			logMsg = fmt.Sprintf("Pull image %s failed: DNS resolution failed for goodrain.me", image)
			adviceMsg = "请检查: 1) DNS配置是否正确; 2) 网络连接是否正常; 3) goodrain.me域名是否可访问; 4) 建议更换镜像仓库地址"
		} else {
			userFriendlyMsg = "无法解析镜像仓库域名"
			logMsg = fmt.Sprintf("Pull image %s failed: DNS resolution failed", image)
			adviceMsg = "请检查DNS配置和网络连接"
		}

	case strings.Contains(errMsg, "connection refused") || strings.Contains(errMsg, "Connection refused"):
		if isGoodrainRepo {
			userFriendlyMsg = "goodrain.me镜像仓库拒绝连接"
			logMsg = fmt.Sprintf("Pull image %s failed: connection refused by goodrain.me", image)
			adviceMsg = "请检查: 1) goodrain.me服务状态; 2) 网络连接; 3) 端口是否被阻止; 4) 建议更换镜像仓库地址"
		} else {
			userFriendlyMsg = "镜像仓库拒绝连接"
			logMsg = fmt.Sprintf("Pull image %s failed: connection refused", image)
			adviceMsg = "请检查镜像仓库服务状态和网络连接"
		}

	case strings.Contains(errMsg, "network is unreachable") || strings.Contains(errMsg, "Network is unreachable"):
		userFriendlyMsg = "网络不可达，无法连接到镜像仓库"
		logMsg = fmt.Sprintf("Pull image %s failed: network unreachable", image)
		adviceMsg = "请检查网络连接配置和路由设置"

	case strings.Contains(errMsg, "certificate verify failed") || strings.Contains(errMsg, "x509"):
		userFriendlyMsg = "镜像仓库SSL证书验证失败"
		logMsg = fmt.Sprintf("Pull image %s failed: SSL certificate verification failed", image)
		adviceMsg = "请检查镜像仓库SSL证书是否有效，或尝试使用HTTP协议"

	case strings.Contains(errMsg, "authentication failed") || strings.Contains(errMsg, "401") || strings.Contains(errMsg, "unauthorized"):
		userFriendlyMsg = "镜像仓库身份验证失败"
		logMsg = fmt.Sprintf("Pull image %s failed: authentication failed", image)
		adviceMsg = "请检查用户名密码或访问令牌是否正确"

	case strings.Contains(errMsg, "403") || strings.Contains(errMsg, "Forbidden"):
		userFriendlyMsg = "没有访问该镜像的权限"
		logMsg = fmt.Sprintf("Pull image %s failed: access forbidden", image)
		adviceMsg = "请检查是否有访问该镜像仓库的权限"

	case strings.Contains(errMsg, "404") || strings.Contains(errMsg, "not found"):
		userFriendlyMsg = "镜像不存在"
		logMsg = fmt.Sprintf("Pull image %s failed: image not found", image)
		adviceMsg = "请检查镜像名称和标签是否正确"

	case strings.Contains(errMsg, "proxyconnect") || strings.Contains(errMsg, "proxy"):
		userFriendlyMsg = "代理连接失败"
		logMsg = fmt.Sprintf("Pull image %s failed: proxy connection failed", image)
		adviceMsg = "请检查代理设置是否正确"

	default:
		if isGoodrainRepo {
			userFriendlyMsg = "从goodrain.me拉取镜像失败"
			logMsg = fmt.Sprintf("Pull image %s failed: %s", image, errMsg)
			adviceMsg = "建议更换镜像仓库地址，或检查goodrain.me的服务状态"
		} else {
			userFriendlyMsg = "镜像拉取失败"
			logMsg = fmt.Sprintf("Pull image %s failed: %s", image, errMsg)
			adviceMsg = "请检查镜像名称和网络连接"
		}
	}

	// 记录详细的错误日志
	logrus.Errorf("[ImagePull] %s", logMsg)
	printLog(logger, "error", fmt.Sprintf("%s: %s", userFriendlyMsg, adviceMsg), map[string]string{"step": "pullimage", "status": "failure"})

	// 返回用户友好的错误信息
	if isPlatformMismatch {
		return fmt.Errorf("%w: %s。%s。原始错误: %s", ErrImagePlatformMismatch, userFriendlyMsg, adviceMsg, errMsg)
	}
	return fmt.Errorf("%s。%s。原始错误: %s", userFriendlyMsg, adviceMsg, errMsg)
}
