package offlineupgrade

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"path/filepath"
	"strings"
	"time"

	"github.com/goodrain/rainbond/util/cnbruntime"
	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func (s *Service) podMatchesTarget(ctx context.Context, pod *corev1.Pod, target string) bool {
	ref, err := name.ParseReference(target)
	if err != nil {
		return false
	}
	options, err := s.registryOptions(ctx)
	if err != nil {
		return false
	}
	desc, err := remote.Get(ref, options...)
	if err != nil {
		return false
	}
	allowed := map[string]bool{desc.Digest.String(): true}
	if index, e := desc.ImageIndex(); e == nil {
		manifest, e := index.IndexManifest()
		if e != nil {
			return false
		}
		for _, entry := range manifest.Manifests {
			allowed[entry.Digest.String()] = true
		}
	}
	for _, c := range pod.Spec.Containers {
		if c.Image != target {
			continue
		}
		for _, status := range pod.Status.ContainerStatuses {
			if status.Name != c.Name || !status.Ready {
				continue
			}
			for digest := range allowed {
				if strings.Contains(status.ImageID, digest) {
					return true
				}
			}
		}
	}
	return false
}

// verifyEnvironment performs actual native lifecycle builds and runs the resulting
// images. Test workloads use fixed source with no customer source or credentials.
func (s *Service) verifyEnvironment(ctx context.Context, op *Operation, snapshot *cnbruntime.Snapshot) error {
	nodes, err := s.chaosNodes(ctx)
	if err != nil {
		return err
	}
	tested := map[string]bool{}
	for _, node := range nodes {
		for lang, arches := range snapshot.Architectures {
			supported := false
			for _, arch := range arches {
				supported = supported || arch == node.Arch
			}
			key := node.Arch + "-" + lang
			if !supported || tested[key] {
				continue
			}
			if err = s.verifyLanguage(ctx, op, snapshot, node, lang); err != nil {
				return fmt.Errorf("%s %s sample failed: %w", lang, node.Arch, err)
			}
			tested[key] = true
		}
	}
	return s.progress(ctx, op.ID, "sample_builds_verified", fmt.Sprintf("%d native language/architecture builds and runs passed", len(tested)))
}
func (s *Service) verifyLanguage(ctx context.Context, op *Operation, snap *cnbruntime.Snapshot, node chaosNode, lang string) error {
	files, binaries, err := sampleSource(lang, snap)
	if err != nil {
		return err
	}
	suffix := fingerprint(op.ID + node.Arch + lang)[:20]
	cmName := "rbd-offline-smoke-" + suffix
	cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: cmName, Namespace: s.Config.Namespace}, Data: files, BinaryData: binaries}
	if _, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Create(ctx, cm, metav1.CreateOptions{}); err != nil && !apierrors.IsAlreadyExists(err) {
		return err
	}
	apiPod, err := s.sourcePod(ctx)
	if err != nil {
		return err
	}
	runner, err := s.runnerImage(ctx, apiPod)
	if err != nil {
		return err
	}
	pullSecrets, err := s.registryPullSecrets(ctx, apiPod)
	if err != nil {
		return err
	}
	role := "builder"
	runRole := "run"
	if lang == "php" {
		role = "php_builder"
		runRole = "php_run"
	}
	image := strings.TrimSuffix(s.Config.Registry, "/") + "/offline-smoke-" + suffix + ":verified"
	jobName := cmName + fmt.Sprintf("-%d", op.Attempt)
	zero := int32(0)
	noToken := false
	deadline := int64(20 * 60)
	uid := int64(0)
	group := int64(1000)
	var dataVolume corev1.Volume
	found := false
	for _, v := range node.Pod.Spec.Volumes {
		for _, c := range node.Pod.Spec.Containers {
			for _, m := range c.VolumeMounts {
				if m.MountPath == "/grdata" && m.Name == v.Name {
					dataVolume = *v.DeepCopy()
					dataVolume.Name = "grdata"
					if dataVolume.HostPath != nil {
						mirror := snap.DependencyMirrors[node.Arch]
						relative := strings.TrimPrefix(mirror, "file://../../../../grdata/")
						if relative == mirror || !strings.HasPrefix(relative, "cnb") || strings.Contains(relative, "..") {
							return fmt.Errorf("offline verification requires a retained local dependency path")
						}
						dataVolume.HostPath.Path = filepath.Join(dataVolume.HostPath.Path, relative)
						t := corev1.HostPathDirectory
						dataVolume.HostPath.Type = &t
						found = true
					}
				}
			}
		}
	}
	if !found {
		return fmt.Errorf("grdata mount unavailable")
	}
	// The existing cluster registry credentials are projected read-only only for the lifecycle push.
	credential, err := s.registryCredential(ctx, pullSecrets)
	if err != nil {
		return err
	}
	items := []corev1.KeyToPath{{Key: corev1.DockerConfigJsonKey, Path: "config.json"}}
	volumes := []corev1.Volume{{Name: "source", VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: cmName}}}}, {Name: "workspace", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}, {Name: "layers", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}, {Name: "platform", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}, dataVolume, {Name: "registry", VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: credential, Items: items}}}}
	if credential == "" {
		for i := range volumes {
			if volumes[i].Name == "registry" {
				volumes[i].Secret = nil
				volumes[i].EmptyDir = &corev1.EmptyDirVolumeSource{}
			}
		}
	}
	env := []corev1.EnvVar{{Name: "CNB_PLATFORM_API", Value: "0.13"}, {Name: "CNB_REGISTRY_AUTH", Value: ""}}
	version := ""
	for _, v := range snap.Languages[lang] {
		if v.Default {
			version = v.Version
		}
	}
	keys := map[string]string{"java": "BP_JVM_VERSION", "nodejs": "BP_NODE_VERSION", "python": "BP_CPYTHON_VERSION", "golang": "BP_GO_VERSION", "dotnet": "BP_DOTNET_FRAMEWORK_VERSION", "php": "BP_PHP_VERSION"}
	// Only fixed variable names are used in this script; values are passed as env, never interpolated shell source.
	initEnv := []corev1.EnvVar{{Name: "RUNTIME_KEY", Value: keys[lang]}, {Name: "RUNTIME_VERSION", Value: version}, {Name: "DEPENDENCY_MIRROR", Value: snap.DependencyMirrors[node.Arch]}}
	init := corev1.Container{Name: "source", Image: runner, Command: []string{"/bin/sh", "-ec"}, Args: []string{`cp -RL /source/. /workspace/; chmod -R a+rwX /workspace; mkdir -p /platform/env; printf '%s' "$RUNTIME_VERSION" > "/platform/env/$RUNTIME_KEY"; printf '%s' "$DEPENDENCY_MIRROR" > /platform/env/BP_DEPENDENCY_MIRROR; chmod -R a+rX /platform`}, Env: initEnv, VolumeMounts: []corev1.VolumeMount{{Name: "source", MountPath: "/source", ReadOnly: true}, {Name: "workspace", MountPath: "/workspace"}, {Name: "platform", MountPath: "/platform"}}, SecurityContext: &corev1.SecurityContext{RunAsUser: &uid}}
	ca, err := s.registryCertificates(ctx)
	if err != nil {
		return err
	}
	caMounts := []corev1.VolumeMount{}
	if len(ca) > 0 {
		caName := cmName + "-ca"
		_, err = s.Kube.CoreV1().ConfigMaps(s.Config.Namespace).Create(ctx, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: caName, Namespace: s.Config.Namespace}, Data: map[string]string{"ca.crt": string(ca)}}, metav1.CreateOptions{})
		if err != nil && !apierrors.IsAlreadyExists(err) {
			return err
		}
		volumes = append(volumes, corev1.Volume{Name: "registry-ca", VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: caName}}}})
		caMounts = append(caMounts, corev1.VolumeMount{Name: "registry-ca", MountPath: "/registry-ca", ReadOnly: true})
		env = append(env, corev1.EnvVar{Name: "SSL_CERT_FILE", Value: "/registry-ca/ca.crt"})
	}
	aliases, err := s.hostAliases(ctx)
	if err != nil {
		return err
	}
	creator := corev1.Container{Name: "build", Image: snap.Images[role], Command: []string{"/lifecycle/creator"}, Args: []string{"-app=/workspace", "-layers=/layers", "-platform=/platform", "-run-image=" + snap.Images[runRole], image}, Env: env, SecurityContext: &corev1.SecurityContext{RunAsUser: &group}, VolumeMounts: []corev1.VolumeMount{{Name: "workspace", MountPath: "/workspace"}, {Name: "layers", MountPath: "/layers"}, {Name: "platform", MountPath: "/platform", ReadOnly: true}, {Name: "grdata", MountPath: "/grdata/" + strings.TrimPrefix(snap.DependencyMirrors[node.Arch], "file://../../../../grdata/"), ReadOnly: true}, {Name: "registry", MountPath: "/home/cnb/.docker", ReadOnly: true}}}
	creator.VolumeMounts = append(creator.VolumeMounts, caMounts...)
	job := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: jobName, Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-operation": op.ID}}, Spec: batchv1.JobSpec{BackoffLimit: &zero, ActiveDeadlineSeconds: &deadline, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{NodeName: node.Name, HostAliases: aliases, AutomountServiceAccountToken: &noToken, RestartPolicy: corev1.RestartPolicyNever, ImagePullSecrets: pullSecrets, SecurityContext: &corev1.PodSecurityContext{FSGroup: &group}, InitContainers: []corev1.Container{init}, Containers: []corev1.Container{creator}, Volumes: volumes}}}}
	if _, err = s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, job, metav1.CreateOptions{}); err != nil && !apierrors.IsAlreadyExists(err) {
		return err
	}
	if err = s.waitJob(ctx, jobName); err != nil {
		return err
	}
	runName := jobName + "-run"
	run := &batchv1.Job{ObjectMeta: metav1.ObjectMeta{Name: runName, Namespace: s.Config.Namespace, Labels: map[string]string{"rainbond.io/offline-operation": op.ID}}, Spec: batchv1.JobSpec{BackoffLimit: &zero, ActiveDeadlineSeconds: &deadline, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{NodeName: node.Name, HostAliases: aliases, AutomountServiceAccountToken: &noToken, RestartPolicy: corev1.RestartPolicyNever, ImagePullSecrets: pullSecrets, Containers: []corev1.Container{{Name: "verify", Image: image}}}}}}
	if _, err = s.Kube.BatchV1().Jobs(s.Config.Namespace).Create(ctx, run, metav1.CreateOptions{}); err != nil && !apierrors.IsAlreadyExists(err) {
		return err
	}
	if err = s.waitJob(ctx, runName); err != nil {
		return err
	}
	pods, err := s.Kube.CoreV1().Pods(s.Config.Namespace).List(ctx, metav1.ListOptions{LabelSelector: "job-name=" + runName})
	if err != nil || len(pods.Items) != 1 {
		return fmt.Errorf("sample run result unavailable")
	}
	stream, err := s.Kube.CoreV1().Pods(s.Config.Namespace).GetLogs(pods.Items[0].Name, &corev1.PodLogOptions{Container: "verify"}).Stream(ctx)
	if err != nil {
		return err
	}
	defer stream.Close()
	raw, err := io.ReadAll(io.LimitReader(stream, 64<<10))
	if err != nil || !strings.Contains(string(raw), "offline-smoke-ok") {
		return fmt.Errorf("sample did not return the expected runtime result")
	}
	return nil
}
func (s *Service) waitJob(ctx context.Context, name string) error {
	return waitUntil(ctx, 21*time.Minute, func() (bool, error) {
		job, err := s.Kube.BatchV1().Jobs(s.Config.Namespace).Get(ctx, name, metav1.GetOptions{})
		if err != nil {
			return false, err
		}
		if job.Status.Failed > 0 {
			return false, fmt.Errorf("sample job %s failed; inspect its pod logs", name)
		}
		return job.Status.Succeeded == 1, nil
	})
}
func sampleSource(lang string, snap *cnbruntime.Snapshot) (map[string]string, map[string][]byte, error) {
	files := map[string]string{}
	binaryFiles := map[string][]byte{}
	switch lang {
	case "nodejs":
		files["package.json"] = `{"name":"offline-smoke","version":"1.0.0","scripts":{"start":"node smoke.js"}}`
		files["smoke.js"] = `console.log("offline-smoke-ok")`
		files["Procfile"] = "web: node smoke.js\n"
	case "python":
		files["requirements.txt"] = ""
		files["smoke.py"] = "print('offline-smoke-ok')\n"
		files["Procfile"] = "web: python smoke.py\n"
	case "golang":
		files["go.mod"] = "module offline-smoke\n\ngo 1.20\n"
		files["main.go"] = "package main\nimport \"fmt\"\nfunc main(){fmt.Println(\"offline-smoke-ok\")}\n"
	case "php":
		files["composer.json"] = `{"name":"rainbond/offline-smoke","require":{"php":"*"}}`
		files["smoke.php"] = "<?php echo 'offline-smoke-ok';\n"
		files["Procfile"] = "web: php smoke.php\n"
	case "dotnet":
		version := ""
		for _, v := range snap.Languages[lang] {
			if v.Default {
				version = strings.Split(v.Version, ".")[0]
			}
		}
		files["smoke.csproj"] = `<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net` + version + `.0</TargetFramework></PropertyGroup></Project>`
		files["Program.cs"] = `class Program { static void Main() { System.Console.WriteLine("offline-smoke-ok"); } }`
	case "java":
		binaryFiles["smoke.jar"] = sampleJavaJar()
	default:
		return nil, nil, fmt.Errorf("unsupported sample language")
	}
	return files, binaryFiles, nil
}

// sampleJavaJar contains a deterministic Java 8 class that prints the verification marker.
// Producing class-file bytes avoids Maven plugins or other application dependencies.
func sampleJavaJar() []byte {
	var class bytes.Buffer
	write := func(v interface{}) { _ = binary.Write(&class, binary.BigEndian, v) }
	utf := func(s string) { write(uint8(1)); write(uint16(len(s))); class.WriteString(s) }
	pair := func(tag uint8, a, b uint16) { write(tag); write(a); write(b) }
	one := func(tag uint8, a uint16) { write(tag); write(a) }
	write(uint32(0xcafebabe))
	write(uint16(0))
	write(uint16(52))
	write(uint16(26))
	utf("Main")
	one(7, 1)
	utf("java/lang/Object")
	one(7, 3)
	utf("<init>")
	utf("()V")
	utf("Code")
	pair(12, 5, 6)
	pair(10, 4, 8)
	utf("main")
	utf("([Ljava/lang/String;)V")
	utf("java/lang/System")
	one(7, 12)
	utf("out")
	utf("Ljava/io/PrintStream;")
	pair(12, 14, 15)
	pair(9, 13, 16)
	utf("java/io/PrintStream")
	one(7, 18)
	utf("println")
	utf("(Ljava/lang/String;)V")
	pair(12, 20, 21)
	pair(10, 19, 22)
	utf("offline-smoke-ok")
	one(8, 24)
	write(uint16(0x21))
	write(uint16(2))
	write(uint16(4))
	write(uint16(0))
	write(uint16(0))
	write(uint16(2))
	method := func(access, name, desc, stack uint16, code []byte) {
		write(access)
		write(name)
		write(desc)
		write(uint16(1))
		write(uint16(7))
		write(uint32(len(code) + 12))
		write(stack)
		write(uint16(1))
		write(uint32(len(code)))
		class.Write(code)
		write(uint16(0))
		write(uint16(0))
	}
	method(1, 5, 6, 1, []byte{0x2a, 0xb7, 0, 9, 0xb1})
	method(9, 10, 11, 2, []byte{0xb2, 0, 17, 0x12, 25, 0xb6, 0, 23, 0xb1})
	write(uint16(0))
	var archive bytes.Buffer
	z := zip.NewWriter(&archive)
	manifest, _ := z.Create("META-INF/MANIFEST.MF")
	_, _ = manifest.Write([]byte("Manifest-Version: 1.0\r\nMain-Class: Main\r\n\r\n"))
	main, _ := z.Create("Main.class")
	_, _ = main.Write(class.Bytes())
	_ = z.Close()
	return archive.Bytes()
}
