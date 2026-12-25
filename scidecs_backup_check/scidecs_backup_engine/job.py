# -*- coding: utf-8 -*-
"""One backup from start to end: dump, store, read back, check, restore on trial, apply retention."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
import zipfile
from contextlib import closing

import psycopg2

from . import pgtools
from .pgtools import PgError, human
from .storage import CHUNK, StorageError, make_storage

SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
DUMP_END = b"PostgreSQL database dump complete"
MAX_HOURS = 24


class JobError(Exception):
    """A problem to show to the administrator as it is."""


class Stopped(BaseException):
    """The server asked this process to stop, or it ran for too long."""


class HashingWriter:
    """Write-only file that keeps the checksum of everything written to it."""

    def __init__(self, path):
        self._file = open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
        self._hash = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self._file.write(data)
        self._hash.update(data)
        self.size += len(data)
        return len(data)

    def flush(self):
        self._file.flush()

    def close(self):
        if not self._file.closed:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()

    def hexdigest(self):
        return self._hash.hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    with open(path + ".tmp", "w", encoding="utf-8") as out:
        json.dump(value, out)
    os.replace(path + ".tmp", path)


class Job:

    def __init__(self, params, folder):
        self.p, self.folder = params, folder
        self.status = {"stage": "", "temp_db": ""}
        self.result = {
            "state": "failed", "error": "", "warnings": [], "file_name": "", "file_size": 0, "sha256": "",
            "check_file": "not_done", "check_file_note": "", "check_restore": "not_done", "check_restore_note": "",
            "tables": 0, "records": 0, "files": 0, "key_counts": [], "differences": [],
            "deleted": [], "delete_errors": []}

    def stage(self, text):
        self.status["stage"] = text
        write_json(os.path.join(self.folder, "status.json"), self.status)

    def note_temp_db(self, name):
        self.status["temp_db"] = name
        write_json(os.path.join(self.folder, "status.json"), self.status)

    def redact(self, text):
        for secret in (self.p["storage"].get("secret"), self.p["storage"].get("private_key"),
                       os.environ.get("PGPASSWORD")):
            if secret and len(secret) > 3:
                text = text.replace(secret, "***")
        return text

    # ------------------------------------------------------------------ main flow
    def run(self):
        storage, r = None, self.result
        work = tempfile.mkdtemp(prefix="work-", dir=self.folder)
        try:
            storage = make_storage(self.p["storage"])
            self._backup(storage, work)
            r["state"] = "failed" if "failed" in (r["check_file"], r["check_restore"]) else "done"
            if r["state"] == "done":
                self._retention(storage)
        except (JobError, PgError, StorageError) as err:
            r["error"] = self.redact(str(err))
        except Stopped as err:
            r["error"] = str(err)
        except OSError as err:
            r["error"] = self.redact("%s%s" % (err.strerror or err, ": %s" % err.filename if err.filename else ""))
        except Exception as err:  # a defect or something unforeseen: say what, never hide it
            r["error"] = self.redact("%s: %s" % (type(err).__name__, err))[:1000]
            traceback.print_exc(limit=5)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            if storage:
                with contextlib.suppress(Exception):
                    storage.close()
            if r["error"]:
                r["state"] = "failed"
            write_json(os.path.join(self.folder, "result.json"), r)

    def _backup(self, storage, work):
        p, r = self.p, self.result
        with closing(pgtools.connect(p["db"])) as conn:
            major = conn.server_version // 10000
            self.tools, _version = pgtools.find_tools(major, p.get("pg_path"))
            target = work
            if not storage.remote:
                storage.prepare()
                target = storage.folder
            self._require_space(conn, target)
            part = os.path.join(target, p["file_name"] + ".part")
            try:
                self._dump(conn, part)
                if storage.remote:
                    self.stage("Sending the file to the storage")
                    storage.put(part, p["file_name"])
                else:
                    final = storage.path(p["file_name"])
                    if os.path.exists(final):
                        raise JobError("The file %s already exists." % final)
                    os.rename(part, final)
                    part = final
                r["file_name"] = p["file_name"]
                if storage.remote and p["read_back"]:
                    os.unlink(part)
                    self.stage("Reading the file back from the storage")
                    storage.get(p["file_name"], part)
                self._check_file(storage, part)
                if r["check_file"] == "passed":
                    self._check_restore(conn, part)
            finally:
                if part.endswith(".part"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(part)

    def _require_space(self, conn, target):
        """Stop before filling a disk: a full disk can take the database down."""
        needed = int((self.p.get("last_size") or 0) * 1.3)
        if not needed:
            needed = pgtools.fetch(conn, "SELECT pg_database_size(current_database())")[0][0] // 2
            if self.p["format"] == "zip":
                needed += sum(os.path.getsize(path) for path, _name in self._filestore())
        needed += 100 * 1024 ** 2
        free = shutil.disk_usage(target).free
        if free < needed:
            raise JobError("Not enough disk space in %s: %s free, about %s needed. Nothing was written." % (
                target, human(free), human(needed)))

    def _filestore(self):
        root = self.p["filestore"]
        for folder, dirs, files in os.walk(root):
            dirs.sort()
            if folder == root and "checklist" in dirs:
                dirs.remove("checklist")  # Odoo's own clean-up list, not content
            for name in sorted(files):
                path = os.path.join(folder, name)
                if os.path.isfile(path):
                    yield path, os.path.relpath(path, root).replace(os.sep, "/")

    # ------------------------------------------------------------------ dump
    def _dump(self, conn, path):
        p, r = self.p, self.result
        conn.autocommit = False
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        out = HashingWriter(path)
        try:
            with conn.cursor() as cr:
                # pg_dump and our counts read the same frozen moment, so they must agree exactly.
                cr.execute("SELECT pg_export_snapshot()")
                command = [os.path.join(self.tools, "pg_dump"), "--no-owner", "--no-password",
                           "--lock-wait-timeout=600000", "--snapshot=" + cr.fetchone()[0]]
                self.stage("Saving the database")
                if p["format"] == "zip":
                    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                        with archive.open("dump.sql", "w", force_zip64=True) as member:
                            self._pg_dump(command + [p["db"]], member)
                        manifest = self._manifest(cr)
                        archive.writestr("manifest.json", json.dumps(manifest, indent=4))
                        self.stage("Saving the attachments")
                        self._dump_filestore(cr, archive)
                else:
                    self._pg_dump(command + ["--format=c", p["db"]], out)
                    r["warnings"].append("This format holds the database only. Attachments are not in the file.")
                self.stage("Counting records")
                self.counts = pgtools.count_tables(cr)
        finally:
            out.close()
            conn.rollback()
            conn.set_session(isolation_level="DEFAULT", readonly=False)
            conn.autocommit = True
        r.update(sha256=out.hexdigest(), file_size=out.size, tables=len(self.counts),
                 records=sum(self.counts.values()))
        r["key_counts"] = [[label, self.counts[t], None] for t, label in pgtools.KEY_TABLES if t in self.counts]

    def _pg_dump(self, command, out):
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                shutil.copyfileobj(process.stdout, out, CHUNK)
                code = process.wait()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
            if code:
                errors.seek(0)
                raise JobError("pg_dump failed: %s" % errors.read(2000).decode(errors="replace").strip())

    def _manifest(self, cr):
        """The same manifest Odoo's own backup writes."""
        version = "%d.%d" % divmod(cr.connection.server_version / 100, 100)
        cr.execute("SELECT name, latest_version FROM ir_module_module WHERE state = 'installed'")
        return dict(self.p["manifest"], db_name=self.p["db"], pg_version=version, modules=dict(cr.fetchall()))

    def _dump_filestore(self, cr, archive):
        cr.execute("SELECT DISTINCT store_fname FROM ir_attachment WHERE store_fname IS NOT NULL")
        wanted = {row[0] for row in cr.fetchall()}
        for path, name in self._filestore():
            try:
                archive.write(path, "filestore/" + name)
            except FileNotFoundError:  # cleaned up by Odoo in the meantime; reported below if still needed
                continue
            wanted.discard(name)
            self.result["files"] += 1
        if wanted:
            self.result["warnings"].append(
                "%d attachments are listed in the database but their files are missing from Odoo's filestore. They were "
                "missing before this backup, so the backup cannot contain them. Examples: %s" % (
                    len(wanted), ", ".join(sorted(wanted)[:3])))

    # ------------------------------------------------------------------ check 1: the file
    def _check_file(self, storage, path):
        """Read every byte again: checksum, archive integrity, and the end mark of the dump."""
        p, r = self.p, self.result
        self.stage("Checking the file")
        where = "The file was read back from the storage" if p["read_back"] or not storage.remote else (
            "The copy on this server was checked before sending; on the storage only the size was compared")
        problem = None
        if file_sha256(path) != r["sha256"]:
            problem = "The checksum differs from what was written: the stored file is damaged."
        elif storage.remote and storage.size(p["file_name"]) != r["file_size"]:
            problem = "The size of the file on the storage differs from what was sent."
        else:
            problem = self._check_zip(path) if p["format"] == "zip" else self._check_custom(path)
        r["check_file"] = "failed" if problem else "passed"
        r["check_file_note"] = problem or "%s. Checksum, content and end of the dump are correct." % where

    def _check_zip(self, path):
        damaged = 0
        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                if "dump.sql" not in names or "manifest.json" not in names:
                    return "The archive is incomplete: dump.sql or manifest.json is missing."
                for name in names:
                    digest, tail = hashlib.sha1(), b""  # reading to the end also verifies the CRC
                    with archive.open(name) as member:
                        while chunk := member.read(CHUNK):
                            digest.update(chunk)
                            tail = (tail + chunk)[-4096:]
                    if name == "dump.sql" and DUMP_END not in tail:
                        return "The database dump inside the archive is cut short."
                    base = name.rpartition("/")[2]
                    if name.startswith("filestore/") and SHA1_RE.match(base) and digest.hexdigest() != base:
                        damaged += 1
        except (zipfile.BadZipFile, OSError, EOFError) as err:
            return "The archive cannot be read: %s" % err
        if damaged:
            self.result["warnings"].append(
                "%d attachments no longer have the content they were saved with in Odoo's filestore. "
                "They were damaged before this backup." % damaged)
        return None

    def _check_custom(self, path):
        done = subprocess.run([os.path.join(self.tools, "pg_restore"), "--file=" + os.devnull, path],
                              stdin=subprocess.DEVNULL, capture_output=True, check=False)
        if done.returncode:
            return "The dump cannot be read to its end: %s" % done.stderr[:500].decode(errors="replace").strip()
        return None

    # ------------------------------------------------------------------ check 2: a real restore
    def _check_restore(self, conn, path):
        p, r = self.p, self.result
        if not p["restore"]:
            r["check_restore"], r["check_restore_note"] = p["restore_skip"], p["restore_skip_note"]
            return
        obstacle = pgtools.restore_obstacle(p["db"], p["allow_unknown_space"])
        if not obstacle and pgtools.tool_version(os.path.join(self.tools, "psql")) is None:
            obstacle = "The program psql was not found next to pg_dump."
        if obstacle:
            r["check_restore_note"] = obstacle
            return
        self.stage("Restoring into a temporary database")
        try:
            with pgtools.TempDatabase(on_name=self.note_temp_db) as temp:
                with closing(pgtools.connect(temp.name)) as copy:
                    pgtools.prepare_unaccent(conn, copy)
                    errors = self._restore(path, temp.name)
                    pgtools.silence(copy)
                    self.stage("Comparing the restored copy")
                    with copy.cursor() as cr:
                        found = pgtools.count_tables(cr)
        except psycopg2.Error as err:
            r["check_restore"] = "failed"
            r["check_restore_note"] = "The restore stopped: %s" % str(err).strip()[:500]
            return
        differences = pgtools.compare_counts(self.counts, found)
        r["differences"] = differences[:50]
        r["key_counts"] = [[label, self.counts[t], found.get(t)] for t, label in pgtools.KEY_TABLES if t in self.counts]
        r["check_restore"] = "failed" if errors or differences else "passed"
        if errors:
            r["check_restore_note"] = "The restore reported %d errors. First: %s" % (len(errors), errors[0])
        elif differences:
            r["check_restore_note"] = "%d tables have a different number of records after the restore." % len(differences)
        else:
            r["check_restore_note"] = (
                "Restored into a temporary database, compared and removed. All %d tables have the same number of "
                "records." % len(self.counts))

    def _restore(self, path, dbname):
        """Feed the dump to psql. Returns the list of errors."""
        psql = [os.path.join(self.tools, "psql"), "--no-psqlrc", "--quiet", "--no-password",
                "--set=VERBOSITY=verbose", "--dbname=" + dbname, "--file=-"]
        with tempfile.TemporaryFile() as log, contextlib.ExitStack() as stack:
            if self.p["format"] == "zip":
                archive = stack.enter_context(zipfile.ZipFile(path))
                source = stack.enter_context(archive.open("dump.sql"))
                reader = None
            else:
                reader = subprocess.Popen(
                    [os.path.join(self.tools, "pg_restore"), "--no-owner", "--file=-", path],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                source = reader.stdout
            process = subprocess.Popen(psql, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
            try:
                with contextlib.suppress(BrokenPipeError):
                    shutil.copyfileobj(source, process.stdin, CHUNK)
                with contextlib.suppress(BrokenPipeError):
                    process.stdin.close()
                code = process.wait()
                reader_code = reader.wait() if reader else 0
            finally:
                for proc in filter(None, (process, reader)):
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            log.seek(0)
            text = log.read(20 * CHUNK).decode(errors="replace")
        errors = pgtools.restore_errors(text)
        if (code or reader_code) and not errors:
            errors = [text.strip()[-300:] or "psql ended with code %s" % (code or reader_code)]
        return errors

    # ------------------------------------------------------------------ retention
    def _retention(self, storage):
        """Delete only files of earlier runs, by the name and size this app recorded."""
        candidates = [old for old in self.p["retention"] if old["name"] != self.p["file_name"]]
        if candidates:
            self.stage("Removing old backups")
        for old in candidates:
            try:
                size = storage.size(old["name"])
                if size is not None and size != old["size"]:
                    raise StorageError("The size changed since this app wrote it, so it was left alone.")
                if size is not None:
                    storage.delete(old["name"])
                self.result["deleted"].append(old["id"])
            except (StorageError, OSError) as err:
                self.result["delete_errors"].append([old["id"], self.redact(str(err))[:300]])


def _stop(signum, frame):
    for other in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM):
        signal.signal(other, signal.SIG_IGN)  # the clean-up that follows must not be interrupted
    if signum == signal.SIGALRM:
        raise Stopped("The backup was stopped after %d hours." % MAX_HOURS)
    raise Stopped("The server stopped the backup before it was finished (restart or shutdown).")


def probe(params):
    """What this server allows, asked before the first backup."""
    with closing(pgtools.connect(params["db"])) as conn:
        found = {"major": conn.server_version // 10000, "version": None, "folder": "", "tools_error": "",
                 "size": pgtools.fetch(conn, "SELECT pg_database_size(current_database())")[0][0]}
    try:
        found["folder"], found["version"] = pgtools.find_tools(found["major"], params.get("pg_path"))
    except PgError as err:
        found["tools_error"] = str(err)
    found["obstacle"] = pgtools.restore_obstacle(params["db"], params["allow_unknown_space"])
    return found


def main(folder):
    params = json.load(sys.stdin)
    if folder == "--probe":
        json.dump(probe(params), sys.stdout)
        return 0
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM):
        signal.signal(signum, _stop)
    signal.alarm(MAX_HOURS * 3600)
    with contextlib.suppress(OSError):
        os.nice(10)  # people working in Odoo come first
    os.umask(0o077)
    Job(params, folder).run()
    return 0
