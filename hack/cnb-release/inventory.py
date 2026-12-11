"""Inspect exported CNB metadata and create verified dependency resource bundles.

Python 3.8+ validation/download; TOML inspection requires Python 3.11+.
Standard library only. Roots contain files safely exported from a
finished Builder image. No Builder code is executed. Downloads neither consult
proxy/netrc credentials nor allow redirects to private network destinations.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
from typing import Dict
import re
import socket
import ssl
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


ARCHES = {"amd64", "arm64"}
LANGUAGES = ("java", "nodejs", "python", "golang", "dotnet", "php")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
VERSIONS = re.compile(r"^\d+(?:\.\d+)*(?:[+_\-][0-9A-Za-z.+_\-]+)?$")
ALIASES = {"amd64": "amd64", "x86_64": "amd64", "x64": "amd64", "arm64": "arm64", "aarch64": "arm64"}


def _remove_prefix(value, prefix):
    return value[len(prefix):] if value.startswith(prefix) else value


def _is_relative_to(path, root):
    # Path components, including equality, match Path.is_relative_to semantics.
    # Callers resolve first; lexical string-prefix checks are never sufficient.
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _architecture(value):
    return ALIASES.get(str(value).lower(), str(value).lower())


def _required_text(value, label):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError(f"missing or invalid {label}")
    return value


def _path(value):
    value = _required_text(value, "artifact path")
    if value.startswith("/") or "\\" in value or value == "manifest.json":
        raise ValueError("unsafe or reserved artifact path")
    decoded = value
    for _ in range(4):
        if any(part in ("", ".", "..") for part in decoded.split("/")) or "\\" in decoded:
            raise ValueError("unsafe artifact path")
        next_value = unquote(decoded)
        if next_value.count("/") != decoded.count("/"):
            raise ValueError("encoded path separator is not permitted")
        if next_value == decoded:
            return value
        decoded = next_value
    raise ValueError("excessively encoded artifact path")


def _uri(value, *, prefix=False, redirect=False):
    value = _required_text(value, "HTTPS URI")
    if any(c.isspace() for c in value):
        raise ValueError("whitespace in HTTPS URI")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid HTTPS URI") from exc
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or (parsed.query and not redirect) or parsed.fragment):
        raise ValueError("dependency URI must be HTTPS without credentials, query or fragment")
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "metadata.google.internal", "metadata", "instance-data") or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("private or metadata host is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise ValueError("private or metadata IP address is not allowed")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid HTTPS port")
    if prefix:
        path = parsed.path.rstrip("/")
        if path:
            _path(_remove_prefix(path, "/"))
    else:
        _path(_remove_prefix(parsed.path, "/"))
    return parsed


def _checksums(dependency, *, require_complete=False):
    hashes = {}
    if dependency.get("sha256"):
        value = dependency["sha256"]
        if not isinstance(value, str) or not SHA256.fullmatch(value.lower()):
            raise ValueError("invalid dependency SHA256 checksum")
        hashes["sha256"] = value.lower()
    if dependency.get("checksum"):
        checksum = dependency["checksum"]
        if not isinstance(checksum, str) or ":" not in checksum:
            raise ValueError("dependency checksum must declare sha256 or sha512")
        algorithm, value = checksum.lower().split(":", 1)
        length = {"sha256": 64, "sha512": 128}.get(algorithm)
        if not length or not re.fullmatch(r"[0-9a-f]{" + str(length) + r"}", value):
            raise ValueError("invalid dependency checksum")
        if algorithm in hashes and hashes[algorithm] != value:
            raise ValueError("conflicting dependency SHA256 checksum")
        hashes[algorithm] = value
    if not hashes:
        raise ValueError("missing dependency SHA256 or SHA512 checksum")
    if require_complete and "sha256" not in hashes:
        raise ValueError("resource SHA256 is pending; download and verify upstream checksum first")
    return hashes


def _strings(value, label):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"invalid {label}")
    return value


def _distribution_matches(value, platform_os, platform_version):
    if not value:
        return True
    if not isinstance(value, dict):
        raise ValueError("invalid dependency distribution")
    name = value.get("name", value.get("id", ""))
    version = value.get("version", "")
    return (not name or name in ("*", platform_os)) and (not version or version in ("*", platform_version))


def _target_matches(target, arch, platform_os, platform_version):
    if not isinstance(target, dict):
        raise ValueError("invalid buildpack target")
    if target.get("os", "linux") not in ("*", "linux"):
        return False
    if target.get("arch") and _architecture(target["arch"]) not in ("*", arch):
        return False
    distributions = target.get("distributions")
    if distributions is not None:
        if not isinstance(distributions, list):
            raise ValueError("invalid target distributions")
        return any(_distribution_matches(item, platform_os, platform_version) for item in distributions)
    return _distribution_matches(target.get("distro", target.get("distribution")), platform_os, platform_version)


def _matches(dependency, buildpack, arch, platform_os, platform_version, stack):
    pack_stacks = buildpack.get("stacks", [])
    if pack_stacks:
        if not isinstance(pack_stacks, list) or any(not isinstance(item, dict) for item in pack_stacks):
            raise ValueError("invalid buildpack stacks")
        if not any(item.get("id") in ("*", stack) for item in pack_stacks):
            return False, True
    pack_targets = buildpack.get("targets")
    if pack_targets is not None:
        if not isinstance(pack_targets, list) or not pack_targets:
            raise ValueError("invalid buildpack targets")
        if not any(_target_matches(target, arch, platform_os, platform_version) for target in pack_targets):
            return False, True
    if dependency.get("os", "linux") not in ("*", "linux"):
        return False, True
    stacks = dependency.get("stacks", [])
    if stacks and "*" not in _strings(stacks, "dependency stacks") and stack not in stacks:
        return False, True
    if not _distribution_matches(dependency.get("distro", dependency.get("distribution")), platform_os, platform_version):
        return False, True
    dep_arch = dependency.get("arch")
    purl = dependency.get("purl", "")
    purl_arch = parse_qs(urlsplit(purl).query).get("arch", []) if isinstance(purl, str) else []
    if len(set(purl_arch)) > 1:
        raise ValueError("conflicting purl architecture declarations")
    if purl_arch:
        if dep_arch and _architecture(dep_arch) != _architecture(purl_arch[0]):
            raise ValueError("conflicting dependency architecture declarations")
        dep_arch = purl_arch[0]
    if dep_arch and _architecture(dep_arch) not in ("*", arch):
        return False, True
    targets = dependency.get("targets")
    if targets is not None:
        if not isinstance(targets, list) or not targets:
            raise ValueError("invalid dependency targets")
        return any(_target_matches(target, arch, platform_os, platform_version) for target in targets), True
    # A single dependency with no target is scoped to the exported image. If
    # several different files share its id/version, inspect_roots rejects the
    # ambiguity rather than guessing an architecture from filenames.
    return True, bool(dep_arch)


def _load_toml(path, root):
    import tomllib
    if path.is_symlink() or not _is_relative_to(path.resolve(), root.resolve()):
        raise ValueError("metadata file escapes the exported Builder root")
    with path.open("rb") as stream:
        return tomllib.load(stream)


def _groups(document):
    result = []
    orders = document.get("order", [])
    if not isinstance(orders, list):
        raise ValueError("invalid buildpack order")
    for order in orders:
        if not isinstance(order, dict) or not isinstance(order.get("group", []), list):
            raise ValueError("invalid buildpack order group")
        for item in order.get("group", []):
            result.append((_required_text(item.get("id"), "order buildpack id"), _required_text(item.get("version"), "order buildpack version")))
    return result


def _descendants(start, packs, target=None):
    visited, visiting = set(), set()

    def visit(key):
        if key in visiting:
            raise ValueError("cycle in buildpack order")
        if key in visited:
            return
        if key not in packs:
            raise ValueError(f"referenced buildpack is absent: {key[0]}@{key[1]}")
        if target is not None and not _matches({}, packs[key], *target)[0]:
            return
        visiting.add(key)
        for child in _groups(packs[key]):
            visit(child)
        visiting.remove(key)
        visited.add(key)

    for item in start:
        visit(item)
    return visited


def _version(value, language):
    value = _required_text(value, "dependency version")
    if not VERSIONS.fullmatch(value):
        raise ValueError("non-numeric dependency runtime version")
    numeric = re.match(r"\d+(?:\.\d+)*", value).group(0).split(".")
    if language == "java":
        return numeric[1] if numeric[0] == "1" and len(numeric) > 1 else numeric[0]
    if language == "nodejs":
        return value
    if len(numeric) < 2:
        raise ValueError("runtime version must include major and minor")
    return ".".join(numeric[:2])


def _sort_version(value):
    return tuple(int(part) for part in re.match(r"\d+(?:\.\d+)*", value).group(0).split("."))


def inspect_roots(roots: Dict[str, Path], platform_os="ubuntu", platform_version="24.04") -> dict:
    """Return dependencies and architecture-intersected UI language versions.

    Ordinary roots can provide all six languages, including PHP on Noble.
    Legacy ``amd64-php`` / ``arm64-php`` roots remain explicit PHP authorities
    for older Jammy snapshots and are not intersected with ordinary roots.
    Language defaults are candidates only: Java prefers the existing
    platform major 17; other defaults must match leaf buildpack metadata. The
    caller can apply its stricter platform policy without silently changing a
    major version. Full metadata versions are retained in raw_dependency_versions.
    SHA512-only upstream metadata keeps its official checksum and an empty
    sha256 until download_artifacts verifies the bytes and fills it in.
    """
    if not isinstance(roots, dict) or not roots:
        raise ValueError("at least one exported Builder root is required")
    manifest = {"schema_version": 1, "buildpacks": [], "artifacts": [], "languages": {},
                "nginx_buildpack_version": "", "raw_dependency_versions": {}, "language_architectures": {}}
    artifact_paths, pack_rows, language_sets, raw_sets, defaults = {}, set(), {}, {}, {}
    nginx_versions = set()
    language_architectures = {language: set() for language in LANGUAGES}
    legacy_php = any(str(key).endswith("-php") for key in roots)
    for root_key, supplied_root in sorted(roots.items()):
        php = str(root_key).endswith("-php")
        scoped_languages = ("php",) if php else tuple(language for language in LANGUAGES if language != "php" or not legacy_php)
        arch = str(root_key)[:-4] if str(root_key).endswith("-php") else str(root_key)
        if arch not in ARCHES:
            raise ValueError("root key must be amd64/arm64, optionally suffixed -php")
        root = Path(supplied_root)
        if not root.is_dir() or root.is_symlink():
            raise ValueError("exported Builder root is missing or a symlink")
        distro_version = "22.04" if php else platform_version
        stack_name = {"24.04": "noble", "22.04": "jammy", "26.04": "resolute"}.get(distro_version)
        if platform_os != "ubuntu" or not stack_name:
            raise ValueError("unsupported Builder distribution; provide a verified Ubuntu target")
        stack = f"io.buildpacks.stacks.{stack_name}"
        packs, rows = {}, []
        for config in sorted(root.rglob("buildpack.toml")):
            document = _load_toml(config, root)
            identity = document.get("buildpack", {})
            key = (_required_text(identity.get("id"), "buildpack id"), _required_text(identity.get("version"), "buildpack version"))
            if "{{" in key[1]:
                raise ValueError("Builder root contains unrendered source metadata")
            if key in packs and packs[key] != document:
                raise ValueError("conflicting buildpack metadata for the same id/version")
            packs[key] = document
            pack_rows.add((key[0], key[1], arch))
            dependencies = document.get("metadata", {}).get("dependencies", [])
            if not isinstance(dependencies, list):
                raise ValueError("invalid buildpack dependency list")
            ambiguous = {}
            for dependency in dependencies:
                if not isinstance(dependency, dict):
                    raise ValueError("invalid dependency record")
                matches, targeted = _matches(dependency, document, arch, platform_os, distro_version, stack)
                if not matches:
                    continue
                dep_id = _required_text(dependency.get("id"), "dependency id")
                version = _required_text(dependency.get("version"), "dependency version")
                uri = _required_text(dependency.get("uri"), "dependency URI")
                parsed = _uri(uri)
                checksums = _checksums(dependency)
                checksum = checksums.get("sha256", "")
                upstream_algorithm = "sha512" if "sha512" in checksums else "sha256"
                upstream_checksum = upstream_algorithm + ":" + checksums[upstream_algorithm]
                path = _remove_prefix(parsed.path, "/")
                if not targeted:
                    ambiguous.setdefault((dep_id, version), set()).add((uri, upstream_checksum))
                artifact = {"id": dep_id, "version": version, "uri": uri, "sha256": checksum,
                            "checksum": upstream_checksum, "path": path, "architectures": [arch], "buildpack": f"{key[0]}@{key[1]}"}
                previous = artifact_paths.get(path)
                if previous:
                    if _checksums(previous) != checksums:
                        raise ValueError(f"artifact path collision with conflicting checksum: {path}")
                    previous["architectures"] = sorted(set(previous["architectures"] + [arch]))
                else:
                    artifact_paths[path] = artifact
                rows.append((key, dependency, artifact))
            if any(len(values) > 1 for values in ambiguous.values()):
                raise ValueError("ambiguous dependency architecture; explicit target metadata is required")
        if not packs:
            raise ValueError("no finished buildpack metadata found in exported Builder")
        order_path = next((p for p in (root / "cnb" / "order.toml", root / "order.toml") if p.is_file()), None)
        if order_path is None:
            raise ValueError(f"{root_key}: finished Builder root order is required for language selection")
        ordered = _groups(_load_toml(order_path, root))
        if not ordered:
            raise ValueError(f"{root_key}: finished Builder root order must contain a buildpack group")
        reachable = _descendants(ordered, packs)
        primary_roots = set(ordered)
        ordinary_java = [key for key in primary_roots if key[0] == "paketo-buildpacks/java"]
        if len(ordinary_java) > 1:
            raise ValueError("ambiguous ordinary Java buildpack in root order")
        java_path = _descendants(ordinary_java, packs) if ordinary_java else set()
        if ordinary_java:
            providers = {key for key in java_path if key[0] == "paketo-buildpacks/bellsoft-liberica"}
            if len(providers) != 1:
                raise ValueError("ordinary JVM order must identify one BellSoft Liberica provider")
        root_versions = {language: set() for language in LANGUAGES}
        root_raw = {language: set() for language in LANGUAGES}
        composite_ids = {"nodejs": "paketo-buildpacks/nodejs", "python": "paketo-buildpacks/python",
                         "golang": "paketo-buildpacks/go", "dotnet": "paketo-buildpacks/dotnet-core", "php": "paketo-buildpacks/php"}
        language_paths = {"java": java_path}
        primary_languages = {"java"} if ordinary_java else set()
        for language, composite_id in composite_ids.items():
            composites = [key for key in primary_roots if key[0] == composite_id]
            if len(composites) > 1:
                raise ValueError(f"ambiguous {language} buildpack in root order")
            if composites:
                primary_languages.add(language)
            # PHP may be present in the image for another target. Its entire
            # effective composite path, as well as the runtime leaf, must match
            # this exported child before it contributes language choices.
            target = (arch, platform_os, distro_version, stack) if language == "php" else None
            language_paths[language] = _descendants(composites, packs, target) if composites else set()
        runtime_providers = {language: set() for language in LANGUAGES}
        for key, dependency, artifact in rows:
            dep_id = dependency["id"]
            language = None
            if key in java_path and dep_id in ("jdk", "jre"):
                language = "java"
            elif key[0] == "paketo-buildpacks/node-engine" and dep_id in ("node", "nodejs"):
                language = "nodejs"
            elif key[0] == "paketo-buildpacks/cpython" and dep_id in ("python", "cpython"):
                language = "python"
            elif dep_id in ("go", "golang") and key[0] in ("paketo-buildpacks/go-dist", "paketo-buildpacks/go"):
                language = "golang"
            elif dep_id in ("dotnet-runtime", "dotnet-core-runtime", "aspnetcore", "dotnet-aspnetcore-runtime", "dotnet-core-aspnet-runtime"):
                language = "dotnet"
            elif key[0] == "paketo-buildpacks/php-dist" and dep_id in ("php", "php-dist"):
                language = "php"
            if language in scoped_languages and key in reachable and language not in primary_languages:
                raise ValueError(f"{root_key}: primary {language} composite is absent; an auxiliary runtime cannot define language choices")
            if language in scoped_languages and key in language_paths[language]:
                runtime_providers[language].add(key)
                # Alternative groups may use different runtime implementations.
                # Metadata alone cannot prove a global version choice for them.
                if len(runtime_providers[language]) > 1:
                    provider_names = ", ".join(f"{name}@{version}" for name, version in sorted(runtime_providers[language]))
                    raise ValueError(f"{root_key}: multiple {language} runtime providers in primary order ({provider_names}); group compatibility must be proven")
                root_versions[language].add(_version(artifact["version"], language))
                root_raw[language].add(artifact["version"])
                metadata = packs[key].get("metadata", {})
                candidate = metadata.get("default-versions", {}).get(dep_id)
                if candidate:
                    defaults.setdefault(language, set()).add(str(candidate))
                for configuration in metadata.get("configurations", []):
                    if configuration.get("name") == "BP_JVM_VERSION" and language == "java" and configuration.get("default"):
                        defaults.setdefault(language, set()).add(str(configuration["default"]))
            if not php and key[0] == "paketo-buildpacks/nginx" and (
                    (language_paths["nodejs"] and key in language_paths["nodejs"])
                    or (not language_paths["nodejs"] and key in reachable)):
                nginx_versions.add(key[1])
        # Every provided architecture in a language's selected environment
        # participates, including a missing runtime (empty set).
        for language in scoped_languages:
            language_sets.setdefault(language, []).append(root_versions[language])
            raw_sets.setdefault(language, []).append(root_raw[language])
            if root_versions[language]:
                language_architectures[language].add(arch)
    manifest["buildpacks"] = [{"id": item[0], "version": item[1], "arch": item[2]} for item in sorted(pack_rows)]
    manifest["artifacts"] = [artifact_paths[path] for path in sorted(artifact_paths)]
    for language in LANGUAGES:
        entries = language_sets.get(language, [])
        versions = sorted(set.intersection(*entries) if entries else set(), key=_sort_version)
        default = "17" if language == "java" and "17" in versions else ""
        if language != "java":
            candidates = [value for value in versions if any(_default_matches(value, candidate) for candidate in defaults.get(language, set()))]
            if candidates:
                default = max(candidates, key=_sort_version)
        manifest["languages"][language] = [{"version": value, "default": value == default} for value in versions]
        manifest["language_architectures"][language] = sorted(language_architectures[language]) if versions else []
        raw = raw_sets.get(language, [])
        manifest["raw_dependency_versions"][language] = sorted(set.intersection(*raw) if raw else set(), key=_sort_version)
    if len(nginx_versions) > 1:
        raise ValueError("selected architectures have inconsistent Nginx buildpack versions")
    manifest["nginx_buildpack_version"] = next(iter(nginx_versions), "")
    validate_manifest(manifest)
    return manifest


def _default_matches(version, candidate):
    prefix = re.split(r"[xX*]", candidate, maxsplit=1)[0].rstrip(".")
    return bool(prefix) and (version == prefix or version.startswith(prefix + "."))


def validate_manifest(manifest, *, require_complete=False):
    """Validate inputs; require_complete rejects pending SHA256 before publishing."""
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError("unsupported dependency manifest schema")
    for name in ("buildpacks", "artifacts"):
        if not isinstance(manifest.get(name), list):
            raise ValueError(f"invalid manifest {name}")
    if not isinstance(manifest.get("languages"), dict) or not isinstance(manifest.get("nginx_buildpack_version"), str):
        raise ValueError("invalid manifest language or Nginx metadata")
    for pack in manifest["buildpacks"]:
        if not isinstance(pack, dict) or pack.get("arch") not in ARCHES:
            raise ValueError("invalid buildpack architecture")
        _required_text(pack.get("id"), "buildpack id")
        _required_text(pack.get("version"), "buildpack version")
    seen = {}
    for artifact in manifest["artifacts"]:
        if not isinstance(artifact, dict):
            raise ValueError("invalid artifact")
        for key in ("id", "version", "buildpack"):
            _required_text(artifact.get(key), f"artifact {key}")
        path = _path(artifact.get("path"))
        parsed = _uri(artifact.get("uri"))
        if _remove_prefix(parsed.path, "/") != path:
            raise ValueError("artifact path does not match dependency URI path")
        if not isinstance(artifact.get("sha256"), str):
            raise ValueError("invalid artifact SHA256 checksum")
        checksums = _checksums(artifact, require_complete=require_complete)
        architectures = artifact.get("architectures")
        if not isinstance(architectures, list) or not architectures or any(item not in ARCHES for item in architectures) or len(set(architectures)) != len(architectures):
            raise ValueError("invalid artifact architectures")
        if path in seen:
            raise ValueError("duplicate or conflicting artifact path")
        seen[path] = checksums
    for language, entries in manifest["languages"].items():
        if language not in LANGUAGES or not isinstance(entries, list):
            raise ValueError("invalid manifest language")
        versions = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("default"), bool):
                raise ValueError("invalid language version entry")
            version = _required_text(entry.get("version"), "language version")
            if _version(version, language) != version or version in versions:
                raise ValueError("duplicate or non-normalized language version")
            versions.add(version)
        if sum(entry["default"] for entry in entries) > 1:
            raise ValueError("multiple language defaults")
    return True


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """Resolve once and connect to that verified public address (no rebinding)."""
    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(address[4][0]).is_global for address in addresses):
            raise ValueError("dependency download resolved to a non-public address")
        last_error = None
        for family, socktype, proto, _, address in addresses:
            candidate = socket.socket(family, socktype, proto)
            try:
                candidate.settimeout(self.timeout)
                candidate.connect(address)
                self.sock = self._context.wrap_socket(candidate, server_hostname=self.host)
                return
            except OSError as exc:
                candidate.close()
                last_error = exc
        raise OSError("could not connect to dependency host") from last_error


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_PublicHTTPSConnection, request, context=ssl.create_default_context())


class _PublicRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        # GitHub release assets use signed query parameters on a public HTTPS
        # redirect. Only redirects may contain queries; catalog URIs may not.
        _uri(newurl, redirect=True)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _safe_open(request, timeout):
    _uri(request.full_url)
    opener = build_opener(ProxyHandler({}), _PublicHTTPSHandler(), _PublicRedirectHandler())
    return opener.open(request, timeout=timeout)


def _safe_local(base, path, *, mkdir=False):
    base = Path(base)
    if base.is_symlink():
        raise ValueError("dependency directory must not be a symlink")
    base = base.absolute()
    current = base
    for part in PurePosixPath(_path(path)).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("dependency path must not contain symlinks")
    if not _is_relative_to(current.resolve(), base.resolve()):
        raise ValueError("dependency path escapes destination")
    if mkdir:
        current.parent.mkdir(parents=True, exist_ok=True)
    return current


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_file(path, expected):
    digests = {algorithm: hashlib.new(algorithm) for algorithm in set(expected) | {"sha256"}}
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            for digest in digests.values():
                digest.update(chunk)
    if any(digests[algorithm].hexdigest() != value for algorithm, value in expected.items()):
        return None
    return digests["sha256"].hexdigest()


class _HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        chunk = self.stream.read(size)
        self.digest.update(chunk)
        return chunk


def _apache_archive(artifact):
    """Select only the same declared Tomcat/TomEE file in the official archive."""
    parsed = _uri(artifact["uri"])
    path = _path(artifact["path"])
    _checksums(artifact)
    if (parsed.hostname not in ("downloads.apache.org", "dlcdn.apache.org")
            or parsed.netloc != parsed.hostname or parsed.path != "/" + path):
        return None
    version = artifact.get("version", "")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
        return None
    if artifact.get("id") == "tomcat":
        expected = "tomcat/tomcat-" + version.split(".")[0] + "/v" + version + "/bin/apache-tomcat-" + version + ".tar.gz"
    elif artifact.get("id") in ("tomee-microprofile", "tomee-plume", "tomee-plus", "tomee-webprofile"):
        flavor = _remove_prefix(artifact["id"], "tomee-")
        expected = "tomee/tomee-" + version + "/apache-tomee-" + version + "-" + flavor + ".tar.gz"
    else:
        return None
    if path != expected:
        return None
    url = "https://archive.apache.org/dist/" + path
    _uri(url)
    return url


def download_artifacts(manifest, destination, mirror_base=None, *, opener=None, timeout=60):
    """Download to original URI paths and atomically expose only verified files.

    ``opener(Request, timeout=...)`` can be supplied by offline tests. The default
    opener uses HTTPS with verified public DNS addresses, no ambient proxies,
    cookies, credentials or access to cloud instance metadata.
    After official upstream checksums match, each artifact's sha256 is updated
    in-place so SHA512-only upstream resources can be published by SHA256.
    """
    validate_manifest(manifest)
    if mirror_base is not None:
        _uri(mirror_base, prefix=True)
    destination = Path(destination)
    # Validate every target before writing any file.
    targets = [(item, _safe_local(destination, item["path"])) for item in manifest["artifacts"]]
    downloaded, reused = [], []
    open_resource = opener or _safe_open
    for artifact, target in targets:
        expected = _checksums(artifact)
        if target.exists():
            if not target.is_file():
                raise ValueError("artifact destination is not a regular file")
            verified = _verify_file(target, expected)
            if verified:
                artifact["sha256"] = verified
                reused.append(artifact["path"])
                continue
            target.unlink()
        target = _safe_local(destination, artifact["path"], mkdir=True)
        url = (mirror_base.rstrip("/") + "/" + artifact["path"]) if mirror_base else artifact["uri"]
        _uri(url)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".cnb-download-", delete=False) as output:
                temporary = Path(output.name)
                digests = {algorithm: hashlib.new(algorithm) for algorithm in set(expected) | {"sha256"}}
                try:
                    response = open_resource(Request(url, headers={"User-Agent": "rainbond-cnb-release/1"}), timeout=timeout)
                except HTTPError as error:
                    archive = _apache_archive(artifact) if mirror_base is None and error.code == 404 and url == artifact["uri"] else None
                    if archive is None:
                        raise
                    error.close()
                    response = open_resource(Request(archive, headers={"User-Agent": "rainbond-cnb-release/1"}), timeout=timeout)
                with response:
                    for chunk in iter(lambda: response.read(1024 * 1024), b""):
                        output.write(chunk)
                        for digest in digests.values():
                            digest.update(chunk)
                output.flush()
                os.fsync(output.fileno())
            if any(digests[algorithm].hexdigest() != value for algorithm, value in expected.items()):
                raise ValueError(f"dependency checksum mismatch: {artifact['path']}")
            # Re-check path components after network I/O before publishing.
            _safe_local(destination, artifact["path"])
            os.replace(temporary, target)
            artifact["sha256"] = digests["sha256"].hexdigest()
            downloaded.append(artifact["path"])
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return {"downloaded": downloaded, "reused": reused}


def bundle_artifacts(manifest, destination, output, arch):
    """Write a deterministic tar.gz of the exact manifest resources for arch."""
    validate_manifest(manifest, require_complete=True)
    if arch not in ARCHES:
        raise ValueError("unsupported bundle architecture")
    selected = [item for item in manifest["artifacts"] if arch in item["architectures"]]
    if not selected:
        raise ValueError("manifest contains no resources for bundle architecture")
    paths = []
    for artifact in selected:
        path = _safe_local(Path(destination), artifact["path"])
        if not path.is_file() or _verify_file(path, _checksums(artifact, require_complete=True)) != artifact["sha256"]:
            raise ValueError(f"missing resource or SHA256 checksum mismatch: {artifact['path']}")
        paths.append((artifact, path))
    output = Path(output)
    if output.is_symlink():
        raise ValueError("bundle output must not be a symlink")
    if any(output.resolve() == path.resolve() for _, path in paths):
        raise ValueError("bundle output would overwrite a dependency resource")
    output.parent.mkdir(parents=True, exist_ok=True)
    bundled_manifest = json.loads(json.dumps(manifest))
    bundled_manifest["artifacts"] = [{**item, "architectures": [arch]} for item in selected]
    bundled_manifest["buildpacks"] = [item for item in manifest["buildpacks"] if item["arch"] == arch]
    serialized = (json.dumps(bundled_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".cnb-bundle-", delete=False) as stream:
            temporary = Path(stream.name)
            with gzip.GzipFile(fileobj=stream, filename="", mode="wb", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(serialized)
                    info.mode = 0o644
                    archive.addfile(info, io.BytesIO(serialized))
                    for artifact, path in sorted(paths, key=lambda item: item[0]["path"]):
                        # Stream large JDK resources. Re-hash the exact bytes
                        # written so a changed cache never becomes a bundle.
                        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                        with os.fdopen(descriptor, "rb") as resource:
                            reader = _HashingReader(resource)
                            info = tarfile.TarInfo(artifact["path"])
                            info.size = os.fstat(resource.fileno()).st_size
                            info.mode = 0o644
                            archive.addfile(info, reader)
                            if reader.read(1) or reader.digest.hexdigest() != artifact["sha256"]:
                                raise ValueError("resource SHA256 changed while packaging")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return output
