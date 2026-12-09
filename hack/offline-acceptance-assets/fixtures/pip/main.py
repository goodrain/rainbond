import os
from offline_fixture import MARKER

if os.environ.get('PORT'):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(MARKER.encode())

        def log_message(self, *_args):
            pass

    HTTPServer(('0.0.0.0', int(os.environ['PORT'])), Handler).serve_forever()
else:
    print(MARKER)
