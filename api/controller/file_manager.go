package controller

import (
	"context"
	"errors"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"github.com/goodrain/rainbond/api/handler"
	"github.com/goodrain/rainbond/pkg/filemanager"
	"github.com/goodrain/rainbond/pkg/filetransfer"
	httputil "github.com/goodrain/rainbond/util/http"
	"github.com/sirupsen/logrus"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/tools/remotecommand"
)

var fileTransferSlots = make(chan struct{}, 4)

func auditFileOperation(r *http.Request, action string, details logrus.Fields) {
	details["action"] = action
	details["actor_id"] = r.Header.Get("X-Rainbond-File-Actor")
	details["tenant_id"] = r.Header.Get("X-Rainbond-File-Tenant")
	details["service_id"] = r.Header.Get("X-Rainbond-File-Service")
	details["pod"] = r.FormValue("pod_name")
	details["container"] = r.FormValue("container_name")
	details["path"] = r.FormValue("path")
	logrus.WithFields(details).Info("component file operation")
}

func (f FileManage) scopedManager(ctx context.Context, r *http.Request, targetPath string) (*filemanager.Manager, error) {
	scope, err := handler.GetServiceManager().ResolveFileVolume(ctx,
		r.Header.Get("X-Rainbond-File-Service"), r.Header.Get("X-Rainbond-File-Tenant"),
		r.FormValue("pod_name"), r.FormValue("namespace"), r.FormValue("container_name"), r.FormValue("volume_name"), targetPath)
	if err != nil {
		return nil, err
	}
	runner := func(ctx context.Context, command []string, stdin io.Reader, stdout, stderr io.Writer) error {
		req := f.clientset.CoreV1().RESTClient().Post().Resource("pods").Name(r.FormValue("pod_name")).Namespace(r.FormValue("namespace")).SubResource("exec").VersionedParams(&corev1.PodExecOptions{
			Container: r.FormValue("container_name"), Command: command, Stdin: stdin != nil, Stdout: true, Stderr: true,
		}, scheme.ParameterCodec)
		executor, err := remotecommand.NewSPDYExecutor(f.config, "POST", req.URL())
		if err != nil {
			return err
		}
		return executor.StreamWithContext(ctx, remotecommand.StreamOptions{Stdin: stdin, Stdout: stdout, Stderr: stderr})
	}
	return &filemanager.Manager{Scope: *scope, Run: runner}, nil
}

func fileOperationError(w http.ResponseWriter, r *http.Request, err error) {
	status := http.StatusBadRequest
	switch {
	case errors.Is(err, filemanager.ErrForbidden), errors.Is(err, filemanager.ErrReadOnly), errors.Is(err, handler.ErrFileTargetForbidden):
		status = http.StatusForbidden
	case errors.Is(err, filemanager.ErrLimit):
		status = http.StatusRequestEntityTooLarge
	case errors.Is(err, context.DeadlineExceeded):
		status = http.StatusGatewayTimeout
	}
	logrus.WithError(err).WithFields(logrus.Fields{"service_id": r.Header.Get("X-Rainbond-File-Service"), "operation": r.URL.Path}).Warn("component file operation failed")
	httputil.ReturnError(r, w, status, err.Error())
}

// ListFiles returns entries from the authorized persistent directory.
func (f FileManage) ListFiles(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 30*time.Second)
	defer cancel()
	manager, err := f.scopedManager(ctx, r, r.FormValue("path"))
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	entries, err := manager.List(ctx)
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	httputil.ReturnSuccess(r, w, struct {
		Entries []filemanager.Entry `json:"entries"`
		Scope   filemanager.Scope   `json:"scope"`
		Limits  map[string]int64    `json:"limits"`
	}{entries, manager.Scope, map[string]int64{
		"max_file_bytes": transferByteLimit("RAINBOND_FILE_TRANSFER_MAX_BYTES", filetransfer.DefaultMaxFileBytes),
	}})
}

// DeleteFiles deletes an explicitly confirmed selection and reports each result.
func (f FileManage) DeleteFiles(w http.ResponseWriter, r *http.Request) {
	if r.FormValue("confirm") != "true" {
		httputil.ReturnError(r, w, http.StatusBadRequest, "explicit deletion confirmation is required")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Minute)
	defer cancel()
	manager, err := f.scopedManager(ctx, r, r.FormValue("path"))
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	results, err := manager.Delete(ctx, r.Form["names"])
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	auditFileOperation(r, "delete", logrus.Fields{"results": results})
	httputil.ReturnSuccess(r, w, results)
}

// ArchiveFiles serves a bounded ZIP archive of the selected entries.
func (f FileManage) ArchiveFiles(w http.ResponseWriter, r *http.Request) {
	f.transferFiles(w, r, true, "")
}

func (f FileManage) transferFiles(w http.ResponseWriter, r *http.Request, archive bool, name string) {
	select {
	case fileTransferSlots <- struct{}{}:
		defer func() { <-fileTransferSlots }()
	default:
		httputil.ReturnError(r, w, http.StatusTooManyRequests, "too many file transfers; retry later")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Minute)
	defer cancel()
	manager, err := f.scopedManager(ctx, r, r.FormValue("path"))
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	tempDir, err := os.MkdirTemp("", "rainbond-download-*")
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	defer os.RemoveAll(tempDir)
	file, err := os.Create(filepath.Join(tempDir, "download"))
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	defer file.Close()
	downloadName := name
	if archive {
		err = manager.Archive(ctx, r.Form["names"], file)
		downloadName = "files.zip"
	} else {
		err = manager.Download(ctx, name, file)
	}
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	info, err := file.Stat()
	if err != nil {
		fileOperationError(w, r, err)
		return
	}
	auditFileOperation(r, "download", logrus.Fields{"names": r.Form["names"], "name": name, "bytes": info.Size()})
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", mime.FormatMediaType("attachment", map[string]string{"filename": downloadName}))
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("status", "success")
	http.ServeContent(w, r, downloadName, info.ModTime(), file)
}
