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

package exector

import (
	"context"
	"errors"
	"fmt"
	"io/ioutil"
	"net"
	"os"
	"path"
	"strings"
	"time"

	"github.com/goodrain/rainbond-operator/util/constants"
	"github.com/goodrain/rainbond/builder/parser"
	"github.com/goodrain/rainbond/config/configs"
	"github.com/goodrain/rainbond/pkg/component/storage"
	utils "github.com/goodrain/rainbond/util"
	"github.com/goodrain/rainbond/util/cnbruntime"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/build"
	_ "github.com/goodrain/rainbond/builder/build/cnb" // register CNB builder
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/db"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/util"
	"github.com/pquerna/ffjson/ffjson"
	"github.com/sirupsen/logrus"
	"github.com/tidwall/gjson"
	"k8s.io/client-go/kubernetes"
)

// SourceCodeBuildItem SouceCodeBuildItem
type SourceCodeBuildItem struct {
	cleanupAdmission  *nativeBuildAdmission
	Namespace         string       `json:"namespace"`
	TenantName        string       `json:"tenant_name"`
	GRDataPVCName     string       `json:"gr_data_pvc_name"`
	CachePVCName      string       `json:"cache_pvc_name"`
	CacheMode         string       `json:"cache_mode"`
	CachePath         string       `json:"cache_path"`
	ServiceAlias      string       `json:"service_alias"`
	Action            string       `json:"action"`
	Arch              string       `json:"arch"`
	DestImage         string       `json:"dest_image"`
	Logger            event.Logger `json:"logger"`
	EventID           string       `json:"event_id"`
	CacheDir          string       `json:"cache_dir"`
	TGZDir            string       `json:"tgz_dir"`
	ImageClient       sources.ImageClient
	BuildKitImage     string
	BuildKitArgs      []string
	BuildKitCache     bool
	KubeClient        kubernetes.Interface
	RbdNamespace      string
	RbdRepoName       string
	TenantID          string
	ServiceID         string
	DeployVersion     string
	Lang              string
	Runtime           string
	BuildType         string // cnb or slug
	BuildStrategy     string // cnb or slug
	BuildEnvs                map[string]string
	CNBBuilderImage          string
	CNBRunImage              string
	CNBNginxBuildpackVersion string
	CNBVersionPolicy         *build.CNBVersionPolicy
	CNBSnapshotID     string
	CNBBootstrap      *cnbruntime.Bootstrap
	CNBBootstrapError error
	CodeSouceInfo     sources.CodeSourceInfo
	RepoInfo          *sources.RepostoryBuildInfo
	commit            Commit
	Configs           map[string]gjson.Result `json:"configs"`
	Ctx               context.Context
	FailCause         string
	BRVersion         string
}

// Commit code Commit
type Commit struct {
	Hash    string
	Author  string
	Message string
}

// NewSouceCodeBuildItem create
func NewSouceCodeBuildItem(in []byte) *SourceCodeBuildItem {
	eventID := gjson.GetBytes(in, "event_id").String()
	logger := event.GetManager().GetLogger(eventID)
	serverType := strings.TrimSpace(strings.Replace(gjson.GetBytes(in, "server_type").String(), " ", "", -1))
	if serverType == "" {
		serverType = "git"
	}
	csi := sources.CodeSourceInfo{
		ServerType:     serverType,
		RepositoryURL:  gjson.GetBytes(in, "repo_url").String(),
		Branch:         gjson.GetBytes(in, "branch").String(),
		User:           gjson.GetBytes(in, "user").String(),
		Password:       gjson.GetBytes(in, "password").String(),
		TenantID:       gjson.GetBytes(in, "tenant_id").String(),
		ServiceID:      gjson.GetBytes(in, "service_id").String(),
		Configs:        gjson.GetBytes(in, "configs").Map(),
		DockerfilePath: gjson.GetBytes(in, "dockerfile_path").String(),
	}
	envs := gjson.GetBytes(in, "envs").String()
	be := make(map[string]string)
	if err := ffjson.Unmarshal([]byte(envs), &be); err != nil {
		logrus.Errorf("unmarshal build envs error: %s", err.Error())
	}
	scb := &SourceCodeBuildItem{
		Namespace:        gjson.GetBytes(in, "tenant_id").String(),
		RbdNamespace:     configs.Default().PublicConfig.RbdNamespace,
		RbdRepoName:      configs.Default().ChaosConfig.RbdRepoName,
		CachePVCName:     configs.Default().ChaosConfig.CachePVCName,
		GRDataPVCName:    configs.Default().ChaosConfig.GRDataPVCName,
		CacheMode:        configs.Default().ChaosConfig.CacheMode,
		CachePath:        configs.Default().ChaosConfig.CachePath,
		BRVersion:        configs.Default().ChaosConfig.BRVersion,
		TenantName:       gjson.GetBytes(in, "tenant_name").String(),
		ServiceAlias:     gjson.GetBytes(in, "service_alias").String(),
		TenantID:         gjson.GetBytes(in, "tenant_id").String(),
		ServiceID:        gjson.GetBytes(in, "service_id").String(),
		Action:           gjson.GetBytes(in, "action").String(),
		Arch:             gjson.GetBytes(in, "arch").String(),
		DeployVersion:    gjson.GetBytes(in, "deploy_version").String(),
		Logger:           logger,
		EventID:          eventID,
		CodeSouceInfo:    csi,
		Lang:             gjson.GetBytes(in, "lang").String(),
		Runtime:          gjson.GetBytes(in, "runtime").String(),
		BuildType:        gjson.GetBytes(in, "build_type").String(),
		BuildStrategy:    parseSourceBuildStrategy(in),
		Configs:          gjson.GetBytes(in, "configs").Map(),
		BuildEnvs:                be,
		CNBBuilderImage:          gjson.GetBytes(in, "cnb_builder_image").String(),
		CNBRunImage:              gjson.GetBytes(in, "cnb_run_image").String(),
		CNBNginxBuildpackVersion: gjson.GetBytes(in, "cnb_nginx_buildpack_version").String(),
		CNBVersionPolicy:         parseCNBVersionPolicy(in),
	}
	scb.CacheDir = fmt.Sprintf("/cache/build/%s/cache/%s", scb.TenantID, scb.ServiceID)
	//scb.SourceDir = scb.CodeSouceInfo.GetCodeSourceDir()
	scb.TGZDir = fmt.Sprintf("/grdata/build/tenant/%s/slug/%s", scb.TenantID, scb.ServiceID)
	return scb
}

func parseSourceBuildStrategy(in []byte) string {
	buildStrategy := strings.TrimSpace(gjson.GetBytes(in, "build_strategy").String())
	if buildStrategy != "" {
		return buildStrategy
	}
	return strings.TrimSpace(gjson.GetBytes(in, "build_type").String())
}

func firstNonEmptyBuildEnv(envs map[string]string, keys ...string) string {
	for _, key := range keys {
		if value, ok := envs[key]; ok && strings.TrimSpace(value) != "" {
			return strings.TrimSpace(value)
		}
	}
	return ""
}

func sourceBuildMode(envs map[string]string) string {
	return strings.ToUpper(firstNonEmptyBuildEnv(envs, "MODE", "BUILD_MODE"))
}

func sourceBuildNoCacheEnabled(envs map[string]string) bool {
	value := strings.ToLower(firstNonEmptyBuildEnv(envs, "NO_CACHE", "BUILD_NO_CACHE"))
	return value == "true"
}

func hasSourcePackageExt(name string) bool {
	lowerName := strings.ToLower(strings.TrimSpace(name))
	for _, ext := range []string{".tar.gz", ".tgz", ".gz", ".tar", ".zip", ".jar", ".war"} {
		if strings.HasSuffix(lowerName, ext) {
			return true
		}
	}
	return false
}

// selectSourcePackageFile picks the uploaded package file from a package build
// directory, preferring known package/archive suffixes (including compound
// suffixes like .tar.gz and .tgz) and selecting the newest match when multiple
// uploads exist. Falls back to the first regular file if no known suffix exists.
func selectSourcePackageFile(entries []os.FileInfo) string {
	var firstFile string
	var selectedName string
	var selectedModTime int64
	for _, entry := range entries {
		if entry == nil || entry.IsDir() {
			continue
		}
		name := entry.Name()
		if firstFile == "" {
			firstFile = name
		}
		if !hasSourcePackageExt(name) {
			continue
		}
		modTime := entry.ModTime().UnixNano()
		if selectedName == "" || modTime > selectedModTime || (modTime == selectedModTime && name > selectedName) {
			selectedName = name
			selectedModTime = modTime
		}
	}
	if selectedName != "" {
		return selectedName
	}
	return firstFile
}

func parseCNBVersionPolicy(in []byte) *build.CNBVersionPolicy {
	raw := gjson.GetBytes(in, "cnb_version_policy").Raw
	if raw == "" || raw == "null" {
		return nil
	}
	policy := &build.CNBVersionPolicy{}
	if err := ffjson.Unmarshal([]byte(raw), policy); err != nil {
		logrus.Errorf("unmarshal cnb version policy error: %v", err)
		return nil
	}
	if len(policy.Languages) == 0 && policy.Version == 0 {
		return nil
	}
	return policy
}

func parseCNBBootstrap(in []byte) (*cnbruntime.Bootstrap, error) {
	raw := gjson.GetBytes(in, "cnb_bootstrap").Raw
	if raw == "" || raw == "null" {
		return nil, nil
	}
	if len(raw) > 700*1024 {
		return nil, fmt.Errorf("frozen CNB environment exceeds metadata limit")
	}
	var frozen cnbruntime.Bootstrap
	if err := ffjson.Unmarshal([]byte(raw), &frozen); err != nil {
		return nil, fmt.Errorf("invalid frozen CNB environment")
	}
	if err := frozen.Validate(); err != nil {
		return nil, err
	}
	return &frozen, nil
}

func (i *SourceCodeBuildItem) validateCNBVersionPolicy() error {
	strategy := strings.TrimSpace(i.BuildStrategy)
	if strategy == "" {
		strategy = strings.TrimSpace(i.BuildType)
	}
	if strategy != "cnb" {
		return nil
	}
	return build.ValidateCNBExecution(&build.Request{Lang: code.Lang(i.Lang), Runtime: i.Runtime, CNBBuilderImage: i.CNBBuilderImage, CNBRunImage: i.CNBRunImage})
}

// Run Run
func (i *SourceCodeBuildItem) Run(timeout time.Duration) error {
	if err := i.validateCNBVersionPolicy(); err != nil {
		return err
	}
	// 1.clone
	// 2.check dockerfile/ source_code
	// 3.build
	// 4.upload image /upload slug
	rbi, err := sources.CreateTempRepostoryBuildInfo(i.CodeSouceInfo.RepositoryURL, i.CodeSouceInfo.ServerType, i.CodeSouceInfo.Branch, i.TenantID, i.ServiceID)
	if err != nil {
		failCause := util.Translation("git project warehouse address format error")
		i.Logger.Error(failCause, map[string]string{"step": "parse"})
		i.FailCause = failCause
		return err
	}
	i.RepoInfo = rbi
	if err := i.prepare(); err != nil {
		logrus.Errorf("prepare build code error: %s", err.Error())
		failCause := util.Translation("prepare build code error")
		i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
		i.FailCause = failCause
		return err
	}
	i.CodeSouceInfo.RepositoryURL = rbi.RepostoryURL
	switch i.CodeSouceInfo.ServerType {
	case "svn":
		csi := i.CodeSouceInfo
		svnclient := sources.NewClient(csi, rbi.GetCodeHome(), i.Logger)
		rs, err := svnclient.UpdateOrCheckout(rbi.BuildPath)
		if err != nil {
			logrus.Errorf("checkout svn code error: %s", err.Error())
			failCause := util.Translation("Checkout svn code failed, please make sure the code can be downloaded properly")
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
			return err
		}
		if rs.Logs == nil || len(rs.Logs.CommitEntrys) < 1 {
			logrus.Errorf("get code commit info error: %s", err.Error())
			failCause := util.Translation("get code commit info error")
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
			return err
		}
		i.commit = Commit{
			Hash:    rs.Logs.CommitEntrys[0].Revision,
			Message: rs.Logs.CommitEntrys[0].Msg,
			Author:  rs.Logs.CommitEntrys[0].Author,
		}
	case "oss":
		i.commit = Commit{}
	case "pkg":
		var filePath string
		pathSplit := strings.Split(i.CodeSouceInfo.RepositoryURL, "/")
		eventID := pathSplit[len(pathSplit)-1]
		// 存放目录
		tarPath := fmt.Sprintf("/grdata/package_build/components/%s/events", i.ServiceID)
		// 临时目录
		oldPath := fmt.Sprintf("/grdata/package_build/temp/events/%s", eventID)
		// 快速复制原目录
		copyPath := i.CodeSouceInfo.Configs[i.ServiceID]
		filePath = fmt.Sprintf("%s/%s", tarPath, eventID)

		if copyPath.Str == "" {
			files, err := ioutil.ReadDir(filePath)
			if err != nil {
				logrus.Errorf("read dir error: %s", err.Error())
				return err
			}
			if len(files) == 0 {
				filePath = oldPath
			}
		} else {
			// 快速复制
			splitCopyPath := strings.Split(copyPath.Str, "/")
			splitRes := pathSplit[0 : len(splitCopyPath)-1]
			modelPath := strings.Join(splitRes, "/")
			tarCopyPath := fmt.Sprintf("/grdata/package_build/components/%s", i.ServiceID)
			err := os.MkdirAll(tarCopyPath, 0755)
			if err != nil {
				return err
			}
			if err := util.CopyDir(modelPath, tarCopyPath); err != nil {
				logrus.Errorf("copy dir error: %s", err.Error())
			}
			filePath = copyPath.Str
		}
		packages, err := ioutil.ReadDir(filePath)
		if err != nil {
			logrus.Errorf("first attempt read dir error: %s", err.Error())
			// Try to download and retry
			err = storage.Default().StorageCli.DownloadDirToDir(filePath, filePath)
			if err != nil {
				logrus.Errorf("download dir to dir %v failure: %v", filePath, err)
				return err
			}
			// Second attempt
			packages, err = ioutil.ReadDir(filePath)
			if err != nil {
				logrus.Errorf("second attempt read dir error: %s", err.Error())
				return err
			}
		}
		if fileName := selectSourcePackageFile(packages); fileName != "" {
			file := filePath + "/" + fileName
			fileMD5 := util.MD5(file)
			i.commit = Commit{
				Message: fileName,
				Hash:    fileMD5,
			}
		}
		if copyPath.Str == "" {
			if err = util.MoveDir(oldPath, tarPath); err != nil {
				logrus.Errorf("copy dir error: %s", err.Error())
			}
		}

	default:
		//default git
		rs, errMsg, err := sources.GitCloneOrPull(i.CodeSouceInfo, rbi.GetCodeHome(), i.Logger, 5)
		if err != nil {
			logrus.Errorf("pull git code error: %s", err.Error())
			// 使用详细的错误消息，如果没有提供则使用默认消息
			if errMsg != "" {
				i.FailCause = errMsg
				i.Logger.Error(errMsg, map[string]string{"step": "builder-exector", "status": "failure"})
			} else {
				failCause := fmt.Sprintf("%s: %s", util.Translation("Pull source code failed, please check if the repository is accessible"), i.CodeSouceInfo.RepositoryURL)
				i.FailCause = failCause
				i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			}
			return err
		}
		//get last commit
		commit, err := sources.GetLastCommit(rs)
		if err != nil || commit == nil {
			logrus.Errorf("get code commit info error: %s", err.Error())
			failCause := util.Translation("get code commit info error")
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
			return err
		}
		i.commit = Commit{
			Hash:    commit.Hash.String(),
			Author:  commit.Author.Name,
			Message: commit.Message,
		}
	}
	// clean cache code
	defer func() {
		if i.CodeSouceInfo.ServerType != "pkg" {
			if err := os.RemoveAll(rbi.GetCodeHome()); err != nil {
				logrus.Warningf("remove source code: %v", err)
			}
		}
	}()

	hash := i.commit.Hash
	if len(hash) >= 8 {
		hash = i.commit.Hash[0:7]
	}
	info := fmt.Sprintf("CodeVersion:%s Author:%s Commit:%s ", hash, i.commit.Author, i.commit.Message)
	i.Logger.Info(info, map[string]string{"step": "code-version"})
	if _, ok := i.BuildEnvs["REPARSE"]; ok && i.BuildStrategy != "cnb" && i.BuildType != "cnb" {
		_, lang, err := parser.ReadRbdConfigAndLang(rbi)
		if err != nil {
			failCause := util.Translation("reparse code lange error")
			logrus.Errorf("reparse code lange error %s", err.Error())
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
			return err
		}
		i.Lang = string(lang)
	}

	i.Logger.Info("pull or clone code successfully, start code build", map[string]string{"step": "codee-version"})
	res, err := i.codeBuild()
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			failCause := util.Translation("Build timeout, exceeded maximum build time of 60 minutes, please check build logs")
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
		} else {
			failCause := util.Translation("Build failed, please check build logs")
			i.Logger.Error(failCause, map[string]string{"step": "builder-exector", "status": "failure"})
			i.FailCause = failCause
		}
		return err
	}
	if err := i.UpdateBuildVersionInfo(res); err != nil {
		return err
	}
	return nil
}

func (i *SourceCodeBuildItem) codeBuild() (*build.Response, error) {
	if err := i.validateCNBVersionPolicy(); err != nil {
		return nil, err
	}
	buildType := strings.TrimSpace(i.BuildStrategy)
	if buildType == "" {
		buildType = strings.TrimSpace(i.BuildType)
	}
	codeBuild, err := build.GetBuildByType(code.Lang(i.Lang), buildType)
	// Handle Node.js projects with DOCKERFILE mode
	// Check for Node.js language (including combined types like "Node.js,static")
	if strings.Contains(i.Lang, string(code.Nodejs)) && sourceBuildMode(i.BuildEnvs) == "DOCKERFILE" {
		codeBuild, err = build.GetBuild(code.NodeJSDockerfile)
	}
	if err != nil {
		logrus.Errorf("get code build error: %s lang %s", err.Error(), i.Lang)
		i.Logger.Error(util.Translation("No way of compiling to support this source type was found"), map[string]string{"step": "builder-exector", "status": "failure"})
		return nil, err
	}
	hostAlias, err := i.getHostAlias()
	if err != nil {
		i.Logger.Error(util.Translation("get rbd-repo ip failure"), map[string]string{"step": "builder-exector", "status": "failure"})
		return nil, err
	}
	buildReq := &build.Request{
		BuildKitImage:    i.BuildKitImage,
		BuildKitArgs:     i.BuildKitArgs,
		BuildKitCache:    i.BuildKitCache,
		RbdNamespace:     i.RbdNamespace,
		SourceDir:        i.RepoInfo.GetCodeBuildAbsPath(),
		CacheDir:         i.CacheDir,
		TGZDir:           i.TGZDir,
		RepositoryURL:    i.RepoInfo.RepostoryURL,
		CodeSouceInfo:    i.CodeSouceInfo,
		ServiceAlias:     i.ServiceAlias,
		ServiceID:        i.ServiceID,
		TenantID:         i.TenantID,
		ServerType:       i.CodeSouceInfo.ServerType,
		Runtime:          i.Runtime,
		BuildStrategy:            i.BuildStrategy,
		CNBBuilderImage:          i.CNBBuilderImage,
		CNBRunImage:              i.CNBRunImage,
		CNBNginxBuildpackVersion: i.CNBNginxBuildpackVersion,
		CNBVersionPolicy:         i.CNBVersionPolicy,
		Branch:           i.CodeSouceInfo.Branch,
		DeployVersion:    i.DeployVersion,
		Commit:           build.Commit{User: i.commit.Author, Message: i.commit.Message, Hash: i.commit.Hash},
		Lang:             code.Lang(i.Lang),
		BuildEnvs:        i.BuildEnvs,
		Logger:           i.Logger,
		ImageClient:      i.ImageClient,
		KubeClient:       i.KubeClient,
		HostAlias:        hostAlias,
		Ctx:              i.Ctx,
		GRDataPVCName:    i.GRDataPVCName,
		CachePVCName:     i.CachePVCName,
		CacheMode:        i.CacheMode,
		CachePath:        i.CachePath,
		Arch:             i.Arch,
		BRVersion:        i.BRVersion,
	}
	res, err := codeBuild.Build(buildReq)
	return res, err
}

func (i *SourceCodeBuildItem) getHostAlias() (hostAliasList []build.HostAlias, err error) {
	// 增加对goodrain.me 的域名解析
	list, err := i.KubeClient.CoreV1().Pods(utils.GetenvDefault("RBD_NAMESPACE", constants.Namespace)).List(context.Background(), metav1.ListOptions{
		LabelSelector: "name=rbd-gateway",
	})
	if err != nil || len(list.Items) == 0 {
		return hostAliasList, err
	}

	hostIP := i.preferredGatewayHostIPv4(&list.Items[0])
	if hostIP == "" {
		logrus.Warnf("gateway pod %s/%s does not have a usable IPv4 host address", list.Items[0].Namespace, list.Items[0].Name)
		return hostAliasList, nil
	}
	hostAliasList = append(hostAliasList, build.HostAlias{IP: hostIP, Hostnames: []string{"goodrain.me"}})
	hostAliasList = append(hostAliasList, build.HostAlias{IP: hostIP, Hostnames: []string{"maven.goodrain.me"}})
	hostAliasList = append(hostAliasList, build.HostAlias{IP: hostIP, Hostnames: []string{"lang.goodrain.me"}})
	return
}

func (i *SourceCodeBuildItem) preferredGatewayHostIPv4(pod *corev1.Pod) string {
	if pod == nil {
		return ""
	}
	if pod.Spec.NodeName != "" {
		node, err := i.KubeClient.CoreV1().Nodes().Get(context.Background(), pod.Spec.NodeName, metav1.GetOptions{})
		if err != nil {
			logrus.Warnf("get gateway node %s error: %v", pod.Spec.NodeName, err)
		} else if ip := firstIPv4NodeAddress(node.Status.Addresses, corev1.NodeInternalIP); ip != "" {
			return ip
		} else if ip := firstIPv4NodeAddress(node.Status.Addresses, corev1.NodeExternalIP); ip != "" {
			return ip
		}
	}
	return normalizeIPv4(pod.Status.HostIP)
}

func firstIPv4NodeAddress(addresses []corev1.NodeAddress, addressType corev1.NodeAddressType) string {
	for _, address := range addresses {
		if address.Type != addressType {
			continue
		}
		if ip := normalizeIPv4(address.Address); ip != "" {
			return ip
		}
	}
	return ""
}

func normalizeIPv4(raw string) string {
	ip := net.ParseIP(strings.TrimSpace(raw))
	if ip == nil || ip.To4() == nil {
		return ""
	}
	return ip.To4().String()
}

// IsDockerfile CheckDockerfile
func (i *SourceCodeBuildItem) IsDockerfile() bool {
	filepath := path.Join(i.RepoInfo.GetCodeBuildAbsPath(), "Dockerfile")
	_, err := os.Stat(filepath)
	if err != nil {
		return false
	}
	return true
}

func (i *SourceCodeBuildItem) prepare() error {
	if err := util.CheckAndCreateDir(i.CacheDir); err != nil {
		return err
	}
	if err := util.CheckAndCreateDir(i.TGZDir); err != nil {
		return err
	}
	if err := util.CheckAndCreateDir(i.RepoInfo.GetCodeHome()); err != nil {
		return err
	}
	if sourceBuildNoCacheEnabled(i.BuildEnvs) {
		if err := os.RemoveAll(i.CacheDir); err != nil {
			logrus.Error("remove cache dir error", err.Error())
		}
		if err := os.MkdirAll(i.CacheDir, 0755); err != nil {
			logrus.Error("make cache dir error", err.Error())
		}
	}
	os.Chown(i.CacheDir, 200, 200)
	os.Chown(i.TGZDir, 200, 200)
	return nil
}

// UpdateVersionInfo Update build application service version info
func (i *SourceCodeBuildItem) UpdateVersionInfo(vi *dbmodel.VersionInfo) error {
	version, err := db.GetManager().VersionInfoDao().GetVersionByDeployVersion(i.DeployVersion, i.ServiceID)
	if err != nil {
		return err
	}
	if vi.DeliveredType != "" {
		version.DeliveredType = vi.DeliveredType
	}
	if vi.DeliveredPath != "" {
		version.DeliveredPath = vi.DeliveredPath
		if vi.DeliveredType == "image" {
			version.ImageName = vi.DeliveredPath
		}
	}
	if vi.FinalStatus != "" {
		version.FinalStatus = vi.FinalStatus
	}
	if vi.CNBBuilderImage != "" {
		version.CNBBuilderImage = vi.CNBBuilderImage
	}
	if vi.CNBRunImage != "" {
		version.CNBRunImage = vi.CNBRunImage
	}
	version.CommitMsg = vi.CommitMsg
	version.Author = vi.Author
	version.CodeVersion = vi.CodeVersion
	version.CodeBranch = vi.CodeBranch
	version.FinishTime = time.Now()
	if err := i.cleanupAdmission.saveVersion(version); err != nil {
		return err
	}
	return nil
}

// UpdateBuildVersionInfo update service build version info to db
func (i *SourceCodeBuildItem) UpdateBuildVersionInfo(res *build.Response) error {
	vi := &dbmodel.VersionInfo{
		DeliveredType: string(res.MediumType),
		DeliveredPath: res.MediumPath,
		EventID:       i.EventID,
		ImageName:     builder.RUNNERIMAGENAME,
		FinalStatus:   "success",
		CodeBranch:    i.CodeSouceInfo.Branch,
		CodeVersion:   i.commit.Hash,
		CommitMsg:     i.commit.Message,
		Author:        i.commit.Author,
		FinishTime:    time.Now(),
	}
	if i.CNBBuilderImage != "" && i.CNBRunImage != "" {
		vi.CNBBuilderImage = i.CNBBuilderImage
		vi.CNBRunImage = i.CNBRunImage
	}
	if err := i.UpdateVersionInfo(vi); err != nil {
		logrus.Errorf("update version info error: %s", err.Error())
		i.Logger.Error(util.Translation("Update application service version information failed"), map[string]string{"step": "build-code", "status": "failure"})
		return err
	}
	return nil
}

// UpdateCheckResult UpdateCheckResult
func (i *SourceCodeBuildItem) UpdateCheckResult(result *dbmodel.CodeCheckResult) error {
	return nil
}
