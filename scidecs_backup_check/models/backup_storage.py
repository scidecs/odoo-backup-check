# -*- coding: utf-8 -*-
import ipaddress
import os
import re
from urllib.parse import urlsplit

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.modules.module import get_module_path
from odoo.tools import config

from ..scidecs_backup_engine.pgtools import PgError
from ..scidecs_backup_engine.storage import StorageError, make_storage
from .compat import check_write, sql_constraints


class BackupStorage(models.Model):
    _name = "backup.check.storage"
    _description = "Backup Storage"
    _order = "sequence, id"

    name = fields.Char(required=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    type = fields.Selection(
        [("local", "Folder on this server"), ("sftp", "SFTP server"), ("s3", "S3-compatible storage")],
        required=True, default="local")
    folder = fields.Char(
        help="Folder on this server: a full path that Odoo may write to.\n"
             "SFTP: an existing folder on the SFTP server.\nS3: a prefix inside the bucket (optional).")
    host = fields.Char(string="SFTP Host")
    port = fields.Integer(default=22)
    username = fields.Char(string="User / Access Key ID")
    fingerprint = fields.Char(
        string="Server Fingerprint", copy=False,
        help="Identity of the SFTP server, saved by the first successful connection test. "
             "Backups stop if the server ever shows another one.")
    endpoint = fields.Char(
        string="S3 Address", help="Leave empty for Amazon S3. Other providers: the https:// address they give you.")
    region = fields.Char(default="us-east-1")
    bucket = fields.Char()
    path_style = fields.Boolean(
        string="Bucket in the Path", help="Needed by some S3-compatible servers, for example MinIO.")

    # Stored values never go to the browser: screens only see the *_input fields, which are always empty.
    secret = fields.Char(groups="base.group_system", copy=False)
    private_key = fields.Text(string="Stored Private Key", groups="base.group_system", copy=False)
    secret_input = fields.Char(string="Password / Secret Key", compute="_compute_inputs", inverse="_inverse_secret")
    private_key_input = fields.Text(string="Private Key", compute="_compute_inputs", inverse="_inverse_private_key")
    has_secret = fields.Boolean(string="Password Saved", compute="_compute_has")
    has_private_key = fields.Boolean(string="Private Key Saved", compute="_compute_has")

    location = fields.Char(compute="_compute_location")
    warning = fields.Char(compute="_compute_warning")
    last_test = fields.Datetime(readonly=True, copy=False)
    last_test_result = fields.Char(readonly=True, copy=False)
    last_test_ok = fields.Boolean(string="Test Passed", readonly=True, copy=False)

    sql_constraints(
        locals(), ("port_range", "CHECK(port BETWEEN 1 AND 65535)", "The port must be between 1 and 65535."))

    # ------------------------------------------------------------------ secrets
    def _compute_inputs(self):
        self.secret_input = False
        self.private_key_input = False

    @api.depends("secret", "private_key")
    def _compute_has(self):
        for storage in self:
            storage.has_secret = bool(storage.sudo().secret)
            storage.has_private_key = bool(storage.sudo().private_key)

    def _inverse_secret(self):
        for storage in self.filtered("secret_input"):
            storage.secret = storage.secret_input.strip()

    def _inverse_private_key(self):
        for storage in self.filtered("private_key_input"):
            storage.private_key = storage.private_key_input.strip() + "\n"

    def action_clear_secrets(self):
        self.write({"secret": False, "private_key": False})

    # ------------------------------------------------------------------ checks
    @api.model
    def _default_folder(self):
        return os.path.join(config["data_dir"], "scidecs_backups", self.env.cr.dbname)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("type", "local") == "local" and not vals.get("folder"):
                vals["folder"] = self._default_folder()
        return super().create(vals_list)

    @api.onchange("type")
    def _onchange_type(self):
        default = self._default_folder()
        if self.type == "local" and not self.folder:
            self.folder = default
        elif self.type != "local" and self.folder == default:
            self.folder = False

    @api.depends("type", "folder", "host", "port", "username", "endpoint", "region", "bucket")
    def _compute_location(self):
        """Also tells retention whether an earlier file is still in the place this storage points to."""
        for s in self:
            folder = (s.folder or "").rstrip("/")
            if s.type == "sftp":
                path = folder if folder.startswith("/") else "/./" + folder  # relative to the login folder
                s.location = "sftp://%s@%s:%s%s" % (s.username or "", s.host or "", s.port, path)
            elif s.type == "s3":
                s.location = "%s/%s/%s" % ((s.endpoint or "s3:%s" % (s.region or "")).rstrip("/"), s.bucket or "",
                                           folder.strip("/"))
            else:
                s.location = folder

    @api.depends("type", "endpoint")
    def _compute_warning(self):
        for s in self:
            s.warning = False
            if s.type == "local":
                s.warning = self.env._(
                    "This folder is on the Odoo server itself. If the server or its disk is lost, these backups are "
                    "lost with it. Use SFTP or S3 for at least one plan, or copy the folder elsewhere.")
            elif s.type == "s3" and (s.endpoint or "").startswith("http://"):
                s.warning = self.env._("This address is not encrypted (http). Use it only inside your own network.")

    @api.constrains("type", "folder", "host", "username", "endpoint", "bucket")
    def _check_settings(self):
        for s in self:
            if s.type == "local":
                s._check_local_folder()
            elif s.type == "sftp":
                if not (s.host and s.username and s.folder):
                    raise ValidationError(self.env._("SFTP needs a host, a user and a folder."))
                if not re.fullmatch(r"[A-Za-z0-9_.:-]+", s.host):
                    raise ValidationError(self.env._("Enter only the name or IP address of the SFTP server."))
            else:
                if not (s.bucket and s.username):
                    raise ValidationError(self.env._("S3 needs a bucket and an access key ID."))
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}", s.bucket):
                    raise ValidationError(self.env._("This is not a valid bucket name."))
                if s.endpoint:
                    url = urlsplit(s.endpoint)
                    if url.scheme not in ("https", "http") or not url.hostname or url.query or url.username:
                        raise ValidationError(self.env._("The S3 address must look like https://s3.example.com"))
                    if url.scheme == "http" and not _is_private(url.hostname):
                        raise ValidationError(self.env._(
                            "Use an https:// address. Backups contain your whole database and must not travel "
                            "unencrypted over the internet."))

    def _check_local_folder(self):
        folder = self.folder or ""
        if not os.path.isabs(folder):
            raise ValidationError(self.env._("Enter the full path of the folder, starting with /."))
        real = os.path.realpath(folder)
        if _inside(real, config.filestore(self.env.cr.dbname)):
            raise ValidationError(self.env._("Backups cannot be kept inside Odoo's filestore: each backup would "
                                             "contain the earlier ones."))
        addons = os.path.dirname(get_module_path("scidecs_backup_check"))
        web = os.path.dirname(get_module_path("web"))
        if _inside(real, addons) or _inside(real, web):
            raise ValidationError(self.env._("Backups cannot be kept inside an addons folder: files there can be "
                                             "downloaded from the website."))

    # ------------------------------------------------------------------ use
    def _engine_conf(self):
        self.ensure_one()
        s = self.sudo()
        return {
            "type": s.type, "folder": s.folder or "", "host": s.host or "", "port": s.port,
            "user": (s.username or "").strip(), "secret": s.secret or "", "private_key": s.private_key or "",
            "fingerprint": s.fingerprint or "", "endpoint": (s.endpoint or "").strip(), "region": s.region or "",
            "bucket": s.bucket or "", "path_style": s.path_style}

    def action_test(self):
        """Write, read back and delete a small file."""
        self.ensure_one()
        check_write(self)
        engine = make_storage(dict(self._engine_conf(), timeout=20))  # somebody is waiting for the answer
        saved_now = False
        try:
            if self.type == "sftp" and not self.fingerprint:
                saved_now = self._learn_fingerprint()
                engine = make_storage(dict(self._engine_conf(), timeout=20))
            engine.test()
            ok, message = True, self.env._("A test file was written, read back and deleted.")
            if saved_now:
                message += " " + self.env._(
                    "The identity of the server was saved. Compare the fingerprint with the one your provider gives.")
        except (StorageError, PgError) as err:
            ok, message = False, str(err)
        except OSError as err:
            ok, message = False, err.strerror or type(err).__name__
        finally:
            engine.close()
        self.write({"last_test": fields.Datetime.now(), "last_test_ok": ok, "last_test_result": message[:500]})
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {
                "type": "success" if ok else "danger", "sticky": not ok, "message": message,
                "title": self.env._("The storage works") if ok else self.env._("The storage does not work yet"),
                "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    def _learn_fingerprint(self):
        """First contact with an SFTP server: note its identity before any password is sent."""
        probe = make_storage(dict(self._engine_conf(), secret="", private_key="", fingerprint=""))
        try:
            probe.connect()
        except StorageError:
            if not probe.seen_fingerprint:
                raise
        finally:
            probe.close()
        self.fingerprint = probe.seen_fingerprint
        return True

    @api.ondelete(at_uninstall=False)
    def _unlink_except_used(self):
        if self.env["backup.check.run"].search_count([("storage_id", "in", self.ids), ("on_storage", "=", True)]):
            raise UserError(self.env._(
                "This storage still holds backups made by this app. Archive it instead, so they stay listed."))


def _inside(path, folder):
    folder = os.path.realpath(folder)
    return path == folder or path.startswith(folder + os.sep)


def _is_private(host):
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal"))
