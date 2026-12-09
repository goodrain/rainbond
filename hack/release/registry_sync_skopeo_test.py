"""Exercise the server Skopeo runtime without a Docker daemon or credentials.

Run on Linux with GNU timeout, as required by the relay release scripts.
"""

import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).with_name("registry-sync-skopeo.sh")
IMAGE = "quay.io/skopeo/stable@sha256:2681eccb8b02c495b013c2669cbf7f41d5c0b0b0e644e7c69bd3ea9bcb20641f"


class RegistrySyncSkopeoTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.runtime = self.root / "runtime with spaces"
        self.runtime.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "sudo").write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "root = pathlib.Path(os.environ['TEST_ROOT'])\n"
            "with (root / 'sudo.jsonl').open('a') as out: out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1:3] != ['-n', 'docker']: sys.exit(97)\n"
            "os.execvp('docker', sys.argv[2:])\n"
        )
        (self.bin / "docker").write_text(
            "#!/usr/bin/env python3\n"
            "import hashlib, json, os, pathlib, signal, sys, time\n"
            "root = pathlib.Path(os.environ['TEST_ROOT']); args = sys.argv[1:]\n"
            "with (root / 'docker.jsonl').open('a') as out: out.write(json.dumps(args) + '\\n')\n"
            "if args[0] == 'run':\n"
            "    if os.environ.get('TEST_IGNORE_TERM') == '1': signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    cid = hashlib.sha256(str(os.getpid()).encode()).hexdigest()\n"
            "    cidfile = pathlib.Path(args[args.index('--cidfile') + 1])\n"
            "    if cidfile.exists(): sys.exit(98)\n"
            "    name = args[args.index('--name') + 1] if '--name' in args else 'unnamed-' + cid\n"
            "    if os.environ.get('TEST_LAUNCH_WINDOW') == '1':\n"
            "        (root / 'launching').write_text(str(os.getpid()))\n"
            "        while not (root / 'allow-create').exists(): time.sleep(0.01)\n"
            "        (root / 'late-container').write_text(name)\n"
            "        sys.exit(0)\n"
            "    cidfile.touch()\n"
            "    (root / ('created-' + cid)).write_text(json.dumps({'cid': cid, 'name': name, 'cidfile': str(cidfile)}))\n"
            "    if os.environ.get('TEST_DELAY_CID') == '1': time.sleep(30)\n"
            "    cidfile.write_text(cid + '\\n')\n"
            "    (root / ('started-' + cid)).write_text(str(cidfile))\n"
            "    if os.environ.get('TEST_HANG') == '1':\n"
            "        while not (root / ('stopped-' + cid)).exists(): time.sleep(0.01)\n"
            "    print('client stdout'); print('client stderr', file=sys.stderr)\n"
            "    sys.exit(int(os.environ.get('TEST_EXIT', '0')))\n"
            "if args[:2] == ['rm', '-f']:\n"
            "    if os.environ.get('TEST_LAUNCH_WINDOW') == '1': (root / 'allow-create').touch()\n"
            "    for record in root.glob('created-*'):\n"
            "        container = json.loads(record.read_text())\n"
            "        if args[-1] in (container['cid'], container['name']): (root / ('stopped-' + container['cid'])).touch()\n"
            "    sys.exit(0)\n"
            "sys.exit(96)\n"
        )
        (self.bin / "getent").write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if sys.argv[1:2] != ['passwd']: sys.exit(1)\n"
            "print('fixture:x:' + str(os.getuid()) + ':' + str(os.getgid()) + ':fixture:' + os.environ['TEST_ACCOUNT_HOME'] + ':/bin/sh')\n"
        )
        for command in self.bin.iterdir():
            command.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(self.runtime),
            "TEST_ROOT": str(self.root),
            "TEST_ACCOUNT_HOME": str(Path.home()),
        }

    def calls(self, name="docker"):
        path = self.root / (name + ".jsonl")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def name_for(self, cid):
        return json.loads((self.root / ("created-" + cid)).read_text())["name"]

    def run_skopeo(self, *args, **env):
        return subprocess.run(["bash", str(SCRIPT), *args],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=10)

    def start_hanging(self):
        process = subprocess.Popen(["bash", str(SCRIPT), "copy", "source", "target"],
                                   env={**self.env, "TEST_HANG": "1"},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            started = list(self.root.glob("started-*"))
            if started:
                return process, started[0].name.removeprefix("started-")
            if process.poll() is not None:
                break
            time.sleep(0.01)
        stdout, stderr = process.communicate(timeout=2)
        self.fail(f"runtime did not start: {process.returncode}, {stdout}, {stderr}")

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()

    # capability_id: rainbond.release.registry-sync-runtime
    def test_uses_pinned_image_with_only_the_runtime_directory_mounted(self):
        args = ["copy", "--preserve-digests", "--authfile", str(self.runtime / "auth.json"),
                "dir:" + str(self.runtime / "image with spaces"), "docker://example.invalid/app:version"]
        result = self.run_skopeo(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        run = calls[0]
        self.assertEqual(run[0], "run")
        self.assertEqual(run[run.index(IMAGE) + 1:], args)
        for flag in ("--rm", "--read-only"):
            self.assertIn(flag, run)
        for option, value in (("--network", "host"), ("--user", f"{os.getuid()}:{os.getgid()}"),
                              ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges")):
            self.assertEqual(run[run.index(option) + 1], value)
        container_env = [run[index + 1] for index, arg in enumerate(run) if arg == "--env"]
        self.assertEqual(container_env, [f"HOME={self.runtime}", f"TMPDIR={self.runtime}"])
        self.assertEqual(run.count("--volume"), 1)
        self.assertEqual(run[run.index("--volume") + 1], f"{self.runtime}:{self.runtime}:rw")
        self.assertNotIn("--mount", run)
        self.assertNotIn("--privileged", run)
        self.assertFalse(any("docker.sock" in arg for arg in run))
        cidfile = Path(run[run.index("--cidfile") + 1])
        self.assertEqual(cidfile.parent.parent, self.runtime)
        self.assertFalse(cidfile.exists())
        self.assertFalse(cidfile.parent.exists())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][:2], ["rm", "-f"])
        self.assertRegex(calls[1][-1], r"^rainbond-registry-sync-skopeo-container\.[A-Za-z0-9]{10}-[0-9]+$")
        self.assertEqual(calls[1][-1], run[run.index("--name") + 1])
        self.assertTrue(all(args[:2] == ["-n", "docker"] for args in self.calls("sudo")))
        self.assertEqual(result.stdout, "client stdout\n")
        self.assertEqual(result.stderr, "client stderr\n")

    def test_propagates_the_container_failure_and_cleans_its_cidfile(self):
        result = self.run_skopeo("inspect", "docker://example.invalid/app:version", TEST_EXIT="42")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual(self.calls()[-1][:2], ["rm", "-f"])
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_rejects_missing_shared_and_noncanonical_runtime_directories(self):
        link = self.root / "link"
        link.symlink_to(self.runtime, target_is_directory=True)
        unsafe = self.root / "runtime:unsafe"
        unsafe.mkdir()
        invalid = ("", str(self.root / "missing"), "/", "/tmp", "/var/tmp", "/opt", "/etc", os.environ.get("HOME", "/root"),
                   "relative/runtime", str(link), str(self.runtime) + "/../" + self.runtime.name,
                   str(unsafe))
        for directory in invalid:
            with self.subTest(directory=directory):
                result = self.run_skopeo("--version", RUNNER_TEMP=directory)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_accepts_the_relays_synthetic_home_without_mounting_the_account_home(self):
        result = self.run_skopeo("--version", HOME=str(self.runtime))
        self.assertEqual(result.returncode, 0, result.stderr)
        run = self.calls()[0]
        self.assertEqual(run[run.index("--volume") + 1], f"{self.runtime}:{self.runtime}:rw")
        self.assertNotIn(self.env["TEST_ACCOUNT_HOME"], run)

    def test_signal_cleanup_removes_only_its_own_container(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum):
                for marker in self.root.glob("started-*"):
                    marker.unlink()
                process, cid = self.start_hanging()
                process.send_signal(signum)
                process.communicate(timeout=5)
                self.assertEqual(process.returncode, 128 + signum)
                self.assertEqual(self.calls()[-1], ["rm", "-f", self.name_for(cid)])
                self.assertTrue((self.root / ("stopped-" + cid)).exists())
                self.assertEqual(list(self.runtime.iterdir()), [])

    def test_cancellation_before_docker_writes_the_cid_still_removes_the_container(self):
        process = subprocess.Popen(["bash", str(SCRIPT), "--version"],
                                   env={**self.env, "TEST_DELAY_CID": "1", "TEST_IGNORE_TERM": "1"},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            records = list(self.root.glob("created-*"))
            if records:
                break
            if process.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(records, "fake Docker never reached ContainerCreate")
        container = json.loads(records[0].read_text())
        self.assertEqual(Path(container["cidfile"]).read_text(), "")
        started = time.monotonic()
        process.terminate()
        process.communicate(timeout=3)
        self.assertEqual(process.returncode, 143)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(self.calls()[-1], ["rm", "-f", container["name"]])
        self.assertTrue((self.root / ("stopped-" + container["cid"])).exists())
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_launch_window_cancellation_records_the_pid_before_cleanup(self):
        bash_env = self.root / "launch-window.bash"
        bash_env.write_text(
            "launch_window() {\n"
            "  [[ \"$1\" == 'client_pid=$!' ]] || return 0\n"
            "  trap - DEBUG\n"
            "  for attempt in {1..500}; do\n"
            "    [[ -f \"$TEST_ROOT/launching\" ]] && break\n"
            "    sleep 0.01\n"
            "  done\n"
            "  [[ -f \"$TEST_ROOT/launching\" ]] || exit 91\n"
            "  kill -TERM \"$$\"\n"
            "}\n"
            "trap 'launch_window \"$BASH_COMMAND\"' DEBUG\n"
        )
        result = self.run_skopeo("--version", BASH_ENV=str(bash_env), TEST_LAUNCH_WINDOW="1")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertTrue((self.root / "launching").exists())
        self.assertFalse((self.root / "late-container").exists(),
                         "Docker created a container after launch-window cleanup")
        calls = self.calls()
        run = calls[0]
        self.assertEqual(calls[-1], ["rm", "-f", run[run.index("--name") + 1]])
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_concurrent_calls_keep_container_and_cidfile_cleanup_isolated(self):
        first, first_cid = self.start_hanging()
        result = self.run_skopeo("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(first.poll())
        run_calls = [args for args in self.calls() if args[0] == "run"]
        paths = [args[args.index("--cidfile") + 1] for args in run_calls]
        self.assertEqual(len(set(paths)), 2)
        removed = [args[-1] for args in self.calls() if args[:2] == ["rm", "-f"]]
        self.assertEqual(len(removed), 1)
        self.assertNotEqual(removed[0], self.name_for(first_cid))
        first.terminate()
        first.communicate(timeout=5)
        removed = [args[-1] for args in self.calls() if args[:2] == ["rm", "-f"]]
        self.assertEqual(len(set(removed)), 2)
        self.assertIn(self.name_for(first_cid), removed)
        self.assertEqual(list(self.runtime.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
