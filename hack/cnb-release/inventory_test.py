"""Offline behavior tests for the release inventory and resource bundle."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from urllib.error import HTTPError
from unittest import mock


SPEC = importlib.util.spec_from_file_location("inventory", Path(__file__).with_name("inventory.py"))
inventory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inventory)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def toml_value(value):
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{key} = {toml_value(item)}" for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    return json.dumps(value)


def write_pack(root, pack_id, version, dependencies=(), children=(), targets=True):
    directory = root / "cnb" / "buildpacks" / pack_id.replace("/", "_") / version
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["api = '0.7'", "[buildpack]", f"id = {json.dumps(pack_id)}", f"version = {json.dumps(version)}"]
    for dep in dependencies:
        lines.append("[[metadata.dependencies]]")
        for key, value in dep.items():
            lines.append(f"{key} = {toml_value(value)}")
    for child_id, child_version in children:
        lines += ["[[order]]", "[[order.group]]", f"id = {json.dumps(child_id)}", f"version = {json.dumps(child_version)}"]
    if targets:
        lines += ["[[targets]]", "os = 'linux'", "arch = 'amd64'", "[[targets]]", "os = 'linux'", "arch = 'arm64'"]
    directory.joinpath("buildpack.toml").write_text("\n".join(lines))


def write_order(root, children):
    root.joinpath("cnb").mkdir(parents=True, exist_ok=True)
    lines = []
    for pack_id, version in children:
        lines += ["[[order]]", "[[order.group]]", f"id = {json.dumps(pack_id)}", f"version = {json.dumps(version)}"]
    root.joinpath("cnb", "order.toml").write_text("\n".join(lines))


def append_order(root, pack_id, version):
    with root.joinpath("cnb", "order.toml").open("a") as stream:
        stream.write(f"\n[[order]]\n[[order.group]]\nid = {json.dumps(pack_id)}\nversion = {json.dumps(version)}\n")


def dep(dep_id, version, content=b"dependency", arch="amd64", stack="*", path=None):
    return {"id": dep_id, "version": version, "uri": "https://downloads.example.com/" + (path or f"{dep_id}/{version}-{arch}.tgz"),
            "checksum": "sha256:" + sha(content), "arch": arch, "os": "linux", "stacks": [stack]}


def base_root(root, arch="amd64"):
    jdk = dep("jdk", "17.0.21", b"new-jdk", arch)
    jre = dep("jre", "17.0.21", b"new-jre", arch)
    # Real Liberica uses purl arch instead of a dedicated arch field.
    for item in (jdk, jre):
        item.pop("arch")
        item["purl"] = f"pkg:generic/bellsoft-{item['id']}@17.0.21?arch={arch}"
    write_pack(root, "paketo-buildpacks/bellsoft-liberica", "11.10.6", [jdk, jre])
    write_pack(root, "paketo-buildpacks/bellsoft-liberica", "11.7.0", [dep("jdk", "8.0.300", b"native-only", arch)])
    write_pack(root, "paketo-buildpacks/java", "22.10.0", children=[("paketo-buildpacks/bellsoft-liberica", "11.10.6")])
    write_pack(root, "paketo-buildpacks/java-native-image", "14.3.0", children=[("paketo-buildpacks/bellsoft-liberica", "11.7.0")])
    write_pack(root, "paketo-buildpacks/node-engine", "8.0.2", [dep("node", "22.22.0", b"node22", arch), dep("node", "24.13.0", b"node24", arch)])
    write_pack(root, "paketo-buildpacks/nginx", "1.3.8", [dep("nginx", "1.31.9", b"nginx-noble", arch, "io.buildpacks.stacks.noble"), dep("nginx", "1.31.9", b"nginx-jammy", arch, "io.buildpacks.stacks.jammy", f"nginx/jammy-{arch}.tgz")])
    write_pack(root, "paketo-buildpacks/nodejs", "10.0.3-security.1", children=[("paketo-buildpacks/node-engine", "8.0.2"), ("paketo-buildpacks/nginx", "1.3.8")])
    write_order(root, [("paketo-buildpacks/java-native-image", "14.3.0"), ("paketo-buildpacks/java", "22.10.0"), ("paketo-buildpacks/nodejs", "10.0.3-security.1")])


def artifact(path, data, arch="amd64"):
    return {"id": "tool", "version": "1.0", "uri": "https://downloads.example.com/" + path, "sha256": sha(data), "path": path,
            "architectures": [arch], "buildpack": "paketo-buildpacks/tool@1.0"}


def manifest(*artifacts):
    return {"schema_version": 1, "buildpacks": [], "artifacts": list(artifacts), "languages": {}, "nginx_buildpack_version": ""}


# capability_id: rainbond.release.cnb-inventory
class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_finished_builder_orders_exclude_native_jdk_from_normal_language_list(self):
        base_root(self.root)
        result = inventory.inspect_roots({"amd64": self.root})
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["languages"]["java"], [{"version": "17", "default": True}])
        self.assertEqual(result["nginx_buildpack_version"], "1.3.8")
        self.assertTrue(any(item["version"] == "8.0.300" for item in result["artifacts"]))
        self.assertFalse(any("jammy" in item["path"] for item in result["artifacts"]))
        self.assertTrue(inventory.validate_manifest(result))

    def test_targets_filter_os_arch_distribution_and_language_versions_intersect(self):
        roots = {}
        for arch in ("amd64", "arm64"):
            root = self.root / arch
            base_root(root, arch)
            versions = [dep("python", "3.11.12", b"source-python", arch, path="python/shared-source.tgz")]
            if arch == "amd64":
                versions.append(dep("python", "3.14.0", b"python-new", arch))
            versions += [dict(dep("python", "9.0.0", arch=arch), os="windows"),
                         dict(dep("python", "8.0.0", arch=arch), distro={"name": "rhel", "version": "9"})]
            write_pack(root, "paketo-buildpacks/cpython", "1.18.11", versions)
            write_pack(root, "paketo-buildpacks/python", "2.44.1", children=[("paketo-buildpacks/cpython", "1.18.11")])
            append_order(root, "paketo-buildpacks/python", "2.44.1")
            roots[arch] = root
        result = inventory.inspect_roots(roots)
        self.assertEqual([v["version"] for v in result["languages"]["python"]], ["3.11"])
        self.assertFalse(any(a["version"] in ("8.0.0", "9.0.0") for a in result["artifacts"]))
        shared = [a for a in result["artifacts"] if a["path"] == "python/shared-source.tgz"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["architectures"], ["amd64", "arm64"])

    def test_php_roots_use_jammy_and_dotnet_go_versions_use_major_minor(self):
        base_root(self.root / "noble")
        write_pack(self.root / "noble", "paketo-buildpacks/go-dist", "2.0", [dep("go", "1.25.8")])
        write_pack(self.root / "noble", "paketo-buildpacks/dotnet-core-runtime", "2.0", [dep("dotnet-runtime", "8.0.22")])
        write_pack(self.root / "noble", "paketo-buildpacks/go", "1.0", children=[("paketo-buildpacks/go-dist", "2.0")])
        write_pack(self.root / "noble", "paketo-buildpacks/dotnet-core", "1.0", children=[("paketo-buildpacks/dotnet-core-runtime", "2.0")])
        append_order(self.root / "noble", "paketo-buildpacks/go", "1.0")
        append_order(self.root / "noble", "paketo-buildpacks/dotnet-core", "1.0")
        write_pack(self.root / "php", "paketo-buildpacks/php-dist", "3.0", [dep("php", "8.3.11", stack="io.buildpacks.stacks.jammy"), dep("php", "8.4.1", stack="io.buildpacks.stacks.noble")])
        write_pack(self.root / "php", "paketo-buildpacks/php", "1.0", children=[("paketo-buildpacks/php-dist", "3.0")])
        write_order(self.root / "php", [("paketo-buildpacks/php", "1.0")])
        result = inventory.inspect_roots({"amd64": self.root / "noble", "amd64-php": self.root / "php"})
        self.assertEqual([v["version"] for v in result["languages"]["golang"]], ["1.25"])
        self.assertEqual([v["version"] for v in result["languages"]["dotnet"]], ["8.0"])
        self.assertEqual([v["version"] for v in result["languages"]["php"]], ["8.3"])

    def test_missing_checksum_conflicts_and_unsafe_paths_are_rejected(self):
        for bad in [
            {**dep("node", "22.0.0"), "checksum": ""},
            {**dep("node", "22.0.0"), "uri": "https://example.com/a/%2e%2e/secret"},
            {**dep("node", "22.0.0"), "uri": "https://user:password@example.com/a.tgz"},
            {**dep("node", "22.0.0"), "uri": "https://example.com/a.tgz?token=x"},
            {**dep("node", "22.0.0"), "uri": "http://example.com/a.tgz"},
            {**dep("node", "22.0.0"), "uri": "file:///tmp/a.tgz"}
        ]:
            with self.subTest(uri=bad["uri"]):
                write_pack(self.root, "paketo-buildpacks/node-engine", "8.0.2", [bad])
                with self.assertRaises(ValueError): inventory.inspect_roots({"amd64": self.root})
        write_pack(self.root, "paketo-buildpacks/node-engine", "8.0.2", [dep("node", "22.0.0", b"one", path="collision.tgz"), dep("node", "24.0.0", b"two", path="collision.tgz")])
        with self.assertRaisesRegex(ValueError, "collision|conflict"): inventory.inspect_roots({"amd64": self.root})

    def test_ambiguous_java_provider_or_architecture_never_guesses(self):
        base_root(self.root)
        write_order(self.root, [("paketo-buildpacks/java", "22.10.0"), ("paketo-buildpacks/java", "21.0.0")])
        write_pack(self.root, "paketo-buildpacks/java", "21.0.0", children=[("paketo-buildpacks/bellsoft-liberica", "11.7.0")])
        with self.assertRaisesRegex(ValueError, "Java|java|JVM|ambiguous"): inventory.inspect_roots({"amd64": self.root})

    def test_unreferenced_old_node_engine_cannot_change_runtime_choices(self):
        base_root(self.root)
        write_pack(self.root, "paketo-buildpacks/node-engine", "7.0.0", [dep("node", "16.20.0")])
        result = inventory.inspect_roots({"amd64": self.root})
        self.assertEqual([item["version"] for item in result["languages"]["nodejs"]], ["22.22.0", "24.13.0"])
        self.assertTrue(any(a["version"] == "16.20.0" for a in result["artifacts"]))

    def test_architecture_is_not_inferred_from_uri_names(self):
        variants = [dep("node", "22.0.0", path="node/amd64.tgz"), dep("node", "22.0.0", path="node/arm64.tgz")]
        for item in variants: item.pop("arch")
        write_pack(self.root, "paketo-buildpacks/node-engine", "8.0.2", variants)
        with self.assertRaisesRegex(ValueError, "ambiguous"): inventory.inspect_roots({"amd64": self.root})

    def test_redirects_reject_metadata_and_accept_public_signed_https_assets(self):
        request = inventory.Request("https://github.com/vendor/project/releases/download/v1/tool.tgz")
        handler = inventory._PublicRedirectHandler()
        redirected = handler.redirect_request(request, None, 302, "Found", {}, "https://release-assets.githubusercontent.com/public/tool.tgz?signature=test-placeholder")
        self.assertTrue(redirected.full_url.startswith("https://release-assets.githubusercontent.com/"))
        for uri in ("http://example.com/tool", "https://169.254.169.254/latest/meta-data/", "https://metadata.google.internal/token"):
            with self.assertRaises(ValueError): handler.redirect_request(request, None, 302, "Found", {}, uri)

    def test_dns_private_resolution_is_rejected_before_opening_a_socket(self):
        connection = inventory._PublicHTTPSConnection("download.example.com", timeout=1)
        addresses = [(inventory.socket.AF_INET, inventory.socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        with mock.patch.object(inventory.socket, "getaddrinfo", return_value=addresses), mock.patch.object(inventory.socket, "socket") as socket_factory:
            with self.assertRaisesRegex(ValueError, "non-public"): connection.connect()
            socket_factory.assert_not_called()

    def test_metadata_default_is_a_candidate_and_never_falls_forward_to_another_major(self):
        base_root(self.root)
        file = next(self.root.rglob("paketo-buildpacks_node-engine/8.0.2/buildpack.toml"))
        with file.open("a") as stream:
            stream.write("\n[metadata.default-versions]\nnode = '18.*'\n")
        result = inventory.inspect_roots({"amd64": self.root})
        self.assertTrue(all(not entry["default"] for entry in result["languages"]["nodejs"]))
        self.assertEqual(result["raw_dependency_versions"]["java"], ["17.0.21"])

    def test_validated_download_uses_mirror_preserves_path_and_reuses_only_matching_cache(self):
        data = b"verified-resource"
        resource = artifact("vendor/tool.tar.gz", data)
        calls = []
        def opener(request, timeout):
            calls.append((request.full_url, timeout))
            return io.BytesIO(data)
        result = inventory.download_artifacts(manifest(resource), self.root, "https://mirror.example.com/cnb", opener=opener)
        self.assertEqual(calls[0][0], "https://mirror.example.com/cnb/vendor/tool.tar.gz")
        self.assertEqual(self.root.joinpath(resource["path"]).read_bytes(), data)
        inventory.download_artifacts(manifest(resource), self.root, opener=opener)
        self.assertEqual(len(calls), 1)
        self.root.joinpath(resource["path"]).write_bytes(b"corrupt")
        inventory.download_artifacts(manifest(resource), self.root, opener=opener)
        self.assertEqual(len(calls), 2)

    def apache_resource(self, project="tomcat", host="downloads.apache.org"):
        data=b"unchanged official archive fixture bytes"
        if project=="tomcat":
            path="tomcat/tomcat-10/v10.1.61/bin/apache-tomcat-10.1.61.tar.gz"
            item=artifact(path,data);item.update(id="tomcat",version="10.1.61")
        else:
            path="tomee/tomee-10.3.0/apache-tomee-10.3.0-plus.tar.gz"
            item=artifact(path,data);item.update(id="tomee-plus",version="10.3.0")
        item["uri"]="https://"+host+"/"+path
        item["checksum"]="sha512:"+hashlib.sha512(data).hexdigest()
        return item,data

    def test_official_apache_404_uses_same_version_archive_without_changing_metadata(self):
        for index,(project,host) in enumerate((("tomcat","downloads.apache.org"),("tomee","dlcdn.apache.org"))):
            item,data=self.apache_resource(project,host);before=dict(item);calls=[]
            archive="https://archive.apache.org/dist/"+item["path"]
            def opener(request,timeout):
                calls.append(request.full_url)
                self.assertNotIn("Authorization",request.headers)
                if request.full_url==before["uri"]:raise HTTPError(request.full_url,404,"fixture moved",{},None)
                self.assertEqual(request.full_url,archive);return io.BytesIO(data)
            with self.subTest(project=project):
                destination=self.root/str(index)
                inventory.download_artifacts(manifest(item),destination,opener=opener)
                self.assertEqual((destination/item["path"]).read_bytes(),data)
                self.assertEqual(item,before);self.assertEqual(calls,[before["uri"],archive])

    def test_apache_archive_bad_bytes_never_override_original_sha256_or_sha512(self):
        item,data=self.apache_resource();calls=[]
        def opener(request,timeout):
            calls.append(request.full_url)
            if len(calls)==1:raise HTTPError(request.full_url,404,"fixture moved",{},None)
            return io.BytesIO(b"wrong archive bytes")
        with self.assertRaisesRegex(ValueError,"checksum"):
            inventory.download_artifacts(manifest(item),self.root,opener=opener)
        self.assertEqual(len(calls),2);self.assertFalse((self.root/item["path"]).exists())
        self.assertEqual(item["sha256"],sha(data))

    def test_apache_fallback_is_not_used_for_other_source_identity_or_error(self):
        for mode in ("host","version","path","403","500","mirror","same-mirror"):
            item,data=self.apache_resource();calls=[]
            if mode=="host":item["uri"]=item["uri"].replace("downloads.apache.org","other.example.com")
            elif mode=="version":item["version"]="10.1.62"
            elif mode=="path":item["path"]=item["path"].replace("/bin/","/other/");item["uri"]="https://downloads.apache.org/"+item["path"]
            def opener(request,timeout):
                calls.append(request.full_url)
                raise HTTPError(request.full_url,int(mode) if mode in ("403","500") else 404,"fixture unavailable",{},None)
            options={"mirror_base":"https://mirror.example.com/cache"} if mode=="mirror" else {}
            if mode=="same-mirror":options={"mirror_base":"https://downloads.apache.org"}
            with self.subTest(mode=mode),self.assertRaises(HTTPError):
                inventory.download_artifacts(manifest(item),self.root/mode,opener=opener,**options)
            self.assertEqual(len(calls),1);self.assertFalse(any("archive.apache.org" in url for url in calls))

    def test_apache_unsafe_or_unchecksummed_input_is_rejected_before_network(self):
        for mode in ("traversal","query","userinfo","checksum"):
            item,data=self.apache_resource()
            if mode=="traversal":item["path"]="tomcat/../private/file.tar.gz";item["uri"]="https://downloads.apache.org/"+item["path"]
            elif mode=="query":item["uri"]+="?fixture=1"
            elif mode=="userinfo":item["uri"]=item["uri"].replace("https://","https://fixture@")
            else:item.pop("checksum");item["sha256"]=""
            with self.subTest(mode=mode),mock.patch.object(inventory,"_safe_open") as opened:
                with self.assertRaises(ValueError):inventory.download_artifacts(manifest(item),self.root/mode)
                opened.assert_not_called()

    def test_failed_checksum_and_network_do_not_leave_a_finished_file(self):
        resource = artifact("tool.tar.gz", b"expected")
        with self.assertRaisesRegex(ValueError, "checksum|SHA|sha"):
            inventory.download_artifacts(manifest(resource), self.root, opener=lambda request, timeout: io.BytesIO(b"wrong"))
        self.assertFalse(self.root.joinpath(resource["path"]).exists())
        self.assertEqual(list(self.root.iterdir()), [])
        def fail(request, timeout): raise OSError("download unavailable")
        with self.assertRaises(OSError): inventory.download_artifacts(manifest(resource), self.root, opener=fail)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_sha512_upstream_is_verified_before_sha256_is_backfilled_and_bundling_allowed(self):
        data = b"dotnet-runtime"
        dependency = dep("dotnet-runtime", "8.0.22", data)
        dependency["checksum"] = "sha512:" + hashlib.sha512(data).hexdigest()
        write_pack(self.root / "builder", "paketo-buildpacks/dotnet-core-runtime", "2.0", [dependency])
        write_pack(self.root / "builder", "paketo-buildpacks/dotnet-core", "1.0", children=[("paketo-buildpacks/dotnet-core-runtime", "2.0")])
        write_order(self.root / "builder", [("paketo-buildpacks/dotnet-core", "1.0")])
        result = inventory.inspect_roots({"amd64": self.root / "builder"})
        resource = result["artifacts"][0]
        self.assertEqual(resource["sha256"], "")
        self.assertEqual(resource["checksum"], dependency["checksum"])
        with self.assertRaisesRegex(ValueError, "SHA256|sha256"):
            inventory.bundle_artifacts(result, self.root / "resources", self.root / "pending.tar.gz", "amd64")
        inventory.download_artifacts(result, self.root / "resources", opener=lambda request, timeout: io.BytesIO(data))
        self.assertEqual(resource["sha256"], sha(data))
        self.assertTrue(inventory.validate_manifest(result, require_complete=True))
        inventory.bundle_artifacts(result, self.root / "resources", self.root / "ready.tar.gz", "amd64")

    def test_sha256_cache_never_bypasses_official_sha512_validation(self):
        item = artifact("runtime.tgz", b"wrong")
        item["checksum"] = "sha512:" + hashlib.sha512(b"correct").hexdigest()
        self.root.joinpath("runtime.tgz").write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "checksum"):
            inventory.download_artifacts(manifest(item), self.root, opener=lambda request, timeout: io.BytesIO(b"wrong"))
        self.assertFalse(self.root.joinpath("runtime.tgz").exists())

    def test_manifest_validation_rejects_metadata_host_private_ip_and_symlink_destination(self):
        for uri in ("https://169.254.169.254/latest", "https://127.0.0.1/x", "https://metadata.google.internal/x"):
            item = artifact("x", b"x"); item["uri"] = uri
            with self.assertRaises(ValueError): inventory.validate_manifest(manifest(item))
        external = self.root / "external"; external.mkdir()
        destination = self.root / "dest"; destination.mkdir()
        destination.joinpath("vendor").symlink_to(external, target_is_directory=True)
        with self.assertRaises(ValueError):
            inventory.download_artifacts(manifest(artifact("vendor/x", b"x")), destination, opener=lambda request, timeout: io.BytesIO(b"x"))
        self.assertEqual(list(external.iterdir()), [])

    def test_bundle_is_deterministic_validated_and_only_contains_selected_arch(self):
        a = artifact("amd/a.tgz", b"a")
        b = artifact("arm/b.tgz", b"b", "arm64")
        self.root.joinpath("amd").mkdir(); self.root.joinpath("arm").mkdir()
        self.root.joinpath(a["path"]).write_bytes(b"a")
        self.root.joinpath(b["path"]).write_bytes(b"b")
        self.root.joinpath("unrelated-object").write_bytes(b"not-in-package")
        first = self.root / "one.tar.gz"; second = self.root / "two.tar.gz"
        inventory.bundle_artifacts(manifest(a, b), self.root, first, "amd64")
        self.root.joinpath(a["path"]).chmod(0o600)
        inventory.bundle_artifacts(manifest(a, b), self.root, second, "amd64")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with tarfile.open(first, "r:gz") as archive:
            self.assertEqual(archive.getnames(), ["manifest.json", "amd/a.tgz"])
            bundled = json.load(archive.extractfile("manifest.json"))
            self.assertEqual([i["path"] for i in bundled["artifacts"]], ["amd/a.tgz"])
            self.assertEqual(archive.extractfile("amd/a.tgz").read(), b"a")
        self.root.joinpath(a["path"]).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum|SHA|sha"):
            inventory.bundle_artifacts(manifest(a, b), self.root, self.root / "bad.tar.gz", "amd64")
        self.assertFalse(self.root.joinpath("bad.tar.gz").exists())


if __name__ == "__main__": unittest.main()
