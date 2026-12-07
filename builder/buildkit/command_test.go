package buildkit

import (
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestDaemonlessCommandPreservesArgumentsAndDaemonSelection(t *testing.T) {
	tests := []struct {
		name       string
		wrapper    bool
		relative   bool
		currentDir bool
		explicit   bool
		buildkitd  string
	}{
		{name: "official wrapper", wrapper: true},
		{name: "legacy image without wrapper"},
		{name: "explicit daemon takes precedence", wrapper: true, explicit: true, buildkitd: "/configured/buildkitd"},
		{name: "explicit empty daemon remains explicit", wrapper: true, explicit: true},
		{name: "relative PATH uses the selected wrapper", wrapper: true, relative: true},
		{name: "current directory PATH uses the selected wrapper", wrapper: true, currentDir: true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			root, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			tools := filepath.Join(root, "tool dir")
			if err := os.Mkdir(tools, 0700); err != nil {
				t.Fatal(err)
			}
			capture := `#!/bin/sh
if [ "${RUN_WRAPPER:-}" = 1 ]; then
    $BUILDKITD --daemon-check || exit $?
fi
if [ "${BUILDKITD+x}" = x ]; then
    printf '%s\000%s\000' set "$BUILDKITD"
else
    printf '%s\000%s\000' unset ""
fi
printf '%s\000' "$(pwd -P)"
for value in "$@"; do
    printf '%s\000' "$value"
done
`
			if err := os.WriteFile(filepath.Join(tools, "buildctl-daemonless.sh"), []byte(capture), 0700); err != nil {
				t.Fatal(err)
			}
			wrapper := filepath.Join(tools, "buildkitd-entrypoint")
			if test.wrapper {
				// The launch adapter selects the daemon for daemonless; it must not
				// execute the daemon wrapper directly or append a buildkitd argument.
				wrapperScript := "#!/bin/sh\n[ \"$#\" -eq 1 ] && [ \"$1\" = --daemon-check ] || exit 97\nprintf selected > \"$WRAPPER_RESULT\"\n"
				if err := os.WriteFile(wrapper, []byte(wrapperScript), 0700); err != nil {
					t.Fatal(err)
				}
			}
			args := []string{
				"build", "--frontend", "dockerfile.v0",
				"--local", "context=/workspace/source with spaces",
				"--opt", "build-arg:VALUE=$(printf substituted); `printf backtick` $HOME ' \" * ? [x]",
				"--output", "type=image,name=registry.example/app:1,push=true,compression=uncompressed",
				"--export-cache", "type=local,dest=/cache directory",
				"--import-cache", "type=registry,ref=registry.example/app:cache",
				"value\nwith newline", "",
			}
			path := tools
			directory := root
			if test.relative {
				path = "tool dir"
			}
			if test.currentDir {
				path = "."
				directory = tools
			}
			command := DaemonlessCommand()
			cmd := exec.Command(command[0], append(command[1:], args...)...)
			cmd.Dir = directory
			cmd.Env = []string{"PATH=" + path, "LC_ALL=C"}
			if test.wrapper && !test.explicit {
				cmd.Env = append(cmd.Env, "RUN_WRAPPER=1", "WRAPPER_RESULT="+filepath.Join(root, "wrapper-result"))
			}
			if test.explicit {
				cmd.Env = append(cmd.Env, "BUILDKITD="+test.buildkitd)
			}
			output, err := cmd.CombinedOutput()
			if err != nil {
				t.Fatalf("daemonless command failed: %v\n%s", err, output)
			}
			fields := strings.Split(strings.TrimSuffix(string(output), "\x00"), "\x00")
			if len(fields) < 3 {
				t.Fatalf("missing daemonless capture: %q", output)
			}
			wantState, wantDaemon := "unset", ""
			if test.wrapper {
				wantState, wantDaemon = "set", "buildkitd-entrypoint"
			}
			if test.explicit {
				wantState, wantDaemon = "set", test.buildkitd
			}
			if fields[0] != wantState || fields[1] != wantDaemon {
				t.Fatalf("daemon selection = (%q, %q), want (%q, %q)", fields[0], fields[1], wantState, wantDaemon)
			}
			if fields[2] != directory {
				t.Fatalf("working directory changed: got %q, want %q", fields[2], directory)
			}
			if !reflect.DeepEqual(fields[3:], args) {
				t.Fatalf("build arguments changed:\n got: %#v\nwant: %#v", fields[3:], args)
			}
			if test.wrapper && !test.explicit {
				if data, err := os.ReadFile(filepath.Join(root, "wrapper-result")); err != nil || string(data) != "selected" {
					t.Fatalf("daemonless did not execute the selected wrapper: %q, %v", data, err)
				}
			}
		})
	}
}
