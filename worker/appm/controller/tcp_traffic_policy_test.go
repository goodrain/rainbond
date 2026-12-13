package controller

import (
	"context"
	"testing"

	"github.com/goodrain/rainbond/db"
	dbdao "github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sfake "k8s.io/client-go/kubernetes/fake"
)

type policyManager struct {
	db.Manager
	rules *policyDAO
}

func (m policyManager) TCPRuleDao() dbdao.TCPRuleDao { return m.rules }

type policyDAO struct {
	dbdao.TCPRuleDao
	policy string
}

func (d *policyDAO) ListByIPAndPort(string, int) ([]*model.TCPRule, error) {
	return []*model.TCPRule{{ServiceID: "component", ContainerPort: 8080, Port: 30005, ExternalTrafficPolicy: d.policy}}, nil
}

// capability_id: rainbond.gateway.restore-tcp-traffic-policy
func TestNodePortLifecycleUsesLatestPolicy(t *testing.T) {
	rules := &policyDAO{policy: "Local"}
	db.SetTestManager(policyManager{rules: rules})
	defer db.SetTestManager(nil)
	client := k8sfake.NewSimpleClientset()
	desired := generatedService("example-30005", "component")
	desired.Labels["tcp"] = "true"
	desired.Labels["outer"] = "true"
	desired.Spec.Type = corev1.ServiceTypeNodePort
	desired.Spec.Ports[0].NodePort = 30005
	for _, policy := range []string{"Local", "Cluster", "Local"} {
		rules.policy = policy
		desired.Spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyCluster
		if err := CreateKubeService(client, "default", desired); err != nil {
			t.Fatal(err)
		}
		actual, err := client.CoreV1().Services("default").Get(context.Background(), desired.Name, metav1.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if string(actual.Spec.ExternalTrafficPolicy) != policy {
			t.Fatalf("stale model overrode %s: %s", policy, actual.Spec.ExternalTrafficPolicy)
		}
	}
	if err := client.CoreV1().Services("default").Delete(context.Background(), desired.Name, metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	desired.Spec.ExternalTrafficPolicy = corev1.ServiceExternalTrafficPolicyCluster
	if err := CreateKubeService(client, "default", desired); err != nil {
		t.Fatal(err)
	}
	actual, _ := client.CoreV1().Services("default").Get(context.Background(), desired.Name, metav1.GetOptions{})
	if actual.Spec.ExternalTrafficPolicy != corev1.ServiceExternalTrafficPolicyLocal {
		t.Fatal("recreated service lost saved Local policy")
	}
}
