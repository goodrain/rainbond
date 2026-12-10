#!/usr/bin/env python3
"""Generate platform CNB defaults from a validated release manifest.

The manifest must be produced from the completed image inventory. This tool does
not fetch images or claim that a supplied manifest is signed or independently
verified; the release pipeline owns that evidence and must run it first.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import subprocess
import tempfile

LANGUAGES = ("java", "nodejs", "python", "golang", "dotnet", "php")
IMAGE_CONSTANTS = {
    "builder": ("CNBBuilderImage", "CNBBuilderImageName"),
    "run": ("CNBRunImage", "CNBRunImageName"),
    "php_builder": ("PHPCNBBuilderImage", "PHPCNBBuilderImageName"),
    "php_run": ("PHPCNBRunImage", "PHPCNBRunImageName"),
    "buildkit": ("CNBBuildKitImage", "CNBBuildKitImageName"),
}
GENERATED_PATH = "util/constants/cnb_release_generated.go"
NUMBER = r"(?:0|[1-9][0-9]{0,3})"
VERSION_FORMATS = {
    "java": r"[1-9][0-9]{0,3}",
    "nodejs": NUMBER + r"\." + NUMBER + r"\." + NUMBER,
    **{key: NUMBER + r"\." + NUMBER for key in ("python", "golang", "dotnet", "php")},
}
IMAGE_FORMAT = re.compile(
    r"(?:[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}"
)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def load_manifest(path):
    with Path(path).open(encoding="utf-8") as handle:
        manifest = json.load(handle, object_pairs_hook=_unique_object)
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest):
    if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        raise ValueError("schema_version must be integer 1")
    if not isinstance(manifest.get("release"), str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+-release", manifest["release"]):
        raise ValueError("release must be v<major>.<minor>.<patch>-release")
    images = manifest.get("images")
    if not isinstance(images, dict):
        raise ValueError("images must contain every required pinned image reference")
    for key in IMAGE_CONSTANTS:
        value = images.get(key)
        if not isinstance(value, str) or len(value) > 1024 or not IMAGE_FORMAT.fullmatch(value):
            raise ValueError("images." + key + " must be a safe image reference pinned with a sha256 digest")
    languages = manifest.get("languages")
    if not isinstance(languages, dict) or set(languages) != set(LANGUAGES):
        raise ValueError("languages must contain exactly java, nodejs, python, golang, dotnet and php")
    for language in LANGUAGES:
        entries = languages[language]
        if not isinstance(entries, list) or not entries or len(entries) > 1000:
            raise ValueError("languages." + language + " must be a nonempty bounded list")
        seen = set()
        defaults = 0
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get("default")) is not bool:
                raise ValueError(language + " entries require a boolean default")
            version = entry.get("version")
            if not isinstance(version, str) or not re.fullmatch(VERSION_FORMATS[language], version):
                raise ValueError("invalid " + language + " platform version")
            if version in seen:
                raise ValueError("duplicate " + language + " version: " + version)
            seen.add(version)
            defaults += entry["default"]
        if defaults != 1:
            raise ValueError(language + " must have exactly one default version")
    language_architectures = manifest.get("language_architectures")
    image_architectures = manifest.get("image_architectures")
    if not isinstance(language_architectures, dict) or set(language_architectures) != set(LANGUAGES):
        raise ValueError("language_architectures must contain actual support for every language")
    if not isinstance(image_architectures, dict) or set(image_architectures) != set(images):
        raise ValueError("image_architectures must contain actual support for every image")
    for kind, records in (("language", language_architectures), ("image", image_architectures)):
        for key, architectures in records.items():
            if (not isinstance(architectures, list) or not architectures
                    or any(arch not in ("amd64", "arm64") for arch in architectures)
                    or len(set(architectures)) != len(architectures)):
                raise ValueError(kind + " architecture support must be nonempty, unique amd64/arm64 entries")
    for language, architectures in language_architectures.items():
        builder, run = ("php_builder", "php_run") if language == "php" else ("builder", "run")
        if not set(architectures) <= (set(image_architectures[builder]) & set(image_architectures[run])):
            raise ValueError(language + " architecture support exceeds its builder/run images")
    nginx_version = manifest.get("nginx_buildpack_version")
    if not isinstance(nginx_version, str) or not re.fullmatch(NUMBER + r"\." + NUMBER + r"\." + NUMBER, nginx_version):
        raise ValueError("nginx_buildpack_version must be an exact numeric buildpack version")
    mirror = manifest.get("dependency_mirror")
    if not isinstance(mirror, str) or len(mirror) > 2048 or any(char.isspace() for char in mirror):
        raise ValueError("dependency_mirror must be a fixed HTTPS snapshot URL")
    parsed = urlsplit(mirror)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.path.strip("/"):
        raise ValueError("dependency_mirror must be a fixed HTTPS snapshot URL without credentials or query")
    if "snapshot" in manifest:
        snapshot = manifest["snapshot"]
        if not isinstance(snapshot, str) or not re.fullmatch(r"[0-9a-f]{16}", snapshot):
            raise ValueError("snapshot must be a 16-hex identifier")
        if not mirror.rstrip("/").endswith("/releases/" + snapshot + "/dependencies"):
            raise ValueError("dependency_mirror must bind /releases/<snapshot>/dependencies for the selected snapshot")
    if "lock_sha256" in manifest and not re.fullmatch(r"[a-f0-9]{64}", str(manifest["lock_sha256"])):
        raise ValueError("lock_sha256 must be a SHA256 digest")
    return manifest


def generate_files(manifest, repo_root=None):
    """Return deterministic relative-path -> source text; never mutate input."""
    validate_manifest(manifest)
    snapshot = {key: value for key, value in manifest.items() if key != "generated_files"}
    lines = ["// Code generated by hack/cnb-release/platform_sync.py; DO NOT EDIT.",
             "// Source: the validated manifest of the completed CNB release.",
             "", "package constants", "",
             "// CNB release constants record the selected runtime and builder inventory.", "const (",
             '\tCNBReleaseVersion = ' + json.dumps(manifest["release"]),
             '\tCNBReleaseManifestSHA256 = ' + json.dumps(hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest())]
    lines.extend(["\tCNBReleaseLockSHA256 = " + json.dumps(manifest.get("lock_sha256", "")),
                  "\tCNBDependencyMirror = " + json.dumps(manifest["dependency_mirror"])])
    for key, (full_name, short_name) in IMAGE_CONSTANTS.items():
        reference = manifest["images"][key]
        lines.append('\t' + full_name + ' = ' + json.dumps(reference))
        lines.append('\t' + short_name + ' = ' + json.dumps(reference.rsplit('/', 1)[-1]))
    lines.extend(['\tCNBNginxBuildpackVersion = ' + json.dumps(manifest["nginx_buildpack_version"]),
                  ")", "", "// CNBVersion describes a verified runtime capability of this release.",
                  "type CNBVersion struct {", '\tVersion string `json:"version"`',
                  '\tDefault bool `json:"default"`', "}", "",
                  "var cnbReleaseLanguages = map[string][]CNBVersion{"])
    for language in LANGUAGES:
        lines.append('\t' + json.dumps(language) + ': {')
        entries = sorted(manifest["languages"][language], key=lambda entry: tuple(map(int, entry["version"].split('.'))))
        for entry in entries:
            lines.append('\t\t{Version: ' + json.dumps(entry["version"]) + ', Default: ' + str(entry["default"]).lower() + '},')
        lines.append('\t},')
    lines.extend(["}", "", "// CNBVersions returns a copy, so callers cannot mutate the release catalog.",
                  "func CNBVersions(language string) []CNBVersion {",
                  "\treturn append([]CNBVersion{}, cnbReleaseLanguages[language]...)", "}", "",
                  "// DefaultCNBVersion returns the declared default; unknown languages return empty.",
                  "func DefaultCNBVersion(language string) string {",
                  "\tfor _, version := range cnbReleaseLanguages[language] {",
                  "\t\tif version.Default {", "\t\t\treturn version.Version", "\t\t}", "\t}",
                  '\treturn ""', "}", ""])
    lines.extend(["// cnbReleaseArchitectures comes from completed image and language inventory.",
                  "var cnbReleaseArchitectures = map[string][]string{"])
    for language in LANGUAGES:
        lines.append("\t" + json.dumps(language) + ": {" + ", ".join(json.dumps(arch) for arch in sorted(manifest["language_architectures"][language])) + "},")
    lines.extend(["}", "", "// CNBArchitectures returns a copy of the language's verified target architectures.",
                  "func CNBArchitectures(language string) []string {",
                  "\treturn append([]string{}, cnbReleaseArchitectures[language]...)", "}", "",
                  "// SupportsCNBArchitecture never guesses support for an unknown language or target.",
                  "func SupportsCNBArchitecture(language, architecture string) bool {",
                  "\tfor _, supported := range cnbReleaseArchitectures[language] {",
                  "\t\tif supported == architecture { return true }", "\t}", "\treturn false", "}", ""])
    source = subprocess.run(["gofmt"], input="\n".join(lines), text=True, capture_output=True, check=True).stdout
    return {GENERATED_PATH: source}


def apply_manifest(manifest, repo_root, check=False):
    """Validate before writes; check mode only detects missing/stale files."""
    root = Path(repo_root).resolve()
    files = generate_files(manifest)
    changed = []
    for relative, content in files.items():
        path = root / relative
        if any(parent.is_symlink() for parent in [path, *path.parents] if parent != root and root in parent.parents):
            raise ValueError("refusing symlink in generated target: " + relative)
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            changed.append(relative)
    if check:
        if changed:
            raise ValueError("generated platform files are stale: " + ", ".join(changed))
        return changed
    for relative in changed:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(files[relative])
        try:
            os.chmod(temporary, 0o644)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        apply_manifest(load_manifest(args.manifest), args.repo_root, check=args.check)
    except (ValueError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as error:
        parser.exit(1, "platform generation failed: " + str(error) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
