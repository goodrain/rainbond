package conversion

import (
	"reflect"
	"testing"

	dbmodel "github.com/goodrain/rainbond/db/model"
	corev1 "k8s.io/api/core/v1"
)

// capability_id: rainbond.worker.conversion.cmd-args-yaml
func TestParseStringSequenceAttribute(t *testing.T) {
	longShell := "/entrypoint.sh;while true;do echo hello >/dev/null;sleep 1;done"
	tests := []struct {
		name    string
		value   string
		want    []string
		wantErr bool
	}{
		{
			name:  "yaml sequence keeps one shell line as one argv item",
			value: "- " + longShell + "\n",
			want:  []string{longShell},
		},
		{
			name:  "yaml sequence preserves spaces inside items",
			value: "- /bin/sh\n- -c\n- echo hello world\n",
			want:  []string{"/bin/sh", "-c", "echo hello world"},
		},
		{
			name:  "json sequence remains supported",
			value: `["/bin/sh","-c","echo hello world"]`,
			want:  []string{"/bin/sh", "-c", "echo hello world"},
		},
		{
			name:  "legacy plain string is one argv item",
			value: "npm start -- --port 3000",
			want:  []string{"npm start -- --port 3000"},
		},
		{
			name:    "yaml sequence rejects non string items",
			value:   "- /bin/sh\n- 123\n",
			wantErr: true,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := parseStringSequenceAttribute(tt.value)
			if tt.wantErr {
				if err == nil {
					t.Fatal("expected error")
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if !reflect.DeepEqual(got, tt.want) {
				t.Fatalf("parseStringSequenceAttribute() = %#v, want %#v", got, tt.want)
			}
		})
	}
}


func TestCreateArgsLegacyFallback(t *testing.T) {
	tests := []struct {
		name string
		cmd  string
		envs []corev1.EnvVar
		want []string
	}{
		{
			name: "slug start command stays space separated",
			cmd:  "start web",
			want: []string{"start", "web"},
		},
		{
			name: "quoted legacy shell command stays intact",
			cmd:  `sh -c "echo ${GREETING} && nginx -g 'daemon off;'"`,
			envs: []corev1.EnvVar{{Name: "GREETING", Value: "QA-RUN-START-OK"}},
			want: []string{"sh", "-c", "echo QA-RUN-START-OK && nginx -g 'daemon off;'"},
		},
		{
			name: "unterminated quote falls back without panic",
			cmd:  `sh -c "unterminated`,
			want: []string{"sh", "-c", `"unterminated`},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := createArgs(&dbmodel.VersionInfo{Cmd: tt.cmd}, tt.envs)
			if !reflect.DeepEqual(got, tt.want) {
				t.Fatalf("createArgs() = %#v, want %#v", got, tt.want)
			}
		})
	}
}
