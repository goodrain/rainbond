package sources

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/containerd/containerd"
	ctrcontent "github.com/containerd/containerd/cmd/ctr/commands/content"
	"github.com/containerd/containerd/content"
	"github.com/containerd/containerd/errdefs"
	"github.com/containerd/containerd/images"
	"github.com/containerd/containerd/images/archive"
	"github.com/containerd/containerd/log"
	"github.com/containerd/containerd/namespaces"
	"github.com/containerd/containerd/pkg/progress"
	"github.com/containerd/containerd/platforms"
	"github.com/containerd/containerd/remotes"
	"github.com/containerd/containerd/remotes/docker"
	"github.com/containerd/containerd/remotes/docker/config"
	refdocker "github.com/distribution/reference"
	dockercli "github.com/docker/docker/client"
	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/mirror"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/util/criutil"
	"github.com/opencontainers/go-digest"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
	"github.com/pkg/errors"
	"github.com/sirupsen/logrus"
	"golang.org/x/sync/errgroup"
	"google.golang.org/grpc"
	runtimeapi "k8s.io/cri-api/pkg/apis/runtime/v1"
)

type containerdImageCliFactory struct{}

const (
	// imagePushAttempts 每种协议下的推送尝试次数
	imagePushAttempts = 3
	// imagePushRetryDelay 两次推送尝试之间的等待时间
	imagePushRetryDelay = 5 * time.Second
	// minImagePushTimeout 单次 ImagePush 的最短截止时间
	minImagePushTimeout = 30 * time.Minute
)

func (f containerdImageCliFactory) NewClient(endpoint string, timeout time.Duration) (ImageClient, error) {
	var (
		containerdCli *containerd.Client
		imageClient   runtimeapi.ImageServiceClient
		grpcConn      *grpc.ClientConn
		err           error
	)
	imageClient, grpcConn, err = criutil.GetImageClient(context.Background(), endpoint, time.Second*3)
	if err != nil {
		return nil, err
	}
	if os.Getenv("CONTAINERD_SOCK") != "" {
		endpoint = os.Getenv("CONTAINERD_SOCK")
	}
	containerdCli, err = containerd.New(endpoint, containerd.WithTimeout(timeout))
	if err != nil {
		return nil, err
	}
	return &containerdImageCliImpl{
		client:      containerdCli,
		conn:        grpcConn,
		imageClient: imageClient,
	}, nil
}

type containerdImageCliImpl struct {
	client      *containerd.Client
	conn        *grpc.ClientConn
	imageClient runtimeapi.ImageServiceClient
}

func (c *containerdImageCliImpl) CheckIfImageExists(imageName string) (imageRef string, exists bool, err error) {
	named, err := refdocker.ParseDockerRef(imageName)
	if err != nil {
		return "", false, fmt.Errorf("parse image %s: %v", imageName, err)
	}
	imageFullName := named.String()
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	containers, err := c.imageClient.ListImages(ctx, &runtimeapi.ListImagesRequest{})
	if err != nil {
		return imageFullName, false, err
	}
	if len(containers.GetImages()) > 0 {
		for _, image := range containers.GetImages() {
			for _, repoTag := range image.GetRepoTags() {
				if repoTag == imageFullName {
					return imageFullName, true, nil
				}
			}
		}
	}
	return imageFullName, false, nil
}

func (c *containerdImageCliImpl) GetContainerdClient() *containerd.Client {
	return c.client
}

func (c *containerdImageCliImpl) GetDockerClient() *dockercli.Client {
	return nil
}

func (c *containerdImageCliImpl) ImagePull(image string, username, password string, logger event.Logger, timeout int) (*ocispec.ImageConfig, error) {
	printLog(logger, "info", fmt.Sprintf("start get image:%s", image), map[string]string{"step": "pullimage"})
	named, err := refdocker.ParseDockerRef(image)
	if err != nil {
		return nil, err
	}
	reference := named.String()
	ongoing := NewJobs(reference)
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	pctx, stopProgress := context.WithCancel(ctx)
	progress := make(chan struct{})

	go func() {
		ShowProgress(pctx, ongoing, c.client.ContentStore(), logger)
		close(progress)
	}()
	h := images.HandlerFunc(func(ctx context.Context, desc ocispec.Descriptor) ([]ocispec.Descriptor, error) {
		if desc.MediaType != images.MediaTypeDockerSchema1Manifest {
			ongoing.Add(desc)
		}
		return nil, nil
	})
	defaultTLS := &tls.Config{
		InsecureSkipVerify: true,
	}
	hostOpt := config.HostOptions{}
	hostOpt.DefaultTLS = defaultTLS
	hostOpt.Credentials = func(host string) (string, string, error) {
		return username, password, nil
	}
	Tracker := docker.NewInMemoryTracker()
	// docker.io 镜像优先尝试动态 mirror，全部失败自动回退上游 registry。
	dynamicMirrors := mirror.Default().Mirrors()
	options := docker.ResolverOptions{
		Tracker: Tracker,
		Hosts:   mirrorRegistryHosts(dynamicMirrors, config.ConfigureHosts(pctx, hostOpt)),
	}

	platformMC := platforms.Ordered([]ocispec.Platform{platforms.DefaultSpec()}...)
	opts := []containerd.RemoteOpt{
		containerd.WithImageHandler(h),
		//nolint:staticcheck
		containerd.WithSchema1Conversion, //lint:ignore SA1019 nerdctl should support schema1 as well.
		containerd.WithPlatformMatcher(platformMC),
		containerd.WithResolver(docker.NewResolver(options)),
	}
	var img containerd.Image
	img, err = c.client.Pull(pctx, reference, opts...)
	if err != nil {
		logrus.Infof("pull image failure with HTTPS, try HTTP protocol")
		printLog(logger, "warn", fmt.Sprintf("HTTPS镜像拉取失败，尝试HTTP协议: %s", err.Error()), map[string]string{"step": "pullimage"})
		hostOpt.DefaultScheme = "http"
		hostOpt.DefaultTLS = nil
		options := docker.ResolverOptions{
			Tracker: Tracker,
			Hosts:   mirrorRegistryHosts(dynamicMirrors, config.ConfigureHosts(pctx, hostOpt)),
		}
		opts = []containerd.RemoteOpt{
			containerd.WithImageHandler(h),
			//nolint:staticcheck
			containerd.WithSchema1Conversion, //lint:ignore SA1019 nerdctl should support schema1 as well.
			containerd.WithPlatformMatcher(platformMC),
			containerd.WithResolver(docker.NewResolver(options)),
		}
		img, err = c.client.Pull(pctx, reference, opts...)
	}
	stopProgress()
	if err != nil {
		// 增强错误处理，提供更详细的错误信息
		enhancedErr := c.enhanceImagePullError(err, reference, logger)
		return nil, enhancedErr
	}
	<-progress
	printLog(logger, "info", fmt.Sprintf("Success Pull Image：%s", reference), map[string]string{"step": "pullimage"})
	return getImageConfig(ctx, img)
}

// enhanceImagePullError 增强镜像拉取错误信息，提供更详细的错误描述和解决建议
func (c *containerdImageCliImpl) enhanceImagePullError(err error, image string, logger event.Logger) error {
	errMsg := err.Error()
	var userFriendlyMsg string
	var logMsg string
	var adviceMsg string

	// 检查是否是goodrain.me相关的错误
	isGoodrainRepo := strings.Contains(image, "goodrain.me")

	switch {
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
	return fmt.Errorf("%s。%s。原始错误: %s", userFriendlyMsg, adviceMsg, errMsg)
}

// Helper function to check if the error is protocol related
func isProtocolError(err error) bool {
	return strings.Contains(err.Error(), "invalid protocol") || strings.Contains(err.Error(), "unsupported protocol scheme")
}

func getImageConfig(ctx context.Context, image containerd.Image) (*ocispec.ImageConfig, error) {
	desc, err := image.Config(ctx)
	if err != nil {
		return nil, err
	}
	switch desc.MediaType {
	case ocispec.MediaTypeImageConfig, images.MediaTypeDockerSchema2Config:
		var ocispecImage ocispec.Image
		b, err := content.ReadBlob(ctx, image.ContentStore(), desc)
		if err != nil {
			return nil, err
		}

		if err := json.Unmarshal(b, &ocispecImage); err != nil {
			return nil, err
		}
		return &ocispecImage.Config, nil
	default:
		return nil, fmt.Errorf("unknown media type %q", desc.MediaType)
	}
}

func (c *containerdImageCliImpl) ImagePush(image, user, pass string, logger event.Logger, timeout int) error {
	printLog(logger, "info", fmt.Sprintf("开始推送镜像：%s", image), map[string]string{"step": "pushimage"})

	hostOptions := config.HostOptions{
		DefaultTLS: &tls.Config{
			InsecureSkipVerify: true,
		},
		Credentials: func(host string) (string, string, error) {
			return user, pass, nil
		},
	}

	named, err := refdocker.ParseDockerRef(image)
	if err != nil {
		return errors.Wrap(err, "解析镜像引用失败")
	}
	reference := named.String()
	ctx := namespaces.WithNamespace(context.Background(), Namespace)

	// 获取镜像并进行验证
	img, err := c.client.ImageService().Get(ctx, reference)
	if err != nil {
		return errors.Wrap(err, "无法获取镜像清单")
	}
	desc := img.Target
	cs := c.client.ContentStore()

	// 获取子镜像清单
	manifests, err := images.Children(ctx, cs, desc)
	if err != nil {
		return errors.Wrap(err, "获取镜像子清单失败")
	}

	matcher := platforms.NewMatcher(platforms.DefaultSpec())
	for _, manifest := range manifests {
		if manifest.Platform != nil && matcher.Match(*manifest.Platform) {
			desc = manifest
			break
		}
	}

	// 整个推送设置截止时间。containerd 的推送在远端异常时可能无限等待，
	// 没有截止时间会让分享任务永远停在“同步中”。timeout 单位为分钟，
	// 与 docker 实现一致；部分调用方传入的值较小，这里保底 30 分钟，避免误伤慢速推送。
	pushTimeout := time.Duration(timeout) * time.Minute
	if pushTimeout < minImagePushTimeout {
		pushTimeout = minImagePushTimeout
	}
	pushCtx, cancel := context.WithTimeout(ctx, pushTimeout)
	defer cancel()
	scope := fmt.Sprintf("repository:%s:%s", named.Name(), "push")

	// pushOnce 每次调用都使用全新的 tracker 和 resolver。
	// 共用 tracker 时，上一次失败会把未完成的层留在“上传中”状态，
	// 重试时 containerd 会认为该层仍在被其他推送上传，从而无限等待。
	pushOnce := func(scheme string) error {
		tracker := docker.NewInMemoryTracker()
		ongoing := newPushJobs(tracker)
		opts := hostOptions
		opts.DefaultScheme = scheme
		resolver := docker.NewResolver(docker.ResolverOptions{
			Tracker: tracker,
			Hosts:   config.ConfigureHosts(pushCtx, opts),
		})

		eg, egCtx := errgroup.WithContext(docker.WithScope(pushCtx, scope))
		doneCh := make(chan struct{})

		eg.Go(func() error {
			defer close(doneCh)
			jobHandler := images.HandlerFunc(func(ctx context.Context, desc ocispec.Descriptor) ([]ocispec.Descriptor, error) {
				ongoing.add(remotes.MakeRefKey(ctx, desc))
				return nil, nil
			})
			return c.client.Push(egCtx, reference, desc,
				containerd.WithResolver(resolver),
				containerd.WithImageHandler(jobHandler),
			)
		})

		// 进度显示任务
		eg.Go(func() error {
			ticker := time.NewTicker(100 * time.Millisecond)
			defer ticker.Stop()
			start := time.Now()
			done := false
			for {
				select {
				case <-ticker.C:
					Display(ongoing.status(), start, logger)
					if done {
						return nil
					}
				case <-doneCh:
					done = true
				case <-egCtx.Done():
					done = true
				}
			}
		})
		return eg.Wait()
	}

	pushWithRetry := func(scheme string) error {
		var lastErr error
		for attempt := 1; attempt <= imagePushAttempts; attempt++ {
			lastErr = pushOnce(scheme)
			if lastErr == nil {
				return nil
			}
			logrus.Warnf("push image %s over %s failed (attempt %d/%d): %v", reference, scheme, attempt, imagePushAttempts, lastErr)
			if pushCtx.Err() != nil {
				return lastErr
			}
			if attempt < imagePushAttempts {
				printLog(logger, "warn", fmt.Sprintf("推送失败，重试中... (%d/%d)：%s", attempt, imagePushAttempts, lastErr.Error()), map[string]string{"step": "pushimage"})
				select {
				case <-time.After(imagePushRetryDelay):
				case <-pushCtx.Done():
					return lastErr
				}
			}
		}
		return lastErr
	}

	// 先尝试 HTTPS
	err = pushWithRetry("https")
	if err != nil && pushCtx.Err() == nil {
		// 如果是协议相关错误，尝试降级为 HTTP
		printLog(logger, "warn", fmt.Sprintf("HTTPS 推送失败，尝试使用 HTTP：%s", err.Error()), map[string]string{"step": "pushimage"})
		err = pushWithRetry("http")
	}

	if err != nil {
		if pushCtx.Err() != nil {
			err = errors.Wrapf(err, "推送超时（%s）", pushTimeout)
		}
		logrus.Errorf("push image %s failed: %v", reference, err)
		return errors.Wrap(err, "推送失败")
	}

	printLog(logger, "info", fmt.Sprintf("成功推送镜像：%s", reference), map[string]string{"step": "pushimage"})
	return nil
}

// ImageTag change docker image tag
func (c *containerdImageCliImpl) ImageTag(source, target string, logger event.Logger, timeout int) error {
	srcNamed, err := refdocker.ParseDockerRef(source)
	if err != nil {
		return err
	}
	srcImage := srcNamed.String()
	targetNamed, err := refdocker.ParseDockerRef(target)
	if err != nil {
		return err
	}
	targetImage := targetNamed.String()
	logrus.Infof("change image tag：%s -> %s", srcImage, targetImage)
	printLog(logger, "info", fmt.Sprintf("change image tag：%s -> %s", source, target), map[string]string{"step": "changetag"})
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	imageService := c.client.ImageService()
	image, err := imageService.Get(ctx, srcImage)
	if err != nil {
		logrus.Errorf("imagetag imageService Get error: %s", err.Error())
		return err
	}
	image.Name = targetImage
	if _, err = imageService.Create(ctx, image); err != nil {
		if errdefs.IsAlreadyExists(err) {
			if err = imageService.Delete(ctx, image.Name); err != nil {
				logrus.Errorf("imagetag imageService Delete error: %s", err.Error())
				return err
			}
			if _, err = imageService.Create(ctx, image); err != nil {
				logrus.Errorf("imageService Create error: %s", err.Error())
				return err
			}
		} else {
			logrus.Errorf("imagetag imageService Create error: %s", err.Error())
			return err
		}
	}
	logrus.Info("change image tag success")
	printLog(logger, "info", "change image tag success", map[string]string{"step": "changetag"})
	return nil
}

// ImagesPullAndPush Used to process mirroring of non local components, example: builder, runner, /rbd-mesh-data-panel
func (c *containerdImageCliImpl) ImagesPullAndPush(sourceImage, targetImage, username, password string, logger event.Logger) error {
	sourceImage, exists, err := c.CheckIfImageExists(sourceImage)
	if err != nil {
		logrus.Errorf("failed to check whether the builder mirror exists: %s", err.Error())
		return err
	}
	logrus.Infof("source image %v, targetImage %v, exists %v", sourceImage, targetImage, exists)
	if !exists {
		hubUser, hubPass := builder.GetImageUserInfoV2(sourceImage, username, password)
		if _, err := c.ImagePull(targetImage, username, password, logger, 15); err != nil {
			printLog(logger, "error", fmt.Sprintf("pull image %s failed %v", targetImage, err), map[string]string{"step": "builder-exector", "status": "failure"})
			return err
		}
		if err := c.ImageTag(targetImage, sourceImage, logger, 15); err != nil {
			printLog(logger, "error", fmt.Sprintf("change image tag %s to %s failed", targetImage, sourceImage), map[string]string{"step": "builder-exector", "status": "failure"})
			return err
		}
		if err := c.ImagePush(sourceImage, hubUser, hubPass, logger, 15); err != nil {
			printLog(logger, "error", fmt.Sprintf("push image %s failed %v", sourceImage, err), map[string]string{"step": "builder-exector", "status": "failure"})
			return err
		}
	}
	return nil
}

// ImageRemove remove image
func (c *containerdImageCliImpl) ImageRemove(image string) error {
	named, err := refdocker.ParseDockerRef(image)
	if err != nil {
		return err
	}
	reference := named.String()
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	imageStore := c.client.ImageService()
	err = imageStore.Delete(ctx, reference)
	if err != nil {
		logrus.Errorf("image remove ")
	}
	return err
}

// ImageSave save image to tar file
// destination destination file name eg. /tmp/xxx.tar
func (c *containerdImageCliImpl) ImageSave(image, destination string) error {
	named, err := refdocker.ParseDockerRef(image)
	if err != nil {
		return err
	}
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	var exportOpts = []archive.ExportOpt{archive.WithImage(c.client.ImageService(), named.String())}
	w, err := os.Create(destination)
	if err != nil {
		return err
	}
	defer w.Close()
	return c.client.Export(ctx, w, exportOpts...)
}

// TrustedImagePush push image to trusted registry
func (c *containerdImageCliImpl) TrustedImagePush(image, user, pass string, logger event.Logger, timeout int) error {
	if err := CheckTrustedRepositories(image, user, pass); err != nil {
		return err
	}
	return c.ImagePush(image, user, pass, logger, timeout)
}

// ImageLoad load image from  tar file
// destination destination file name eg. /tmp/xxx.tar
func (c *containerdImageCliImpl) ImageLoad(tarFile string, logger event.Logger) ([]string, error) {
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	reader, err := os.OpenFile(tarFile, os.O_RDONLY, 0644)
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	imgs, err := c.client.Import(ctx, reader)
	if err != nil {
		return nil, err
	}
	var imageNames []string
	for _, img := range imgs {
		imageNames = append(imageNames, img.Name)
	}
	return imageNames, nil
}

// ShowProgress continuously updates the output with job progress
// by checking status in the content store.
func ShowProgress(ctx context.Context, ongoing *Jobs, cs content.Store, logger event.Logger) {
	var (
		ticker   = time.NewTicker(500 * time.Millisecond)
		start    = time.Now()
		statuses = map[string]ctrcontent.StatusInfo{}
		emitted  = map[string]ctrcontent.StatusInfo{}
		done     bool
	)
	defer ticker.Stop()
outer:
	for {
		select {
		case <-ticker.C:
			resolved := "resolved"
			if !ongoing.IsResolved() {
				resolved = "resolving"
			}
			statuses[ongoing.name] = ctrcontent.StatusInfo{
				Ref:    ongoing.name,
				Status: ctrcontent.StatusInfoStatus(resolved),
			}
			keys := []string{ongoing.name}

			activeSeen := map[string]struct{}{}
			if !done {
				actives, err := cs.ListStatuses(ctx, "")
				if err != nil {
					log.G(ctx).WithError(err).Error("active check failed")
					continue
				}
				// update status of active entries!
				for _, active := range actives {
					statuses[active.Ref] = ctrcontent.StatusInfo{
						Ref:       active.Ref,
						Status:    "downloading",
						Offset:    active.Offset,
						Total:     active.Total,
						StartedAt: active.StartedAt,
						UpdatedAt: active.UpdatedAt,
					}
					activeSeen[active.Ref] = struct{}{}
				}
			}

			// now, update the items in jobs that are not in active
			for _, j := range ongoing.Jobs() {
				key := remotes.MakeRefKey(ctx, j)
				keys = append(keys, key)
				if _, ok := activeSeen[key]; ok {
					continue
				}

				status, ok := statuses[key]
				if !done && (!ok || status.Status == "downloading") {
					info, err := cs.Info(ctx, j.Digest)
					if err != nil {
						if !errdefs.IsNotFound(err) {
							log.G(ctx).WithError(err).Errorf("failed to get content info")
							continue outer
						} else {
							statuses[key] = ctrcontent.StatusInfo{
								Ref:    key,
								Status: "waiting",
							}
						}
					} else if info.CreatedAt.After(start) {
						statuses[key] = ctrcontent.StatusInfo{
							Ref:       key,
							Status:    "done",
							Offset:    info.Size,
							Total:     info.Size,
							UpdatedAt: info.CreatedAt,
						}
					} else {
						statuses[key] = ctrcontent.StatusInfo{
							Ref:    key,
							Status: "exists",
						}
					}
				} else if done {
					if ok {
						if status.Status != "done" && status.Status != "exists" {
							status.Status = "done"
							statuses[key] = status
						}
					} else {
						statuses[key] = ctrcontent.StatusInfo{
							Ref:    key,
							Status: "done",
						}
					}
				}
			}
			var changed []ctrcontent.StatusInfo
			for _, key := range keys {
				status := statuses[key]
				if !statusInfoChanged(emitted[key], status) {
					continue
				}
				emitted[key] = status
				changed = append(changed, status)
			}

			Display(changed, start, logger)

			if done {
				//tt.Flush()
				return
			}
		case <-ctx.Done():
			done = true // allow ui to update once more
		}
	}
}

// Jobs provides a way of identifying the download keys for a particular task
// encountering during the pull walk.
//
// This is very minimal and will probably be replaced with something more
// featured.
type Jobs struct {
	name     string
	added    map[digest.Digest]struct{}
	descs    []ocispec.Descriptor
	mu       sync.Mutex
	resolved bool
}

// NewJobs creates a new instance of the job status tracker
func NewJobs(name string) *Jobs {
	return &Jobs{
		name:  name,
		added: map[digest.Digest]struct{}{},
	}
}

// Add adds a descriptor to be tracked
func (j *Jobs) Add(desc ocispec.Descriptor) {
	j.mu.Lock()
	defer j.mu.Unlock()
	j.resolved = true

	if _, ok := j.added[desc.Digest]; ok {
		return
	}
	j.descs = append(j.descs, desc)
	j.added[desc.Digest] = struct{}{}
}

// Jobs returns a list of all tracked descriptors
func (j *Jobs) Jobs() []ocispec.Descriptor {
	j.mu.Lock()
	defer j.mu.Unlock()

	var descs []ocispec.Descriptor
	return append(descs, j.descs...)
}

// IsResolved checks whether a descriptor has been resolved
func (j *Jobs) IsResolved() bool {
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.resolved
}

// statusInfoChanged reports whether a status update carries new information
// worth emitting to the event log. The progress ticker fires on a fixed
// interval, so without this check the same "resolving"/"waiting" line would
// be appended to the build log on every tick.
func statusInfoChanged(prev, cur ctrcontent.StatusInfo) bool {
	return prev.Status != cur.Status || prev.Offset != cur.Offset || prev.Total != cur.Total
}

// Display pretty prints out the download or upload progress
func Display(statuses []ctrcontent.StatusInfo, start time.Time, logger event.Logger) {
	var total int64
	for _, status := range statuses {
		total += status.Offset
		elapsed := fmt.Sprintf("elapsed: %-4.1fs\ttotal: %7.6v\t(%v)\t\n",
			time.Since(start).Seconds(),
			// TODO(stevvooe): These calculations are actually way off.
			// Need to account for previously downloaded data. These
			// will basically be right for a download the first time
			// but will be skewed if restarting, as it includes the
			// data into the start time before.
			progress.Bytes(total),
			progress.NewBytesPerSecond(total, time.Since(start)))
		switch status.Status {
		case "downloading", "uploading":
			var bar progress.Bar
			if status.Total > 0.0 {
				bar = progress.Bar(float64(status.Offset) / float64(status.Total))
			}
			barFormat := fmt.Sprintf("%40r\t%8.8s/%s\t%s", bar, progress.Bytes(status.Offset), progress.Bytes(status.Total), elapsed)
			containerdLogFormat(status, barFormat, logger)
		case "resolving", "waiting":
			bar := progress.Bar(0.0)
			barFormat := fmt.Sprintf("%40r\t%s", bar, elapsed)
			containerdLogFormat(status, barFormat, logger)
		default:
			bar := progress.Bar(1.0)
			barFormat := fmt.Sprintf("%40r\t%s", bar, elapsed)
			containerdLogFormat(status, barFormat, logger)
		}
	}
}

func containerdLogFormat(status ctrcontent.StatusInfo, barFormat string, logger event.Logger) {
	var jm JSONMessage
	jm = JSONMessage{
		Status: string(status.Status),
		Progress: &JSONProgress{
			Current: status.Offset,
			Total:   status.Total,
		},
		ProgressMessage: barFormat,
		ID:              status.Ref,
	}
	printLog(logger, "debug", jm.JSONString(), map[string]string{"step": "progress"})
}

// GetImageMetadata 轻量级获取镜像元数据（不下载镜像层）
// 只下载 manifest 和 config blob（通常 < 20KB），不下载完整镜像层
func (c *containerdImageCliImpl) GetImageMetadata(image string, username, password string, logger event.Logger) (*ocispec.ImageConfig, error) {
	// 1. 解析镜像引用
	named, err := refdocker.ParseDockerRef(image)
	if err != nil {
		return nil, fmt.Errorf("parse image reference: %w", err)
	}
	reference := named.String()

	// 2. 配置上下文和超时
	ctx := namespaces.WithNamespace(context.Background(), Namespace)
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()

	// 3. 配置认证和 TLS（复用现有逻辑）
	hostOpt := config.HostOptions{
		DefaultTLS: &tls.Config{InsecureSkipVerify: true},
		Credentials: func(host string) (string, string, error) {
			return username, password, nil
		},
	}

	// 4. 创建 Resolver
	options := docker.ResolverOptions{
		Hosts: config.ConfigureHosts(ctx, hostOpt),
	}
	resolver := docker.NewResolver(options)

	// 5. 获取 Manifest（轻量级）
	_, desc, err := resolver.Resolve(ctx, reference)
	if err != nil {
		// 尝试 HTTP 降级
		printLog(logger, "debug", "尝试使用 HTTP 协议获取镜像元数据", map[string]string{"step": "metadata-fetch"})
		hostOpt.DefaultScheme = "http"
		options.Hosts = config.ConfigureHosts(ctx, hostOpt)
		resolver = docker.NewResolver(options)
		_, desc, err = resolver.Resolve(ctx, reference)
		if err != nil {
			return nil, fmt.Errorf("resolve image: %w", err)
		}
	}

	// 6. 创建 Fetcher
	fetcher, err := resolver.Fetcher(ctx, reference)
	if err != nil {
		return nil, fmt.Errorf("get fetcher: %w", err)
	}

	// 7. 下载 Manifest 内容
	manifestReader, err := fetcher.Fetch(ctx, desc)
	if err != nil {
		return nil, fmt.Errorf("fetch manifest: %w", err)
	}
	defer manifestReader.Close()

	manifestBytes, err := io.ReadAll(manifestReader)
	if err != nil {
		return nil, fmt.Errorf("read manifest: %w", err)
	}

	// 8. 检查是否为 Image Index (多架构镜像)
	var finalManifest ocispec.Manifest
	switch desc.MediaType {
	case images.MediaTypeDockerSchema2ManifestList, ocispec.MediaTypeImageIndex:
		// 多架构镜像，需要选择当前平台的 manifest
		printLog(logger, "debug", "检测到多架构镜像，正在选择当前平台的 manifest", map[string]string{"step": "metadata-fetch"})

		var index ocispec.Index
		if err := json.Unmarshal(manifestBytes, &index); err != nil {
			return nil, fmt.Errorf("unmarshal image index: %w", err)
		}

		// 使用 platforms.DefaultSpec() 匹配当前平台
		platformMatcher := platforms.NewMatcher(platforms.DefaultSpec())
		var selectedDesc *ocispec.Descriptor
		for _, manifestDesc := range index.Manifests {
			if manifestDesc.Platform != nil && platformMatcher.Match(*manifestDesc.Platform) {
				selectedDesc = &manifestDesc
				break
			}
		}

		if selectedDesc == nil {
			return nil, fmt.Errorf("no manifest found for platform %s", platforms.DefaultSpec())
		}

		printLog(logger, "debug",
			fmt.Sprintf("选择平台: %s/%s", selectedDesc.Platform.OS, selectedDesc.Platform.Architecture),
			map[string]string{"step": "metadata-fetch"})

		// 下载选中平台的 manifest
		platformManifestReader, err := fetcher.Fetch(ctx, *selectedDesc)
		if err != nil {
			return nil, fmt.Errorf("fetch platform manifest: %w", err)
		}
		defer platformManifestReader.Close()

		platformManifestBytes, err := io.ReadAll(platformManifestReader)
		if err != nil {
			return nil, fmt.Errorf("read platform manifest: %w", err)
		}

		if err := json.Unmarshal(platformManifestBytes, &finalManifest); err != nil {
			return nil, fmt.Errorf("unmarshal platform manifest: %w", err)
		}

	case images.MediaTypeDockerSchema2Manifest, ocispec.MediaTypeImageManifest:
		// 单架构镜像，直接解析
		if err := json.Unmarshal(manifestBytes, &finalManifest); err != nil {
			return nil, fmt.Errorf("unmarshal manifest: %w", err)
		}

	default:
		return nil, fmt.Errorf("unsupported manifest media type: %s", desc.MediaType)
	}

	// 9. 下载 Config Blob（关键：只下载配置，不下载层）
	configReader, err := fetcher.Fetch(ctx, finalManifest.Config)
	if err != nil {
		return nil, fmt.Errorf("fetch config blob: %w", err)
	}
	defer configReader.Close()

	// 读取 config blob，并验证大小
	configBytes, err := io.ReadAll(configReader)
	if err != nil {
		return nil, fmt.Errorf("read config blob: %w", err)
	}

	// 验证读取的数据是否完整
	if int64(len(configBytes)) != finalManifest.Config.Size {
		logrus.Warnf("[GetImageMetadata] Config size mismatch: expected %d, got %d", finalManifest.Config.Size, len(configBytes))
	}

	// 检查是否为空
	if len(configBytes) == 0 {
		return nil, fmt.Errorf("config blob is empty")
	}

	// 10. 解析 Config 得到元数据
	var ociImage ocispec.Image
	if err := json.Unmarshal(configBytes, &ociImage); err != nil {
		// 输出前200字节用于调试
		debugStr := string(configBytes)
		if len(debugStr) > 200 {
			debugStr = debugStr[:200] + "..."
		}
		logrus.Errorf("[GetImageMetadata] Failed to unmarshal config (size: %d): %v, content: %s", len(configBytes), err, debugStr)
		return nil, fmt.Errorf("unmarshal image config (size: %d bytes): %w", len(configBytes), err)
	}

	// 11. 记录成功日志
	printLog(logger, "info",
		fmt.Sprintf("成功获取镜像元数据 (下载 %d bytes)", len(manifestBytes)+len(configBytes)),
		map[string]string{"step": "metadata-fetch"})

	return &ociImage.Config, nil
}

// staticContentProvider 提供静态内容的 content.Provider 实现
type staticContentProvider struct {
	data []byte
}

func (s *staticContentProvider) ReaderAt(ctx context.Context, desc ocispec.Descriptor) (content.ReaderAt, error) {
	return &staticReaderAt{data: s.data}, nil
}

type staticReaderAt struct {
	data []byte
}

func (s *staticReaderAt) ReadAt(p []byte, off int64) (n int, err error) {
	if off >= int64(len(s.data)) {
		return 0, io.EOF
	}
	n = copy(p, s.data[off:])
	if n < len(p) {
		err = io.EOF
	}
	return n, err
}

func (s *staticReaderAt) Size() int64 {
	return int64(len(s.data))
}

func (s *staticReaderAt) Close() error {
	return nil
}
