package exector

import (
	"context"
	"fmt"
	"io"
	"io/ioutil"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/docker/distribution/reference"
	humanize "github.com/dustin/go-humanize"
	"github.com/goodrain/rainbond-operator/util/constants"
	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/builder/sourceutil"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/util"
	utils "github.com/goodrain/rainbond/util"
	platformconstants "github.com/goodrain/rainbond/util/constants"
	"github.com/sirupsen/logrus"
	"github.com/tidwall/gjson"
	"k8s.io/client-go/kubernetes"
)

type vmBuildMedia string

const (
	vmBuildMediaISO  vmBuildMedia = "iso"
	vmBuildMediaDisk vmBuildMedia = "disk"
)

type vmDiskBuildStrategy string

const (
	vmDiskBuildStrategyDirect       vmDiskBuildStrategy = "direct"
	vmDiskBuildStrategyValidateDisk vmDiskBuildStrategy = "validate-disk"
	vmDiskBuildStrategyValidateVMDK vmDiskBuildStrategy = "validate-vmdk"
	vmDiskBuildStrategyHTTPArtifact vmDiskBuildStrategy = "http-artifact"
)

const defaultVMQCOW2ConverterImage = platformconstants.VMQCOW2ConverterImage
const defaultVMHTTPArtifactImage = platformconstants.VMHTTPArtifactImage
const defaultVMDownloadProgressInterval = 10 * time.Second
const defaultVMDownloadProgressBytes int64 = 512 * 1024 * 1024

var vmISODockerfileTmpl = `
FROM scratch
COPY --chown=107:107 ${VM_PATH} /disk/
`

var vmDiskDockerfileTmpl = `
FROM scratch
ADD --chown=107:107 ${VM_PATH} /disk/
`

var vmHTTPArtifactDockerfileTmpl = `
FROM ${ARTIFACT_IMAGE}
COPY ${VM_PATH} /disk/disk.img.gz
RUN ln -sf /disk/disk.img.gz /usr/share/nginx/html/disk.img.gz && printf 'server {\n  listen 80;\n  root /usr/share/nginx/html;\n  location /disk.img.gz {\n    add_header Content-Type application/gzip;\n    try_files /disk.img.gz =404;\n  }\n}\n' > /etc/nginx/conf.d/default.conf
`

// Probe the actual format and reject external dependencies before publication.
// RAW and VHD do not implement qemu-img check; the other supported formats do.
// No disk data is rewritten here: CDI owns conversion into the persistent disk.
var vmDiskValidationDockerfileTmpl = `
FROM ${CONVERTER_IMAGE} AS validate
WORKDIR /work
COPY ${VM_PATH} /work/source.img
RUN --network=none set -eu; /usr/bin/qemu-img info --output=json /work/source.img > /work/source-info.json; format=; while IFS= read -r line; do case "$line" in '    "format": "raw"'*) format=raw ;; '    "format": "qcow2"'*) format=qcow2 ;; '    "format": "vdi"'*) format=vdi ;; '    "format": "vpc"'*) format=vpc ;; '    "format": "vhdx"'*) format=vhdx ;; *'"backing-filename":'*|*'"data-file":'*|*'"encrypted": true'*) echo 'vm_disk_external_dependency: 磁盘必须是无父盘、外部数据文件或加密的自包含单文件' >&2; exit 1 ;; esac; done < /work/source-info.json; case "$format" in raw|vpc) ;; qcow2|vdi|vhdx) /usr/bin/qemu-img check -f "$format" /work/source.img ;; *) echo 'vm_disk_unsupported_format: 不支持的磁盘内容格式' >&2; exit 1 ;; esac; rm -f /work/source-info.json
FROM scratch
COPY --from=validate --chown=107:107 /work/source.img /disk/rootdisk.img
`

// Go has already verified the complete bounded VMDK header/descriptor. Disable
// network and use a literal file child with backing=null as a second boundary.
// Publish the validated bytes unchanged; CDI converts this single-file artifact
// directly to raw in the persistent volume, without an intermediate QCOW2 disk.
var vmVMDKDockerfileTmpl = `
FROM ${CONVERTER_IMAGE} AS validate
WORKDIR /work
COPY ${VM_PATH} /work/source.img
RUN --network=none set -eu; input='json:{"driver":"vmdk","file":{"driver":"file","filename":"/work/source.img"},"backing":null}'; /usr/bin/qemu-img check "$input" || { echo "vm_vmdk_invalid: VMDK完整性检查失败，请检查源盘、正常关机并重新导出单文件磁盘" >&2; exit 1; }
FROM scratch
COPY --from=validate --chown=107:107 /work/source.img /disk/rootdisk.vmdk
`

// VMBuildItem -
type VMBuildItem struct {
	// Delivery artifacts have their own identity and never modify runtime builds.
	SkipVersionStore  bool `json:"-"`
	cleanupAdmission  *nativeBuildAdmission
	sourceMedia       string
	Logger            event.Logger `json:"logger"`
	Arch              string       `json:"arch"`
	VMImageSource     string       `json:"vm_image_source"`
	VMImageToken      string       `json:"vm_image_token"`
	ImageClient       sources.ImageClient
	Configs           map[string]gjson.Result `json:"configs"`
	ServiceID         string                  `json:"service_id"`
	DeployVersion     string                  `json:"deploy_version"`
	Image             string                  `json:"image"`
	BuildKitImage     string
	BuildKitArgs      []string
	BuildKitCache     bool
	Action            string `json:"action"`
	EventID           string `json:"event_id"`
	TenantID          string `json:"tenant_id"`
	kubeClient        kubernetes.Interface
	readVMRootImports func() (string, error)
}

// NewVMBuildItem -
func NewVMBuildItem(in []byte) *VMBuildItem {
	eventID := gjson.GetBytes(in, "event_id").String()
	logger := event.GetManager().GetLogger(eventID)
	return &VMBuildItem{
		Logger:        logger,
		Arch:          gjson.GetBytes(in, "arch").String(),
		VMImageSource: gjson.GetBytes(in, "vm_image_source").String(),
		VMImageToken:  gjson.GetBytes(in, "vm_image_token").String(),
		ServiceID:     gjson.GetBytes(in, "service_id").String(),
		DeployVersion: gjson.GetBytes(in, "deploy_version").String(),
		TenantID:      gjson.GetBytes(in, "tenant_id").String(),
		Configs:       gjson.GetBytes(in, "configs").Map(),
		Action:        gjson.GetBytes(in, "action").String(),
		EventID:       gjson.GetBytes(in, "event_id").String(),
		Image:         gjson.GetBytes(in, "image").String(),
	}
}

func (v *VMBuildItem) vmBuild(sourcePath string) error {
	prepareStarted := time.Now()
	fileInfoList, err := ioutil.ReadDir(sourcePath)
	if err = recordVMBuildStage(v.Logger, "vm_source_prepare", prepareStarted, err, map[string]interface{}{
		"service_id":  v.ServiceID,
		"event_id":    v.EventID,
		"source_path": sourcePath,
	}); err != nil {
		return err
	}
	if err != nil {
		return err
	}
	if len(fileInfoList) != 1 {
		return fmt.Errorf("%v file len is not 1", sourcePath)
	}
	logrus.Infof(
		"vm runtime image build context: service_id=%s event_id=%s source_path=%s file=%s",
		v.ServiceID,
		v.EventID,
		sourcePath,
		fileInfoList[0].Name(),
	)
	renderStarted := time.Now()
	dockerfile, validatedDisk, media, err := renderVMSourceDockerfileWithMedia(sourcePath, fileInfoList[0].Name())
	if err == nil && validatedDisk {
		err = v.validateVMDiskRuntimeBinding()
	}
	if err = recordVMBuildStage(v.Logger, "vm_dockerfile_render", renderStarted, err, map[string]interface{}{
		"service_id":  v.ServiceID,
		"event_id":    v.EventID,
		"source_path": sourcePath,
		"file":        fileInfoList[0].Name(),
	}); err != nil {
		return err
	}
	if err != nil {
		return err
	}

	dfpath := path.Join(sourcePath, "Dockerfile")
	logrus.Debugf("dest: %s; write dockerfile: %s", dfpath, dockerfile)
	writeDockerfileStarted := time.Now()
	err = ioutil.WriteFile(dfpath, []byte(dockerfile), 0755)
	if err = recordVMBuildStage(v.Logger, "vm_dockerfile_write", writeDockerfileStarted, err, map[string]interface{}{
		"service_id":      v.ServiceID,
		"event_id":        v.EventID,
		"dockerfile_path": dfpath,
		"dockerfile_size": len(dockerfile),
	}); err != nil {
		return err
	}
	imageName := v.localImageName()
	buildStarted := time.Now()
	err = sources.ImageBuild(v.Arch, sourcePath, utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace), v.ServiceID, v.DeployVersion, v.Logger, "vm-build", imageName, v.BuildKitImage, v.BuildKitArgs, v.BuildKitCache, v.kubeClient)
	if err = recordVMBuildStage(v.Logger, "vm_image_build", buildStarted, err, map[string]interface{}{
		"service_id":     v.ServiceID,
		"event_id":       v.EventID,
		"source_path":    sourcePath,
		"image_name":     imageName,
		"deploy_version": v.DeployVersion,
	}); err != nil {
		v.Logger.Error(fmt.Sprintf("build image %s failure, find log in rbd-chaos", imageName), map[string]string{"step": "builder-exector", "status": "failure"})
		logrus.Errorf("build image error: %s", err.Error())
		return err
	}
	if err != nil {
		v.Logger.Error(fmt.Sprintf("build image %s failure, find log in rbd-chaos", imageName), map[string]string{"step": "builder-exector", "status": "failure"})
		logrus.Errorf("build image error: %s", err.Error())
		return err
	}
	v.Logger.Info("push image to push local image registry success", map[string]string{"step": "builder-exector"})
	if validatedDisk {
		if err := v.validateVMDiskRuntimeBinding(); err != nil {
			return err
		}
	}
	v.sourceMedia = media
	storeVersionStarted := time.Now()
	if err := recordVMBuildStage(v.Logger, "vm_version_store", storeVersionStarted, v.storeVersionInfo(imageName), map[string]interface{}{
		"service_id":     v.ServiceID,
		"event_id":       v.EventID,
		"image_name":     imageName,
		"deploy_version": v.DeployVersion,
	}); err != nil {
		logrus.Errorf("storage vm version info error: %s", err.Error())
		return err
	}
	removeImageStarted := time.Now()
	if err := recordVMBuildStage(v.Logger, "vm_local_image_remove", removeImageStarted, v.ImageClient.ImageRemove(imageName), map[string]interface{}{
		"service_id": v.ServiceID,
		"event_id":   v.EventID,
		"image_name": imageName,
	}); err != nil {
		logrus.Errorf("remove image %s failure %s", imageName, err.Error())
	}
	return nil
}

func (v *VMBuildItem) localImageName() string {
	return fmt.Sprintf("%v/%v", builder.REGISTRYDOMAIN, v.Image)
}

// Match the Worker's registry import rule: short platform names use the local
// registry; an explicit registry host/port must keep its original artifact.
func (v *VMBuildItem) existingImageName() (string, error) {
	image := strings.TrimSpace(v.Image)
	if strings.HasPrefix(strings.ToLower(image), "docker://") {
		image = strings.TrimSpace(image[len("docker://"):])
	} else if strings.Contains(image, "://") {
		return "", fmt.Errorf("invalid existing VM registry reference")
	}
	first, _, hasPath := strings.Cut(image, "/")
	if !hasPath || first != "localhost" && !strings.ContainsAny(first, ".:") {
		image = builder.REGISTRYDOMAIN + "/" + image
	}
	if _, err := reference.ParseAnyReference(image); err != nil {
		return "", fmt.Errorf("invalid existing VM registry reference")
	}
	return image, nil
}

var errExistingVMVersionUnverified = fmt.Errorf("existing VM build version identity is unverified")

// verifyPendingBuildEvent scopes callbacks to the exact current build attempt.
// A new execution requires a version with no final status. The API already
// populates FinishTime at creation, so that timestamp is not a terminal marker.
// Artifact storage marks the version successful before its event completes.
func (v *VMBuildItem) verifyPendingBuildEvent(newExecution bool) error {
	if v.ServiceID == "" || v.DeployVersion == "" || v.EventID == "" || v.TenantID == "" {
		return errExistingVMVersionUnverified
	}
	version, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(v.DeployVersion, v.ServiceID)
	if err != nil {
		return err
	}
	if !v.ownsBuildVersion(version) || newExecution && version.FinalStatus != "" {
		return errExistingVMVersionUnverified
	}
	var eventCount int
	if err := db.GetManager().DB().Model(&model.ServiceEvent{}).Where("event_id = ?", v.EventID).Count(&eventCount).Error; err != nil {
		return err
	}
	if eventCount != 1 {
		return errExistingVMVersionUnverified
	}
	buildEvent, err := db.GetManager().ServiceEventDao().GetEventByEventID(v.EventID)
	if err != nil {
		return err
	}
	if buildEvent.ID == 0 || buildEvent.EventID != v.EventID || buildEvent.ServiceID != v.ServiceID || buildEvent.TenantID != v.TenantID || buildEvent.Target != model.TargetTypeService || buildEvent.TargetID != v.ServiceID || buildEvent.OptType != "build-service" || buildEvent.SynType != model.ASYNEVENTTYPE || buildEvent.EndTime != "" || buildEvent.Status != "" && buildEvent.Status != "checking" || buildEvent.FinalStatus != "" && buildEvent.FinalStatus != "running" && buildEvent.FinalStatus != "empty" {
		return errExistingVMVersionUnverified
	}
	return nil
}

func (v *VMBuildItem) ownsBuildVersion(version *model.VersionInfo) bool {
	return version != nil && version.ID != 0 && version.EventID == v.EventID && version.ServiceID == v.ServiceID && version.BuildVersion == v.DeployVersion && version.Kind == "build_from_vm"
}

func (v *VMBuildItem) storeVersionInfo(imageName string) error {
	if v.SkipVersionStore {
		return nil
	}
	version, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(v.DeployVersion, v.ServiceID)
	if err != nil {
		if v.VMImageSource == "" {
			return fmt.Errorf("%w: %w", errExistingVMVersionUnverified, err)
		}
		return err
	}
	if !v.ownsBuildVersion(version) {
		return errExistingVMVersionUnverified
	}
	media := v.sourceMedia
	if v.VMImageSource == "" {
		media, err = v.existingSourceMedia(imageName)
		if err != nil {
			return err
		}
	}
	version.VMSourceMedia = media
	version.DeliveredType = "image"
	version.DeliveredPath = imageName
	if version.ImageName == "" {
		version.ImageName = v.Image
	}
	version.RepoURL = v.VMImageSource
	if version.RepoURL == "" {
		version.RepoURL = imageName
	}
	version.FinalStatus = "success"
	version.FinishTime = time.Now()
	return v.cleanupAdmission.saveVersion(version)
}

// Existing assets inherit only the current successful server-owned version of
// the exact artifact in this tenant. Conflicting/legacy metadata stays unknown;
// no source is downloaded and no historical version is rewritten.
func (v *VMBuildItem) existingSourceMedia(imageName string) (string, error) {
	var versions []model.VersionInfo
	err := db.GetManager().DB().Table("tenant_service_version AS version").Select("version.*").
		Joins("JOIN tenant_services AS service ON service.service_id = version.service_id AND service.deploy_version = version.build_version").
		Where("service.tenant_id = ? AND service.extend_method = ? AND version.kind = ? AND version.final_status = ? AND version.delivered_type = ? AND version.delivered_path = ?", v.TenantID, "vm", "build_from_vm", "success", "image", imageName).
		Find(&versions).Error
	if err != nil {
		return "", err
	}
	media := ""
	for _, version := range versions {
		if version.VMSourceMedia != "iso" && version.VMSourceMedia != "disk" {
			return "", nil
		}
		if media != "" && media != version.VMSourceMedia {
			return "", nil
		}
		media = version.VMSourceMedia
	}
	return media, nil
}

// UpdateVersionInfo stores the final status of the VM build event.
func (v *VMBuildItem) UpdateVersionInfo(status string) error {
	version, err := db.GetManager().VersionInfoDao().GetVersionByEventID(v.EventID)
	if err != nil {
		return err
	}
	if !v.ownsBuildVersion(version) {
		return errExistingVMVersionUnverified
	}
	version.FinalStatus = status
	version.RepoURL = v.VMImageSource
	if v.VMImageSource == "" {
		if imageName, imageErr := v.existingImageName(); imageErr == nil {
			version.RepoURL = imageName
		}
	}
	version.FinishTime = time.Now()
	return v.cleanupAdmission.saveVersion(version)
}

func renderVMDockerfile(fileName string) (string, error) {
	// Filenames are interpolated into Dockerfile COPY/ADD instructions. Keep
	// paths, options, variable expansion, and additional instructions out.
	if !sourceutil.IsSafeVMImageFileName(fileName) {
		return "", fmt.Errorf("unsafe vm image file name %q", fileName)
	}
	if sourceutil.IsWrappedVMVMDKFileName(fileName) {
		return "", fmt.Errorf("vm_vmdk_wrapped: 请先解压为单个自包含VMDK再上传")
	}
	media, err := resolveVMBuildMedia(fileName)
	if err != nil {
		return "", err
	}
	envs := map[string]string{
		"VM_PATH":         fileName,
		"CONVERTER_IMAGE": utils.GetenvDefault("VM_QCOW2_CONVERTER_IMAGE", defaultVMQCOW2ConverterImage),
		"ARTIFACT_IMAGE":  utils.GetenvDefault("VM_HTTP_ARTIFACT_IMAGE", defaultVMHTTPArtifactImage),
	}
	switch media {
	case vmBuildMediaISO:
		return strings.TrimPrefix(util.ParseVariable(vmISODockerfileTmpl, envs), "\n"), nil
	case vmBuildMediaDisk:
		switch resolveVMDiskBuildStrategy(fileName) {
		case vmDiskBuildStrategyHTTPArtifact:
			return strings.TrimPrefix(util.ParseVariable(vmHTTPArtifactDockerfileTmpl, envs), "\n"), nil
		case vmDiskBuildStrategyValidateDisk:
			return strings.TrimPrefix(util.ParseVariable(vmDiskValidationDockerfileTmpl, envs), "\n"), nil
		case vmDiskBuildStrategyValidateVMDK:
			return strings.TrimPrefix(util.ParseVariable(vmVMDKDockerfileTmpl, envs), "\n"), nil
		default:
			return strings.TrimPrefix(util.ParseVariable(vmDiskDockerfileTmpl, envs), "\n"), nil
		}
	default:
		return "", fmt.Errorf("unsupported vm build media %q", media)
	}
}

func renderVMSourceDockerfile(sourcePath, fileName string) (string, error) {
	dockerfile, _, err := renderVMSourceDockerfileChecked(sourcePath, fileName)
	return dockerfile, err
}

func renderVMSourceDockerfileChecked(sourcePath, fileName string) (string, bool, error) {
	dockerfile, validated, _, err := renderVMSourceDockerfileWithMedia(sourcePath, fileName)
	return dockerfile, validated, err
}

func renderVMSourceDockerfileWithMedia(sourcePath, fileName string) (string, bool, string, error) {
	if !sourceutil.IsSafeVMImageFileName(fileName) && !sourceutil.IsSafeVMVMDKInputFileName(fileName) {
		return "", false, "", fmt.Errorf("unsafe VM source file name")
	}
	vmdk, err := sourceutil.InspectVMDKFile(filepath.Join(sourcePath, fileName))
	if err != nil {
		return "", false, "", err
	}
	if vmdk {
		const staged = "source.vmdk"
		if fileName != staged {
			if _, err := os.Lstat(filepath.Join(sourcePath, staged)); !os.IsNotExist(err) {
				return "", false, "", fmt.Errorf("vm_vmdk_staging_conflict: 请清理旧的源文件，只保留一个VMDK")
			}
			if err := os.Rename(filepath.Join(sourcePath, fileName), filepath.Join(sourcePath, staged)); err != nil {
				return "", false, "", err
			}
		}
		envs := map[string]string{"VM_PATH": staged, "CONVERTER_IMAGE": utils.GetenvDefault("VM_QCOW2_CONVERTER_IMAGE", defaultVMQCOW2ConverterImage)}
		return strings.TrimPrefix(util.ParseVariable(vmVMDKDockerfileTmpl, envs), "\n"), true, "disk", nil
	}
	if err := sourceutil.InspectVMNativeDiskFile(filepath.Join(sourcePath, fileName)); err != nil {
		return "", false, "", err
	}
	media, err := sourceutil.InspectVMImageMediaFile(filepath.Join(sourcePath, fileName))
	if err != nil {
		return "", false, "", err
	}
	envs := map[string]string{
		"VM_PATH":         fileName,
		"CONVERTER_IMAGE": utils.GetenvDefault("VM_QCOW2_CONVERTER_IMAGE", defaultVMQCOW2ConverterImage),
	}
	switch media {
	case sourceutil.VMImageMediaISO:
		return strings.TrimPrefix(util.ParseVariable(vmISODockerfileTmpl, envs), "\n"), false, "iso", nil
	case sourceutil.VMImageMediaDisk:
		return strings.TrimPrefix(util.ParseVariable(vmDiskValidationDockerfileTmpl, envs), "\n"), true, "disk", nil
	}
	dockerfile, err := renderVMDockerfile(fileName)
	validated := resolveVMDiskBuildStrategy(fileName) == vmDiskBuildStrategyValidateDisk
	mediaResult := ""
	if validated && err == nil {
		mediaResult = "disk"
	}
	return dockerfile, validated, mediaResult, err
}

func resolveVMDiskBuildStrategy(fileName string) vmDiskBuildStrategy {
	name := strings.ToLower(strings.TrimSpace(fileName))
	switch {
	case strings.HasSuffix(name, ".vmdk"):
		return vmDiskBuildStrategyValidateVMDK
	case strings.HasSuffix(name, ".img.gz"), strings.HasSuffix(name, ".raw.gz"):
		return vmDiskBuildStrategyHTTPArtifact
	case sourceutil.IsVMPlainDiskFormat(strings.TrimPrefix(filepath.Ext(name), ".")):
		return vmDiskBuildStrategyValidateDisk
	default:
		return vmDiskBuildStrategyDirect
	}
}

func resolveVMBuildMedia(fileName string) (vmBuildMedia, error) {
	name := strings.ToLower(strings.TrimSpace(fileName))
	for _, suffix := range []string{".gz", ".xz"} {
		if strings.HasSuffix(name, suffix) {
			name = strings.TrimSuffix(name, suffix)
			break
		}
	}
	switch {
	case strings.HasSuffix(name, ".iso"):
		return vmBuildMediaISO, nil
	case sourceutil.IsVMPlainDiskFormat(strings.TrimPrefix(filepath.Ext(name), ".")), strings.HasSuffix(name, ".tar"):
		return vmBuildMediaDisk, nil
	default:
		return "", fmt.Errorf("unsupported vm image format for %q", fileName)
	}
}

// RunVMBuild -
func (v *VMBuildItem) RunVMBuild() error {
	if sourceutil.IsLocalPackageSource(v.VMImageSource) {
		if err := sourceutil.ValidateVMLocalPackageSource(v.VMImageSource); err != nil {
			return err
		}
		logrus.Infof("vm build uses local package source: service_id=%s event_id=%s source=%s", v.ServiceID, v.EventID, v.VMImageSource)
		readLocalStarted := time.Now()
		if _, err := sourceutil.ReadLocalPackageDir(v.VMImageSource); err != nil {
			return recordVMBuildStage(v.Logger, "vm_local_source_prepare", readLocalStarted, err, map[string]interface{}{
				"service_id":      v.ServiceID,
				"event_id":        v.EventID,
				"vm_image_source": v.VMImageSource,
			})
		}
		if err := sourceutil.ValidateVMLocalPackageSource(v.VMImageSource); err != nil {
			return err
		}
		if err := recordVMBuildStage(v.Logger, "vm_local_source_prepare", readLocalStarted, nil, map[string]interface{}{
			"service_id":      v.ServiceID,
			"event_id":        v.EventID,
			"vm_image_source": v.VMImageSource,
		}); err != nil {
			return err
		}
		defer func() {
			if err := sourceutil.RemoveVMLocalPackageSource(v.VMImageSource); err != nil {
				logrus.Warn("VM local source cleanup refused outside the managed upload boundary")
			}
		}()
		return v.vmBuild(v.VMImageSource)
	}
	vmImageSource := vmRemoteImageSourceDir(v.ServiceID, v.EventID)
	if v.SkipVersionStore {
		defer os.RemoveAll(vmImageSource)
	}
	logrus.Infof("vm build downloads remote source: service_id=%s event_id=%s source=%s target_dir=%s", v.ServiceID, v.EventID, v.VMImageSource, vmImageSource)
	err := downloadFile(vmImageSource, v.VMImageSource, v.VMImageToken, v.Logger, map[string]interface{}{
		"delivery_capture": v.SkipVersionStore,
		"service_id":       v.ServiceID,
		"event_id":         v.EventID,
		"vm_image_source":  v.VMImageSource,
		"target_dir":       vmImageSource,
	})
	if err != nil {
		return err
	}
	defer os.RemoveAll(vmImageSource)
	return v.vmBuild(vmImageSource)
}

func vmRemoteImageSourceDir(serviceID, eventID string) string {
	if strings.TrimSpace(eventID) == "" {
		return fmt.Sprintf("/grdata/package_build/temp/events/%v", serviceID)
	}
	return path.Join("/grdata/package_build/temp/events", serviceID, eventID)
}

func downloadFile(downPath, url, token string, Logger event.Logger, metadata map[string]interface{}) error {
	downloadStarted := time.Now()
	fileName, err := sourceutil.VMImageFileNameFromURL(url)
	if err != nil {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, metadata)
	}
	// 创建一个 HTTP client 和 request
	client := sourceutil.NewRemotePackageHTTPClient(url)
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":        url,
			"target_dir": downPath,
		}))
	}
	if metadata["delivery_capture"] == true {
		ctx, cancel := context.WithTimeout(req.Context(), 90*time.Minute)
		defer cancel()
		req = req.WithContext(ctx)
		// The URL names a gzip artifact. Preserve those bytes even if the export
		// server also advertises HTTP Content-Encoding: gzip.
		req.Header.Set("Accept-Encoding", "identity")
	}

	// 添加请求头，例如设置 User-Agent
	req.Header.Set("User-Agent", "MyCustomDownloader/1.0")
	if strings.TrimSpace(token) != "" {
		req.Header.Set("x-kubevirt-export-token", token)
	}

	// 发送请求
	rsp, err := client.Do(req)
	if err != nil {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":        url,
			"target_dir": downPath,
		}))
	}
	defer func() {
		_ = rsp.Body.Close()
	}()
	logrus.Infof("vm source download response: url=%s status=%d content_length=%d", url, rsp.StatusCode, rsp.ContentLength)
	if rsp.StatusCode < http.StatusOK || rsp.StatusCode >= http.StatusMultipleChoices {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, fmt.Errorf("download vm image %v failure: unexpected http status %d", url, rsp.StatusCode), mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":            url,
			"target_dir":     downPath,
			"http_status":    rsp.StatusCode,
			"content_length": rsp.ContentLength,
		}))
	}
	downPath = path.Join(downPath, fileName)
	dir := filepath.Dir(downPath)
	// 递归创建目录
	if err := os.MkdirAll(dir, os.ModePerm); err != nil {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":            url,
			"target_dir":     dir,
			"content_length": rsp.ContentLength,
		}))
	}
	f, err := os.OpenFile(downPath, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0666)
	if err != nil {
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":            url,
			"target_path":    downPath,
			"content_length": rsp.ContentLength,
		}))
	}
	defer func() {
		_ = f.Close()
	}()

	myDownloader := &MyDownloader{
		Reader: rsp.Body,
		Total:  rsp.ContentLength,
		Logger: Logger,
		Pace:   10,
	}

	Logger.Info(fmt.Sprintf("begin download vm image %v, image name is %v", url, fileName), map[string]string{"step": "builder-exector"})
	if rsp.ContentLength > 0 {
		Logger.Info(fmt.Sprintf("image size is %v, downloading will take some time, please be patient.", humanize.Bytes(uint64(rsp.ContentLength))), map[string]string{"step": "builder-exector"})
	} else {
		Logger.Info("image size is unknown, downloading will take some time, please be patient.", map[string]string{"step": "builder-exector"})
	}

	var written int64
	if metadata["delivery_capture"] == true {
		written, err = copyVMDeliveryDisk(f, myDownloader, func() (uint64, error) { return vmDeliveryAvailableSpace(dir) })
	} else {
		written, err = io.Copy(f, myDownloader)
	}
	if err != nil {
		downError := fmt.Sprintf("download vm image %v failure: %v", url, err.Error())
		Logger.Error(downError, map[string]string{"step": "builder-exector", "status": "failure"})
		return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, err, mergeVMBuildMetadata(metadata, map[string]interface{}{
			"url":            url,
			"target_path":    downPath,
			"content_length": rsp.ContentLength,
			"written_bytes":  written,
		}))
	}
	Logger.Info(fmt.Sprintf("download vm image success, downloaded size is %v", humanize.Bytes(uint64(written))), map[string]string{"step": "builder-exector"})
	return recordVMBuildStage(Logger, "vm_source_download", downloadStarted, nil, mergeVMBuildMetadata(metadata, map[string]interface{}{
		"url":            url,
		"target_path":    downPath,
		"content_length": rsp.ContentLength,
		"written_bytes":  written,
	}))
}

func recordVMBuildStage(logger event.Logger, stage string, startedAt time.Time, stageErr error, metadata map[string]interface{}) error {
	if logger == nil {
		return stageErr
	}
	fields := mergeVMBuildMetadata(metadata, map[string]interface{}{
		"stage":       stage,
		"status":      "success",
		"duration_ms": time.Since(startedAt).Milliseconds(),
	})
	message := formatVMBuildStageLog(fields)
	if stageErr != nil {
		fields["status"] = "failure"
		fields["error"] = stageErr.Error()
		message = formatVMBuildStageLog(fields)
		logger.Error(message, map[string]string{"step": "builder-exector", "status": "failure"})
		return stageErr
	}
	logger.Info(message, map[string]string{"step": "builder-exector"})
	return nil
}

func mergeVMBuildMetadata(base map[string]interface{}, extra map[string]interface{}) map[string]interface{} {
	merged := make(map[string]interface{}, len(base)+len(extra))
	for key, value := range base {
		merged[key] = value
	}
	for key, value := range extra {
		merged[key] = value
	}
	return merged
}

func formatVMBuildStageLog(fields map[string]interface{}) string {
	keys := make([]string, 0, len(fields))
	for key := range fields {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	parts := make([]string, 0, len(keys))
	for _, key := range keys {
		parts = append(parts, fmt.Sprintf("%s=%v", key, fields[key]))
	}
	return strings.Join(parts, " ")
}

// MyDownloader reports progress while reading a VM image download.
type MyDownloader struct {
	io.Reader       // 读取器
	Total     int64 // 总大小
	Current   int64 // 当前大小
	Logger    event.Logger
	Pace      float64

	StartedAt        time.Time
	LastProgressLog  time.Time
	ProgressInterval time.Duration
	NextProgressByte int64
	Now              func() time.Time
}

func (d *MyDownloader) Read(p []byte) (n int, err error) {
	n, err = d.Reader.Read(p)
	if n <= 0 {
		return
	}
	d.Current += int64(n)
	now := d.now()
	if d.StartedAt.IsZero() {
		d.StartedAt = now
		d.LastProgressLog = now
	}
	if d.Total <= 0 {
		d.logUnknownSizeProgress(now)
		return
	}
	progress := float64(d.Current) * 100 / float64(d.Total)
	if progress >= d.Pace && d.Logger != nil {
		d.logKnownSizeProgress(now, progress)
		for progress >= d.Pace {
			d.Pace += 10
		}
		return
	}
	if d.shouldLogByInterval(now) {
		d.logKnownSizeProgress(now, progress)
	}
	return
}

func (d *MyDownloader) now() time.Time {
	if d.Now != nil {
		return d.Now()
	}
	return time.Now()
}

func (d *MyDownloader) progressInterval() time.Duration {
	if d.ProgressInterval > 0 {
		return d.ProgressInterval
	}
	return defaultVMDownloadProgressInterval
}

func (d *MyDownloader) shouldLogByInterval(now time.Time) bool {
	if d.Logger == nil {
		return false
	}
	return now.Sub(d.LastProgressLog) >= d.progressInterval()
}

func (d *MyDownloader) logKnownSizeProgress(now time.Time, progress float64) {
	if d.Logger == nil {
		return
	}
	elapsed := now.Sub(d.StartedAt).Round(time.Second)
	downLog := fmt.Sprintf(
		"virtual machine image download progress: %.2f%% (%s / %s, elapsed %s)",
		progress,
		humanize.Bytes(uint64(d.Current)),
		humanize.Bytes(uint64(d.Total)),
		elapsed,
	)
	d.Logger.Info(downLog, map[string]string{"step": "builder-exector"})
	d.LastProgressLog = now
}

func (d *MyDownloader) logUnknownSizeProgress(now time.Time) {
	if d.Logger == nil {
		return
	}
	if d.NextProgressByte <= 0 {
		d.NextProgressByte = defaultVMDownloadProgressBytes
	}
	if d.Current < d.NextProgressByte && !d.shouldLogByInterval(now) {
		return
	}
	elapsed := now.Sub(d.StartedAt).Round(time.Second)
	downLog := fmt.Sprintf(
		"virtual machine image download progress: downloaded %s (elapsed %s, total size unknown)",
		humanize.Bytes(uint64(d.Current)),
		elapsed,
	)
	d.Logger.Info(downLog, map[string]string{"step": "builder-exector"})
	for d.Current >= d.NextProgressByte {
		d.NextProgressByte += defaultVMDownloadProgressBytes
	}
	d.LastProgressLog = now
}
