package upgradesupervisor

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"sort"
	"strings"
	"time"

	"github.com/distribution/reference"
	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/sirupsen/logrus"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// WatchdogRunSpec is persisted into a cluster ConfigMap so the independent
// Kubernetes Job Pod can execute candidate verification, cutover, observation,
// and auto-rollback even if rbd-app-ui, rbd-api, and the user's browser stop.
type WatchdogRunSpec struct {
	TargetSpec       UpgradeTargetSpec `json:"target_spec"`
	ConsoleBase      string            `json:"console_base,omitempty"`
	CoreAPIHealth    string            `json:"core_api_health,omitempty"`
	RequireCandidate bool              `json:"require_candidate,omitempty"`
}

// WatchdogLaunchRequest describes inputs needed to launch an independent cluster watchdog Job.
type WatchdogLaunchRequest struct {
	TargetSpec         UpgradeTargetSpec
	WatchdogImage      string
	ServiceAccountName string
	ConsoleBase        string
	CoreAPIHealth      string
	RequireCandidate   bool
}

// WatchdogLaunchResult summarizes the created ConfigMap & independent Job.
type WatchdogLaunchResult struct {
	UpgradeID     string `json:"upgrade_id"`
	SpecConfigMap string `json:"spec_configmap"`
	JobName       string `json:"job_name"`
}

// BuildWatchdogJobSpec builds the independent Kubernetes Job specification running
// `/run/rainbond-api upgrade-watchdog` inside the cluster namespace.
func BuildWatchdogJobSpec(namespace, upgradeID, watchdogImage, specConfigMapName, serviceAccount string) *batchv1.Job {
	if serviceAccount == "" {
		serviceAccount = "rainbond-operator"
	}
	backoff := int32(0)
	ttl := int32(1800)
	deadline := int64(1800)
	env := []corev1.EnvVar{
		{Name: "RBD_NAMESPACE", Value: namespace},
	}
	for _, key := range []string{
		"UPGRADE_VERIFY_CONSOLE_BASE",
		"UPGRADE_VERIFY_USER",
		"UPGRADE_VERIFY_PASS",
		"UPGRADE_VERIFY_CORE_API",
	} {
		if val := strings.TrimSpace(os.Getenv(key)); val != "" {
			env = append(env, corev1.EnvVar{Name: key, Value: val})
		}
	}

	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      WatchdogJobPrefix + sanitizeJobSuffix(upgradeID),
			Namespace: namespace,
			Labels: map[string]string{
				"app.kubernetes.io/component":  "upgrade-watchdog",
				"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor",
				"rainbond.io/upgrade-id":       sanitizeJobSuffix(upgradeID),
			},
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            &backoff,
			TTLSecondsAfterFinished: &ttl,
			ActiveDeadlineSeconds:   &deadline,
			Template: corev1.PodTemplateSpec{
				Spec: corev1.PodSpec{
					ServiceAccountName: serviceAccount,
					RestartPolicy:      corev1.RestartPolicyNever,
					Containers: []corev1.Container{
						{
							Name:    "upgrade-watchdog",
							Image:   watchdogImage,
							Command: []string{"/run/rainbond-api", "upgrade-watchdog", "--namespace", namespace, "--spec-configmap", specConfigMapName},
							Env:     env,
						},
					},
				},
			},
		},
	}
}

// LaunchWatchdogJob persists the immutable WatchdogRunSpec ConfigMap and initial
// SupervisorState ConfigMap (failing closed on any write error), then starts the
// independent Kubernetes Job. Live RbdComponent specs are NOT modified here.
func LaunchWatchdogJob(
	ctx context.Context,
	cli client.Client,
	clientset kubernetes.Interface,
	namespace string,
	req WatchdogLaunchRequest,
) (*WatchdogLaunchResult, error) {
	if cli == nil || clientset == nil {
		return nil, fmt.Errorf("kubernetes clients are required to launch upgrade watchdog")
	}
	if strings.TrimSpace(namespace) == "" {
		return nil, fmt.Errorf("namespace is required to launch upgrade watchdog")
	}
	if strings.TrimSpace(req.WatchdogImage) == "" {
		return nil, fmt.Errorf("watchdog image (rbd-api) is required to launch upgrade watchdog")
	}
	if req.TargetSpec.UpgradeID == "" {
		req.TargetSpec.UpgradeID = fmt.Sprintf("upg-%d", time.Now().UTC().Unix())
	}
	req.TargetSpec.Namespace = namespace
	req.TargetSpec.TargetVersion = req.TargetSpec.effectiveTargetVersion()
	req.TargetSpec.PreviousVersion = req.TargetSpec.effectivePreviousVersion()

	specCMName := SpecConfigMapPrefix + sanitizeJobSuffix(req.TargetSpec.UpgradeID)
	runSpec := WatchdogRunSpec{
		TargetSpec:       req.TargetSpec,
		ConsoleBase:      req.ConsoleBase,
		CoreAPIHealth:    req.CoreAPIHealth,
		RequireCandidate: req.RequireCandidate,
	}
	rawSpec, err := json.MarshalIndent(runSpec, "", "  ")
	if err != nil {
		return nil, fmt.Errorf("marshal watchdog spec: %w", err)
	}

	specCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      specCMName,
			Namespace: namespace,
			Labels: map[string]string{
				"app.kubernetes.io/component":  "upgrade-watchdog-spec",
				"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor",
			},
		},
		Data: map[string]string{"spec.json": string(rawSpec)},
	}
	if err := cli.Create(ctx, specCM); err != nil {
		if apierrors.IsAlreadyExists(err) {
			var existing corev1.ConfigMap
			if getErr := cli.Get(ctx, types.NamespacedName{Namespace: namespace, Name: specCMName}, &existing); getErr != nil {
				return nil, fmt.Errorf("read existing watchdog spec configmap: %w", getErr)
			}
			if existing.Data == nil {
				existing.Data = map[string]string{}
			}
			existing.Data["spec.json"] = string(rawSpec)
			if updErr := cli.Update(ctx, &existing); updErr != nil {
				return nil, fmt.Errorf("update watchdog spec configmap: %w", updErr)
			}
		} else {
			return nil, fmt.Errorf("create watchdog spec configmap: %w", err)
		}
	}

	initialState := &SupervisorState{
		UpgradeID:           req.TargetSpec.UpgradeID,
		Namespace:           namespace,
		TargetVersion:       req.TargetSpec.TargetVersion,
		PreviousVersion:     req.TargetSpec.PreviousVersion,
		Phase:               PhaseCandidateVerifying,
		Message:             "已启动独立集群升级看门狗任务，正在准备切换前验证（旧版本保持运行）",
		OldVersionAvailable: true,
		StartedAt:           time.Now().UTC().Format(time.RFC3339),
		UpdatedAt:           time.Now().UTC().Format(time.RFC3339),
	}
	if err := PersistSupervisorState(ctx, cli, initialState); err != nil {
		return nil, fmt.Errorf("persist initial watchdog state: %w", err)
	}

	job := BuildWatchdogJobSpec(namespace, req.TargetSpec.UpgradeID, req.WatchdogImage, specCMName, req.ServiceAccountName)
	created, err := clientset.BatchV1().Jobs(namespace).Create(ctx, job, metav1.CreateOptions{})
	if err != nil {
		initialState.Phase = PhaseAbortedBeforeCutover
		initialState.FailureReason = fmt.Sprintf("创建独立看门狗 Job 失败: %v", err)
		initialState.Message = "无法启动独立升级看门狗任务，已中止本次升级；旧版本保持正常运行"
		_ = PersistSupervisorState(ctx, cli, initialState)
		return nil, fmt.Errorf("create upgrade watchdog job: %w", err)
	}
	return &WatchdogLaunchResult{
		UpgradeID:     req.TargetSpec.UpgradeID,
		SpecConfigMap: specCMName,
		JobName:       created.Name,
	}, nil
}

// K8sCandidateVerifier implements CandidateVerifier using a real Kubernetes Job
// backed by ReadOnly Operator PVC subPaths for SQLite deployments.
type K8sCandidateVerifier struct {
	Clientset    kubernetes.Interface
	PollInterval time.Duration
	Timeout      time.Duration
}

func (v *K8sCandidateVerifier) VerifyCandidate(ctx context.Context, spec UpgradeTargetSpec) error {
	uiImage, hasUI := spec.Targets[ComponentRBDAppUI]
	if !hasUI || strings.TrimSpace(uiImage) == "" {
		// External Console region (no rbd-app-ui in targets): nothing to stage for SQLite Console.
		return nil
	}
	if v.Clientset == nil {
		return fmt.Errorf("kubernetes clientset unavailable for candidate verification")
	}

	dbType, pvcName := detectConsoleDBAndPVC(ctx, v.Clientset, spec.Namespace)
	if strings.EqualFold(dbType, "mysql") {
		// MySQL Console uses RollingUpdate (MaxUnavailable=0) + post-cutover verification + auto-rollback
		// rather than cloning live MySQL into a Pod EmptyDir.
		logrus.Infof("upgrade supervisor: rbd-app-ui uses MySQL (DB_TYPE=mysql); skipping SQLite PVC clone verification")
		return nil
	}

	job := BuildCandidateVerifyJobSpec(spec.Namespace, spec.UpgradeID, uiImage, pvcName, spec.effectiveTargetVersion())
	created, err := v.Clientset.BatchV1().Jobs(spec.Namespace).Create(ctx, job, metav1.CreateOptions{})
	if err != nil {
		return fmt.Errorf("create candidate verification job: %w", err)
	}

	pollInterval := v.PollInterval
	if pollInterval <= 0 {
		pollInterval = 3 * time.Second
	}
	timeout := v.Timeout
	if timeout <= 0 {
		timeout = 5 * time.Minute
	}
	deadline := time.Now().Add(timeout)
	for {
		cur, err := v.Clientset.BatchV1().Jobs(spec.Namespace).Get(ctx, created.Name, metav1.GetOptions{})
		if err == nil {
			if cur.Status.Succeeded > 0 {
				return nil
			}
			if cur.Status.Failed > 0 {
				detail := readFailedJobPodDetail(ctx, v.Clientset, spec.Namespace, created.Name)
				if detail != "" {
					return fmt.Errorf("candidate verification job %s failed: %s", created.Name, detail)
				}
				return fmt.Errorf("candidate verification job %s failed", created.Name)
			}
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("candidate verification job %s timed out after %s", created.Name, timeout)
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("candidate verification interrupted: %w", ctx.Err())
		case <-time.After(pollInterval):
		}
	}
}

func detectConsoleDBAndPVC(ctx context.Context, cs kubernetes.Interface, namespace string) (dbType string, pvcName string) {
	dbType = "sqlite3"
	pvcName = "rbd-app-ui-data"
	dep, err := cs.AppsV1().Deployments(namespace).Get(ctx, ComponentRBDAppUI, metav1.GetOptions{})
	if err != nil || dep == nil {
		return dbType, pvcName
	}
	for _, c := range dep.Spec.Template.Spec.Containers {
		for _, e := range c.Env {
			if e.Name == "DB_TYPE" && strings.TrimSpace(e.Value) != "" {
				dbType = strings.TrimSpace(e.Value)
			}
		}
	}
	for _, vol := range dep.Spec.Template.Spec.Volumes {
		if vol.PersistentVolumeClaim != nil && vol.PersistentVolumeClaim.ClaimName != "" {
			pvcName = vol.PersistentVolumeClaim.ClaimName
			break
		}
	}
	return dbType, pvcName
}

func readFailedJobPodDetail(ctx context.Context, cs kubernetes.Interface, namespace, jobName string) string {
	pods, err := cs.CoreV1().Pods(namespace).List(ctx, metav1.ListOptions{LabelSelector: "job-name=" + jobName})
	if err != nil || pods == nil {
		return ""
	}
	for _, pod := range pods.Items {
		for _, st := range pod.Status.ContainerStatuses {
			if st.State.Terminated != nil && st.State.Terminated.ExitCode != 0 {
				if st.State.Terminated.Message != "" {
					return fmt.Sprintf("exit %d: %s", st.State.Terminated.ExitCode, st.State.Terminated.Message)
				}
				return fmt.Sprintf("exit %d (%s)", st.State.Terminated.ExitCode, st.State.Terminated.Reason)
			}
			if st.State.Waiting != nil && st.State.Waiting.Reason != "" {
				return st.State.Waiting.Reason + ": " + st.State.Waiting.Message
			}
		}
	}
	return ""
}

// K8sRolloutObserver implements RolloutObserver directly against Kubernetes CRs,
// Deployments, DaemonSets, and Pods — with zero dependency on Console or rbd-api DB.
type K8sRolloutObserver struct {
	Client    client.Client
	Clientset kubernetes.Interface
}

func (o *K8sRolloutObserver) ObserveRollout(ctx context.Context, namespace string, desiredImages map[string]string) (RolloutObservation, error) {
	if o.Client == nil || o.Clientset == nil {
		return RolloutObservation{}, fmt.Errorf("kubernetes clients unavailable")
	}
	names := make([]string, 0, len(desiredImages))
	for name := range desiredImages {
		if name == ComponentRBDMQ {
			continue
		}
		names = append(names, name)
	}
	sort.Strings(names)
	if len(names) == 0 {
		return RolloutObservation{AllCompleted: true}, nil
	}

	allCompleted := true
	var failedMsgs []string
	var pendingMsgs []string

	for _, name := range names {
		desired := desiredImages[name]
		var comp v1alpha1.RbdComponent
		if err := o.Client.Get(ctx, types.NamespacedName{Namespace: namespace, Name: name}, &comp); err != nil {
			allCompleted = false
			failedMsgs = append(failedMsgs, fmt.Sprintf("%s: read RbdComponent failed: %v", name, err))
			continue
		}
		if !sameImageRef(comp.Spec.Image, desired) {
			allCompleted = false
			failedMsgs = append(failedMsgs, fmt.Sprintf("%s: desired image %s != %s", name, comp.Spec.Image, desired))
			continue
		}

		if name == ComponentRBDChaos {
			done, failMsg, waitMsg := o.observeDaemonSet(ctx, namespace, name, desired)
			if failMsg != "" {
				allCompleted = false
				failedMsgs = append(failedMsgs, name+": "+failMsg)
			} else if !done {
				allCompleted = false
				pendingMsgs = append(pendingMsgs, name+": "+waitMsg)
			}
			continue
		}

		done, failMsg, waitMsg := o.observeDeployment(ctx, namespace, name, desired)
		if failMsg != "" {
			allCompleted = false
			failedMsgs = append(failedMsgs, name+": "+failMsg)
		} else if !done {
			allCompleted = false
			pendingMsgs = append(pendingMsgs, name+": "+waitMsg)
		}
	}

	if len(failedMsgs) > 0 {
		return RolloutObservation{AllCompleted: false, AnyFailed: true, Summary: strings.Join(failedMsgs, "; ")}, nil
	}
	if allCompleted {
		return RolloutObservation{AllCompleted: true, Summary: "all target components rolled out"}, nil
	}
	return RolloutObservation{AllCompleted: false, Summary: strings.Join(pendingMsgs, "; ")}, nil
}

func (o *K8sRolloutObserver) observeDeployment(ctx context.Context, namespace, name, desired string) (done bool, failMsg, waitMsg string) {
	dep, err := o.Clientset.AppsV1().Deployments(namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return false, fmt.Sprintf("get deployment failed: %v", err), ""
	}
	if dep.Status.ObservedGeneration < dep.Generation {
		return false, "", "waiting for deployment observedGeneration"
	}
	for _, cond := range dep.Status.Conditions {
		if (cond.Type == appsv1.DeploymentProgressing && cond.Status == corev1.ConditionFalse && cond.Reason == "ProgressDeadlineExceeded") ||
			(cond.Type == appsv1.DeploymentReplicaFailure && cond.Status == corev1.ConditionTrue) {
			return false, cond.Reason + ": " + cond.Message, ""
		}
	}
	if !workloadContainerMatches(dep.Spec.Template.Spec.Containers, name, desired) {
		return false, "", "waiting for operator to reconcile deployment image"
	}
	if podFail := o.checkMatchingPodsFailure(ctx, namespace, dep.Spec.Selector, name, desired); podFail != "" {
		return false, podFail, ""
	}
	desiredReplicas := int32(1)
	if dep.Spec.Replicas != nil {
		desiredReplicas = *dep.Spec.Replicas
	}
	if desiredReplicas <= 0 {
		return false, "", "desired replicas is 0"
	}
	if dep.Status.Replicas == desiredReplicas &&
		dep.Status.UpdatedReplicas == desiredReplicas &&
		dep.Status.ReadyReplicas == desiredReplicas &&
		dep.Status.AvailableReplicas == desiredReplicas &&
		dep.Status.UnavailableReplicas == 0 {
		return true, "", ""
	}
	return false, "", fmt.Sprintf("updated=%d/%d ready=%d/%d", dep.Status.UpdatedReplicas, desiredReplicas, dep.Status.ReadyReplicas, desiredReplicas)
}

func (o *K8sRolloutObserver) observeDaemonSet(ctx context.Context, namespace, name, desired string) (done bool, failMsg, waitMsg string) {
	ds, err := o.Clientset.AppsV1().DaemonSets(namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return false, fmt.Sprintf("get daemonset failed: %v", err), ""
	}
	if !workloadContainerMatches(ds.Spec.Template.Spec.Containers, name, desired) {
		return false, "", "waiting for operator to reconcile daemonset image"
	}
	if podFail := o.checkMatchingPodsFailure(ctx, namespace, ds.Spec.Selector, name, desired); podFail != "" {
		return false, podFail, ""
	}
	desiredScheduled := ds.Status.DesiredNumberScheduled
	if desiredScheduled <= 0 {
		return false, "", "desired scheduled is 0"
	}
	if ds.Status.ObservedGeneration >= ds.Generation &&
		ds.Status.UpdatedNumberScheduled == desiredScheduled &&
		ds.Status.NumberReady == desiredScheduled &&
		ds.Status.NumberAvailable == desiredScheduled &&
		ds.Status.NumberUnavailable == 0 {
		return true, "", ""
	}
	return false, "", fmt.Sprintf("updated=%d/%d ready=%d/%d", ds.Status.UpdatedNumberScheduled, desiredScheduled, ds.Status.NumberReady, desiredScheduled)
}

func (o *K8sRolloutObserver) checkMatchingPodsFailure(ctx context.Context, namespace string, selector *metav1.LabelSelector, component, desired string) string {
	if selector == nil {
		return ""
	}
	sel, err := metav1.LabelSelectorAsSelector(selector)
	if err != nil {
		return ""
	}
	pods, err := o.Clientset.CoreV1().Pods(namespace).List(ctx, metav1.ListOptions{LabelSelector: sel.String()})
	if err != nil || pods == nil {
		return ""
	}
	for _, pod := range pods.Items {
		if !workloadContainerMatches(pod.Spec.Containers, component, desired) {
			continue
		}
		for _, cs := range append(pod.Status.InitContainerStatuses, pod.Status.ContainerStatuses...) {
			if cs.State.Waiting != nil && (strings.Contains(cs.State.Waiting.Reason, "BackOff") ||
				cs.State.Waiting.Reason == "ErrImagePull" ||
				cs.State.Waiting.Reason == "InvalidImageName" ||
				cs.State.Waiting.Reason == "CreateContainerConfigError" ||
				cs.State.Waiting.Reason == "RunContainerError") {
				return fmt.Sprintf("Pod %s (%s): %s %s", pod.Name, cs.Name, cs.State.Waiting.Reason, cs.State.Waiting.Message)
			}
			if cs.State.Terminated != nil && cs.State.Terminated.ExitCode != 0 {
				return fmt.Sprintf("Pod %s (%s) exited with code %d (%s)", pod.Name, cs.Name, cs.State.Terminated.ExitCode, cs.State.Terminated.Reason)
			}
		}
	}
	return ""
}

func workloadContainerMatches(containers []corev1.Container, component, desired string) bool {
	for _, c := range containers {
		if c.Name == component {
			return sameImageRef(c.Image, desired)
		}
	}
	if len(containers) == 1 {
		return sameImageRef(containers[0].Image, desired)
	}
	return false
}

func sameImageRef(a, b string) bool {
	if strings.TrimSpace(a) == "" || strings.TrimSpace(b) == "" {
		return false
	}
	if a == b {
		return true
	}
	ra, errA := reference.ParseNormalizedNamed(a)
	rb, errB := reference.ParseNormalizedNamed(b)
	if errA != nil || errB != nil {
		return false
	}
	da, hasA := ra.(reference.Digested)
	db, hasB := rb.(reference.Digested)
	if hasA && hasB {
		return ra.Name() == rb.Name() && da.Digest() == db.Digest()
	}
	return reference.TagNameOnly(ra).String() == reference.TagNameOnly(rb).String()
}

// K8sComponentPatcher patches live RbdComponent CRs (skipping rbd-mq) and records
// immutable PreviousImages & PatchedComponents on the spec.
func K8sComponentPatcher(cli client.Client) func(ctx context.Context, spec *UpgradeTargetSpec) error {
	return func(ctx context.Context, spec *UpgradeTargetSpec) error {
		if cli == nil {
			return fmt.Errorf("kubernetes client unavailable for component patching")
		}
		if spec.PreviousImages == nil {
			spec.PreviousImages = map[string]string{}
		}
		names := make([]string, 0, len(spec.Targets))
		for name := range spec.Targets {
			if name == ComponentRBDMQ {
				continue
			}
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			var comp v1alpha1.RbdComponent
			key := types.NamespacedName{Namespace: spec.Namespace, Name: name}
			if err := cli.Get(ctx, key, &comp); err != nil {
				return fmt.Errorf("get RbdComponent %s: %w", name, err)
			}
			orig := comp.DeepCopy()
			if spec.PreviousImages[name] == "" && orig.Spec.Image != "" {
				spec.PreviousImages[name] = orig.Spec.Image
			}
			comp.Spec.Image = spec.Targets[name]
			if err := cli.Patch(ctx, &comp, client.MergeFrom(orig)); err != nil {
				return fmt.Errorf("patch RbdComponent %s: %w", name, err)
			}
			spec.PatchedComponents = append(spec.PatchedComponents, name)
		}
		return nil
	}
}

// RunWatchdogFromConfigMap loads a WatchdogRunSpec ConfigMap and executes the full
// independent supervisor lifecycle.
func RunWatchdogFromConfigMap(
	ctx context.Context,
	cli client.Client,
	clientset kubernetes.Interface,
	namespace string,
	specConfigMapName string,
	cfg Config,
) (SupervisorState, error) {
	var cm corev1.ConfigMap
	if err := cli.Get(ctx, types.NamespacedName{Namespace: namespace, Name: specConfigMapName}, &cm); err != nil {
		return SupervisorState{}, fmt.Errorf("read watchdog spec configmap %s: %w", specConfigMapName, err)
	}
	raw := strings.TrimSpace(cm.Data["spec.json"])
	if raw == "" {
		return SupervisorState{}, fmt.Errorf("watchdog spec configmap %s has empty spec.json", specConfigMapName)
	}
	var runSpec WatchdogRunSpec
	if err := json.Unmarshal([]byte(raw), &runSpec); err != nil {
		return SupervisorState{}, fmt.Errorf("decode watchdog spec configmap %s: %w", specConfigMapName, err)
	}
	if runSpec.TargetSpec.Namespace == "" {
		runSpec.TargetSpec.Namespace = namespace
	}

	var liveVerifier LivePlatformVerifier
	consoleBase := strings.TrimSpace(runSpec.ConsoleBase)
	if consoleBase == "" {
		consoleBase = strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_CONSOLE_BASE"))
	}
	coreAPI := strings.TrimSpace(runSpec.CoreAPIHealth)
	if coreAPI == "" {
		coreAPI = strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_CORE_API"))
	}
	verifyUser := strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_USER"))
	verifyPass := strings.TrimSpace(os.Getenv("UPGRADE_VERIFY_PASS"))
	if consoleBase != "" && verifyUser != "" && verifyPass != "" {
		if coreAPI == "" {
			coreAPI = strings.TrimRight(consoleBase, "/") + "/console/update/record"
		}
		liveVerifier = &HTTPLiveVerifier{
			ConsoleBase:   consoleBase,
			LoginUsername: verifyUser,
			LoginPassword: verifyPass,
			CoreAPIHealth: coreAPI,
		}
	}

	cfg.RequireCandidate = cfg.RequireCandidate || runSpec.RequireCandidate
	sup := &Supervisor{
		Client:       cli,
		Candidate:    &K8sCandidateVerifier{Clientset: clientset},
		Rollout:      &K8sRolloutObserver{Client: cli, Clientset: clientset},
		LiveVerifier: liveVerifier,
		Patcher:      K8sComponentPatcher(cli),
		Config:       cfg,
	}
	return sup.Execute(ctx, runSpec.TargetSpec), nil
}

// RunCLI is the standalone subcommand entrypoint invoked by `rainbond-api upgrade-watchdog`
// inside the independent Kubernetes watchdog Job Pod.
func RunCLI(args []string) int {
	fs := flag.NewFlagSet("upgrade-watchdog", flag.ContinueOnError)
	namespace := fs.String("namespace", os.Getenv("RBD_NAMESPACE"), "Rainbond system namespace")
	specCM := fs.String("spec-configmap", "", "ConfigMap name containing WatchdogRunSpec")
	rolloutTimeout := fs.Duration("rollout-timeout", 10*time.Minute, "Max wait for rollout")
	rollbackTimeout := fs.Duration("rollback-timeout", 5*time.Minute, "Max wait for rollback")
	if err := fs.Parse(args); err != nil {
		logrus.Errorf("upgrade-watchdog flag error: %v", err)
		return 2
	}
	if strings.TrimSpace(*namespace) == "" {
		*namespace = "rbd-system"
	}
	if strings.TrimSpace(*specCM) == "" {
		logrus.Error("upgrade-watchdog requires --spec-configmap")
		return 2
	}

	restCfg, err := rest.InClusterConfig()
	if err != nil {
		logrus.Errorf("upgrade-watchdog in-cluster kubeconfig failed: %v", err)
		return 1
	}
	clientset, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		logrus.Errorf("upgrade-watchdog clientset failed: %v", err)
		return 1
	}
	scheme := runtime.NewScheme()
	_ = corev1.AddToScheme(scheme)
	_ = appsv1.AddToScheme(scheme)
	_ = batchv1.AddToScheme(scheme)
	_ = v1alpha1.AddToScheme(scheme)
	cli, err := client.New(restCfg, client.Options{Scheme: scheme})
	if err != nil {
		logrus.Errorf("upgrade-watchdog controller-runtime client failed: %v", err)
		return 1
	}

	state, err := RunWatchdogFromConfigMap(context.Background(), cli, clientset, *namespace, *specCM, Config{
		RolloutTimeout:  *rolloutTimeout,
		RollbackTimeout: *rollbackTimeout,
	})
	if err != nil {
		logrus.Errorf("upgrade-watchdog execution error: %v", err)
		return 1
	}
	logrus.Infof("upgrade-watchdog completed: phase=%s old_available=%v auto_rollback=%v msg=%s",
		state.Phase, state.OldVersionAvailable, state.AutoRollbackTriggered, state.Message)
	if state.Phase == PhaseCompleted || state.Phase == PhaseAbortedBeforeCutover || state.Phase == PhaseRolledBack {
		return 0
	}
	return 1
}
