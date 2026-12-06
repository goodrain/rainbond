#!/usr/bin/env python3
"""Read-only smart Git HTTP for this disposable job's generated fixture repos."""
import argparse
import http.server
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, unquote, urlsplit


def backend_environment(root, request_path, method, headers, address, port):
    request = urlsplit(request_path)
    path = unquote(request.path)
    match = re.fullmatch(r'/([a-z0-9][a-z0-9_-]*\.git)/(info/refs|git-upload-pack)', path)
    if not match or parse_qs(request.query).get('service', ['git-upload-pack']) != ['git-upload-pack']:
        raise ValueError('only fixture upload-pack is exposed')
    target = (root / match.group(1)).resolve()
    if target.parent != root.resolve() or not target.is_dir():
        raise ValueError('fixture repository missing or outside source root')
    if method not in ('GET', 'POST') or method == 'POST' and match.group(2) != 'git-upload-pack':
        raise ValueError('write methods are forbidden')
    # No inherited auth/header/config environment reaches the CGI child.
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(GIT_PROJECT_ROOT=str(root.resolve()), GIT_HTTP_EXPORT_ALL='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_CONFIG_NOSYSTEM='1', PATH_INFO=path, QUERY_STRING=request.query, REQUEST_METHOD=method,
               CONTENT_TYPE=headers.get('Content-Type', ''), CONTENT_LENGTH=headers.get('Content-Length', '0'),
               REMOTE_ADDR=address, SERVER_PROTOCOL='HTTP/1.1', SERVER_NAME='fixture', SERVER_PORT=str(port))
    if headers.get('Content-Encoding') in ('gzip', 'identity'):
        env['HTTP_CONTENT_ENCODING'] = headers['Content-Encoding']
    return env


def handler(root):
    executable = Path(subprocess.check_output(['git', '--exec-path'], text=True).strip()) / 'git-http-backend'
    if not executable.is_file():
        raise RuntimeError('installed Git lacks git-http-backend')

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve(self):
            try:
                env = backend_environment(root, self.path, self.command, self.headers,
                                          self.client_address[0], self.server.server_port)
                size = int(env['CONTENT_LENGTH'])
                if size < 0 or size > 4 * 1024 * 1024 or self.headers.get('Transfer-Encoding'):
                    raise ValueError('unsupported request body')
            except (ValueError, TypeError):
                self.send_error(403, 'read-only fixture request rejected')
                return
            try:
                response = subprocess.run([str(executable)], input=self.rfile.read(size), env=env,
                                          capture_output=True, timeout=30, check=True).stdout
                delimiter = b'\r\n\r\n' if b'\r\n\r\n' in response else b'\n\n'
                head, body = response.split(delimiter, 1)
                fields = [line.decode('latin1').split(':', 1) for line in head.splitlines()]
                status = next((int(value.strip().split()[0]) for key, value in fields if key.lower() == 'status'), 200)
                self.send_response(status)
                for key, value in fields:
                    if key.lower() not in ('status', 'content-length'):
                        self.send_header(key, value.strip())
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (subprocess.SubprocessError, OSError, ValueError):
                self.send_error(502, 'fixture backend failed')

        do_GET = serve
        do_POST = serve

    return Handler


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--bind', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=9080)
    args = parser.parse_args()
    http.server.ThreadingHTTPServer((args.bind, args.port), handler(args.root)).serve_forever()
