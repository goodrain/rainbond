package middleware

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/goodrain/rainbond/pkg/recoveryguard"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/jinzhu/gorm"
)

var errRecoveryRequest = errors.New("invalid recovery admission request")

// checkRecoveryRequest runs before handlers/events and preserves their body.
// Only structural identity fields are inspected; configuration values are opaque.
func checkRecoveryRequest(database *gorm.DB, r *http.Request, subject recoveryguard.Subject) error {
	if r.Method == http.MethodGet || r.Method == http.MethodHead || r.Method == http.MethodOptions {
		return nil
	}
	deployment := false
	for _, action := range []string{"build", "start", "restart", "upgrade", "rollback", "un_pause", "horizontal", "vertical", "install"} {
		if strings.HasSuffix(strings.TrimRight(r.URL.Path, "/"), "/"+action) {
			deployment = true
		}
	}
	refs := recoveryRequestRefs{services: map[string]bool{}, applications: map[string]bool{}}
	contentType := strings.ToLower(r.Header.Get("Content-Type"))
	if r.Body != nil && (contentType == "" || strings.Contains(contentType, "json")) {
		const maxBody = 32 << 20
		original := r.Body
		data, err := io.ReadAll(io.LimitReader(original, maxBody+1))
		r.Body = recoveryReplayBody{Reader: io.MultiReader(bytes.NewReader(data), original), Closer: original}
		if err != nil || len(data) > maxBody {
			return errRecoveryRequest
		}
		trimmed := bytes.TrimSpace(data)
		if len(trimmed) > 0 && (strings.Contains(contentType, "json") || trimmed[0] == '{' || trimmed[0] == '[') {
			var payload interface{}
			decoder := json.NewDecoder(bytes.NewReader(data))
			decoder.UseNumber()
			if err := decoder.Decode(&payload); err != nil {
				return errRecoveryRequest
			}
			collectRecoveryRefs(payload, &refs)
			if root, ok := payload.(map[string]interface{}); ok {
				if op, _ := root["operation"].(string); op == "start" || op == "build" || op == "upgrade" {
					deployment = true
				}
			}
		}
	}
	check := recoveryguard.CheckMutation
	if deployment {
		check = recoveryguard.CheckDeployment
	}
	if err := check(database, subject); err != nil {
		return err
	}
	tenantPath := strings.Trim(strings.TrimPrefix(r.URL.Path, "/v2/tenants/"), "/")
	if r.Method == http.MethodDelete && strings.HasPrefix(r.URL.Path, "/v2/tenants/") && !strings.Contains(tenantPath, "/") {
		if err := recoveryguard.CheckTenantMutation(database, subject.TenantID); err != nil {
			return err
		}
	}
	for serviceID := range refs.services {
		current, err := recoveryguard.ServiceSubject(database, serviceID)
		if err != nil {
			return err
		}
		if current.TenantID != "" && subject.TenantID != "" && current.TenantID != subject.TenantID {
			return recoveryguard.ErrAdmissionState
		}
		if err := check(database, current); err != nil {
			return err
		}
	}
	for appID := range refs.applications {
		if err := check(database, recoveryguard.Subject{TenantID: subject.TenantID, ApplicationID: appID}); err != nil {
			return err
		}
	}
	return nil
}

type recoveryRequestRefs struct{ services, applications map[string]bool }

type recoveryReplayBody struct {
	io.Reader
	io.Closer
}

func collectRecoveryRefs(value interface{}, refs *recoveryRequestRefs) {
	switch node := value.(type) {
	case []interface{}:
		for _, item := range node {
			collectRecoveryRefs(item, refs)
		}
	case map[string]interface{}:
		for key, item := range node {
			switch key {
			case "service_id", "component_id", "dep_service_id":
				if id, ok := item.(string); ok && id != "" {
					refs.services[id] = true
				}
			case "app_id", "application_id":
				if id, ok := item.(string); ok && id != "" {
					refs.applications[id] = true
				}
			case "service_ids", "component_ids":
				if ids, ok := item.([]interface{}); ok {
					for _, v := range ids {
						if id, ok := v.(string); ok && id != "" {
							refs.services[id] = true
						}
					}
				}
			case "build_infos", "start_infos", "stop_infos", "upgrade_infos", "components", "component_base", "services":
				collectRecoveryRefs(item, refs)
			}
		}
	}
}

func writeRecoveryAdmissionError(w http.ResponseWriter, r *http.Request, err error) {
	status := http.StatusConflict
	if errors.Is(err, recoveryguard.ErrAdmissionUnavailable) || errors.Is(err, recoveryguard.ErrAdmissionState) {
		status = http.StatusServiceUnavailable
	}
	if errors.Is(err, errRecoveryRequest) {
		status = http.StatusBadRequest
	}
	httputil.ReturnError(r, w, status, err.Error())
}
