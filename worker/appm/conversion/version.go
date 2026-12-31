// RAINBOND, Application Management Platform
// Copyright (C) 2014-2017 Goodrain Co., Ltd.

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

package conversion

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/goodrain/rainbond/pkg/vmrestore"

	"github.com/goodrain/rainbond/util/portprotocol"

	v2 "github.com/apache/apisix-ingress-controller/pkg/kube/apisix/apis/config/v2"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/google/uuid"
	"k8s.io/apimachinery/pkg/api/resource"
	kubevirtv1 "kubevirt.io/api/core/v1"

	"github.com/goodrain/rainbond/builder/sources"

	"github.com/goodrain/rainbond/builder"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/model"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util"
	"github.com/goodrain/rainbond/util/envutil"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	"github.com/goodrain/rainbond/worker/appm/volume"
	"github.com/jinzhu/gorm"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/util/intstr"
	"sigs.k8s.io/yaml"
)

func updateAPISixRoute(as *v1.AppService) error {
	time.Sleep(5 * time.Second)
	// 找到这个端口对应的真实的k8s svc的 name
	ports, err := db.GetManager().TenantServicesPortDao().GetOuterPorts(as.ServiceID)
	if err != nil {
		return err
	}
	apisixRoutes, err1 := k8s.Default().ApiSixClient.ApisixV2().ApisixRoutes(as.GetNamespace()).List(context.Background(), metav1.ListOptions{
		LabelSelector: "service_alias=" + as.ServiceAlias,
	})

	if err1 != nil {
		logrus.Errorf("get apisix route error: %v", err1)
		return err
	}
	for _, port := range ports {
		// 重新绑定他的后端地址
		for _, apisixroute := range apisixRoutes.Items {
			var backends []v2.ApisixRouteHTTPBackend
			apisixroute.Spec.HTTP[0].Name = uuid.New().String()[0:8]
			for _, backend := range apisixroute.Spec.HTTP[0].Backends {
				if backend.ServicePort.IntVal == int32(port.ContainerPort) {
					backend.ServiceName = port.K8sServiceName
					backends = append(backends, backend)
				}
			}
			get, err := k8s.Default().ApiSixClient.ApisixV2().ApisixRoutes(as.GetNamespace()).Get(context.Background(), apisixroute.Name, metav1.GetOptions{})
			if err != nil {
				logrus.Errorf("get apisix route error: %v", err)
				continue
			}
			get.Spec.HTTP[0].Backends = backends //重新定义的后端地址
			_, err2 := k8s.Default().ApiSixClient.ApisixV2().ApisixRoutes(as.GetNamespace()).Update(context.Background(), get, metav1.UpdateOptions{})
			if err2 != nil {
				logrus.Errorf("update apisix route error: %v", err)
				continue
			}
		}
	}
	return nil
}

// TenantServiceVersion service deploy version conv. define pod spec
func TenantServiceVersion(as *v1.AppService, dbmanager db.Manager) error {
	return tenantServiceVersion(as, dbmanager, true)
}

func tenantServiceVersion(as *v1.AppService, dbmanager db.Manager, resolveBindings bool) error {
	version, err := dbmanager.VersionInfoDao().GetVersionByDeployVersion(as.DeployVersion, as.ServiceID)
	if err != nil {
		return fmt.Errorf("get service deploy version %s failure %s", as.DeployVersion, err.Error())
	}

	media := ""
	if as.GetVirtualMachine() != nil {
		media, err = volume.VMSourceMedia(version, as.ServiceID, as.DeployVersion)
		if err != nil {
			return err
		}
	}
	if resolveBindings {
		if err := loadVMRestoreBindingView(as, dbmanager, media == "iso"); err != nil {
			return err
		}
	}

	if !as.RestoreRender {
		go updateAPISixRoute(as)
	}

	envVarSecrets := as.GetEnvVarSecrets(true)
	logrus.Debugf("[getMainContainer] %d secrets as envs were found.", len(envVarSecrets))

	envs, err := createEnv(as, dbmanager, envVarSecrets)
	if err != nil {
		return fmt.Errorf("conv service envs failure %s", err.Error())
	}

	if as.GetVirtualMachine() != nil {
		if err := hydrateVMRuntimeExtensionSet(as, dbmanager); err != nil {
			return fmt.Errorf("hydrate vm runtime extension set failure: %v", err)
		}
	}
	if err := applyEffectiveVMSourceMedia(as, version); err != nil {
		return err
	}
	dv, err := createVolumes(as, version, envs, envVarSecrets, dbmanager)
	if err != nil {
		return fmt.Errorf("create volume in pod template error :%s", err.Error())
	}
	//need service mesh sidecar, volume kubeconfig
	if as.NeedProxy {
		dv.SetVolume(dbmodel.ShareFileVolumeType, "kube-config", "/etc/kubernetes", "/grdata/kubernetes", corev1.HostPathDirectoryOrCreate, true)
	}
	nodeSelector, err := createNodeSelector(as, dbmanager)
	if err != nil {
		return fmt.Errorf("create node selector failure: %v", err)
	}
	labels, err := createLabels(as, dbmanager)
	if err != nil {
		return fmt.Errorf("get label failure: %v", err)
	}
	tolerations, err := createToleration(nodeSelector, as, dbmanager)
	if err != nil {
		return fmt.Errorf("create toleration %v", err)
	}
	dnsPolicy, err := createDNSPolicy(as, dbmanager)
	if err != nil {
		return fmt.Errorf("create dns policy failure: %v", err)
	}
	var vct []corev1.PersistentVolumeClaim
	if as.GetStatefulSet() != nil {
		vct, err = getVolumeClaimTemplate(as, dbmanager)
		if err != nil {
			return fmt.Errorf("get volumeclaimtemplate failure: %v", err)
		}
	}
	annotations, err := createPodAnnotations(as, dbmanager)
	if err != nil {
		return fmt.Errorf("get annotation failure: %v", err)
	}
	affinity, err := createAffinity(as, dbmanager)
	if err != nil {
		return fmt.Errorf("create affinity failure: %v", err)
	}
	san, err := createServiceAccountName(as, dbmanager)
	if err != nil {
		return fmt.Errorf("craete service account name failure: %v", err)
	}
	var terminationGracePeriodSeconds int64 = 10
	vmt := kubevirtv1.VirtualMachineInstanceTemplateSpec{}
	podtmpSpec := corev1.PodTemplateSpec{}
	vmDataVolumeTemplates := dv.GetVMDataVolumeTemplates()
	if as.GetVirtualMachine() != nil {
		runtimeExtensions, runtimeEnvs, runtimeSecrets, runtimeFiles := as.ExtensionSet, envs, envVarSecrets, dv.GetVMGuestFiles()
		runtimeExtensions = make(map[string]string, len(as.ExtensionSet)+1)
		for key, value := range as.ExtensionSet {
			runtimeExtensions[key] = value
		}
		runtimeExtensions["service_id"] = as.ServiceID
		if as.VMRestoredRuntime != nil {
			runtimeExtensions = vmRuntimeExtensionsForRestoredDisk(as.ExtensionSet)
			runtimeEnvs = nil
			runtimeSecrets = nil
			runtimeFiles = nil
		}
		vmRuntime, err := buildVMRuntimeConfig(runtimeExtensions, runtimeEnvs, runtimeSecrets, runtimeFiles)
		if err != nil {
			return fmt.Errorf("create vm runtime config failure: %v", err)
		}
		as.VMStartupHints = &vmrestore.VMStartupHints{ConfigMaps: []vmrestore.VMStartupConfigMap{}}
		for _, v := range vmRuntime.Volumes {
			if v.CloudInitNoCloud != nil {
				as.VMStartupHints.NoCloudVolumeName = v.Name
				as.VMStartupHints.NoCloudDiskName = v.Name
			}
			if v.ConfigMap != nil {
				as.VMStartupHints.ConfigMaps = append(as.VMStartupHints.ConfigMaps, vmrestore.VMStartupConfigMap{VolumeName: v.Name, DiskName: v.Name, Name: v.ConfigMap.Name})
			}
		}
		for _, configMap := range vmRuntime.ConfigMaps {
			as.SetConfigMap(configMap)
		}
		labels["kubevirt.io/domain"] = as.GetK8sWorkloadName()
		bootPath := resolveVMBootPath(as.ExtensionSet, vmDataVolumeTemplates)
		if as.VMRuntimeSource != nil {
			bootPath = runtimeSyncBootPath(as)
		}
		if err := validateVMBootPath(as.ExtensionSet, bootPath); err != nil {
			return fmt.Errorf("validate vm boot path failure: %v", err)
		}
		volumes := dv.GetVMVolume()
		var rootBlankDataVolumeName string
		volumes, vmDataVolumeTemplates, rootBlankDataVolumeName = prepareVMImageBootVolumes(
			bootPath,
			vmVersionImage(version),
			volumes,
			vmDataVolumeTemplates,
		)
		logrus.Infof(
			"vm template assemble flags: service_id=%s service_alias=%s initial_disks=%s initial_volumes=%s data_volume_templates=%s",
			as.ServiceID,
			as.ServiceAlias,
			summarizeVMDisks(dv.GetVMDisk()),
			summarizeVMVolumes(dv.GetVMVolume()),
			summarizeVMDataVolumeTemplates(vmDataVolumeTemplates),
		)
		volumes = append(volumes, vmRuntime.Volumes...)
		disks := dv.GetVMDisk()
		disks = prepareVMImageBootDisks(bootPath, disks, rootBlankDataVolumeName)
		disks = append(disks, vmRuntime.Disks...)
		layout, err := buildVMDiskLayout(as.ExtensionSet)
		if err != nil {
			return fmt.Errorf("create vm disk layout failure: %v", err)
		}
		volumes, disks = appendVMContainerDiskCDROMs(volumes, disks, layout)
		switch bootPath {
		case vmBootPathISOInstaller:
			disks = appendISOInstallerDisk(disks, nil)
		case vmBootPathVMImageRootDisk:
			disks = appendVMImageRootDisk(disks, nil)
		}
		layoutDisks, err := applyVMDiskLayout(as.ExtensionSet, disks, dv.GetVMDiskMeta(), bootPath)
		if err != nil {
			return fmt.Errorf("create vm disk layout failure: %v", err)
		}
		disks = layoutDisks
		disks = applyVMLoginRootDiskBus(disks, dv.GetVMDiskMeta(), bootPath, vmRuntime.RootDiskBus)
		layoutVolumes, err := applyVMBootVolumeLayout(as.ExtensionSet, volumes, bootPath)
		if err != nil {
			return fmt.Errorf("create vm volume layout failure: %v", err)
		}
		volumes = layoutVolumes
		vmDataVolumeTemplates = filterReferencedVMDataVolumeTemplates(vmDataVolumeTemplates, volumes)
		logrus.Infof(
			"vm template assemble result: service_id=%s service_alias=%s final_disks=%s final_volumes=%s final_data_volume_templates=%s",
			as.ServiceID,
			as.ServiceAlias,
			summarizeVMDisks(disks),
			summarizeVMVolumes(volumes),
			summarizeVMDataVolumeTemplates(vmDataVolumeTemplates),
		)

		reource := createVMResources(as)
		readinessProbe, livenessProbe := selectVMProbes(func(mode string) *kubevirtv1.Probe {
			return createVMProbe(as, dbmanager, mode)
		})
		standardVMCPU := buildStandardVMCPU(as.ContainerCPU, as.ExtensionSet[vmOSNameKey])
		standardVMMemory := buildStandardVMMemory(as.ContainerMemory)
		domainSpec := kubevirtv1.DomainSpec{
			Resources: reource,
			CPU:       standardVMCPU,
			Memory:    standardVMMemory,
			Machine:   &kubevirtv1.Machine{Type: "q35"},
			Devices: kubevirtv1.Devices{
				Disks:       disks,
				Interfaces:  withStableVMInterfaceMACs(vmRuntime.Interfaces, as.ServiceID),
				GPUs:        vmRuntime.GPUs,
				HostDevices: vmRuntime.HostDevices,
			},
		}
		applyVMBootModeForPath(&domainSpec, as.ExtensionSet, bootPath)
		logrus.Infof(
			"vm template resolved: service_id=%s service_alias=%s boot_path=%s boot_mode=%s disks=%s volumes=%s",
			as.ServiceID,
			as.ServiceAlias,
			bootPath,
			strings.TrimSpace(as.ExtensionSet["vm_boot_mode"]),
			summarizeVMDisks(domainSpec.Devices.Disks),
			summarizeVMVolumes(volumes),
		)

		vmt = kubevirtv1.VirtualMachineInstanceTemplateSpec{
			ObjectMeta: metav1.ObjectMeta{
				Name:        as.GetK8sWorkloadName() + "-vmi-spec",
				Labels:      labels,
				Annotations: annotations,
			},
			Spec: kubevirtv1.VirtualMachineInstanceSpec{
				Domain:         domainSpec,
				NodeSelector:   nodeSelector,
				ReadinessProbe: readinessProbe,
				LivenessProbe:  livenessProbe,
				Affinity:       affinity,
				SchedulerName: func() string {
					if name, ok := as.ExtensionSet["shcedulername"]; ok {
						return name
					}
					return ""
				}(),
				Tolerations:                   tolerations,
				TerminationGracePeriodSeconds: &terminationGracePeriodSeconds,
				Volumes:                       volumes,
				Hostname: func() string {
					if nodeID, ok := as.ExtensionSet["hostname"]; ok {
						return nodeID
					}
					return ""
				}(),
				Networks:  vmRuntime.Networks,
				DNSPolicy: corev1.DNSPolicy(dnsPolicy),
			},
		}
		targetArch := resolveVMTargetArch(as.ExtensionSet, nodeSelector, affinity)
		applyARM64VMDomainDefaults(&vmt.Spec.Domain, &vmt.Spec, targetArch)
		if dnsPolicy == "None" {
			dnsConfig, err := createDNSConfig(as, dbmanager)
			if err != nil {
				return fmt.Errorf("create dns config %v", err)
			}
			vmt.Spec.DNSConfig = dnsConfig
		}
	} else {
		volumes, err := getVolumes(dv, as, dbmanager)
		if err != nil {
			return fmt.Errorf("get volume failure: %v", err)
		}
		container, err := getMainContainer(as, version, dv, envs, envVarSecrets, dbmanager)
		if err != nil {
			return fmt.Errorf("conv service main container failure %s", err.Error())
		}

		aliases, err := getHostAliases(as, dbmanager)
		if err != nil {
			return fmt.Errorf("hostAliases service main container failure %s", err.Error())
		}
		if len(aliases) == 0 {
			aliases = append(aliases, createHostAliases(as)...)
		}
		podSecurityContext, err := createPodSecurityContext(as, dbmanager)
		if err != nil {
			return fmt.Errorf("create pod security context %v", err)
		}
		podtmpSpec = corev1.PodTemplateSpec{
			ObjectMeta: metav1.ObjectMeta{
				Labels:      labels,
				Annotations: configFilePodAnnotations(annotations, as.GetConfigMaps()),
				Name:        as.GetK8sWorkloadName() + "-pod-spec",
			},
			Spec: corev1.PodSpec{
				ImagePullSecrets: setImagePullSecrets(),
				Volumes:          volumes,
				Containers:       []corev1.Container{*container},
				NodeSelector:     nodeSelector,
				Tolerations:      tolerations,
				Affinity:         affinity,
				HostAliases:      aliases,
				Hostname: func() string {
					if nodeID, ok := as.ExtensionSet["hostname"]; ok {
						return nodeID
					}
					return ""
				}(),
				NodeName: func() string {
					if nodeID, ok := as.ExtensionSet["selectnode"]; ok {
						return nodeID
					}
					return ""
				}(),
				HostNetwork: createHostNetwork(as, dbmanager),
				SchedulerName: func() string {
					if name, ok := as.ExtensionSet["shcedulername"]; ok {
						return name
					}
					return ""
				}(),
				ServiceAccountName:    san,
				ShareProcessNamespace: util.Bool(createShareProcessNamespace(as, dbmanager)),
				DNSPolicy:             corev1.DNSPolicy(dnsPolicy),
				HostIPC:               createHostIPC(as, dbmanager),
				SecurityContext:       podSecurityContext,
			},
		}
	}

	if dnsPolicy == "None" {
		dnsConfig, err := createDNSConfig(as, dbmanager)
		if err != nil {
			return fmt.Errorf("create dns config %v", err)
		}
		podtmpSpec.Spec.DNSConfig = dnsConfig
	}
	if as.GetDeployment() != nil || as.GetDaemonSet() != nil {
		podtmpSpec.Spec.TerminationGracePeriodSeconds = &terminationGracePeriodSeconds
	}
	if as.GetJob() != nil {
		podtmpSpec.Spec.RestartPolicy = "Never"
	}
	if as.GetCronJob() != nil || as.GetBetaCronJob() != nil {
		podtmpSpec.Spec.RestartPolicy = "OnFailure"
	}

	if as.ServiceType == v1.TypeKubeBlocks {
		return convKubeBlocksComponent(as, dbmanager)
	}

	//set to deployment or statefulset job or cronjob
	as.SetPodAndVMTemplate(podtmpSpec, vmt, vct)
	if vm := as.GetVirtualMachine(); vm != nil {
		vm.Spec.DataVolumeTemplates = vmDataVolumeTemplates
		if as.VMRestoredRuntime != nil {
			clients := k8s.Default()
			if clients == nil || clients.Clientset == nil {
				return vmrestore.ErrReferenceUnavailable
			}
			projected, err := vmrestore.ProjectRestoredRuntime(context.Background(), clients.Clientset, vm, *as.VMRestoredRuntime)
			if err != nil {
				return err
			}
			*vm = *projected
			if vm.Spec.Template != nil {
				restoredArch := resolveVMTargetArch(as.ExtensionSet, vm.Spec.Template.Spec.NodeSelector, vm.Spec.Template.Spec.Affinity)
				applyARM64VMDomainDefaults(&vm.Spec.Template.Spec.Domain, &vm.Spec.Template.Spec, restoredArch)
			}
			vmDataVolumeTemplates = vm.Spec.DataVolumeTemplates
		}
		if manifests := buildVMArtifactImportManifests(as.GetNamespace(), vmDataVolumeTemplates); len(manifests) > 0 {
			as.SetManifests(append(as.GetManifests(), manifests...))
		}
	}
	return nil
}

func convKubeBlocksComponent(as *v1.AppService, dbmanager db.Manager) error {
	return nil
}

func getMainContainer(as *v1.AppService, version *dbmodel.VersionInfo, dv *volume.Define, envs []corev1.EnvVar, envVarSecrets []*corev1.Secret, dbmanager db.Manager) (*corev1.Container, error) {
	// secret as container environment variables
	envFromSecrets, err := getENVFromSource(as, dbmanager)
	if err != nil {
		return nil, err
	}
	for _, secret := range envVarSecrets {
		envFromSecrets = append(envFromSecrets, corev1.EnvFromSource{
			SecretRef: &corev1.SecretEnvSource{
				LocalObjectReference: corev1.LocalObjectReference{
					Name: secret.Name,
				},
			},
		})
	}
	args := createArgs(version, envs)
	defaultResources := createResources(as)
	customResources, err := createCustomResources(as, dbmanager)
	if err != nil {
		return nil, err
	}
	osr, err := dbmanager.OverScoreDao().GetOverScoreRate()
	if err != nil {
		return nil, err
	}
	resources := handleResource(defaultResources, customResources, osr.OverScoreRate)
	ports := createPorts(as, dbmanager)
	imagename := version.ImageName
	if imagename == "" {
		if version.DeliveredType == "slug" {
			imagename = builder.RUNNERIMAGENAME
			if err := sources.ImagesPullAndPush(builder.RUNNERIMAGENAME, builder.GetRunnerImage(""), "", "", nil); err != nil {
				logrus.Errorf("[getMainContainer] get runner image failed: %v", err)
			}
		} else {
			imagename = version.DeliveredPath
		}
	}
	vm, err := createVolumeMounts(dv, as, dbmanager)
	if err != nil {
		return nil, err
	}
	security, err := createSecurityContext(as, dbmanager)
	if err != nil {
		return nil, err
	}
	c := &corev1.Container{
		Name:            as.K8sComponentName,
		Image:           imagename,
		Args:            args,
		Ports:           ports,
		Env:             envs,
		EnvFrom:         envFromSecrets,
		VolumeMounts:    vm,
		LivenessProbe:   createProbe(as, dbmanager, "liveness"),
		ReadinessProbe:  createProbe(as, dbmanager, "readiness"),
		Resources:       resources,
		SecurityContext: security,
	}
	label, err := dbmanager.TenantServiceLabelDao().GetPrivilegedLabel(as.ServiceID)
	if err != nil && err != gorm.ErrRecordNotFound {
		return nil, fmt.Errorf("get privileged label: %v", err)
	}
	if label != nil {
		logrus.Infof("service id: %s; enable privileged.", as.ServiceID)
		c.SecurityContext = &corev1.SecurityContext{Privileged: util.Bool(true)}
	}
	privilegedAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNamePrivileged)
	if err != nil {
		return nil, fmt.Errorf("get by privileged attribute error: %v", err)
	}
	if privilegedAttribute != nil {
		pril, err := strconv.ParseBool(privilegedAttribute.AttributeValue)
		if err != nil {
			return nil, err
		}
		c.SecurityContext = &corev1.SecurityContext{Privileged: util.Bool(pril)}
	}
	cmdAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameCmd)
	if err != nil && err != gorm.ErrRecordNotFound {
		return nil, fmt.Errorf("get by cmd attribute error: %v", err)
	}
	if cmdAttribute != nil {
		cmdList, err := parseStringSequenceAttribute(cmdAttribute.AttributeValue)
		if err != nil {
			return nil, fmt.Errorf("parse cmd attribute error: %v", err)
		}
		if len(cmdList) > 0 {
			c.Command = cmdList
		}
	}
	argsAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameArgs)
	if err != nil && err != gorm.ErrRecordNotFound {
		return nil, fmt.Errorf("get by args attribute error: %v", err)
	}
	if argsAttribute != nil {
		argsList, err := parseStringSequenceAttribute(argsAttribute.AttributeValue)
		if err != nil {
			return nil, fmt.Errorf("parse args attribute error: %v", err)
		}
		if len(argsList) > 0 {
			c.Args = argsList
		}
	}
	workingDirAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameWorkingDir)
	if err != nil && err != gorm.ErrRecordNotFound {
		return nil, fmt.Errorf("get by workingDir attribute error: %v", err)
	}
	if workingDirAttribute != nil && workingDirAttribute.AttributeValue != "" {
		c.WorkingDir = workingDirAttribute.AttributeValue
	}
	lifeCycle, err := createLifecycle(as, dbmanager)
	if err != nil {
		return nil, err
	}
	if lifeCycle != nil {
		c.Lifecycle = lifeCycle
	}
	return c, nil
}

func parseStringSequenceAttribute(attributeValue string) ([]string, error) {
	value := strings.TrimSpace(attributeValue)
	if value == "" {
		return nil, nil
	}

	var jsonItems []interface{}
	if err := json.Unmarshal([]byte(value), &jsonItems); err == nil {
		return stringSequenceFromInterfaceSlice(jsonItems)
	}

	var yamlValue interface{}
	if err := yaml.Unmarshal([]byte(value), &yamlValue); err == nil {
		if items, ok := yamlValue.([]interface{}); ok {
			return stringSequenceFromInterfaceSlice(items)
		}
	}

	return []string{value}, nil
}

func stringSequenceFromInterfaceSlice(items []interface{}) ([]string, error) {
	result := make([]string, 0, len(items))
	for index, item := range items {
		value, ok := item.(string)
		if !ok {
			return nil, fmt.Errorf("sequence item %d must be string", index)
		}
		result = append(result, value)
	}
	return result, nil
}

func createArgs(version *dbmodel.VersionInfo, envs []corev1.EnvVar) (args []string) {
	if version.Cmd == "" {
		return
	}
	configs := make(map[string]string, len(envs))
	for _, env := range envs {
		configs[env.Name] = env.Value
	}
	cmd := util.ParseVariable(version.Cmd, configs)
	if parsed, err := util.SplitShellWords(cmd); err == nil {
		return parsed
	}
	args = strings.Split(cmd, " ")
	args = util.RemoveSpaces(args)
	return args
}

// createEnv create service container env
func createEnv(as *v1.AppService, dbmanager db.Manager, envVarSecrets []*corev1.Secret) ([]corev1.EnvVar, error) {
	var envs []corev1.EnvVar
	var envsAll []*dbmodel.TenantServiceEnvVar
	//set logger env
	//todo: user define and set logger config
	envs = append(envs, corev1.EnvVar{
		Name:  "LOGGER_DRIVER_NAME",
		Value: "streamlog",
	})

	bootSeqDepServiceIDs := as.ExtensionSet["boot_seq_dep_service_ids"]
	logrus.Debugf("boot sequence dep service ids: %s", bootSeqDepServiceIDs)

	//set relation app outer env
	var relationIDs []string
	relations, err := dbmanager.TenantServiceRelationDao().GetTenantServiceRelations(as.ServiceID)
	if err != nil {
		return nil, err
	}
	if len(relations) > 0 {
		for _, r := range relations {
			relationIDs = append(relationIDs, r.DependServiceID)
		}
		//set service all dependces ids
		as.Dependces = relationIDs
		es, err := dbmanager.TenantServiceEnvVarDao().GetDependServiceEnvs(relationIDs, []string{"outer", "both"})
		if err != nil {
			return nil, err
		}
		if es != nil {
			envsAll = append(envsAll, es...)
		}

		serviceAliases, err := dbmanager.TenantServiceDao().GetWorkloadNameByIDs(relationIDs)
		if err != nil {
			return nil, err
		}
		var Depend string
		var startupSequenceDependencies []string
		for _, sa := range serviceAliases {
			if Depend != "" {
				Depend += ","
			}
			Depend += fmt.Sprintf("%s-%s:%s", sa.K8sApp, sa.K8sComponentName, sa.ComponentID)

			if bootSeqDepServiceIDs != "" && strings.Contains(bootSeqDepServiceIDs, sa.ComponentID) {
				startupSequenceDependencies = append(startupSequenceDependencies, sa.ServiceAlias)
			}
		}
		envs = append(envs, corev1.EnvVar{Name: "_DEPEND_SERVICE", Value: Depend})
		envs = append(envs, corev1.EnvVar{Name: "_DEPEND_SERVICE_COUNT", Value: strconv.Itoa(len(serviceAliases))})
		envs = append(envs, corev1.EnvVar{Name: "_STARTUP_SEQUENCE_DEPENDENCIES", Value: strings.Join(startupSequenceDependencies, ",")})

		if as.GovernanceMode == model.GovernanceModeBuildInServiceMesh {
			as.NeedProxy = true
		}
	}

	//set app relation env
	relations, err = dbmanager.TenantServiceRelationDao().GetTenantServiceRelationsByDependServiceID(as.ServiceID)
	if err != nil {
		return nil, err
	}
	if len(relations) > 0 {
		var relationIDs []string
		for _, r := range relations {
			relationIDs = append(relationIDs, r.ServiceID)
		}
		serviceAliass, err := dbmanager.TenantServiceDao().GetServiceAliasByIDs(relationIDs)
		if err != nil {
			return nil, err
		}
		var Depend string
		for _, sa := range serviceAliass {
			if Depend != "" {
				Depend += ","
			}
			Depend += fmt.Sprintf("%s:%s", sa.ServiceAlias, sa.ServiceID)
		}
		envs = append(envs, corev1.EnvVar{Name: "_REVERSE_DEPEND_SERVICE", Value: Depend})
	}

	//set app port and net env
	ports, err := dbmanager.TenantServicesPortDao().GetPortsByServiceID(as.ServiceID)
	if err != nil {
		return nil, err
	}
	if len(ports) > 0 {
		var portStr string
		var minPort int
		var protocol string
		for _, port := range ports {
			if minPort == 0 || minPort > port.ContainerPort {
				minPort = port.ContainerPort
				protocol = port.Protocol
			}
			if portStr != "" {
				portStr += ":"
			}
			portStr += fmt.Sprintf("%d", port.ContainerPort)
		}
		envs = append(envs, corev1.EnvVar{Name: "_PORT", Value: strconv.Itoa(minPort)})
		envs = append(envs, corev1.EnvVar{Name: "_PROTOCOL", Value: protocol})
		menvs := convertRulesToEnvs(as, dbmanager, ports)
		if len(envs) > 0 {
			envs = append(envs, menvs...)
		}
		envs = append(envs, corev1.EnvVar{Name: "_MONITOR_PORT", Value: portStr})
	}

	//set app custom envs
	es, err := dbmanager.TenantServiceEnvVarDao().GetServiceEnvs(as.ServiceID, []string{"inner", "both", "outer"})
	if err != nil {
		return nil, err
	}
	if len(es) > 0 {
		envsAll = append(envsAll, es...)
	}
	for _, e := range envsAll {
		envs = append(envs, corev1.EnvVar{Name: strings.TrimSpace(e.AttrName), Value: e.AttrValue})
	}

	//set default env
	envs = append(envs, corev1.EnvVar{Name: "_NAMESPACE", Value: as.GetNamespace()})
	envs = append(envs, corev1.EnvVar{Name: "_TENANT_ID", Value: as.TenantID})
	envs = append(envs, corev1.EnvVar{Name: "_SERVICE_ID", Value: as.ServiceID})
	if envutil.IsCustomMemory(as.ContainerMemory) {
		envs = append(envs, corev1.EnvVar{Name: "CUSTOM_MEMORY_SIZE", Value: strconv.Itoa(as.ContainerMemory)})
	} else {
		envs = append(envs, corev1.EnvVar{Name: "MEMORY_SIZE", Value: envutil.GetMemoryType(as.ContainerMemory)})
	}
	envs = append(envs, corev1.EnvVar{Name: "_SERVICE_NAME", Value: as.GetK8sWorkloadName()})
	envs = append(envs, corev1.EnvVar{Name: "_SERVICE_ALIAS", Value: as.ServiceAlias})
	envs = append(envs, corev1.EnvVar{Name: "_SERVICE_POD_NUM", Value: strconv.Itoa(as.Replicas)})
	envs = append(envs, corev1.EnvVar{Name: "_HOST_IP", ValueFrom: &corev1.EnvVarSource{
		FieldRef: &corev1.ObjectFieldSelector{
			FieldPath: "status.hostIP",
		},
	}})
	envs = append(envs, corev1.EnvVar{Name: "_POD_IP", ValueFrom: &corev1.EnvVarSource{
		FieldRef: &corev1.ObjectFieldSelector{
			FieldPath: "status.podIP",
		},
	}})
	envs = append(envs, corev1.EnvVar{Name: "_POD_NAME", ValueFrom: &corev1.EnvVarSource{
		FieldRef: &corev1.ObjectFieldSelector{
			FieldPath: "metadata.name",
		},
	}})
	var config = make(map[string]string, len(envs))
	for _, sec := range envVarSecrets {
		for k, v := range sec.Data {
			// The priority of component environment variable is higher than the one of the application.
			if val := config[k]; val == string(v) {
				continue
			}
			config[k] = string(v)
		}
	}
	// component env priority over the app configuration group
	for _, env := range envs {
		config[env.Name] = env.Value
	}

	for i, env := range envs {
		envs[i].Value = util.ParseVariable(env.Value, config)
	}
	envs = appendConfigGroupEnvs(envs, envVarSecrets, config)
	// set Extension set config item
	for k, v := range config {
		if strings.HasPrefix(k, "ES_") {
			as.ExtensionSet[strings.ToLower(k[3:])] = v
		}
	}
	var customEnvs []corev1.EnvVar
	envAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameENV)
	if err != nil {
		return nil, err
	}
	if envAttribute != nil {
		envAttributeJSON, err := yaml.YAMLToJSON([]byte(envAttribute.AttributeValue))
		if err != nil {
			logrus.Debug("envAttribute yaml to json error", err)
			return envs, nil
		}
		err = json.Unmarshal(envAttributeJSON, &customEnvs)
		if err != nil {
			logrus.Debug("envAttribute json unmarshal error", err)
			return envs, nil
		}
		envs = append(envs, customEnvs...)
	}
	return envs, nil
}

func convertRulesToEnvs(as *v1.AppService, dbmanager db.Manager, ports []*dbmodel.TenantServicesPort) (re []corev1.EnvVar) {
	defDomain := fmt.Sprintf(".%s.%s.", as.ServiceAlias, as.TenantName)
	httpRules, _ := dbmanager.HTTPRuleDao().ListByServiceID(as.ServiceID)
	portDomainEnv := make(map[int][]corev1.EnvVar)
	portProtocolEnv := make(map[int][]corev1.EnvVar)
	for i := range httpRules {
		rule := httpRules[i]
		portDomainEnv[rule.ContainerPort] = append(portDomainEnv[rule.ContainerPort], corev1.EnvVar{
			Name:  fmt.Sprintf("DOMAIN_%d", rule.ContainerPort),
			Value: rule.Domain,
		})
		portProtocolEnv[rule.ContainerPort] = append(portProtocolEnv[rule.ContainerPort], corev1.EnvVar{
			Name: fmt.Sprintf("DOMAIN_PROTOCOL_%d", rule.ContainerPort),
			Value: func() string {
				if rule.CertificateID != "" {
					return "https"
				}
				return "http"
			}(),
		})
	}
	var portInts []int
	for _, port := range ports {
		if *port.IsOuterService {
			portInts = append(portInts, port.ContainerPort)
		}
	}
	sort.Ints(portInts)
	var gloalDomain, gloalDomainProcotol string
	var firstDomain, firstDomainProcotol string
	for _, p := range portInts {
		if len(portDomainEnv[p]) == 0 {
			continue
		}
		var portDomain, portDomainProcotol string
		for i, renv := range portDomainEnv[p] {
			//custom http rule
			if !strings.Contains(renv.Value, defDomain) {
				if gloalDomain == "" {
					gloalDomain = renv.Value
					gloalDomainProcotol = portProtocolEnv[p][i].Value
				}
				portDomain = renv.Value
				portDomainProcotol = portProtocolEnv[p][i].Value
				break
			}
			if firstDomain == "" {
				firstDomain = renv.Value
				firstDomainProcotol = portProtocolEnv[p][i].Value
			}
		}
		if portDomain == "" {
			portDomain = portDomainEnv[p][0].Value
			portDomainProcotol = portProtocolEnv[p][0].Value
		}
		re = append(re, corev1.EnvVar{
			Name:  fmt.Sprintf("DOMAIN_%d", p),
			Value: portDomain,
		})
		re = append(re, corev1.EnvVar{
			Name:  fmt.Sprintf("DOMAIN_PROTOCOL_%d", p),
			Value: portDomainProcotol,
		})
	}
	if gloalDomain == "" {
		gloalDomain = firstDomain
		gloalDomainProcotol = firstDomainProcotol
	}
	if gloalDomain != "" {
		re = append(re, corev1.EnvVar{
			Name:  "DOMAIN",
			Value: gloalDomain,
		})
		re = append(re, corev1.EnvVar{
			Name:  "DOMAIN_PROTOCOL",
			Value: gloalDomainProcotol,
		})
	}
	return
}

func createVolumes(as *v1.AppService, version *dbmodel.VersionInfo, envs []corev1.EnvVar, secrets []*corev1.Secret, dbmanager db.Manager) (*volume.Define, error) {
	var define = &volume.Define{}
	vs, err := dbmanager.TenantServiceVolumeDao().GetTenantServiceVolumesByServiceID(version.ServiceID)
	if err != nil {
		return nil, err
	}
	for _, v := range vs {
		vol := volume.NewVolumeManager(as, v, nil, version, envs, secrets, dbmanager, false)
		if vol != nil {
			if err = vol.CreateVolume(define); err != nil {
				if as.GetVirtualMachine() != nil && (errors.Is(err, volume.ErrInvalidVMRegistryImport) || as.VMRuntimeSource != nil) {
					return nil, fmt.Errorf("create VM disk import volume %q: %w", v.VolumeName, err)
				}
				logrus.Warningf("service: %s, create volume: %s, error: %+v \n skip it", version.ServiceID, v.VolumeName, err.Error())
				continue
			}
		}
	}

	//handle Shared storage
	tsmr, err := dbmanager.TenantServiceMountRelationDao().GetTenantServiceMountRelationsByService(version.ServiceID)
	if err != nil {
		return nil, err
	}

	if vs != nil && len(tsmr) > 0 {
		for _, t := range tsmr {
			sv, err := dbmanager.TenantServiceVolumeDao().GetVolumeByServiceIDAndName(t.DependServiceID, t.VolumeName)
			if err != nil {
				if as.RestoreRender {
					return nil, vmrestore.ErrReferenceUnavailable
				}
				if strings.Contains(err.Error(), "record not found") {
					err := dbmanager.TenantServiceMountRelationDao().DElTenantServiceMountRelationByDepService(t.ServiceID, t.DependServiceID)
					if err != nil {
						logrus.Errorf("delete relation volume failure: %v", err)
					}
					continue
				}
				return nil, fmt.Errorf("service id: %s; volume name: %s; get dep volume: %v", t.DependServiceID, t.VolumeName, err)
			}
			vol := volume.NewVolumeManager(as, sv, t, version, envs, secrets, dbmanager, true)
			if vol != nil {
				if err = vol.CreateDependVolume(define); err != nil {
					logrus.Warningf("service: %s, create volume: %s, error: %+v \n skip it", version.ServiceID, t.VolumeName, err.Error())
					continue
				}
			}
		}
	}

	//handle slug file volume
	if version.DeliveredType == "slug" {
		//slug host path already is windows style
		define.SetVolume(dbmodel.ShareFileVolumeType, "slug", "/tmp/slug/slug.tgz", version.DeliveredPath, corev1.HostPathFile, true)
	}
	return define, nil
}

func getVolumeClaimTemplate(as *v1.AppService, dbmanager db.Manager) ([]corev1.PersistentVolumeClaim, error) {
	vctAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameVolumeClaimTemplate)
	if err != nil {
		return nil, err
	}
	var vct []corev1.PersistentVolumeClaim
	if vctAttribute != nil {
		err = yaml.Unmarshal([]byte(vctAttribute.AttributeValue), &vct)
		if err != nil {
			return nil, err
		}
	}
	return vct, nil
}

func getENVFromSource(as *v1.AppService, dbmanager db.Manager) ([]corev1.EnvFromSource, error) {
	logrus.Debugf("component getVolumeClaimTemplateYaml")
	envFromAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameENVFromSource)
	if err != nil {
		return nil, err
	}
	var envFromSource []corev1.EnvFromSource
	if envFromAttribute != nil {
		err = yaml.Unmarshal([]byte(envFromAttribute.AttributeValue), &envFromSource)
		if err != nil {
			return nil, err
		}
	}
	return envFromSource, nil
}

func getHostAliases(as *v1.AppService, dbmanager db.Manager) ([]corev1.HostAlias, error) {
	hostAliasesAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameHostAliases)
	if err != nil {
		return nil, err
	}
	var ha []corev1.HostAlias
	if hostAliasesAttribute != nil {
		VolumeAttributeJSON, err := yaml.YAMLToJSON([]byte(hostAliasesAttribute.AttributeValue))
		if err != nil {
			return nil, err
		}
		err = json.Unmarshal(VolumeAttributeJSON, &ha)
		if err != nil {
			logrus.Debug("hostAliasesAttribute json unmarshal error", err)
			return nil, err
		}
	}
	return ha, nil
}

func getVolumes(dv *volume.Define, as *v1.AppService, dbmanager db.Manager) ([]corev1.Volume, error) {
	volumes := dv.GetVolumes()
	volumeAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameVolumes)
	if err != nil {
		return nil, err
	}
	var vs []corev1.Volume
	if volumeAttribute != nil {
		VolumeAttributeJSON, err := yaml.YAMLToJSON([]byte(volumeAttribute.AttributeValue))
		if err != nil {
			return nil, err
		}
		err = json.Unmarshal(VolumeAttributeJSON, &vs)
		if err != nil {
			logrus.Debug("volumeAttribute json unmarshal error", err)
			return nil, err
		}
	}
	volumes = append(volumes, vs...)
	return volumes, nil
}

func createVMResources(as *v1.AppService) kubevirtv1.ResourceRequirements {
	var cpuRequest, cpuLimit int64
	if limit, ok := as.ExtensionSet["cpulimit"]; ok {
		limitint, _ := strconv.Atoi(limit)
		if limitint > 0 {
			cpuLimit = int64(limitint)
		}
	}
	if request, ok := as.ExtensionSet["cpurequest"]; ok {
		requestint, _ := strconv.Atoi(request)
		if requestint > 0 {
			cpuRequest = int64(requestint)
		}
	}
	if as.ContainerCPU > 0 && cpuRequest == 0 && cpuLimit == 0 {
		cpuLimit = int64(as.ContainerCPU)
		cpuRequest = int64(as.ContainerCPU)
	}
	_, res := createResourcesBySetting(as.ContainerMemory, cpuRequest, cpuLimit, int64(as.ContainerGPU), true)
	return *res
}

func createResources(as *v1.AppService) corev1.ResourceRequirements {
	var cpuRequest, cpuLimit int64
	if limit, ok := as.ExtensionSet["cpulimit"]; ok {
		limitint, _ := strconv.Atoi(limit)
		if limitint > 0 {
			cpuLimit = int64(limitint)
		}
	}
	if request, ok := as.ExtensionSet["cpurequest"]; ok {
		requestint, _ := strconv.Atoi(request)
		if requestint > 0 {
			cpuRequest = int64(requestint)
		}
	}
	if as.ContainerCPU > 0 && cpuRequest == 0 && cpuLimit == 0 {
		cpuLimit = int64(as.ContainerCPU)
		cpuRequest = int64(as.ContainerCPU)
	}
	res, _ := createResourcesBySetting(as.ContainerMemory, cpuRequest, cpuLimit, int64(as.ContainerGPU), false)
	return *res
}

func checkUpstreamPluginRelation(serviceID string, dbmanager db.Manager) (bool, error) {
	inBoundOK, err := dbmanager.TenantServicePluginRelationDao().CheckSomeModelPluginByServiceID(
		serviceID,
		model.InBoundNetPlugin)
	if err != nil {
		return false, err
	}
	if inBoundOK {
		return inBoundOK, nil
	}
	return dbmanager.TenantServicePluginRelationDao().CheckSomeModelPluginByServiceID(
		serviceID,
		model.InBoundAndOutBoundNetPlugin)
}
func createUpstreamPluginMappingPort(
	ports []*dbmodel.TenantServicesPort,
	pluginPorts []*dbmodel.TenantServicesStreamPluginPort,
) (
	[]*dbmodel.TenantServicesPort,
	error) {
	//start from 65301
	for i := range ports {
		port := ports[i]
		for _, pport := range pluginPorts {
			if pport.ContainerPort == port.ContainerPort {
				port.ContainerPort = pport.PluginPort
				port.MappingPort = pport.PluginPort
			}
		}
	}
	return ports, nil
}
func createPorts(as *v1.AppService, dbmanager db.Manager) (ports []corev1.ContainerPort) {
	ps, err := dbmanager.TenantServicesPortDao().GetPortsByServiceID(as.ServiceID)
	if err == nil && ps != nil && len(ps) > 0 {
		crt, err := checkUpstreamPluginRelation(as.ServiceID, dbmanager)
		if err != nil {
			logrus.Warningf("error getting service upstream plugin relation, %s", err.Error())
			return
		}
		if crt {
			pluginPorts, err := dbmanager.TenantServicesStreamPluginPortDao().GetPluginMappingPorts(
				as.ServiceID)
			if err != nil {
				logrus.Warningf("find upstream plugin mapping port error, %s", err.Error())
				return
			}
			ps, err = createUpstreamPluginMappingPort(ps, pluginPorts)
		}
		for i := range ps {
			p := ps[i]
			transports := portprotocol.Transports(p.Protocol)
			for _, transport := range transports {
				name := p.Name
				if len(transports) > 1 && name != "" {
					name = generateSVCPortName(string(transport), p.ContainerPort)
				}
				ports = append(ports, corev1.ContainerPort{ContainerPort: int32(p.ContainerPort), Protocol: transport, Name: name})
			}
		}
	}
	return
}

func createProbe(as *v1.AppService, dbmanager db.Manager, mode string) *corev1.Probe {
	if mode == "liveness" {
		probe := new(corev1.Probe)
		probeAttribute, _ := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameLiveNessProbe)
		if probeAttribute != nil && probeAttribute.AttributeValue != "" {
			err := yaml.Unmarshal([]byte(probeAttribute.AttributeValue), probe)
			if err != nil {
				logrus.Errorf("create vm probe failure: %v", err)
				return nil
			}
			return probe
		}
	} else {
		probe := new(corev1.Probe)
		probeAttribute, _ := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameReadinessProbe)
		if probeAttribute != nil && probeAttribute.AttributeValue != "" {
			err := yaml.Unmarshal([]byte(probeAttribute.AttributeValue), probe)
			if err != nil {
				logrus.Errorf("create vm probe failure: %v", err)
				return nil
			}
			return probe
		}
	}
	probe, err := dbmanager.ServiceProbeDao().GetServiceUsedProbe(as.ServiceID, mode)
	if err == nil && probe != nil {
		if mode == "liveness" {
			probe.SuccessThreshold = 1
		}
		if mode == "readiness" && probe.FailureThreshold < 1 {
			probe.FailureThreshold = 3
		}
		p := &corev1.Probe{
			FailureThreshold:    int32(probe.FailureThreshold),
			SuccessThreshold:    int32(probe.SuccessThreshold),
			InitialDelaySeconds: int32(probe.InitialDelaySecond),
			TimeoutSeconds:      int32(probe.TimeoutSecond),
			PeriodSeconds:       int32(probe.PeriodSecond),
		}
		if probe.Scheme == "tcp" {
			tcp := &corev1.TCPSocketAction{
				Port: intstr.FromInt(probe.Port),
			}
			p.TCPSocket = tcp
			return p
		} else if probe.Scheme == "http" {
			action := corev1.HTTPGetAction{Path: probe.Path, Port: intstr.FromInt(probe.Port)}
			if probe.HTTPHeader != "" {
				hds := strings.Split(probe.HTTPHeader, ",")
				var headers []corev1.HTTPHeader
				for _, hd := range hds {
					kv := strings.Split(hd, "=")
					if len(kv) == 1 {
						header := corev1.HTTPHeader{
							Name:  kv[0],
							Value: "",
						}
						headers = append(headers, header)
					} else if len(kv) == 2 {
						header := corev1.HTTPHeader{
							Name:  kv[0],
							Value: kv[1],
						}
						headers = append(headers, header)
					}
				}
				action.HTTPHeaders = headers
			}
			p.HTTPGet = &action
			return p
		} else if probe.Scheme == "cmd" {
			p.Exec = &corev1.ExecAction{Command: strings.Split(probe.Cmd, " ")}
			return p
		}
		return nil
	}
	if err != nil {
		logrus.Error("query probe error:", err.Error())
	}
	//TODO:create default probe
	return nil
}

func createVMProbe(as *v1.AppService, dbmanager db.Manager, mode string) *kubevirtv1.Probe {
	if mode == "liveness" {
		probeAttribute, _ := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameLiveNessProbe)
		if probeAttribute != nil && probeAttribute.AttributeValue != "" {
			probe, err := decodeVMProbeYAML([]byte(probeAttribute.AttributeValue))
			if err != nil {
				logrus.Errorf("create vm probe failure: %v", err)
				return nil
			}
			return probe
		}
	} else {
		probeAttribute, _ := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameReadinessProbe)
		if probeAttribute != nil && probeAttribute.AttributeValue != "" {
			probe, err := decodeVMProbeYAML([]byte(probeAttribute.AttributeValue))
			if err != nil {
				logrus.Errorf("create vm probe failure: %v", err)
				return nil
			}
			return probe
		}
	}

	probe, err := dbmanager.ServiceProbeDao().GetServiceUsedProbe(as.ServiceID, mode)
	if err == nil && probe != nil {
		if mode == "liveness" {
			probe.SuccessThreshold = 1
		}
		if mode == "readiness" && probe.FailureThreshold < 1 {
			probe.FailureThreshold = 3
		}
		p := &kubevirtv1.Probe{
			FailureThreshold:    int32(probe.FailureThreshold),
			SuccessThreshold:    int32(probe.SuccessThreshold),
			InitialDelaySeconds: int32(probe.InitialDelaySecond),
			TimeoutSeconds:      int32(probe.TimeoutSecond),
			PeriodSeconds:       int32(probe.PeriodSecond),
		}
		if probe.Scheme == "tcp" {
			tcp := &corev1.TCPSocketAction{
				Port: intstr.FromInt(probe.Port),
			}
			p.TCPSocket = tcp
			return p
		} else if probe.Scheme == "http" {
			action := corev1.HTTPGetAction{Path: probe.Path, Port: intstr.FromInt(probe.Port)}
			if probe.HTTPHeader != "" {
				hds := strings.Split(probe.HTTPHeader, ",")
				var headers []corev1.HTTPHeader
				for _, hd := range hds {
					kv := strings.Split(hd, "=")
					if len(kv) == 1 {
						header := corev1.HTTPHeader{
							Name:  kv[0],
							Value: "",
						}
						headers = append(headers, header)
					} else if len(kv) == 2 {
						header := corev1.HTTPHeader{
							Name:  kv[0],
							Value: kv[1],
						}
						headers = append(headers, header)
					}
				}
				action.HTTPHeaders = headers
			}
			p.HTTPGet = &action
			return p
		} else if probe.Scheme == "cmd" {
			p.Exec = &corev1.ExecAction{Command: strings.Split(probe.Cmd, " ")}
			return p
		}
		return nil
	}
	if err != nil {
		logrus.Error("query probe error:", err.Error())
	}
	//TODO:create default probe
	return nil
}

func decodeVMProbeYAML(raw []byte) (*kubevirtv1.Probe, error) {
	probe := new(kubevirtv1.Probe)
	if err := yaml.Unmarshal(raw, probe); err != nil {
		return nil, err
	}
	return probe, nil
}

func selectVMProbes(build func(mode string) *kubevirtv1.Probe) (readiness, liveness *kubevirtv1.Probe) {
	if build == nil {
		return nil, nil
	}
	return build("readiness"), build("liveness")
}

func createNodeSelector(as *v1.AppService, dbmanager db.Manager) (map[string]string, error) {
	selector := make(map[string]string)
	labels, err := dbmanager.TenantServiceLabelDao().GetTenantServiceNodeSelectorLabel(as.ServiceID)
	if err == nil && labels != nil && len(labels) > 0 {
		for _, l := range labels {
			if l.LabelValue == model.LabelKeyServicePrivileged {
				continue
			}
			if strings.Contains(l.LabelValue, "=") {
				kv := strings.SplitN(l.LabelValue, "=", 2)
				selector[kv[0]] = kv[1]
			} else {
				selector["rainbond_node_lable_"+l.LabelValue] = "true"
			}
		}
	}
	selectorAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameNodeSelector)
	if err != nil {
		return nil, err
	}
	if selectorAttribute != nil {
		err = json.Unmarshal([]byte(selectorAttribute.AttributeValue), &selector)
		if err != nil {
			return nil, err
		}
	}

	return selector, nil
}

func createLabels(as *v1.AppService, dbmanager db.Manager) (map[string]string, error) {
	labels := make(map[string]string)
	labelsAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameLabels)
	if err != nil {
		return nil, err
	}
	if labelsAttribute != nil {
		err = json.Unmarshal([]byte(labelsAttribute.AttributeValue), &labels)
		if err != nil {
			return nil, err
		}
	}
	labels["name"] = as.ServiceAlias
	labels["version"] = as.DeployVersion
	injectLabels := getInjectLabels(as)
	resultLabel := as.GetCommonLabels(labels, injectLabels)
	return resultLabel, nil
}

func createAffinity(as *v1.AppService, dbmanager db.Manager) (*corev1.Affinity, error) {
	var affinity corev1.Affinity
	nsr := make([]corev1.NodeSelectorRequirement, 0)
	podAffinity := make([]corev1.PodAffinityTerm, 0)
	podAntAffinity := make([]corev1.PodAffinityTerm, 0)
	labels, err := dbmanager.TenantServiceLabelDao().GetTenantServiceAffinityLabel(as.ServiceID)
	if err == nil && labels != nil && len(labels) > 0 {
		for _, l := range labels {
			if l.LabelKey == dbmodel.LabelKeyNodeSelector {
				if l.LabelValue == "windows" {
					continue
				}
			}
			if l.LabelKey == dbmodel.LabelKeyNodeAffinity {
				if l.LabelValue == "windows" {
					nsr = append(nsr, corev1.NodeSelectorRequirement{
						Operator: corev1.NodeSelectorOpIn,
						Values:   []string{l.LabelValue},
					})
					continue
				}
				if strings.Contains(l.LabelValue, "=") {
					kv := strings.SplitN(l.LabelValue, "=", 1)
					nsr = append(nsr, corev1.NodeSelectorRequirement{
						Key:      kv[0],
						Operator: corev1.NodeSelectorOpIn,
						Values:   []string{kv[1]},
					})
				} else {
					nsr = append(nsr, corev1.NodeSelectorRequirement{
						Key:      "rainbond_node_lable_" + l.LabelValue,
						Operator: corev1.NodeSelectorOpIn,
						Values:   []string{"true"},
					})
				}
			}
			if l.LabelKey == dbmodel.LabelKeyServiceAffinity {
				podAffinity = append(podAffinity, corev1.PodAffinityTerm{
					LabelSelector: metav1.SetAsLabelSelector(map[string]string{
						"name": l.LabelValue,
					}),
					Namespaces: []string{as.GetNamespace()},
				})
			}
			if l.LabelKey == dbmodel.LabelKeyServiceAntyAffinity {
				podAntAffinity = append(
					podAntAffinity, corev1.PodAffinityTerm{
						LabelSelector: metav1.SetAsLabelSelector(map[string]string{
							"name": l.LabelValue,
						}),
						Namespaces: []string{as.GetNamespace()},
					})
			}
		}
	}
	if hostname, ok := as.ExtensionSet["selecthost"]; ok {
		nsr = append(nsr, corev1.NodeSelectorRequirement{
			Key:      "kubernetes.io/hostname",
			Values:   []string{hostname},
			Operator: corev1.NodeSelectorOpIn,
		})
	}
	if len(nsr) > 0 {
		affinity.NodeAffinity = &corev1.NodeAffinity{
			RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{
				NodeSelectorTerms: []corev1.NodeSelectorTerm{
					{MatchExpressions: nsr},
				},
			},
		}
	}
	if len(podAffinity) > 0 {
		affinity.PodAffinity = &corev1.PodAffinity{
			RequiredDuringSchedulingIgnoredDuringExecution: podAffinity,
		}
	}
	if len(podAntAffinity) > 0 {
		affinity.PodAntiAffinity = &corev1.PodAntiAffinity{
			RequiredDuringSchedulingIgnoredDuringExecution: podAntAffinity,
		}
	}
	affinityAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameAffinity)
	if err != nil {
		return nil, err
	}
	if affinityAttribute != nil {
		AffinityAttributeJSON, err := yaml.YAMLToJSON([]byte(affinityAttribute.AttributeValue))
		if err != nil {
			return nil, err
		}
		err = json.Unmarshal(AffinityAttributeJSON, &affinity)
		if err != nil {
			return nil, err
		}
	}
	return &affinity, nil
}

func configFilePodAnnotations(annotations map[string]string, configMaps []*corev1.ConfigMap) map[string]string {
	files := make(map[string]map[string]string)
	for _, config := range configMaps {
		if config.Annotations[v1.ConfigFileScopeAnnotation] == v1.ConfigFileScopeOwned {
			files[config.Name] = config.Data
		}
	}
	if len(files) == 0 {
		return annotations
	}
	if annotations == nil {
		annotations = make(map[string]string)
	}
	content, _ := json.Marshal(files)
	annotations["rainbond.io/config-file-checksum"] = fmt.Sprintf("%x", sha256.Sum256(content))
	return annotations
}

func createPodAnnotations(as *v1.AppService, dbmanager db.Manager) (map[string]string, error) {
	annotations := make(map[string]string)
	annotationsAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameAnnotations)
	if err != nil {
		return nil, err
	}
	if annotationsAttribute != nil {
		err = json.Unmarshal([]byte(annotationsAttribute.AttributeValue), &annotations)
		if err != nil {
			return nil, err
		}
	}

	if as.Replicas <= 1 {
		annotations["rainbond.com/tolerate-unready-endpoints"] = "true"
	}
	if as.Replicas == 1 {
		podIP := strings.TrimSpace(as.ExtensionSet["pod_ip"])
		if podIP != "" {
			logrus.Debugf("custom set pod ip for calico, service %s, ip: %s", as.ServiceID, podIP)
			annotations["cni.projectcalico.org/ipAddrs"] = fmt.Sprintf("[\"%s\"]", podIP)
		}
	}
	if as.GetVirtualMachine() != nil {
		if fixedPodIPAnnotation, ok := resolveVMFixedPodIPAnnotation(as.ExtensionSet); ok {
			logrus.Debugf("custom set vm fixed pod ip for calico, service %s, annotation: %s", as.ServiceID, fixedPodIPAnnotation)
			annotations["cni.projectcalico.org/ipAddrs"] = fixedPodIPAnnotation
		}
	}
	return annotations, nil
}

func resolveVMFixedPodIPAnnotation(extensionSet map[string]string) (string, bool) {
	if !extensionEnabled(extensionSet["vm_fixed_ip_enabled"]) {
		return "", false
	}
	fixedIP := strings.TrimSpace(extensionSet["vm_fixed_ip"])
	if fixedIP == "" {
		return "", false
	}
	if strings.Contains(fixedIP, "/") {
		fixedIP = strings.SplitN(fixedIP, "/", 2)[0]
	}
	fixedIP = strings.TrimSpace(fixedIP)
	if fixedIP == "" {
		return "", false
	}
	return fmt.Sprintf("[\"%s\"]", fixedIP), true
}

func setImagePullSecrets() []corev1.LocalObjectReference {
	imagePullSecretName := os.Getenv("IMAGE_PULL_SECRET")
	if imagePullSecretName == "" {
		return nil
	}

	return []corev1.LocalObjectReference{
		{Name: imagePullSecretName},
	}
}

func buildVMArtifactImportManifests(namespace string, templates []kubevirtv1.DataVolumeTemplateSpec) []*unstructured.Unstructured {
	var manifests []*unstructured.Unstructured
	seen := make(map[string]struct{})
	for _, template := range templates {
		annotations := template.Annotations
		image := strings.TrimSpace(annotations[volume.VMArtifactImageAnnotation])
		serviceName := strings.TrimSpace(annotations[volume.VMArtifactServiceAnnotation])
		if image == "" || serviceName == "" {
			continue
		}
		if _, ok := seen[serviceName]; ok {
			continue
		}
		seen[serviceName] = struct{}{}

		labels := vmArtifactManifestLabels(template.Labels, serviceName)
		selector := map[string]any{
			volume.VMArtifactServiceAnnotation: serviceName,
		}
		manifests = append(manifests,
			vmArtifactServiceManifest(namespace, serviceName, labels, selector),
			vmArtifactDeploymentManifest(namespace, serviceName, image, labels, selector),
		)
	}
	return manifests
}

func vmArtifactManifestLabels(base map[string]string, serviceName string) map[string]any {
	labels := make(map[string]any, len(base)+2)
	for key, value := range base {
		labels[key] = value
	}
	labels["app"] = serviceName
	labels[volume.VMArtifactServiceAnnotation] = serviceName
	return labels
}

func vmArtifactServiceManifest(namespace, name string, labels, selector map[string]any) *unstructured.Unstructured {
	return &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "v1",
			"kind":       "Service",
			"metadata": map[string]any{
				"name":      name,
				"namespace": namespace,
				"labels":    labels,
			},
			"spec": map[string]any{
				"type":     "ClusterIP",
				"selector": selector,
				"ports": []any{
					map[string]any{
						"name":       "http",
						"port":       int64(80),
						"targetPort": int64(80),
						"protocol":   "TCP",
					},
				},
			},
		},
	}
}

func vmArtifactDeploymentManifest(namespace, name, image string, labels, selector map[string]any) *unstructured.Unstructured {
	podSpec := map[string]any{
		"containers": []any{
			map[string]any{
				"name":            "artifact",
				"image":           image,
				"imagePullPolicy": "IfNotPresent",
				"ports": []any{
					map[string]any{
						"name":          "http",
						"containerPort": int64(80),
						"protocol":      "TCP",
					},
				},
			},
		},
	}
	if imagePullSecrets := imagePullSecretsToAny(setImagePullSecrets()); len(imagePullSecrets) > 0 {
		podSpec["imagePullSecrets"] = imagePullSecrets
	}
	return &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "apps/v1",
			"kind":       "Deployment",
			"metadata": map[string]any{
				"name":      name,
				"namespace": namespace,
				"labels":    labels,
			},
			"spec": map[string]any{
				"replicas": int64(1),
				"selector": map[string]any{
					"matchLabels": selector,
				},
				"template": map[string]any{
					"metadata": map[string]any{
						"labels": labels,
					},
					"spec": podSpec,
				},
			},
		},
	}
}

func imagePullSecretsToAny(secrets []corev1.LocalObjectReference) []any {
	result := make([]any, 0, len(secrets))
	for _, secret := range secrets {
		if secret.Name == "" {
			continue
		}
		result = append(result, map[string]any{"name": secret.Name})
	}
	return result
}

func hydrateVMRuntimeExtensionSet(as *v1.AppService, dbmanager db.Manager) error {
	for _, name := range vmRuntimeAttributeNames() {
		attr, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, name)
		if err != nil {
			return err
		}
		if attr == nil || attr.AttributeValue == "" {
			continue
		}
		as.ExtensionSet[name] = attr.AttributeValue
	}
	return nil
}

func vmRuntimeAttributeNames() []string {
	return []string{
		"vm_os_name",
		"vm_gpu_enabled",
		"vm_gpu_resources",
		"vm_gpu_count",
		"vm_usb_enabled",
		"vm_usb_resources",
		"vm_boot_mode",
		"vm_boot_source_format",
		vmSSHUsernameKey,
		vmSSHPublicKeyKey,
		vmLoginPasswordHashKey,
		"vm_disk_layout",
		"vm_fixed_ip_enabled",
		"vm_fixed_ip",
	}
}

func vmBootSourceFormat(extensionSet map[string]string) string {
	return strings.ToLower(strings.TrimSpace(extensionSet[vmBootSourceFormatKey]))
}

func vmBootSourceUsesCDRom(extensionSet map[string]string) bool {
	format := vmBootSourceFormat(extensionSet)
	return format == "" || format == "iso"
}

type vmBootPath string

const (
	vmBootPathISOInstaller      vmBootPath = "iso-installer"
	vmBootPathVMImageRootDisk   vmBootPath = "vmimage-rootdisk"
	vmBootPathImportedRootDisk  vmBootPath = "imported-rootdisk"
	vmBootPathMissingRootImport vmBootPath = "missing-root-import"
)

func resolveVMBootPath(extensionSet map[string]string, templates []kubevirtv1.DataVolumeTemplateSpec) vmBootPath {
	if hasImportedVMRootDataVolume(templates) {
		return vmBootPathImportedRootDisk
	}
	if vmBootSourceUsesCDRom(extensionSet) {
		return vmBootPathISOInstaller
	}
	return vmBootPathMissingRootImport
}

func validateVMBootPath(extensionSet map[string]string, path vmBootPath) error {
	if path != vmBootPathMissingRootImport {
		return nil
	}
	return fmt.Errorf("missing imported root data volume for vm boot source format %q", vmBootSourceFormat(extensionSet))
}

func vmImageDiskDevice(extensionSet map[string]string) kubevirtv1.DiskDevice {
	if vmBootSourceUsesCDRom(extensionSet) {
		return kubevirtv1.DiskDevice{
			CDRom: &kubevirtv1.CDRomTarget{
				Bus: kubevirtv1.DiskBusSATA,
			},
		}
	}
	return kubevirtv1.DiskDevice{
		Disk: &kubevirtv1.DiskTarget{
			Bus: kubevirtv1.DiskBusSATA,
		},
	}
}

func prepareVMImageBootVolumes(path vmBootPath, image string, volumes []kubevirtv1.Volume,
	templates []kubevirtv1.DataVolumeTemplateSpec) ([]kubevirtv1.Volume, []kubevirtv1.DataVolumeTemplateSpec, string) {
	preparedVolumes := append([]kubevirtv1.Volume(nil), volumes...)
	preparedTemplates := append([]kubevirtv1.DataVolumeTemplateSpec(nil), templates...)
	rootBlankDataVolumeName := ""

	switch path {
	case vmBootPathISOInstaller, vmBootPathVMImageRootDisk:
		preparedVolumes = append([]kubevirtv1.Volume{{
			Name: "vmimage",
			VolumeSource: kubevirtv1.VolumeSource{
				ContainerDisk: &kubevirtv1.ContainerDiskSource{
					Image:           image,
					ImagePullSecret: os.Getenv("IMAGE_PULL_SECRET"),
				},
			},
		}}, preparedVolumes...)
	}

	if path == vmBootPathVMImageRootDisk {
		rootBlankDataVolumeName = vmRootBlankDataVolumeName(preparedTemplates)
		if rootBlankDataVolumeName != "" {
			preparedVolumes = filterVMVolumesByName(preparedVolumes, rootBlankDataVolumeName)
			preparedTemplates = filterVMDataVolumeTemplatesByName(preparedTemplates, rootBlankDataVolumeName)
		}
	}

	return preparedVolumes, preparedTemplates, rootBlankDataVolumeName
}

func prepareVMImageBootDisks(path vmBootPath, disks []kubevirtv1.Disk, rootBlankDataVolumeName string) []kubevirtv1.Disk {
	preparedDisks := append([]kubevirtv1.Disk(nil), disks...)
	if path == vmBootPathVMImageRootDisk && rootBlankDataVolumeName != "" {
		return filterVMDisksByName(preparedDisks, rootBlankDataVolumeName)
	}
	return preparedDisks
}

func appendISOInstallerDisk(disks []kubevirtv1.Disk, rootBootOrder *uint) []kubevirtv1.Disk {
	readOnly := true
	updated := append([]kubevirtv1.Disk(nil), disks...)
	for i := range updated {
		if updated[i].BootOrder == nil {
			continue
		}
		order := *updated[i].BootOrder + 1
		updated[i].BootOrder = &order
	}
	bootOrder := uint(1)
	if rootBootOrder != nil && len(disks) == 0 {
		bootOrder = *rootBootOrder
	}
	installerDisk := kubevirtv1.Disk{
		BootOrder: &bootOrder,
		DiskDevice: kubevirtv1.DiskDevice{
			CDRom: &kubevirtv1.CDRomTarget{
				Bus:      kubevirtv1.DiskBusSATA,
				ReadOnly: &readOnly,
			},
		},
		Name: "vmimage",
	}
	return append([]kubevirtv1.Disk{installerDisk}, updated...)
}

func appendVMImageRootDisk(disks []kubevirtv1.Disk, rootBootOrder *uint) []kubevirtv1.Disk {
	bootOrder := uint(1)
	if rootBootOrder != nil {
		bootOrder = *rootBootOrder
	}
	updated := append([]kubevirtv1.Disk(nil), disks...)
	return append(updated, kubevirtv1.Disk{
		BootOrder: &bootOrder,
		DiskDevice: kubevirtv1.DiskDevice{
			Disk: &kubevirtv1.DiskTarget{
				Bus: kubevirtv1.DiskBusSATA,
			},
		},
		Name: "vmimage",
	})
}

func appendVMContainerDiskCDROMs(volumes []kubevirtv1.Volume, disks []kubevirtv1.Disk,
	layout []vmDiskLayoutItem) ([]kubevirtv1.Volume, []kubevirtv1.Disk) {
	updatedVolumes := append([]kubevirtv1.Volume(nil), volumes...)
	updatedDisks := append([]kubevirtv1.Disk(nil), disks...)
	seenVolumes := make(map[string]struct{}, len(updatedVolumes))
	for _, vmVolume := range updatedVolumes {
		seenVolumes[vmVolume.Name] = struct{}{}
	}
	seenDisks := make(map[string]struct{}, len(updatedDisks))
	for _, disk := range updatedDisks {
		seenDisks[disk.Name] = struct{}{}
	}

	for _, item := range layout {
		if item.SourceKind != vmDiskSourceContainerDisk || strings.TrimSpace(item.Image) == "" || strings.TrimSpace(item.DiskKey) == "" {
			continue
		}
		name := item.DiskKey
		if _, exists := seenVolumes[name]; !exists {
			updatedVolumes = append(updatedVolumes, kubevirtv1.Volume{
				Name: name,
				VolumeSource: kubevirtv1.VolumeSource{
					ContainerDisk: &kubevirtv1.ContainerDiskSource{
						Image:           item.Image,
						ImagePullSecret: os.Getenv("IMAGE_PULL_SECRET"),
					},
				},
			})
			seenVolumes[name] = struct{}{}
		}
		if _, exists := seenDisks[name]; !exists {
			updatedDisks = append(updatedDisks, kubevirtv1.Disk{
				DiskDevice: kubevirtv1.DiskDevice{
					CDRom: &kubevirtv1.CDRomTarget{
						Bus: kubevirtv1.DiskBusSATA,
					},
				},
				Name: name,
			})
			seenDisks[name] = struct{}{}
		}
	}
	return updatedVolumes, updatedDisks
}

func summarizeVMDisks(disks []kubevirtv1.Disk) string {
	items := make([]string, 0, len(disks))
	for _, disk := range disks {
		deviceType := "unknown"
		switch {
		case disk.DiskDevice.Disk != nil:
			deviceType = "disk"
		case disk.DiskDevice.CDRom != nil:
			deviceType = "cdrom"
		case disk.DiskDevice.LUN != nil:
			deviceType = "lun"
		}
		bootOrder := ""
		if disk.BootOrder != nil {
			bootOrder = strconv.FormatUint(uint64(*disk.BootOrder), 10)
		}
		items = append(items, fmt.Sprintf("%s:%s:%s", disk.Name, deviceType, bootOrder))
	}
	return strings.Join(items, ",")
}

func summarizeVMVolumes(volumes []kubevirtv1.Volume) string {
	items := make([]string, 0, len(volumes))
	for _, volume := range volumes {
		sourceType := "unknown"
		switch {
		case volume.ContainerDisk != nil:
			sourceType = "containerDisk"
		case volume.DataVolume != nil:
			sourceType = "dataVolume"
		case volume.PersistentVolumeClaim != nil:
			sourceType = "pvc"
		case volume.CloudInitNoCloud != nil:
			sourceType = "cloudInit"
		case volume.Sysprep != nil:
			sourceType = "sysprep"
		}
		items = append(items, fmt.Sprintf("%s:%s", volume.Name, sourceType))
	}
	return strings.Join(items, ",")
}

func summarizeVMDataVolumeTemplates(templates []kubevirtv1.DataVolumeTemplateSpec) string {
	items := make([]string, 0, len(templates))
	for _, template := range templates {
		sourceType := "unknown"
		switch {
		case template.Spec.Source == nil:
			sourceType = "nil"
		case template.Spec.Source.Blank != nil:
			sourceType = "blank"
		case template.Spec.Source.HTTP != nil:
			sourceType = "http"
		case template.Spec.Source.Registry != nil:
			sourceType = "registry"
		case template.Spec.Source.PVC != nil:
			sourceType = "pvc"
		case template.Spec.Source.S3 != nil:
			sourceType = "s3"
		}
		items = append(items, fmt.Sprintf("%s:%s:%s", template.Name, strings.TrimSpace(template.Annotations["volume_name"]), sourceType))
	}
	return strings.Join(items, ",")
}

func hasImportedVMRootDataVolume(templates []kubevirtv1.DataVolumeTemplateSpec) bool {
	for _, template := range templates {
		if strings.TrimSpace(template.Annotations["volume_name"]) != "disk" {
			continue
		}
		if template.Spec.Source != nil && template.Spec.Source.Blank == nil {
			return true
		}
	}
	return false
}

func vmRootBlankDataVolumeName(templates []kubevirtv1.DataVolumeTemplateSpec) string {
	for _, template := range templates {
		if strings.TrimSpace(template.Annotations["volume_name"]) != "disk" {
			continue
		}
		if template.Spec.Source != nil && template.Spec.Source.Blank != nil {
			return template.Name
		}
	}
	return ""
}

func filterVMDataVolumeTemplatesByName(templates []kubevirtv1.DataVolumeTemplateSpec, name string) []kubevirtv1.DataVolumeTemplateSpec {
	if name == "" {
		return templates
	}
	filtered := make([]kubevirtv1.DataVolumeTemplateSpec, 0, len(templates))
	for _, template := range templates {
		if template.Name == name {
			continue
		}
		filtered = append(filtered, template)
	}
	return filtered
}

func filterReferencedVMDataVolumeTemplates(templates []kubevirtv1.DataVolumeTemplateSpec,
	volumes []kubevirtv1.Volume) []kubevirtv1.DataVolumeTemplateSpec {
	if len(templates) == 0 {
		return templates
	}

	referenced := make(map[string]struct{}, len(volumes))
	for _, volume := range volumes {
		if volume.DataVolume == nil {
			continue
		}
		name := strings.TrimSpace(volume.DataVolume.Name)
		if name == "" {
			continue
		}
		referenced[name] = struct{}{}
	}

	filtered := make([]kubevirtv1.DataVolumeTemplateSpec, 0, len(templates))
	for _, template := range templates {
		if _, ok := referenced[template.Name]; !ok {
			continue
		}
		filtered = append(filtered, template)
	}
	return filtered
}

func buildStandardVMCPU(cpuMilli int, guestOSName string) *kubevirtv1.CPU {
	units := cpuMilli / 1000
	if units < 1 {
		units = 1
	}
	if looksLikeLinuxGuestHint(guestOSName) {
		maxSockets := units * 2
		if maxSockets < units+1 {
			maxSockets = units + 1
		}
		return &kubevirtv1.CPU{
			Sockets:    uint32(units),
			Cores:      1,
			Threads:    1,
			MaxSockets: uint32(maxSockets),
		}
	}
	return &kubevirtv1.CPU{
		Sockets: 1,
		Cores:   uint32(units),
		Threads: 1,
	}
}

func buildStandardVMMemory(memoryMB int) *kubevirtv1.Memory {
	guest := buildAlignedVMMemoryQuantity(memoryMB)
	maxGuest := buildAlignedVMMemoryQuantity(maxVMMemoryHotplugHeadroomMi(memoryMB))
	return &kubevirtv1.Memory{
		Guest:    &guest,
		MaxGuest: &maxGuest,
	}
}

func maxVMMemoryHotplugHeadroomMi(memoryMB int) int {
	const (
		hotplugRatio       = 4
		minHotplugMaxGuest = 64 * 1024
	)
	maxGuestMB := memoryMB * hotplugRatio
	if maxGuestMB < minHotplugMaxGuest {
		return minHotplugMaxGuest
	}
	return maxGuestMB
}

func buildAlignedVMMemoryQuantity(memoryMB int) resource.Quantity {
	aligned := alignVMMemoryMi(memoryMB)
	return resource.MustParse(fmt.Sprintf("%dMi", aligned))
}

func alignVMMemoryMi(memoryMB int) int {
	if memoryMB <= 0 {
		return 0
	}
	const alignmentMi = 2
	remainder := memoryMB % alignmentMi
	if remainder == 0 {
		return memoryMB
	}
	return memoryMB + (alignmentMi - remainder)
}

func filterVMVolumesByName(volumes []kubevirtv1.Volume, name string) []kubevirtv1.Volume {
	if name == "" {
		return volumes
	}
	filtered := make([]kubevirtv1.Volume, 0, len(volumes))
	for _, volume := range volumes {
		if volume.Name == name {
			continue
		}
		filtered = append(filtered, volume)
	}
	return filtered
}

func filterVMDisksByName(disks []kubevirtv1.Disk, name string) []kubevirtv1.Disk {
	if name == "" {
		return disks
	}
	filtered := make([]kubevirtv1.Disk, 0, len(disks))
	for _, disk := range disks {
		if disk.Name == name {
			continue
		}
		filtered = append(filtered, disk)
	}
	return filtered
}

func applyVMBootMode(domain *kubevirtv1.DomainSpec, extensionSet map[string]string) {
	if domain == nil {
		return
	}
	mode := strings.ToLower(strings.TrimSpace(extensionSet["vm_boot_mode"]))
	if mode == "" {
		return
	}
	if domain.Firmware == nil {
		domain.Firmware = &kubevirtv1.Firmware{}
	}
	if domain.Firmware.Bootloader == nil {
		domain.Firmware.Bootloader = &kubevirtv1.Bootloader{}
	}
	switch mode {
	case "uefi", "efi":
		domain.Firmware.Bootloader.BIOS = nil
		domain.Firmware.Bootloader.EFI = &kubevirtv1.EFI{
			SecureBoot: util.Bool(false),
		}
	case "bios", "legacy":
		domain.Firmware.Bootloader.EFI = nil
		domain.Firmware.Bootloader.BIOS = &kubevirtv1.BIOS{}
	}
}

func applyVMBootModeForPath(domain *kubevirtv1.DomainSpec, extensionSet map[string]string, path vmBootPath) {
	if path == vmBootPathISOInstaller && strings.TrimSpace(extensionSet["vm_boot_mode"]) == "" {
		return
	}
	applyVMBootMode(domain, extensionSet)
}

func normalizeVMArch(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "arm64", "aarch64":
		return "arm64"
	case "amd64", "x86_64":
		return "amd64"
	default:
		return ""
	}
}

func resolveVMTargetArch(extensionSet map[string]string, nodeSelector map[string]string, affinity *corev1.Affinity) string {
	for _, key := range []string{"vm_arch", "arch"} {
		if arch := normalizeVMArch(extensionSet[key]); arch != "" {
			return arch
		}
	}
	for _, key := range []string{"kubernetes.io/arch", "beta.kubernetes.io/arch"} {
		if arch := normalizeVMArch(nodeSelector[key]); arch != "" {
			return arch
		}
	}
	if affinity != nil && affinity.NodeAffinity != nil && affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution != nil {
		for _, term := range affinity.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution.NodeSelectorTerms {
			for _, expr := range term.MatchExpressions {
				if (expr.Key != "kubernetes.io/arch" && expr.Key != "beta.kubernetes.io/arch") ||
					expr.Operator != corev1.NodeSelectorOpIn || len(expr.Values) == 0 {
					continue
				}
				matched := ""
				consistent := true
				for _, val := range expr.Values {
					arch := normalizeVMArch(val)
					if arch == "" {
						consistent = false
						break
					}
					if matched == "" {
						matched = arch
					} else if matched != arch {
						consistent = false
						break
					}
				}
				if consistent && matched != "" {
					return matched
				}
			}
		}
	}
	return ""
}

// applyARM64VMDomainDefaults adapts KubeVirt VM specs for ARM64 nodes:
// ARM64 QEMU/KubeVirt requires machine type "virt" (not x86 "q35"), UEFI boot
// (BIOS is unsupported), virtio/scsi buses (SATA is unsupported on arm64), and
// no x86-only memory/CPU hotplug headroom (memory.maxGuest is rejected by KubeVirt
// admission webhook on arm64).
func applyARM64VMDomainDefaults(domain *kubevirtv1.DomainSpec, vmiSpec *kubevirtv1.VirtualMachineInstanceSpec, targetArch string) {
	if targetArch != "arm64" || domain == nil {
		return
	}
	if vmiSpec != nil {
		vmiSpec.Architecture = "arm64"
	}
	if domain.CPU != nil {
		domain.CPU.MaxSockets = 0
	}
	if domain.Memory != nil {
		domain.Memory.MaxGuest = nil
	}
	if domain.Machine == nil || domain.Machine.Type == "" || strings.HasPrefix(strings.ToLower(domain.Machine.Type), "q35") || strings.HasPrefix(strings.ToLower(domain.Machine.Type), "pc-") {
		domain.Machine = &kubevirtv1.Machine{Type: "virt"}
	}
	if domain.Firmware == nil {
		domain.Firmware = &kubevirtv1.Firmware{}
	}
	if domain.Firmware.Bootloader == nil {
		domain.Firmware.Bootloader = &kubevirtv1.Bootloader{}
	}
	domain.Firmware.Bootloader.BIOS = nil
	if domain.Firmware.Bootloader.EFI == nil {
		domain.Firmware.Bootloader.EFI = &kubevirtv1.EFI{
			SecureBoot: util.Bool(false),
		}
	}
	for i := range domain.Devices.Disks {
		disk := &domain.Devices.Disks[i]
		if disk.DiskDevice.CDRom != nil {
			if disk.DiskDevice.CDRom.Bus == "" || disk.DiskDevice.CDRom.Bus == kubevirtv1.DiskBusSATA || disk.DiskDevice.CDRom.Bus == kubevirtv1.DiskBusVirtio {
				disk.DiskDevice.CDRom.Bus = kubevirtv1.DiskBusSCSI
			}
		}
		if disk.DiskDevice.Disk != nil {
			if disk.DiskDevice.Disk.Bus == "" || disk.DiskDevice.Disk.Bus == kubevirtv1.DiskBusSATA {
				disk.DiskDevice.Disk.Bus = kubevirtv1.DiskBusVirtio
			}
		}
		if disk.DiskDevice.LUN != nil {
			if disk.DiskDevice.LUN.Bus == "" || disk.DiskDevice.LUN.Bus == kubevirtv1.DiskBusSATA {
				disk.DiskDevice.LUN.Bus = kubevirtv1.DiskBusSCSI
			}
		}
	}
}

func createToleration(nodeSelector map[string]string, as *v1.AppService, dbmanager db.Manager) ([]corev1.Toleration, error) {
	var tolerations []corev1.Toleration
	if value, exist := nodeSelector["type"]; exist && value == "virtual-kubelet" {
		tolerations = append(tolerations, corev1.Toleration{
			Key:      "virtual-kubelet.io/provider",
			Operator: corev1.TolerationOpExists,
		})
	}
	tolerationAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameTolerations)
	if err != nil {
		return nil, err
	}
	var tolers []corev1.Toleration
	if tolerationAttribute != nil {
		tolerationAttributeJSON, err := yaml.YAMLToJSON([]byte(tolerationAttribute.AttributeValue))
		if err != nil {
			logrus.Debug("toleration attribute yaml to json error", err)
			return nil, err
		}
		err = json.Unmarshal(tolerationAttributeJSON, &tolers)
		if err != nil {
			logrus.Debug("toleration json unmarshal error", err)
			return nil, err
		}
	}
	tolerations = append(tolerations, tolers...)

	return tolerations, nil
}

func createHostAliases(as *v1.AppService) []corev1.HostAlias {
	cache := make(map[string]*corev1.HostAlias)
	for k, v := range as.ExtensionSet {
		if strings.HasPrefix(k, "host_") {
			if net.ParseIP(v) != nil {
				if cache[v] != nil {
					cache[v].Hostnames = append(cache[v].Hostnames, k[5:])
				} else {
					cache[v] = &corev1.HostAlias{IP: v, Hostnames: []string{k[5:]}}
				}
			}
		}
	}
	var re []corev1.HostAlias
	for k := range cache {
		re = append(re, *cache[k])
	}
	return re
}

func createServiceAccountName(as *v1.AppService, dbmanager db.Manager) (string, error) {
	var serviceAN string
	sa, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameServiceAccountName)
	if err != nil {
		return "", err
	}
	if sa != nil {
		serviceAN = sa.AttributeValue
	}
	return serviceAN, nil
}

func createVolumeMounts(dv *volume.Define, as *v1.AppService, dbmanager db.Manager) ([]corev1.VolumeMount, error) {
	volumeMounts := dv.GetVolumeMounts()
	volumeMountsAttribute, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameVolumeMounts)
	if err != nil {
		return nil, err
	}

	var vms []corev1.VolumeMount
	if volumeMountsAttribute != nil {
		VolumeMountsAttributeJSON, err := yaml.YAMLToJSON([]byte(volumeMountsAttribute.AttributeValue))
		if err != nil {
			return nil, err
		}
		err = json.Unmarshal(VolumeMountsAttributeJSON, &vms)
		if err != nil {
			return nil, err
		}
	}
	volumeMounts = append(volumeMounts, vms...)
	return volumeMounts, nil
}

func createShareProcessNamespace(as *v1.AppService, dbmanager db.Manager) bool {
	sharePN, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameShareProcessNamespace)
	if err != nil {
		logrus.Debug("get by ShareProcessNamespace attribute error", err)
		return false
	}
	if sharePN != nil {
		value, err := strconv.ParseBool(sharePN.AttributeValue)
		if err != nil {
			logrus.Debug("sharePN ParseBool error", err)
			return false
		}
		return value
	}
	return false
}

func createHostNetwork(as *v1.AppService, dbmanager db.Manager) bool {
	if as == nil {
		return false
	}
	hostNetwork, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameHostNetwork)
	if err != nil {
		logrus.Debug("get by HostNetwork attribute error", err)
		return false
	}
	if hostNetwork != nil {
		value, err := strconv.ParseBool(hostNetwork.AttributeValue)
		if err != nil {
			logrus.Debug("HostNetwork ParseBool error", err)
			return false
		}
		return value
	}
	if _, ok := as.ExtensionSet["hostnetwork"]; ok {
		return true
	}
	return false
}

func createDNSPolicy(as *v1.AppService, dbmanager db.Manager) (string, error) {
	dns, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameDNSPolicy)
	if err != nil {
		return "", err
	}
	var dnsPolicy string
	if dns != nil {
		dnsPolicy = dns.AttributeValue
	}
	return dnsPolicy, nil
}

func createDNSConfig(as *v1.AppService, dbmanager db.Manager) (*corev1.PodDNSConfig, error) {
	var dnsCfg corev1.PodDNSConfig
	dnsConfig, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameDNSConfig)
	if err != nil {
		return nil, err
	}
	if dnsConfig != nil {
		dnsConfigAttributeJSON, err := yaml.YAMLToJSON([]byte(dnsConfig.AttributeValue))
		if err != nil {
			return nil, err
		}
		err = json.Unmarshal(dnsConfigAttributeJSON, &dnsCfg)
		if err != nil {
			return nil, err
		}
	}
	return &dnsCfg, nil
}

func createCustomResources(as *v1.AppService, dbmanager db.Manager) (*corev1.ResourceRequirements, error) {
	var customResources corev1.ResourceRequirements
	resources, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameResources)
	if err != nil {
		return nil, err
	}
	if resources == nil {
		return nil, nil
	}
	resourcesAttributeJSON, err := yaml.YAMLToJSON([]byte(resources.AttributeValue))
	if err != nil {
		return nil, err
	}
	err = json.Unmarshal(resourcesAttributeJSON, &customResources)
	if err != nil {
		return nil, err
	}
	return &customResources, nil
}

func createHostIPC(as *v1.AppService, dbmanager db.Manager) bool {
	HostIPC, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameHostIPC)
	if err != nil {
		logrus.Debug("get by HostIPC attribute error", err)
		return false
	}
	if HostIPC != nil {
		value, err := strconv.ParseBool(HostIPC.AttributeValue)
		if err != nil {
			logrus.Debug("HostIPC ParseBool error", err)
			return false
		}
		return value
	}
	return false
}

func createLifecycle(as *v1.AppService, dbmanager db.Manager) (*corev1.Lifecycle, error) {
	var lifecycle corev1.Lifecycle
	life, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameLifecycle)
	if err != nil {
		logrus.Debug("get by lifecycle attribute error", err)
		return nil, err
	}
	if life != nil {
		lifecycleAttributeJSON, err := yaml.YAMLToJSON([]byte(life.AttributeValue))
		if err != nil {
			logrus.Debug("lifecycle yaml to json error", err)
			return nil, err
		}
		err = json.Unmarshal(lifecycleAttributeJSON, &lifecycle)
		if err != nil {
			logrus.Debug("lifecycle json unmarshal error", err)
			return nil, err
		}
	}
	return &lifecycle, nil
}

func createSecurityContext(as *v1.AppService, dbmanager db.Manager) (*corev1.SecurityContext, error) {
	var securityContext corev1.SecurityContext
	sc, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNameSecurityContext)
	if err != nil {
		logrus.Debug("get by securityContext attribute error", err)
		return nil, err
	}
	if sc != nil {
		securityContextJSON, err := yaml.YAMLToJSON([]byte(sc.AttributeValue))
		if err != nil {
			logrus.Debug("securityContext yaml to json error", err)
			return nil, err
		}
		err = json.Unmarshal(securityContextJSON, &securityContext)
		if err != nil {
			logrus.Debug("securityContext json unmarshal error", err)
			return nil, err
		}
	}
	return &securityContext, nil
}

func createPodSecurityContext(as *v1.AppService, dbmanager db.Manager) (*corev1.PodSecurityContext, error) {
	psc, err := dbmanager.ComponentK8sAttributeDao().GetByComponentIDAndName(as.ServiceID, model.K8sAttributeNamePodSecurityContext)
	if err != nil {
		logrus.Debug("get by podSecurityContext attribute error", err)
		return nil, err
	}
	if psc == nil || strings.TrimSpace(psc.AttributeValue) == "" {
		return nil, nil
	}
	var podSecurityContext corev1.PodSecurityContext
	podSecurityContextJSON, err := yaml.YAMLToJSON([]byte(psc.AttributeValue))
	if err != nil {
		logrus.Debug("podSecurityContext yaml to json error", err)
		return nil, err
	}
	if err := json.Unmarshal(podSecurityContextJSON, &podSecurityContext); err != nil {
		logrus.Debug("podSecurityContext json unmarshal error", err)
		return nil, err
	}
	return &podSecurityContext, nil
}

func handleResource(resources corev1.ResourceRequirements, customResources *corev1.ResourceRequirements, OverScoreRate string) (res corev1.ResourceRequirements) {
	var haveMemory bool

	// 解析超分比例
	overScore := map[string]float64{"CPU": 1.0, "MEMORY": 1.0} // 默认值
	if err := json.Unmarshal([]byte(OverScoreRate), &overScore); err != nil {
		logrus.Errorf("Error parsing OverScoreRate: %v, using defaults\n", err)
	}

	if customResources != nil {
		for resourceName, quantity := range customResources.Limits {
			if resourceName == "memory" && quantity.String() != "" {
				haveMemory = true
			}
		}
		for resourceName, quantity := range customResources.Requests {
			if resourceName == "memory" && quantity.String() != "" {
				haveMemory = true
			}
		}
		if haveMemory {
			resources = *customResources
		} else {
			for resourceName, quantity := range resources.Limits {
				if resourceName == "memory" {
					if customResources.Limits != nil {
						customResources.Limits["memory"] = quantity
					} else {
						limits := make(map[corev1.ResourceName]resource.Quantity)
						limits["memory"] = quantity
						customResources.Limits = limits
					}
				}
			}
			for resourceName, quantity := range resources.Requests {
				if resourceName == "memory" {
					if customResources.Requests != nil {
						customResources.Requests["memory"] = quantity
					} else {
						requests := make(map[corev1.ResourceName]resource.Quantity)
						requests["memory"] = quantity
						customResources.Requests = requests
					}
				}
			}
			resources = *customResources
		}
	}
	// 根据超分比例调整 Requests 和 Limits
	if cpuRequest, ok := resources.Requests[corev1.ResourceCPU]; ok {
		adjustedCPURequest := adjustResource(cpuRequest, overScore["CPU"], true)
		resources.Requests[corev1.ResourceCPU] = adjustedCPURequest
	}
	if memoryRequest, ok := resources.Requests[corev1.ResourceMemory]; ok {
		adjustedMemoryRequest := adjustResource(memoryRequest, overScore["MEMORY"], false)
		resources.Requests[corev1.ResourceMemory] = adjustedMemoryRequest
	}
	return resources
}

// 辅助函数：根据超分比例调整资源值
func adjustResource(original resource.Quantity, rate float64, cpu bool) resource.Quantity {
	if cpu {
		originalValue := original.MilliValue()
		adjustedValue := int64(float64(originalValue) * rate)
		return *resource.NewMilliQuantity(adjustedValue, resource.DecimalSI)

	}
	originalValue := original.Value()
	adjustedValue := int64(float64(originalValue) * rate)
	return *resource.NewQuantity(adjustedValue, original.Format)
}

// appendConfigGroupEnvs renders shared configuration templates into the component's
// own environment. Never write component-specific values into a shared Secret.
func appendConfigGroupEnvs(envs []corev1.EnvVar, secrets []*corev1.Secret, config map[string]string) []corev1.EnvVar {
	existing := make(map[string]bool, len(envs))
	for _, env := range envs {
		existing[env.Name] = true
	}
	var keys []string
	for _, secret := range secrets {
		for key := range secret.Data {
			if !existing[key] {
				keys = append(keys, key)
				existing[key] = true
			}
		}
	}
	sort.Strings(keys)
	for _, key := range keys {
		envs = append(envs, corev1.EnvVar{Name: key, Value: util.ParseVariable(config[key], config)})
	}
	return envs
}
