package upgradesupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strings"
	"time"

	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	StateConfigMapName = "rbd-upgrade-watchdog-state"
	ComponentRBDMQ     = "rbd-mq"
	ComponentRBDAppUI  = "rbd-app-ui"

	PhaseCandidateVerifying  = "CandidateVerifying"
	PhaseAbortedBeforeCutover = "AbortedBeforeCutover"
	PhaseRollingOut          = "RollingOut"
	PhaseObserving           = "Observing"
	PhaseCompleted           = "Completed"
	PhaseAutoRollingBack     = "AutoRollingBack"
	PhaseRolledBack          = "RolledBack"
	PhaseRollbackFailed      = "RollbackFailed"
)

// UpgradeTargetSpec holds the target and immutable pre-upgrade images for one
// supervised platform upgrade run.
type UpgradeTargetSpec struct {
	UpgradeID      string            `json:"upgrade_id"`
	Namespace      string            `json:"namespace"`
	TargetVersion  string            `json:"target_version"`
	Targets        map[string]string `json:"targets"`
	PreviousImages map[string]string `json:"previous_images"`
	// PatchedComponents tracks only components whose CR spec was actually modified.
	PatchedComponents []string `json:"patched_components,omitempty"`
}

// EndpointCheckResult records one real HTTP verification probe (entry, login, core API).
type EndpointCheckResult struct {
	Name       string `json:"name"`
	URL        string `json:"url"`
	StatusCode int    `json:"status_code"`
	Passed     bool   `json:"passed"`
	Message    string `json:"message,omitempty"`
}

// RolloutObservation describes the cluster-observed status of component rollouts.
type RolloutObservation struct {
	AllCompleted bool
	AnyFailed    bool
	Summary      string
}

// SupervisorState is persisted to a cluster ConfigMap so progress and auto-rollback
// evidence remain durable even if Console, rbd-api, or the user's browser go down.
type SupervisorState struct {
	UpgradeID                       string                `json:"upgrade_id"`
	Namespace                       string                `json:"namespace"`
	TargetVersion                   string                `json:"target_version"`
	Phase                           string                `json:"phase"`
	Message                         string                `json:"message"`
	FailureReason                   string                `json:"failure_reason,omitempty"`
	OldVersionAvailable             bool                  `json:"old_version_available"`
	AutoRollbackTriggered           bool                  `json:"auto_rollback_triggered"`
	RolledBackComponents            []string              `json:"rolled_back_components,omitempty"`
	DBRollbackBlockedDueToNewWrites bool                  `json:"db_rollback_blocked_due_to_new_writes,omitempty"`
	LastEndpointChecks              []EndpointCheckResult `json:"last_endpoint_checks,omitempty"`
	StartedAt                       string                `json:"started_at"`
	UpdatedAt                       string                `json:"updated_at"`
}

// CandidateVerifier runs pre-cutover verification (for example, isolated SQLite
// clone migration + candidate HTTP/login/core-API smoke) BEFORE live components change.
type CandidateVerifier interface {
	VerifyCandidate(ctx context.Context, spec UpgradeTargetSpec) error
}

// RolloutObserver inspects actual Kubernetes rollout readiness for target images.
type RolloutObserver interface {
	ObserveRollout(ctx context.Context, namespace string, desiredImages map[string]string) (RolloutObservation, error)
}

// LivePlatformVerifier probes real Console entry, login path, and core API endpoints.
type LivePlatformVerifier interface {
	VerifyLivePlatform(ctx context.Context) ([]EndpointCheckResult, error)
}

// DatabaseRollbackGuard verifies whether post-cutover user writes occurred before
// any automatic database rollback may run.
type DatabaseRollbackGuard interface {
	CanSafelyRestoreDatabase(ctx context.Context) (unmodified bool, reason string)
	RestoreDatabase(ctx context.Context) error
}

// Config controls timeouts and observation window settings for Supervisor.
type Config struct {
	PollInterval        time.Duration
	RolloutTimeout      time.Duration
	RollbackTimeout     time.Duration
	ObservationChecks   int
	ObservationInterval time.Duration
	RequireCandidate    bool
}

func (c Config) withDefaults() Config {
	if c.PollInterval <= 0 {
		c.PollInterval = 5 * time.Second
	}
	if c.RolloutTimeout <= 0 {
		c.RolloutTimeout = 10 * time.Minute
	}
	if c.RollbackTimeout <= 0 {
		c.RollbackTimeout = 5 * time.Minute
	}
	if c.ObservationChecks <= 0 {
		c.ObservationChecks = 3
	}
	if c.ObservationInterval <= 0 {
		c.ObservationInterval = 10 * time.Second
	}
	return c
}

// Supervisor coordinates pre-cutover candidate verification, rollout watching,
// post-cutover observation, and automatic rollback independently of Console/API/browser.
type Supervisor struct {
	Client        client.Client
	Candidate     CandidateVerifier
	Rollout       RolloutObserver
	LiveVerifier  LivePlatformVerifier
	DBGuard       DatabaseRollbackGuard
	Patcher       func(ctx context.Context, spec *UpgradeTargetSpec) error
	Config        Config
	Now           func() time.Time
}

func (s *Supervisor) now() time.Time {
	if s.Now != nil {
		return s.Now().UTC()
	}
	return time.Now().UTC()
}

func (s *Supervisor) persistState(ctx context.Context, state *SupervisorState) {
	state.UpdatedAt = s.now().Format(time.RFC3339)
	if s.Client == nil || state.Namespace == "" {
		return
	}
	raw, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return
	}
	key := types.NamespacedName{Namespace: state.Namespace, Name: StateConfigMapName}
	var cm corev1.ConfigMap
	err = s.Client.Get(ctx, key, &cm)
	if apierrors.IsNotFound(err) {
		cm = corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{
				Name:      StateConfigMapName,
				Namespace: state.Namespace,
				Labels:    map[string]string{"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor"},
			},
			Data: map[string]string{"state.json": string(raw)},
		}
		_ = s.Client.Create(ctx, &cm)
		return
	}
	if err == nil {
		if cm.Data == nil {
			cm.Data = map[string]string{}
		}
		cm.Data["state.json"] = string(raw)
		_ = s.Client.Update(ctx, &cm)
	}
}

// Execute runs the full supervised lifecycle:
// 1. Pre-cutover candidate verification (leaves old version completely untouched on failure)
// 2. Live cutover patching (records exact PatchedComponents)
// 3. Rollout watching + post-cutover real HTTP/login/core-API observation window
// 4. Automatic rollback of ONLY actually-patched components + old-version verification on failure
func (s *Supervisor) Execute(ctx context.Context, spec UpgradeTargetSpec) SupervisorState {
	cfg := s.Config.withDefaults()
	state := SupervisorState{
		UpgradeID:           spec.UpgradeID,
		Namespace:           spec.Namespace,
		TargetVersion:       spec.TargetVersion,
		Phase:               PhaseCandidateVerifying,
		Message:             "正在隔离环境中验证候选版本（旧版本保持正常服务）",
		OldVersionAvailable: true,
		StartedAt:           s.now().Format(time.RFC3339),
	}
	s.persistState(ctx, &state)

	// Stage 1: Pre-cutover candidate verification BEFORE touching live components.
	if s.Candidate != nil {
		if err := s.Candidate.VerifyCandidate(ctx, spec); err != nil {
			state.Phase = PhaseAbortedBeforeCutover
			state.FailureReason = err.Error()
			state.OldVersionAvailable = true
			state.Message = "候选版本隔离验证未通过，已自动中止升级；旧版本未停止且继续正常服务"
			s.persistState(ctx, &state)
			return state
		}
	} else if cfg.RequireCandidate {
		state.Phase = PhaseAbortedBeforeCutover
		state.FailureReason = "candidate verifier unavailable"
		state.OldVersionAvailable = true
		state.Message = "无法执行切换前候选版本隔离验证，为保障旧版本可用已拦截本次升级"
		s.persistState(ctx, &state)
		return state
	}

	// Stage 2: Patch live components (or observe already-patched components when running in watchdog mode).
	state.Phase = PhaseRollingOut
	state.Message = "候选版本验证通过，正在执行平台组件切换并持续监测状态"
	s.persistState(ctx, &state)

	if s.Patcher != nil {
		if err := s.Patcher(ctx, &spec); err != nil {
			return s.performAutoRollback(ctx, spec, state, fmt.Sprintf("组件镜像更新失败: %v", err), cfg)
		}
	}
	if len(spec.PatchedComponents) == 0 {
		for name := range spec.Targets {
			if name != ComponentRBDMQ {
				spec.PatchedComponents = append(spec.PatchedComponents, name)
			}
		}
		sort.Strings(spec.PatchedComponents)
	}

	// Stage 3: Watch rollout until Completed, Failed, or RolloutTimeout.
	rolloutDeadline := s.now().Add(cfg.RolloutTimeout)
	for {
		obs, err := s.Rollout.ObserveRollout(ctx, spec.Namespace, spec.Targets)
		if err == nil {
			if obs.AnyFailed {
				return s.performAutoRollback(ctx, spec, state, "组件滚动失败: "+obs.Summary, cfg)
			}
			if obs.AllCompleted {
				break
			}
		}
		if !s.now().Before(rolloutDeadline) {
			reason := "组件滚动超时未就绪"
			if err != nil {
				reason = fmt.Sprintf("组件滚动超时（最后一次状态读取错误: %v）", err)
			} else if obs.Summary != "" {
				reason = "组件滚动超时: " + obs.Summary
			}
			return s.performAutoRollback(ctx, spec, state, reason, cfg)
		}
		select {
		case <-ctx.Done():
			return s.performAutoRollback(ctx, spec, state, "升级监测上下文被中断", cfg)
		case <-time.After(cfg.PollInterval):
		}
	}

	// Stage 4: Post-cutover observation window — verify real entry, login, and core APIs.
	state.Phase = PhaseObserving
	state.Message = "新版本组件已就绪，正在执行真实入口、登录与核心接口观察期验证"
	s.persistState(ctx, &state)

	if s.LiveVerifier != nil {
		for i := 0; i < cfg.ObservationChecks; i++ {
			checks, err := s.LiveVerifier.VerifyLivePlatform(ctx)
			state.LastEndpointChecks = checks
			s.persistState(ctx, &state)
			if err != nil {
				return s.performAutoRollback(ctx, spec, state, fmt.Sprintf("新版本真实入口/登录/核心接口验证失败: %v", err), cfg)
			}
			if i+1 < cfg.ObservationChecks {
				select {
				case <-ctx.Done():
					return s.performAutoRollback(ctx, spec, state, "观察期验证被中断", cfg)
				case <-time.After(cfg.ObservationInterval):
				}
			}
		}
	}

	state.Phase = PhaseCompleted
	state.OldVersionAvailable = false
	state.Message = "新版本已通过真实入口、登录与核心接口观察期验证，升级正式完成"
	s.persistState(ctx, &state)
	return state
}

func (s *Supervisor) performAutoRollback(
	ctx context.Context,
	spec UpgradeTargetSpec,
	state SupervisorState,
	failureReason string,
	cfg Config,
) SupervisorState {
	state.Phase = PhaseAutoRollingBack
	state.FailureReason = failureReason
	state.AutoRollbackTriggered = true
	state.Message = "检测到新版本异常，平台正在自动回退至升级前版本并核实旧版本恢复可用"
	s.persistState(ctx, &state)

	rollbackTargets := make(map[string]string)
	for _, name := range spec.PatchedComponents {
		if name == ComponentRBDMQ {
			continue
		}
		if prev, ok := spec.PreviousImages[name]; ok && strings.TrimSpace(prev) != "" {
			rollbackTargets[name] = prev
		}
	}
	if len(rollbackTargets) == 0 {
		state.Phase = PhaseRollbackFailed
		state.OldVersionAvailable = false
		state.Message = "自动回退失败：缺少已变更组件的升级前原镜像记录"
		s.persistState(ctx, &state)
		return state
	}

	// Never blindly overwrite a database that has post-cutover user writes.
	if s.DBGuard != nil {
		unmodified, guardReason := s.DBGuard.CanSafelyRestoreDatabase(ctx)
		if unmodified {
			if err := s.DBGuard.RestoreDatabase(ctx); err != nil {
				state.Phase = PhaseRollbackFailed
				state.OldVersionAvailable = false
				state.FailureReason = fmt.Sprintf("%s; 数据库安全恢复失败: %v", failureReason, err)
				state.Message = "自动回退期间恢复数据库基线失败，已保留现场备份，请联系运维核实"
				s.persistState(ctx, &state)
				return state
			}
		} else {
			state.DBRollbackBlockedDueToNewWrites = true
			if guardReason != "" {
				state.FailureReason = failureReason + "; " + guardReason
			}
		}
	}

	// Patch ONLY actually-modified RbdComponents back to previous_image.
	names := make([]string, 0, len(rollbackTargets))
	for name := range rollbackTargets {
		names = append(names, name)
	}
	sort.Strings(names)
	var patchErrs []string
	for _, name := range names {
		if s.Client == nil {
			continue
		}
		var comp v1alpha1.RbdComponent
		key := types.NamespacedName{Namespace: spec.Namespace, Name: name}
		if err := s.Client.Get(ctx, key, &comp); err != nil {
			patchErrs = append(patchErrs, fmt.Sprintf("%s: %v", name, err))
			continue
		}
		orig := comp.DeepCopy()
		comp.Spec.Image = rollbackTargets[name]
		if err := s.Client.Patch(ctx, &comp, client.MergeFrom(orig)); err != nil {
			patchErrs = append(patchErrs, fmt.Sprintf("%s: %v", name, err))
			continue
		}
		state.RolledBackComponents = append(state.RolledBackComponents, name)
	}
	if len(patchErrs) > 0 {
		state.Phase = PhaseRollbackFailed
		state.OldVersionAvailable = false
		state.Message = "自动回退部分组件镜像失败: " + strings.Join(patchErrs, "; ")
		s.persistState(ctx, &state)
		return state
	}

	// Verify old version actually returns to Ready AND passes live HTTP/login/core API check!
	deadline := s.now().Add(cfg.RollbackTimeout)
	for {
		obs, err := s.Rollout.ObserveRollout(ctx, spec.Namespace, rollbackTargets)
		if err == nil && obs.AllCompleted && !obs.AnyFailed {
			break
		}
		if !s.now().Before(deadline) {
			state.Phase = PhaseRollbackFailed
			state.OldVersionAvailable = false
			state.Message = "已恢复旧版本镜像，但旧版本组件在超时时间内未恢复就绪，需要运维介入核查"
			s.persistState(ctx, &state)
			return state
		}
		select {
		case <-ctx.Done():
			state.Phase = PhaseRollbackFailed
			state.OldVersionAvailable = false
			state.Message = "回退验证被中断"
			s.persistState(ctx, &state)
			return state
		case <-time.After(cfg.PollInterval):
		}
	}

	if s.LiveVerifier != nil {
		checks, err := s.LiveVerifier.VerifyLivePlatform(ctx)
		state.LastEndpointChecks = checks
		if err != nil {
			state.Phase = PhaseRollbackFailed
			state.OldVersionAvailable = false
			state.Message = fmt.Sprintf("旧版本组件已就绪，但真实入口/登录验证仍异常: %v", err)
			s.persistState(ctx, &state)
			return state
		}
	}

	state.Phase = PhaseRolledBack
	state.OldVersionAvailable = true
	if state.DBRollbackBlockedDueToNewWrites {
		state.Message = "新版本验证异常，平台已自动回退组件镜像并核实旧版本恢复可用（检测到新写入，未覆盖数据库）"
	} else {
		state.Message = "新版本验证异常，平台已自动退回升级前版本并核实旧版本访问与登录正常"
	}
	s.persistState(ctx, &state)
	return state
}

// HTTPLiveVerifier performs real HTTP checks against Console config, login endpoint,
// and an optional core API endpoint (never relying on /console/config/info alone).
type HTTPLiveVerifier struct {
	HTTPClient    *http.Client
	ConsoleBase   string
	LoginPayload  string
	CoreAPIHealth string
}

func (v *HTTPLiveVerifier) VerifyLivePlatform(ctx context.Context) ([]EndpointCheckResult, error) {
	hc := v.HTTPClient
	if hc == nil {
		hc = &http.Client{Timeout: 8 * time.Second}
	}
	base := strings.TrimRight(v.ConsoleBase, "/")
	results := make([]EndpointCheckResult, 0, 3)

	// 1. Real Console entry (/console/config/info)
	configURL := base + "/console/config/info"
	if res := probeHTTP(ctx, hc, http.MethodGet, configURL, "", func(code int, body []byte) (bool, string) {
		if code != http.StatusOK {
			return false, fmt.Sprintf("unexpected status %d", code)
		}
		var doc map[string]interface{}
		if err := json.Unmarshal(body, &doc); err != nil {
			return false, "invalid JSON payload"
		}
		if _, ok := doc["bean"]; !ok {
			return false, "missing bean field"
		}
		return true, "ok"
	}); true {
		results = append(results, res)
		if !res.Passed {
			return results, errors.New("console config endpoint failed: " + res.Message)
		}
	}

	// 2. Real Login endpoint (/console/users/login) — must respond non-5xx / valid auth flow
	loginURL := base + "/console/users/login"
	loginRes := probeHTTP(ctx, hc, http.MethodPost, loginURL, v.LoginPayload, func(code int, body []byte) (bool, string) {
		if code >= 500 || code == http.StatusNotFound {
			return false, fmt.Sprintf("login endpoint unhealthy (HTTP %d)", code)
		}
		if v.LoginPayload != "" && code != http.StatusOK {
			return false, fmt.Sprintf("authenticated login check returned HTTP %d", code)
		}
		return true, "ok"
	})
	loginRes.Name = "console_login"
	results = append(results, loginRes)
	if !loginRes.Passed {
		return results, errors.New("console login endpoint failed: " + loginRes.Message)
	}

	// 3. Optional Core/Console operational API check
	if strings.TrimSpace(v.CoreAPIHealth) != "" {
		coreRes := probeHTTP(ctx, hc, http.MethodGet, v.CoreAPIHealth, "", func(code int, _ []byte) (bool, string) {
			if code != http.StatusOK {
				return false, fmt.Sprintf("core API returned HTTP %d", code)
			}
			return true, "ok"
		})
		coreRes.Name = "core_api"
		results = append(results, coreRes)
		if !coreRes.Passed {
			return results, errors.New("core API endpoint failed: " + coreRes.Message)
		}
	}

	return results, nil
}

func probeHTTP(
	ctx context.Context,
	hc *http.Client,
	method, targetURL, bodyStr string,
	validate func(code int, body []byte) (bool, string),
) EndpointCheckResult {
	res := EndpointCheckResult{Name: "console_config", URL: targetURL}
	var bodyReader io.Reader
	if bodyStr != "" {
		bodyReader = strings.NewReader(bodyStr)
	}
	req, err := http.NewRequestWithContext(ctx, method, targetURL, bodyReader)
	if err != nil {
		res.Message = err.Error()
		return res
	}
	if bodyStr != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := hc.Do(req)
	if err != nil {
		res.Message = err.Error()
		return res
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	res.StatusCode = resp.StatusCode
	res.Passed, res.Message = validate(resp.StatusCode, data)
	return res
}

// BuildCandidateVerifyJobSpec constructs a standalone Kubernetes Job that validates
// a candidate rbd-app-ui image against an isolated clone of the SQLite PVC data &
// migrations (mounted ReadOnly with exact Operator subPaths) so the live old Console
// and live SQLite DB remain 100% untouched during candidate verification.
func BuildCandidateVerifyJobSpec(namespace, upgradeID, candidateImage, pvcName string) *batchv1.Job {
	if pvcName == "" {
		pvcName = "rbd-app-ui-data"
	}
	backoff := int32(0)
	ttl := int32(600)
	deadline := int64(300)
	script := strings.Join([]string{
		"set -euo pipefail",
		"mkdir -p /staging/data /staging/console_mig /staging/www_mig",
		"if [ -f /source-data/db.sqlite3 ]; then python3 -c \"import sqlite3; s=sqlite3.connect('/source-data/db.sqlite3',timeout=30); d=sqlite3.connect('/staging/data/db.sqlite3'); s.backup(d); d.execute('PRAGMA journal_mode=DELETE;'); d.commit(); d.close(); s.close()\"; fi",
		"cp -a /source-console-migrations/. /staging/console_mig/ 2>/dev/null || true",
		"cp -a /source-www-migrations/. /staging/www_mig/ 2>/dev/null || true",
		"rm -rf /app/ui/console/migrations /app/ui/www/migrations",
		"ln -s /staging/console_mig /app/ui/console/migrations",
		"ln -s /staging/www_mig /app/ui/www/migrations",
		"export SQLITE_DB_PATH=/staging/data/db.sqlite3",
		"export SQLITE_BACKUP_DIR=/staging/backups",
		"export PORT=17070 WORKERS=1",
		"bash /app/ui/entrypoint.sh &",
		"PID=$!",
		"trap 'kill -TERM $PID 2>/dev/null || true' EXIT",
		"for i in $(seq 1 90); do if curl -sf http://127.0.0.1:17070/console/config/info >/dev/null; then break; fi; sleep 2; done",
		"curl -sf http://127.0.0.1:17070/console/config/info | grep -q '\"bean\"'",
		"CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:17070/console/users/login)",
		"test \"$CODE\" -lt 500 -a \"$CODE\" -ne 404",
	}, "\n")

	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "rbd-candidate-verify-" + sanitizeJobSuffix(upgradeID),
			Namespace: namespace,
			Labels: map[string]string{
				"app.kubernetes.io/component":  "upgrade-candidate-verifier",
				"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor",
			},
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            &backoff,
			TTLSecondsAfterFinished: &ttl,
			ActiveDeadlineSeconds:   &deadline,
			Template: corev1.PodTemplateSpec{
				Spec: corev1.PodSpec{
					RestartPolicy: corev1.RestartPolicyNever,
					Containers: []corev1.Container{
						{
							Name:    "candidate-verify",
							Image:   candidateImage,
							Command: []string{"/bin/bash", "-c", script},
							VolumeMounts: []corev1.VolumeMount{
								{Name: "app", MountPath: "/source-data", SubPath: "data", ReadOnly: true},
								{Name: "app", MountPath: "/source-console-migrations", SubPath: "console/migrations", ReadOnly: true},
								{Name: "app", MountPath: "/source-www-migrations", SubPath: "www/migrations", ReadOnly: true},
								{Name: "staging", MountPath: "/staging"},
							},
						},
					},
					Volumes: []corev1.Volume{
						{
							Name: "app",
							VolumeSource: corev1.VolumeSource{
								PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
									ClaimName: pvcName,
									ReadOnly:  true,
								},
							},
						},
						{
							Name: "staging",
							VolumeSource: corev1.VolumeSource{
								EmptyDir: &corev1.EmptyDirVolumeSource{},
							},
						},
					},
				},
			},
		},
	}
}

func sanitizeJobSuffix(raw string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(raw) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		}
		if b.Len() >= 12 {
			break
		}
	}
	if b.Len() == 0 {
		return "check"
	}
	return b.String()
}
