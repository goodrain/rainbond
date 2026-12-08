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

package job

import (
	"context"
	"fmt"
	"io"
	"sync"
	"time"

	"github.com/eapache/channels"
	"github.com/goodrain/rainbond/builder/parser/code"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	k8sErrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/client-go/informers"
	v1 "k8s.io/client-go/informers/core/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/cache"
)

// Controller build job controller
type Controller interface {
	ExecJob(ctx context.Context, job *corev1.Pod, logger io.Writer, result *channels.RingChannel) error
	GetJob(string) (*corev1.Pod, error)
	GetServiceJobs(serviceID string) ([]*corev1.Pod, error)
	DeleteJob(job string)
	GetLanguageBuildSetting(ctx context.Context, lang code.Lang, name string) string
	GetDefaultLanguageBuildSetting(ctx context.Context, lang code.Lang) string
}
type controller struct {
	KubeClient         kubernetes.Interface
	ctx                context.Context
	jobInformer        v1.PodInformer
	namespace          string
	subJobStatus       sync.Map
	jobContainerStatus sync.Map
	jobLogs            sync.Map
}

var jobController *controller

// InitJobController init job controller
func InitJobController(rbdNamespace string, stop chan struct{}, kubeClient kubernetes.Interface) error {
	jobController = &controller{
		KubeClient: kubeClient,
		namespace:  rbdNamespace,
	}
	logrus.Infof("watch namespace[%s] job ", rbdNamespace)
	eventHandler := cache.ResourceEventHandlerFuncs{
		AddFunc: func(obj interface{}) {
			job, _ := obj.(*corev1.Pod)
			logrus.Infof("[Watch] Build job pod %s created", job.Name)
			jobController.publishPodState(job)
		},
		DeleteFunc: func(obj interface{}) {
			job, ok := obj.(*corev1.Pod)
			if !ok {
				if tombstone, valid := obj.(cache.DeletedFinalStateUnknown); valid {
					job, _ = tombstone.Obj.(*corev1.Pod)
				}
			}
			if job == nil {
				return
			}
			jobController.publishJobDeletion(job.Name)
			logrus.Infof("[Watch] Build job pod %s deleted", job.Name)
		},
		UpdateFunc: func(old, cur interface{}) {
			jobController.publishPodState(cur.(*corev1.Pod))
		},
	}
	infFactory := informers.NewSharedInformerFactoryWithOptions(
		kubeClient,
		time.Second*10,
		informers.WithNamespace(jobController.namespace),
		informers.WithTweakListOptions(func(options *metav1.ListOptions) {
			options.LabelSelector = "job=codebuild"
		}))
	jobController.jobInformer = infFactory.Core().V1().Pods()
	jobController.jobInformer.Informer().AddEventHandlerWithResyncPeriod(eventHandler, time.Second*10)
	return jobController.Start(stop)
}

// GetJobController get job controller
func GetJobController() Controller {
	return jobController
}

func (c *controller) GetJob(name string) (*corev1.Pod, error) {
	return c.jobInformer.Lister().Pods(c.namespace).Get(name)
}

func (c *controller) GetServiceJobs(serviceID string) ([]*corev1.Pod, error) {
	s, err := labels.Parse("service=" + serviceID)
	if err != nil {
		return nil, err
	}
	jobs, err := c.jobInformer.Lister().Pods(c.namespace).List(s)
	if err != nil {
		return nil, err
	}
	return jobs, nil
}

func (c *controller) ExecJob(ctx context.Context, job *corev1.Pod, logger io.Writer, result *channels.RingChannel) error {
	existing, _ := c.GetJob(job.Name)
	if existing == nil {
		if err := applyBuildPodResources(job); err != nil {
			return fmt.Errorf("configure build pod resources: %w", err)
		}
	}
	output := newBuildLogWriter(logger, time.Now())
	jobContainerCh := make(chan struct{}, 1)
	c.jobLogs.Store(job.Name, output)
	c.jobContainerStatus.Store(job.Name, jobContainerCh)
	if result != nil {
		c.subJobStatus.Store(job.Name, result)
	}
	if existing == nil {
		created, err := c.KubeClient.CoreV1().Pods(c.namespace).Create(ctx, job, metav1.CreateOptions{})
		if err != nil {
			c.jobLogs.Delete(job.Name)
			c.jobContainerStatus.Delete(job.Name)
			c.subJobStatus.Delete(job.Name)
			return err
		}
		existing = created
		output.message("build container created; waiting for scheduling and image preparation")
	}
	go c.getLogger(ctx, job.Name, output, result, jobContainerCh)
	if ctx.Err() == nil {
		c.publishPodState(existing)
		go c.monitorJob(ctx, job.Name, output)
	}
	return nil
}

// publishPodState is shared by informer add/update events and the bounded poll
// fallback, so fast-starting and already-running containers cannot miss logging.
func (c *controller) publishPodState(pod *corev1.Pod) {
	value, ok := c.jobLogs.Load(pod.Name)
	if !ok {
		return
	}
	output := value.(*buildLogWriter)
	output.observePod(pod, time.Now())
	ready := pod.Status.Phase == corev1.PodRunning || pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed
	status := ""
	if pod.Status.Phase == corev1.PodSucceeded {
		status = "complete"
	}
	if pod.Status.Phase == corev1.PodFailed {
		status = "failed"
	}
	// Only the requested build container determines the build outcome; injected
	// sidecars must not turn a successful build into an indefinite wait.
	if len(pod.Spec.Containers) > 0 {
		for _, container := range pod.Status.ContainerStatuses {
			if container.Name != pod.Spec.Containers[0].Name {
				continue
			}
			if container.State.Running != nil {
				ready = true
			}
			if waiting := container.State.Waiting; waiting != nil && waiting.Reason == "CrashLoopBackOff" {
				ready, status = true, "failed"
			}
			if terminated := container.State.Terminated; terminated != nil {
				ready, status = true, "complete"
				if terminated.ExitCode != 0 {
					status = "failed"
				}
			}
		}
	}
	if ready {
		if ch, ok := c.jobContainerStatus.Load(pod.Name); ok {
			select {
			case ch.(chan struct{}) <- struct{}{}:
			default:
			}
		}
	}
	if status != "" {
		output.terminalSent.Do(func() {
			if ch, ok := c.subJobStatus.Load(pod.Name); ok {
				ch.(*channels.RingChannel).In() <- status
			}
		})
	}
}

func (c *controller) publishJobDeletion(name string) {
	if value, ok := c.jobLogs.Load(name); ok {
		output := value.(*buildLogWriter)
		output.message("build container was deleted; build execution canceled")
		output.terminalSent.Do(func() {
			if ch, ok := c.subJobStatus.Load(name); ok {
				ch.(*channels.RingChannel).In() <- "cancel"
			}
		})
	}
	// Wake log collection even if the container was deleted before it started.
	if value, ok := c.jobContainerStatus.Load(name); ok {
		select {
		case value.(chan struct{}) <- struct{}{}:
		default:
		}
	}
}

func (c *controller) monitorJob(ctx context.Context, name string, output *buildLogWriter) {
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	lastError := ""
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			readCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
			pod, err := c.KubeClient.CoreV1().Pods(c.namespace).Get(readCtx, name, metav1.GetOptions{})
			if err == nil {
				c.publishPodState(pod)
				// Expand events only while waiting or after an abnormal exit.
				if pod.Status.Phase != corev1.PodRunning && pod.Status.Phase != corev1.PodSucceeded {
					c.reportJobEvents(readCtx, pod, output)
				}
			} else if ctx.Err() == nil && err.Error() != lastError {
				lastError = err.Error()
				output.message(fmt.Sprintf("unable to refresh build container state: %v", err))
			}
			cancel()
			output.reportSilence(now)
			if err == nil && (pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded) {
				return
			}
		}
	}
}

func (c *controller) reportJobEvents(ctx context.Context, pod *corev1.Pod, output *buildLogWriter) {
	selector := fmt.Sprintf("involvedObject.name=%s,involvedObject.kind=Pod", pod.Name)
	if pod.UID != "" {
		selector += ",involvedObject.uid=" + string(pod.UID)
	}
	events, err := c.KubeClient.CoreV1().Events(c.namespace).List(ctx, metav1.ListOptions{FieldSelector: selector})
	if err != nil {
		output.message(fmt.Sprintf("unable to read build container events: %v", err))
		return
	}
	items := events.Items
	if len(items) > 10 {
		items = items[len(items)-10:]
	}
	output.observeEvents(items)
}

func (c *controller) Start(stop chan struct{}) error {
	go c.jobInformer.Informer().Run(stop)
	for !c.jobInformer.Informer().HasSynced() {
		time.Sleep(time.Millisecond * 500)
	}
	return nil
}

func (c *controller) getLogger(ctx context.Context, job string, writer io.Writer, result *channels.RingChannel, jobContainerCh chan struct{}) {
	defer func() {
		if result != nil {
			result.In() <- "logcomplete"
		}
	}()
	select {
	case <-ctx.Done():
		return
	case <-jobContainerCh:
	}
	notice := func(message string) {
		if output, ok := writer.(*buildLogWriter); ok {
			output.message(message)
		}
	}
	err := followBuildLogs(ctx, func(ctx context.Context, options *corev1.PodLogOptions) (io.ReadCloser, error) {
		return c.KubeClient.CoreV1().Pods(c.namespace).GetLogs(job, options).Stream(ctx)
	}, func(ctx context.Context) bool {
		readCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
		pod, err := c.KubeClient.CoreV1().Pods(c.namespace).Get(readCtx, job, metav1.GetOptions{})
		if err != nil {
			return k8sErrors.IsNotFound(err)
		}
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			return true
		}
		if len(pod.Spec.Containers) > 0 {
			for _, container := range pod.Status.ContainerStatuses {
				if container.Name == pod.Spec.Containers[0].Name && container.State.Terminated != nil {
					return true
				}
			}
		}
		return false
	}, writer, notice, waitForLogRetry)
	if err != nil && ctx.Err() == nil {
		notice(fmt.Sprintf("%v. Build result will still follow the actual container outcome", err))
		logrus.Warnf("job[%s] log collection failed: %s", job, sanitizeBuildDiagnostic(err.Error()))
	}
}

func (c *controller) DeleteJob(job string) {
	if value, ok := c.jobLogs.LoadAndDelete(job); ok {
		output := value.(*buildLogWriter)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		pod, err := c.KubeClient.CoreV1().Pods(c.namespace).Get(ctx, job, metav1.GetOptions{})
		if err == nil {
			output.observePod(pod, time.Now())
			if pod.Status.Phase != corev1.PodSucceeded {
				c.reportJobEvents(ctx, pod, output)
			}
		} else if !k8sErrors.IsNotFound(err) {
			output.message(fmt.Sprintf("unable to capture final build container state: %v", err))
		}
		cancel()
	}
	// Remove subscriptions before our own deletion event can be seen as cancellation.
	c.subJobStatus.Delete(job)
	c.jobContainerStatus.Delete(job)
	namespace := c.namespace
	logrus.Debugf("start delete job: %s", job)
	// delete job
	if err := c.KubeClient.CoreV1().Pods(namespace).Delete(context.Background(), job, metav1.DeleteOptions{}); err != nil {
		if !k8sErrors.IsNotFound(err) {
			logrus.Errorf("delete job failed: %s", err.Error())
		}
	}
	c.subJobStatus.Delete(job)
	c.jobContainerStatus.Delete(job)
	logrus.Infof("delete job %s finish", job)
}

func (c *controller) GetLanguageBuildSetting(ctx context.Context, lang code.Lang, name string) string {
	config, err := c.KubeClient.CoreV1().ConfigMaps(c.namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		logrus.Errorf("get configmap %s failure  %s", name, err.Error())
		return ""
	}
	if config != nil {
		return name
	}
	return ""
}

func (c *controller) GetDefaultLanguageBuildSetting(ctx context.Context, lang code.Lang) string {
	config, err := c.KubeClient.CoreV1().ConfigMaps(c.namespace).List(ctx, metav1.ListOptions{
		LabelSelector: "default=true",
	})
	if err != nil {
		logrus.Errorf("get default maven setting configmap failure  %s", err.Error())
		return ""
	}
	for _, c := range config.Items {
		return c.Name
	}
	// Use the first maven setting when there is no default Maven configuration
	allConfig, err := c.KubeClient.CoreV1().ConfigMaps(c.namespace).List(ctx, metav1.ListOptions{
		LabelSelector: "configtype=mavensetting",
	})
	if err != nil {
		logrus.Errorf("get all maven setting configmap failure  %s", err.Error())
		return ""
	}
	for _, ac := range allConfig.Items {
		return ac.Name
	}
	return ""
}
