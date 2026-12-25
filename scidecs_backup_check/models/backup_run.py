# -*- coding: utf-8 -*-
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import timedelta

from markupsafe import Markup

from odoo import api, fields, models, release
from odoo.exceptions import AccessError, UserError
from odoo.tools import config
from odoo.tools.misc import exec_pg_environ

from ..scidecs_backup_engine import pgtools
from .compat import check_write, in_test
from .scidecs_usage import config_param

_logger = logging.getLogger(__name__)
ENGINE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scidecs_backup_engine", "run_job.py")
CHECKS = [("passed", "Passed"), ("failed", "Failed"), ("not_due", "Not due"), ("not_done", "Not done")]
_children = []  # processes started by this worker, kept so that they do not become zombies


class BackupRun(models.Model):
    _name = "backup.check.run"
    _description = "Backup"
    _order = "started desc, id desc"

    name = fields.Char(string="Backup", required=True, readonly=True)
    plan_id = fields.Many2one("backup.check.plan", readonly=True, ondelete="set null", index=True)
    storage_id = fields.Many2one("backup.check.storage", readonly=True, ondelete="restrict")
    trigger = fields.Selection([("manual", "By hand"), ("schedule", "Schedule")], default="manual", readonly=True)
    state = fields.Selection(
        [("running", "Running"), ("done", "Good"), ("failed", "Failed")], string="Status", default="running", readonly=True,
        index=True,
        help="Good: the file was stored and checked, and no check failed. Look at Restore Check to see whether it "
             "was also restored on trial.")
    stage = fields.Char(compute="_compute_stage")
    started = fields.Datetime(readonly=True, default=fields.Datetime.now)
    finished = fields.Datetime(readonly=True)
    duration = fields.Float(string="Duration (min:sec)", compute="_compute_duration")

    format = fields.Selection(
        [("zip", "Database and attachments (zip)"), ("dump", "Database only (dump)")], readonly=True)
    file_name = fields.Char(readonly=True)
    file_size = fields.Float(string="Size (bytes)", digits=(20, 0), readonly=True)
    size_text = fields.Char(string="Size", compute="_compute_size_text")
    sha256 = fields.Char(string="SHA-256 Checksum", readonly=True)
    location = fields.Char(readonly=True)
    on_storage = fields.Boolean(string="File Kept", readonly=True, help="Off once retention has deleted the file.")
    keep = fields.Boolean(string="Keep Forever", help="Retention never deletes this backup.")

    check_file = fields.Selection(CHECKS, string="File Check", readonly=True, default="not_done")
    check_file_note = fields.Char(readonly=True)
    check_restore = fields.Selection(CHECKS, string="Restore Check", readonly=True, default="not_done")
    check_restore_note = fields.Char(readonly=True)
    tables = fields.Integer(readonly=True)
    records = fields.Float(digits=(20, 0), readonly=True)
    files = fields.Integer(string="Attachment Files", readonly=True)
    details = fields.Text(readonly=True)
    details_html = fields.Html(string="Record Counts", compute="_compute_details_html", sanitize=False)
    error = fields.Text(readonly=True)
    warnings = fields.Text(readonly=True)
    leftover_db = fields.Char(string="Leftover Database", readonly=True)

    # Which database wrote the file. A copy of this database must never delete the files of the original.
    db_uuid = fields.Char(readonly=True)
    db_name = fields.Char(readonly=True)
    server = fields.Char(readonly=True)
    job_key = fields.Char(readonly=True, groups="base.group_system")

    def write(self, vals):
        """What was recorded about a file decides what retention may delete, so nobody edits it by hand."""
        if not self.env.su and set(vals) - {"keep"}:
            raise AccessError(self.env._("Only 'Keep Forever' can be changed on a backup."))
        return super().write(vals)

    # ------------------------------------------------------------------ display
    def _compute_stage(self):
        for run in self:
            status = run._read_job("status.json") if run.state == "running" and run._is_here() else None
            run.stage = (status or {}).get("stage") or (self.env._("Starting") if run.state == "running" else False)

    @api.depends("started", "finished")
    def _compute_duration(self):
        for run in self:
            run.duration = (run.finished - run.started).total_seconds() / 60 if run.finished and run.started else 0

    @api.depends("file_size")
    def _compute_size_text(self):
        for run in self:
            run.size_text = pgtools.human(run.file_size) if run.file_size else False

    @api.depends("details")
    def _compute_details_html(self):
        def number(value):
            return "-" if value is None else "{:,}".format(value)
        for run in self:
            try:
                details = json.loads(run.details or "{}")
            except ValueError:
                details = {}
            rows = [(label, a, b) for label, a, b in details.get("key_counts") or []]
            rows += [(table, a, b) for table, a, b in details.get("differences") or []]
            if not rows:
                run.details_html = False
                continue
            restored = any(b is not None for _label, _a, b in rows)
            body = Markup("").join(
                Markup("<tr class='%s'><td>%s</td><td class='text-end'>%s</td>%s</tr>") % (
                    "table-danger" if restored and a != b else "", label, number(a),
                    Markup("<td class='text-end'>%s</td>") % number(b) if restored else "")
                for label, a, b in rows)
            run.details_html = Markup(
                "<table class='table table-sm w-auto'><thead><tr><th>%s</th><th class='text-end'>%s</th>%s</tr></thead>"
                "<tbody>%s</tbody></table>") % (
                    self.env._("Records"), self.env._("In the backup"),
                    Markup("<th class='text-end'>%s</th>") % self.env._("After restore") if restored else "", body)

    # ------------------------------------------------------------------ job folder
    @api.model
    def _server_id(self):
        return socket.gethostname()

    def _is_here(self):
        return self.server == self._server_id()

    def _job_folder(self):
        self.ensure_one()
        key = self.sudo().job_key or ""
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise UserError(self.env._("This backup has no job folder."))
        return os.path.join(config["data_dir"], "scidecs_backup_jobs", key)

    def _read_job(self, name):
        try:
            with open(os.path.join(self._job_folder(), name), encoding="utf-8") as stream:
                return json.load(stream)
        except (OSError, ValueError, UserError):
            return None

    def _is_alive(self):
        """The backup process holds a lock for as long as it lives, whatever ends it."""
        try:
            with open(os.path.join(self._job_folder(), "lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
        except BlockingIOError:
            return True
        except OSError:
            return False

    # ------------------------------------------------------------------ start
    @api.model
    def _start(self, plan, trigger="manual"):
        """Record a new backup of ``plan``. The process itself starts with ``_launch``."""
        self, cr = self.sudo(), self.env.cr
        cr.execute("SELECT id FROM backup_check_plan ORDER BY id FOR UPDATE")  # one start at a time
        self._collect_all()
        busy = self.search([("state", "=", "running")], limit=1)
        if busy:
            raise UserError(self.env._("A backup is already running since %s. Please wait until it is finished.",
                                       fields.Datetime.to_string(busy.started)))
        now = fields.Datetime.now()
        local = plan._local_time(now)  # the clock of the plan, in the title and the file name
        safe_db = re.sub(r"[^A-Za-z0-9_-]", "-", cr.dbname).strip("-_")[:80] or "odoo"
        return self.create({
            "name": "%s, %s" % (plan.name, local.strftime("%Y-%m-%d %H:%M")), "plan_id": plan.id,
            "storage_id": plan.storage_id.id, "trigger": trigger, "format": plan.format, "started": now,
            "file_name": "%s_%s_%s.%s" % (safe_db, local.strftime("%Y-%m-%d_%H-%M-%S"), secrets.token_hex(3), plan.format),
            "location": plan.storage_id.location, "db_uuid": config_param(self.env, "database.uuid") or "",
            "db_name": cr.dbname, "server": self._server_id(), "job_key": secrets.token_hex(16)})

    def _job_params(self):
        plan, dbname = self.plan_id, self.env.cr.dbname
        due, skip, note = plan._restore_due()
        last = self.search([("plan_id", "=", plan.id), ("state", "=", "done"), ("format", "=", self.format)], limit=1)
        return {
            "db": dbname, "format": self.format, "file_name": self.file_name,
            "filestore": config.filestore(dbname), "pg_path": config["pg_path"] or "",
            "storage": self.storage_id._engine_conf(), "read_back": plan.read_back,
            "restore": due, "restore_skip": skip, "restore_skip_note": note,
            "allow_unknown_space": plan.allow_unknown_space, "last_size": last.file_size or 0,
            "retention": [{"id": run.id, "name": run.file_name, "size": int(run.file_size)}
                          for run in plan._expired_runs(self)],
            "manifest": {
                "odoo_dump": "1", "version": release.version, "version_info": release.version_info,
                "major_version": release.major_version}}

    def _launch(self, wait=0):
        """Start the backup process, then wait up to ``wait`` seconds and note its result if it is there."""
        self.ensure_one()
        params, folder = self._job_params(), self._job_folder()
        os.makedirs(folder, mode=0o700)
        if not in_test():
            self.env.cr.commit()  # the backup must exist for every worker before its process starts
        _children[:] = [child for child in _children if child.poll() is None]
        with open(os.path.join(folder, "lock"), "w") as lock, open(os.path.join(folder, "log.txt"), "w") as log:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            child = subprocess.Popen(
                [sys.executable, ENGINE, folder], stdin=subprocess.PIPE, stdout=log, stderr=log,
                env=exec_pg_environ(), pass_fds=[lock.fileno()], start_new_session=True, cwd=folder)
        _children.append(child)
        try:
            child.stdin.write(json.dumps(params).encode())
            child.stdin.close()
        except BrokenPipeError:
            pass  # it ended at once; _collect reports it
        until = time.monotonic() + wait
        while time.monotonic() < until and child.poll() is None:
            time.sleep(0.2)
        if child.poll() is not None:
            if not in_test():
                self.env.cr.commit()  # see what other workers wrote in the meantime
            self._collect()

    # ------------------------------------------------------------------ result
    @api.model
    def _collect_all(self):
        for run in self.sudo().search([("state", "=", "running")]):
            run._collect()

    def action_refresh(self):
        check_write(self)
        self._collect_all()

    def _collect(self):
        """Take over the result of a finished process, or note that it ended without one."""
        self.ensure_one()
        self.flush_recordset()
        self.env.cr.execute("SELECT state FROM backup_check_run WHERE id = %s FOR UPDATE SKIP LOCKED", (self.id,))
        row = self.env.cr.fetchone()
        if not row or row[0] != "running":
            return
        if not self._is_here():
            if self.started < fields.Datetime.now() - timedelta(hours=25):
                self._finish({"error": self.env._(
                    "Started on another server (%s), which never reported a result.", self.server)})
            return
        if self._is_alive():
            return
        result = self._read_job("result.json")
        status = self._read_job("status.json") or {}
        if result is None:
            result = {"error": self.env._(
                "The backup process ended without a result while at this step: %s. The server may have been restarted, or "
                "run out of memory or disk space.", status.get("stage") or self.env._("start"))}
            log = self._read_log()
            if log:
                _logger.warning("Backup %s ended without a result: %s", self.id, log)
        self._finish(result, leftover=status.get("temp_db"))
        folder = self._job_folder()
        if in_test():
            shutil.rmtree(folder, ignore_errors=True)
        else:
            self.env.cr.postcommit.add(lambda: shutil.rmtree(folder, ignore_errors=True))

    def _read_log(self):
        try:
            with open(os.path.join(self._job_folder(), "log.txt"), encoding="utf-8", errors="replace") as stream:
                return stream.read()[-2000:]
        except OSError:
            return ""

    def _finish(self, result, leftover=None):
        state = "done" if result.get("state") == "done" else "failed"
        warnings = list(result.get("warnings") or [])
        warnings += [message for _id, message in result.get("delete_errors") or []]
        leftover = leftover if leftover and pgtools.TEMP_RE.match(leftover) and self._database_exists(leftover) else False
        if leftover:
            warnings.append(self.env._(
                "The temporary database %(name)s was left behind. For safety this app never deletes a database of an "
                "earlier run. A database administrator can remove it with: ALTER DATABASE %(name)s IS_TEMPLATE false; "
                "DROP DATABASE %(name)s;", name=leftover))
        self.write({
            "state": state, "finished": fields.Datetime.now(), "error": result.get("error") or False,
            "warnings": "\n".join(warnings) or False, "leftover_db": leftover,
            "file_size": result.get("file_size") or 0, "sha256": result.get("sha256") or False,
            "on_storage": bool(result.get("file_name")),
            "check_file": result.get("check_file") or "not_done",
            "check_file_note": result.get("check_file_note") or False,
            "check_restore": result.get("check_restore") or "not_done",
            "check_restore_note": result.get("check_restore_note") or False,
            "tables": result.get("tables") or 0, "records": result.get("records") or 0,
            "files": result.get("files") or 0,
            "details": json.dumps({k: result.get(k) or [] for k in ("key_counts", "differences")})})
        self.browse(result.get("deleted") or []).exists().write({"on_storage": False})
        if state == "done":
            _logger.info("Backup %s is good (file check %s, restore check %s)",
                         self.file_name, self.check_file, self.check_restore)
        else:
            _logger.warning("Backup %s failed", self.file_name)
        if self.plan_id:
            self.plan_id._after_run(self)

    @api.model
    def _database_exists(self, name):
        self.env.cr.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        return bool(self.env.cr.fetchone())

    def _problem_text(self):
        self.ensure_one()
        if self.error:
            return self.error
        if self.check_file == "failed":
            return self.check_file_note
        return self.check_restore_note if self.check_restore == "failed" else ""

    @api.ondelete(at_uninstall=False)
    def _unlink_except_kept(self):
        if self.filtered(lambda run: run.state == "running" or run.on_storage):
            raise UserError(self.env._(
                "This entry belongs to a backup file that still exists, or to a backup that is running. Entries "
                "can be deleted once their file is gone."))
