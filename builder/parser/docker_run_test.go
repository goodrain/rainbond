package parser

import (
	"reflect"
	"testing"
)

func TestParseDockerunPreservesQuotedShellArgsAndMetadata(t *testing.T) {
	cmd := `docker run -d --name qa-run \
  -p 18080:80 \
  -e APP_ENV=qa-run-ok \
  -e DATABASE_URL="postgres://user:pass@db/app?sslmode=disable" \
  -v /tmp/qa:/usr/share/nginx/html/data \
  registry.cn-hangzhou.aliyuncs.com/goodrain/nginx:alpine \
  sh -c "echo QA-RUN-START-OK > /usr/share/nginx/html/index.html && nginx -g 'daemon off;'"`

	p := CreateDockerRunOrImageParse("", "", cmd, nil, nil, "team")
	p.ParseDockerun(p.source)

	if got := p.GetImage().Source(); got != "registry.cn-hangzhou.aliyuncs.com/goodrain/nginx:alpine" {
		t.Fatalf("image = %q, want registry.cn-hangzhou.aliyuncs.com/goodrain/nginx:alpine", got)
	}

	wantArgs := []string{
		"sh",
		"-c",
		"echo QA-RUN-START-OK > /usr/share/nginx/html/index.html && nginx -g 'daemon off;'",
	}
	if got := p.GetArgs(); !reflect.DeepEqual(got, wantArgs) {
		t.Fatalf("args = %#v, want %#v", got, wantArgs)
	}

	if _, ok := p.ports[80]; !ok {
		t.Fatalf("expected container port 80, got %+v", p.ports)
	}
	if _, ok := p.ports[18080]; ok {
		t.Fatalf("host port 18080 must not be recorded as container port: %+v", p.ports)
	}
	if env, ok := p.envs["APP_ENV"]; !ok || env.Value != "qa-run-ok" {
		t.Fatalf("APP_ENV = %+v, want qa-run-ok", env)
	}
	if env, ok := p.envs["DATABASE_URL"]; !ok || env.Value != "postgres://user:pass@db/app?sslmode=disable" {
		t.Fatalf("DATABASE_URL = %+v, want value with '=' preserved", env)
	}
	if _, ok := p.volumes["/usr/share/nginx/html/data"]; !ok {
		t.Fatalf("expected volume /usr/share/nginx/html/data, got %+v", p.volumes)
	}
}

func TestParseDockerunEntrypointWorkdirAndInlineFlags(t *testing.T) {
	cmd := `docker run -dit --entrypoint=/bin/sh -w /srv/app -p=18080:80 -p 127.0.0.1:15353:53/udp --publish 8080 nginx:alpine -c "echo ready && sleep 10"`

	p := CreateDockerRunOrImageParse("", "", cmd, nil, nil, "team")
	p.ParseDockerun(p.source)

	wantCmd := []string{"/bin/sh"}
	if got := p.GetCommand(); !reflect.DeepEqual(got, wantCmd) {
		t.Fatalf("command = %#v, want %#v", got, wantCmd)
	}
	if got := p.GetWorkingDir(); got != "/srv/app" {
		t.Fatalf("workingDir = %q, want /srv/app", got)
	}
	wantArgs := []string{"-c", "echo ready && sleep 10"}
	if got := p.GetArgs(); !reflect.DeepEqual(got, wantArgs) {
		t.Fatalf("args = %#v, want %#v", got, wantArgs)
	}
	if _, ok := p.ports[80]; !ok {
		t.Fatalf("expected container port 80 from -p=18080:80, got %+v", p.ports)
	}
	if _, ok := p.ports[18080]; ok {
		t.Fatalf("host port 18080 must not be recorded from -p=18080:80: %+v", p.ports)
	}
	if port53, ok := p.ports[53]; !ok || port53.Protocol != "udp" {
		t.Fatalf("expected 53/udp from 127.0.0.1:15353:53/udp, got %+v", p.ports)
	}
	if _, ok := p.ports[8080]; !ok {
		t.Fatalf("expected container port 8080 from --publish 8080, got %+v", p.ports)
	}

	infos := p.GetServiceInfo()
	if len(infos) != 1 {
		t.Fatalf("expected 1 ServiceInfo, got %d", len(infos))
	}
	if !reflect.DeepEqual(infos[0].Command, wantCmd) || !reflect.DeepEqual(infos[0].Args, wantArgs) || infos[0].WorkingDir != "/srv/app" {
		t.Fatalf("ServiceInfo command/args/workingDir mismatch: %+v", infos[0])
	}
}
