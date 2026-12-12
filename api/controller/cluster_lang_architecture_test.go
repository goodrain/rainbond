package controller

import (
	"encoding/json"
	"net/http/httptest"
	"reflect"
	"testing"
	"time"

	dbmodel "github.com/goodrain/rainbond/db/model"
	"github.com/goodrain/rainbond/util/constants"
	httputil "github.com/goodrain/rainbond/util/http"
)

// capability_id: rainbond.cnb-release.language-architecture-api
func TestLanguageVersionResponsesAddOnlyCNBArchitectureEvidence(t *testing.T) {
	cases := []struct {
		language, strategy string
		architectures      []string
	}{
		{"php", "cnb", constants.CNBArchitectures("php")},
		{"node", "cnb", constants.CNBArchitectures("nodejs")},
		{"Node.js", "cnb", constants.CNBArchitectures("nodejs")},
		{"dockerfile,Node.js", "cnb", constants.CNBArchitectures("nodejs")},
		{"openJDK", "cnb", constants.CNBArchitectures("java")},
		{"Java-maven", "cnb", constants.CNBArchitectures("java")},
		{"gradle", "cnb", constants.CNBArchitectures("java")},
		{"go", "cnb", constants.CNBArchitectures("golang")},
		{"golang", "cnb", constants.CNBArchitectures("golang")},
		{".NETCore", "cnb", constants.CNBArchitectures("dotnet")},
		{"python", "cnb", constants.CNBArchitectures("python")},
		{"not-a-language", "cnb", []string{}},
		{"php", "slug", nil},
		{"php", "", nil},
	}
	for _, tc := range cases {
		t.Run(tc.language+"/"+tc.strategy, func(t *testing.T) {
			record := &dbmodel.EnterpriseLanguageVersion{Model: dbmodel.Model{ID: 7, CreatedAt: time.Date(2026, 12, 2, 1, 2, 3, 0, time.UTC)}, Lang: tc.language, Version: "8.3", BuildStrategy: tc.strategy, FirstChoice: true, EventID: "event-placeholder", FileName: "runtime-package.tar.gz", System: true, Show: true, IsAllowed: false}
			originalJSON, err := json.Marshal(record)
			if err != nil {
				t.Fatal(err)
			}
			response := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{record})
			recorder := httptest.NewRecorder()
			request := httptest.NewRequest("GET", "/v2/cluster/langVersion?language="+tc.language+"&build_strategy="+tc.strategy, nil)
			httputil.ReturnSuccess(request, recorder, response)
			if recorder.Code != 200 {
				t.Fatalf("unexpected response %d", recorder.Code)
			}
			var envelope struct {
				List []map[string]interface{} `json:"list"`
			}
			if err := json.Unmarshal(recorder.Body.Bytes(), &envelope); err != nil {
				t.Fatal(err)
			}
			if len(envelope.List) != 1 {
				t.Fatalf("unexpected list shape %s", recorder.Body.String())
			}
			row := envelope.List[0]
			raw, exists := row["supported_architectures"]
			if tc.architectures == nil {
				if exists {
					t.Fatal("legacy slug response gained CNB metadata")
				}
			} else {
				if !exists {
					t.Fatal("CNB response omits actual architecture evidence")
				}
				encoded, _ := json.Marshal(raw)
				var got []string
				json.Unmarshal(encoded, &got)
				if !reflect.DeepEqual(got, tc.architectures) {
					t.Fatalf("got architectures %v, want %v", got, tc.architectures)
				}
			}
			delete(row, "supported_architectures")
			delete(row, "is_available")
			var original map[string]interface{}
			json.Unmarshal(originalJSON, &original)
			if !reflect.DeepEqual(row, original) {
				t.Fatalf("existing fields changed: got %v want %v", row, original)
			}
			if after, _ := json.Marshal(record); string(after) != string(originalJSON) {
				t.Fatal("response wrapper mutated database record")
			}
		})
	}
}

func TestLanguageVersionResponsesPreserveNilAndEmptyLists(t *testing.T) {
	if languageVersionResponses(nil) != nil {
		t.Fatal("nil list shape changed")
	}
	empty := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{})
	if empty == nil || len(empty) != 0 {
		t.Fatal("empty list shape changed")
	}
	values := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{nil})
	raw, _ := json.Marshal(values)
	if string(raw) != "[null]" {
		t.Fatalf("nil row shape changed: %s", raw)
	}
}

func TestCNBResponseAvailabilityComesFromCurrentInventory(t *testing.T) {
	rows := languageVersionResponses([]*dbmodel.EnterpriseLanguageVersion{
		{Lang: "golang", Version: constants.DefaultCNBVersion("golang"), BuildStrategy: "cnb", IsAllowed: false},
		{Lang: "golang", Version: "99.99", BuildStrategy: "cnb", Show: true, IsAllowed: true},
		{Lang: "golang", Version: "99.99", BuildStrategy: "slug"},
	})
	data, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	var values []map[string]interface{}
	if err := json.Unmarshal(data, &values); err != nil {
		t.Fatal(err)
	}
	if values[0]["is_available"] != true || values[0]["is_allowed"] != false {
		t.Fatalf("current disabled runtime changed policy: %s", data)
	}
	if values[1]["is_available"] != false {
		t.Fatalf("invented runtime is available: %s", data)
	}
	if _, exists := values[2]["is_available"]; exists {
		t.Fatalf("slug response gained CNB inventory: %s", data)
	}
}
