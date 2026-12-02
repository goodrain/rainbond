package controller

import (
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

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
func TestWritableArtifactPathCannotReuseAnotherArtifactsMedia(t *testing.T) {
	for _, changed := range []bool{false, true} {
		database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "media.db"))
		if err != nil {
			t.Fatal(err)
		}
		database.LogMode(false)
		old := db.GetManager()
		db.SetTestManager(mediaVersionManager{database: database})
		if err := database.AutoMigrate(&model.VersionInfo{}, &model.CleanupStorage{}, &model.CleanupOperation{}, &model.KeyValue{}).Error; err != nil {
			t.Fatal(err)
		}
		version := &model.VersionInfo{ServiceID: "service", BuildVersion: "v1", EventID: "event", VMSourceMedia: "iso", ImageName: "host.invalid/image:v1", DeliveredPath: "host.invalid/image:v1", DeliveredType: "image", Kind: "build_from_vm", FinalStatus: "success"}
		if err := database.Create(version).Error; err != nil {
			t.Fatal(err)
		}
		artifact := "host.invalid/image:v1"
		if changed {
			artifact = "host.invalid/another:v1"
		}
		request := httptest.NewRequest(http.MethodPut, "/versions/path", strings.NewReader(`{"event_id":"event","type":"image","path":"`+artifact+`","vm_source_media":"iso","actual_media":"iso"}`))
		writer := httptest.NewRecorder()
		UpdateDeliveredPath(writer, request)
		stored, err := db.GetManager().VersionInfoDao().GetVersionByEventID("event")
		if err != nil {
			t.Fatal(err)
		}
		want := "iso"
		if changed {
			want = ""
		}
		if writer.Code != http.StatusOK || stored.DeliveredPath != artifact || stored.VMSourceMedia != want {
			t.Fatalf("untrusted path acquired prior media: code=%d media=%q", writer.Code, stored.VMSourceMedia)
		}
		db.SetTestManager(old)
		database.Close()
	}
}
