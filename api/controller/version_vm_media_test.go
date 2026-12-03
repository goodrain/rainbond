package controller

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/go-chi/chi"
	apimodel "github.com/goodrain/rainbond/api/model"
	ctxutil "github.com/goodrain/rainbond/api/util/ctx"
	"github.com/goodrain/rainbond/db"
	dbdao "github.com/goodrain/rainbond/db/dao"
	"github.com/goodrain/rainbond/db/model"
	mysqldao "github.com/goodrain/rainbond/db/mysql/dao"
	"github.com/jinzhu/gorm"
	_ "github.com/jinzhu/gorm/dialects/sqlite"
)

type mediaVersionManager struct {
	db.Manager
	database *gorm.DB
}

func (m mediaVersionManager) VersionInfoDao() dbdao.VersionInfoDao {
	return &mysqldao.VersionInfoDaoImpl{DB: m.database}
}

// capability_id: rainbond.vm-build.trusted-source-media
func TestWritableBuildVersionCannotForgeVMSourceMedia(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "media.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	old := db.GetManager()
	db.SetTestManager(mediaVersionManager{database: database})
	t.Cleanup(func() { db.SetTestManager(old); database.Close() })
	if err := database.AutoMigrate(&model.VersionInfo{}, &model.CleanupStorage{}, &model.CleanupOperation{}, &model.KeyValue{}).Error; err != nil {
		t.Fatal(err)
	}
	versions := db.GetManager().VersionInfoDao()
	imported := &model.VersionInfo{ServiceID: "service", BuildVersion: "v1", EventID: "event", VMSourceMedia: "iso", ImageName: "host.invalid/image:v1"}
	if err := versions.AddModel(imported); err != nil {
		t.Fatal(err)
	}
	stored, err := versions.GetVersionByDeployVersion("v1", "service")
	if err != nil {
		t.Fatal(err)
	}
	if stored.VMSourceMedia != "" {
		t.Fatal("new/imported row supplied trusted media")
	}
	// A builder-owned result is already present before the ordinary plan edit.
	if err := database.Model(stored).Update("vm_source_media", "disk").Error; err != nil {
		t.Fatal(err)
	}
	request := httptest.NewRequest(http.MethodPut, "/versions/v1", strings.NewReader(`{"plan_version":"release-1","vm_source_media":"iso","actual_media":"iso"}`))
	request.Header.Set("Content-Type", "application/json")
	route := chi.NewRouteContext()
	route.URLParams.Add("build_version", "v1")
	ctx := context.WithValue(request.Context(), chi.RouteCtxKey, route)
	ctx = context.WithValue(ctx, ctxutil.ContextKey("service_id"), "service")
	writer := httptest.NewRecorder()
	(&TenantStruct{}).UpdateBuildVersion(writer, request.WithContext(ctx))
	stored, err = versions.GetVersionByDeployVersion("v1", "service")
	if err != nil {
		t.Fatal(err)
	}
	if writer.Code != http.StatusOK || stored.PlanVersion != "release-1" || stored.VMSourceMedia != "disk" {
		t.Fatalf("plan edit changed trusted result: code=%d stored=%#v", writer.Code, stored)
	}
	encoded, err := json.Marshal(stored)
	if err != nil {
		t.Fatal(err)
	}
	var response apimodel.BuildVersion
	if err := json.Unmarshal(encoded, &response); err != nil {
		t.Fatal(err)
	}
	if response.VMSourceMedia != "disk" {
		t.Fatal("normal version-list DTO dropped trusted media")
	}
}
