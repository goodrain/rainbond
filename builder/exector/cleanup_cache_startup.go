package exector

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"time"

	"github.com/goodrain/rainbond/db/model"
	guard "github.com/goodrain/rainbond/pkg/cleanup"
	"github.com/goodrain/rainbond/pkg/cleanup/kubeidentity"
	"github.com/jinzhu/gorm"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

// Called before task discovery. A restarted process cannot inherit a previous
// instance's readiness, even if its cache mount did not change.
func registerCacheBuilderStartup(ctx context.Context, database *gorm.DB, client kubernetes.Interface, namespace, podName string) error {
	return registerCacheBuilderStores(ctx, database, client, namespace, podName, true)
}

// Plugin installation may provision its first cache after this process started.
// Enroll newly discovered stores without withdrawing an unchanged membership's
// readiness. Aggregate certification and active-build checks remain separate.
func maintainCacheBuilderRegistration(ctx context.Context, database *gorm.DB, client kubernetes.Interface, namespace, podName string, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			bounded, cancel := context.WithTimeout(ctx, 10*time.Second)
			err := registerCacheBuilderStores(bounded, database, client, namespace, podName, false)
			cancel()
			if err != nil && ctx.Err() == nil {
				logrus.WithError(err).Warn("Unable to refresh cache builder registration")
			}
		}
	}
}

func registerCacheBuilderStores(ctx context.Context, database *gorm.DB, client kubernetes.Interface, namespace, podName string, startup bool) error {
	if database == nil {
		return guard.ErrCoordinationUnavailable
	}
	stores, err := guard.DiscoverStores(database)
	if err != nil {
		return err
	}
	bindings := []guard.StorageRegistration{}
	for _, store := range stores {
		binding, err := guard.StorageBinding(database, store.StorageID, store.Generation)
		if err != nil {
			return err
		}
		domain := sha256.Sum256([]byte("managed-build-cache\x00" + binding.VolumeUID))
		if binding.RootPath != "/cache/build" || binding.StorageID != hex.EncodeToString(domain[:]) {
			continue
		}
		if startup {
			if err := guard.WithdrawManagedCacheReadiness(database, binding); err != nil {
				return err
			}
		}
		bindings = append(bindings, binding)
	}
	if len(bindings) == 0 {
		return nil
	}
	unverified := func() error {
		ids := make([]string, 0, len(bindings))
		for _, binding := range bindings {
			ids = append(ids, binding.StorageID)
		}
		var active int64
		if err := database.Model(&model.CleanupOperation{}).Where("storage_id IN (?) AND state <> ? AND kind <> ?", ids, "finished", "producer").Count(&active).Error; err != nil {
			return err
		}
		if active > 0 {
			return guard.ErrCoordinationBusy
		}
		logrus.Warn("Cache cleanup remains unverified; startup has withdrawn deletion readiness")
		return nil
	}
	if client == nil {
		return unverified()
	}
	// Runtime status can lag process startup. Wait before task discovery,
	// without granting readiness or changing the observed Pod identity.
	observationCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	pod, err := client.CoreV1().Pods(namespace).Get(observationCtx, podName, metav1.GetOptions{})
	if err != nil || pod.UID == "" || len(pod.Spec.Containers) != 1 {
		return unverified()
	}
	originalUID := pod.UID
	runtimeObserved := func() bool {
		if pod.Status.Phase != corev1.PodRunning {
			return false
		}
		for _, status := range pod.Status.ContainerStatuses {
			if status.Name == pod.Spec.Containers[0].Name && status.ContainerID != "" && status.ImageID != "" && status.State.Running != nil {
				return true
			}
		}
		return false
	}
	for !runtimeObserved() {
		if pod.DeletionTimestamp != nil || pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded {
			return unverified()
		}
		timer := time.NewTimer(200 * time.Millisecond)
		select {
		case <-observationCtx.Done():
			timer.Stop()
			return unverified()
		case <-timer.C:
		}
		pod, err = client.CoreV1().Pods(namespace).Get(observationCtx, podName, metav1.GetOptions{})
		if err != nil || pod.UID != originalUID || len(pod.Spec.Containers) != 1 {
			return unverified()
		}
	}
	observed, err := kubeidentity.InspectManagedBuildCache(ctx, client, namespace, podName, string(pod.UID))
	if err != nil {
		return unverified()
	}
	for _, binding := range bindings {
		if binding.VolumeUID != observed.Mount.VolumeUID {
			continue
		}
		participant, err := kubeidentity.InspectCacheBuilder(ctx, client, namespace, podName, string(pod.UID), binding)
		if err != nil {
			return err
		}
		if err := guard.RegisterParticipant(database, participant); err != nil {
			return err
		}
	}
	return nil
}
