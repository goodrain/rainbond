package controller

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"

	"github.com/goodrain/rainbond/pkg/offlineupgrade"
	"k8s.io/client-go/kubernetes/fake"
)

// capability_id: rainbond.offline.http-upload
func TestOfflineUpgradeHTTPUploadIsResumableAndBounded(t *testing.T) {
	service := offlineupgrade.NewService(fake.NewSimpleClientset(), nil, offlineupgrade.Config{Namespace: "rbd-system", Root: t.TempDir()})
	original := offlineServiceFactory
	offlineServiceFactory = func() (*offlineupgrade.Service, error) { return service, nil }
	defer func() { offlineServiceFactory = original }()
	router := OfflineUpgradeRoutes()
	request := httptest.NewRequest(http.MethodPost, "/packages", bytes.NewBufferString(`{"name":"platform.tar","size":6}`))
	response := httptest.NewRecorder()
	router.ServeHTTP(response, request)
	if response.Code != 200 {
		t.Fatalf("create: %d %s", response.Code, response.Body.String())
	}
	var payload struct {
		Bean offlineupgrade.Package `json:"bean"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	for _, chunk := range []struct {
		Offset int64
		Body   string
		Code   int
	}{{0, "abc", 200}, {0, "bad", 409}, {3, "def", 200}} {
		request = httptest.NewRequest(http.MethodPut, "/packages/"+payload.Bean.ID+"/content", bytes.NewBufferString(chunk.Body))
		request.Header.Set("Upload-Offset", strconv.FormatInt(chunk.Offset, 10))
		response = httptest.NewRecorder()
		router.ServeHTTP(response, request)
		if response.Code != chunk.Code {
			t.Fatalf("chunk at %d: %d %s", chunk.Offset, response.Code, response.Body.String())
		}
	}
	request = httptest.NewRequest(http.MethodGet, "/packages/"+payload.Bean.ID, nil)
	response = httptest.NewRecorder()
	router.ServeHTTP(response, request)
	if err := json.Unmarshal(response.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Bean.Offset != 6 {
		t.Fatalf("committed offset=%d", payload.Bean.Offset)
	}
	request = httptest.NewRequest(http.MethodPut, "/packages/"+payload.Bean.ID+"/content", bytes.NewBufferString("x"))
	request.ContentLength = offlineupgrade.MaxChunkBytes + 1
	request.Header.Set("Upload-Offset", "6")
	response = httptest.NewRecorder()
	router.ServeHTTP(response, request)
	if response.Code != 400 {
		t.Fatalf("oversized chunk accepted: %d", response.Code)
	}
}
