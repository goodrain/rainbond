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
	"errors"
	"fmt"
	"runtime/debug"
	"strings"

	"github.com/goodrain/rainbond/db"
	guard "github.com/goodrain/rainbond/pkg/cleanup"

	"github.com/ghodss/yaml"

	"github.com/goodrain/rainbond/builder/parser"
	"github.com/goodrain/rainbond/event"
	"github.com/goodrain/rainbond/mq/api/grpc/pb"
	"github.com/pquerna/ffjson/ffjson"
	"github.com/sirupsen/logrus"
)

// ServiceCheckInput 任务输入数据
type ServiceCheckInput struct {
	CheckUUID string `json:"uuid"`
	//检测来源类型
	SourceType string `json:"source_type"`

	// 检测来源定义，
	// 代码： https://github.com/shurcooL/githubql.git master
	// docker-run: docker run --name xxx nginx:latest nginx
	// docker-compose: compose全文
	SourceBody      string `json:"source_body"`
	Namespace       string `json:"namespace"`
	Username        string `json:"username"`
	Password        string `json:"password"`
	Arch            string `json:"arch"`
	TenantID        string
	EventID         string `json:"event_id"`
	ComposeFilePath string `json:"compose_file_path"`
}

// ServiceCheckResult 应用检测结果
type ServiceCheckResult struct {
	//检测状态 Success Failure
	CheckStatus string                `json:"check_status"`
	ErrorInfos  parser.ParseErrorList `json:"error_infos"`
	ServiceInfo []parser.ServiceInfo  `json:"service_info"`
}

// CreateResult 创建检测结果
func CreateResult(ErrorInfos parser.ParseErrorList, ServiceInfo []parser.ServiceInfo) (ServiceCheckResult, error) {
	var sr ServiceCheckResult
	if ErrorInfos != nil && ErrorInfos.IsFatalError() {
		sr = ServiceCheckResult{
			CheckStatus: "Failure",
			ErrorInfos:  ErrorInfos,
			ServiceInfo: ServiceInfo,
		}
	} else {
		sr = ServiceCheckResult{
			CheckStatus: "Success",
			ErrorInfos:  ErrorInfos,
			ServiceInfo: ServiceInfo,
		}
	}
	//save result
	return sr, nil
}

// serviceCheck admits tar-backed checks before their parser can push images.
func (e *exectorManager) serviceCheck(task *pb.TaskMessage) {
	var input ServiceCheckInput
	if task == nil || ffjson.Unmarshal(task.TaskBody, &input) != nil {
		logrus.Error("Invalid service check request")
		return
	}
	_, packageSource, identityErr := guard.PackageCheckIdentity(task.TaskBody)
	if identityErr != nil {
		logrus.Error("Invalid service check identity")
		return
	}
	if !packageSource {
		e.serviceCheckAdmitted(task, nil)
		return
	}
	prior, err := db.GetManager().KeyValueDao().Get("/servicecheck/" + input.CheckUUID)
	if err != nil {
		logrus.Error("Service check result lookup unavailable")
		return
	}
	if prior != nil {
		return
	}
	err = runNativeBuildWithAdmission(db.GetManager().DB(), "service-check", input.CheckUUID, task.TaskBody, func(admission *nativeBuildAdmission) bool { return e.serviceCheckAdmitted(task, admission) })
	if err == nil {
		return
	}
	logrus.Error("Tar service check blocked or requires coordination verification")
	if !errors.Is(err, guard.ErrCoordinationBusy) {
		return
	}
	result, _ := CreateResult(parser.ParseErrorList{parser.ErrorAndSolve(parser.FatalError, "镜像仓库正在维护", parser.SolveAdvice("modify_image", "请在维护结束后重新提交检测"))}, nil)
	raw, _ := ffjson.Marshal(result)
	if saveErr := db.GetManager().KeyValueDao().Put("/servicecheck/"+input.CheckUUID, string(raw)); saveErr != nil {
		logrus.Error("Service check rejection could not be recorded")
	}
}

// serviceCheck 应用创建源检测
func (e *exectorManager) serviceCheckAdmitted(task *pb.TaskMessage, admission *nativeBuildAdmission) (confirmed bool) {
	//step1 判断应用源类型
	//step2 获取应用源介质，镜像Or源码
	//step3 解析判断应用源规范
	//完成
	var input ServiceCheckInput
	if err := ffjson.Unmarshal(task.TaskBody, &input); err != nil {
		logrus.Error("Unmarshal service check input data error.", err.Error())
		return
	}
	logger := event.GetManager().GetLogger(input.EventID)
	defer event.GetManager().ReleaseLogger(logger)
	defer func() {
		if r := recover(); r != nil {
			logrus.Errorf("service check error: %v", r)
			debug.PrintStack()
			logger.Error("The back-end service has deserted, please try again.", map[string]string{"step": "callback", "status": "failure"})
		}
	}()
	logger.Info("Start component deploy source check.", map[string]string{"step": "starting"})
	logServiceCheckProgress(logger, "开始检查服务，类型: %s", input.SourceType)
	var pr parser.Parser
	switch input.SourceType {
	case "docker-run":
		dockerParser := parser.CreateDockerRunOrImageParse(input.Username, input.Password, input.SourceBody, e.imageClient, logger, input.Namespace)
		dockerParser.SetTargetArch(input.Arch)
		pr = dockerParser
	case "docker-compose":
		// 如果提供了 event_id，使用项目包方式
		if input.EventID != "" {
			composeFilePath := input.ComposeFilePath
			if composeFilePath == "" {
				composeFilePath = "docker-compose.yml"
			}
			logrus.Infof("使用项目包方式检查 docker-compose，event_id: %s, compose_file_path: %s", input.EventID, composeFilePath)
			pr = parser.CreateDockerComposeParseFromProject(input.EventID, composeFilePath, input.Username, input.Password, logger)
		} else {
			// 传统方式：直接传递 YAML 内容
			if len(input.SourceBody) == 0 {
				logger.Error("Docker compose content is empty", map[string]string{"step": "callback", "status": "failure"})
				return
			}
			var yamlbody = input.SourceBody
			if input.SourceBody[0] == '{' {
				yamlbyte, err := yaml.JSONToYAML([]byte(input.SourceBody))
				if err != nil {
					logrus.Error("Invalid compose JSON")
					logger.Error("The dockercompose file is not in the correct format", map[string]string{"step": "callback", "status": "failure"})
					return
				}
				yamlbody = string(yamlbyte)
			}
			logrus.Infof("使用传统方式检查 docker-compose，直接解析 YAML 内容")
			pr = parser.CreateDockerComposeParse(yamlbody, input.Username, input.Password, logger)
		}
	case "sourcecode":
		pr = parser.CreateSourceCodeParse(input.SourceBody, logger)
	case "third-party-service":
		pr = parser.CreateThirdPartyServiceParse(input.SourceBody, logger)
	case "package_build":
		pr = parser.CreateSourceCodeParse(input.SourceBody, logger)
	case "vm-run":
		pr = parser.CreateVMServiceParse(input.SourceBody, logger)
	}
	if pr == nil {
		logger.Error("Creating component source types is not supported", map[string]string{"step": "callback", "status": "failure"})
		logrus.Errorf("不支持的服务类型: %s", input.SourceType)
		return
	}
	logServiceCheckProgress(logger, "开始解析服务配置，类型: %s", input.SourceType)
	errList := pr.Parse()
	logServiceCheckProgress(logger, "服务配置解析完成，类型: %s, 错误数: %d", input.SourceType, len(errList))
	for i, err := range errList {
		if err.SolveAdvice == "" && input.SourceType == "vm-run" {
			errList[i].SolveAdvice = "镜像地址或镜像格式不正确，请检查镜像地址和镜像格式"
		}
		if err.SolveAdvice == "" && input.SourceType != "sourcecode" && input.SourceType != "vm-run" && input.SourceType != "docker-compose" {
			// Get image name for better error message
			imageName := pr.GetImage().String()
			if imageName != "" {
				errList[i].SolveAdvice = fmt.Sprintf("请检查镜像名称是否正确：%s", imageName)
			} else {
				errList[i].SolveAdvice = "请检查镜像配置是否正确"
			}
		}
		if err.SolveAdvice == "" && input.SourceType == "sourcecode" {
			errList[i].SolveAdvice = "源码智能解析失败"
		}
	}
	serviceInfos := pr.GetServiceInfo()
	sr, err := CreateResult(errList, serviceInfos)
	if err != nil {
		logrus.Errorf("create check result error,%s", err.Error())
		logger.Error("创建检测结果失败。", map[string]string{"step": "callback", "status": "failure"})
		return
	}
	k := fmt.Sprintf("/servicecheck/%s", input.CheckUUID)
	v := sr
	vj, err := ffjson.Marshal(&v)
	if err != nil {
		logrus.Errorf("mashal servicecheck value error, %v", err)
		logger.Error("格式化检测结果失败。", map[string]string{"step": "callback", "status": "failure"})
		return
	}
	err = admission.saveServiceCheckResult(input.CheckUUID, string(vj))
	if err != nil {
		logrus.Errorf("put servicecheck k %s into db error, %v", k, err)
		logger.Error("存储检测结果失败。", map[string]string{"step": "callback", "status": "failure"})
		return
	}
	logrus.Info(serviceCheckCompletionLogSummary(input.SourceType, sr.CheckStatus))
	logger.Info("创建检测结果成功。", map[string]string{"step": "last", "status": "success"})
	return sr.CheckStatus == "Success"
}

func serviceCheckCompletionLogSummary(sourceType, checkStatus string) string {
	status := strings.ToLower(strings.TrimSpace(checkStatus))
	if status == "" {
		status = "unknown"
	}
	return fmt.Sprintf("check service by type: %s completed with check status: %s", sourceType, status)
}

func logServiceCheckProgress(logger event.Logger, format string, args ...interface{}) {
	message := fmt.Sprintf(format, args...)
	logrus.Info(message)
	if logger == nil {
		return
	}
	logger.Info(message, map[string]string{"step": "service_check", "status": "running"})
}
