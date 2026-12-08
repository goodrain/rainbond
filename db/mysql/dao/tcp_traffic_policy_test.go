package dao

import (
	"testing"

	"github.com/goodrain/rainbond/db/model"
)

// capability_id: rainbond.gateway.persist-tcp-traffic-policy
func TestTCPRuleTrafficPolicySurvivesLegacyReplacement(t *testing.T) {
	database := newTCPRuleTestDB(t)
	defer database.Close()
	dao := &TCPRuleDaoTmpl{DB: database}
	original := &model.TCPRule{UUID: "old-id", ServiceID: "component", ContainerPort: 9870, IP: "0.0.0.0", Port: 30005, ExternalTrafficPolicy: "Local"}
	if err := dao.AddModel(original); err != nil {
		t.Fatal(err)
	}
	for _, policy := range []string{"", "Cluster", "", "Local"} {
		incoming := &model.TCPRule{UUID: "new-id", ServiceID: "component", ContainerPort: 9870, IP: "0.0.0.0", Port: 30005, ExternalTrafficPolicy: policy}
		if err := dao.ReplaceByIPAndPort(incoming); err != nil {
			t.Fatal(err)
		}
		stored, err := dao.GetTCPRuleByPort(30005)
		if err != nil {
			t.Fatal(err)
		}
		if policy != "" {
			original.ExternalTrafficPolicy = policy
		}
		if stored.ExternalTrafficPolicy != original.ExternalTrafficPolicy {
			t.Fatalf("legacy replacement lost policy: %#v", stored)
		}
	}
	foreign := &model.TCPRule{UUID: "foreign", ServiceID: "other", ContainerPort: 9870, IP: "0.0.0.0", Port: 30005}
	if err := dao.ReplaceByIPAndPort(foreign); err != nil {
		t.Fatal(err)
	}
	stored, _ := dao.GetTCPRuleByPort(30005)
	if stored.ExternalTrafficPolicy != "" {
		t.Fatal("new owner inherited another component's policy")
	}
}
