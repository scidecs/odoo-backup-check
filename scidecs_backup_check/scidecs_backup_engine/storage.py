# -*- coding: utf-8 -*-
"""Where backup files go: a folder on this server, an SFTP server or S3-compatible storage.

Every storage has the same few methods: ``put``, ``get``, ``size``, ``delete`` and ``test``.
File names are checked in each of them, so nothing outside the configured folder can be touched.
"""
import base64
import contextlib
import datetime
import hashlib
import hmac
import io
import os
import re
import secrets
import shutil
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlsplit

CHUNK = 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\.(zip|dump|txt)$")
TIMEOUT = (30, 300)  # seconds to connect, seconds without any data
MISSING_PARAMIKO = (
    "SFTP needs the Python library 'paramiko', which is not installed on this server. "
    "Install it in the Python environment of Odoo (pip install paramiko) and restart Odoo.")


class StorageError(Exception):
    """A problem to show to the administrator as it is."""


def check_name(name):
    if not NAME_RE.match(name or "") or ".." in name:
        raise StorageError("Refused: %r is not a backup file name of this app." % (name,))
    return name


def make_storage(conf):
    return {"local": LocalStorage, "sftp": SftpStorage, "s3": S3Storage}[conf["type"]](conf)


class Storage:
    remote = True

    def __init__(self, conf):
        self.conf = conf
        self.timeout = conf.get("timeout") or TIMEOUT[1]

    def close(self):
        pass

    def test(self):
        """Write, read back and delete a small file. Raises when any of the three fails."""
        name = "scidecs-connection-test-%s.txt" % secrets.token_hex(6)
        content = ("Scidecs backup connection test %s" % secrets.token_hex(16)).encode()
        self.put_stream(io.BytesIO(content), name, len(content))
        try:
            out = io.BytesIO()
            self.get_stream(name, out)
            if out.getvalue() != content:
                raise StorageError("The test file came back different from what was written.")
        finally:
            self.delete(name)

    def put(self, path, name):
        with open(path, "rb") as stream:
            self.put_stream(stream, name, os.path.getsize(path))

    def get(self, name, path):
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
            self.get_stream(name, out)


# ---------------------------------------------------------------------- folder
class LocalStorage(Storage):
    remote = False

    def __init__(self, conf):
        super().__init__(conf)
        self.folder = conf["folder"]

    def path(self, name):
        return os.path.join(self.folder, check_name(name))

    def prepare(self):
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
        except OSError as err:
            raise StorageError("The folder %s cannot be created: %s" % (self.folder, err.strerror)) from err
        if not os.access(self.folder, os.W_OK | os.X_OK):
            raise StorageError("The system user that runs Odoo cannot write to the folder %s." % self.folder)

    def put_stream(self, stream, name, size):
        self.prepare()
        # O_EXCL: never write over a file that already exists.
        with open(os.open(self.path(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            shutil.copyfileobj(stream, out, CHUNK)

    def get_stream(self, name, out):
        with open(self.path(name), "rb") as stream:
            shutil.copyfileobj(stream, out, CHUNK)

    def size(self, name):
        try:
            return os.path.getsize(self.path(name))
        except FileNotFoundError:
            return None

    def delete(self, name):
        path = self.path(name)
        if os.path.islink(path):
            raise StorageError("Refused: %s is a link, not a backup file." % name)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


# ---------------------------------------------------------------------- SFTP
def import_paramiko():
    try:
        import paramiko  # noqa: PLC0415  optional, only needed for SFTP
    except ImportError as err:
        raise StorageError(MISSING_PARAMIKO) from err
    return paramiko


def fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class SftpStorage(Storage):

    def __init__(self, conf):
        super().__init__(conf)
        self.folder = (conf.get("folder") or ".").rstrip("/") or "/"
        self._client = self._sftp = None
        self.seen_fingerprint = None

    def _private_key(self, paramiko):
        text, last = self.conf["private_key"], None
        for name in ("Ed25519Key", "ECDSAKey", "RSAKey"):
            cls = getattr(paramiko, name, None)
            if cls:
                try:
                    return cls.from_private_key(io.StringIO(text), password=self.conf.get("secret") or None)
                except Exception as err:  # not this key type, or wrong passphrase
                    last = err
        raise StorageError("The private key could not be read (%s). Paste an OpenSSH or PEM key; if it has "
                           "a passphrase, enter it as the password." % type(last).__name__)

    def connect(self):
        if self._sftp:
            return self._sftp
        paramiko = import_paramiko()
        storage, expected = self, self.conf.get("fingerprint")

        class CheckHostKey(paramiko.MissingHostKeyPolicy):
            """Accept only the server whose fingerprint the administrator saved."""

            def missing_host_key(self, client, hostname, key):
                storage.seen_fingerprint = fingerprint(key)
                if not expected:
                    raise StorageError("The identity of the SFTP server is not confirmed yet. Use Test Connection.")
                if not hmac.compare_digest(storage.seen_fingerprint, expected):
                    raise StorageError(
                        "The SFTP server shows another identity (%s) than the one saved. Nothing was sent. If the "
                        "server was replaced on purpose, clear the fingerprint and test the connection again."
                        % storage.seen_fingerprint)

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(CheckHostKey())
        auth = {"pkey": self._private_key(paramiko)} if self.conf.get("private_key") else {
            "password": self.conf.get("secret") or ""}
        try:
            client.connect(self.conf["host"], port=self.conf.get("port") or 22, username=self.conf.get("user"),
                           look_for_keys=False, allow_agent=False, timeout=30, banner_timeout=30, auth_timeout=30,
                           **auth)
            sftp = client.open_sftp()
            sftp.get_channel().settimeout(self.timeout)
        except StorageError:
            client.close()
            raise
        except paramiko.AuthenticationException as err:
            client.close()
            raise StorageError("The SFTP server refused the user name, password or key.") from err
        except Exception as err:
            client.close()
            raise StorageError("The SFTP server could not be reached: %s" % (err or type(err).__name__)) from err
        self._client, self._sftp = client, sftp
        return sftp

    def close(self):
        if self._client:
            self._client.close()
        self._client = self._sftp = None

    def path(self, name):
        return "%s/%s" % (self.folder.rstrip("/"), check_name(name))

    def _exists(self, path):
        try:
            return self.connect().stat(path)
        except FileNotFoundError:
            return None

    def put_stream(self, stream, name, size):
        sftp, path = self.connect(), self.path(name)
        if not self._exists(self.folder):
            raise StorageError("The folder %s does not exist on the SFTP server." % self.folder)
        if self._exists(path) or self._exists(path + ".part"):
            raise StorageError("The file %s already exists on the SFTP server." % name)
        try:
            with sftp.open(path + ".part", "wb") as out:
                out.set_pipelined(True)
                shutil.copyfileobj(stream, out, 32768)
            sftp.rename(path + ".part", path)
        except Exception as err:
            with contextlib.suppress(Exception):
                sftp.remove(path + ".part")
            raise StorageError("Writing to the SFTP server failed: %s" % (err or type(err).__name__)) from err

    def get_stream(self, name, out):
        with self.connect().open(self.path(name), "rb") as stream:
            size = stream.stat().st_size
            stream.prefetch(size)
            shutil.copyfileobj(stream, out, 32768)

    def size(self, name):
        found = self._exists(self.path(name))
        return found.st_size if found else None

    def delete(self, name):
        with contextlib.suppress(FileNotFoundError):
            self.connect().remove(self.path(name))


# ---------------------------------------------------------------------- S3
def sign_v4(method, host, path, query, headers, payload_hash, access_key, secret_key, region, now, service="s3"):
    """AWS Signature Version 4. Returns the headers to send, ``Authorization`` included.

    https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
    """
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    headers = dict(headers, **{"x-amz-date": stamp, "x-amz-content-sha256": payload_hash})
    lower = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    lower["host"] = host
    signed = ";".join(sorted(lower))
    canonical = "\n".join([
        method, quote(path, safe="/-_.~"), canonical_query(query),
        "".join("%s:%s\n" % (k, lower[k]) for k in sorted(lower)), signed, payload_hash])
    scope = "%s/%s/%s/aws4_request" % (stamp[:8], region, service)
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret_key).encode()
    for part in (stamp[:8], region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
        access_key, scope, signed, signature)
    return headers


def canonical_query(query):
    return "&".join("%s=%s" % (quote(k, safe="-_.~"), quote(str(v), safe="-_.~")) for k, v in sorted(query.items()))


class S3Storage(Storage):
    PART = 64 * CHUNK

    def __init__(self, conf):
        super().__init__(conf)
        self.region = conf.get("region") or "us-east-1"
        url = urlsplit(conf.get("endpoint") or "https://s3.%s.amazonaws.com" % self.region)
        self.scheme, self.host, self.base = url.scheme, url.netloc, url.path.rstrip("/")
        self.bucket = conf["bucket"]
        if conf.get("path_style"):
            self.base += "/" + self.bucket
        else:
            self.host = "%s.%s" % (self.bucket, self.host)
        self.prefix = (conf.get("folder") or "").strip("/")
        self._session = None

    def key(self, name):
        return "/".join(p for p in (self.prefix, check_name(name)) if p)

    def request(self, method, name, query=None, body=b"", stream=False, ok=(200,)):
        import requests  # noqa: PLC0415  shipped with Odoo
        self._session = self._session or requests.Session()
        self._session.trust_env = True
        path, query = "%s/%s" % (self.base, self.key(name)), query or {}
        headers = sign_v4(method, self.host, path, query, {}, hashlib.sha256(body).hexdigest(),
                          self.conf.get("user") or "", self.conf.get("secret") or "", self.region,
                          datetime.datetime.now(datetime.timezone.utc))
        url = "%s://%s%s" % (self.scheme, self.host, quote(path, safe="/-_.~"))
        if query:
            url += "?" + canonical_query(query)
        try:
            answer = self._session.request(method, url, data=body or None, headers=headers, stream=stream,
                                           timeout=self.conf.get("timeout") or TIMEOUT, allow_redirects=False)
        except requests.RequestException as err:
            raise StorageError("The S3 storage could not be reached (%s)." % type(err).__name__) from err
        if answer.status_code not in ok:
            raise StorageError("The S3 storage refused the request (%s): %s" % (
                answer.status_code, self._error(answer)))
        return answer

    @staticmethod
    def _error(answer):
        """Only the error code and message; the full answer can repeat the signed request."""
        try:
            root = ET.fromstring(answer.content[:20000])
            found = {el.tag.rpartition("}")[2]: el.text or "" for el in root.iter()}
            return ("%s %s" % (found.get("Code", ""), found.get("Message", ""))).strip()[:300] or "no details"
        except ET.ParseError:
            return "moved to another region or address" if answer.status_code in (301, 307) else "no details"

    def put_stream(self, stream, name, size):
        # S3 allows 10,000 parts, so very large files need larger parts.
        part_size = max(self.PART, size // 9000 + 1)
        if size <= part_size:
            self.request("PUT", name, body=stream.read())
            return
        root = ET.fromstring(self.request("POST", name, {"uploads": ""}).content)
        upload = next(el.text for el in root.iter() if el.tag.rpartition("}")[2] == "UploadId")
        try:
            etags = []
            while part := stream.read(part_size):
                answer = self.request("PUT", name, {"partNumber": len(etags) + 1, "uploadId": upload}, part)
                etags.append(answer.headers["ETag"])
            done = ET.Element("CompleteMultipartUpload")
            for number, etag in enumerate(etags, 1):
                item = ET.SubElement(done, "Part")
                ET.SubElement(item, "PartNumber").text = str(number)
                ET.SubElement(item, "ETag").text = etag
            answer = self.request("POST", name, {"uploadId": upload}, ET.tostring(done))
            if b"<Error" in answer.content:  # S3 can answer 200 and still fail here
                raise StorageError("The S3 storage could not put the parts together: %s" % self._error(answer))
        except Exception:
            with contextlib.suppress(Exception):
                self.request("DELETE", name, {"uploadId": upload}, ok=(200, 204, 404))
            raise

    def get_stream(self, name, out):
        with self.request("GET", name, stream=True) as answer:
            for chunk in answer.iter_content(CHUNK):
                out.write(chunk)

    def size(self, name):
        answer = self.request("HEAD", name, ok=(200, 404))
        return int(answer.headers.get("Content-Length") or 0) if answer.status_code == 200 else None

    def delete(self, name):
        self.request("DELETE", name, ok=(200, 204, 404))
