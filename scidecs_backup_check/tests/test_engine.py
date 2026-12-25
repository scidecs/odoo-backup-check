# -*- coding: utf-8 -*-
"""The engine on its own: storages, file checks and the temporary database."""
import datetime
import hashlib
import io
import os
import re
import sys
import tempfile
import zipfile
from contextlib import closing
from unittest.mock import patch

import psycopg2

from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import exec_pg_environ

from ..scidecs_backup_engine import pgtools
from ..scidecs_backup_engine.job import DUMP_END, Job
from ..scidecs_backup_engine.storage import (
    MISSING_PARAMIKO, LocalStorage, S3Storage, SftpStorage, StorageError, check_name, sign_v4)
from .fake_s3 import ACCESS, SECRET, FakeS3

FAKES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes")
# What Odoo itself runs to find databases for its cron workers and database list (service/db.py, modules/db.py).
ODOO_DATABASE_LIST = """
    SELECT datname FROM pg_database WHERE datdba = (SELECT usesysid FROM pg_user WHERE usename = current_user)
       AND NOT datistemplate AND datallowconn"""


@tagged("post_install", "-at_install")
class TestStorage(TransactionCase):

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def test_names(self):
        self.assertEqual(check_name("db_2026-12-25_02-00-00_a1b2c3.zip"), "db_2026-12-25_02-00-00_a1b2c3.zip")
        for name in ("../x.zip", "a/b.zip", "/etc/passwd", "x..zip", ".hidden.zip", "x.sql", "", None, "a\\b.zip", "x.zip\n/"):
            with self.assertRaises(StorageError, msg=repr(name)):
                check_name(name)

    def test_local(self):
        storage = LocalStorage({"folder": os.path.join(self.folder, "new")})
        storage.test()
        self.assertEqual(os.listdir(storage.folder), [])
        storage.put_stream(io.BytesIO(b"abc"), "a.zip", 3)
        self.assertEqual(os.stat(storage.path("a.zip")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(storage.folder).st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            storage.put_stream(io.BytesIO(b"other"), "a.zip", 5)
        os.symlink("/etc/hosts", storage.path("link.zip"))
        with self.assertRaises(StorageError):
            storage.delete("link.zip")
        storage.delete("a.zip")
        storage.delete("a.zip")  # already gone: nothing to do
        self.assertIsNone(storage.size("a.zip"))

    def test_s3_signature_matches_amazon_examples(self):
        """Published examples: docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html"""
        when = datetime.datetime(2013, 5, 24)
        args = {"access_key": "AKIAIOSFODNN7EXAMPLE", "secret_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                "region": "us-east-1", "now": when}
        empty, host = hashlib.sha256(b"").hexdigest(), "examplebucket.s3.amazonaws.com"
        got = sign_v4("GET", host, "/test.txt", {}, {"Range": "bytes=0-9"}, empty, **args)
        self.assertTrue(got["Authorization"].endswith(
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))
        got = sign_v4("PUT", host, "/test$file.text", {}, {
            "Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
            hashlib.sha256(b"Welcome to Amazon S3.").hexdigest(), **args)
        self.assertTrue(got["Authorization"].endswith(
            "Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"))
        got = sign_v4("GET", host, "/", {"max-keys": "2", "prefix": "J"}, {}, empty, **args)
        self.assertTrue(got["Authorization"].endswith(
            "Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"))

    def _s3(self, **conf):
        server = FakeS3()
        self.addCleanup(server.stop)
        return server, S3Storage(dict({
            "endpoint": server.url, "bucket": "bucket", "path_style": True, "folder": "odoo/daily backups",
            "user": ACCESS, "secret": SECRET, "region": "us-east-1", "timeout": 20}, **conf))

    def test_s3(self):
        server, s3 = self._s3()
        s3.test()
        self.assertFalse(server.objects, "The test file is removed")
        s3.put_stream(io.BytesIO(b"small"), "a.zip", 5)
        self.assertEqual(server.objects, {"/bucket/odoo/daily backups/a.zip": b"small"})
        self.assertEqual(s3.size("a.zip"), 5)
        self.assertIsNone(s3.size("b.zip"))
        big = os.urandom(2500)
        with patch.object(S3Storage, "PART", 1000):
            s3.put_stream(io.BytesIO(big), "big.zip", len(big))
        self.assertEqual(server.objects["/bucket/odoo/daily backups/big.zip"], big)
        out = io.BytesIO()
        s3.get_stream("big.zip", out)
        self.assertEqual(out.getvalue(), big)
        s3.delete("big.zip")
        s3.delete("big.zip")
        self.assertIsNone(s3.size("big.zip"))

    def test_s3_errors(self):
        server, s3 = self._s3()
        server.fail_complete = True
        with patch.object(S3Storage, "PART", 1000), self.assertRaisesRegex(StorageError, "parts together.*Try again"):
            s3.put_stream(io.BytesIO(b"x" * 2500), "big.zip", 2500)
        self.assertFalse(server.objects)
        _server, wrong = self._s3(secret="another-secret")
        with self.assertRaises(StorageError) as caught:
            wrong.test()
        self.assertIn("SignatureDoesNotMatch", str(caught.exception))
        self.assertNotIn("do not show", str(caught.exception))
        self.assertNotIn("another-secret", str(caught.exception))

    def test_sftp_without_library(self):
        with patch.dict(sys.modules, {"paramiko": None}), self.assertRaisesRegex(StorageError, re.escape(MISSING_PARAMIKO)):
            SftpStorage({"host": "h", "folder": "/f"}).connect()

    def test_sftp(self):
        """Against a stand-in for paramiko that uses a local folder."""
        os.mkdir(os.path.join(self.folder, "f"))
        conf = {"host": "h", "user": "u", "folder": "/f", "secret": "right"}
        env = {"FAKE_SFTP_ROOT": self.folder, "FAKE_SFTP_PASSWORD": "right"}
        saved = sys.modules.pop("paramiko", None)
        self.addCleanup(lambda: sys.modules.update(paramiko=saved) if saved else sys.modules.pop("paramiko", None))
        with patch.dict(os.environ, env), patch.object(sys, "path", [FAKES] + sys.path):
            first = SftpStorage(conf)
            with self.assertRaisesRegex(StorageError, "not confirmed"):
                first.connect()
            conf["fingerprint"] = first.seen_fingerprint
            self.assertRegex(conf["fingerprint"], r"^SHA256:[A-Za-z0-9+/]{43}$")
            storage = SftpStorage(conf)
            storage.test()
            storage.put_stream(io.BytesIO(b"abc"), "a.zip", 3)
            self.assertEqual(os.listdir(os.path.join(self.folder, "f")), ["a.zip"])
            with self.assertRaisesRegex(StorageError, "already exists"):
                storage.put_stream(io.BytesIO(b"abc"), "a.zip", 3)
            self.assertEqual(storage.size("a.zip"), 3)
            storage.delete("a.zip")
            self.assertIsNone(storage.size("a.zip"))
            SftpStorage(dict(conf, secret="", private_key="FAKE KEY")).test()
            with self.assertRaisesRegex(StorageError, "could not be read"):
                SftpStorage(dict(conf, private_key="nonsense")).connect()
            with self.assertRaisesRegex(StorageError, "refused"):
                SftpStorage(dict(conf, secret="wrong")).connect()
            with self.assertRaisesRegex(StorageError, "does not exist"):
                SftpStorage(dict(conf, folder="/nowhere")).test()
            with patch.dict(os.environ, FAKE_SFTP_IDENTITY="server two"), \
                    self.assertRaisesRegex(StorageError, "another identity"):
                SftpStorage(conf).connect()


@tagged("post_install", "-at_install")
class TestChecks(TransactionCase):

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "x.zip")
        self.job = Job({"storage": {}}, folder.name)

    def _zip(self, dump=b"CREATE TABLE x;\n-- " + DUMP_END + b"\n", content=b"hello", manifest=True):
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("dump.sql", dump)
            if manifest:
                archive.writestr("manifest.json", "{}")
            archive.writestr("filestore/aa/" + hashlib.sha1(b"hello").hexdigest(), content)
        return self.path

    def test_zip(self):
        self.assertIsNone(self.job._check_zip(self._zip()))
        self.assertFalse(self.job.result["warnings"])
        self.assertIn("cut short", self.job._check_zip(self._zip(dump=b"CREATE TABLE x;")))
        self.assertIn("incomplete", self.job._check_zip(self._zip(manifest=False)))
        self.assertIsNone(self.job._check_zip(self._zip(content=b"changed")))
        self.assertIn("1 attachments no longer", self.job.result["warnings"][0])

    def test_damaged_zip(self):
        with open(self._zip(), "rb") as stream:
            data = stream.read()
        position = data.index(b"CREATE TABLE")
        for broken in (data[:len(data) // 2], data[:position] + b"X" + data[position + 1:], b""):
            with open(self.path, "wb") as out:
                out.write(broken)
            self.assertIn("cannot be read", self.job._check_zip(self.path))

    def test_restore_errors(self):
        text = "\n".join([
            "psql:<stdin>:5: ERROR:  42704: unrecognized configuration parameter \"transaction_timeout\"",
            "psql:<stdin>:9: NOTICE:  00000: extension \"pg_trgm\" already exists, skipping",
            "psql:<stdin>:12: ERROR:  42501: must be owner of extension pg_trgm",
            "LOCATION:  aclcheck_error, aclchk.c:2700",
            "psql:<stdin>:40: FEHLER:  23505: could not create unique index \"x\""])
        self.assertEqual(pgtools.restore_errors(text), ['could not create unique index "x"'])

    def test_compare(self):
        self.assertEqual(pgtools.compare_counts({"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 3, "d": 0}),
                         [("b", 2, 3), ("c", 3, None), ("d", None, 0)])

    def test_redact(self):
        self.job.p["storage"] = {"secret": "s3cr3t-value"}
        self.assertEqual(self.job.redact("login s3cr3t-value refused"), "login *** refused")


@tagged("post_install", "-at_install")
class TestTempDatabase(TransactionCase):
    """The one place in this app that drops a database."""

    def setUp(self):
        super().setUp()
        patcher = patch.dict(os.environ, exec_pg_environ())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _names(self, query="SELECT datname FROM pg_database"):
        with closing(pgtools.connect("postgres")) as conn:
            return {row[0] for row in pgtools.fetch(conn, query)}

    def test_life_cycle(self):
        told = []
        with pgtools.TempDatabase(on_name=told.append) as temp:
            self.assertRegex(temp.name, r"^scidecs_restorecheck_[0-9a-f]{20}$")
            self.assertIn(temp.name, self._names())
            self.assertNotIn(temp.name, self._names(ODOO_DATABASE_LIST), "Odoo must never see the copy")
            with closing(pgtools.connect(temp.name)) as conn:
                self.assertEqual(pgtools.fetch(conn, "SELECT 1"), [(1,)])
        self.assertNotIn(temp.name, self._names())
        self.assertEqual(told, [temp.name, ""])

    def test_dropped_after_an_error_and_with_open_connections(self):
        with self.assertRaises(ZeroDivisionError), pgtools.TempDatabase() as temp:
            conn = pgtools.connect(temp.name)
            self.addCleanup(conn.close)
            raise ZeroDivisionError
        self.assertNotIn(temp.name, self._names())

    def test_never_touches_a_database_it_did_not_create(self):
        with pgtools.TempDatabase() as other:
            # Not created by this object: drop() does nothing at all.
            stranger = pgtools.TempDatabase()
            stranger.name = other.name
            stranger.drop()
            self.assertIn(other.name, self._names())
            # The name exists: creating fails, and the existing database survives the clean-up.
            with self.assertRaises(psycopg2.Error), stranger:
                pass
            self.assertIn(other.name, self._names())
            # Right name, but another database than the one created.
            stranger._created, stranger._oid = True, other._oid + 1
            with self.assertRaisesRegex(pgtools.PgError, "Refused"):
                stranger.drop()
            self.assertIn(other.name, self._names())
            # The database of the user, even with a matching object id.
            stranger.name = self.env.cr.dbname
            stranger._oid = 1
            with self.assertRaisesRegex(pgtools.PgError, "Refused"):
                stranger.drop()
        self.assertIn(self.env.cr.dbname, self._names())

    def test_tools(self):
        with closing(pgtools.connect("postgres")) as conn:
            major = conn.server_version // 10000
        folder, version = pgtools.find_tools(major)
        self.assertGreaterEqual(version, major)
        self.assertTrue(os.path.exists(os.path.join(folder, "pg_dump")))
        with self.assertRaisesRegex(pgtools.PgError, "older than the database server"):
            pgtools.find_tools(99)
        with patch.object(pgtools, "TOOL_DIRS", ()), patch.dict(os.environ, PATH=""), \
                self.assertRaisesRegex(pgtools.PgError, "not found"):
            pgtools.find_tools(major)

    def test_obstacles(self):
        name = self.env.cr.dbname
        with patch.object(pgtools, "database_free_space", return_value=None):
            self.assertIn("cannot be read", pgtools.restore_obstacle(name, False))
            self.assertIsNone(pgtools.restore_obstacle(name, True))
        with patch.object(pgtools, "database_free_space", return_value=1000):
            self.assertIn("Not enough disk space", pgtools.restore_obstacle(name, True))
        with patch.dict(os.environ, PGHOST="db.example.com"):
            self.assertIsNone(pgtools.database_free_space(None), "Another server: unknown")
