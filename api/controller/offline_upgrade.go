package controller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/cmd"
	"github.com/goodrain/rainbond/pkg/component/k8s"
	"github.com/goodrain/rainbond/pkg/offlineupgrade"
	"github.com/goodrain/rainbond/util/cnbruntime"
	httputil "github.com/goodrain/rainbond/util/http"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
)

// OfflineUpgradeRoutes keeps administrator package operations outside team-scoped uploads.
func OfflineUpgradeRoutes() chi.Router {
	r := chi.NewRouter()
	r.Get("/packages", offlinePackages)
	r.Post("/packages", offlineCreatePackage)
	r.Get("/packages/{package_id}", offlineGetPackage)
	r.Put("/packages/{package_id}/content", offlineUploadContent)
	r.Post("/packages/{package_id}/complete", offlineCompletePackage)
	r.Post("/packages/{package_id}/plans", offlineCreatePlan)
	r.Get("/operations", offlineOperations)
	r.Post("/operations", offlineCreateOperation)
	r.Get("/operations/{operation_id}", offlineGetOperation)
	r.Get("/operations/{operation_id}/logs", offlineOperationLogs)
	r.Post("/operations/{operation_id}/retry", offlineRetryOperation)
	r.Get("/build-environments", offlineEnvironments)
	r.Post("/build-environments/{environment_id}/plans", offlineEnvironmentPlan)
	return r
}
func offlineService() (*offlineupgrade.Service, error) {
	k := k8s.Default()
	if k == nil || k.Clientset == nil || k.DynamicClient == nil {
		return nil, offlineupgrade.ErrUnavailable
	}
	cfg := offlineupgrade.ConfigFromEnvironment()
	if cfg.Claim == "" {
		return nil, fmt.Errorf("%w: configure OFFLINE_UPGRADE_PVC and its persistent API mount", offlineupgrade.ErrUnavailable)
	}
	if cfg.PlatformVersion == "" {
		cfg.PlatformVersion = cmd.GetVersion()
	}
	s := offlineupgrade.NewService(k.Clientset, k.DynamicClient, cfg)
	s.RESTConfig = k.RestConfig
	s.CoordinationClient = k.K8sClient
	return s, nil
}

var offlineServiceFactory = offlineService

func offlineEnsureBaseline(ctx context.Context, s *offlineupgrade.Service) error {
	active, _, err := s.Snapshots.Active(ctx)
	if errors.Is(err, cnbruntime.ErrInitialActivationPending) {
		store, ok := s.Snapshots.(interface {
			EnsureBootstrap(context.Context, *cnbruntime.Bootstrap, string) (*cnbruntime.Snapshot, string, error)
		})
		if !ok {
			return offlineupgrade.ErrUnavailable
		}
		_, _, recoverErr := store.EnsureBootstrap(ctx, nil, "*")
		return recoverErr
	}
	if err != nil {
		return err
	}
	if active != nil {
		return nil
	}
	bootstrap, err := handler.CaptureCNBBootstrap(ctx)
	if err != nil {
		return fmt.Errorf("capture current build environment before upgrading: %w", err)
	}
	store, ok := s.Snapshots.(interface {
		EnsureBootstrap(context.Context, *cnbruntime.Bootstrap, string) (*cnbruntime.Snapshot, string, error)
	})
	if !ok {
		return offlineupgrade.ErrUnavailable
	}
	// A captured baseline is governed by the existing v1 build contract. Target
	// packages must separately carry a trusted declaration of that same protocol.
	_, _, err = store.EnsureBootstrap(ctx, bootstrap, "*")
	return err
}

func offlineReply(w http.ResponseWriter, r *http.Request, value interface{}, err error) {
	if err == nil {
		httputil.ReturnSuccess(r, w, value)
		return
	}
	code := http.StatusUnprocessableEntity
	switch {
	case errors.Is(err, offlineupgrade.ErrInvalid):
		code = http.StatusBadRequest
	case errors.Is(err, offlineupgrade.ErrConflict), apierrors.IsConflict(err):
		code = http.StatusConflict
	case errors.Is(err, offlineupgrade.ErrUnavailable):
		code = http.StatusServiceUnavailable
	case apierrors.IsNotFound(err):
		code = http.StatusNotFound
	}
	httputil.ReturnError(r, w, code, err.Error())
}
func offlineAccepted(w http.ResponseWriter, r *http.Request, value interface{}, err error) {
	if err != nil {
		offlineReply(w, r, nil, err)
		return
	}
	httputil.Return(r, w, http.StatusAccepted, httputil.ResponseBody{Bean: value})
}
func offlineDecode(w http.ResponseWriter, r *http.Request, v interface{}) bool {
	r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(v); err != nil {
		offlineReply(w, r, nil, offlineupgrade.ErrInvalid)
		return false
	}
	return true
}
func offlinePackages(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.ListPackages(r.Context())
	offlineReply(w, r, v, e)
}
func offlineCreatePackage(w http.ResponseWriter, r *http.Request) {
	var input offlineupgrade.CreatePackageRequest
	if !offlineDecode(w, r, &input) {
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.CreatePackage(r.Context(), input)
	offlineReply(w, r, v, e)
}
func offlineGetPackage(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.GetPackage(r.Context(), chi.URLParam(r, "package_id"))
	offlineReply(w, r, v, e)
}
func offlineUploadContent(w http.ResponseWriter, r *http.Request) {
	offset, e := strconv.ParseInt(r.Header.Get("Upload-Offset"), 10, 64)
	if e != nil || r.ContentLength < 1 || r.ContentLength > offlineupgrade.MaxChunkBytes {
		offlineReply(w, r, nil, offlineupgrade.ErrInvalid)
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, offlineupgrade.MaxChunkBytes)
	v, e := s.Upload(r.Context(), chi.URLParam(r, "package_id"), offset, r.ContentLength, r.Body)
	offlineReply(w, r, v, e)
}
func offlineCompletePackage(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.Complete(r.Context(), chi.URLParam(r, "package_id"))
	offlineAccepted(w, r, v, e)
}
func offlineCreatePlan(w http.ResponseWriter, r *http.Request) {
	var input struct {
		Action       string                       `json:"action"`
		RuntimeUsage *offlineupgrade.RuntimeUsage `json:"runtime_usage,omitempty"`
	}
	if !offlineDecode(w, r, &input) {
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	if e = offlineEnsureBaseline(r.Context(), s); e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.CreatePlanWithUsage(r.Context(), chi.URLParam(r, "package_id"), input.Action, input.RuntimeUsage)
	offlineReply(w, r, v, e)
}
func offlineCreateOperation(w http.ResponseWriter, r *http.Request) {
	var input struct {
		PlanID       string                       `json:"plan_id"`
		RuntimeUsage *offlineupgrade.RuntimeUsage `json:"runtime_usage,omitempty"`
	}
	if !offlineDecode(w, r, &input) {
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.CreateOperationWithUsage(r.Context(), input.PlanID, r.Header.Get("Idempotency-Key"), input.RuntimeUsage)
	if e == nil {
		httputil.Return(r, w, http.StatusAccepted, httputil.ResponseBody{Bean: v})
		return
	}
	offlineReply(w, r, nil, e)
}
func offlineOperations(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.ListOperations(r.Context())
	offlineReply(w, r, v, e)
}
func offlineGetOperation(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.GetOperation(r.Context(), chi.URLParam(r, "operation_id"))
	offlineReply(w, r, v, e)
}
func offlineOperationLogs(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.Logs(r.Context(), chi.URLParam(r, "operation_id"))
	offlineReply(w, r, map[string]string{"text": v}, e)
}
func offlineRetryOperation(w http.ResponseWriter, r *http.Request) {
	var input struct {
		RuntimeUsage *offlineupgrade.RuntimeUsage `json:"runtime_usage,omitempty"`
	}
	if !offlineDecode(w, r, &input) {
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.RetryWithUsage(r.Context(), chi.URLParam(r, "operation_id"), input.RuntimeUsage)
	offlineAccepted(w, r, v, e)
}
func offlineEnvironments(w http.ResponseWriter, r *http.Request) {
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.Environments(r.Context())
	offlineReply(w, r, v, e)
}
func offlineEnvironmentPlan(w http.ResponseWriter, r *http.Request) {
	var input struct {
		RuntimeUsage *offlineupgrade.RuntimeUsage `json:"runtime_usage,omitempty"`
	}
	if !offlineDecode(w, r, &input) {
		return
	}
	s, e := offlineServiceFactory()
	if e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	if e = offlineEnsureBaseline(r.Context(), s); e != nil {
		offlineReply(w, r, nil, e)
		return
	}
	v, e := s.EnvironmentPlanWithUsage(r.Context(), chi.URLParam(r, "environment_id"), input.RuntimeUsage)
	offlineReply(w, r, v, e)
}
