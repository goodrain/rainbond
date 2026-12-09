"""Offline behavior guards for the pinned, architecture-aware helper candidate workflow."""
import copy
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/base-registry-helper-candidate.yml"
SOURCE = "c621332e78f57f1005789b0fe518057323e5f425"
NATIVE = "registry.cn-hangzhou.aliyuncs.com/goodrain/registry@sha256:b8014b3c3766db8e581432d79ea10efaf209e2d6025ba2e07421a1fa0fb1507c"
IMAGE = "registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-registry-gc:base-4.0.5-c621332-b8014b3c-amd64"


class CandidateWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        cls.steps = cls.workflow["jobs"]["helper"]["steps"]
        code = next(s["run"] for s in cls.steps if s["name"] == "Prepare immutable candidate guard")
        cls.guard = types.ModuleType("candidate_guard")
        exec(compile(code.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0], "candidate_guard", "exec"), cls.guard.__dict__)

    def setUp(self):
        self.environment = patch.dict(os.environ, {
            "SOURCE_COMMIT": SOURCE, "ARCHITECTURE": "amd64", "PLATFORM": "linux/amd64",
            "NATIVE_REGISTRY_IMAGE": NATIVE, "CANDIDATE_IMAGE": IMAGE,
            "CANDIDATE_TAG": IMAGE.rsplit(":", 1)[1], "LOCAL_IMAGE": "base-registry-helper:" + IMAGE.rsplit(":", 1)[1],
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def config(self):
        return {"os": "linux", "architecture": os.environ["ARCHITECTURE"], "config": {"Labels": {
            "org.opencontainers.image.revision": SOURCE,
            "org.opencontainers.image.source": "https://github.com/goodrain/rainbond",
            "org.opencontainers.image.version": os.environ["CANDIDATE_TAG"],
            "io.rainbond.native-registry-image": os.environ["NATIVE_REGISTRY_IMAGE"],
            "io.rainbond.build-workflow-revision": "f" * 40,
        }}}

    def test_only_fixed_release_branch_and_helper_job(self):
        self.assertEqual(self.workflow["on"]["push"], {"branches": ["codex/base-helper-image-c621-20261208"]})
        inputs = self.workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["architecture"]["options"], ["amd64", "arm64"])
        condition = self.workflow["jobs"]["helper"]["if"]
        self.assertIn("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'", condition)
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/codex/base-helper-image-c621-20261208'", condition)
        self.assertEqual(self.workflow["jobs"]["helper"]["environment"], "release-v6")
        self.assertEqual(set(self.workflow["jobs"]), {"helper"})
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertIn("github.repository == 'goodrain/rainbond'", self.workflow["jobs"]["helper"]["if"])
        self.assertFalse(any(s.get("with", {}).get("push") == "true" for s in self.steps))

    def test_checked_out_source_native_and_single_candidate_are_fixed(self):
        checkout = next(s for s in self.steps if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["ref"], SOURCE)
        self.assertEqual(self.guard.resolve_inputs("amd64", "")["CANDIDATE_IMAGE"], IMAGE)
        self.assertEqual(self.guard.resolve_inputs("amd64", "")["NATIVE_REGISTRY_IMAGE"], NATIVE)
        build = next(s for s in self.steps if s.get("uses", "").startswith("docker/build-push-action@"))
        self.assertEqual(build["with"]["platforms"], "${{ env.PLATFORM }}")
        self.assertEqual(build["with"]["push"], "false")
        self.assertEqual(build["with"]["load"], "true")
        self.assertEqual(build["with"]["file"], "hack/contrib/docker/registry-gc/Dockerfile")

    def test_existing_image_must_match_both_provenance_and_architecture(self):
        self.guard.validate_config(self.config())
        for field in ("org.opencontainers.image.revision", "io.rainbond.native-registry-image", "org.opencontainers.image.version", "org.opencontainers.image.source", "io.rainbond.build-workflow-revision"):
            obj = copy.deepcopy(self.config()); obj["config"]["Labels"][field] = "different"
            with self.subTest(field=field), self.assertRaises(self.guard.GuardError):
                self.guard.validate_config(obj)
        for field, value in (("architecture", "arm64"), ("os", "windows")):
            obj = self.config(); obj[field] = value
            with self.subTest(field=field), self.assertRaises(self.guard.GuardError):
                self.guard.validate_config(obj)

    def test_only_exact_image_not_found_allows_new_push(self):
        for error in (f"ERROR: {IMAGE}: not found\n", f"{IMAGE}: not found\n"):
            with patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", error)):
                self.assertEqual(self.guard.inspect_candidate(), {"exists": False})
        for error in ("unauthorized", "TLS handshake timeout", "manifest unknown", f"ERROR: {IMAGE}: not found\nunauthorized"):
            with self.subTest(error=error), patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", error)):
                with self.assertRaises(self.guard.GuardError):
                    self.guard.inspect_candidate()

    def test_existing_image_receipt_is_digest_bound(self):
        digest = "sha256:" + "a" * 64
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": digest, "mediaType": "application/vnd.oci.image.manifest.v1+json"}), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(self.config()), "")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses) as run:
            self.assertEqual(self.guard.inspect_candidate(), {"exists": True, "digest": digest, "build_workflow_commit": "f" * 40})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[1].args[0][4], IMAGE.rsplit(":", 1)[0] + "@" + digest)
        responses[0] = subprocess.CompletedProcess([], 0, json.dumps({"digest": "not-a-digest"}), "")
        with patch.object(self.guard.subprocess, "run", side_effect=responses):
            with self.assertRaises(self.guard.GuardError):
                self.guard.inspect_candidate()

    def test_mutable_tag_cannot_supply_other_digest_provenance(self):
        digest = "sha256:" + "b" * 64
        other_config = self.config()
        other_config["config"]["Labels"]["org.opencontainers.image.revision"] = "another-source"
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": digest, "mediaType": "application/vnd.oci.image.manifest.v1+json"}), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(other_config), "")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses) as run:
            with self.assertRaises(self.guard.GuardError):
                self.guard.inspect_candidate()
            self.assertEqual(run.call_args_list[1].args[0][4], IMAGE.rsplit(":", 1)[0] + "@" + digest)

    def test_smoke_is_no_network_no_mounts_and_before_push(self):
        smoke = next(s for s in self.steps if s["name"] == "Prepare isolated native smoke")["run"]
        self.assertIn("--network none", smoke)
        self.assertIn("--read-only", smoke)
        self.assertNotIn("--mount", smoke); self.assertNotIn(" -v ", smoke)
        self.assertIn("--tmpfs /tmp:rw,noexec,nosuid,nodev,size=1m", smoke)
        self.assertIn("garbage-collect --dry-run /tmp/registry-smoke.yml", smoke)
        self.assertIn("/bin/registry", smoke); self.assertIn("--version", smoke)
        self.assertIn("/registry-gc", smoke); self.assertIn("/registry-coordinator", smoke)
        self.assertIn("--help", smoke); self.assertIn('test "$status" -eq 1', smoke)
        names = [s.get("name") for s in self.steps]
        self.assertLess(names.index("Smoke candidate without data or network"), names.index("Push only a still-absent candidate"))
        push = next(s for s in self.steps if s["name"] == "Push only a still-absent candidate")
        self.assertIn("steps.before.outputs.exists == 'false'", push["if"])
        self.assertIn("steps.before_publish.outputs.exists == 'false'", push["if"])
        self.assertNotIn("v6.9.10-release", WORKFLOW.read_text())

    def test_push_does_not_trigger_another_existing_workflow(self):
        branch = "codex/base-helper-image-c621-20261208"
        for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
            if path == WORKFLOW:
                continue
            workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            events = workflow.get("on", {})
            if isinstance(events, str):
                self.assertNotEqual(events, "push", path.name)
                continue
            if isinstance(events, list):
                self.assertNotIn("push", events, path.name)
                continue
            if "push" not in events:
                continue
            push = events["push"]
            self.assertIsInstance(push, dict, path.name)
            self.assertTrue(push.get("branches"), path.name + " has unrestricted push")
            self.assertFalse(any(fnmatch.fnmatchcase(branch, pattern) for pattern in push["branches"]), path.name)

    def test_all_run_blocks_are_valid_bash(self):
        for step in self.steps:
            if "run" in step:
                result = subprocess.run(["bash", "-n"], input=step["run"], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, step["name"] + ": " + result.stderr)

    def test_actual_smoke_script_rejects_wrong_native_or_executable_behavior(self):
        body = next(s["run"] for s in self.steps if s["name"] == "Prepare isolated native smoke")
        smoke = body.split("<<'SH'\n", 1)[1].split("\nSH", 1)[0].replace('\nsmoke_image "$@"', "")
        with tempfile.TemporaryDirectory(prefix="helper-workflow-local-", dir="/private/tmp") as temp:
            directory = Path(temp)
            docker = directory / "docker"
            docker.write_text("#!" + sys.executable + "\n" + '''import os, sys
args = sys.argv[1:]
assert args[:1] == ['run'] and '--network' in args and '--read-only' in args
assert args[args.index('--platform') + 1] == os.environ['PLATFORM']
assert '--mount' not in args and '-v' not in args
binary = args[args.index('--entrypoint') + 1]
if binary == '/bin/registry':
    assert args[-1] == '--version'
    stream = sys.stderr if os.environ.get('NATIVE_STDERR') == 'true' else sys.stdout
    print(os.environ.get('NATIVE_OUTPUT', 'registry ' + os.environ.get('NATIVE_SOURCE', 'github.com/docker/distribution') + ' v' + os.environ['NATIVE_VERSION']), file=stream)
    if os.environ.get('NATIVE_EXIT', '0') != '0':
        print('synthetic-private-content-must-not-leak', file=sys.stderr)
    raise SystemExit(int(os.environ.get('NATIVE_EXIT', '0')))
if binary == '/bin/sh':
    assert '--tmpfs' in args and 'garbage-collect --dry-run /tmp/registry-smoke.yml' in args[-1]
    assert '/tmp/registry-data' in args[-1] and '/tmp/registry-smoke.yml' in args[-1]
    assert 'mkdir -p /tmp/registry-data/docker/registry/v2/repositories /tmp/registry-data/docker/registry/v2/blobs' in args[-1]
    print(os.environ.get('GC_SUMMARY', '0 blobs marked, 0 blobs and 0 manifests eligible for deletion'))
    raise SystemExit(int(os.environ.get('GC_EXIT', '0')))
assert args[-1] == '--help'
messages = {'/registry-gc': 'GC executor did not complete; inspect the recorded operation before taking further action', '/registry-coordinator': 'Registry coordinator startup or serving failed; inspect configuration and readiness'}
print(messages[binary] if os.environ.get('WRONG_REFUSAL') != 'true' else 'synthetic-private-content-must-not-leak', file=sys.stderr)
raise SystemExit(int(os.environ['HELPER_EXIT']))
''')
            docker.chmod(0o700)
            for version, helper_exit, succeeds in (("2.8.3", "1", True), ("2.8.30", "1", False), ("2.8.3-extra", "1", False), ("2.8.4", "1", False), ("2.6.2", "1", False), ("2.8.3", "0", False), ("2.8.3", "127", False)):
                with self.subTest(version=version, helper_exit=helper_exit):
                    environment = {"PATH": temp + os.pathsep + os.defpath, "RUNNER_TEMP": temp, "LOCAL_IMAGE": "synthetic-local-only", "PLATFORM": "linux/arm64", "NATIVE_VERSION": version, "HELPER_EXIT": helper_exit}
                    result = subprocess.run(["bash"], input=smoke + '\nsmoke_image candidate "${LOCAL_IMAGE}"\n', capture_output=True, text=True, env=environment)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                    if not succeeds:
                        self.assertIn("::error::helper-smoke stage=", result.stdout)
            environment = {"PATH": temp + os.pathsep + os.defpath, "RUNNER_TEMP": temp, "LOCAL_IMAGE": "synthetic-local-only", "PLATFORM": "linux/arm64", "NATIVE_VERSION": "2.8.3", "HELPER_EXIT": "1", "NATIVE_STDERR": "true"}
            result = subprocess.run(["bash"], input=smoke + '\nsmoke_image candidate "${LOCAL_IMAGE}"\n', capture_output=True, text=True, env=environment)
            self.assertEqual(result.returncode, 0, "A successful native version on stderr is valid.")
            for platform, output, succeeds in (
                ("linux/amd64", "registry github.com/docker/distribution v2.8.3", True),
                ("linux/amd64", "registry github.com/docker/distribution 2.8.3", True),
                ("linux/arm64", "/bin/registry github.com/docker/distribution 2.8.3", True),
                ("linux/arm64", "/bin/registry github.com/docker/distribution v2.8.3", False),
                ("linux/arm64", "/usr/bin/registry github.com/docker/distribution 2.8.3", False),
                ("linux/arm64", "/bin/registry-extra github.com/docker/distribution 2.8.3", False),
                ("linux/arm64", "/bin/registry github.com/docker/distribution 2.8.30", False),
                ("linux/arm64", "/bin/registry github.com/docker/distribution 2.8.3-extra", False),
                ("linux/arm64", "/bin/registry example.invalid/registry 2.8.3", False),
                ("linux/arm64", "/bin/registry github.com/docker/distribution 2.8.3\nextra", False),
            ):
                with self.subTest(platform=platform, output=output):
                    result = subprocess.run(["bash"], input=smoke + '\nsmoke_image candidate "${LOCAL_IMAGE}"\n', capture_output=True, text=True,
                                            env={**environment, "PLATFORM": platform, "NATIVE_OUTPUT": output})
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                    if not succeeds:
                        self.assertIn("::error::helper-smoke stage=native-version", result.stdout)
            for overrides, expected_stage in (({"NATIVE_EXIT": "125"}, "native-version"), ({"WRONG_REFUSAL": "true"}, "helper-message"), ({"GC_EXIT": "1"}, "native-gc"), ({"GC_SUMMARY": "unexpected GC output"}, "native-gc"), ({"NATIVE_SOURCE": "example.invalid/registry"}, "native-version")):
                result = subprocess.run(["bash"], input=smoke + '\nsmoke_image candidate "${LOCAL_IMAGE}"\n', capture_output=True, text=True, env={**environment, **overrides})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::helper-smoke stage=" + expected_stage, result.stdout)
                self.assertNotIn("synthetic-private-content-must-not-leak", result.stdout + result.stderr)

    def test_prepare_push_ignores_parameter_override_and_dispatch_validates_before_output(self):
        body = next(s["run"] for s in self.steps if s["name"] == "Prepare immutable candidate guard")
        code = body.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        with tempfile.TemporaryDirectory(prefix="helper-prepare-local-", dir="/private/tmp") as temp:
            guard = Path(temp, "guard.py"); guard.write_text(code)
            output = Path(temp, "output.env")
            environment = {"GITHUB_EVENT_NAME": "push", "GITHUB_ENV": str(output),
                           "REQUESTED_ARCHITECTURE": "arm64", "REQUESTED_NATIVE_REGISTRY_IMAGE": "$(id)"}
            result = subprocess.run([sys.executable, str(guard), "prepare"], env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ARCHITECTURE=amd64\n", output.read_text())
            self.assertIn("NATIVE_REGISTRY_IMAGE=" + NATIVE + "\n", output.read_text())
            output.unlink()
            environment["GITHUB_EVENT_NAME"] = "workflow_dispatch"
            for value in ("", NATIVE, "$(id)", NATIVE + "\nOTHER=bad"):
                environment["REQUESTED_NATIVE_REGISTRY_IMAGE"] = value
                result = subprocess.run([sys.executable, str(guard), "prepare"], env=environment, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(output.exists())
                if value and value != NATIVE:
                    self.assertNotIn(value, result.stdout + result.stderr)
            native = NATIVE.split("@", 1)[0] + "@sha256:" + "a" * 64
            environment["REQUESTED_NATIVE_REGISTRY_IMAGE"] = native
            result = subprocess.run([sys.executable, str(guard), "prepare"], env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values, self.guard.resolve_inputs("arm64", native))

    def test_unexpected_metadata_and_settings_fail_closed(self):
        with patch.dict(os.environ, {"PLATFORM": "linux/arm64"}):
            with self.assertRaises(self.guard.GuardError):
                self.guard.settings()
        for value in ("{}", "[]", "null", "invalid-json"):
            with self.subTest(value=value), patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, value, "")):
                with self.assertRaises(self.guard.GuardError):
                    self.guard.inspect_candidate()
                with self.assertRaises(self.guard.GuardError):
                    self.guard.verify_local(os.environ["LOCAL_IMAGE"], candidate=True)
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": "sha256:" + "a" * 64, "mediaType": "application/vnd.oci.image.manifest.v1+json"}), ""),
                     subprocess.CompletedProcess([], 1, "", "error")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses):
            with self.assertRaises(self.guard.GuardError):
                self.guard.inspect_candidate()

    def test_arm_requires_explicit_official_immutable_native(self):
        native = NATIVE.split("@", 1)[0] + "@sha256:" + "a" * 64
        values = self.guard.resolve_inputs("arm64", native)
        self.assertEqual(values["PLATFORM"], "linux/arm64")
        self.assertEqual(values["CANDIDATE_TAG"], "base-4.0.5-c621332-" + "a" * 64 + "-arm64")
        self.assertNotEqual(values["CANDIDATE_IMAGE"], IMAGE)
        for architecture, image in (("arm64", ""), ("arm64", NATIVE), ("armv7", native),
                ("arm64", native + "\n"), ("arm64", native.upper()), ("arm64", "goodrain/registry:2.8.3"),
                ("arm64", native.replace("goodrain/registry", "evil/registry")),
                ("amd64", "$(touch /tmp/injected)"), ("amd64", "`id`"), ("arm64\n", native)):
            with self.subTest(architecture=architecture, image=image), self.assertRaises(self.guard.GuardError):
                self.guard.resolve_inputs(architecture, image)

    def test_arm_candidate_and_native_must_match_selected_platform(self):
        native = NATIVE.split("@", 1)[0] + "@sha256:" + "a" * 64
        with patch.dict(os.environ, self.guard.resolve_inputs("arm64", native)):
            self.guard.validate_config(self.config())
            for architecture in ("amd64", "arm", ""):
                config = self.config(); config["architecture"] = architecture
                with self.subTest(architecture=architecture), self.assertRaises(self.guard.GuardError):
                    self.guard.validate_config(config)
                with self.assertRaises(self.guard.GuardError):
                    self.guard.validate_platform(config)
            config = self.config(); config["os"] = "windows"
            with self.assertRaises(self.guard.GuardError):
                self.guard.validate_platform(config)

    def test_native_digest_and_single_manifest_are_verified(self):
        digest = NATIVE.rsplit("@", 1)[1]
        config = {"os": "linux", "architecture": "amd64"}
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": digest, "mediaType": "application/vnd.oci.image.manifest.v1+json"}), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(config), "")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses):
            self.guard.inspect_native()
        for metadata in ({"digest": "sha256:" + "e" * 64, "mediaType": "application/vnd.oci.image.manifest.v1+json"},
                         {"digest": digest, "mediaType": "application/vnd.oci.image.index.v1+json"},
                         {"digest": digest, "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json"}):
            with self.subTest(metadata=metadata), patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(metadata), "")):
                with self.assertRaises(self.guard.GuardError):
                    self.guard.inspect_native()

    def test_local_candidate_platform_and_labels_are_checked(self):
        config = self.config()
        local = {"Os": config["os"], "Architecture": config["architecture"], "Config": config["config"]}
        with patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps([local]), "")):
            self.guard.verify_local(os.environ["LOCAL_IMAGE"], candidate=True)
        for key, value in (("Architecture", "arm64"), ("Os", "windows"), ("Config", {"Labels": {}})):
            invalid = copy.deepcopy(local); invalid[key] = value
            with self.subTest(key=key), patch.object(self.guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps([invalid]), "")):
                with self.assertRaises(self.guard.GuardError):
                    self.guard.verify_local(os.environ["LOCAL_IMAGE"], candidate=True)

    def test_validation_is_before_login_and_inputs_never_expand_in_shell(self):
        names = [s.get("name") for s in self.steps]
        self.assertLess(names.index("Prepare immutable candidate guard"), names.index("Login to the existing release registry"))
        for step in self.steps:
            self.assertNotIn("${{ inputs.", step.get("run", ""))
            self.assertNotIn("${{ github.event.inputs.", step.get("run", ""))
        self.assertIn("${{ env.CANDIDATE_TAG }}", next(s for s in self.steps if s.get("uses", "").startswith("actions/upload-artifact@"))["with"]["name"])
        final = next(s["run"] for s in self.steps if s["name"] == "Verify published provenance and record immutable receipt")
        self.assertNotIn('"linux/amd64"', final)
        self.assertIn('"architecture": os.environ["PLATFORM"]', final)
        self.assertIn('fields["build_workflow_commit"]', final)

    def test_receipt_records_selected_platform_and_actual_build_revision(self):
        final = next(s["run"] for s in self.steps if s["name"] == "Verify published provenance and record immutable receipt")
        code = final.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        native = NATIVE.split("@", 1)[0] + "@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory(prefix="helper-receipt-local-", dir="/private/tmp") as temp:
            for architecture, image in (("amd64", ""), ("arm64", native)):
                values = self.guard.resolve_inputs(architecture, image)
                Path(temp, "candidate-final.txt").write_text("exists=true\ndigest=sha256:" + "b" * 64 + "\nbuild_workflow_commit=" + "c" * 40 + "\n")
                with patch.dict(os.environ, {**values, "RUNNER_TEMP": temp, "GITHUB_SHA": "d" * 40, "GITHUB_RUN_ID": "123"}):
                    exec(compile(code, "receipt", "exec"), {})
                receipt = json.loads(Path(temp, "registry-helper-candidate.json").read_text())
                with self.subTest(architecture=architecture):
                    self.assertEqual(receipt["architecture"], "linux/" + architecture)
                    self.assertEqual(receipt["candidate_image"], values["CANDIDATE_IMAGE"])
                    self.assertEqual(receipt["native_registry_image"], values["NATIVE_REGISTRY_IMAGE"])
                    self.assertEqual(receipt["native_registry_version"], "2.8.3")
                    self.assertEqual(receipt["native_registry_source"], "github.com/docker/distribution")
                    self.assertEqual(receipt["manifest_digest"], "sha256:" + "b" * 64)
                    self.assertEqual(receipt["build_workflow_commit"], "c" * 40)
                    self.assertEqual(receipt["verification_workflow_commit"], "d" * 40)
                    self.assertNotEqual(receipt["build_workflow_commit"], receipt["verification_workflow_commit"])

    def test_receipt_rechecks_and_smokes_the_resolved_remote_digest(self):
        final = next(s["run"] for s in self.steps if s["name"] == "Verify published provenance and record immutable receipt")
        self.assertIn('docker pull --platform "${PLATFORM}" "${immutable}"', final)
        self.assertIn('bash "${RUNNER_TEMP}/registry_helper_smoke.sh" candidate "${LOCAL_IMAGE}"', final)
        self.assertIn('cmp "${RUNNER_TEMP}/candidate-final.txt" "${RUNNER_TEMP}/candidate-confirmed.txt"', final)
        self.assertLess(final.index('docker pull --platform "${PLATFORM}" "${immutable}"'), final.index('bash "${RUNNER_TEMP}/registry_helper_smoke.sh" candidate "${LOCAL_IMAGE}"'))
        concurrent = next(s for s in self.steps if s["name"] == "Refuse a candidate created concurrently")
        self.assertIn("steps.before_publish.outputs.exists == 'true'", concurrent["if"])
        self.assertIn("exit 1", concurrent["run"])


if __name__ == "__main__":
    unittest.main()
