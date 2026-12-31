package parser

import (
	"archive/zip"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestComposeStandaloneYAMLUpload(t *testing.T) {
	yamlBody := "version: '3'\nservices:\n  web:\n    image: nginx:alpine\n"

	t.Run("accepts standalone docker-compose.yml without extraction", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "docker-compose.yml"), []byte(yamlBody), 0644); err != nil {
			t.Fatal(err)
		}
		if err := extractUploadedProjectFile(dir); err != nil {
			t.Fatalf("extractUploadedProjectFile() error = %v", err)
		}
		p := &DockerComposeParse{projectPath: dir, composeFilePath: "docker-compose.yml"}
		if err := p.loadComposeFile(); err != nil {
			t.Fatalf("loadComposeFile() error = %v", err)
		}
		if p.source != yamlBody {
			t.Fatalf("loaded source = %q, want %q", p.source, yamlBody)
		}
	})

	t.Run("accepts single custom named yaml file", func(t *testing.T) {
		dir := t.TempDir()
		customPath := filepath.Join(dir, "02-docker-compose双服务.YAML")
		if err := os.WriteFile(customPath, []byte(yamlBody), 0644); err != nil {
			t.Fatal(err)
		}
		if err := extractUploadedProjectFile(dir); err != nil {
			t.Fatalf("extractUploadedProjectFile() error = %v", err)
		}
		p := &DockerComposeParse{projectPath: dir, composeFilePath: "docker-compose.yml"}
		if err := p.loadComposeFile(); err != nil {
			t.Fatalf("loadComposeFile() error = %v", err)
		}
		if p.source != yamlBody {
			t.Fatalf("loaded source = %q, want %q", p.source, yamlBody)
		}
	})

	t.Run("rejects ambiguous multiple custom yaml files when composeFilePath missing", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "a.yml"), []byte(yamlBody), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "b.yml"), []byte(yamlBody), 0644); err != nil {
			t.Fatal(err)
		}
		p := &DockerComposeParse{projectPath: dir, composeFilePath: "docker-compose.yml"}
		err := p.loadComposeFile()
		if err == nil || !strings.Contains(err.Error(), "未找到 compose 文件") {
			t.Fatalf("expected missing compose file error, got %v", err)
		}
	})

	t.Run("extracts store-mode zip containing docker-compose.yml", func(t *testing.T) {
		dir := t.TempDir()
		zipPath := filepath.Join(dir, "docker-compose.zip")
		f, err := os.Create(zipPath)
		if err != nil {
			t.Fatal(err)
		}
		zw := zip.NewWriter(f)
		w, err := zw.CreateHeader(&zip.FileHeader{
			Name:   "docker-compose.yml",
			Method: zip.Store,
		})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write([]byte(yamlBody)); err != nil {
			t.Fatal(err)
		}
		if err := zw.Close(); err != nil {
			t.Fatal(err)
		}
		if err := f.Close(); err != nil {
			t.Fatal(err)
		}
		if err := extractUploadedProjectFile(dir); err != nil {
			t.Fatalf("extractUploadedProjectFile() error = %v", err)
		}
		p := &DockerComposeParse{projectPath: dir, composeFilePath: "docker-compose.yml"}
		if err := p.loadComposeFile(); err != nil {
			t.Fatalf("loadComposeFile() error = %v", err)
		}
		if p.source != yamlBody {
			t.Fatalf("loaded source = %q, want %q", p.source, yamlBody)
		}
	})
}
