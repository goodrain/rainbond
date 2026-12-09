#!/usr/bin/env python3
"""Produce and serve tiny authored dependency repositories with no proxy fallback."""
import argparse
import base64
import csv
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from urllib.parse import unquote, urlsplit
import zipfile

MARKER = 'rainbond-offline-dependency-1.0.0'
LANGUAGES = ('npm', 'pip', 'go', 'maven', 'nuget', 'composer')
BASE = Path(__file__).parent


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def safe_path(root, name):
    if not isinstance(name, str) or not name or '\\' in name:
        raise ValueError('unsafe fixture path')
    pieces = name.split('/')
    if any(piece in ('', '.', '..') for piece in pieces) or name.startswith('/'):
        raise ValueError('unsafe fixture path')
    path = root.joinpath(*pieces)
    if root.is_symlink() or any(root.joinpath(*pieces[:i]).is_symlink() for i in range(1, len(pieces) + 1)):
        raise ValueError('fixture symlinks forbidden')
    return path


def archive(files, kind):
    out = io.BytesIO()
    if kind == 'zip':
        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            for name, value in sorted(files.items()):
                row = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
                row.external_attr = 0o100644 << 16
                bundle.writestr(row, value)
    else:
        with gzip.GzipFile(fileobj=out, mode='wb', mtime=0, filename='') as zipped:
            with tarfile.open(fileobj=zipped, mode='w') as bundle:
                for name, value in sorted(files.items()):
                    row = tarfile.TarInfo(name)
                    row.size = len(value)
                    row.mode = 0o644
                    row.mtime = 0
                    bundle.addfile(row, io.BytesIO(value))
    return out.getvalue()


def wheel():
    dist = 'offline_fixture-1.0.0.dist-info/'
    files = {
        'offline_fixture/__init__.py': ('MARKER = ' + repr(MARKER) + '\n').encode(),
        dist + 'METADATA': b'Metadata-Version: 2.1\nName: offline-fixture\nVersion: 1.0.0\n',
        dist + 'WHEEL': b'Wheel-Version: 1.0\nGenerator: rainbond-offline-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
    }
    rows = []
    for name, data in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()
        rows.append((name, 'sha256=' + digest, str(len(data))))
    rows.append((dist + 'RECORD', '', ''))
    record = io.StringIO()
    csv.writer(record, lineterminator='\n').writerows(rows)
    files[dist + 'RECORD'] = record.getvalue().encode()
    return archive(files, 'zip')


def write_lock(root, maven_ready=False):
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('fixture symlinks forbidden')
        if path.is_file() and path.name != 'fixture-lock.json':
            name = path.relative_to(root).as_posix()
            files[name] = {'sha256': file_sha(path), 'size': path.stat().st_size}
    lock = {'schema_version': 1, 'kind': 'rainbond-internal-dependency-fixtures',
            'marker': MARKER, 'languages': list(LANGUAGES), 'maven_plugins_ready': maven_ready,
            'files': files}
    if maven_ready:
        lock['maven_origin'] = 'https://repo.maven.apache.org/maven2/'
    (root / 'fixture-lock.json').write_bytes(canonical(lock) + b'\n')
    return lock


def prepare(root):
    root = Path(root)
    if root.exists():
        raise ValueError('fixture output must be new')
    root.mkdir(parents=True)
    files = {
        'npm/offline-fixture-1.0.0.tgz': archive({
            'package/package.json': canonical({'name': 'offline-fixture', 'version': '1.0.0', 'main': 'index.js'}),
            'package/index.js': ('module.exports = ' + repr(MARKER) + ';\n').encode()}, 'tgz'),
        'pip/packages/offline_fixture-1.0.0-py3-none-any.whl': wheel(),
        'go/offline.fixture/marker/@v/list': b'v1.0.0\n',
        'go/offline.fixture/marker/@v/v1.0.0.info': canonical({'Version': 'v1.0.0', 'Time': '2020-01-01T00:00:00Z'}),
        'go/offline.fixture/marker/@v/v1.0.0.mod': b'module offline.fixture/marker\n\ngo 1.18\n',
        'go/offline.fixture/marker/@v/v1.0.0.zip': archive({
            'offline.fixture/marker@v1.0.0/go.mod': b'module offline.fixture/marker\n\ngo 1.18\n',
            'offline.fixture/marker@v1.0.0/marker.go': ('package marker\nconst Value = "' + MARKER + '"\n').encode()}, 'zip'),
        'maven/offline/fixture/marker/1.0.0/marker-1.0.0.pom': b'<project><modelVersion>4.0.0</modelVersion><groupId>offline.fixture</groupId><artifactId>marker</artifactId><version>1.0.0</version></project>',
        'maven/offline/fixture/marker/1.0.0/marker-1.0.0.jar': archive({'offline-marker.txt': MARKER.encode()}, 'zip'),
        'nuget/flat/offlinefixture/index.json': canonical({'versions': ['1.0.0']}),
        'nuget/flat/offlinefixture/1.0.0/offlinefixture.1.0.0.nupkg': archive({
            'OfflineFixture.nuspec': b'<?xml version="1.0"?><package><metadata><id>OfflineFixture</id><version>1.0.0</version><authors>Rainbond</authors><description>Offline acceptance fixture</description></metadata></package>',
            'buildTransitive/OfflineFixture.targets': ('<Project><Target Name="OfflineFixtureSource" BeforeTargets="CoreCompile"><WriteLinesToFile File="$(IntermediateOutputPath)OfflineFixture.g.cs" Lines="internal static class OfflineFixture { public const string Marker = &quot;' + MARKER + '&quot;%3B }" Overwrite="true"/><ItemGroup><Compile Include="$(IntermediateOutputPath)OfflineFixture.g.cs"/></ItemGroup></Target></Project>').encode()}, 'zip'),
        'composer/dist/offline-fixture-1.0.0.zip': archive({
            'fixture/composer.json': canonical({'name': 'offline/fixture', 'version': '1.0.0', 'autoload': {'files': ['marker.php']}}),
            'fixture/marker.php': ('<?php function offline_fixture_marker() { return "' + MARKER + '"; }\n').encode()}, 'zip'),
    }
    whl = files['pip/packages/offline_fixture-1.0.0-py3-none-any.whl']
    files['pip/simple/offline-fixture/index.html'] = ('<a href="../../packages/offline_fixture-1.0.0-py3-none-any.whl#sha256=' + hashlib.sha256(whl).hexdigest() + '">offline-fixture</a>').encode()
    for name, data in files.items():
        path = safe_path(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # Samples are checked in source, and their exact bytes form part of the lock.
    shutil.copytree(BASE / 'fixtures', root / 'samples')
    return write_lock(root)


def verify(root):
    root = Path(root).absolute()
    safe_path(root, 'fixture-lock.json')
    lock = json.loads((root / 'fixture-lock.json').read_bytes())
    if lock.get('schema_version') != 1 or lock.get('kind') != 'rainbond-internal-dependency-fixtures':
        raise ValueError('fixture lock schema differs')
    if set(lock.get('languages', [])) != set(LANGUAGES) or not isinstance(lock.get('files'), dict):
        raise ValueError('fixture lock inventory differs')
    for name, entry in lock['files'].items():
        path = safe_path(root, name)
        if not path.is_file() or path.stat().st_size != entry['size'] or file_sha(path) != entry['sha256']:
            raise ValueError('fixture bytes differ: ' + name)
    return lock


def hydrate_maven(root, tool='mvn'):
    """Connected producer only. Capture actual pinned-plugin transitive closure."""
    root = Path(root).absolute()
    verify(root)
    with tempfile.TemporaryDirectory(prefix='rainbond-fixture-maven-') as temp:
        work = Path(temp)
        repo = work / 'repository'
        shutil.copytree(root / 'maven', repo)
        app = work / 'app'
        shutil.copytree(root / 'samples/maven', app)
        # The warm producer may access Maven Central. Acceptance never calls this.
        home = work / 'home'
        home.mkdir()
        settings = work / 'settings.xml'
        settings.write_text('<settings><mirrors><mirror><id>central</id><mirrorOf>*</mirrorOf><url>https://repo.maven.apache.org/maven2/</url></mirror></mirrors></settings>')
        environment = {'PATH': __import__('os').environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home)}
        subprocess.run([tool, '-B', '-ntp', '--settings', str(settings), '-Dmaven.repo.local=' + str(repo), '-DskipTests', 'package'],
                       cwd=app, env=environment, check=True, timeout=600, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for path in repo.rglob('*'):
            if path.is_file() and path.suffix in ('.jar', '.pom'):
                target = root / 'maven' / path.relative_to(repo)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
                target.with_name(target.name + '.sha1').write_text(hashlib.sha1(path.read_bytes()).hexdigest())
    return write_lock(root, maven_ready=True)


def server(root, host='127.0.0.1', port=8080):
    root = Path(root).absolute()
    lock = verify(root)
    composer_sha1 = hashlib.sha1((root / 'composer/dist/offline-fixture-1.0.0.zip').read_bytes()).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = unquote(urlsplit(self.path).path).lstrip('/')
            if path == 'nuget/index.json':
                address = self.headers.get('Host', '')
                if not address or any(c in address for c in '/\\\r\n@'):
                    self.send_error(400)
                    return
                self.respond(canonical({'version': '3.0.0', 'resources': [
                    {'@id': 'http://' + address + '/nuget/flat/', '@type': 'PackageBaseAddress/3.0.0'}]}), 'application/json')
                return
            if path == 'composer/packages.json':
                address = self.headers.get('Host', '')
                if not address or any(c in address for c in '/\\\r\n@'):
                    self.send_error(400)
                    return
                self.respond(canonical({'packages': {'offline/fixture': {'1.0.0': {
                    'name': 'offline/fixture', 'version': '1.0.0',
                    'dist': {'type': 'zip', 'url': 'http://' + address + '/composer/dist/offline-fixture-1.0.0.zip',
                             'shasum': composer_sha1},
                    'autoload': {'files': ['marker.php']}}}}}), 'application/json')
                return
            # A PEP 503 project index is a locked file, never a directory listing.
            if path.endswith('/'):
                path += 'index.html'
            # No directory listing, redirects, external requests, or credentials.
            entry = lock['files'].get(path)
            try:
                file = safe_path(root, path)
                if not entry or not file.is_file() or file.stat().st_size != entry['size'] or file_sha(file) != entry['sha256']:
                    raise ValueError('unlocked bytes')
                self.respond(file.read_bytes(), 'text/html' if path.endswith('.html') else 'application/octet-stream')
            except (ValueError, OSError):
                self.send_error(404)

        def respond(self, data, mime):
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('prepare')
    p.add_argument('--output', required=True, type=Path)
    p = commands.add_parser('hydrate-maven')
    p.add_argument('--root', required=True, type=Path)
    p.add_argument('--maven-tool', default='mvn')
    p = commands.add_parser('serve')
    p.add_argument('--root', required=True, type=Path)
    p.add_argument('--bind', default='127.0.0.1')
    p.add_argument('--port', default=8080, type=int)
    args = parser.parse_args()
    if args.command == 'prepare':
        prepare(args.output)
    elif args.command == 'hydrate-maven':
        hydrate_maven(args.root, args.maven_tool)
    else:
        server(args.root, args.bind, args.port).serve_forever()


if __name__ == '__main__':
    main()
