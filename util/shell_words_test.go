package util

import (
	"reflect"
	"testing"
)

func TestSplitShellWords(t *testing.T) {
	tests := []struct {
		name    string
		input   string
		want    []string
		wantErr bool
	}{
		{
			name:  "simple command",
			input: "start web",
			want:  []string{"start", "web"},
		},
		{
			name:  "double quoted shell command containing single quotes",
			input: `sh -c "echo QA-RUN-START-OK > /usr/share/nginx/html/index.html && nginx -g 'daemon off;'"`,
			want:  []string{"sh", "-c", "echo QA-RUN-START-OK > /usr/share/nginx/html/index.html && nginx -g 'daemon off;'"},
		},
		{
			name:  "line continuations and tabs",
			input: "docker run -d \\\n\t-p 18080:80 \\\r\n  nginx:alpine sh -c 'echo ok'",
			want:  []string{"docker", "run", "-d", "-p", "18080:80", "nginx:alpine", "sh", "-c", "echo ok"},
		},
		{
			name:  "escaped double quote inside double quotes",
			input: `sh -c "echo \"hello world\""`,
			want:  []string{"sh", "-c", `echo "hello world"`},
		},
		{
			name:  "empty quoted argument preserved",
			input: `--entrypoint "" nginx`,
			want:  []string{"--entrypoint", "", "nginx"},
		},
		{
			name:    "unterminated quote returns error",
			input:   `sh -c "echo hello`,
			wantErr: true,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := SplitShellWords(tt.input)
			if tt.wantErr {
				if err == nil {
					t.Fatal("expected error, got nil")
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if !reflect.DeepEqual(got, tt.want) {
				t.Fatalf("SplitShellWords() = %#v, want %#v", got, tt.want)
			}
		})
	}
}
