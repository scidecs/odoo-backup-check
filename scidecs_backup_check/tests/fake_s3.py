# -*- coding: utf-8 -*-
"""A small S3 server for tests: path-style, in memory, and it verifies every signature."""
import datetime
import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

from ..scidecs_backup_engine.storage import sign_v4

ACCESS, SECRET = "TESTACCESS", "test-secret-value"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _answer(self, status, body=b"", headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if "Content-Length" not in (headers or {}):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        server, url = self.server, urlsplit(self.path)
        path, query = unquote(url.path), dict(parse_qsl(url.query, keep_blank_values=True))
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        digest = hashlib.sha256(body).hexdigest()
        when = datetime.datetime.strptime(self.headers["x-amz-date"], "%Y%m%dT%H%M%SZ")
        expected = sign_v4(self.command, self.headers["Host"], path, query, {}, digest, ACCESS, SECRET, "us-east-1", when)
        if expected["Authorization"] != self.headers["Authorization"] or digest != self.headers["x-amz-content-sha256"]:
            return self._answer(403, b"<Error><Code>SignatureDoesNotMatch</Code><Message>No.</Message>"
                                     b"<StringToSign>do not show</StringToSign></Error>")
        server.calls.append((self.command, path, sorted(query)))
        if not path.startswith("/bucket/"):
            return self._answer(404, b"<Error><Code>NoSuchBucket</Code></Error>")
        if self.command == "POST" and "uploads" in query:
            server.parts["u1"] = {}
            return self._answer(200, b"<R xmlns='http://s3.amazonaws.com/doc/2006-03-01/'><UploadId>u1</UploadId></R>")
        if self.command == "PUT" and "uploadId" in query:
            server.parts[query["uploadId"]][int(query["partNumber"])] = body
            return self._answer(200, headers={"ETag": '"%s"' % hashlib.md5(body).hexdigest()})
        if self.command == "POST" and "uploadId" in query:
            parts = server.parts.pop(query["uploadId"])
            asked = [int(n) for n in re.findall(rb"<PartNumber>(\d+)<", body)]
            if server.fail_complete or asked != sorted(parts):
                return self._answer(200, b"<Error><Code>InternalError</Code><Message>Try again</Message></Error>")
            server.objects[path] = b"".join(parts[n] for n in asked)
            return self._answer(200, b"<CompleteMultipartUploadResult/>")
        if self.command == "PUT":
            server.objects[path] = body
            return self._answer(200)
        if self.command == "DELETE":
            server.parts.pop(query.get("uploadId"), None) if query else server.objects.pop(path, None)
            return self._answer(204)
        if path not in server.objects:
            return self._answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
        content = server.objects[path]
        if server.damage and self.command == "GET":
            content = content[:-1] + bytes([content[-1] ^ 1])
        return self._answer(200, content, {"Content-Length": str(len(content))})

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = _handle


class FakeS3(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.objects, self.parts, self.calls = {}, {}, []
        self.damage = self.fail_complete = False
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%s" % self.server_address[1]

    def stop(self):
        self.shutdown()
        self.server_close()
