// Copyright (C) 2014-2018 Goodrain Co., Ltd.
// RAINBOND, Application Management Platform

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package parser

import (
	"encoding/json"
	"errors"
	"fmt"
	"path"
	"path/filepath"
	"runtime"
	"strconv"
	"strings" //"github.com/docker/docker/client"

	"github.com/containerd/containerd"
	"github.com/containerd/containerd/content"
	"github.com/containerd/containerd/images"
	"github.com/distribution/reference" //"github.com/docker/docker/api/types"
	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/parser/types"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component/storage"
	"github.com/goodrain/rainbond/util"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
	"github.com/sirupsen/logrus"
	"golang.org/x/net/context"
)

// DockerRunOrImageParse docker run 命令解析或直接镜像名解析
type DockerRunOrImageParse struct {
	user, pass  string
	ports       map[int]*types.Port
	volumes     map[string]*types.Volume
	envs        map[string]*types.Env
	source      string
	serviceType string
	memory      int
	image       Image
	namespace   string
	targetArch  string
	args        []string
	command     []string
	workingDir  string
	tarImages   []*types.Image
	errors      []ParseError
	imageClient sources.ImageClient
	logger      event.Logger
}

// CreateDockerRunOrImageParse create parser
func CreateDockerRunOrImageParse(user, pass, source string, imageClient sources.ImageClient, logger event.Logger, namespace string) *DockerRunOrImageParse {
	source = strings.TrimSpace(source)
	return &DockerRunOrImageParse{
		user:        user,
		pass:        pass,
		source:      source,
		imageClient: imageClient,
		namespace:   namespace,
		ports:       make(map[int]*types.Port),
		volumes:     make(map[string]*types.Volume),
		envs:        make(map[string]*types.Env),
		logger:      logger,
	}
}

// SetTargetArch sets the target component architecture used to validate the image manifest.
func (d *DockerRunOrImageParse) SetTargetArch(arch string) {
	d.targetArch = strings.TrimSpace(arch)
}

// Parse 解码，获取镜像，解析镜像
// eg. docker run -it -p 80:80 nginx
func (d *DockerRunOrImageParse) Parse() ParseErrorList {
	if d.source == "" {
		d.errappend(Errorf(FatalError, "source can not be empty"))
		return d.errors
	}
	//docker run
	if strings.HasPrefix(d.source, "docker") {
		d.ParseDockerun(d.source)
		if d.image.String() == "" || d.image.String() == ":" {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像名称识别失败"), SolveAdvice("modify_image", "请确认输入DockerRun命令是否正确")))
			return d.errors
		}
		if _, err := reference.ParseAnyReference(d.image.String()); err != nil {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像名称(%s)不合法", d.image.String()), SolveAdvice("modify_image", "请确认输入DockerRun命令是否正确")))
			return d.errors
		}
	} else if strings.HasPrefix(d.source, "event") {
		eventID, valid := TarImageEventID(d.source)
		if !valid {
			d.errappend(ErrorAndSolve(FatalError, "无效的镜像上传事件", SolveAdvice("modify_image", "请重新选择上传文件")))
			return d.errors
		}
		tarPath := path.Join("/grdata/package_build/temp/events", eventID)
		err := storage.Default().StorageCli.DownloadDirToDir(tarPath, tarPath)
		files, _ := filepath.Glob(path.Join(tarPath, "*"))
		if len(files) == 1 {
			if !strings.HasSuffix(files[0], ".tar") && !strings.HasSuffix(files[0], ".tar.gz") {
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("文件格式不正确"), SolveAdvice("modify_image", "请确认上传的文件格式是否正确")))
				return d.errors
			}
		} else {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像文件数超出限制"), SolveAdvice("modify_image", "请确认上传文件数是否为1")))
			return d.errors
		}
		imageNames, err := d.imageClient.ImageLoad(files[0], d.logger)
		if err != nil {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像解析失败"), SolveAdvice("modify_image", "请检查上传的tar包是否正确")))
			return d.errors
		}
		// 检查是否加载了有效的镜像
		if len(imageNames) == 0 {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("tar包中没有找到有效的镜像"), SolveAdvice("modify_image", "请确认上传的tar包中包含有效的镜像文件")))
			return d.errors
		}
		// 过滤空镜像名并验证格式
		var validImageNames []string
		for _, imageName := range imageNames {
			if strings.TrimSpace(imageName) == "" {
				logrus.Warnf("skip empty image name from tar file")
				continue
			}
			if _, err := reference.ParseAnyReference(imageName); err != nil {
				logrus.Errorf("invalid image name format: %s, error: %v", imageName, err)
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像名称格式无效: %s", imageName), SolveAdvice("modify_image", "请确认tar包中的镜像格式是否正确")))
				return d.errors
			}
			validImageNames = append(validImageNames, imageName)
		}
		if len(validImageNames) == 0 {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("tar包中没有找到格式正确的镜像"), SolveAdvice("modify_image", "请确认上传的tar包中包含有效的镜像文件")))
			return d.errors
		}
		imageNames = validImageNames
		imagePrefix := path.Join(builder.REGISTRYDOMAIN, d.namespace)
		var tarImages []*types.Image
		for _, imageName := range imageNames {
			name := imageName
			tarImages = append(tarImages, &types.Image{
				Name:   name,
				Prefix: imagePrefix,
			})
		}
		d.tarImages = tarImages
		for _, imageName := range imageNames {
			imageList := strings.Split(imageName, "/")
			var newImageName string
			if len(imageList) == 1 {
				newImageName = path.Join(builder.REGISTRYDOMAIN, d.namespace, imageList[0])
			} else if len(imageList) == 2 {
				newImageName = path.Join(builder.REGISTRYDOMAIN, d.namespace, imageList[1])
			} else if len(imageList) == 3 {
				newImageName = path.Join(builder.REGISTRYDOMAIN, d.namespace, imageList[2])
			}
			err := d.imageClient.ImageTag(imageName, newImageName, d.logger, 3)
			if err != nil {
				logrus.Errorf("tag tar image failure: %v", err)
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像修改 tag 失败"), SolveAdvice("modify_image", "请联系平台管理员")))
				return d.errors
			}
			err = d.imageClient.ImagePush(newImageName, builder.REGISTRYUSER, builder.REGISTRYPASS, d.logger, 3)
			if err != nil {
				logrus.Errorf("load tar image push failure: %v", err)
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像push 失败"), SolveAdvice("modify_image", "请联系平台管理员")))
				return d.errors
			}
		}
		return d.errors
	} else {
		//else image
		_, err := reference.ParseAnyReference(d.source)
		if err != nil {
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("镜像名称(%s)不合法", d.image.String()), SolveAdvice("modify_image", "请确认输入镜像名是否正确")))
			return d.errors
		}
		d.image = ParseImageName(d.source)
	}
	// ========== 轻量级镜像元数据检测 ==========
	user := d.user
	pass := d.pass

	// 如果是内部镜像仓库，使用默认凭证
	if strings.HasPrefix(d.image.Source(), builder.REGISTRYDOMAIN) {
		if user == "" {
			user = builder.REGISTRYUSER
		}
		if pass == "" {
			pass = builder.REGISTRYPASS
		}
	}

	// 调用新方法获取元数据（轻量级，不下载镜像层）
	var imageConfig *ocispec.ImageConfig
	var err error
	if archClient, ok := d.imageClient.(sources.ArchAwareImageMetadataClient); ok {
		imageConfig, err = archClient.GetImageMetadataForArch(d.image.Source(), user, pass, d.targetArch, d.logger)
	} else {
		imageConfig, err = d.imageClient.GetImageMetadata(d.image.Source(), user, pass, d.logger)
	}
	if err != nil {
		var mismatchErr *sources.ImagePlatformMismatchError
		if errors.As(err, &mismatchErr) {
			targetArch := mismatchErr.TargetArch
			if targetArch == "" {
				targetArch = d.targetArch
			}
			if targetArch == "" {
				targetArch = runtime.GOARCH
			}
			errorInfo := fmt.Sprintf("镜像架构不匹配：当前目标架构为 %s，但镜像(%s)不支持该架构", targetArch, d.image.Source())
			if len(mismatchErr.AvailableArchs) > 0 {
				errorInfo = fmt.Sprintf("镜像架构不匹配：当前目标架构为 %s，但镜像(%s)仅支持 %s", targetArch, d.image.Source(), strings.Join(mismatchErr.AvailableArchs, "/"))
			}
			advice := fmt.Sprintf("请更换支持 %s 的镜像（或多架构镜像），或在对应架构环境下部署", targetArch)
			if d.logger != nil {
				d.logger.Error(fmt.Sprintf("%s。%s", errorInfo, advice), map[string]string{"step": "image-parse", "status": "failure"})
			}
			d.errappend(ErrorAndSolve(FatalError, errorInfo, SolveAdvice("modify_image", advice)))
			return d.errors
		}
		// 检测失败：记录警告但继续构建（降级策略）
		if d.logger != nil {
			d.logger.Info(
				fmt.Sprintf("无法获取镜像元数据: %v (将在部署时从实际镜像获取)", err),
				map[string]string{"step": "image-parse", "status": "warning"})
		}
		logrus.Warnf("[LightweightDetect] Failed to get metadata for %s: %v", d.image.Source(), err)
	} else {
		// 检测成功：提取元数据
		if d.logger != nil {
			d.logger.Info(
				fmt.Sprintf("成功获取镜像元数据: %s", d.image.Source()),
				map[string]string{"step": "image-parse"})
		}

		if imageConfig != nil {
			// 1. 提取环境变量
			for _, env := range imageConfig.Env {
				envInfo := strings.Split(env, "=")
				if len(envInfo) == 2 {
					// 只添加用户未明确指定的环境变量
					if _, exists := d.envs[envInfo[0]]; !exists {
						d.envs[envInfo[0]] = &types.Env{Name: envInfo[0], Value: envInfo[1]}
					}
				}
			}

			// 2. 提取卷信息
			for volumePath := range imageConfig.Volumes {
				if _, exists := d.volumes[volumePath]; !exists {
					d.volumes[volumePath] = &types.Volume{
						VolumePath: volumePath,
						VolumeType: model.ShareFileVolumeType.String(),
					}
				}
			}

			// 3. 提取暴露端口
			for portSpec := range imageConfig.ExposedPorts {
				// 解析端口格式：例如 "80/tcp" 或 "53/udp"
				parts := strings.Split(portSpec, "/")
				if len(parts) >= 1 {
					portNum, err := strconv.Atoi(parts[0])
					if err != nil {
						logrus.Warnf("[LightweightDetect] Invalid port format: %s", portSpec)
						continue
					}

					// 确定协议
					protocol := "tcp"
					if len(parts) >= 2 && parts[1] == "udp" {
						protocol = "udp"
					} else {
						protocol = GetPortProtocol(portNum)
					}

					// 更新或添加端口
					if existingPort, exists := d.ports[portNum]; exists {
						existingPort.Protocol = protocol
					} else {
						d.ports[portNum] = &types.Port{
							ContainerPort: portNum,
							Protocol:      protocol,
						}
					}
				}
			}

			logrus.Debugf("[LightweightDetect] Extracted: %d envs, %d volumes, %d ports",
				len(imageConfig.Env), len(imageConfig.Volumes), len(imageConfig.ExposedPorts))
		}
	}
	// ========== 元数据检测结束 ==========

	d.serviceType = DetermineDeployType(d.image)
	return d.errors
}

func isDockerRunBoolFlag(name string) bool {
	switch name {
	case "", "d", "detach", "i", "interactive", "t", "tty", "P", "publish-all",
		"rm", "init", "no-healthcheck", "oom-kill-disable", "privileged",
		"read-only", "sig-proxy":
		return true
	}
	if len(name) > 1 {
		for _, ch := range name {
			if ch != 'd' && ch != 'i' && ch != 't' && ch != 'P' {
				return false
			}
		}
		return true
	}
	return false
}

func (d *DockerRunOrImageParse) applyDockerRunFlagValue(name, val string) {
	switch name {
	case "e", "env":
		info := strings.SplitN(val, "=", 2)
		if len(info) == 2 && info[0] != "" {
			d.envs[info[0]] = &types.Env{Name: info[0], Value: info[1]}
		}
	case "p", "publish", "public":
		spec := strings.TrimSpace(val)
		if spec == "" {
			return
		}
		protocolOverride := ""
		if slash := strings.IndexByte(spec, '/'); slash >= 0 {
			protocolOverride = strings.ToLower(strings.TrimSpace(spec[slash+1:]))
			spec = spec[:slash]
		}
		parts := strings.Split(spec, ":")
		portStr := strings.TrimSpace(parts[len(parts)-1])
		port, err := strconv.Atoi(portStr)
		if err == nil && port > 0 {
			protocol := GetPortProtocol(port)
			if protocolOverride == "udp" {
				protocol = "udp"
			}
			d.ports[port] = &types.Port{ContainerPort: port, Protocol: protocol}
		}
	case "v", "volume":
		info := strings.Split(val, ":")
		if len(info) >= 2 && info[1] != "" {
			d.volumes[info[1]] = &types.Volume{VolumePath: info[1], VolumeType: model.ShareFileVolumeType.String()}
		} else if len(info) == 1 && info[0] != "" {
			d.volumes[info[0]] = &types.Volume{VolumePath: info[0], VolumeType: model.ShareFileVolumeType.String()}
		}
	case "memory", "m":
		d.memory = readmemory(val)
	case "entrypoint":
		if strings.TrimSpace(val) != "" {
			d.command = []string{val}
		}
	case "w", "workdir":
		if strings.TrimSpace(val) != "" {
			d.workingDir = val
		}
	}
}

// ParseDockerun parse docker run command
func (d *DockerRunOrImageParse) ParseDockerun(cmd string) {
	source, err := util.SplitShellWords(strings.TrimSpace(cmd))
	if err != nil {
		normalized := strings.ReplaceAll(strings.TrimSpace(cmd), "\r", " ")
		normalized = strings.ReplaceAll(normalized, "\n", " ")
		normalized = strings.ReplaceAll(normalized, "\t", " ")
		source = util.RemoveSpaces(strings.Split(normalized, " "))
	}

	var pendingFlag string
	seenRun := false
	for i, s := range source {
		if !seenRun && (s == "docker" || s == "run") {
			if s == "run" {
				seenRun = true
			}
			continue
		}
		if pendingFlag != "" {
			d.applyDockerRunFlagValue(pendingFlag, s)
			pendingFlag = ""
			continue
		}
		if strings.HasPrefix(s, "-") && s != "-" && s != "--" {
			flagBody := strings.TrimLeft(s, "-")
			if index := strings.IndexByte(flagBody, '='); index > 0 {
				flagName := flagBody[:index]
				flagVal := flagBody[index+1:]
				d.applyDockerRunFlagValue(flagName, flagVal)
				continue
			}
			if !isDockerRunBoolFlag(flagBody) {
				pendingFlag = flagBody
			}
			continue
		}
		if s == "--" {
			if i+1 < len(source) {
				d.image = ParseImageName(source[i+1])
				if i+2 < len(source) {
					d.args = source[i+2:]
				}
			}
			return
		}
		d.image = ParseImageName(s)
		if i+1 < len(source) {
			d.args = source[i+1:]
		}
		return
	}
}

func (d *DockerRunOrImageParse) errappend(pe ParseError) {
	d.errors = append(d.errors, pe)
}

// GetBranchs 获取分支列表
func (d *DockerRunOrImageParse) GetBranchs() []string {
	return nil
}

// GetPorts 获取端口列表
func (d *DockerRunOrImageParse) GetPorts() (ports []types.Port) {
	for _, cv := range d.ports {
		ports = append(ports, *cv)
	}
	return ports
}

// GetVolumes 获取存储列表
func (d *DockerRunOrImageParse) GetVolumes() (volumes []types.Volume) {
	for _, cv := range d.volumes {
		volumes = append(volumes, *cv)
	}
	return
}

// GetValid 获取源是否合法
func (d *DockerRunOrImageParse) GetValid() bool {
	return false
}

// GetEnvs 环境变量
func (d *DockerRunOrImageParse) GetEnvs() (envs []types.Env) {
	for _, cv := range d.envs {
		envs = append(envs, *cv)
	}
	return
}

// GetImage 获取镜像
func (d *DockerRunOrImageParse) GetImage() Image {
	return d.image
}

// GetArgs 启动参数
func (d *DockerRunOrImageParse) GetArgs() []string {
	return d.args
}

// GetCommand 容器入口命令 (对应 K8s container.command)
func (d *DockerRunOrImageParse) GetCommand() []string {
	return d.command
}

// GetWorkingDir 容器工作目录 (对应 K8s container.workingDir)
func (d *DockerRunOrImageParse) GetWorkingDir() string {
	return d.workingDir
}

// GetTarImages 获取 tar 包解析出来的镜像
func (d *DockerRunOrImageParse) GetTarImages() []*types.Image {
	return d.tarImages
}

// GetMemory 获取内存
func (d *DockerRunOrImageParse) GetMemory() int {
	return d.memory
}

// GetServiceInfo 获取service info
func (d *DockerRunOrImageParse) GetServiceInfo() []ServiceInfo {
	serviceInfo := ServiceInfo{
		Ports:       d.GetPorts(),
		Envs:        d.GetEnvs(),
		Volumes:     d.GetVolumes(),
		Image:       d.GetImage(),
		Args:        d.GetArgs(),
		Command:     d.GetCommand(),
		WorkingDir:  d.GetWorkingDir(),
		Branchs:     d.GetBranchs(),
		Memory:      d.memory,
		ServiceType: d.serviceType,
		OS:          runtime.GOOS,
		TarImages:   d.GetTarImages(),
	}
	if serviceInfo.Memory == 0 {
		serviceInfo.Memory = 512
	}
	return []ServiceInfo{serviceInfo}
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
