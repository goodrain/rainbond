// Copyright (C) 2014-2018 Goodrain Co., Ltd.
// RAINBOND, Application Management Platform

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. For any non-GPL usage of Rainbond,
// one or multiple Commercial Licenses authorized by Goodrain Co., Ltd.
// must be obtained first.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program. If not, see <http://www.gnu.org/licenses/>.

package websocket

import (
	"net/http"

	"github.com/go-chi/chi"
	"github.com/goodrain/rainbond/api/controller"
	"github.com/goodrain/rainbond/api/middleware"
	"github.com/goodrain/rainbond/pkg/component/eventlog"
)

// Routes routes
func Routes() chi.Router {
	r := chi.NewRouter()
	r.Get("/docker_console", controller.GetWebCli().HandleWS)
	r.Get("/docker_log", eventlog.Default().SocketServer.PushDockerLog)
	r.Get("/monitor_message", controller.GetMonitorMessage().Get)
	r.Get("/new_monitor_message", controller.GetMonitorMessage().Get)
	r.Get("/event_log", eventlog.Default().SocketServer.PushEventMessage)
	r.Get("/services/{serviceID}/pubsub", eventlog.Default().SocketServer.Pubsub)
	return r
}

// LogRoutes 日志下载路由
func LogRoutes() chi.Router {
	r := chi.NewRouter()
	r.Get("/{gid}/{filename}", controller.GetLogFile().Get)
	r.Get("/install_log/{filename}", controller.GetLogFile().GetInstallLog)
	return r
}

// AppRoutes 应用导出包下载路由
func AppRoutes() chi.Router {
	r := chi.NewRouter()
	r.Get("/download/{format}/{fileName}", controller.GetManager().Download)
	r.Post("/upload/{eventID}", controller.GetManager().Upload)
	r.Options("/upload/{eventID}", controller.GetManager().Upload)
	return r
}

// PackageBuildRoutes 本地文件上传路由
func PackageBuildRoutes() chi.Router {
	r := chi.NewRouter()
	r.Use(packageBuildCORS)
	// 原有接口（保持向后兼容）
	r.Post("/component/events/{eventID}", controller.GetManager().UploadPackage)
	r.Options("/component/events/{eventID}", controller.GetManager().UploadPackage)

	// 新增分片上传接口（断点续传）
	chunkController := &controller.ChunkUploadController{}
	r.Post("/component/events/{eventID}/upload/init", chunkController.InitUpload)
	r.Options("/component/events/{eventID}/upload/init", chunkController.HandleOptions)
	r.Post("/component/events/{eventID}/upload/chunk", chunkController.UploadChunk)
	r.Options("/component/events/{eventID}/upload/chunk", chunkController.HandleOptions)
	r.Post("/component/events/{eventID}/upload/complete", chunkController.CompleteUpload)
	r.Options("/component/events/{eventID}/upload/complete", chunkController.HandleOptions)
	r.Get("/component/events/{eventID}/upload/status/{sessionID}", chunkController.GetUploadStatus)
	r.Options("/component/events/{eventID}/upload/status/{sessionID}", chunkController.HandleOptions)
	r.Delete("/component/events/{eventID}/upload/{sessionID}", chunkController.CancelUpload)
	r.Options("/component/events/{eventID}/upload/{sessionID}", chunkController.HandleOptions)
	return r
}

func packageBuildCORS(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		controller.SetPackageBuildCORSHeaders(w, r)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusOK)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// FileOperateRoutes 共享存储的文件操作路由
func FileOperateRoutes() chi.Router {
	r := chi.NewRouter()
	r.Use(middleware.PlatformIdentity)
	r.Use(middleware.FileOperationScope)

	r.Route("/", func(r chi.Router) {
		r.Get("/list", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().ListFiles(w, r) })
		r.Post("/archive", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().ArchiveFiles(w, r) })
		r.Post("/delete", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().DeleteFiles(w, r) })
		r.Get("/download/{fileName}", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().DownloadFile(w, r) })
		r.Post("/upload", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().UploadFile(w, r) })
		r.Post("/mkdir", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().CreateDirectory(w, r) })
		r.Post("/transfers/downloads", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().CreateFileDownload(w, r) })
		r.Post("/transfers/uploads", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().CreateFileUpload(w, r) })
		r.Get("/transfers/{transferID}", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().FileTransferStatus(w, r) })
		r.Get("/transfers/{transferID}/content", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().DownloadFileTransfer(w, r) })
		r.Head("/transfers/{transferID}/content", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().DownloadFileTransfer(w, r) })
		r.Post("/transfers/{transferID}/chunk", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().UploadFileChunk(w, r) })
		r.Post("/transfers/{transferID}/complete", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().CompleteFileUpload(w, r) })
		r.Post("/transfers/{transferID}/cancel", func(w http.ResponseWriter, r *http.Request) { controller.GetFileManage().CancelFileTransfer(w, r) })
	})
	return r
}

// LongVersionRoutes 语言包处理
func LongVersionRoutes() chi.Router {
	r := chi.NewRouter()
	r.Options("/upload", controller.GetManager().OptionLongVersion)
	r.Post("/upload", controller.GetManager().UploadLongVersion)
	r.Get("/download/{language}/{version}", controller.GetManager().DownloadLongVersion)
	r.Head("/download/{language}/{version}", controller.GetManager().DownloadLongVersion)
	return r
}

// HelmInstallRegionStatus Helm安装集群状态查询
func HelmInstallRegionStatus() chi.Router {
	r := chi.NewRouter()
	r.Get("/region_status/{token}", controller.GetManager().GetRegionStatus)
	return r
}
