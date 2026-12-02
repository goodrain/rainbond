package recoveryguard

import (
	"encoding/json"
	"path/filepath"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/jinzhu/gorm"
)

// capability_id: rainbond.plugins.object-admission-capabilities
func TestBridgeAvailabilityRequiresReadableNineColumnMarker(t *testing.T) {
	database, err := gorm.Open("sqlite3", filepath.Join(t.TempDir(), "capabilities.db"))
	if err != nil {
		t.Fatal(err)
	}
	database.LogMode(false)
	defer database.Close()
	if BridgeAvailable(nil) || BridgeAvailable(database) {
		t.Fatal("missing marker advertised as available")
	}
	if err := database.AutoMigrate(&admissionFixtureObject{}).Error; err != nil {
		t.Fatal(err)
	}
	if BridgeAvailable(database) {
		t.Fatal("eight-column marker advertised as contract v1")
	}
	if err := database.DropTable(&admissionFixtureObject{}).Error; err != nil {
		t.Fatal(err)
	}
	if err := database.AutoMigrate(&dbmodel.RecoveryObject{}).Error; err != nil {
		t.Fatal(err)
	}
	if !BridgeAvailable(database) {
		t.Fatal("empty valid marker is unavailable")
	}
	if err := database.Close(); err != nil {
		t.Fatal(err)
	}
	if BridgeAvailable(database) {
		t.Fatal("unreadable marker advertised as available")
	}
}

// capability_id: rainbond.plugins.object-admission-capabilities
func TestBridgeCapabilityContainsOnlyContractAndAvailability(t *testing.T) {
	data, err := json.Marshal(PluginCapabilities(nil))
	if err != nil {
		t.Fatal(err)
	}
	var body map[string]interface{}
	if err := json.Unmarshal(data, &body); err != nil {
		t.Fatal(err)
	}
	if len(body) != 3 || body["object_admission_contract"] != float64(1) || body["read_only_bridge"] != true || body["available"] != false {
		t.Fatal("unexpected public capability contract")
	}
}
