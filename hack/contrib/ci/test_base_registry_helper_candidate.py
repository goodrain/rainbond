"""Offline behavior guards for the fixed Registry helper candidate workflow."""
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

    def config(self):
        return {"os": "linux", "architecture": "amd64", "config": {"Labels": {
            "org.opencontainers.image.revision": SOURCE,
            "org.opencontainers.image.source": "https://github.com/goodrain/rainbond",
            "org.opencontainers.image.version": IMAGE.rsplit(":", 1)[1],
            "io.rainbond.native-registry-image": NATIVE,
        }}}

    def test_only_fixed_release_branch_and_helper_job(self):
        self.assertEqual(self.workflow["on"], {"push": {"branches": ["codex/base-helper-image-c621-20261208"]}})
        self.assertEqual(set(self.workflow["jobs"]), {"helper"})
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertIn("github.repository == 'goodrain/rainbond'", self.workflow["jobs"]["helper"]["if"])
        self.assertFalse(any(s.get("with", {}).get("push") == "true" for s in self.steps))

    def test_checked_out_source_native_and_single_candidate_are_fixed(self):
        checkout = next(s for s in self.steps if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["ref"], SOURCE)
        self.assertEqual(self.workflow["env"]["CANDIDATE_IMAGE"], IMAGE)
        self.assertEqual(self.workflow["env"]["NATIVE_REGISTRY_IMAGE"], NATIVE)
        build = next(s for s in self.steps if s.get("uses", "").startswith("docker/build-push-action@"))
        self.assertEqual(build["with"]["platforms"], "linux/amd64")
        self.assertEqual(build["with"]["push"], "false")
        self.assertEqual(build["with"]["load"], "true")
        self.assertEqual(build["with"]["file"], "hack/contrib/docker/registry-gc/Dockerfile")

    def test_existing_image_must_match_both_provenance_and_architecture(self):
        self.guard.validate_config(self.config())
        for field in ("org.opencontainers.image.revision", "io.rainbond.native-registry-image", "org.opencontainers.image.version"):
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
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": digest}), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(self.config()), "")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses) as run:
            self.assertEqual(self.guard.inspect_candidate(), {"exists": True, "digest": digest})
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
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"digest": digest}), ""),
                     subprocess.CompletedProcess([], 0, json.dumps(other_config), "")]
        with patch.object(self.guard.subprocess, "run", side_effect=responses) as run:
            with self.assertRaises(self.guard.GuardError):
                self.guard.inspect_candidate()
            self.assertEqual(run.call_args_list[1].args[0][4], IMAGE.rsplit(":", 1)[0] + "@" + digest)

    def test_smoke_is_no_network_no_mounts_and_before_push(self):
        smoke = next(s for s in self.steps if s["name"] == "Smoke candidate without data or network")["run"]
        self.assertIn("--network none", smoke)
        self.assertIn("--read-only", smoke)
        self.assertNotIn("--mount", smoke); self.assertNotIn(" -v ", smoke)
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
        body = next(s["run"] for s in self.steps if s["name"] == "Smoke candidate without data or network")
        smoke = body.split("<<'SH'\n", 1)[1].split("\nSH", 1)[0]
        with tempfile.TemporaryDirectory(prefix="helper-workflow-local-", dir="/private/tmp") as temp:
            directory = Path(temp)
            docker = directory / "docker"
            docker.write_text("#!" + sys.executable + "\n" + '''import os, sys
args = sys.argv[1:]
assert args[:1] == ['run'] and '--network' in args and '--read-only' in args
assert '--mount' not in args and '-v' not in args
binary = args[args.index('--entrypoint') + 1]
if binary == '/bin/registry':
    assert args[-1] == '--version'
    stream = sys.stderr if os.environ.get('NATIVE_STDERR') == 'true' else sys.stdout
    print('registry github.com/docker/distribution v' + os.environ['NATIVE_VERSION'], file=stream)
    if os.environ.get('NATIVE_EXIT', '0') != '0':
        print('synthetic-private-content-must-not-leak', file=sys.stderr)
    raise SystemExit(int(os.environ.get('NATIVE_EXIT', '0')))
assert args[-1] == '--help'
messages = {'/registry-gc': 'GC executor did not complete; inspect the recorded operation before taking further action', '/registry-coordinator': 'Registry coordinator startup or serving failed; inspect configuration and readiness'}
print(messages[binary] if os.environ.get('WRONG_REFUSAL') != 'true' else 'synthetic-private-content-must-not-leak', file=sys.stderr)
raise SystemExit(int(os.environ['HELPER_EXIT']))
''')
            docker.chmod(0o700)
            for version, helper_exit, succeeds in (("2.8.3", "1", True), ("2.8.4", "1", False), ("2.6.2", "1", False), ("2.8.3", "0", False), ("2.8.3", "127", False)):
                with self.subTest(version=version, helper_exit=helper_exit):
                    environment = {"PATH": temp + os.pathsep + os.defpath, "RUNNER_TEMP": temp, "LOCAL_IMAGE": "synthetic-local-only", "NATIVE_VERSION": version, "HELPER_EXIT": helper_exit}
                    result = subprocess.run(["bash"], input=smoke, capture_output=True, text=True, env=environment)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                    if not succeeds:
                        self.assertIn("::error::helper-smoke stage=", result.stdout)
            environment = {"PATH": temp + os.pathsep + os.defpath, "RUNNER_TEMP": temp, "LOCAL_IMAGE": "synthetic-local-only", "NATIVE_VERSION": "2.8.3", "HELPER_EXIT": "1", "NATIVE_STDERR": "true"}
            result = subprocess.run(["bash"], input=smoke, capture_output=True, text=True, env=environment)
            self.assertEqual(result.returncode, 0, "A successful native version on stderr is valid.")
            for overrides, expected_stage in (({"NATIVE_EXIT": "125"}, "native-version"), ({"WRONG_REFUSAL": "true"}, "helper-message")):
                result = subprocess.run(["bash"], input=smoke, capture_output=True, text=True, env={**environment, **overrides})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::helper-smoke stage=" + expected_stage, result.stdout)
                self.assertNotIn("synthetic-private-content-must-not-leak", result.stdout + result.stderr)

    def test_receipt_rechecks_and_smokes_the_resolved_remote_digest(self):
        final = next(s["run"] for s in self.steps if s["name"] == "Verify published provenance and record immutable receipt")
        self.assertIn('docker pull "${immutable}"', final)
        self.assertIn('bash "${RUNNER_TEMP}/registry_helper_smoke.sh"', final)
        self.assertIn('cmp "${RUNNER_TEMP}/candidate-final.txt" "${RUNNER_TEMP}/candidate-confirmed.txt"', final)
        self.assertLess(final.index('docker pull "${immutable}"'), final.index('bash "${RUNNER_TEMP}/registry_helper_smoke.sh"'))
        concurrent = next(s for s in self.steps if s["name"] == "Refuse a candidate created concurrently")
        self.assertIn("steps.before_publish.outputs.exists == 'true'", concurrent["if"])
        self.assertIn("exit 1", concurrent["run"])


if __name__ == "__main__":
    unittest.main()
