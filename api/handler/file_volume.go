package handler

import (
	"context"
	"path"
	"strings"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/pkg/filemanager"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// ResolveFileVolume binds browser paths to configured volumes and actual mounts.
func (s *ServiceAction) ResolveFileVolume(ctx context.Context, serviceID, tenantID, podName, namespace, containerName, volumeName, targetPath string) (*filemanager.Scope, error) {
	if err := s.ValidateFileTarget(serviceID, tenantID, podName, namespace, containerName); err != nil {
		return nil, err
	}
	volumes, err := s.getDBManager().TenantServiceVolumeDao().GetTenantServiceVolumesByServiceID(serviceID)
	if err != nil {
		return nil, err
	}
	relations, err := s.getDBManager().TenantServiceMountRelationDao().GetTenantServiceMountRelationsByService(serviceID)
	if err != nil {
		return nil, err
	}
	for _, relation := range relations {
		volumes = append(volumes, &dbmodel.TenantServiceVolume{VolumeName: relation.VolumeName, VolumePath: relation.VolumePath, VolumeType: relation.VolumeType})
	}
	pod, err := s.kubeClient.CoreV1().Pods(namespace).Get(ctx, podName, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	return resolveMountedFileScope(volumes, pod, containerName, volumeName, targetPath)
}

func resolveMountedFileScope(volumes []*dbmodel.TenantServiceVolume, pod *corev1.Pod, containerName, volumeName, targetPath string) (*filemanager.Scope, error) {
	if !path.IsAbs(targetPath) || strings.ContainsRune(targetPath, 0) {
		return nil, filemanager.ErrForbidden
	}
	for _, part := range strings.Split(targetPath, "/") {
		if part == ".." {
			return nil, filemanager.ErrForbidden
		}
	}
	targetPath = path.Clean(targetPath)
	var selected *dbmodel.TenantServiceVolume
	for _, volume := range volumes {
		if volume == nil || volume.VolumePath == "/" || !path.IsAbs(volume.VolumePath) || volume.VolumeType == "config-file" || volume.VolumeType == "tmpfs" {
			continue
		}
		root := path.Clean(volume.VolumePath)
		if volumeName != "" && volumeName != volume.VolumeName {
			continue
		}
		if targetPath != root && !strings.HasPrefix(targetPath, root+"/") {
			continue
		}
		if selected == nil || len(root) > len(selected.VolumePath) {
			selected = volume
		}
	}
	if selected == nil || pod == nil {
		return nil, filemanager.ErrForbidden
	}
	root := path.Clean(selected.VolumePath)
	for _, container := range pod.Spec.Containers {
		if container.Name != containerName {
			continue
		}
		var mounted bool
		scope := &filemanager.Scope{Root: root, Directory: strings.TrimPrefix(strings.TrimPrefix(targetPath, root), "/"), ReadOnly: selected.IsReadOnly}
		for _, mount := range container.VolumeMounts {
			if path.Clean(mount.MountPath) == root {
				mounted = true
				scope.ReadOnly = scope.ReadOnly || mount.ReadOnly
				for _, source := range pod.Spec.Volumes {
					if source.Name != mount.Name {
						continue
					}
					scope.ReadOnly = scope.ReadOnly || source.Secret != nil || source.ConfigMap != nil || source.Projected != nil ||
						(source.PersistentVolumeClaim != nil && source.PersistentVolumeClaim.ReadOnly) ||
						(source.NFS != nil && source.NFS.ReadOnly) ||
						(source.CSI != nil && source.CSI.ReadOnly != nil && *source.CSI.ReadOnly)
				}
			}
			if strings.HasPrefix(path.Clean(mount.MountPath), root+"/") {
				scope.NestedMounts = append(scope.NestedMounts, strings.TrimPrefix(path.Clean(mount.MountPath), root+"/"))
			}
		}
		if mounted {
			return scope, nil
		}
	}
	return nil, filemanager.ErrForbidden
}
