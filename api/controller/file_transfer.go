package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"strconv"
	"sync"
	"time"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/pkg/filetransfer"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/sirupsen/logrus"
)

var transferStoreOnce sync.Once
var transferStore *filetransfer.Store

func configuredTransferStore() *filetransfer.Store {
	transferStoreOnce.Do(func() {
		dir := os.Getenv("RAINBOND_FILE_TRANSFER_DIR")
		if dir == "" {
			dir = "/grdata/file-transfers"
		}
		transferStore = &filetransfer.Store{Dir: dir, MaxFileBytes: transferByteLimit("RAINBOND_FILE_TRANSFER_MAX_BYTES", filetransfer.DefaultMaxFileBytes), MaxTotalBytes: transferByteLimit("RAINBOND_FILE_TRANSFER_TOTAL_BYTES", filetransfer.DefaultMaxTotalBytes)}
		go func() {
			cleanup := func() {
				ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
				defer cancel()
				if err := transferStore.Cleanup(ctx); err != nil {
					logrus.WithError(err).Warn("file transfer cleanup failed")
				}
			}
			cleanup()
			ticker := time.NewTicker(15 * time.Minute)
			defer ticker.Stop()
			for range ticker.C {
				cleanup()
			}
		}()
	})
	return transferStore
}
func transferByteLimit(name string, fallback int64) int64 {
	value, err := strconv.ParseInt(os.Getenv(name), 10, 64)
	// Keep arithmetic and JSON numbers within exact integer range.
	if err == nil && value > 0 && value <= 1<<50 {
		return value
	}
	return fallback
}
func transferBinding(r *http.Request) (string, string) {
	ownerData, _ := json.Marshal([]string{r.Header.Get("X-Rainbond-File-Tenant"), r.Header.Get("X-Rainbond-File-Service"), r.Header.Get("X-Rainbond-File-Actor")})
	owner := sha256.Sum256(ownerData)
	target, _ := json.Marshal([]string{r.FormValue("namespace"), r.FormValue("pod_name"), r.FormValue("container_name"), r.FormValue("volume_name"), r.FormValue("path")})
	return hex.EncodeToString(owner[:]), string(target)
}
func transferError(w http.ResponseWriter, r *http.Request, err error) {
	switch {
	case errors.Is(err, filetransfer.ErrNotFound):
		httputil.ReturnError(r, w, http.StatusNotFound, err.Error())
	case errors.Is(err, filetransfer.ErrLimit):
		httputil.ReturnError(r, w, http.StatusRequestEntityTooLarge, err.Error())
	case errors.Is(err, filetransfer.ErrConflict):
		httputil.ReturnError(r, w, http.StatusConflict, err.Error())
	case errors.Is(err, filetransfer.ErrChecksum):
		httputil.ReturnError(r, w, http.StatusBadRequest, err.Error())
	default:
		fileOperationError(w, r, err)
	}
}
func admitFileTransfer(w http.ResponseWriter, r *http.Request) bool {
	select {
	case fileTransferSlots <- struct{}{}:
		return true
	default:
		httputil.ReturnError(r, w, http.StatusTooManyRequests, "too many file transfers; retry later")
		return false
	}
}

// CreateFileDownload prepares a reusable immutable snapshot in the background.
func (f FileManage) CreateFileDownload(w http.ResponseWriter, r *http.Request) {
	if !admitFileTransfer(w, r) {
		return
	}
	admitted := false
	defer func() {
		if !admitted {
			<-fileTransferSlots
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Minute)
	manager, err := f.scopedManager(r.Context(), r, r.FormValue("path"))
	if err != nil {
		cancel()
		transferError(w, r, err)
		return
	}
	store := configuredTransferStore()
	manager.MaxBytes = store.MaxFileBytes
	name := r.FormValue("name")
	names := append([]string(nil), r.Form["names"]...)
	if name != "" {
		if err = manager.ValidateDownload([]string{name}); err != nil {
			cancel()
			transferError(w, r, err)
			return
		}
	} else {
		if err = manager.ValidateDownload(names); err != nil {
			cancel()
			transferError(w, r, err)
			return
		}
	}
	downloadName := name
	if name == "" {
		downloadName = "files.zip"
	}
	owner, target := transferBinding(r)
	session, err := store.Create(r.Context(), owner, target, "download", downloadName, 0, "")
	if err != nil {
		cancel()
		transferError(w, r, err)
		return
	}
	// The runner captures immutable request scope, never a streaming request body.
	admitted = true
	go func() {
		defer cancel()
		defer func() { <-fileTransferSlots }()
		err := store.Prepare(ctx, session.ID, owner, target, func(output io.Writer) error {
			if name != "" {
				return manager.Download(ctx, name, output)
			}
			return manager.Archive(ctx, names, output)
		})
		if err != nil {
			logrus.WithError(err).WithField("transfer_id", session.ID).Warn("file download preparation failed")
		}
	}()
	auditFileOperation(r, "download-create", logrus.Fields{"transfer_id": session.ID, "name": name, "names": names})
	httputil.ReturnSuccess(r, w, session.Public())
}

// CreateFileUpload starts a component-scoped upload without consuming file bytes.
func (f FileManage) CreateFileUpload(w http.ResponseWriter, r *http.Request) {
	store := configuredTransferStore()
	fingerprint, decodeErr := hex.DecodeString(r.FormValue("fingerprint"))
	if decodeErr != nil || len(fingerprint) != 16 {
		httputil.ReturnError(r, w, 400, "full-file MD5 fingerprint is required")
		return
	}
	size, err := strconv.ParseInt(r.FormValue("size"), 10, 64)
	if err != nil {
		httputil.ReturnError(r, w, 400, "invalid upload size")
		return
	}
	manager, err := f.scopedManager(r.Context(), r, r.FormValue("path"))
	if err != nil {
		transferError(w, r, err)
		return
	}
	manager.MaxBytes = store.MaxFileBytes
	if err = manager.ValidateUpload(r.FormValue("name"), size); err != nil {
		transferError(w, r, err)
		return
	}
	owner, target := transferBinding(r)
	session, err := store.Create(r.Context(), owner, target, "upload", r.FormValue("name"), size, hex.EncodeToString(fingerprint))
	if err != nil {
		transferError(w, r, err)
		return
	}
	httputil.ReturnSuccess(r, w, session.Public())
}

// FileTransferStatus returns durable progress independently of running workers.
func (f FileManage) FileTransferStatus(w http.ResponseWriter, r *http.Request) {
	owner, target := transferBinding(r)
	session, err := configuredTransferStore().Get(chi.URLParam(r, "transferID"), owner, target)
	if err != nil {
		transferError(w, r, err)
		return
	}
	httputil.ReturnSuccess(r, w, session.Public())
}

// UploadFileChunk acknowledges only a complete, checksum-verified chunk.
func (f FileManage) UploadFileChunk(w http.ResponseWriter, r *http.Request) {
	if !admitFileTransfer(w, r) {
		return
	}
	defer func() { <-fileTransferSlots }()
	if err := r.ParseMultipartForm(1 << 20); err != nil {
		transferError(w, r, err)
		return
	}
	if r.MultipartForm == nil || len(r.MultipartForm.File["files"]) != 1 {
		httputil.ReturnError(r, w, 400, "one upload chunk is required")
		return
	}
	defer r.MultipartForm.RemoveAll()
	offset, err := strconv.ParseInt(r.FormValue("offset"), 10, 64)
	if err != nil {
		httputil.ReturnError(r, w, 400, "invalid chunk offset")
		return
	}
	file, err := r.MultipartForm.File["files"][0].Open()
	if err != nil {
		transferError(w, r, err)
		return
	}
	defer file.Close()
	owner, target := transferBinding(r)
	session, err := configuredTransferStore().Chunk(r.Context(), chi.URLParam(r, "transferID"), owner, target, offset, r.FormValue("checksum"), file)
	if err != nil {
		transferError(w, r, err)
		return
	}
	httputil.ReturnSuccess(r, w, session.Public())
}

// CompleteFileUpload revalidates the current volume and publishes atomically.
func (f FileManage) CompleteFileUpload(w http.ResponseWriter, r *http.Request) {
	if !admitFileTransfer(w, r) {
		return
	}
	defer func() { <-fileTransferSlots }()
	ctx, cancel := context.WithTimeout(r.Context(), 30*time.Minute)
	defer cancel()
	store := configuredTransferStore()
	owner, target := transferBinding(r)
	session, err := store.Get(chi.URLParam(r, "transferID"), owner, target)
	if err != nil {
		transferError(w, r, err)
		return
	}
	manager, err := f.scopedManager(ctx, r, r.FormValue("path"))
	if err != nil {
		transferError(w, r, err)
		return
	}
	manager.MaxBytes = store.MaxFileBytes
	session, err = store.Complete(ctx, session.ID, owner, target, func(input io.Reader, size int64) error { return manager.Put(ctx, session.Name, input, size) })
	if err != nil {
		transferError(w, r, err)
		return
	}
	auditFileOperation(r, "upload-complete", logrus.Fields{"transfer_id": session.ID, "name": session.Name, "bytes": session.Size})
	httputil.ReturnSuccess(r, w, session.Public())
}

// CancelFileTransfer releases a paused upload or an unused download snapshot.
func (f FileManage) CancelFileTransfer(w http.ResponseWriter, r *http.Request) {
	owner, target := transferBinding(r)
	id := chi.URLParam(r, "transferID")
	if err := configuredTransferStore().Cancel(r.Context(), id, owner, target); err != nil {
		transferError(w, r, err)
		return
	}
	httputil.ReturnSuccess(r, w, nil)
}

// DownloadFileTransfer streams a retained snapshot with native HTTP resume.
func (f FileManage) DownloadFileTransfer(w http.ResponseWriter, r *http.Request) {
	if !admitFileTransfer(w, r) {
		return
	}
	defer func() { <-fileTransferSlots }()
	owner, target := transferBinding(r)
	if err := configuredTransferStore().Serve(r.Context(), chi.URLParam(r, "transferID"), owner, target, w, r); err != nil {
		transferError(w, r, err)
	}
}
