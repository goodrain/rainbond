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

package api

import (
	"net/http"
)

// ClusterInterface -
type ClusterInterface interface {
	GetClusterInfo(w http.ResponseWriter, r *http.Request)
	MavenSettingList(w http.ResponseWriter, r *http.Request)
	MavenSettingAdd(w http.ResponseWriter, r *http.Request)
	MavenSettingUpdate(w http.ResponseWriter, r *http.Request)
	MavenSettingDelete(w http.ResponseWriter, r *http.Request)
	MavenSettingDetail(w http.ResponseWriter, r *http.Request)
	BatchGetGateway(w http.ResponseWriter, r *http.Request)
	GetNamespace(w http.ResponseWriter, r *http.Request)
	GetNamespaceResource(w http.ResponseWriter, r *http.Request)
	ConvertResource(w http.ResponseWriter, r *http.Request)
	ResourceImport(w http.ResponseWriter, r *http.Request)
	GetResource(w http.ResponseWriter, r *http.Request)
	AddResource(w http.ResponseWriter, r *http.Request)
	DeleteResource(w http.ResponseWriter, r *http.Request)
	PreviewDeleteResources(w http.ResponseWriter, r *http.Request)
	BatchDeleteResource(w http.ResponseWriter, r *http.Request)
	ReconcileResources(w http.ResponseWriter, r *http.Request)
	UpdateResource(w http.ResponseWriter, r *http.Request)
	SyncResource(w http.ResponseWriter, r *http.Request)
	YamlResourceName(w http.ResponseWriter, r *http.Request)
	YamlResourceDetailed(w http.ResponseWriter, r *http.Request)
	YamlResourceImport(w http.ResponseWriter, r *http.Request)
	CreateShellPod(w http.ResponseWriter, r *http.Request)
	DeleteShellPod(w http.ResponseWriter, r *http.Request)
	RbdLog(w http.ResponseWriter, r *http.Request)
	GetRbdPods(w http.ResponseWriter, r *http.Request)
	HistoryRbdLogs(w http.ResponseWriter, r *http.Request)
	ListPlugins(w http.ResponseWriter, r *http.Request)
	PluginExists(w http.ResponseWriter, r *http.Request)
	CreateRBDPlugin(w http.ResponseWriter, r *http.Request)
	ListAbilities(w http.ResponseWriter, r *http.Request)
	GetAbility(w http.ResponseWriter, r *http.Request)
	UpdateAbility(w http.ResponseWriter, r *http.Request)
	ListRainbondComponents(w http.ResponseWriter, r *http.Request)
	GetRegionStatus(w http.ResponseWriter, r *http.Request)
	GetLangVersion(w http.ResponseWriter, r *http.Request)
	UpdateLangVersion(w http.ResponseWriter, r *http.Request)
	CreateLangVersion(w http.ResponseWriter, r *http.Request)
	DeleteLangVersion(w http.ResponseWriter, r *http.Request)
	ListCNBFrameworks(w http.ResponseWriter, r *http.Request)
	Upgrade(w http.ResponseWriter, r *http.Request)
	ListUpgradeStatus(w http.ResponseWriter, r *http.Request)
	GetUpgradeSupervisorState(w http.ResponseWriter, r *http.Request)
	SetOverScore(w http.ResponseWriter, r *http.Request)
	RegionReadiness(w http.ResponseWriter, r *http.Request)
	BootstrapAgentKubeconfig(w http.ResponseWriter, r *http.Request)
}

// NodesInterface -
type NodesInterface interface {
	ListNodes(w http.ResponseWriter, r *http.Request)
	ListNodeArch(w http.ResponseWriter, r *http.Request)
	GetNode(w http.ResponseWriter, r *http.Request)
	NodeAction(w http.ResponseWriter, r *http.Request)
	ListLabels(w http.ResponseWriter, r *http.Request)
	UpdateLabels(w http.ResponseWriter, r *http.Request)
	ListTaints(w http.ResponseWriter, r *http.Request)
	UpdateTaints(w http.ResponseWriter, r *http.Request)
}

// TenantInterface interface
type TenantInterface interface {
	TenantInterfaceWithV1
	TenantResources(w http.ResponseWriter, r *http.Request)
	ServiceResources(w http.ResponseWriter, r *http.Request)
	Tenant(w http.ResponseWriter, r *http.Request)
	Tenants(w http.ResponseWriter, r *http.Request)
	ServicesInfo(w http.ResponseWriter, r *http.Request)
	TenantsWithResource(w http.ResponseWriter, r *http.Request)
	TenantsQuery(w http.ResponseWriter, r *http.Request)
	TenantsGetByName(w http.ResponseWriter, r *http.Request)
	SumTenants(w http.ResponseWriter, r *http.Request)
	SingleTenantResources(w http.ResponseWriter, r *http.Request)
	GetSupportProtocols(w http.ResponseWriter, r *http.Request)
	TransPlugins(w http.ResponseWriter, r *http.Request)
	ServicesCount(w http.ResponseWriter, r *http.Request)
	GetManyDeployVersion(w http.ResponseWriter, r *http.Request)
	LimitTenantResource(w http.ResponseWriter, r *http.Request)
	TenantResourcesStatus(w http.ResponseWriter, r *http.Request)
	CheckResourceName(w http.ResponseWriter, r *http.Request)
	Log(w http.ResponseWriter, r *http.Request)
}

// HelmInterface HelmInterface
type HelmInterface interface {
	CheckHelmApp(w http.ResponseWriter, r *http.Request)
	GetChartInformation(w http.ResponseWriter, r *http.Request)
	GetYamlByChart(w http.ResponseWriter, r *http.Request)
	GetUploadChartInformation(w http.ResponseWriter, r *http.Request)
	CheckUploadChart(w http.ResponseWriter, r *http.Request)
	GetUploadChartResource(w http.ResponseWriter, r *http.Request)
	ImportUploadChartResource(w http.ResponseWriter, r *http.Request)
	GetUploadChartValue(w http.ResponseWriter, r *http.Request)
}

// ServiceInterface ServiceInterface
type ServiceInterface interface {
	SetLanguage(w http.ResponseWriter, r *http.Request)
	SingleServiceInfo(w http.ResponseWriter, r *http.Request)
	CheckCode(w http.ResponseWriter, r *http.Request)
	Event(w http.ResponseWriter, r *http.Request)
	BuildList(w http.ResponseWriter, r *http.Request)
	CreateService(w http.ResponseWriter, r *http.Request)
	UpdateService(w http.ResponseWriter, r *http.Request)
	Dependency(w http.ResponseWriter, r *http.Request)
	Dependencys(w http.ResponseWriter, r *http.Request)

	Env(w http.ResponseWriter, r *http.Request)
	Ports(w http.ResponseWriter, r *http.Request)
	PutPorts(w http.ResponseWriter, r *http.Request)
	PortOuterController(w http.ResponseWriter, r *http.Request)
	PortInnerController(w http.ResponseWriter, r *http.Request)
	RollBack(w http.ResponseWriter, r *http.Request)
	AddVolume(w http.ResponseWriter, r *http.Request)
	UpdVolume(w http.ResponseWriter, r *http.Request)
	DeleteVolume(w http.ResponseWriter, r *http.Request)
	Pods(w http.ResponseWriter, r *http.Request)
	VolumeDependency(w http.ResponseWriter, r *http.Request)
	Probe(w http.ResponseWriter, r *http.Request)
	Label(w http.ResponseWriter, r *http.Request)
	Share(w http.ResponseWriter, r *http.Request)
	ShareResult(w http.ResponseWriter, r *http.Request)
	BuildVersionInfo(w http.ResponseWriter, r *http.Request)
	RetireBuildVersion(w http.ResponseWriter, r *http.Request)
	InspectBuildVersionRetirement(w http.ResponseWriter, r *http.Request)
	GetDeployVersion(w http.ResponseWriter, r *http.Request)
	AutoscalerRules(w http.ResponseWriter, r *http.Request)
	ScalingRecords(w http.ResponseWriter, r *http.Request)
	AddServiceMonitors(w http.ResponseWriter, r *http.Request)
	DeleteServiceMonitors(w http.ResponseWriter, r *http.Request)
	UpdateServiceMonitors(w http.ResponseWriter, r *http.Request)
	UploadPackage(w http.ResponseWriter, r *http.Request)
	K8sAttributes(w http.ResponseWriter, r *http.Request)
	SetVMFixedPodIP(w http.ResponseWriter, r *http.Request)
	VMLiveUpdateCapability(w http.ResponseWriter, r *http.Request)
	ExistingVMSnapshotCapability(w http.ResponseWriter, r *http.Request)
}

// TenantInterfaceWithV1 funcs for both v2 and v1
type TenantInterfaceWithV1 interface {
	StartService(w http.ResponseWriter, r *http.Request)
	StopService(w http.ResponseWriter, r *http.Request)
	RestartService(w http.ResponseWriter, r *http.Request)
	VerticalService(w http.ResponseWriter, r *http.Request)
	HorizontalService(w http.ResponseWriter, r *http.Request)
	BuildService(w http.ResponseWriter, r *http.Request)
	PauseService(w http.ResponseWriter, r *http.Request)
	UNPauseService(w http.ResponseWriter, r *http.Request)
	CreateVMExport(w http.ResponseWriter, r *http.Request)
	GetVMExport(w http.ResponseWriter, r *http.Request)
	CreateVMSnapshot(w http.ResponseWriter, r *http.Request)
	FileManageService(w http.ResponseWriter, r *http.Request)
	DeployService(w http.ResponseWriter, r *http.Request)
	UpgradeService(w http.ResponseWriter, r *http.Request)
	StatusService(w http.ResponseWriter, r *http.Request)
	StatusServiceList(w http.ResponseWriter, r *http.Request)
	StatusContainerID(w http.ResponseWriter, r *http.Request)
}

// LogInterface log interface
type LogInterface interface {
	HistoryLogs(w http.ResponseWriter, r *http.Request)
	LogList(w http.ResponseWriter, r *http.Request)
	LogFile(w http.ResponseWriter, r *http.Request)
	LogSocket(w http.ResponseWriter, r *http.Request)
	LogByAction(w http.ResponseWriter, r *http.Request)
	TenantLogByAction(w http.ResponseWriter, r *http.Request)
	Events(w http.ResponseWriter, r *http.Request)
	EventLog(w http.ResponseWriter, r *http.Request)
	MyTeamsEvents(w http.ResponseWriter, r *http.Request)
}

// PluginInterface plugin interface
type PluginInterface interface {
	PluginAction(w http.ResponseWriter, r *http.Request)
	PluginDefaultENV(w http.ResponseWriter, r *http.Request)
	PluginBuild(w http.ResponseWriter, r *http.Request)
	GetAllPluginBuildVersions(w http.ResponseWriter, r *http.Request)
	GetPluginBuildVersion(w http.ResponseWriter, r *http.Request)
	DeletePluginBuildVersion(w http.ResponseWriter, r *http.Request)
	PluginSet(w http.ResponseWriter, r *http.Request)
	DeletePluginRelation(w http.ResponseWriter, r *http.Request)
	GePluginEnvWhichCanBeSet(w http.ResponseWriter, r *http.Request)
	UpdateVersionEnv(w http.ResponseWriter, r *http.Request)
	GetPluginDefaultEnvs(w http.ResponseWriter, r *http.Request)
	SharePlugin(w http.ResponseWriter, r *http.Request)
	SharePluginResult(w http.ResponseWriter, r *http.Request)
	BatchInstallPlugins(w http.ResponseWriter, r *http.Request)
	BatchBuildPlugins(w http.ResponseWriter, r *http.Request)
}

// RulesInterface RulesInterface
type RulesInterface interface {
}

// AppInterface app handle interface
type AppInterface interface {
	ShareDeliveryArtifact(w http.ResponseWriter, r *http.Request)
	DeliveryArtifactStatus(w http.ResponseWriter, r *http.Request)
	ExportApp(w http.ResponseWriter, r *http.Request)
	Download(w http.ResponseWriter, r *http.Request)
	Upload(w http.ResponseWriter, r *http.Request)
	NewUpload(w http.ResponseWriter, r *http.Request)
	ImportID(w http.ResponseWriter, r *http.Request)
	ImportApp(w http.ResponseWriter, r *http.Request)
	UploadID(w http.ResponseWriter, r *http.Request)
}

// LongVersionInterface long version interface
type LongVersionInterface interface {
	UploadLongVersion(w http.ResponseWriter, r *http.Request)
	OptionLongVersion(w http.ResponseWriter, r *http.Request)
	DownloadLongVersion(w http.ResponseWriter, r *http.Request)
}

// ApplicationInterface tenant application interface
type ApplicationInterface interface {
	CreateApp(w http.ResponseWriter, r *http.Request)
	BatchCreateApp(w http.ResponseWriter, r *http.Request)
	UpdateApp(w http.ResponseWriter, r *http.Request)
	ListApps(w http.ResponseWriter, r *http.Request)
	ListComponents(w http.ResponseWriter, r *http.Request)
	BatchBindService(w http.ResponseWriter, r *http.Request)
	DeleteApp(w http.ResponseWriter, r *http.Request)
	DeleteK8sApp(w http.ResponseWriter, r *http.Request)
	AddConfigGroup(w http.ResponseWriter, r *http.Request)
	UpdateConfigGroup(w http.ResponseWriter, r *http.Request)

	BatchUpdateComponentPorts(w http.ResponseWriter, r *http.Request)
	GetAppStatus(w http.ResponseWriter, r *http.Request)
	Install(w http.ResponseWriter, r *http.Request)
	ListServices(w http.ResponseWriter, r *http.Request)
	ListHelmAppReleases(w http.ResponseWriter, r *http.Request)
	DeleteConfigGroup(w http.ResponseWriter, r *http.Request)
	BatchDeleteConfigGroup(w http.ResponseWriter, r *http.Request)
	ListConfigGroups(w http.ResponseWriter, r *http.Request)
	SyncComponents(w http.ResponseWriter, r *http.Request)
	SyncAppConfigGroups(w http.ResponseWriter, r *http.Request)
	ListAppStatuses(w http.ResponseWriter, r *http.Request)
	ListGovernanceMode(w http.ResponseWriter, r *http.Request)
	CheckGovernanceMode(w http.ResponseWriter, r *http.Request)
	CreateGovernanceModeCR(w http.ResponseWriter, r *http.Request)
	UpdateGovernanceModeCR(w http.ResponseWriter, r *http.Request)
	DeleteGovernanceModeCR(w http.ResponseWriter, r *http.Request)
	GetWatchOperatorManaged(w http.ResponseWriter, r *http.Request)
	ChangeVolumes(w http.ResponseWriter, r *http.Request)
}

// Gatewayer gateway api interface
type Gatewayer interface {
	HTTPRule(w http.ResponseWriter, r *http.Request)
	TCPRule(w http.ResponseWriter, r *http.Request)
	GetAvailablePort(w http.ResponseWriter, r *http.Request)
	RuleConfig(w http.ResponseWriter, r *http.Request)
	Certificate(w http.ResponseWriter, r *http.Request)
	GatewayHTTPRoute(w http.ResponseWriter, r *http.Request)
	BatchGatewayHTTPRoute(w http.ResponseWriter, r *http.Request)
	GatewayCertificate(w http.ResponseWriter, r *http.Request)
	GatewayClientCA(w http.ResponseWriter, r *http.Request)
}

// ThirdPartyServicer is an interface for defining methods for third-party service.
type ThirdPartyServicer interface {
	Endpoints(w http.ResponseWriter, r *http.Request)
}

// Labeler is an interface for defining methods to get information of labels.
type Labeler interface {
	Labels(w http.ResponseWriter, r *http.Request)
}

// AppRestoreInterface defines api methods to restore app.
// app means market service.
type AppRestoreInterface interface {
	RestoreEnvs(w http.ResponseWriter, r *http.Request)
	RestorePorts(w http.ResponseWriter, r *http.Request)
	RestoreVolumes(w http.ResponseWriter, r *http.Request)
	RestoreProbe(w http.ResponseWriter, r *http.Request)
	RestoreDeps(w http.ResponseWriter, r *http.Request)
	RestoreDepVols(w http.ResponseWriter, r *http.Request)
	RestorePlugins(w http.ResponseWriter, r *http.Request)
}

// PodInterface defines api methods about k8s pods.
type PodInterface interface {
	PodDetail(w http.ResponseWriter, r *http.Request)
	PodLogs(w http.ResponseWriter, r *http.Request)
	PodExec(w http.ResponseWriter, r *http.Request)
	SystemPodLogs(w http.ResponseWriter, r *http.Request)
	SystemPodDetail(w http.ResponseWriter, r *http.Request)
}

// RegistryAuthSecretInterface registry auth secret interface
type RegistryAuthSecretInterface interface {
	RegistryAuthSecret(w http.ResponseWriter, r *http.Request)
}

// RegistryInterface registry  interface
type RegistryInterface interface {
	GetAllRepo(w http.ResponseWriter, r *http.Request)
	GetTagsByRepoName(w http.ResponseWriter, r *http.Request)
	CheckRegistry(w http.ResponseWriter, r *http.Request)
}

// GatewayInterface api gateway interface
type GatewayInterface interface {
	GatewayRouteInterface
	GatewayServiceInterface
	GatewayCertInterface
	GatewayLoadBalancerInterface
}

// GatewayRouteInterface api gateway route interface
type GatewayRouteInterface interface {
	GetHTTPBindDomains(w http.ResponseWriter, r *http.Request)
	GetTCPBindDomains(w http.ResponseWriter, r *http.Request)

	OpenOrCloseDomains(w http.ResponseWriter, r *http.Request)

	GetHTTPAPIRoute(w http.ResponseWriter, r *http.Request)
	CreateHTTPAPIRoute(w http.ResponseWriter, r *http.Request)
	UpdateHTTPAPIRoute(w http.ResponseWriter, r *http.Request)
	DeleteHTTPAPIRoute(w http.ResponseWriter, r *http.Request)

	GetTCPRoute(w http.ResponseWriter, r *http.Request)
	CreateTCPRoute(w http.ResponseWriter, r *http.Request)
	ConfigureTCPRouteTrafficPolicy(w http.ResponseWriter, r *http.Request)
	UpdateTCPRoute(w http.ResponseWriter, r *http.Request)
	DeleteTCPRoute(w http.ResponseWriter, r *http.Request)

	CreateCertManager(w http.ResponseWriter, r *http.Request)
	CheckCertManager(w http.ResponseWriter, r *http.Request)
	GetCertManager(w http.ResponseWriter, r *http.Request)
	DeleteCertManager(w http.ResponseWriter, r *http.Request)
	ConfigureHTTPRouteMTLS(w http.ResponseWriter, r *http.Request)
	DisableHTTPRouteMTLS(w http.ResponseWriter, r *http.Request)
}

// GatewayServiceInterface api gateway service interface
type GatewayServiceInterface interface {
	GetRBDService(w http.ResponseWriter, r *http.Request)
	GetAPIService(w http.ResponseWriter, r *http.Request)
	CreateAPIService(w http.ResponseWriter, r *http.Request)
	UpdateAPIService(w http.ResponseWriter, r *http.Request)
	DeleteAPIService(w http.ResponseWriter, r *http.Request)
}

// GatewayCertInterface api gateway cert interface
type GatewayCertInterface interface {
	GetCert(w http.ResponseWriter, r *http.Request)
	CreateCert(w http.ResponseWriter, r *http.Request)
	UpdateCert(w http.ResponseWriter, r *http.Request)
	DeleteCert(w http.ResponseWriter, r *http.Request)
}

// GatewayLoadBalancerInterface api gateway loadbalancer interface
type GatewayLoadBalancerInterface interface {
	CreateLoadBalancer(w http.ResponseWriter, r *http.Request)
	GetLoadBalancer(w http.ResponseWriter, r *http.Request)
	UpdateLoadBalancer(w http.ResponseWriter, r *http.Request)
	DeleteLoadBalancer(w http.ResponseWriter, r *http.Request)
}

// KubeBlocksInterface KubeBlocks related interface
type KubeBlocksInterface interface {
	GetSupportedDatabases(w http.ResponseWriter, r *http.Request)
	GetStorageClasses(w http.ResponseWriter, r *http.Request)
	GetBackupRepos(w http.ResponseWriter, r *http.Request)
	CreateBackupRepo(w http.ResponseWriter, r *http.Request)
	UpdateBackupRepo(w http.ResponseWriter, r *http.Request)
	DeleteBackupRepo(w http.ResponseWriter, r *http.Request)
	CreateCluster(w http.ResponseWriter, r *http.Request)
	GetClusterConnectInfos(w http.ResponseWriter, r *http.Request)
	GetClusterByID(w http.ResponseWriter, r *http.Request)
	ExpansionCluster(w http.ResponseWriter, r *http.Request)
	UpdateClusterBackupSchedules(w http.ResponseWriter, r *http.Request)
	CreateClusterBackup(w http.ResponseWriter, r *http.Request)
	GetClusterBackups(w http.ResponseWriter, r *http.Request)
	DeleteClusters(w http.ResponseWriter, r *http.Request)
	DeleteClusterBackup(w http.ResponseWriter, r *http.Request)
	ManageCluster(w http.ResponseWriter, r *http.Request)
	GetClusterPodDetail(w http.ResponseWriter, r *http.Request)
	GetClusterEvents(w http.ResponseWriter, r *http.Request)
	GetClusterParameters(w http.ResponseWriter, r *http.Request)
	ChangeClusterParameters(w http.ResponseWriter, r *http.Request)
	RestoreClusterFromBackup(w http.ResponseWriter, r *http.Request)
}
