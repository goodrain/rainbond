package handler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	operator "github.com/goodrain/rainbond-operator/api/v1alpha1"
	"github.com/goodrain/rainbond/api/model"
	"github.com/stretchr/testify/require"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	runtimeclient "sigs.k8s.io/controller-runtime/pkg/client"
	runtimefake "sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type upgradePlanningFixture struct {
	crs               map[types.NamespacedName]*operator.RbdComponent
	objects           map[string]interface{}
	pods              map[string][]corev1.Pod
	failPath          string
	malformedPath     string
	plainNotFoundPath string
	crFailureName     string
	crFailure         error
	mutateCR          func(*operator.RbdComponent)
	notFoundPath      string
	notFoundDetails   *metav1.StatusDetails
	paths             []string
	mu                sync.Mutex
}

func planningWorkloadPath(namespace, name string) string {
	resource := "deployments"
	if name == ComponentRBDChaos {
		resource = "daemonsets"
	}
	return "/apis/apps/v1/namespaces/" + namespace + "/" + resource + "/" + name
}

func newUpgradePlanningFixture() *upgradePlanningFixture {
	return &upgradePlanningFixture{crs: map[types.NamespacedName]*operator.RbdComponent{}, objects: map[string]interface{}{}, pods: map[string][]corev1.Pod{}}
}

func (f *upgradePlanningFixture) addComponent(namespace, name string) {
	image := "registry.local/" + name + ":v6.12.0"
	uid := types.UID(namespace + "-" + name)
	f.crs[types.NamespacedName{Namespace: namespace, Name: name}] = &operator.RbdComponent{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: uid + "-cr"}, Spec: operator.RbdComponentSpec{Image: image}}
	selector := &metav1.LabelSelector{MatchLabels: map[string]string{"component": name}}
	template := corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: name, Image: image}}}}
	owner := upgradeOwner("DaemonSet", name, string(uid))
	if name == ComponentRBDChaos {
		f.objects[planningWorkloadPath(namespace, name)] = &appsv1.DaemonSet{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: uid, Generation: 2}, Spec: appsv1.DaemonSetSpec{Selector: selector, Template: template}, Status: appsv1.DaemonSetStatus{ObservedGeneration: 2, CurrentNumberScheduled: 1, DesiredNumberScheduled: 1, UpdatedNumberScheduled: 1, NumberAvailable: 1, NumberReady: 1}}
	} else {
		replicas := int32(1)
		f.objects[planningWorkloadPath(namespace, name)] = &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, UID: uid, Generation: 2}, Spec: appsv1.DeploymentSpec{Replicas: &replicas, Selector: selector, Template: template}, Status: appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 1, UpdatedReplicas: 1, AvailableReplicas: 1, ReadyReplicas: 1}}
		rsName := name + "-new"
		rsUID := uid + "-rs"
		f.objects["/apis/apps/v1/namespaces/"+namespace+"/replicasets/"+rsName] = &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: rsName, Namespace: namespace, UID: rsUID, OwnerReferences: []metav1.OwnerReference{upgradeOwner("Deployment", name, string(uid))}}}
		owner = upgradeOwner("ReplicaSet", rsName, string(rsUID))
	}
	f.pods[namespace] = append(f.pods[namespace], corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name + "-pod", Namespace: namespace, UID: uid + "-pod", Labels: map[string]string{"component": name}, OwnerReferences: []metav1.OwnerReference{owner}}, Spec: template.Spec, Status: corev1.PodStatus{Phase: corev1.PodRunning, Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}, ContainerStatuses: []corev1.ContainerStatus{{Name: name, Image: image, ImageID: "containerd://sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", ContainerID: "containerd://dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd", Ready: true, State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{}}}}}})
}

func (f *upgradePlanningFixture) addInstallation(namespace string, ui bool) {
	for _, name := range []string{ComponentRBDAPI, ComponentRBDWorker, ComponentRBDChaos, ComponentRBDAPPUI} {
		if name != ComponentRBDAPPUI || ui {
			f.addComponent(namespace, name)
		}
	}
}

type planningReadClient struct {
	runtimeclient.Client
	fixture *upgradePlanningFixture
}

func (c planningReadClient) Get(ctx context.Context, key runtimeclient.ObjectKey, obj runtimeclient.Object, opts ...runtimeclient.GetOption) error {
	c.fixture.mu.Lock()
	c.fixture.paths = append(c.fixture.paths, "CR/"+key.Namespace+"/"+key.Name)
	c.fixture.mu.Unlock()
	if key.Name == c.fixture.crFailureName {
		return c.fixture.crFailure
	}
	err := c.Client.Get(ctx, key, obj, opts...)
	if err == nil && c.fixture.mutateCR != nil {
		c.fixture.mutateCR(obj.(*operator.RbdComponent))
	}
	return err
}

func (f *upgradePlanningFixture) action(t *testing.T, namespace string) *clusterAction {
	t.Helper()
	scheme := runtime.NewScheme()
	require.NoError(t, operator.AddToScheme(scheme))
	crs := []runtimeclient.Object{}
	for _, cr := range f.crs {
		crs = append(crs, cr)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		f.mu.Lock()
		f.paths = append(f.paths, r.URL.Path)
		f.mu.Unlock()
		if r.Method != http.MethodGet {
			t.Errorf("planning mutated Kubernetes: %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		if r.URL.Path == f.plainNotFoundPath {
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte("404 page not found\n"))
			return
		}
		if r.URL.Path == f.malformedPath {
			_, _ = w.Write([]byte("{"))
			return
		}
		if r.URL.Path == f.failPath {
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: "Failure", Reason: metav1.StatusReasonForbidden, Message: "read forbidden", Code: 403})
			return
		}
		if r.URL.Path == f.notFoundPath {
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: "Failure", Reason: metav1.StatusReasonNotFound, Message: "unsupported endpoint", Code: 404, Details: f.notFoundDetails})
			return
		}
		if object, ok := f.objects[r.URL.Path]; ok {
			_ = json.NewEncoder(w).Encode(object)
			return
		}
		for ns, pods := range f.pods {
			if r.URL.Path == "/api/v1/namespaces/"+ns+"/pods" {
				selector, err := labels.Parse(r.URL.Query().Get("labelSelector"))
				if err != nil {
					t.Error(err)
				}
				list := corev1.PodList{Items: []corev1.Pod{}}
				for _, pod := range pods {
					if selector.Matches(labels.Set(pod.Labels)) {
						list.Items = append(list.Items, pod)
					}
				}
				_ = json.NewEncoder(w).Encode(list)
				return
			}
		}
		parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
		details := &metav1.StatusDetails{Group: "apps", Kind: parts[len(parts)-2], Name: parts[len(parts)-1]}
		w.WriteHeader(http.StatusNotFound)
		_ = json.NewEncoder(w).Encode(metav1.Status{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Status"}, Status: "Failure", Reason: metav1.StatusReasonNotFound, Message: "named object not found", Code: 404, Details: details})
	}))
	t.Cleanup(server.Close)
	clientset, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	require.NoError(t, err)
	return &clusterAction{namespace: namespace, clientset: clientset, client: planningReadClient{Client: runtimefake.NewClientBuilder().WithScheme(scheme).WithObjects(crs...).Build(), fixture: f}}
}

func planningByName(t *testing.T, plan *model.UpgradeTargetPlanning) map[string]model.UpgradePlanningComponent {
	t.Helper()
	result := map[string]model.UpgradePlanningComponent{}
	for _, component := range plan.Components {
		_, duplicate := result[component.Name]
		require.False(t, duplicate)
		result[component.Name] = component
	}
	return result
}

// capability_id: rainbond.upgrade.current-target-planning
func TestUpgradeTargetPlanningUsesConfiguredNamespaceAndCurrentImages(t *testing.T) {
	t.Setenv("RBD_NAMESPACE", "rbd-system")
	f := newUpgradePlanningFixture()
	f.addInstallation("rbd-system", true)
	f.addInstallation("custom-system", false)
	plan, err := f.action(t, "custom-system").GetUpgradeTargetPlanning(context.Background(), map[string]string{ComponentRBDAPI: "registry.local/rbd-api:v6.13.0"})
	require.NoError(t, err)
	require.Equal(t, 1, plan.ProtocolVersion)
	require.Equal(t, "custom-system", plan.Namespace)
	require.Len(t, plan.Components, 4)
	components := planningByName(t, plan)
	for _, name := range []string{ComponentRBDAPI, ComponentRBDWorker, ComponentRBDChaos} {
		require.Equal(t, model.UpgradePlanningComponent{Name: name, CRPresent: true, WorkloadPresent: true, Ready: true}, components[name])
	}
	require.Equal(t, model.UpgradePlanningComponent{Name: ComponentRBDAPPUI}, components[ComponentRBDAPPUI])
	for _, path := range f.paths {
		require.NotContains(t, path, "rbd-system", "queried another installation")
	}
}

// capability_id: rainbond.upgrade.current-target-planning
func TestUpgradeTargetPlanningReportsPresenceAndReadinessSeparately(t *testing.T) {
	for _, test := range []struct {
		name                string
		mutate              func(*upgradePlanningFixture)
		cr, workload, ready bool
	}{
		{name: "installed ready", cr: true, workload: true, ready: true},
		{name: "both absent", mutate: func(f *upgradePlanningFixture) {
			delete(f.crs, types.NamespacedName{Namespace: "rbd-system", Name: ComponentRBDAPPUI})
			delete(f.objects, planningWorkloadPath("rbd-system", ComponentRBDAPPUI))
		}},
		{name: "CR exists workload missing", mutate: func(f *upgradePlanningFixture) {
			delete(f.objects, planningWorkloadPath("rbd-system", ComponentRBDAPPUI))
		}, cr: true},
		{name: "workload exists CR missing", mutate: func(f *upgradePlanningFixture) {
			delete(f.crs, types.NamespacedName{Namespace: "rbd-system", Name: ComponentRBDAPPUI})
		}, workload: true},
		{name: "deleting CR is installed but not ready", mutate: func(f *upgradePlanningFixture) {
			cr := f.crs[types.NamespacedName{Namespace: "rbd-system", Name: ComponentRBDAPPUI}]
			now := metav1.Now()
			cr.DeletionTimestamp = &now
			cr.Finalizers = []string{"test"}
		}, cr: true, workload: true},
		{name: "zero replicas is installed", mutate: func(f *upgradePlanningFixture) {
			deployment := f.objects[planningWorkloadPath("rbd-system", ComponentRBDAPPUI)].(*appsv1.Deployment)
			*deployment.Spec.Replicas = 0
		}, cr: true, workload: true},
		{name: "crashloop is installed", mutate: func(f *upgradePlanningFixture) {
			for i := range f.pods["rbd-system"] {
				if f.pods["rbd-system"][i].Spec.Containers[0].Name == ComponentRBDAPPUI {
					f.pods["rbd-system"][i].Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}}
				}
			}
		}, cr: true, workload: true},
		{name: "controller has not observed generation", mutate: func(f *upgradePlanningFixture) {
			f.objects[planningWorkloadPath("rbd-system", ComponentRBDAPPUI)].(*appsv1.Deployment).Status.ObservedGeneration = 1
		}, cr: true, workload: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newUpgradePlanningFixture()
			f.addInstallation("rbd-system", true)
			if test.mutate != nil {
				test.mutate(f)
			}
			plan, err := f.action(t, "rbd-system").GetUpgradeTargetPlanning(context.Background(), nil)
			require.NoError(t, err)
			ui := planningByName(t, plan)[ComponentRBDAPPUI]
			require.Equal(t, test.cr, ui.CRPresent)
			require.Equal(t, test.workload, ui.WorkloadPresent)
			require.Equal(t, test.ready, ui.Ready)
		})
	}
	for _, name := range []string{ComponentRBDAPI, ComponentRBDWorker, ComponentRBDChaos} {
		t.Run("required missing "+name, func(t *testing.T) {
			f := newUpgradePlanningFixture()
			f.addInstallation("rbd-system", false)
			delete(f.crs, types.NamespacedName{Namespace: "rbd-system", Name: name})
			delete(f.objects, planningWorkloadPath("rbd-system", name))
			plan, err := f.action(t, "rbd-system").GetUpgradeTargetPlanning(context.Background(), nil)
			require.NoError(t, err)
			require.Equal(t, model.UpgradePlanningComponent{Name: name}, planningByName(t, plan)[name])
		})
	}
}

// capability_id: rainbond.upgrade.current-target-planning
func TestUpgradeTargetPlanningFailsOnUnknownObservation(t *testing.T) {
	for _, test := range []struct {
		name   string
		mutate func(*upgradePlanningFixture, *clusterAction)
	}{
		{name: "CR forbidden", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = apierrors.NewForbidden(schema.GroupResource{Resource: "rbdcomponents"}, ComponentRBDAPPUI, errors.New("denied"))
		}},
		{name: "CR timeout", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = context.DeadlineExceeded
		}},
		{name: "CR discovery failure", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = &meta.NoKindMatchError{GroupKind: schema.GroupKind{Group: "rainbond.io", Kind: "RbdComponent"}}
		}},
		{name: "workload forbidden", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.failPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
		}},
		{name: "readiness Pod lookup forbidden", mutate: func(f *upgradePlanningFixture, _ *clusterAction) { f.failPath = "/api/v1/namespaces/rbd-system/pods" }},
		{name: "malformed workload response", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.malformedPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
		}},
		{name: "malformed workload identity", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.objects[planningWorkloadPath("rbd-system", ComponentRBDAPPUI)] = &appsv1.Deployment{}
		}},
		{name: "malformed CR identity", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.mutateCR = func(cr *operator.RbdComponent) { cr.Name = "" }
		}},
		{name: "invalid current CR image", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.mutateCR = func(cr *operator.RbdComponent) { cr.Spec.Image = "" }
		}},
		{name: "DaemonSet forbidden", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.failPath = planningWorkloadPath("rbd-system", ComponentRBDChaos)
		}},
		{name: "CR endpoint 404 has no object proof", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = &apierrors.StatusError{ErrStatus: metav1.Status{Reason: metav1.StatusReasonNotFound, Code: 404}}
		}},
		{name: "CRD 404 is not CR absence", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = apierrors.NewNotFound(schema.GroupResource{Group: "apiextensions.k8s.io", Resource: "customresourcedefinitions"}, "rbdcomponents.rainbond.io")
		}},
		{name: "wrong CR name is not absence", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.crFailureName = ComponentRBDAPPUI
			f.crFailure = apierrors.NewNotFound(schema.GroupResource{Group: "rainbond.io", Resource: "rbdcomponents"}, "other-component")
		}},
		{name: "workload endpoint 404 has no object proof", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.notFoundPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
		}},
		{name: "wrong workload resource is not absence", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.notFoundPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
			f.notFoundDetails = &metav1.StatusDetails{Group: "apps", Kind: "statefulsets", Name: ComponentRBDAPPUI}
		}},
		{name: "wrong workload name is not absence", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.notFoundPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
			f.notFoundDetails = &metav1.StatusDetails{Group: "apps", Kind: "deployments", Name: "other-component"}
		}},
		{name: "DaemonSet endpoint 404 has no object proof", mutate: func(f *upgradePlanningFixture, _ *clusterAction) {
			f.notFoundPath = planningWorkloadPath("rbd-system", ComponentRBDChaos)
		}},
		{name: "nil CR client", mutate: func(_ *upgradePlanningFixture, c *clusterAction) { c.client = nil }},
		{name: "nil workload client", mutate: func(_ *upgradePlanningFixture, c *clusterAction) { c.clientset = nil }},
		{name: "empty configured namespace", mutate: func(_ *upgradePlanningFixture, c *clusterAction) { c.namespace = "" }},
		{name: "invalid configured namespace", mutate: func(_ *upgradePlanningFixture, c *clusterAction) { c.namespace = "wrong/namespace" }},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newUpgradePlanningFixture()
			f.addInstallation("rbd-system", true)
			action := f.action(t, "rbd-system")
			test.mutate(f, action)
			plan, err := action.GetUpgradeTargetPlanning(context.Background(), nil)
			require.Error(t, err)
			require.Nil(t, plan, "unknown observation was returned as absence")
		})
	}
}

// capability_id: rainbond.upgrade.current-target-planning
func TestUpgradeTargetPlanningAdditionalTargets(t *testing.T) {
	f := newUpgradePlanningFixture()
	f.addInstallation("rbd-system", false)
	f.addComponent("rbd-system", ComponentRBDMQ)
	action := f.action(t, "rbd-system")
	plan, err := action.GetUpgradeTargetPlanning(context.Background(), map[string]string{ComponentRBDMQ: "registry.local/rbd-mq:v6.13.0"})
	require.NoError(t, err)
	require.Len(t, plan.Components, 5)
	require.True(t, planningByName(t, plan)[ComponentRBDMQ].Ready)
	for _, name := range []string{ComponentRainbondOperator, "unsupported"} {
		plan, err := action.GetUpgradeTargetPlanning(context.Background(), map[string]string{name: "registry.local/target:v1"})
		require.Error(t, err)
		require.Nil(t, plan)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	plan, err = action.GetUpgradeTargetPlanning(ctx, nil)
	require.ErrorIs(t, err, context.Canceled)
	require.Nil(t, plan)
}

// capability_id: rainbond.upgrade.current-target-planning
func TestUpgradePlanningNotFoundRequiresNamedResourceEvidence(t *testing.T) {
	resource := schema.GroupResource{Group: "rainbond.io", Resource: "rbdcomponents"}
	named := apierrors.NewNotFound(resource, ComponentRBDAPPUI)
	require.True(t, planningObjectNotFound(named, resource, ComponentRBDAPPUI))
	require.True(t, planningObjectNotFound(fmt.Errorf("wrapped: %w", named), resource, ComponentRBDAPPUI))
	require.False(t, planningObjectNotFound(errors.New("rbdcomponents rbd-app-ui not found"), resource, ComponentRBDAPPUI))
	require.False(t, planningObjectNotFound(apierrors.NewNotFound(schema.GroupResource{Group: "wrong.io", Resource: "rbdcomponents"}, ComponentRBDAPPUI), resource, ComponentRBDAPPUI))
	// client-go fills requested object details even for a plain proxy/CRD-path
	// 404. Those synthesized details must not be accepted as absence proof.
	generic := apierrors.NewGenericServerResponse(http.StatusNotFound, http.MethodGet, resource, ComponentRBDAPPUI, "404 page not found", 0, true)
	require.True(t, apierrors.IsNotFound(generic))
	require.Equal(t, resource.Group, generic.ErrStatus.Details.Group)
	require.Equal(t, resource.Resource, generic.ErrStatus.Details.Kind)
	require.Equal(t, ComponentRBDAPPUI, generic.ErrStatus.Details.Name)
	require.False(t, planningObjectNotFound(generic, resource, ComponentRBDAPPUI))
	require.False(t, planningObjectNotFound(fmt.Errorf("wrapped: %w", generic), resource, ComponentRBDAPPUI))

	t.Run("typed client plain HTTP404 cannot prove optional UI absence", func(t *testing.T) {
		f := newUpgradePlanningFixture()
		f.addInstallation("rbd-system", false)
		f.plainNotFoundPath = planningWorkloadPath("rbd-system", ComponentRBDAPPUI)
		action := f.action(t, "rbd-system")
		_, err := action.clientset.AppsV1().Deployments("rbd-system").Get(context.Background(), ComponentRBDAPPUI, metav1.GetOptions{})
		require.Error(t, err)
		require.True(t, apierrors.IsNotFound(err))
		require.True(t, apierrors.IsUnexpectedServerError(err))
		var status apierrors.APIStatus
		require.ErrorAs(t, err, &status)
		require.Equal(t, &metav1.StatusDetails{Group: "apps", Kind: "deployments", Name: ComponentRBDAPPUI, Causes: []metav1.StatusCause{{Type: metav1.CauseTypeUnexpectedServerResponse, Message: "404 page not found"}}}, status.Status().Details)
		plan, err := action.GetUpgradeTargetPlanning(context.Background(), nil)
		require.Error(t, err)
		require.Nil(t, plan, "plain HTTP404 fabricated a both-absent UI omission")
	})
	t.Run("typed client named object NotFound still proves optional UI absence", func(t *testing.T) {
		f := newUpgradePlanningFixture()
		f.addInstallation("rbd-system", false)
		plan, err := f.action(t, "rbd-system").GetUpgradeTargetPlanning(context.Background(), nil)
		require.NoError(t, err)
		require.Equal(t, model.UpgradePlanningComponent{Name: ComponentRBDAPPUI}, planningByName(t, plan)[ComponentRBDAPPUI])
	})

	wrongCode := apierrors.NewNotFound(resource, ComponentRBDAPPUI)
	wrongCode.ErrStatus.Code = 403
	require.False(t, planningObjectNotFound(wrongCode, resource, ComponentRBDAPPUI))
}
