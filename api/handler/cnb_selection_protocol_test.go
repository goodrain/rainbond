package handler

import (
	"encoding/json"
	"strings"
	"testing"

	apimodel "github.com/goodrain/rainbond/api/model"
	"github.com/goodrain/rainbond/db"
	"github.com/goodrain/rainbond/db/dao"
	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/goodrain/rainbond/util/constants"
)

type cnbAdmissionDB struct {
	db.Manager
	versions *cnbAdmissionVersions
	policy   cnbAdmissionPolicy
}

func (d cnbAdmissionDB) LongVersionDao() dao.LongVersionDao { return d.policy }
func (d cnbAdmissionDB) VersionInfoDao() dao.VersionInfoDao { return d.versions }

type cnbAdmissionPolicy struct{ dao.LongVersionDao }

func (cnbAdmissionPolicy) ListVersionByLanguageAndStrategy(string, string, string) ([]*dbmodel.EnterpriseLanguageVersion, error) {
	return []*dbmodel.EnterpriseLanguageVersion{{Version: "40.1.2", IsAllowed: true, Show: true, FirstChoice: true}}, nil
}

type cnbAdmissionVersions struct {
	dao.VersionInfoDao
	saved *dbmodel.VersionInfo
}

func (v *cnbAdmissionVersions) GetVersionByDeployVersion(version, service string) (*dbmodel.VersionInfo, error) {
	return &dbmodel.VersionInfo{ServiceID: service, BuildVersion: version}, nil
}
func (v *cnbAdmissionVersions) UpdateModel(value dbmodel.Interface) error {
	v.saved = value.(*dbmodel.VersionInfo)
	return nil
}

// capability_id: rainbond.cnb.api-selection-protocol
func TestAPIAdmissionFreezesExactImagesAndKeepsDependencySource(t *testing.T) {
	restore := cnbruntime.EnableMemory()
	defer restore()
	images := cnbruntime.Images{Builder: "registry.local/ns/ubuntu-noble-builder:1@sha256:" + strings.Repeat("a", 64), Run: "registry.local/ns/ubuntu-noble-run:2@sha256:" + strings.Repeat("b", 64)}
	if err := cnbruntime.PublishSelection(&cnbruntime.Selection{Images: images, NginxBuildpackVersion: "1.4.1", Architectures: map[string]map[string][]constants.CNBVersion{"arm64": {"nodejs": {{Version: "40.1.2", Default: true}}}}}); err != nil {
		t.Fatal(err)
	}
	versions := &cnbAdmissionVersions{}
	previous := db.GetManager()
	db.SetTestManager(cnbAdmissionDB{versions: versions})
	defer db.SetTestManager(previous)
	request := &apimodel.ComponentBuildReq{}
	request.ServiceID = "service"
	request.DeployVersion = "build"
	request.Arch = "arm64"
	request.CodeInfo.Lang = "Node.js"
	request.BuildENVs = map[string]string{"CNB_NODE_VERSION": "40", "BP_DEPENDENCY_MIRROR": "https://dependencies.example/custom"}
	body := map[string]interface{}{"envs": request.BuildENVs, "cnb_builder_image": "stale"}
	if err := prepareCNBBuild(body, request); err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	var task struct {
		Runtime               string            `json:"runtime"`
		Builder               string            `json:"cnb_builder_image"`
		Run                   string            `json:"cnb_run_image"`
		NginxBuildpackVersion string            `json:"cnb_nginx_buildpack_version"`
		Envs                  map[string]string `json:"envs"`
	}
	if err := json.Unmarshal(encoded, &task); err != nil {
		t.Fatal(err)
	}
	if task.Runtime != "40.1.2" || task.Builder != images.Builder || task.Run != images.Run || task.NginxBuildpackVersion != "1.4.1" || task.Envs["BP_DEPENDENCY_MIRROR"] != "https://dependencies.example/custom" {
		t.Fatalf("task lost API selection or dependency source: %s", encoded)
	}
	if versions.saved == nil || versions.saved.CNBBuilderImage != images.Builder || versions.saved.CNBRunImage != images.Run {
		t.Fatal("queued build history did not protect selected images")
	}
}
