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
	"context"
	"encoding/base64"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"

	"github.com/go-git/go-git/v5/plumbing"
	"github.com/go-git/go-git/v5/plumbing/transport" //"github.com/docker/docker/client"
	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/builder/parser/code"
	multi "github.com/goodrain/rainbond/builder/parser/code/multisvc"
	"github.com/goodrain/rainbond/builder/parser/types"
	"github.com/goodrain/rainbond/builder/sources"
	"github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/pkg/component/storage"
	"github.com/goodrain/rainbond/util"
	"github.com/melbahja/got"
	"github.com/pquerna/ffjson/ffjson"
	"github.com/sirupsen/logrus"
)

// SourceCodeParse docker run 命令解析或直接镜像名解析
type SourceCodeParse struct {
	ports       map[int]*types.Port
	volumes     map[string]*types.Volume
	envs        map[string]*types.Env
	source      string
	memory      int
	image       Image
	args        []string
	branchs     []string
	errors      []ParseError
	logger      event.Logger
	Lang            code.Lang
	dockerfiles     []string                // 所有找到的 Dockerfile 文件路径
	dockerfilePorts map[string][]types.Port // 每个 Dockerfile 解析出的 EXPOSE 端口列表

	Runtime      bool `json:"runtime"`
	Dependencies bool `json:"dependencies"`
	Procfile     bool `json:"procfile"`

	isMulti       bool
	services      []*types.Service
	runtimeInfo   *types.RuntimeInfo // structured detection results
	buildStrategy string
}

// CreateSourceCodeParse create parser
func CreateSourceCodeParse(source string, logger event.Logger) Parser {
	return &SourceCodeParse{
		source:  source,
		ports:   make(map[int]*types.Port),
		volumes: make(map[string]*types.Volume),
		envs:    make(map[string]*types.Env),
		logger:  logger,
		image:   ParseImageName(builder.RUNNERIMAGENAME),
		args:    []string{"start", "web"},
	}
}

func selectPackageArchive(dir string) (string, string, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return "", "", err
	}

	var selectedPath string
	var selectedExt string
	var selectedName string
	var selectedModTime int64
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		ext, ok := packageArchiveExt(entry.Name())
		if !ok {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			return "", "", err
		}
		modTime := info.ModTime().UnixNano()
		if selectedPath == "" || modTime > selectedModTime || (modTime == selectedModTime && entry.Name() > selectedName) {
			selectedPath = filepath.Join(dir, entry.Name())
			selectedExt = ext
			selectedName = entry.Name()
			selectedModTime = modTime
		}
	}
	return selectedPath, selectedExt, nil
}

func packageArchiveExt(name string) (string, bool) {
	lowerName := strings.ToLower(name)
	switch {
	case strings.HasSuffix(lowerName, ".tar.gz"):
		return ".tar.gz", true
	case strings.HasSuffix(lowerName, ".tgz"):
		return ".tgz", true
	case strings.HasSuffix(lowerName, ".gz"):
		return ".gz", true
	case strings.HasSuffix(lowerName, ".tar"):
		return ".tar", true
	case strings.HasSuffix(lowerName, ".zip"):
		return ".zip", true
	default:
		return "", false
	}
}

func cleanPackageExtractDir(dir, archivePath string) error {
	archiveAbs, err := filepath.Abs(archivePath)
	if err != nil {
		return err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		entryPath := filepath.Join(dir, entry.Name())
		entryAbs, err := filepath.Abs(entryPath)
		if err != nil {
			return err
		}
		if entryAbs == archiveAbs {
			continue
		}
		if err := os.RemoveAll(entryPath); err != nil {
			return err
		}
	}
	return nil
}

// Parse 获取代码 解析代码 检验代码
func (d *SourceCodeParse) Parse() ParseErrorList {
	if d.source == "" {
		d.logger.Error("源码检查输入参数错误", map[string]string{"step": "parse"})
		d.errappend(Errorf(FatalError, "source can not be empty"))
		return d.errors
	}
	logrus.Debugf("component source check info: %s", d.source)
	var csi sources.CodeSourceInfo
	err := ffjson.Unmarshal([]byte(d.source), &csi)
	if err != nil {
		d.logger.Error("源码检查输入参数错误", map[string]string{"step": "parse"})
		d.errappend(Errorf(FatalError, "source data can not be read"))
		return d.errors
	}
	if csi.Branch == "" {
		csi.Branch = "master"
	}
	if csi.RepositoryURL == "" {
		d.logger.Error("Git项目仓库地址不能为空", map[string]string{"step": "parse"})
		d.errappend(ErrorAndSolve(FatalError, "Git项目仓库地址格式错误", SolveAdvice("modify_url", "请确认并修改仓库地址")))
		return d.errors
	}
	//验证仓库地址
	buildInfo, err := sources.CreateTempRepostoryBuildInfo(csi.RepositoryURL, csi.ServerType, csi.Branch, csi.TenantID, csi.ServiceID)
	if err != nil {
		d.logger.Error("Git项目仓库地址格式错误", map[string]string{"step": "parse"})
		d.errappend(ErrorAndSolve(FatalError, "Git项目仓库地址格式错误", SolveAdvice("modify_url", "请确认并修改仓库地址")))
		return d.errors
	}
	// The source code is useless after the test is completed, and needs to be deleted.
	defer func() {
		if csi.ServerType != "pkg" {
			if sources.CheckFileExist(buildInfo.GetCodeHome()) {
				if err := sources.RemoveDir(buildInfo.GetCodeHome()); err != nil {
					logrus.Warningf("remove source code: %v", err)
				}
			}
		}
	}()
	gitFunc := func() ParseErrorList {
		//get code
		if !util.DirIsEmpty(buildInfo.GetCodeHome()) {
			if err := sources.RemoveDir(buildInfo.GetCodeHome()); err != nil {
				logrus.Errorf("remove code dir failure %s", err.Error())
				return d.errors
			}
		}
		csi.RepositoryURL = buildInfo.RepostoryURL
		rs, _, err := sources.GitClone(csi, buildInfo.GetCodeHome(), d.logger, 5)
		if err != nil {
			if err == transport.ErrAuthenticationRequired || err == transport.ErrAuthorizationFailed {
				if buildInfo.GetProtocol() == "ssh" {
					d.errappend(ErrorAndSolve(FatalError, "Git项目仓库需要安全验证", SolveAdvice("get_publickey", "请获取授权Key配置到你的仓库项目中")))
				} else {
					d.errappend(ErrorAndSolve(FatalError, "Git项目仓库需要安全验证", SolveAdvice("modify_userpass", "请提供正确的账号密码")))
				}
				return d.errors
			}
			if err == plumbing.ErrReferenceNotFound {
				solve := "请到代码仓库查看正确的分支情况"
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("Git项目仓库指定分支 %s 不存在", csi.Branch), solve))
				return d.errors
			}
			if err == transport.ErrRepositoryNotFound {
				solve := SolveAdvice("modify_repo", "请确认仓库地址是否正确")
				d.errappend(ErrorAndSolve(FatalError, "Git项目仓库不存在", solve))
				return d.errors
			}
			if err == transport.ErrEmptyRemoteRepository {
				solve := SolveAdvice("open_repo", "请确认已提交代码")
				d.errappend(ErrorAndSolve(FatalError, "Git项目仓库无有效文件", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "ssh: unable to authenticate") {
				solve := SolveAdvice("get_publickey", "请获取授权Key配置到你的仓库项目试试？")
				d.errappend(ErrorAndSolve(FatalError, "远程仓库SSH验证错误", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "context deadline exceeded") {
				solve := "请确认源码仓库能否正常访问"
				d.errappend(ErrorAndSolve(FatalError, "获取代码超时", solve))
				return d.errors
			}
			// 网络连接错误
			if strings.Contains(err.Error(), "no such host") || strings.Contains(err.Error(), "Name or service not known") {
				solve := "请检查网络连接和DNS解析是否正常"
				d.errappend(ErrorAndSolve(FatalError, "网络连接失败，无法解析仓库地址", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "connection refused") || strings.Contains(err.Error(), "Connection refused") {
				solve := "请检查网络连接和仓库服务是否正常运行"
				d.errappend(ErrorAndSolve(FatalError, "网络连接被拒绝，无法连接到仓库服务器", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "network is unreachable") || strings.Contains(err.Error(), "Network is unreachable") {
				solve := "请检查网络连接是否正常"
				d.errappend(ErrorAndSolve(FatalError, "网络不可达，请检查网络连接", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "timeout") || strings.Contains(err.Error(), "i/o timeout") {
				solve := "请检查网络连接速度和稳定性"
				d.errappend(ErrorAndSolve(FatalError, "网络超时，连接仓库服务器失败", solve))
				return d.errors
			}
			// SSL/TLS 相关错误
			if strings.Contains(err.Error(), "certificate verify failed") || strings.Contains(err.Error(), "x509") {
				solve := "请检查仓库SSL证书是否有效，或尝试使用HTTP协议"
				d.errappend(ErrorAndSolve(FatalError, "SSL证书验证失败", solve))
				return d.errors
			}
			// 认证错误
			if strings.Contains(err.Error(), "authentication failed") ||
				strings.Contains(err.Error(), "authentication required") ||
				strings.Contains(err.Error(), "Unauthorized") ||
				strings.Contains(err.Error(), "401") {
				solve := "请检查用户名密码或访问令牌是否正确"
				d.errappend(ErrorAndSolve(FatalError, "身份验证失败", solve))
				return d.errors
			}
			if strings.Contains(err.Error(), "403") || strings.Contains(err.Error(), "Forbidden") {
				solve := "请检查是否有访问该仓库的权限"
				d.errappend(ErrorAndSolve(FatalError, "访问被禁止，权限不足", solve))
				return d.errors
			}
			// 代理相关错误
			if strings.Contains(err.Error(), "proxyconnect") || strings.Contains(err.Error(), "proxy") {
				solve := "请检查代理设置是否正确"
				d.errappend(ErrorAndSolve(FatalError, "代理连接失败", solve))
				return d.errors
			}
			logrus.Errorf("git clone error,%s", err.Error())
			d.errappend(ErrorAndSolve(FatalError, "获取代码失败: "+err.Error(), "请确认仓库能否正常访问。"))
			return d.errors
		}
		//获取分支
		branch, err := rs.Branches()
		if err == nil {
			branch.ForEach(func(re *plumbing.Reference) error {
				name := re.Name()
				if name.IsBranch() {
					d.branchs = append(d.branchs, name.Short())
				}
				return nil
			})
		} else {
			d.branchs = append(d.branchs, csi.Branch)
		}
		return nil
	}

	svnFunc := func() ParseErrorList {
		if sources.CheckFileExist(buildInfo.GetCodeHome()) {
			if err := sources.RemoveDir(buildInfo.GetCodeHome()); err != nil {
				return d.errors
			}
		}
		csi.RepositoryURL = buildInfo.RepostoryURL
		svnclient := sources.NewClient(csi, buildInfo.GetCodeHome(), d.logger)
		rs, err := svnclient.UpdateOrCheckout(buildInfo.BuildPath)
		if err != nil {
			if strings.Contains(err.Error(), "svn:E170000") {
				solve := "请到代码仓库查看正确的分支情况"
				d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("Svn项目仓库指定分支 %s 不存在", csi.Branch), solve))
				return d.errors
			}
			logrus.Errorf("svn checkout or update error,%s", err.Error())
			d.errappend(ErrorAndSolve(FatalError, "获取代码失败"+err.Error(), "请确认仓库能否正常访问，或查看社区文档"))
			return d.errors
		}
		//get branchs
		d.branchs = rs.Branchs
		return nil
	}
	packageFunc := func() ParseErrorList {
		var checkPath string
		checkPath = buildInfo.RepostoryURL
		pathSplit := strings.Split(buildInfo.RepostoryURL, "/")
		eventID := pathSplit[len(pathSplit)-1]
		checkPath = fmt.Sprintf("/grdata/package_build/temp/events/%s", eventID)
		buildInfo.CodeHome = checkPath
		err := storage.Default().StorageCli.DownloadDirToDir(checkPath, checkPath)
		if err != nil {
			logrus.Errorf("download dir to dir failure: %v", err)
		}

		filePath, ext, err := selectPackageArchive(buildInfo.GetCodeHome())
		if err != nil {
			logrus.Errorf("read package archive failure %s", err.Error())
			d.errappend(ErrorAndSolve(FatalError, "文件读取失败", "请确认上传文件是否存在"))
			return d.errors
		}
		if filePath == "" {
			return d.errors
		}
		if err := cleanPackageExtractDir(buildInfo.GetCodeHome(), filePath); err != nil {
			logrus.Errorf("clean package extract dir failure %s", err.Error())
			d.errappend(ErrorAndSolve(FatalError, "文件解压目录清理失败", "请重新上传文件后重试"))
			return d.errors
		}
		switch ext {
		case ".tar":
			if err := util.UnTar(filePath, buildInfo.GetCodeHome(), false); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为tar规范文件"))
			}
		case ".tar.gz", ".tgz", ".gz":
			if err := util.UnTar(filePath, buildInfo.GetCodeHome(), true); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为tgz规范文件"))
			}
		case ".zip":
			if err := util.Unzip(filePath, buildInfo.GetCodeHome()); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为zip规范文件"))
			}
		}
		return d.errors
	}
	ossFunc := func() ParseErrorList {
		g := got.NewWithContext(context.Background())
		util.CheckAndCreateDir(buildInfo.GetCodeHome())
		fileName := path.Join(buildInfo.GetCodeHome(), path.Base(csi.RepositoryURL))
		if err := g.Do(&got.Download{
			URL:  csi.RepositoryURL,
			Dest: fileName,
			Header: []got.GotHeader{
				{Key: "Authorization", Value: "Basic " + basicAuth(csi.User, csi.Password)},
			},
		}); err != nil {
			logrus.Errorf("download package file from oss failure %s", err.Error())
			d.errappend(ErrorAndSolve(FatalError, "文件下载失败:"+err.Error(), "请确认该文件可以被正常下载"))
			return d.errors
		}
		fi, err := os.Stat(fileName)
		if err != nil {
			d.errappend(ErrorAndSolve(FatalError, "文件下载失败:"+err.Error(), "请确认该文件可以被正常下载"))
			return d.errors
		}
		logrus.Infof("download package file success, size %d MB", fi.Size()/1024/1024)
		ext, _ := packageArchiveExt(path.Base(csi.RepositoryURL))
		switch ext {
		case ".tar":
			if err := util.UnTar(fileName, buildInfo.GetCodeHome(), false); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为tar规范文件"))
			}
		case ".tgz", ".tar.gz", ".gz":
			if err := util.UnTar(fileName, buildInfo.GetCodeHome(), true); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为tgz规范文件"))
			}
		case ".zip":
			if err := util.Unzip(fileName, buildInfo.GetCodeHome()); err != nil {
				logrus.Errorf("untar package file failure %s", err.Error())
				d.errappend(ErrorAndSolve(FatalError, "文件解压失败", "请确认该文件是否为zip规范文件"))
			}
		}
		logrus.Infof("unpack package file success")
		return d.errors
	}
	logrus.Debugf("start get service %s code by %s server type", csi.ServiceID, csi.ServerType)
	//获取代码仓库
	switch csi.ServerType {
	case "git":
		if err := gitFunc(); err != nil && err.IsFatalError() {
			return err
		}
	case "svn":
		if err := svnFunc(); err != nil && err.IsFatalError() {
			return err
		}
	case "oss":
		if err := ossFunc(); err != nil && err.IsFatalError() {
			return err
		}
	case "pkg":
		if err := packageFunc(); err != nil && err.IsFatalError() {
			return err
		}
	default:
		//default git
		logrus.Warningf("do not get void server type,default use git")
		if err := gitFunc(); err != nil && err.IsFatalError() {
			return err
		}
	}

	return d.parseSourceDir(buildInfo.GetCodeBuildAbsPath(), csi)
}

func (d *SourceCodeParse) parseSourceDir(buildPath string, csi sources.CodeSourceInfo) ParseErrorList {
	d.buildStrategy = csi.BuildStrategy
	rbdfileConfig, err := code.ReadRainbondFile(buildPath)
	if err != nil {
		if err != code.ErrRainbondFileNotFound {
			d.errappend(ErrorAndSolve(NegligibleError, "rainbondfile定义格式有误", "可以参考文档说明配置此文件定义应用属性"))
		}
	}
	//解析代码类型
	var lang code.Lang
	explicitLanguage := rbdfileConfig != nil && rbdfileConfig.Language != ""
	if explicitLanguage {
		lang = code.Lang(rbdfileConfig.Language)
	} else {
		lang, err = code.GetLangType(buildPath)
		if err != nil {
			if err == code.ErrCodeDirNotExist {
				d.errappend(ErrorAndSolve(FatalError, "源码目录不存在", "获取代码任务失败，请联系客服"))
			} else if err == code.ErrCodeNotExist {
				d.errappend(ErrorAndSolve(FatalError, "仓库中代码不存在", "请提交代码到仓库"))
			} else {
				d.errappend(ErrorAndSolve(FatalError, "代码无法识别语言类型", "请参考文档查看平台语言支持规范"))
			}
			return d.errors
		}
	}
	d.Lang = lang
	if lang == code.NO {
		d.errappend(ErrorAndSolve(FatalError, "代码无法识别语言类型", "请参考文档查看平台语言支持规范"))
		return d.errors
	}
	//check code Specification
	spec := code.CheckCodeSpecification(buildPath, lang, csi.ServerType, csi.BuildStrategy)
	if spec.Advice != nil {
		for k, v := range spec.Advice {
			d.errappend(ErrorAndSolve(NegligibleError, k, v))
		}
	}
	if spec.Noconform != nil {
		for k, v := range spec.Noconform {
			d.errappend(ErrorAndSolve(FatalError, k, v))
		}
	}
	if !spec.Conform {
		return d.errors
	}
	// Use the same Dockerfile candidates for the fallback and the paths offered to the console.
	d.dockerfiles = code.FindDockerfiles(buildPath, 5, 20)
	isCNB := strings.EqualFold(strings.TrimSpace(csi.BuildStrategy), "cnb")
	runtimeInfo, err := code.CheckRuntimeByInventory(buildPath, lang, csi.BuildStrategy, csi.CNBInventory)
	// Composite CNB detection returns nil, nil when only Dockerfile is viable.
	// A Dockerfile beyond the shallow language scan can still yield ErrRuntimeNotSupport.
	unavailable := err == code.ErrRuntimeNotSupport || (isCNB && err == nil && runtimeInfo == nil)
	if unavailable && !explicitLanguage && len(d.dockerfiles) > 0 {
		lang = code.Dockerfile
		d.Lang = lang
		runtimeInfo = nil
	} else if err == code.ErrRuntimeNotSupport {
		errInfo, advice := code.FormatRuntimeNotSupportDetail(buildPath, lang, csi.BuildStrategy, csi.CNBInventory)
		d.errappend(ErrorAndSolve(FatalError, errInfo, advice))
		return d.errors
	}
	if len(d.dockerfiles) > 0 {
		d.dockerfilePorts = make(map[string][]types.Port, len(d.dockerfiles))
		for _, df := range d.dockerfiles {
			if ports, ok := extractDockerfilePorts(buildPath, df); ok {
				d.dockerfilePorts[df] = ports
			}
		}
	}
	if lang == code.Dockerfile {
		dockerfile := "Dockerfile"
		if len(d.dockerfiles) > 0 {
			dockerfile = d.dockerfiles[0]
		}
		if !d.parseDockerfileInfo(buildPath, dockerfile) {
			return d.errors
		}
	}
	if lang == code.Golang {
		d.envs["BUILD_GOPROXY"] = &types.Env{
			Name:  "BUILD_GOPROXY",
			Value: "https://goproxy.cn",
		}
	}
	if isCNB && len(csi.CNBInventory) > 0 && runtimeInfo != nil {
		if runtimeInfo["NODE_VERSION_SOURCE"] == "" && runtimeInfo["RUNTIMES_SOURCE"] == "" {
			runtimeInfo["RUNTIMES_SOURCE"] = "default"
			if runtimeInfo["RUNTIMES"] != "" || runtimeInfo["GOVERSION"] != "" {
				runtimeInfo["RUNTIMES_SOURCE"] = "project"
			}
		}
	}
	applyRuntimeBuildEnvs(d.envs, runtimeInfo, csi.BuildStrategy)
	// Build structured RuntimeInfo for API response
	d.runtimeInfo = d.buildRuntimeInfo(runtimeInfo, lang, csi.CNBInventory)

	d.memory = getRecommendedMemory(lang)
	var ProcfileLine string
	d.Procfile, ProcfileLine = code.CheckProcfile(buildPath, lang)
	if ProcfileLine != "" {
		d.envs["BUILD_PROCFILE"] = &types.Env{
			Name:  "BUILD_PROCFILE",
			Value: ProcfileLine,
		}
	}

	// multi services
	m := multi.NewMultiServiceI(lang.String())
	if m != nil {
		logrus.Infof("Lang: %s; start listing multi modules", lang.String())
		services, err := m.ListModules(buildPath)
		if err != nil {
			d.logger.Error("解析多模块项目失败", map[string]string{"step": "parse"})
			d.errappend(ErrorAndSolve(FatalError, fmt.Sprintf("error listing modules: %v", err), "check source code for multi-modules"))
			return d.errors
		}
		if len(services) > 1 {
			d.isMulti = true
			d.services = services
		}

		if rbdfileConfig != nil && rbdfileConfig.Services != nil && len(rbdfileConfig.Services) > 0 {
			mm := make(map[string]*types.Service)
			for i := range services {
				mm[services[i].Name] = services[i]
			}
			for _, svc := range rbdfileConfig.Services {
				if item := mm[svc.Name]; item != nil {
					for k, v := range svc.Envs {
						if item.Envs == nil {
							item.Envs = make(map[string]*types.Env, len(rbdfileConfig.Envs))
						}
						item.Envs[k] = &types.Env{Name: k, Value: v}
					}
					for i := range svc.Ports {
						if item.Ports == nil {
							item.Ports = make(map[int]*types.Port, len(rbdfileConfig.Ports))
						}
						item.Ports[i] = &types.Port{
							ContainerPort: svc.Ports[i].Port, Protocol: svc.Ports[i].Protocol,
						}
					}
					for k, v := range rbdfileConfig.Envs {
						if item.Envs == nil {
							item.Envs = make(map[string]*types.Env, len(rbdfileConfig.Envs))
						}
						if item.Envs[k] == nil {
							item.Envs[k] = &types.Env{Name: k, Value: fmt.Sprintf("%v", v)}
						}
					}
					for _, port := range rbdfileConfig.Ports {
						if item.Ports == nil {
							item.Ports = make(map[int]*types.Port, len(rbdfileConfig.Ports))
						}
						if item.Ports[port.Port] == nil {
							item.Ports[port.Port] = &types.Port{
								ContainerPort: port.Port,
								Protocol:      port.Protocol,
							}
						}
					}
				}
			}
		}

		if rbdfileConfig != nil && d.isMulti {
			rbdfileConfig.Envs = nil
			rbdfileConfig.Ports = nil
		}
	}

	if rbdfileConfig != nil {
		//handle profile env
		for k, v := range rbdfileConfig.Envs {
			d.envs[k] = &types.Env{Name: k, Value: fmt.Sprintf("%v", v)}
		}
		//handle profile port
		for _, port := range rbdfileConfig.Ports {
			if port.Port == 0 {
				continue
			}
			if port.Protocol == "" {
				port.Protocol = GetPortProtocol(port.Port)
			}
			d.ports[port.Port] = &types.Port{ContainerPort: port.Port, Protocol: port.Protocol}
		}
		if len(rbdfileConfig.Ports) > 0 && len(d.dockerfilePorts) > 0 {
			for df, existing := range d.dockerfilePorts {
				merged := make([]types.Port, len(existing))
				copy(merged, existing)
				idxByPort := make(map[int]int, len(merged))
				for i, p := range merged {
					idxByPort[p.ContainerPort] = i
				}
				for _, port := range rbdfileConfig.Ports {
					if port.Port == 0 {
						continue
					}
					proto := port.Protocol
					if proto == "" {
						proto = GetPortProtocol(port.Port)
					}
					item := types.Port{ContainerPort: port.Port, Protocol: proto}
					if idx, ok := idxByPort[port.Port]; ok {
						merged[idx] = item
					} else {
						idxByPort[port.Port] = len(merged)
						merged = append(merged, item)
					}
				}
				d.dockerfilePorts[df] = merged
			}
		}
		if rbdfileConfig.Cmd != "" {
			d.args = strings.Split(rbdfileConfig.Cmd, " ")
		}
	}

	// CNB 构建默认端口
	// - 纯静态语言：始终使用 nginx，端口 8080
	// - Node.js 前端框架（static 类型）：构建后由 nginx 托管，端口 8080
	// - Node.js 后端框架（dynamic 类型）：默认端口 3000（Next.js/Nuxt/Remix/Nest.js/Express）
	// 多语言场景（如 "dockerfile,Node.js"）也需要设置 CNB 默认端口
	d.applyCNBDefaultPorts(runtimeInfo)

	return d.errors
}

// ReadRbdConfigAndLang read rainbondfile  and lang
func ReadRbdConfigAndLang(buildInfo *sources.RepostoryBuildInfo) (*code.RainbondFileConfig, code.Lang, error) {
	rbdfileConfig, err := code.ReadRainbondFile(buildInfo.GetCodeBuildAbsPath())
	if err != nil {
		return nil, code.NO, err
	}
	var lang code.Lang
	if rbdfileConfig != nil && rbdfileConfig.Language != "" {
		lang = code.Lang(rbdfileConfig.Language)
	} else {
		lang, err = code.GetLangType(buildInfo.GetCodeBuildAbsPath())
		if err != nil {
			return rbdfileConfig, code.NO, err
		}
	}
	return rbdfileConfig, lang, nil
}

func getRecommendedMemory(lang code.Lang) int {
	//java recommended 1024
	if lang == code.JavaJar || lang == code.JavaMaven || lang == code.JaveWar || lang == code.Gradle {
		return 1024
	}
	if lang == code.Python {
		return 512
	}
	if lang == code.Nodejs {
		return 512
	}
	if lang == code.PHP {
		return 512
	}
	return 512
}

func (d *SourceCodeParse) applyCNBDefaultPorts(runtimeInfo map[string]string) {
	if d.ports == nil {
		d.ports = make(map[int]*types.Port)
	}

	langStr := string(d.Lang)
	hasNodejs := strings.Contains(langStr, string(code.Nodejs))
	hasStatic := strings.Contains(langStr, string(code.Static))
	hasJavaWar := strings.Contains(langStr, string(code.JaveWar))
	if hasJavaWar || hasStatic || (hasNodejs && runtimeInfo != nil && runtimeInfo["RUNTIME_TYPE"] == "static") {
		if _, ok := d.ports[8080]; !ok {
			d.ports[8080] = &types.Port{ContainerPort: 8080, Protocol: "http"}
		}
	}
	if hasNodejs && runtimeInfo != nil && runtimeInfo["RUNTIME_TYPE"] == "dynamic" {
		if _, ok := d.ports[3000]; !ok {
			d.ports[3000] = &types.Port{ContainerPort: 3000, Protocol: "http"}
		}
	}
}

func (d *SourceCodeParse) errappend(pe ParseError) {
	d.errors = append(d.errors, pe)
}

// GetBranchs 获取分支列表
func (d *SourceCodeParse) GetBranchs() []string {
	return d.branchs
}

// GetPorts 获取端口列表
func (d *SourceCodeParse) GetPorts() (ports []types.Port) {
	for _, cv := range d.ports {
		ports = append(ports, *cv)
	}
	return ports
}

// GetVolumes 获取存储列表
func (d *SourceCodeParse) GetVolumes() (volumes []types.Volume) {
	for _, cv := range d.volumes {
		volumes = append(volumes, *cv)
	}
	return
}

// GetValid 获取源是否合法
func (d *SourceCodeParse) GetValid() bool {
	return false
}

// GetEnvs 环境变量
func (d *SourceCodeParse) GetEnvs() (envs []types.Env) {
	for _, cv := range d.envs {
		envs = append(envs, *cv)
	}
	return
}

// GetImage 获取镜像
func (d *SourceCodeParse) GetImage() Image {
	return d.image
}

// GetArgs 启动参数
// CNB 构建镜像自带 launcher/entrypoint，不需要 slug runner 的 ["start", "web"] 参数。
// 非 CNB 构建保持历史行为；多语言场景（如 "dockerfile,Node.js"）同样适用。
func (d *SourceCodeParse) GetArgs() []string {
	if strings.EqualFold(strings.TrimSpace(d.buildStrategy), "cnb") {
		return nil
	}
	lang := string(d.Lang)
	if strings.Contains(lang, string(code.Nodejs)) || strings.Contains(lang, string(code.Static)) {
		return nil
	}
	return d.args
}

func isProcfileCommandLine(value string) bool {
	trimmed := strings.TrimSpace(value)
	colon := strings.IndexByte(trimmed, ':')
	if colon <= 0 || colon+1 >= len(trimmed) {
		return false
	}
	for i := 0; i < colon; i++ {
		ch := trimmed[i]
		isValid := (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') || ch == '_' || ch == '-'
		if !isValid {
			return false
		}
	}
	if trimmed[colon+1] != ' ' && trimmed[colon+1] != '\t' {
		return false
	}
	return strings.TrimSpace(trimmed[colon+1:]) != ""
}

func applyRuntimeBuildEnvs(envs map[string]*types.Env, runtimeInfo map[string]string, buildStrategy string) {
	isCNB := strings.EqualFold(strings.TrimSpace(buildStrategy), "cnb")
	for k, v := range runtimeInfo {
		if v == "" {
			continue
		}
		if k == "START_CMD_SOURCE" {
			continue
		}
		envName := "BUILD_" + k
		if isCNB {
			switch k {
			case "START_CMD":
				if isProcfileCommandLine(v) {
					envName = "BUILD_AUTO_PROCFILE"
				}
			}
		}
		envs[envName] = &types.Env{
			Name:  envName,
			Value: v,
		}
	}
}

// GetMemory 获取内存
func (d *SourceCodeParse) GetMemory() int {
	return d.memory
}

// GetLang 获取识别语言
func (d *SourceCodeParse) GetLang() code.Lang {
	return d.Lang
}

// GetServiceInfo 获取service info
func (d *SourceCodeParse) GetServiceInfo() []ServiceInfo {
	serviceInfo := ServiceInfo{
		Ports:       d.GetPorts(),
		Envs:        d.GetEnvs(),
		Volumes:     d.GetVolumes(),
		Image:       d.GetImage(),
		Args:        d.GetArgs(),
		Branchs:     d.GetBranchs(),
		Memory:      d.memory,
		Lang:        d.GetLang(),
		ServiceType: model.ServiceTypeStatelessMultiple.String(),
		OS:              runtime.GOOS,
		Dockerfiles:     d.dockerfiles,
		DockerfilePorts: d.dockerfilePorts,
		RuntimeInfo:     d.runtimeInfo,
	}
	var res []ServiceInfo
	if d.isMulti && d.services != nil && len(d.services) > 0 {
		for idx := range d.services {
			svc := d.services[idx]
			info := serviceInfo
			info.ID = util.NewUUID()
			info.Name = svc.Name
			info.Cname = svc.Cname
			info.Packaging = svc.Packaging
			for i := range svc.Envs {
				info.Envs = append(info.Envs, *svc.Envs[i])
			}
			for i := range svc.Ports {
				info.Ports = append(info.Ports, *svc.Ports[i])
			}
			res = append(res, info)
		}
	} else {
		serviceInfo.Envs = d.GetEnvs()
		serviceInfo.Ports = d.GetPorts()
		res = []ServiceInfo{serviceInfo}
	}

	return res
}

func removeQuotes(value string) string {
	if len(value) > 0 && (value[0] == '"' || value[0] == '\'') {
		value = value[1:]
	}
	if len(value) > 0 && (value[len(value)-1] == '"' || value[0] == '\'') {
		value = value[:len(value)-1]
	}
	return value
}

func parseDockerfileExposePort(raw string) (int, string, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return 0, "", false
	}
	portPart := trimmed
	protoSuffix := ""
	if slash := strings.IndexByte(trimmed, '/'); slash != -1 {
		portPart = strings.TrimSpace(trimmed[:slash])
		protoSuffix = strings.ToLower(strings.TrimSpace(trimmed[slash+1:]))
	}
	port, err := strconv.Atoi(portPart)
	if err != nil || port <= 0 || port > 65535 {
		return 0, "", false
	}
	if protoSuffix == "udp" {
		return port, "udp", true
	}
	return port, GetPortProtocol(port), true
}

type dockerfileStage struct {
	base     string
	alias    string
	commands []sources.Command
}

func parseDockerfileFromStage(cm sources.Command) (base, alias string) {
	positional := make([]string, 0, len(cm.Value))
	for _, token := range cm.Value {
		for _, field := range strings.Fields(token) {
			if strings.HasPrefix(field, "--") {
				continue
			}
			positional = append(positional, field)
		}
	}
	if len(positional) == 0 {
		return "", ""
	}
	base = positional[0]
	if len(positional) >= 3 && strings.EqualFold(positional[1], "as") {
		alias = strings.ToLower(positional[2])
	}
	return base, alias
}

// resolveFinalDockerfileStages splits a multi-stage Dockerfile into stages and
// returns global pre-FROM ARG commands plus the inheritance chain ending at the
// final runtime stage. Unrelated builder stages are excluded so build-only
// EXPOSE/ENV/VOLUME declarations do not leak into the final image metadata.
func resolveFinalDockerfileStages(commands []sources.Command) ([]sources.Command, [][]sources.Command) {
	var globalArgs []sources.Command
	var stages []dockerfileStage
	stageByAlias := make(map[string]int)

	for _, cm := range commands {
		if strings.EqualFold(cm.Cmd, "from") {
			base, alias := parseDockerfileFromStage(cm)
			stages = append(stages, dockerfileStage{base: base, alias: alias})
			if alias != "" {
				stageByAlias[alias] = len(stages) - 1
			}
			continue
		}
		if len(stages) == 0 {
			if strings.EqualFold(cm.Cmd, "arg") {
				globalArgs = append(globalArgs, cm)
			}
			continue
		}
		stages[len(stages)-1].commands = append(stages[len(stages)-1].commands, cm)
	}
	if len(stages) == 0 {
		return nil, [][]sources.Command{commands}
	}

	chainIndices := make([]int, 0, len(stages))
	visited := make(map[int]bool)
	for cur := len(stages) - 1; cur >= 0 && !visited[cur]; {
		visited[cur] = true
		chainIndices = append(chainIndices, cur)
		parentIdx, ok := stageByAlias[strings.ToLower(stages[cur].base)]
		if !ok || parentIdx >= cur {
			break
		}
		cur = parentIdx
	}
	// Reverse to parent -> child order so final stage overrides inherited stages.
	chain := make([][]sources.Command, 0, len(chainIndices))
	for i := len(chainIndices) - 1; i >= 0; i-- {
		chain = append(chain, stages[chainIndices[i]].commands)
	}
	return globalArgs, chain
}

func extractDockerfilePorts(buildPath, dockerfile string) ([]types.Port, bool) {
	file, err := os.OpenInRoot(buildPath, dockerfile)
	if err != nil {
		return nil, false
	}
	defer file.Close()
	commands, err := sources.ParseReader(file)
	if err != nil {
		return nil, false
	}
	_, finalStages := resolveFinalDockerfileStages(commands)
	ports := make([]types.Port, 0)
	seen := make(map[int]int)
	for _, stageCmds := range finalStages {
		for _, cm := range stageCmds {
			if !strings.EqualFold(cm.Cmd, "expose") {
				continue
			}
			for _, v := range cm.Value {
				port, protocol, ok := parseDockerfileExposePort(v)
				if !ok {
					continue
				}
				item := types.Port{ContainerPort: port, Protocol: protocol}
				if idx, exists := seen[port]; exists {
					ports[idx] = item
				} else {
					seen[port] = len(ports)
					ports = append(ports, item)
				}
			}
		}
	}
	return ports, true
}

func (d *SourceCodeParse) parseDockerfileInfo(buildPath, dockerfile string) bool {
	file, err := os.OpenInRoot(buildPath, dockerfile)
	if err != nil {
		d.errappend(ErrorAndSolve(FatalError, err.Error(), "请确认Dockerfile路径是否正确"))
		return false
	}
	defer file.Close()
	commands, err := sources.ParseReader(file)
	if err != nil {
		d.errappend(ErrorAndSolve(FatalError, err.Error(), "请确认Dockerfile格式是否符合规范"))
		return false
	}

	globalArgs, finalStages := resolveFinalDockerfileStages(commands)
	ordered := make([]sources.Command, 0, len(globalArgs)+len(commands))
	ordered = append(ordered, globalArgs...)
	for _, stageCmds := range finalStages {
		ordered = append(ordered, stageCmds...)
	}

	for _, cm := range ordered {
		switch strings.ToLower(cm.Cmd) {
		case "arg":
			length := len(cm.Value)
			for i := 0; i < length; i++ {
				if kv := strings.Split(cm.Value[i], "="); len(kv) > 1 {
					key := "BUILD_ARG_" + kv[0]
					d.envs[key] = &types.Env{Name: key, Value: removeQuotes(kv[1])}
				} else {
					if i+1 >= length {
						logrus.Error("Parse ARG format error at ", cm.Value[i])
						continue
					}
					key := "BUILD_ARG_" + cm.Value[i]
					d.envs[key] = &types.Env{Name: key, Value: removeQuotes(cm.Value[i+1])}
					i++
				}
			}
		case "env":
			length := len(cm.Value)
			for i := 0; i < len(cm.Value); i++ {
				if kv := strings.Split(cm.Value[i], "="); len(kv) > 1 {
					d.envs[kv[0]] = &types.Env{Name: kv[0], Value: kv[1]}
				} else {
					if i+1 >= length {
						logrus.Error("Parse ENV format error at ", cm.Value[1])
						continue
					}
					d.envs[cm.Value[i]] = &types.Env{Name: cm.Value[i], Value: cm.Value[i+1]}
					i++
				}
			}
		case "expose":
			for _, v := range cm.Value {
				if port, protocol, ok := parseDockerfileExposePort(v); ok {
					d.ports[port] = &types.Port{ContainerPort: port, Protocol: protocol}
				}
			}
		case "volume":
			for _, v := range cm.Value {
				d.volumes[v] = &types.Volume{VolumePath: v, VolumeType: model.ShareFileVolumeType.String()}
			}
		}
	}
	// dockerfile empty args
	d.args = []string{}
	return true
}

func basicAuth(username, password string) string {
	auth := username + ":" + password
	return base64.StdEncoding.EncodeToString([]byte(auth))
}

// buildRuntimeInfo constructs a structured RuntimeInfo from the flat runtimeInfo map.
// This provides a typed API response while BUILD_* envs are still used for the actual build process.
func (d *SourceCodeParse) buildRuntimeInfo(runtimeInfo map[string]string, lang code.Lang, inventories ...map[string][]code.CNBVersion) *types.RuntimeInfo {
	var inventory []code.CNBVersion
	if len(inventories) > 0 {
		inventory = inventories[0][code.RuntimeLanguageKey(lang)]
	} else {
		inventory = code.GetCNBVersions(lang.String())
	}
	if runtimeInfo == nil {
		return nil
	}

	info := types.NewRuntimeInfo(lang.String())
	if runtimeInfo["GOVERSION"] != "" {
		info.LanguageVersion = runtimeInfo["GOVERSION"]
	}

	// Set language version
	if version, ok := runtimeInfo["RUNTIMES"]; ok {
		// Resolve fuzzy version (e.g. "20.x") to exact CNB version (e.g. "20.20.0")
		if matched := code.MatchCNBVersionFromInventory(lang.String(), version, inventory); matched != "" {
			info.LanguageVersion = matched
		} else {
			info.LanguageVersion = version
		}
	}
	// Check multiple possible source field names for different languages
	if source, ok := runtimeInfo["NODE_VERSION_SOURCE"]; ok {
		info.VersionSource = source
	} else if source, ok := runtimeInfo["RUNTIMES_SOURCE"]; ok {
		info.VersionSource = source
	}
	if info.VersionSource == "default" && info.LanguageVersion == "" {
		info.LanguageVersion = code.MatchCNBVersionFromInventory(lang.String(), "", inventory)
	}

	// Build framework info if present
	if framework, ok := runtimeInfo["FRAMEWORK"]; ok && framework != "" {
		displayName := runtimeInfo["FRAMEWORK_DISPLAY_NAME"]
		if displayName == "" {
			displayName = framework
		}
		info.WithFramework(
			framework,
			displayName,
			runtimeInfo["FRAMEWORK_VERSION"],
			runtimeInfo["RUNTIME_TYPE"],
		)
	}

	// Build package manager info if present
	if pkgManager, ok := runtimeInfo["PACKAGE_TOOL"]; ok && pkgManager != "" {
		info.WithPackageManager(
			pkgManager,
			runtimeInfo["PACKAGE_MANAGER_VERSION"],
			runtimeInfo["PACKAGE_LOCK_FILE"],
		)
	}

	// Build config if present
	outputDir := runtimeInfo["OUTPUT_DIR"]
	buildCmd := runtimeInfo["BUILD_CMD"]
	startCmd := runtimeInfo["START_CMD"]
	installCmd := runtimeInfo["INSTALL_CMD"]
	if outputDir != "" || buildCmd != "" || startCmd != "" || installCmd != "" {
		info.WithBuildConfig(outputDir, buildCmd, startCmd, installCmd)
	}

	// Config files detection
	configFiles := &types.ConfigFiles{}
	hasConfigFiles := false
	if runtimeInfo["HAS_NPMRC"] == "true" {
		configFiles.HasNpmrc = true
		hasConfigFiles = true
	}
	if runtimeInfo["HAS_YARNRC"] == "true" {
		configFiles.HasYarnrc = true
		hasConfigFiles = true
	}
	if runtimeInfo["HAS_DOCKERFILE"] == "true" {
		configFiles.HasDockerfile = true
		hasConfigFiles = true
	}
	if runtimeInfo["HAS_PROCFILE"] == "true" {
		configFiles.HasProcfile = true
		hasConfigFiles = true
	}
	if hasConfigFiles {
		info.ConfigFiles = configFiles
	}

	return info
}
