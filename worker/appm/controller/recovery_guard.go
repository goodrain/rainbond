package controller

import (
	"errors"

	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/pkg/recoveryguard"
	v1 "github.com/goodrain/rainbond/worker/appm/types/v1"
)

func guardRecoveryLifecycle(app v1.AppService, deployment bool) error {
	manager := db.GetManager()
	if manager == nil {
		return recoveryguard.ErrAdmissionUnavailable
	}
	database := manager.DB()
	subject, err := recoveryguard.ServiceSubject(database, app.ServiceID)
	if err != nil {
		return err
	}
	check := recoveryguard.CheckMutation
	if deployment {
		check = recoveryguard.CheckDeployment
	}
	if err := check(database, subject); err != nil {
		return err
	}
	return check(database, recoveryguard.Subject{TenantID: app.TenantID, ApplicationID: app.AppID, ServiceID: app.ServiceID})
}

func isRecoveryAdmissionError(err error) bool {
	return errors.Is(err, recoveryguard.ErrMutationBlocked) || errors.Is(err, recoveryguard.ErrDeploymentBlocked) || errors.Is(err, recoveryguard.ErrAdmissionState) || errors.Is(err, recoveryguard.ErrAdmissionUnavailable)
}
