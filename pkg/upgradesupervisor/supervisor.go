package upgradesupervisor

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strings"
	"time"

	v1alpha1 "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/sirupsen/logrus"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	StateConfigMapName       = "rbd-upgrade-watchdog-state"
	SpecConfigMapPrefix      = "rbd-upgrade-watchdog-spec-"
	AuthSecretPrefix         = "rbd-upgrade-watchdog-auth-"
	AuthSecretMountPath      = "/var/run/upgrade-auth"
	AuthSecretFilePath       = "/var/run/upgrade-auth/auth.json"
	WatchdogJobPrefix        = "rbd-upgrade-watchdog-"
	CandidateVerifyJobPrefix = "rbd-candidate-verify-"
	ComponentRBDMQ           = "rbd-mq"
	ComponentRBDAppUI        = "rbd-app-ui"
	ComponentRBDAPI          = "rbd-api"
	ComponentRBDChaos        = "rbd-chaos"

	PhaseCandidateVerifying   = "CandidateVerifying"
	PhaseAbortedBeforeCutover = "AbortedBeforeCutover"
	PhaseRollingOut           = "RollingOut"
	PhaseObserving            = "Observing"
	PhaseCompleted            = "Completed"
	PhaseAutoRollingBack      = "AutoRollingBack"
	PhaseRolledBack           = "RolledBack"
	PhaseRollbackFailed       = "RollbackFailed"

	// defaultMaxProbeBodyBytes bounds HTTP verification probe reads while comfortably
	// accommodating large /console/users/details payloads on mature clusters (100 KiB+).
	defaultMaxProbeBodyBytes int64 = 4 * 1024 * 1024
)

// maxProbeBodyBytes is package-internal so unit tests can exercise oversize boundaries cheaply.
var maxProbeBodyBytes int64 = defaultMaxProbeBodyBytes

var semverPattern = regexp.MustCompile(`v?(\d+\.\d+\.\d+)`)
var transientHTTPStatusPattern = regexp.MustCompile(`(?:^|[^0-9])(502|503|504|429)(?:[^0-9]|$)`)

// ExtractSemver extracts a canonical "major.minor.patch" version token from a
// Rainbond release string or image tag (e.g. "v6.13.2-release-abc" -> "6.13.2").
func ExtractSemver(raw string) string {
	m := semverPattern.FindStringSubmatch(strings.TrimSpace(raw))
	if len(m) < 2 {
		return ""
	}
	return m[1]
}

// ExtractVersionFromImage derives a version string from a container image tag.
func ExtractVersionFromImage(image string) string {
	trimmed := strings.TrimSpace(image)
	if trimmed == "" {
		return ""
	}
	if at := strings.Index(trimmed, "@"); at >= 0 {
		trimmed = trimmed[:at]
	}
	lastSlash := strings.LastIndex(trimmed, "/")
	lastColon := strings.LastIndex(trimmed, ":")
	if lastColon > lastSlash {
		tag := trimmed[lastColon+1:]
		if sv := ExtractSemver(tag); sv != "" {
			return "v" + sv
		}
		return tag
	}
	return ""
}

// UpgradeTargetSpec holds the target and immutable pre-upgrade images for one
// supervised platform upgrade run.
type UpgradeTargetSpec struct {
	UpgradeID       string            `json:"upgrade_id"`
	Namespace       string            `json:"namespace"`
	TargetVersion   string            `json:"target_version"`
	PreviousVersion string            `json:"previous_version,omitempty"`
	Targets         map[string]string `json:"targets"`
	PreviousImages  map[string]string `json:"previous_images"`
	AlreadyPatched  bool              `json:"already_patched,omitempty"`
	// PatchedComponents tracks only components whose CR spec was actually modified.
	PatchedComponents []string `json:"patched_components,omitempty"`
}

func (spec UpgradeTargetSpec) includesConsole() bool {
	img, ok := spec.Targets[ComponentRBDAppUI]
	return ok && strings.TrimSpace(img) != ""
}

func (spec UpgradeTargetSpec) effectiveTargetVersion() string {
	if strings.TrimSpace(spec.TargetVersion) != "" {
		return strings.TrimSpace(spec.TargetVersion)
	}
	if img := spec.Targets[ComponentRBDAppUI]; img != "" {
		return ExtractVersionFromImage(img)
	}
	for _, img := range spec.Targets {
		if v := ExtractVersionFromImage(img); v != "" {
			return v
		}
	}
	return ""
}

func (spec UpgradeTargetSpec) effectivePreviousVersion() string {
	if strings.TrimSpace(spec.PreviousVersion) != "" {
		return strings.TrimSpace(spec.PreviousVersion)
	}
	if img := spec.PreviousImages[ComponentRBDAppUI]; img != "" {
		return ExtractVersionFromImage(img)
	}
	for _, img := range spec.PreviousImages {
		if v := ExtractVersionFromImage(img); v != "" {
			return v
		}
	}
	return ""
}

// EndpointCheckResult records one real HTTP verification probe (entry, login/auth, core API).
type EndpointCheckResult struct {
	Name           string `json:"name"`
	URL            string `json:"url"`
	StatusCode     int    `json:"status_code"`
	Passed         bool   `json:"passed"`
	TransportError bool   `json:"transport_error,omitempty"`
	Message        string `json:"message,omitempty"`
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
	PreviousVersion                 string                `json:"previous_version,omitempty"`
	Phase                           string                `json:"phase"`
	Message                         string                `json:"message"`
	FailureReason                   string                `json:"failure_reason,omitempty"`
	StatePersistError               string                `json:"state_persist_error,omitempty"`
	OldVersionAvailable             bool                  `json:"old_version_available"`
	AutoRollbackTriggered           bool                  `json:"auto_rollback_triggered"`
	RolledBackComponents            []string              `json:"rolled_back_components,omitempty"`
	DBRollbackBlockedDueToNewWrites bool                  `json:"db_rollback_blocked_due_to_new_writes,omitempty"`
	LastEndpointChecks              []EndpointCheckResult `json:"last_endpoint_checks,omitempty"`
	StartedAt                       string                `json:"started_at"`
	UpdatedAt                       string                `json:"updated_at"`
}

// CandidateVerifier runs pre-cutover verification (for example, isolated SQLite
// clone migration + real login/core-API smoke, or MySQL isolated candidate boot)
// BEFORE live components change.
type CandidateVerifier interface {
	VerifyCandidate(ctx context.Context, spec UpgradeTargetSpec) error
}

// RolloutObserver inspects actual Kubernetes rollout readiness for target images.
type RolloutObserver interface {
	ObserveRollout(ctx context.Context, namespace string, desiredImages map[string]string) (RolloutObservation, error)
}

// LivePlatformVerifier probes real Console entry, candidate version identity,
// real authentication/login pipeline, and authenticated core API endpoints
// (or cluster core API health when rbd-app-ui is not managed in this cluster).
type LivePlatformVerifier interface {
	VerifyLivePlatform(ctx context.Context, expectedVersion string, isRollback bool) ([]EndpointCheckResult, error)
}

// DatabaseRollbackGuard verifies whether post-cutover user writes occurred before
// any automatic database rollback may run.
type DatabaseRollbackGuard interface {
	CanSafelyRestoreDatabase(ctx context.Context) (unmodified bool, reason string)
	RestoreDatabase(ctx context.Context) error
}

// Config controls timeouts and observation window settings for Supervisor.
type Config struct {
	PollInterval             time.Duration
	RolloutTimeout           time.Duration
	RollbackTimeout          time.Duration
	ObservationChecks        int
	ObservationInterval      time.Duration
	ObservationTimeout       time.Duration
	ObservationMaxTransient  int
	ObservationRetryInterval time.Duration
	RequireCandidate         bool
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
	if c.ObservationMaxTransient == 0 {
		c.ObservationMaxTransient = 2
	} else if c.ObservationMaxTransient < 0 {
		c.ObservationMaxTransient = 0
	}
	if c.ObservationRetryInterval <= 0 {
		if c.ObservationInterval < 2*time.Second {
			c.ObservationRetryInterval = c.ObservationInterval
		} else {
			c.ObservationRetryInterval = 2 * time.Second
		}
	}
	if c.ObservationTimeout <= 0 {
		c.ObservationTimeout = time.Duration(c.ObservationChecks)*c.ObservationInterval +
			time.Duration(c.ObservationMaxTransient+1)*c.ObservationRetryInterval +
			30*time.Second
	}
	return c
}

func isTransientHTTPStatus(statusCode int) bool {
	return statusCode == http.StatusBadGateway ||
		statusCode == http.StatusServiceUnavailable ||
		statusCode == http.StatusGatewayTimeout ||
		statusCode == http.StatusTooManyRequests
}

func isTransientErrorText(msg string) bool {
	lower := strings.ToLower(strings.TrimSpace(msg))
	if lower == "" {
		return false
	}
	nonTransientMarkers := []string{
		"version mismatch",
		"missing data.bean",
		"invalid json",
		"business code",
		"login_pipeline_ok",
		"response body exceeded",
		"is required",
		"does not contain a verifiable semver",
		"http 400", "http 401", "http 403", "http 404", "http 405", "http 500",
		"status 400", "status 401", "status 403", "status 404", "status 405", "status 500",
	}
	for _, marker := range nonTransientMarkers {
		if strings.Contains(lower, marker) {
			return false
		}
	}
	if transientHTTPStatusPattern.MatchString(lower) {
		return true
	}
	transientMarkers := []string{
		"bad gateway",
		"service unavailable",
		"gateway timeout",
		"connection refused",
		"connection reset",
		"broken pipe",
		"unexpected eof",
		"eof",
		"i/o timeout",
		"context deadline exceeded",
		"client.timeout",
		"tls handshake timeout",
		"no such host",
		"temporary",
	}
	for _, marker := range transientMarkers {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
}

func isTransientObservationFailure(checks []EndpointCheckResult, err error) bool {
	if err == nil {
		return false
	}
	for _, chk := range checks {
		if chk.Passed {
			continue
		}
		if chk.TransportError {
			return true
		}
		lowerMsg := strings.ToLower(strings.TrimSpace(chk.Message))
		if strings.HasPrefix(lowerMsg, "read response body failed:") && isTransientErrorText(lowerMsg) {
			return true
		}
		if chk.StatusCode != 0 {
			return isTransientHTTPStatus(chk.StatusCode)
		}
		return isTransientErrorText(chk.Message) || isTransientErrorText(err.Error())
	}
	var netErr net.Error
	if errors.As(err, &netErr) {
		return true
	}
	if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	return isTransientErrorText(err.Error())
}

// Supervisor coordinates pre-cutover candidate verification, rollout watching,
// post-cutover observation, and automatic rollback independently of Console/API/browser.
type Supervisor struct {
	Client       client.Client
	Candidate    CandidateVerifier
	Rollout      RolloutObserver
	LiveVerifier LivePlatformVerifier
	DBGuard      DatabaseRollbackGuard
	Patcher      func(ctx context.Context, spec *UpgradeTargetSpec) error
	Config       Config
	Now          func() time.Time
}

func (s *Supervisor) now() time.Time {
	if s.Now != nil {
		return s.Now().UTC()
	}
	return time.Now().UTC()
}

// PersistSupervisorState writes SupervisorState into the cluster ConfigMap and returns any error.
func PersistSupervisorState(ctx context.Context, cli client.Client, state *SupervisorState) error {
	if cli == nil || state == nil || state.Namespace == "" {
		return nil
	}
	raw, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return fmt.Errorf("marshal supervisor state: %w", err)
	}
	key := types.NamespacedName{Namespace: state.Namespace, Name: StateConfigMapName}
	var cm corev1.ConfigMap
	err = cli.Get(ctx, key, &cm)
	if apierrors.IsNotFound(err) {
		cm = corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{
				Name:      StateConfigMapName,
				Namespace: state.Namespace,
				Labels:    map[string]string{"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor"},
			},
			Data: map[string]string{"state.json": string(raw)},
		}
		if createErr := cli.Create(ctx, &cm); createErr != nil {
			return fmt.Errorf("create supervisor state configmap: %w", createErr)
		}
		return nil
	}
	if err != nil {
		return fmt.Errorf("get supervisor state configmap: %w", err)
	}
	if cm.Data == nil {
		cm.Data = map[string]string{}
	}
	cm.Data["state.json"] = string(raw)
	if updateErr := cli.Update(ctx, &cm); updateErr != nil {
		return fmt.Errorf("update supervisor state configmap: %w", updateErr)
	}
	return nil
}

// ReadSupervisorState loads the latest cluster-side SupervisorState ConfigMap.
// Returns (nil, nil) if no supervisor run has recorded state in this namespace.
func ReadSupervisorState(ctx context.Context, cli client.Client, namespace string) (*SupervisorState, error) {
	if cli == nil || namespace == "" {
		return nil, nil
	}
	var cm corev1.ConfigMap
	key := types.NamespacedName{Namespace: namespace, Name: StateConfigMapName}
	if err := cli.Get(ctx, key, &cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("read supervisor state configmap: %w", err)
	}
	raw := strings.TrimSpace(cm.Data["state.json"])
	if raw == "" {
		return nil, nil
	}
	var state SupervisorState
	if err := json.Unmarshal([]byte(raw), &state); err != nil {
		return nil, fmt.Errorf("decode supervisor state configmap: %w", err)
	}
	return &state, nil
}

func (s *Supervisor) persistState(ctx context.Context, state *SupervisorState) error {
	state.UpdatedAt = s.now().Format(time.RFC3339)
	if err := PersistSupervisorState(ctx, s.Client, state); err != nil {
		state.StatePersistError = err.Error()
		logrus.Errorf("upgrade supervisor persist state failed (phase=%s, upgrade_id=%s): %v", state.Phase, state.UpgradeID, err)
		return err
	}
	state.StatePersistError = ""
	return nil
}

// Execute runs the full supervised lifecycle:
// 1. Fail-closed precondition checks: ConfigMap persistence AND LiveVerifier presence BEFORE cutover
// 2. Pre-cutover candidate verification (leaves old version completely untouched on failure)
// 3. Live cutover patching (records exact PatchedComponents)
// 4. Rollout watching + post-cutover real HTTP/auth/core-API/version observation window
// 5. Automatic rollback of ONLY actually-patched components + old-version verification on failure
func (s *Supervisor) Execute(ctx context.Context, spec UpgradeTargetSpec) SupervisorState {
	cfg := s.Config.withDefaults()
	targetVersion := spec.effectiveTargetVersion()
	previousVersion := spec.effectivePreviousVersion()
	spec.TargetVersion = targetVersion
	spec.PreviousVersion = previousVersion

	state := SupervisorState{
		UpgradeID:           spec.UpgradeID,
		Namespace:           spec.Namespace,
		TargetVersion:       targetVersion,
		PreviousVersion:     previousVersion,
		Phase:               PhaseCandidateVerifying,
		Message:             "正在隔离环境中验证候选版本（旧版本保持正常服务）",
		OldVersionAvailable: true,
		StartedAt:           s.now().Format(time.RFC3339),
	}
	if err := s.persistState(ctx, &state); err != nil {
		state.Phase = PhaseAbortedBeforeCutover
		state.FailureReason = fmt.Sprintf("无法写入升级状态 ConfigMap: %v", err)
		state.OldVersionAvailable = true
		state.Message = "无法持久化升级监测状态，为保障可追踪与可回退已中止升级；旧版本未停止且继续正常服务"
		return state
	}

	// Fail closed BEFORE touching live components if no live platform verifier is available!
	// Never patch live workloads and falsely claim entry/login/core-API verification passed with 0 checks.
	if s.LiveVerifier == nil {
		state.Phase = PhaseAbortedBeforeCutover
		state.FailureReason = "live platform verifier is not configured; refusing cutover without post-cutover verification"
		state.OldVersionAvailable = true
		state.Message = "当前缺少切换后真实入口与核心接口验证能力，为保障旧版本可用已提前拦截本次升级；旧版本未停止且继续正常服务"
		_ = s.persistState(ctx, &state)
		return state
	}

	// Stage 0: Pre-cutover baseline health reachability verification BEFORE modifying any live component!
	// If the configured/discovered health endpoint is unreachable or failing before cutover, abort
	// immediately instead of discovering it only after rollout/rollback.
	if !spec.AlreadyPatched && s.Patcher != nil {
		baselineChecks, err := s.LiveVerifier.VerifyLivePlatform(ctx, previousVersion, true)
		state.LastEndpointChecks = baselineChecks
		if err != nil || len(baselineChecks) == 0 {
			state.Phase = PhaseAbortedBeforeCutover
			if err != nil {
				state.FailureReason = fmt.Sprintf("切换前基线健康检查未通过: %v", err)
			} else {
				state.FailureReason = "切换前基线健康检查未返回有效端点证据"
			}
			state.OldVersionAvailable = true
			state.Message = "升级前无法验证当前平台健康入口，为避免后续无法核实升级或回退状态已提前中止升级；旧版本未停止且继续正常服务"
			_ = s.persistState(ctx, &state)
			return state
		}
	}

	// Stage 1: Pre-cutover candidate verification BEFORE touching live components.
	if !spec.AlreadyPatched {
		if s.Candidate != nil {
			if err := s.Candidate.VerifyCandidate(ctx, spec); err != nil {
				state.Phase = PhaseAbortedBeforeCutover
				state.FailureReason = err.Error()
				state.OldVersionAvailable = true
				state.Message = "候选版本隔离验证未通过，已自动中止升级；旧版本未停止且继续正常服务"
				_ = s.persistState(ctx, &state)
				return state
			}
		} else if cfg.RequireCandidate {
			state.Phase = PhaseAbortedBeforeCutover
			state.FailureReason = "candidate verifier unavailable"
			state.OldVersionAvailable = true
			state.Message = "无法执行切换前候选版本隔离验证，为保障旧版本可用已拦截本次升级"
			_ = s.persistState(ctx, &state)
			return state
		}
	}

	// Stage 2: Patch live components (or observe already-patched components when running in observe mode).
	state.Phase = PhaseRollingOut
	state.Message = "候选版本验证通过，正在执行平台组件切换并持续监测状态"
	_ = s.persistState(ctx, &state)

	if !spec.AlreadyPatched && s.Patcher != nil {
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

	// Stage 4: Post-cutover observation window — verify real entry, candidate version identity,
	// real authentication/login pipeline, and authenticated core APIs.
	state.Phase = PhaseObserving
	if spec.includesConsole() {
		state.Message = "新版本组件已就绪，正在执行真实入口、候选版本身份、登录认证与核心接口观察期验证"
	} else {
		state.Message = "新版本组件已就绪，正在执行集群核心接口观察期验证"
	}
	_ = s.persistState(ctx, &state)

	obsDeadline := s.now().Add(cfg.ObservationTimeout)
	consecutivePassed := 0
	transientFailures := 0
	for consecutivePassed < cfg.ObservationChecks {
		remaining := obsDeadline.Sub(s.now())
		if remaining <= 0 {
			return s.performAutoRollback(ctx, spec, state, "新版本观察期在限定时间内未完成连续稳定验证", cfg)
		}
		obsCtx, obsCancel := context.WithTimeout(ctx, remaining)
		checks, err := s.LiveVerifier.VerifyLivePlatform(obsCtx, targetVersion, false)
		obsCancel()
		state.LastEndpointChecks = checks
		_ = s.persistState(ctx, &state)
		if err != nil {
			if ctx.Err() == nil &&
				isTransientObservationFailure(checks, err) &&
				transientFailures < cfg.ObservationMaxTransient &&
				s.now().Before(obsDeadline) {
				transientFailures++
				consecutivePassed = 0
				state.Message = fmt.Sprintf(
					"新版本观察期检测到短暂访问异常，正在限定时间内复查（第 %d/%d 次）: %v",
					transientFailures, cfg.ObservationMaxTransient, err,
				)
				_ = s.persistState(ctx, &state)
				remaining = obsDeadline.Sub(s.now())
				if remaining <= 0 {
					return s.performAutoRollback(ctx, spec, state, fmt.Sprintf("新版本观察期在限定时间内未恢复正常: %v", err), cfg)
				}
				waitDur := cfg.ObservationRetryInterval
				if waitDur > remaining {
					waitDur = remaining
				}
				select {
				case <-ctx.Done():
					return s.performAutoRollback(ctx, spec, state, "观察期验证被中断", cfg)
				case <-time.After(waitDur):
				}
				continue
			}
			return s.performAutoRollback(ctx, spec, state, fmt.Sprintf("新版本真实入口/认证/核心接口验证失败: %v", err), cfg)
		}
		if len(checks) == 0 {
			return s.performAutoRollback(ctx, spec, state, "观察期验证未产生有效端点检查证据，拒绝宣告成功", cfg)
		}
		if s.now().After(obsDeadline) {
			return s.performAutoRollback(ctx, spec, state, "新版本观察期验证超出限定总时长，拒绝宣告成功", cfg)
		}
		consecutivePassed++
		if consecutivePassed < cfg.ObservationChecks {
			remaining = obsDeadline.Sub(s.now())
			if remaining <= 0 {
				return s.performAutoRollback(ctx, spec, state, "新版本观察期在限定时间内未完成连续稳定验证", cfg)
			}
			waitDur := cfg.ObservationInterval
			if waitDur > remaining {
				waitDur = remaining
			}
			select {
			case <-ctx.Done():
				return s.performAutoRollback(ctx, spec, state, "观察期验证被中断", cfg)
			case <-time.After(waitDur):
			}
		}
	}

	state.Phase = PhaseCompleted
	state.OldVersionAvailable = false
	if spec.includesConsole() {
		state.Message = "新版本已通过真实入口、登录认证与核心接口观察期验证，升级正式完成"
	} else {
		state.Message = "新版本集群核心组件已就绪并通过接口观察期验证，升级正式完成"
	}
	_ = s.persistState(ctx, &state)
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
	_ = s.persistState(ctx, &state)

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
		_ = s.persistState(ctx, &state)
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
				_ = s.persistState(ctx, &state)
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
		_ = s.persistState(ctx, &state)
		return state
	}

	// Verify old version actually returns to Ready AND passes live entry/auth/core API verification!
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
			_ = s.persistState(ctx, &state)
			return state
		}
		select {
		case <-ctx.Done():
			state.Phase = PhaseRollbackFailed
			state.OldVersionAvailable = false
			state.Message = "回退验证被中断"
			_ = s.persistState(ctx, &state)
			return state
		case <-time.After(cfg.PollInterval):
		}
	}

	prevVersion := spec.effectivePreviousVersion()
	var checks []EndpointCheckResult
	var err error
	rbTransient := 0
	for {
		rbRemaining := deadline.Sub(s.now())
		if rbRemaining <= 0 {
			err = errors.New("回退后验证超出限定时长")
			break
		}
		rbCtx, rbCancel := context.WithTimeout(ctx, rbRemaining)
		checks, err = s.LiveVerifier.VerifyLivePlatform(rbCtx, prevVersion, true)
		rbCancel()
		state.LastEndpointChecks = checks
		if err == nil && len(checks) > 0 {
			if s.now().After(deadline) {
				err = errors.New("回退后验证超出限定时长")
				break
			}
			break
		}
		if err != nil &&
			ctx.Err() == nil &&
			isTransientObservationFailure(checks, err) &&
			rbTransient < cfg.ObservationMaxTransient &&
			s.now().Before(deadline) {
			rbTransient++
			remaining := deadline.Sub(s.now())
			if remaining <= 0 {
				break
			}
			waitDur := cfg.ObservationRetryInterval
			if waitDur > remaining {
				waitDur = remaining
			}
			select {
			case <-ctx.Done():
				err = ctx.Err()
			case <-time.After(waitDur):
				continue
			}
		}
		break
	}
	if err != nil || len(checks) == 0 {
		state.Phase = PhaseRollbackFailed
		state.OldVersionAvailable = false
		state.Message = fmt.Sprintf("旧版本组件已就绪，但真实入口/认证验证仍异常: %v", err)
		_ = s.persistState(ctx, &state)
		return state
	}

	state.Phase = PhaseRolledBack
	state.OldVersionAvailable = true
	if state.DBRollbackBlockedDueToNewWrites {
		state.Message = "新版本验证异常，平台已自动回退组件镜像并核实旧版本恢复可用（检测到新写入，未覆盖数据库）"
	} else {
		state.Message = "新版本验证异常，平台已自动退回升级前版本并核实旧版本访问与认证正常"
	}
	_ = s.persistState(ctx, &state)
	return state
}

// ProbeAuthMaterial holds ephemeral verification auth loaded exclusively from a
// mounted Kubernetes Secret file (mode 0400) — never placed in Job Env or logs.
type ProbeAuthMaterial struct {
	ProbeJWT      string `json:"probe_jwt,omitempty"`
	LoginUsername string `json:"login_username,omitempty"`
	LoginPassword string `json:"login_password,omitempty"`
}

// LoadProbeAuthFile reads ephemeral auth material from a Secret-mounted file.
func LoadProbeAuthFile(path string) (*ProbeAuthMaterial, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var mat ProbeAuthMaterial
	if err := json.Unmarshal(raw, &mat); err != nil {
		return nil, fmt.Errorf("decode probe auth material: %w", err)
	}
	return &mat, nil
}

// HTTPLiveVerifier performs strict real HTTP checks against Console general_message
// responses:
//  1. GET /console/config/info -> HTTP 200 + code=200 + data.bean.version.value matches expectedVersion
//  2. Auth/login pipeline verification (either direct POST /console/users/login with credentials
//     OR zero-config short-lived GRJWT via POST /console/update/auth-verify -> fresh JWT token;
//     during rollback to legacy 6.13.1 that lacks /console/update/auth-verify, falls back to
//     verifying authenticated GET /console/users/details with the GRJWT token)
//  3. Authenticated Core API check (GET CoreAPIHealth with Authorization: GRJWT <token>)
type HTTPLiveVerifier struct {
	HTTPClient      *http.Client
	ConsoleBase     string
	ExpectedVersion string
	ProbeJWT        string
	LoginUsername   string
	LoginPassword   string
	LoginPayload    string
	CoreAPIHealth   string
}

func parseGeneralMessageEnvelope(body []byte) (code int, bean map[string]interface{}, err error) {
	var doc map[string]interface{}
	if err := json.Unmarshal(body, &doc); err != nil {
		return 0, nil, errors.New("invalid JSON payload")
	}
	rawCode, ok := doc["code"]
	if !ok {
		return 0, nil, errors.New("missing general_message code field")
	}
	switch v := rawCode.(type) {
	case float64:
		code = int(v)
	case int:
		code = v
	default:
		return 0, nil, errors.New("non-numeric general_message code field")
	}
	if code != http.StatusOK {
		return code, nil, fmt.Errorf("business code %d != 200", code)
	}
	dataObj, ok := doc["data"].(map[string]interface{})
	if !ok || dataObj == nil {
		return code, nil, errors.New("missing general_message data object")
	}
	beanObj, _ := dataObj["bean"].(map[string]interface{})
	return code, beanObj, nil
}

func extractConsoleConfigVersion(bean map[string]interface{}) string {
	if bean == nil {
		return ""
	}
	if rawVer, ok := bean["version"]; ok {
		switch v := rawVer.(type) {
		case map[string]interface{}:
			if val, ok := v["value"].(string); ok {
				return strings.TrimSpace(val)
			}
		case string:
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func (v *HTTPLiveVerifier) VerifyLivePlatform(ctx context.Context, expectedVersion string, isRollback bool) ([]EndpointCheckResult, error) {
	hc := v.HTTPClient
	if hc == nil {
		hc = &http.Client{Timeout: 8 * time.Second}
	}
	base := strings.TrimRight(strings.TrimSpace(v.ConsoleBase), "/")
	if base == "" {
		return nil, errors.New("console base URL is required")
	}
	wantVersion := strings.TrimSpace(expectedVersion)
	if wantVersion == "" {
		wantVersion = strings.TrimSpace(v.ExpectedVersion)
	}
	if wantVersion == "" {
		return nil, errors.New("expected version is required to verify candidate identity")
	}
	wantSemver := ExtractSemver(wantVersion)
	if wantSemver == "" {
		return nil, fmt.Errorf("expected version %q does not contain a verifiable semver", wantVersion)
	}

	hasCredentials := (strings.TrimSpace(v.LoginUsername) != "" && strings.TrimSpace(v.LoginPassword) != "") ||
		strings.TrimSpace(v.LoginPayload) != ""
	hasProbeJWT := strings.TrimSpace(v.ProbeJWT) != ""
	if !hasCredentials && !hasProbeJWT {
		return nil, errors.New("verified authentication material (short-lived probe JWT or login credentials) is required")
	}
	coreURL := strings.TrimSpace(v.CoreAPIHealth)
	if coreURL == "" {
		return nil, errors.New("core API health URL is required")
	}

	results := make([]EndpointCheckResult, 0, 3)

	// 1. Real Console entry (/console/config/info) — general_message data.bean + version identity
	configURL := base + "/console/config/info"
	configRes := probeHTTP(ctx, hc, http.MethodGet, configURL, "", "", nil, func(code int, body []byte) (bool, string) {
		if code != http.StatusOK {
			return false, fmt.Sprintf("unexpected status %d", code)
		}
		_, bean, parseErr := parseGeneralMessageEnvelope(body)
		if parseErr != nil {
			return false, parseErr.Error()
		}
		if bean == nil {
			return false, "missing data.bean object"
		}
		actualVersion := extractConsoleConfigVersion(bean)
		if actualVersion == "" {
			return false, "missing data.bean.version.value"
		}
		actualSemver := ExtractSemver(actualVersion)
		if actualSemver != wantSemver {
			return false, fmt.Sprintf("version mismatch: expected %s (%s), got %s (probe may have hit wrong instance)", wantVersion, wantSemver, actualVersion)
		}
		return true, "ok (" + actualVersion + ")"
	})
	configRes.Name = "console_config"
	results = append(results, configRes)
	if !configRes.Passed {
		return results, errors.New("console config endpoint failed: " + configRes.Message)
	}

	// 2. Real authentication / login pipeline verification
	var jwtToken string
	if hasCredentials {
		loginBody, loginContentType, err := v.buildLoginRequestBody()
		if err != nil {
			return results, err
		}
		loginURL := base + "/console/users/login"
		loginRes := probeHTTP(ctx, hc, http.MethodPost, loginURL, loginBody, loginContentType, nil, func(code int, body []byte) (bool, string) {
			if code != http.StatusOK {
				return false, fmt.Sprintf("login endpoint returned HTTP %d (expected 200)", code)
			}
			_, bean, parseErr := parseGeneralMessageEnvelope(body)
			if parseErr != nil {
				return false, "login response invalid: " + parseErr.Error()
			}
			if bean == nil {
				return false, "login response missing data.bean"
			}
			tok, _ := bean["token"].(string)
			if strings.TrimSpace(tok) == "" {
				return false, "login response missing non-empty data.bean.token"
			}
			jwtToken = strings.TrimSpace(tok)
			return true, "ok"
		})
		loginRes.Name = "console_login"
		results = append(results, loginRes)
		if !loginRes.Passed {
			return results, errors.New("console login endpoint failed: " + loginRes.Message)
		}
	} else {
		// Default zero-config path: use short-lived GRJWT from mounted Secret file to verify
		// real auth + JWT signing pipeline (/console/update/auth-verify), with legacy-6.13.1
		// rollback fallback to authenticated /console/users/details.
		probeHeaders := map[string]string{
			"Authorization": "GRJWT " + strings.TrimSpace(v.ProbeJWT),
		}
		authVerifyURL := base + "/console/update/auth-verify"
		authRes := probeHTTP(ctx, hc, http.MethodPost, authVerifyURL, "", "", probeHeaders, func(code int, body []byte) (bool, string) {
			if code != http.StatusOK {
				return false, fmt.Sprintf("auth-verify returned HTTP %d", code)
			}
			_, bean, parseErr := parseGeneralMessageEnvelope(body)
			if parseErr != nil {
				return false, "auth-verify response invalid: " + parseErr.Error()
			}
			if bean == nil {
				return false, "auth-verify missing data.bean"
			}
			okFlag, _ := bean["login_pipeline_ok"].(bool)
			tok, _ := bean["token"].(string)
			if !okFlag || strings.TrimSpace(tok) == "" {
				return false, "auth-verify did not confirm login_pipeline_ok and fresh JWT token"
			}
			jwtToken = strings.TrimSpace(tok)
			return true, "ok (login pipeline verified)"
		})
		authRes.Name = "console_auth_verify"
		if !authRes.Passed && isRollback && authRes.StatusCode == http.StatusNotFound {
			// Legacy pre-upgrade Console (e.g. 6.13.1) does not expose /console/update/auth-verify;
			// verify real JWT authentication + user DB lookup against /console/users/details instead.
			detailsURL := base + "/console/users/details"
			authRes = probeHTTP(ctx, hc, http.MethodGet, detailsURL, "", "", probeHeaders, func(code int, body []byte) (bool, string) {
				if code != http.StatusOK {
					return false, fmt.Sprintf("legacy rollback auth check returned HTTP %d", code)
				}
				_, bean, parseErr := parseGeneralMessageEnvelope(body)
				if parseErr != nil || bean == nil {
					return false, "legacy rollback auth response invalid"
				}
				jwtToken = strings.TrimSpace(v.ProbeJWT)
				return true, "ok (legacy rollback JWT verified)"
			})
			authRes.Name = "console_rollback_auth"
		}
		results = append(results, authRes)
		if !authRes.Passed {
			return results, errors.New("console auth verification failed: " + authRes.Message)
		}
	}

	// 3. Real authenticated Core/Console API check with Authorization: GRJWT <token>
	coreHeaders := map[string]string{
		"Authorization": "GRJWT " + jwtToken,
	}
	coreRes := probeHTTP(ctx, hc, http.MethodGet, coreURL, "", "", coreHeaders, func(code int, body []byte) (bool, string) {
		if code != http.StatusOK {
			return false, fmt.Sprintf("core API returned HTTP %d", code)
		}
		if _, _, parseErr := parseGeneralMessageEnvelope(body); parseErr != nil {
			return false, "core API response invalid: " + parseErr.Error()
		}
		return true, "ok"
	})
	coreRes.Name = "core_api"
	results = append(results, coreRes)
	if !coreRes.Passed {
		return results, errors.New("core API endpoint failed: " + coreRes.Message)
	}

	return results, nil
}

// CoreAPILiveVerifier verifies regions without an embedded rbd-app-ui (external Console
// topology) against the cluster's rbd-api health endpoint.
type CoreAPILiveVerifier struct {
	HTTPClient *http.Client
	HealthURL  string
}

func (v *CoreAPILiveVerifier) VerifyLivePlatform(ctx context.Context, _ string, _ bool) ([]EndpointCheckResult, error) {
	hc := v.HTTPClient
	if hc == nil {
		hc = &http.Client{Timeout: 8 * time.Second}
	}
	target := strings.TrimSpace(v.HealthURL)
	if target == "" {
		return nil, errors.New("core API health URL is required")
	}
	res := probeHTTP(ctx, hc, http.MethodGet, target, "", "", nil, func(code int, body []byte) (bool, string) {
		if code != http.StatusOK {
			return false, fmt.Sprintf("rbd-api health returned HTTP %d", code)
		}
		if strings.HasSuffix(strings.TrimRight(target, "/"), "/v2/health") && len(body) > 0 {
			var doc map[string]interface{}
			if err := json.Unmarshal(body, &doc); err == nil {
				if bean, ok := doc["bean"].(map[string]interface{}); ok {
					if st, ok := bean["status"].(string); ok && strings.TrimSpace(st) != "" && st != "health" {
						return false, fmt.Sprintf("rbd-api v2 health status=%q != health", st)
					}
				}
			}
		}
		return true, "ok"
	})
	res.Name = "rbd_api_health"
	if !res.Passed {
		return []EndpointCheckResult{res}, errors.New("rbd-api health check failed: " + res.Message)
	}
	return []EndpointCheckResult{res}, nil
}

func (v *HTTPLiveVerifier) buildLoginRequestBody() (body string, contentType string, err error) {
	if strings.TrimSpace(v.LoginUsername) != "" && strings.TrimSpace(v.LoginPassword) != "" {
		form := url.Values{}
		form.Set("nick_name", v.LoginUsername)
		form.Set("password", v.LoginPassword)
		return form.Encode(), "application/x-www-form-urlencoded", nil
	}
	trimmed := strings.TrimSpace(v.LoginPayload)
	if trimmed == "" {
		return "", "", errors.New("login credentials (LoginUsername/LoginPassword or LoginPayload) are required")
	}
	if strings.HasPrefix(trimmed, "{") {
		return trimmed, "application/json", nil
	}
	return trimmed, "application/x-www-form-urlencoded", nil
}

func probeHTTP(
	ctx context.Context,
	hc *http.Client,
	method, targetURL, bodyStr, contentType string,
	headers map[string]string,
	validate func(code int, body []byte) (bool, string),
) EndpointCheckResult {
	res := EndpointCheckResult{URL: targetURL}
	var bodyReader io.Reader
	if bodyStr != "" {
		bodyReader = strings.NewReader(bodyStr)
	}
	req, err := http.NewRequestWithContext(ctx, method, targetURL, bodyReader)
	if err != nil {
		res.Message = err.Error()
		return res
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	for k, val := range headers {
		req.Header.Set(k, val)
	}
	resp, err := hc.Do(req)
	if err != nil {
		res.TransportError = true
		res.Message = err.Error()
		return res
	}
	defer resp.Body.Close()
	res.StatusCode = resp.StatusCode
	limit := maxProbeBodyBytes
	if limit <= 0 {
		limit = defaultMaxProbeBodyBytes
	}
	data, readErr := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if readErr != nil {
		res.Passed = false
		res.TransportError = true
		res.Message = fmt.Sprintf("read response body failed: %v", readErr)
		return res
	}
	if int64(len(data)) > limit {
		res.Passed = false
		res.Message = fmt.Sprintf("response body exceeded %d byte limit", limit)
		return res
	}
	res.Passed, res.Message = validate(resp.StatusCode, data)
	return res
}

// BuildCandidateVerifyJobSpec constructs a standalone Kubernetes Job that validates
// a candidate rbd-app-ui image BEFORE live components change:
//   - For SQLite (dbMode="sqlite3", default): clones /source-data/db.sqlite3 (mounted ReadOnly
//     with exact Operator PVC subPaths) into /staging/data/db.sqlite3 (failing closed if missing
//     or copy fails), verifies DATA_DIR == SQLITE_DB_PATH, runs real entrypoint.sh migrations,
//     creates an ephemeral in-clone smoke user (random in-memory password, NEVER in env or logs),
//     and verifies real HTTP /console/config/info (version match), POST /console/users/login
//     (HTTP 200 + code=200 + JWT), and authenticated GET /console/users/details & /console/update/record!
//   - For MySQL (dbMode="mysql"): runs the candidate image against an isolated EmptyDir SQLite
//     smoke database (ZERO writes to live MySQL!) to prove the candidate image pulls & matches arch,
//     boots via real entrypoint.sh, serves matching TargetVersion, and completes real HTTP login
//   - authenticated core API BEFORE live MySQL-backed Deployment rolls out with MaxUnavailable=0!
func BuildCandidateVerifyJobSpec(namespace, upgradeID, candidateImage, pvcName, expectedVersion string, dbMode ...string) *batchv1.Job {
	if pvcName == "" {
		pvcName = "rbd-app-ui-data"
	}
	mode := "sqlite3"
	if len(dbMode) > 0 && strings.EqualFold(strings.TrimSpace(dbMode[0]), "mysql") {
		mode = "mysql"
	}
	backoff := int32(0)
	ttl := int32(600)
	deadline := int64(300)

	lines := []string{
		"set -euo pipefail",
		"fail_verify() { local msg=\"$1\"; printf '%s' \"$msg\" >/dev/termination-log 2>/dev/null || true; echo \"FATAL: $msg\" >&2; exit 1; }",
		"if [ ! -d /app/ui ]; then fail_verify 'candidate image missing /app/ui directory'; fi",
		"cd /app/ui",
		"if [ -d /app/ui/py_venv/bin ]; then export PATH=\"/app/ui/py_venv/bin:$PATH\"; fi",
		"PYTHON_BIN=\"$(command -v python || command -v python3 || true)\"",
		"if [ -z \"$PYTHON_BIN\" ]; then fail_verify 'candidate image missing python interpreter'; fi",
		"if [ ! -f /app/ui/entrypoint.sh ]; then fail_verify 'candidate image missing /app/ui/entrypoint.sh'; fi",
		"mkdir -p /staging/data /staging/backups /staging/logs /staging/console_mig /staging/www_mig",
	}
	if mode == "sqlite3" {
		lines = append(lines,
			"if [ ! -f /source-data/db.sqlite3 ] || [ ! -s /source-data/db.sqlite3 ]; then fail_verify '/source-data/db.sqlite3 is missing or empty; refusing to verify against an empty DB'; fi",
			"\"$PYTHON_BIN\" - <<'PY'",
			"import os, sqlite3",
			"src_path = '/source-data/db.sqlite3'",
			"dst_path = '/staging/data/db.sqlite3'",
			"src = sqlite3.connect(f'file:{src_path}?mode=ro', uri=True, timeout=30)",
			"dst = sqlite3.connect(dst_path)",
			"try:",
			"    src.backup(dst)",
			"    dst.execute('PRAGMA journal_mode=DELETE;')",
			"    dst.commit()",
			"    chk = dst.execute('PRAGMA integrity_check;').fetchone()",
			"    if not chk or chk[0] != 'ok':",
			"        raise RuntimeError(f'staged SQLite integrity check failed: {chk}')",
			"finally:",
			"    dst.close()",
			"    src.close()",
			"if not os.path.exists(dst_path) or os.path.getsize(dst_path) <= 0:",
			"    raise RuntimeError('staged SQLite database is missing or empty after copy')",
			"PY",
			"if [ -d /source-console-migrations ]; then cp -a /source-console-migrations/. /staging/console_mig/; fi",
			"if [ -d /source-www-migrations ]; then cp -a /source-www-migrations/. /staging/www_mig/; fi",
			"rm -rf /app/ui/console/migrations /app/ui/www/migrations",
			"ln -s /staging/console_mig /app/ui/console/migrations",
			"ln -s /staging/www_mig /app/ui/www/migrations",
		)
	}

	lines = append(lines,
		"export DATA_DIR=/staging/data",
		"export SQLITE_DB_PATH=/staging/data/db.sqlite3",
		"export SQLITE_BACKUP_DIR=/staging/backups",
		"export LOG_PATH=/staging/logs",
		"export DB_TYPE=sqlite3",
		"export PORT=17070 WORKERS=1",
		"export SECRET_KEY=\"$(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo upgverify-ephemeral-secret)\"",
		"\"$PYTHON_BIN\" - <<'PY'",
		"import os, sys",
		"sys.path.insert(0, '/app/ui')",
		"os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'goodrain_web.settings')",
		"from django.conf import settings",
		"actual = os.path.realpath(str(settings.DATABASES['default']['NAME']))",
		"expected = os.path.realpath(os.environ['SQLITE_DB_PATH'])",
		"assert actual == expected, f'Django DB path mismatch: {actual} != {expected}'",
		"PY",
		"bash /app/ui/entrypoint.sh >/staging/entrypoint.log 2>&1 &",
		"ENTRYPOINT_PID=$!",
		"export ENTRYPOINT_PID",
		"trap 'kill -TERM \"$ENTRYPOINT_PID\" 2>/dev/null || true' EXIT",
		"\"$PYTHON_BIN\" - <<'PY'",
		"import json, os, re, secrets, sys, time, urllib.error, urllib.parse, urllib.request",
		"sys.path.insert(0, '/app/ui')",
		"os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'goodrain_web.settings')",
		"base = 'http://127.0.0.1:17070'",
		"expected_ver = os.environ.get('EXPECTED_UPGRADE_VERSION', '').strip()",
		"entrypoint_pid = int(os.environ.get('ENTRYPOINT_PID', '0') or '0')",
		"max_body = 4 * 1024 * 1024",
		"def fail(msg):",
		"    try:",
		"        with open('/dev/termination-log', 'w', encoding='utf-8') as fh:",
		"            fh.write(msg[:512])",
		"    except Exception:",
		"        pass",
		"    raise SystemExit('FATAL: ' + msg)",
		"def entrypoint_exited(pid):",
		"    if pid <= 0:",
		"        return False",
		"    try:",
		"        with open(f'/proc/{pid}/stat', 'r', encoding='utf-8') as fh:",
		"            stat = fh.read()",
		"        rparen = stat.rfind(')')",
		"        if rparen >= 0:",
		"            fields = stat[rparen + 2:].split()",
		"            if fields and fields[0] in ('Z', 'X', 'x'):",
		"                return True",
		"        return False",
		"    except FileNotFoundError:",
		"        return True",
		"    except Exception:",
		"        try:",
		"            os.kill(pid, 0)",
		"            return False",
		"        except ProcessLookupError:",
		"            return True",
		"        except Exception:",
		"            return False",
		"def last_entrypoint_error():",
		"    try:",
		"        with open('/staging/entrypoint.log', 'r', encoding='utf-8', errors='replace') as fh:",
		"            lines = [ln.strip() for ln in fh.readlines()[-30:] if ln.strip()]",
		"        safe = [ln for ln in lines if not any(k in ln.lower() for k in ('password', 'authorization', 'secret', 'token', 'grjwt'))]",
		"        return ' | '.join(safe[-3:])[:300]",
		"    except Exception:",
		"        return ''",
		"def read_json(req, timeout=10):",
		"    try:",
		"        with urllib.request.urlopen(req, timeout=timeout) as resp:",
		"            raw = resp.read(max_body + 1)",
		"            if len(raw) > max_body:",
		"                fail(f'response body exceeded {max_body} byte limit')",
		"            return resp.status, json.loads(raw.decode('utf-8'))",
		"    except urllib.error.HTTPError as he:",
		"        return he.code, None",
		"def semver(s):",
		"    m = re.search(r'v?(\\d+\\.\\d+\\.\\d+)', s or '')",
		"    return m.group(1) if m else ''",
		"ready = False",
		"last_err = 'not started'",
		"for _ in range(90):",
		"    if entrypoint_exited(entrypoint_pid):",
		"        detail = last_entrypoint_error()",
		"        fail('candidate entrypoint.sh exited early' + (': ' + detail if detail else ''))",
		"    try:",
		"        status, body = read_json(base + '/console/config/info', timeout=5)",
		"        if status == 200 and isinstance(body, dict) and body.get('code') == 200 and isinstance((body.get('data') or {}).get('bean'), dict):",
		"            actual_ver = str(((body['data']['bean'].get('version') or {}).get('value') or ''))",
		"            if expected_ver and semver(expected_ver) and semver(actual_ver) != semver(expected_ver):",
		"                fail(f'candidate version mismatch: expected {expected_ver}, got {actual_ver}')",
		"            ready = True",
		"            break",
		"        last_err = f'HTTP {status}'",
		"    except SystemExit:",
		"        raise",
		"    except Exception as exc:",
		"        last_err = type(exc).__name__",
		"    time.sleep(2)",
		"if not ready:",
		"    detail = last_entrypoint_error()",
		"    fail(f'candidate /console/config/info check failed: {last_err}' + (': ' + detail if detail else ''))",
		"# Seed an ephemeral smoke admin inside the DISPOSABLE isolated staging DB only (never live DB, never logged!)",
		"import django",
		"django.setup()",
		"from console.models.main import EnterpriseUserPerm",
		"from www.models.main import TenantEnterprise, Users",
		"ephemeral_user = 'upgverify_' + secrets.token_hex(4)",
		"ephemeral_pass = secrets.token_urlsafe(20)",
		"ent, _ = TenantEnterprise.objects.get_or_create(enterprise_id='upg-verify-ent', defaults={'enterprise_name': 'upg-verify', 'enterprise_alias': 'Verify', 'is_active': 1})",
		"u = Users(nick_name=ephemeral_user, email=ephemeral_user + '@verify.local', enterprise_id=ent.enterprise_id, is_active=True, sys_admin=True)",
		"u.set_password(ephemeral_pass)",
		"u.save()",
		"EnterpriseUserPerm.objects.create(user_id=u.user_id, enterprise_id=ent.enterprise_id, identity='admin', token='tok_' + secrets.token_hex(8), is_initial_enterprise_admin=True)",
		"payload = urllib.parse.urlencode({'nick_name': ephemeral_user, 'password': ephemeral_pass}).encode('utf-8')",
		"req = urllib.request.Request(base + '/console/users/login', data=payload, method='POST', headers={'Content-Type': 'application/x-www-form-urlencoded'})",
		"status, doc = read_json(req, timeout=10)",
		"token = ((doc.get('data') or {}).get('bean') or {}).get('token') if isinstance(doc, dict) else None",
		"if status != 200 or not isinstance(doc, dict) or doc.get('code') != 200 or not token:",
		"    fail(f'candidate real login failed: HTTP {status}')",
		"for path in ('/console/users/details', '/console/update/record'):",
		"    creq = urllib.request.Request(base + path, headers={'Authorization': 'GRJWT ' + token})",
		"    status, doc = read_json(creq, timeout=10)",
		"    if status != 200 or not isinstance(doc, dict) or doc.get('code') != 200:",
		"        fail(f'candidate core API {path} failed: HTTP {status}')",
		"print('candidate real login + core API verification passed')",
		"PY",
	)
	script := strings.Join(lines, "\n")

	env := []corev1.EnvVar{
		{Name: "DATA_DIR", Value: "/staging/data"},
		{Name: "SQLITE_DB_PATH", Value: "/staging/data/db.sqlite3"},
		{Name: "SQLITE_BACKUP_DIR", Value: "/staging/backups"},
		{Name: "LOG_PATH", Value: "/staging/logs"},
		{Name: "DB_TYPE", Value: "sqlite3"},
		{Name: "PORT", Value: "17070"},
		{Name: "WORKERS", Value: "1"},
	}
	if strings.TrimSpace(expectedVersion) != "" {
		env = append(env, corev1.EnvVar{Name: "EXPECTED_UPGRADE_VERSION", Value: strings.TrimSpace(expectedVersion)})
	}

	mounts := []corev1.VolumeMount{
		{Name: "staging", MountPath: "/staging"},
	}
	volumes := []corev1.Volume{
		{
			Name: "staging",
			VolumeSource: corev1.VolumeSource{
				EmptyDir: &corev1.EmptyDirVolumeSource{},
			},
		},
	}
	if mode == "sqlite3" {
		mounts = append([]corev1.VolumeMount{
			{Name: "app", MountPath: "/source-data", SubPath: "data", ReadOnly: true},
			{Name: "app", MountPath: "/source-console-migrations", SubPath: "console/migrations", ReadOnly: true},
			{Name: "app", MountPath: "/source-www-migrations", SubPath: "www/migrations", ReadOnly: true},
		}, mounts...)
		volumes = append([]corev1.Volume{
			{
				Name: "app",
				VolumeSource: corev1.VolumeSource{
					PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
						ClaimName: pvcName,
						ReadOnly:  true,
					},
				},
			},
		}, volumes...)
	}

	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      CandidateVerifyJobPrefix + sanitizeJobSuffix(upgradeID),
			Namespace: namespace,
			Labels: map[string]string{
				"app.kubernetes.io/component":  "upgrade-candidate-verifier",
				"app.kubernetes.io/managed-by": "rainbond-upgrade-supervisor",
				"rainbond.io/candidate-dbmode": mode,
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
							Name:         "candidate-verify",
							Image:        candidateImage,
							Command:      []string{"/bin/bash", "-c", script},
							Env:          env,
							VolumeMounts: mounts,
						},
					},
					Volumes: volumes,
				},
			},
		},
	}
}

// NewUpgradeID generates a collision-free upgrade run identifier using nanosecond
// timestamp plus 32 bits of cryptographic randomness so rapid retries never collide.
func NewUpgradeID() string {
	var rnd [4]byte
	if _, err := rand.Read(rnd[:]); err != nil {
		return fmt.Sprintf("upg-%d", time.Now().UTC().UnixNano())
	}
	return fmt.Sprintf("upg-%d-%s", time.Now().UTC().UnixNano(), hex.EncodeToString(rnd[:]))
}

func sanitizeJobSuffix(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "check"
	}
	var prefix strings.Builder
	for _, r := range strings.ToLower(trimmed) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			prefix.WriteRune(r)
			if prefix.Len() >= 12 {
				break
			}
		}
	}
	sum := sha256.Sum256([]byte(trimmed))
	hashHex := hex.EncodeToString(sum[:6]) // 12 lowercase hex chars
	if prefix.Len() == 0 {
		return hashHex
	}
	return prefix.String() + "-" + hashHex
}
