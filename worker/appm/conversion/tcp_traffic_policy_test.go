package conversion

import (
	"testing"

	"github.com/goodrain/rainbond/db/model"
	appsv1 "github.com/goodrain/rainbond/worker/appm/types/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// capability_id: rainbond.gateway.restore-tcp-traffic-policy
func TestNodePortServiceRestoresSavedTrafficPolicy(t *testing.T) {
	app := &appsv1.AppService{AppServiceBase: appsv1.AppServiceBase{ServiceID: "component", ServiceAlias: "example"}}
	app.SetTenant(&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "default"}})
	builder := &AppServiceBuild{service: &model.TenantServices{}, appService: app}
	port := &model.TenantServicesPort{ContainerPort: 9870}
	for _, policy := range []string{"Local", "Cluster"} {
		rule := &model.TCPRule{Port: 30005, ContainerPort: 9870, ExternalTrafficPolicy: policy}
		svc := builder.nodePortService(app, port, rule)
		if string(svc.Spec.ExternalTrafficPolicy) != policy {
			t.Fatalf("restored %s as %s", policy, svc.Spec.ExternalTrafficPolicy)
		}
		if svc.Spec.Type != corev1.ServiceTypeNodePort || svc.Spec.Ports[0].NodePort != 30005 {
			t.Fatalf("mapping changed: %#v", svc.Spec)
		}
	}
}
