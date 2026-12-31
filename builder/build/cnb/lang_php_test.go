package cnb

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/goodrain/rainbond/builder/build"
	"github.com/goodrain/rainbond/builder/parser/code"
)

func TestPHPLanguageConfigAnnotations(t *testing.T) {
	re := &build.Request{
		Lang:      code.PHP,
		SourceDir: t.TempDir(),
		BuildEnvs: map[string]string{
			"BP_PHP_VERSION":              "8.3",
			"BUILD_RUNTIMES_SERVER":       "nginx",
			"BP_COMPOSER_VERSION":         "2.7.9",
			"BP_COMPOSER_INSTALL_OPTIONS": "--no-dev",
			"BP_PHP_WEB_DIR":              "public",
			"BUILD_COMPOSER_VENDOR_DIR":   "vendor-custom",
			"BUILD_COMPOSER_FILE":         "composer.custom.json",
			"BUILD_COMPOSER_AUTH":         "{\"http-basic\":{}}",
		},
	}

	if _, ok := getLanguageConfig(re).(*phpConfig); !ok {
		t.Fatal("expected phpConfig for php build")
	}

	annotations := (&Builder{}).buildPlatformAnnotations(re)
	if annotations["cnb-bp-php-version"] != "8.3" {
		t.Fatalf("expected cnb-bp-php-version=8.3, got %q", annotations["cnb-bp-php-version"])
	}
	if annotations["cnb-bp-php-server"] != "nginx" {
		t.Fatalf("expected cnb-bp-php-server=nginx, got %q", annotations["cnb-bp-php-server"])
	}
	if annotations["cnb-bp-composer-version"] != "2.7.9" {
		t.Fatalf("expected cnb-bp-composer-version, got %q", annotations["cnb-bp-composer-version"])
	}
	if annotations["cnb-bp-composer-install-options"] != "--no-dev" {
		t.Fatalf("expected cnb-bp-composer-install-options, got %q", annotations["cnb-bp-composer-install-options"])
	}
	if annotations["cnb-bp-php-web-dir"] != "public" {
		t.Fatalf("expected cnb-bp-php-web-dir, got %q", annotations["cnb-bp-php-web-dir"])
	}
	if annotations["rainbond.io/cnb-language"] != "php" {
		t.Fatalf("expected php debug annotation, got %q", annotations["rainbond.io/cnb-language"])
	}

	envs := (&Builder{}).buildEnvVars(re)
	gotEnv := map[string]string{}
	for _, env := range envs {
		gotEnv[env.Name] = env.Value
	}
	if gotEnv["COMPOSER_VENDOR_DIR"] != "vendor-custom" {
		t.Fatalf("expected COMPOSER_VENDOR_DIR, got %q", gotEnv["COMPOSER_VENDOR_DIR"])
	}
	if gotEnv["COMPOSER"] != "composer.custom.json" {
		t.Fatalf("expected COMPOSER, got %q", gotEnv["COMPOSER"])
	}
	if gotEnv["COMPOSER_AUTH"] != "{\"http-basic\":{}}" {
		t.Fatalf("expected COMPOSER_AUTH, got %q", gotEnv["COMPOSER_AUTH"])
	}
}

func TestPHPLanguageConfigDisablesHTTPSRedirectByDefault(t *testing.T) {
	re := &build.Request{
		Lang:          code.PHP,
		BuildStrategy: "cnb",
		SourceDir:     t.TempDir(),
		BuildEnvs:     map[string]string{},
	}

	if err := validateSupportedBuildParams(re); err != nil {
		t.Fatalf("validateSupportedBuildParams returned error: %v", err)
	}

	annotations := (&Builder{}).buildPlatformAnnotations(re)
	if got := annotations["cnb-bp-php-enable-https-redirect"]; got != "false" {
		t.Fatalf("expected cnb-bp-php-enable-https-redirect=false, got %q", got)
	}
}

// capability_id: rainbond.cnb.php-composer-and-startup
func TestPHPBuildpackServerModes(t *testing.T) {
	for _, tc := range []struct{ server, want string }{
		{"", "nginx"}, {"nginx", "nginx"}, {"apache", "httpd"}, {"httpd", "httpd"}, {"php-server", "php-server"},
	} {
		t.Run("server="+tc.server, func(t *testing.T) {
			re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", SourceDir: t.TempDir(), BuildEnvs: map[string]string{"BUILD_RUNTIMES_SERVER": tc.server}}
			if err := validateSupportedBuildParams(re); err != nil {
				t.Fatal(err)
			}
			annotations := (&Builder{}).buildPlatformAnnotations(re)
			if got := annotations["cnb-bp-php-server"]; got != tc.want {
				t.Fatalf("PHP server annotation = %q, want %q", got, tc.want)
			}
			if key := annotationKeyToBPEnv("cnb-bp-php-server"); key != "BP_PHP_SERVER" {
				t.Fatalf("PHP server platform variable = %q", key)
			}
			if order := getLanguageConfig(re).CustomOrder(re); len(order) != 0 {
				t.Fatal("PHP mode must use the shared builder order")
			}
		})
	}
}

// capability_id: rainbond.cnb.php-composer-and-startup
func TestPHPProcfileRouting(t *testing.T) {
	for _, tc := range []struct {
		name, override, automatic, sourceFile, want, source string
	}{
		{name: "buildpack default"},
		{name: "source Procfile", sourceFile: "web: php artisan serve --host=0.0.0.0", want: "web: php artisan serve --host=0.0.0.0", source: "procfile"},
		{name: "detected command", automatic: "web: php cli.php", want: "web: php cli.php", source: "auto-detected"},
		{name: "explicit command precedes detection and source", override: "web: php app.php", automatic: "web: php cli.php", sourceFile: "web: php old.php", want: "web: php app.php", source: "procfile"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			procfile := filepath.Join(dir, "Procfile")
			if tc.sourceFile != "" {
				if err := os.WriteFile(procfile, []byte(tc.sourceFile), 0600); err != nil {
					t.Fatal(err)
				}
			}
			re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", SourceDir: dir, BuildEnvs: map[string]string{"BUILD_PROCFILE": tc.override, "BUILD_AUTO_PROCFILE": tc.automatic}}
			if err := getLanguageConfig(re).InjectMirrorConfig(re); err != nil {
				t.Fatal(err)
			}
			command, source := resolveProcfileBindingContent(re)
			if command != tc.want || source != tc.source {
				t.Fatalf("PHP start command = %q (%s), want %q (%s)", command, source, tc.want, tc.source)
			}
			annotations := (&Builder{}).buildPlatformAnnotations(re)
			if annotations["rainbond.io/cnb-start-command-source"] != tc.source || annotations["rainbond.io/cnb-start-command-hint"] != tc.want {
				t.Fatalf("PHP start annotations = %v", annotations)
			}
			body, err := os.ReadFile(procfile)
			if tc.sourceFile == "" {
				if !os.IsNotExist(err) {
					t.Fatalf("PHP configuration created a source Procfile: %v", err)
				}
			} else if err != nil || string(body) != tc.sourceFile {
				t.Fatalf("PHP configuration changed source Procfile: %q, %v", body, err)
			}
		})
	}
}

func TestPHPLanguageConfigAutoDetectsPublicWebDir(t *testing.T) {
	t.Run("auto sets public when public/index.php exists without root index", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.MkdirAll(filepath.Join(dir, "public"), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "public", "index.php"), []byte("<?php echo 'ok';"), 0644); err != nil {
			t.Fatal(err)
		}
		re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", SourceDir: dir, BuildEnvs: map[string]string{}}
		annotations := (&Builder{}).buildPlatformAnnotations(re)
		if got := annotations["cnb-bp-php-web-dir"]; got != "public" {
			t.Fatalf("expected cnb-bp-php-web-dir=public, got %q", got)
		}
	})

	t.Run("keeps default when root index.php exists alongside public/index.php", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.MkdirAll(filepath.Join(dir, "public"), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "index.php"), []byte("<?php echo 'root';"), 0644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "public", "index.php"), []byte("<?php echo 'pub';"), 0644); err != nil {
			t.Fatal(err)
		}
		re := &build.Request{Lang: code.PHP, BuildStrategy: "cnb", SourceDir: dir, BuildEnvs: map[string]string{}}
		annotations := (&Builder{}).buildPlatformAnnotations(re)
		if got := annotations["cnb-bp-php-web-dir"]; got != "" {
			t.Fatalf("expected empty cnb-bp-php-web-dir when root index.php exists, got %q", got)
		}
	})

	t.Run("respects explicit BUILD_PHP_WEB_DIR override", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.MkdirAll(filepath.Join(dir, "public"), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "public", "index.php"), []byte("<?php echo 'pub';"), 0644); err != nil {
			t.Fatal(err)
		}
		re := &build.Request{
			Lang:          code.PHP,
			BuildStrategy: "cnb",
			SourceDir:     dir,
			BuildEnvs:     map[string]string{"BUILD_PHP_WEB_DIR": "webroot"},
		}
		annotations := (&Builder{}).buildPlatformAnnotations(re)
		if got := annotations["cnb-bp-php-web-dir"]; got != "webroot" {
			t.Fatalf("expected cnb-bp-php-web-dir=webroot, got %q", got)
		}
	})

	t.Run("skips invalid non-procfile BUILD_AUTO_PROCFILE values", func(t *testing.T) {
		re := &build.Request{
			Lang:          code.Nodejs,
			BuildStrategy: "cnb",
			SourceDir:     t.TempDir(),
			BuildEnvs:     map[string]string{"BUILD_AUTO_PROCFILE": "start", "CNB_START_SCRIPT": "start"},
		}
		if cmd, src := resolveProcfileBindingContent(re); cmd != "" || src != "" {
			t.Fatalf("expected invalid BUILD_AUTO_PROCFILE 'start' to be ignored, got cmd=%q src=%q", cmd, src)
		}
	})
}
