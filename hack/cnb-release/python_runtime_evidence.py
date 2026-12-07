"""Read exact Python runtime bytes from a stopped, immutable local image.

This collector records facts only. It neither classifies vulnerabilities nor
changes reports, package metadata, scanner flags, or a container's filesystem.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tarfile
import zipfile

WHEEL_SHA256 = "f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13"
MAX_FILE = 64 * 1024 * 1024
MAX_MEMBERS = 500000
MAX_ROOTFS_BYTES = 16 * 1024**3
MAX_ARCHIVE_BYTES = 512 * 1024**2
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
PIP_PATH = re.compile(r"(.+/lib/python3[.][0-9]+/site-packages)/pip/(.+)\Z")
ARCHIVE_SUFFIXES = (".whl", ".zip", ".egg", ".pyz")
KNOWN_TEST_ARCHIVES = {
    "8a9874e20b8583e80e9d7d6c82ea566c22d50458a93bfef6400d70dde132a053": {
        "suffix": "/test/certdata/distrusted.zip",
        "encrypted_members": {"distrusted/distrusted_keycert.pem", "distrusted/distrusted_intermediate.pem", "distrusted/distrusted_root.pem"},
    },
    "afdfa1f139c91c2b486f3a4a931bef18e08883fc5f5c81975f5bd19cf92e6d1f": {
        "suffix": "/test/archivetestdata/zipdir_backslash.zip", "backslash_names": True,
    },
}
CONTROLLED_FIXTURE_FILES = {
    "workspace/requirements.txt": b"",
    "workspace/app.py": b'print("cnb-smoke")\n',
    "workspace/Procfile": b"web: python app.py\n",
}


def controlled_fixture_evidence(files, links):
    expected = {name: {"sha256": sha256(body), "bytes": len(body)}
                for name, body in CONTROLLED_FIXTURE_FILES.items()}
    actual = {name: row for name, row in files.items() if name.startswith("workspace/")}
    if actual != expected or any(name == "workspace" or name.startswith("workspace/") for name in links):
        raise ValueError("only the exact original three-file controlled Python fixture is assessed")
    return {"schema_version": 1, "name": "original-empty-requirements-python-v1",
            "files": expected, "files_sha256": sha256(canonical(expected)),
            "no_extra_workspace_files": True, "no_workspace_links": True}


SETUPTOOLS_INFO = re.compile(r"(?:^|/)(setuptools-[^/]+[.]dist-info)/(METADATA|RECORD)\Z", re.I)


def sha256(body):
    return hashlib.sha256(body).hexdigest()


def canonical(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def safe_name(name):
    if name.startswith("./"):
        name = name[2:]
    if (not name or name.startswith("/") or "\\" in name or "\0" in name
            or str(PurePosixPath(name)) != name or any(p in ("", ".", "..") for p in name.split("/"))):
        raise ValueError("rootfs/archive contains a noncanonical or escaping path")
    return name


def no_links(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError("evidence paths must not contain symlinks")
    return path


def bounded_file(path, limit=MAX_FILE):
    path = no_links(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError("bounded regular evidence file required")
    return path.read_bytes()


def metadata(body):
    result = {}
    for line in body.decode("utf-8").splitlines():
        if not line:
            break
        if line.startswith(("Name:", "Version:")):
            key, value = line.split(":", 1)
            if key in result:
                raise ValueError("duplicate distribution identity")
            result[key] = value.strip()
    if not result.get("Name") or not result.get("Version"):
        raise ValueError("distribution identity is incomplete")
    return result


def record(body, files, self_name, installed=False):
    rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
    if not rows or len(rows) > 10000:
        raise ValueError("bounded nonempty RECORD required")
    names, count = set(), 0
    for row in rows:
        if len(row) != 3:
            raise ValueError("invalid RECORD row")
        name, digest, size = row
        if name in names or not name or "\\" in name or "\0" in name or PurePosixPath(name).is_absolute() or str(PurePosixPath(name)) != name:
            raise ValueError("invalid or duplicate RECORD path")
        names.add(name)
        # Installed pip may own only its package/info or its three bin scripts.
        if name not in files:
            raise ValueError("RECORD refers to a missing or unowned file")
        item = files[name]
        if not digest and not size and (name == self_name or installed and "/__pycache__/" in name and name.endswith(".pyc")):
            continue
        if not digest.startswith("sha256=") or not size.isdecimal():
            raise ValueError("RECORD requires SHA256 and size")
        try:
            expected = base64.urlsafe_b64decode(digest[7:] + "=" * (-len(digest[7:]) % 4)).hex()
        except Exception as error:
            raise ValueError("invalid RECORD hash") from error
        if len(expected) != 64 or item["sha256"] != expected or item["bytes"] != int(size):
            raise ValueError("RECORD bytes/hash differ")
        count += 1
    return {"rows": len(rows), "hashed_rows": count, "paths": sorted(names)}


def official_wheel(path):
    body = bounded_file(path, 8 * 1024**2)
    if sha256(body) != WHEEL_SHA256:
        raise ValueError("official pip wheel whole SHA256 differs")
    files = {}
    with zipfile.ZipFile(io.BytesIO(body)) as wheel:
        for member in wheel.infolist():
            name = safe_name(member.filename.rstrip("/"))
            mode = member.external_attr >> 16
            if member.is_dir() or mode and stat.S_ISLNK(mode) or name in files or member.file_size > MAX_FILE:
                raise ValueError("unexpected official wheel member")
            content = wheel.read(member)
            files[name] = {"sha256": sha256(content), "bytes": len(content), "body": content}
    if len(files) != 513:
        raise ValueError("official pip wheel must contain exactly 513 files")
    result = record(files["pip-26.3.dist-info/RECORD"]["body"], files, "pip-26.3.dist-info/RECORD")
    if result["rows"] != 513 or result["hashed_rows"] != 512 or set(result["paths"]) != set(files):
        raise ValueError("official pip wheel RECORD coverage differs")
    return body, files


def index_name(name):
    # Backslashes in an archive remain original evidence; use both separators
    # conservatively when searching importable module aliases.
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return bool(re.fullmatch(r"package_index[^/]*[.](?:py|pyc|pyo|so|pyd)", leaf))


def distribution_record(body, info_path, files, reject_link, installed):
    site = info_path.rsplit("/", 1)[0] if "/" in info_path else ""
    self_name = info_path.rsplit("/", 1)[-1] + "/RECORD"
    actual = {}
    rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
    for row in rows:
        if len(row) != 3:
            raise ValueError("invalid setuptools RECORD row")
        name = row[0]
        target = posixpath.normpath(posixpath.join(site, name))
        if target.startswith("../") or target == ".." or target.startswith("/") or (site and not target.startswith(site + "/")):
            raise ValueError("setuptools RECORD escaped its owning site")
        if target not in files:
            raise ValueError("setuptools RECORD actual file is missing")
        reject_link(target)
        actual[name] = files[target]
    verified = record(body, actual, self_name, installed=installed)
    if self_name not in verified["paths"] or info_path.rsplit("/", 1)[-1] + "/METADATA" not in verified["paths"]:
        raise ValueError("setuptools RECORD does not cover its own identity")
    return {"rows": verified["rows"], "hashed_rows": verified["hashed_rows"],
            "actual_files": [{"record_path": name, "path": posixpath.normpath(posixpath.join(site, name)), **actual[name]} for name in verified["paths"]]}


def trivy_raw(body, config_digest=None, architecture=None):
    value = json.loads(body)
    if not isinstance(value, dict) or value.get("SchemaVersion") != 2 or value.get("ArtifactType") != "container_image" or not isinstance(value.get("Results"), list):
        raise ValueError("original Trivy schema2 container_image raw report required")
    meta = value.get("Metadata")
    if not isinstance(meta, dict) or not DIGEST.fullmatch(str(meta.get("ImageID", ""))):
        raise ValueError("original Trivy raw ImageID required")
    image = meta.get("ImageConfig", {})
    if not isinstance(image, dict) or image.get("os") != "linux" or image.get("architecture") not in ("amd64", "arm64"):
        raise ValueError("original Trivy raw native Linux ImageConfig required")
    if config_digest is not None and meta["ImageID"] != config_digest or architecture is not None and image["architecture"] != architecture:
        raise ValueError("original raw scan does not bind the actual image config/native architecture")
    return value


def package_components(body):
    value = json.loads(body)
    found = []
    def walk(node, pointer):
        if isinstance(node, dict):
            if str(node.get("name", "")).lower() == "setuptools":
                found.append({"json_pointer": pointer, "component": node})
            for key, item in node.items():
                walk(item, pointer + "/" + str(key).replace("~", "~0").replace("/", "~1"))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, pointer + "/" + str(index))
    walk(value, "")
    return found


def collect_rootfs(stream, wheel_path, raw_report_path, output_dir, *, controlled_fixture=False):
    """Consume a complete docker-export tar stream; never extract its paths."""
    wheel_body, expected = official_wheel(wheel_path)
    raw = bounded_file(raw_report_path)
    trivy_raw(raw)
    output = no_links(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    bodies_dir = output / "original-bytes"
    no_links(bodies_dir)
    bodies_dir.mkdir(exist_ok=True)
    def retain(body):
        digest = sha256(body)
        target = no_links(bodies_dir / digest)
        if target.exists() and bounded_file(target) != body:
            raise ValueError("original evidence digest collision")
        target.write_bytes(body)
        return {"sha256": digest, "bytes": len(body), "evidence_file": "original-bytes/" + digest}
    raw_evidence = retain(raw)
    files, seen, links, archives, index_files, sboms = {}, set(), set(), [], [], []
    kept, total, count, archive_bytes, archive_expanded = {}, 0, 0, 0, 0
    archive_distributions = []
    def inspect_archive(body, location, depth=0):
        nonlocal archive_bytes, archive_expanded
        archive_bytes += len(body)
        if archive_bytes > MAX_ARCHIVE_BYTES or depth > 3 or len(archives) >= 256:
            raise ValueError("archive census bound exceeded; code absence is unproven")
        row = {"path": location, "sha256": sha256(body), "bytes": len(body), "members_examined": 0, "unreadable_nonimport_test_data": [], "original_member_names": []}
        archives.append(row)
        special = KNOWN_TEST_ARCHIVES.get(row["sha256"], {})
        if special and not location.endswith(special["suffix"]):
            raise ValueError("known test archive found outside its fixed stdlib test path")
        names, distribution_bytes, archive_files = set(), {}, {}
        with zipfile.ZipFile(io.BytesIO(body)) as package:
            if len(package.infolist()) > MAX_MEMBERS:
                raise ValueError("archive member bound exceeded")
            for member in package.infolist():
                original_name = member.filename
                if special.get("backslash_names"):
                    name = original_name.rstrip("/\\")
                else:
                    name = safe_name(original_name.rstrip("/"))
                row["original_member_names"].append(original_name)
                if name in names:
                    raise ValueError("duplicate archive census member")
                names.add(name)
                row["members_examined"] += 1
                mode = member.external_attr >> 16
                if mode and stat.S_ISLNK(mode):
                    raise ValueError("linked archive member prevents complete code census")
                if member.is_dir():
                    continue
                archive_expanded += member.file_size
                if member.file_size > MAX_FILE or archive_expanded > MAX_ARCHIVE_BYTES:
                    raise ValueError("archive expansion bound exceeded")
                if member.flag_bits & 1:
                    if name not in special.get("encrypted_members", set()) or index_name(name) or not name.endswith(".pem"):
                        raise ValueError("unreadable archive code cannot establish absence")
                    row["unreadable_nonimport_test_data"].append({"original_name": original_name, "encrypted": True, "bytes": member.file_size, "crc32": member.CRC, "reason": "exact audited stdlib certificate test archive; no decryption attempted"})
                    continue
                # Verify readable member CRC without extracting any member path.
                content = package.read(member)
                archive_files[name] = {"sha256": sha256(content), "bytes": len(content)}
                if SETUPTOOLS_INFO.search(name):
                    distribution_bytes[name] = content
                if index_name(name):
                    index_files.append({"path": location + "!" + name, "kind": "archive-regular", **retain(content)})
                if name.lower().endswith(ARCHIVE_SUFFIXES):
                    inspect_archive(content, location + "!" + name, depth + 1)
        for name, content in distribution_bytes.items():
            if name.endswith("/METADATA"):
                identity = metadata(content)
                other = name.rsplit("/", 1)[0] + "/RECORD"
                if identity["Name"].lower() != "setuptools" or other not in distribution_bytes:
                    raise ValueError("incomplete or misowned setuptools distribution inside archive")
                archive_distributions.append({"path": location + "!" + name.rsplit("/", 1)[0], "metadata": identity, "metadata_evidence": retain(content), "record_evidence": retain(distribution_bytes[other]), "record_verification": distribution_record(distribution_bytes[other], name.rsplit("/", 1)[0], archive_files, lambda _: None, False)})
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            count += 1
            if count > MAX_MEMBERS:
                raise ValueError("rootfs member bound exceeded; census incomplete")
            if member.isdir() and member.name in (".", "./"):
                continue
            name = safe_name(member.name.rstrip("/"))
            if name in seen:
                raise ValueError("duplicate rootfs path prevents exact attribution")
            seen.add(name)
            if member.issym() or member.islnk():
                links.add(name)
                if index_name(name) or PIP_PATH.fullmatch(name) or SETUPTOOLS_INFO.search(name) or "/ensurepip/_bundled/" in name or name.lower().endswith(ARCHIVE_SUFFIXES):
                    raise ValueError("linked Python evidence cannot establish code absence")
                continue
            if member.isdir():
                continue
            if not member.isreg():
                if index_name(name) or PIP_PATH.fullmatch(name):
                    raise ValueError("nonregular Python evidence")
                continue
            if member.size < 0:
                raise ValueError("invalid rootfs file size")
            total += member.size
            if total > MAX_ROOTFS_BYTES:
                raise ValueError("rootfs byte bound exceeded; census incomplete")
            selected = bool(PIP_PATH.fullmatch(name) or SETUPTOOLS_INFO.search(name) or "/pip-26.3.dist-info/" in name or "/ensurepip/_bundled/" in name or index_name(name) or name.startswith("layers/sbom/") and name.endswith(".json") or name.lower().endswith(ARCHIVE_SUFFIXES))
            reader = archive.extractfile(member)
            if reader is None:
                raise ValueError("regular rootfs member has no readable bytes")
            digest = hashlib.sha256()
            content = bytearray()
            read = 0
            while chunk := reader.read(1024 * 1024):
                read += len(chunk)
                digest.update(chunk)
                if selected:
                    if read > MAX_FILE:
                        raise ValueError("selected evidence exceeds byte bound")
                    content.extend(chunk)
            if read != member.size:
                raise ValueError("truncated rootfs regular file")
            files[name] = {"sha256": digest.hexdigest(), "bytes": read}
            if not selected:
                continue
            body = bytes(content)
            kept[name] = body
            if index_name(name):
                index_files.append({"path": name, "kind": "rootfs-regular", **retain(body)})
            if name.lower().endswith(ARCHIVE_SUFFIXES):
                inspect_archive(body, name)
            if name.startswith("layers/sbom/") and name.endswith(".json"):
                sboms.append({"path": name, **retain(body), "setuptools_components": package_components(body)})
    roots = {match[1] for name in files if (match := PIP_PATH.fullmatch(name))}
    if len(roots) != 1:
        raise ValueError("exactly one installed SDK pip root is required")
    site = roots.pop()
    sdk = site.rsplit("/lib/python", 1)[0]
    info_dirs = {name[len(site) + 1:].split("/", 1)[0] for name in files if name.startswith(site + "/pip-") and ".dist-info/" in name}
    if info_dirs != {"pip-26.3.dist-info"}:
        raise ValueError("extra or missing installed pip distribution metadata")
    def unlinked(name):
        if any(str(parent) in links for parent in (PurePosixPath(name), *PurePosixPath(name).parents)):
            raise ValueError("linked ancestor invalidates Python evidence")
    actual = {}
    for name, info in files.items():
        if name.startswith(site + "/pip/") or name.startswith(site + "/pip-26.3.dist-info/"):
            relative = name[len(site) + 1:]
            unlinked(name)
            actual[relative] = info
    source_rows = []
    for name, info in expected.items():
        path = site + "/" + name
        if name == "pip-26.3.dist-info/RECORD":
            continue
        if actual.get(name) != {"sha256": info["sha256"], "bytes": info["bytes"]}:
            raise ValueError("installed pip source is missing or differs from official wheel: " + name)
        source_rows.append({"path": path, "sha256": info["sha256"], "bytes": info["bytes"]})
    bytecode = []
    for name, info in actual.items():
        if name in expected:
            continue
        match = re.fullmatch(r"(.+)/__pycache__/([^/.]+)[.]cpython-[0-9]+(?:[.]opt-[0-9]+)?[.]pyc", name)
        source = match[1] + "/" + match[2] + ".py" if match else ""
        if source not in expected:
            raise ValueError("extra installed pip source or unowned bytecode prevents exact attribution")
        bytecode.append({"path": site + "/" + name, **info, "corresponding_official_source": source})
    record_path = site + "/pip-26.3.dist-info/RECORD"
    if record_path not in kept:
        raise ValueError("installed pip RECORD missing")
    # Recognized bin scripts are the only permitted relative RECORD ownership.
    installed_files = dict(actual)
    for row in csv.reader(io.StringIO(kept[record_path].decode())):
        if len(row) == 3 and row[0].startswith("../"):
            target = os.path.normpath(site + "/" + row[0])
            version = site.split("/lib/python", 1)[1].split("/", 1)[0]
            if target not in {sdk + "/bin/" + n for n in ("pip", "pip3", "pip" + version)} or target not in files:
                raise ValueError("installed pip RECORD escaped its SDK ownership")
            unlinked(target)
            installed_files[row[0]] = files[target]
    installed_record = record(kept[record_path], installed_files, "pip-26.3.dist-info/RECORD", installed=True)
    if not set(expected).issubset(installed_record["paths"]):
        raise ValueError("installed pip RECORD does not cover every official source")
    bundled = [name for name in files if name.startswith(sdk + "/lib/") and "/ensurepip/_bundled/pip-" in name and name.endswith(".whl")]
    if len(bundled) != 1 or files[bundled[0]]["sha256"] != WHEEL_SHA256 or kept[bundled[0]] != wheel_body:
        raise ValueError("ensurepip does not contain the exact fixed official wheel")
    unlinked(bundled[0])
    distributions = []
    for name, body in kept.items():
        match = SETUPTOOLS_INFO.search(name)
        if not match or match[2] != "METADATA":
            continue
        identity = metadata(body)
        if identity["Name"].lower() != "setuptools":
            raise ValueError("setuptools distribution directory has different ownership")
        other = name.rsplit("/", 1)[0] + "/RECORD"
        if other not in kept:
            raise ValueError("setuptools distribution RECORD missing")
        unlinked(name); unlinked(other)
        distributions.append({"path": name.rsplit("/", 1)[0], "metadata": identity, "metadata_evidence": retain(body), "record_evidence": retain(kept[other]), "record_verification": distribution_record(kept[other], name.rsplit("/", 1)[0], files, unlinked, True)})
    bom_path = site + "/pip/_vendor/bom.cdx.json"
    bom = kept[bom_path]
    pkg_resources = [{"path": site + "/" + name, "sha256": info["sha256"], "bytes": info["bytes"]} for name, info in expected.items() if name.startswith("pip/_vendor/pkg_resources/")]
    if not pkg_resources or not sboms:
        raise ValueError("actual pkg_resources and original launch SBOM evidence required")
    fixture = controlled_fixture_evidence(files, links) if controlled_fixture else None
    result = {"schema_version": 1, "qualified": True, "container_started": False, "rootfs_census_complete": True,
            "rootfs_members_examined": count, "rootfs_regular_files": len(files), "rootfs_regular_bytes": total,
            "sdk_prefix": sdk, "official_wheel_sha256": WHEEL_SHA256, "official_record": {"rows": 513, "hashed_rows": 512},
            "installed_pip": {"source_files": source_rows, "bytecode_files": bytecode, "record": installed_record, "record_evidence": retain(kept[record_path]), "bom": {"path": bom_path, **retain(bom), "setuptools_components": package_components(bom)}, "pkg_resources": pkg_resources},
            "ensurepip_wheel": {"path": bundled[0], **retain(kept[bundled[0]])}, "setuptools_distributions": distributions, "archive_setuptools_distributions": archive_distributions,
            "package_index_files": index_files, "archive_census": archives, "raw_scan": raw_evidence, "sbom_files": sboms,
            "interpretation": "Physical attribution only; no vulnerability disposition or severity change."}
    if fixture is not None:
        result["fixture_evidence"] = fixture
    return result


def checked(args):
    value = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if value.returncode:
        raise ValueError("public image evidence command failed: " + args[0])
    return value.stdout


def collect(image, config_digest, architecture, wheel_path, raw_report_path, output_dir, *, controlled_fixture=False):
    if architecture not in ("amd64", "arm64") or not DIGEST.fullmatch(config_digest):
        raise ValueError("explicit native architecture and immutable config digest required")
    trivy_raw(bounded_file(raw_report_path), config_digest, architecture)
    destination = no_links(output_dir)
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("fresh empty evidence output directory required")
    inspected = json.loads(checked(["docker", "image", "inspect", image]))
    if len(inspected) != 1 or any(inspected[0].get(k) != v for k, v in {"Id": config_digest, "Os": "linux", "Architecture": architecture}.items()):
        raise ValueError("actual image config/native architecture differs")
    container = checked(["docker", "create", "--entrypoint", "/bin/false", config_digest]).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise ValueError("unexpected stopped container identity")
    process = None
    try:
        process = subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        result = collect_rootfs(process.stdout, wheel_path, raw_report_path, output_dir, controlled_fixture=controlled_fixture)
        if process.wait(timeout=120) != 0:
            raise ValueError("complete stopped rootfs export failed")
        result.update({"image": image, "config_digest": config_digest, "architecture": architecture})
    finally:
        if process is not None and process.poll() is None:
            process.kill(); process.wait(timeout=30)
        removed = subprocess.run(["docker", "rm", container], capture_output=True, timeout=30)
        if removed.returncode:
            raise ValueError("could not remove own stopped evidence container")
    Path(output_dir, "python-runtime-evidence.json").write_bytes(canonical(result) + b"\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("image", "config-digest", "architecture", "wheel-path", "raw-report-path", "output-dir"):
        parser.add_argument("--" + name, required=True)
    args = vars(parser.parse_args())
    result = collect(**args)
    print(json.dumps({"architecture": result["architecture"], "config_digest": result["config_digest"], "qualified": result["qualified"], "evidence_sha256": sha256(canonical(result) + b"\n")}))
