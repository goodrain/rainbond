package controller

import (
	"bytes"
	"context"
	"crypto/md5"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/pkg/filetransfer"
)

func transferRequest(method, path string, body io.Reader, actor string) *http.Request {
	r := httptest.NewRequest(method, path, body)
	r.Header.Set("X-Rainbond-File-Tenant", "team")
	r.Header.Set("X-Rainbond-File-Service", "component")
	r.Header.Set("X-Rainbond-File-Actor", actor)
	return r
}

// capability_id: rainbond.file-transfer.http-protocol
func TestFileTransferHTTPProtocol(t *testing.T) {
	t.Setenv("RAINBOND_FILE_TRANSFER_DIR", t.TempDir())
	store := configuredTransferStore()
	query := url.Values{"namespace": {"ns"}, "pod_name": {"pod"}, "container_name": {"app"}, "volume_name": {"data"}, "path": {"/data"}}.Encode()
	base := "/transfers/placeholder?" + query
	owner, target := transferBinding(transferRequest("GET", base, nil, "actor"))
	upload, err := store.Create(context.Background(), owner, target, "upload", "a.txt", 7, fmt.Sprintf("%x", md5.Sum([]byte("content"))))
	if err != nil {
		t.Fatal(err)
	}
	var body bytes.Buffer
	multipartWriter := multipart.NewWriter(&body)
	part, _ := multipartWriter.CreateFormFile("files", "chunk")
	part.Write([]byte("content"))
	multipartWriter.Close()
	router := chi.NewRouter()
	f := FileManage{}
	router.Post("/transfers/{transferID}/chunk", f.UploadFileChunk)
	router.Get("/transfers/{transferID}", f.FileTransferStatus)
	router.Get("/transfers/{transferID}/content", f.DownloadFileTransfer)
	router.Head("/transfers/{transferID}/content", f.DownloadFileTransfer)
	req := transferRequest("POST", "/transfers/"+upload.ID+"/chunk?"+query+"&offset=0&checksum="+fmt.Sprintf("%x", md5.Sum([]byte("content"))), &body, "actor")
	req.Header.Set("Content-Type", multipartWriter.FormDataContentType())
	response := httptest.NewRecorder()
	router.ServeHTTP(response, req)
	if response.Code != 200 {
		t.Fatal(response.Code, response.Body.String())
	}
	var result struct {
		Bean filetransfer.Session `json:"bean"`
	}
	if err = json.Unmarshal(response.Body.Bytes(), &result); err != nil || result.Bean.Offset != 7 || result.Bean.Owner != "" || result.Bean.Target != "" {
		t.Fatalf("binding leaked or chunk not acknowledged: %s %v", response.Body.String(), err)
	}
	for _, actor := range []string{"actor", "foreign"} {
		response = httptest.NewRecorder()
		router.ServeHTTP(response, transferRequest("GET", "/transfers/"+upload.ID+"?"+query, nil, actor))
		expected := 200
		if actor == "foreign" {
			expected = 404
		}
		if response.Code != expected {
			t.Fatal(actor, response.Code)
		}
	}
	download, err := store.Create(context.Background(), owner, target, "download", "a.txt", 0, "")
	if err != nil {
		t.Fatal(err)
	}
	if err = store.Prepare(context.Background(), download.ID, owner, target, func(w io.Writer) error { _, err := io.WriteString(w, "content"); return err }); err != nil {
		t.Fatal(err)
	}
	response = httptest.NewRecorder()
	req = transferRequest("GET", "/transfers/"+download.ID+"/content?"+query, nil, "actor")
	req.Header.Set("Range", "bytes=3-")
	router.ServeHTTP(response, req)
	if response.Code != 206 || response.Body.String() != "tent" || response.Header().Get("ETag") == "" {
		t.Fatal(response.Code, response.Body.String())
	}
	response = httptest.NewRecorder()
	router.ServeHTTP(response, transferRequest("HEAD", "/transfers/"+download.ID+"/content?"+query, nil, "actor"))
	if response.Code != 200 || response.Body.Len() != 0 || response.Header().Get("Content-Length") != "7" {
		t.Fatal(response.Code, response.Body.String())
	}
	response = httptest.NewRecorder()
	router.ServeHTTP(response, transferRequest("GET", "/transfers/"+download.ID+"/content?"+query, nil, "foreign"))
	if response.Code != 404 {
		t.Fatal("foreign content accepted", response.Code)
	}
	response = httptest.NewRecorder()
	f.CreateFileUpload(response, transferRequest("POST", "/", strings.NewReader(""), "actor"))
	if response.Code != 400 {
		t.Fatal("missing fingerprint accepted")
	}
}
