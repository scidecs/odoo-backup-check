# -*- coding: utf-8 -*-
"""Whole backups in Odoo: a real pg_dump and a real restore of the test database."""
import glob
import json
import os
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import config, mute_logger
from odoo.tools.misc import exec_pg_environ

from ..models import backup_run
from ..models.scidecs_usage import set_config_param
from ..scidecs_backup_engine import pgtools
from .fake_s3 import ACCESS, SECRET, FakeS3
from .test_engine import FAKES

RUN_LOG = "odoo.addons.scidecs_backup_check.models.backup_run"


class BackupCase(TransactionCase):

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.Run, self.Plan = self.env["backup.check.run"], self.env["backup.check.plan"]
        self.Storage = self.env["backup.check.storage"]
        self.storage = self.Storage.create({"name": "Test folder", "folder": os.path.join(self.folder, "local")})
        self.plan = self.Plan.create({
            "name": "Test plan", "storage_id": self.storage.id, "tz": "Asia/Kolkata", "allow_unknown_space": True,
            "restore_check": "never", "alert_email": False})

    def _backup(self, plan=None):
        run = self.Run._start(plan or self.plan)
        run._launch(wait=300)
        self.assertNotEqual(run.state, "running")
        return run

    def _temp_databases(self):
        with patch.dict(os.environ, exec_pg_environ()), closing(pgtools.connect("postgres")) as conn:
            return {r[0] for r in pgtools.fetch(conn, "SELECT datname FROM pg_database WHERE datname LIKE %s",
                                                (pgtools.PREFIX + "%",))}

    def _old_run(self, started, **values):
        """A finished backup in the past, with its file in the folder."""
        name = "old_%s.zip" % started.strftime("%Y-%m-%d_%H-%M-%S")
        os.makedirs(self.storage.folder, exist_ok=True)
        with open(os.path.join(self.storage.folder, name), "wb") as out:
            out.write(b"12345")
        return self.Run.sudo().create(dict({
            "name": name, "plan_id": self.plan.id, "storage_id": self.storage.id, "state": "done", "format": "zip",
            "started": started, "file_name": name, "file_size": 5, "on_storage": True, "check_file": "passed",
            "location": self.storage.location, "db_name": self.env.cr.dbname,
            "db_uuid": self._uuid()}, **values))

    def _uuid(self):
        self.env.cr.execute("SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'")
        return self.env.cr.fetchone()[0]


@tagged("post_install", "-at_install")
class TestBackup(BackupCase):

    def test_zip_with_restore(self):
        self.plan.restore_check = "weekly"
        run = self._backup()
        self.assertEqual((run.state, run.error), ("done", False))
        self.assertEqual((run.check_file, run.check_restore), ("passed", "passed"), run.check_restore_note)
        self.assertGreater(run.tables, 80)
        self.assertGreater(run.records, 1000)
        self.assertIn("Users", run.details_html)
        self.assertNotIn("table-danger", run.details_html)
        self.assertFalse(run.leftover_db)
        path = os.path.join(self.storage.folder, run.file_name)
        self.assertEqual(os.listdir(self.storage.folder), [run.file_name], "No partial files are left")
        self.assertEqual(os.path.getsize(path), run.file_size)
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(names[0], "dump.sql")
        self.assertEqual(len([n for n in names if n.startswith("filestore/")]), run.files)
        self.assertEqual(manifest["db_name"], self.env.cr.dbname)
        self.assertIn("scidecs_backup_check", manifest["modules"])
        self.assertFalse(glob.glob(os.path.join(config["data_dir"], "scidecs_backup_jobs", run.job_key)))
        self.assertEqual(self.plan.health, "good")
        self.assertEqual(self.plan.last_restore, run.started)
        due, status, _note = self.plan._restore_due()
        self.assertEqual((due, status), (False, "not_due"))

    def test_dump_with_restore(self):
        self.plan.write({"format": "dump", "restore_check": "always"})
        run = self._backup()
        self.assertEqual((run.state, run.check_file, run.check_restore), ("done", "passed", "passed"),
                         run.error or run.check_restore_note)
        self.assertIn("Attachments are not in the file", run.warnings)
        with open(os.path.join(self.storage.folder, run.file_name), "rb") as stream:
            self.assertEqual(stream.read(5), b"PGDMP")

    def test_no_restore_says_so(self):
        run = self._backup()
        self.assertEqual((run.state, run.check_file, run.check_restore), ("done", "passed", "not_done"))
        self.assertIn("Switched off", run.check_restore_note)

    def test_s3_end_to_end(self):
        server = FakeS3()
        self.addCleanup(server.stop)
        self.plan.storage_id = s3 = self.Storage.create({
            "name": "S3", "type": "s3", "endpoint": server.url, "bucket": "bucket", "path_style": True, "folder": "odoo",
            "username": ACCESS, "secret_input": SECRET})
        s3.action_test()
        self.assertTrue(s3.last_test_ok, s3.last_test_result)
        first = self._backup()
        self.assertEqual((first.state, first.check_file), ("done", "passed"), first.error)
        self.assertIn("read back from the storage", first.check_file_note)
        self.assertEqual(list(server.objects), ["/bucket/odoo/" + first.file_name])
        # The storage returns damaged content: found, reported, and the good file is kept.
        self.plan.keep_last = 1
        server.damage = True
        with mute_logger(RUN_LOG):
            second = self._backup()
        self.assertEqual((second.state, second.check_file), ("failed", "failed"))
        self.assertIn("damaged", second._problem_text())
        self.assertTrue(first.on_storage)
        self.assertEqual(len(server.objects), 2)
        # Without reading back, the result says that only the size was compared.
        self.plan.read_back = False
        third = self._backup()
        self.assertEqual(third.state, "done")
        self.assertIn("only the size", third.check_file_note)

    def test_sftp_end_to_end(self):
        root = os.path.join(self.folder, "sftp")
        os.makedirs(os.path.join(root, "backups"))
        sftp = self.Storage.create({
            "name": "SFTP", "type": "sftp", "host": "nas.example.com", "username": "u", "folder": "/backups",
            "secret_input": "right-password"})
        self.plan.storage_id = sftp
        env = {"PYTHONPATH": FAKES, "FAKE_SFTP_ROOT": root, "FAKE_SFTP_PASSWORD": "right-password"}
        with patch.dict(os.environ, env), patch.object(sys, "path", [FAKES] + sys.path):
            with mute_logger(RUN_LOG):
                run = self._backup()
            self.assertEqual(run.state, "failed", "The server is not confirmed yet")
            sftp.action_test()
            self.assertTrue(sftp.last_test_ok, sftp.last_test_result)
            self.assertTrue(sftp.fingerprint)
            run = self._backup()
            self.assertEqual((run.state, run.check_file), ("done", "passed"), run.error)
            self.assertEqual(os.listdir(os.path.join(root, "backups")), [run.file_name])
            with patch.dict(os.environ, FAKE_SFTP_IDENTITY="other"), mute_logger(RUN_LOG):
                run = self._backup()
            self.assertIn("another identity", run.error)

    def test_failure_alerts_and_recovery(self):
        admin = self.env.ref("base.user_admin")
        blocker = os.path.join(self.folder, "a-file")
        with open(blocker, "w"):
            pass
        self.plan.alert_email = True
        admin.email = "admin@example.com"
        self.storage.folder = os.path.join(blocker, "sub")
        with mute_logger(RUN_LOG):
            run = self._backup()
            self._backup()
        self.assertEqual(run.state, "failed")
        self.assertIn("cannot be created", run.error)
        self.assertFalse(run.on_storage)
        self.assertEqual(self.plan.health, "failed")
        todo = self.plan._alerts().filtered(lambda a: a.user_id == admin)
        self.assertEqual(len(todo), 1, "One to-do, not one per failure")
        self.assertIn("cannot be created", todo.note)
        mail = self.env["mail.mail"].search([("subject", "like", "Backup failed: Test plan")], limit=1)
        self.assertIn("cannot be created", mail.body_html)
        self.storage.folder = os.path.join(self.folder, "local")
        self.assertEqual(self._backup().state, "done")
        self.assertFalse(self.plan._alerts())

    def test_process_that_dies(self):
        """Killed halfway: reported as failed, and a leftover database is named but never dropped."""
        run = self.Run._start(self.plan)
        folder = run._job_folder()
        os.makedirs(folder)
        with open(os.path.join(folder, "lock"), "w"), open(os.path.join(folder, "status.json"), "w") as out:
            json.dump({"stage": "Saving the database", "temp_db": pgtools.PREFIX + "0" * 20}, out)
        self.assertEqual(run.stage, "Saving the database")
        with self.assertRaises(UserError):
            run.unlink()
        with mute_logger(RUN_LOG), patch.object(type(self.Run), "_database_exists", return_value=True):
            run._collect()
        self.assertEqual(run.state, "failed")
        self.assertIn("Saving the database", run.error)
        self.assertEqual(run.leftover_db, pgtools.PREFIX + "0" * 20)
        self.assertIn("never deletes a database", run.warnings)

    def test_server_stops_during_the_restore(self):
        """A normal shutdown asks the process to end: it still removes its temporary database."""
        self.plan.restore_check = "always"
        run = self.Run._start(self.plan)
        run._launch()
        child, name, until = backup_run._children[-1], "", time.monotonic() + 120
        while not name and child.poll() is None and time.monotonic() < until:
            name = (run._read_job("status.json") or {}).get("temp_db")
            time.sleep(0.02)
        self.assertTrue(name, "The restore started")
        child.terminate()
        child.wait(60)
        with mute_logger(RUN_LOG):
            run._collect()
        self.assertEqual(run.state, "failed")
        self.assertIn("stopped the backup", run.error)
        self.assertNotIn(name, self._temp_databases())
        self.assertFalse(run.leftover_db)

    def test_one_at_a_time(self):
        run = self.Run._start(self.plan)
        with patch.object(type(self.Run), "_is_alive", return_value=True), self.assertRaises(UserError):
            self.Run._start(self.plan)
        self.assertEqual(run.state, "running")

    def test_nothing_left_behind(self):
        before = self._temp_databases()
        self.plan.restore_check = "always"
        self._backup()
        self.assertFalse(self._temp_databases() - before)

    def test_setup_check(self):
        self.plan.action_check_setup()
        self.assertIn("pg_dump", self.plan.setup_report)
        self.assertIn("possible on this server", self.plan.setup_report)


@tagged("post_install", "-at_install")
class TestRules(BackupCase):

    def test_retention_choice(self):
        now = datetime(2026, 12, 25, 12, 0)
        self.plan.write({"keep_last": 3, "keep_weekly": 2, "keep_monthly": 3})
        old = {n: self._old_run(now - timedelta(days=n)) for n in range(1, 70)}
        old[9].keep = True
        old[20].check_restore = "passed"
        failed = self._old_run(now - timedelta(days=2, hours=1), state="failed")
        foreign = self._old_run(now - timedelta(days=30, hours=1), db_uuid="another-database")
        moved = self._old_run(now - timedelta(days=31, hours=1), location="/elsewhere")
        new = self._old_run(now, state="running", on_storage=False)
        expired = self.plan._expired_runs(new)
        kept = {n for n, run in old.items() if run not in expired}
        # new + 2 most recent; 9 is pinned; 20 passed the restore check; Sunday 20 December closes the week before;
        # 30 November and 31 October are the newest of their months.
        self.assertEqual(kept, {1, 2, 5, 9, 20, 25, 55})
        self.assertIn(failed, expired)
        self.assertNotIn(foreign, expired, "Files of the original database are safe from its copies")
        self.assertNotIn(moved, expired)
        self.plan.keep_last = 0
        self.assertFalse(self.plan._expired_runs(new), "0 keeps everything")

    def test_retention_deletes_only_recorded_files(self):
        now = fields.Datetime.now()
        self.plan.write({"keep_last": 1, "keep_weekly": 0, "keep_monthly": 0})
        first, changed = self._old_run(now - timedelta(days=1)), self._old_run(now - timedelta(days=2))
        with open(os.path.join(self.storage.folder, changed.file_name), "ab") as out:
            out.write(b"someone else wrote here")
        stranger = os.path.join(self.storage.folder, "old_family_photos.zip")
        with open(stranger, "w"):
            pass
        run = self._backup()
        self.assertEqual(run.state, "done")
        self.assertEqual(set(os.listdir(self.storage.folder)),
                         {run.file_name, changed.file_name, "old_family_photos.zip"})
        self.assertFalse(first.on_storage)
        self.assertTrue(changed.on_storage)
        self.assertIn("left alone", run.warnings)

    def test_schedule(self):
        plan = self.plan  # 02:00 in India is 20:30 UTC the day before
        plan.hour = 2.0
        self.assertEqual(plan._next_after(datetime(2026, 12, 25, 12, 0)), datetime(2026, 12, 25, 20, 30))
        self.assertEqual(plan._next_after(datetime(2026, 12, 25, 20, 30)), datetime(2026, 12, 26, 20, 30))
        plan.write({"frequency": "weekly", "weekday": "0"})
        self.assertEqual(plan._next_after(datetime(2026, 12, 25, 12, 0)), datetime(2026, 12, 27, 20, 30))
        plan.write({"frequency": "hours", "every_hours": 6})
        self.assertEqual(plan._next_after(datetime(2026, 12, 25, 12, 0)), datetime(2026, 12, 25, 18, 0))
        self.assertFalse(plan.next_run)
        plan.enabled = True
        self.assertTrue(plan.next_run)

    def test_cron(self):
        self.Plan.search([]).enabled = False
        self.plan.enabled = True
        with patch.object(type(self.Run), "_launch") as launch:
            self.Plan._cron_tick()
            launch.assert_not_called()
            self.plan.next_run = fields.Datetime.now() - timedelta(days=3)
            self.Plan._cron_tick()
            self.assertEqual(launch.call_count, 1)
            self.assertGreater(self.plan.next_run, fields.Datetime.now())
        self.assertEqual(self.plan.run_ids.trigger, "schedule")

    def test_crons_keep_running(self):
        for name in ("cron_backup_tick", "cron_scidecs_usage"):
            cron = self.env.ref("scidecs_backup_check." + name)
            self.assertTrue(cron.active)
            if "numbercall" in cron._fields:  # Odoo 17
                self.assertEqual(cron.numbercall, -1)

    def test_test_copies_make_no_backups(self):
        self.plan.enabled = True
        self.plan.next_run = fields.Datetime.now() - timedelta(days=3)
        set_config_param(self.env, "database.is_neutralized", "True")
        with patch.object(type(self.Run), "_launch") as launch:
            self.Plan._cron_tick()
            launch.assert_not_called()
        with self.assertRaises(UserError):
            self.plan.action_backup_now()

    def test_overdue_alert(self):
        self.Plan.search([]).enabled = False
        self.plan.write({"enabled": True, "alert_days": 2})
        self.Plan._check_overdue()
        self.assertFalse(self.plan._alerts(), "Just switched on: not late yet")
        self.plan.enabled_since = fields.Datetime.now() - timedelta(days=5)
        self.Plan._check_overdue()
        first = self.plan._alerts()
        self.assertIn("There is no good backup yet", first[0].note)
        self.Plan._check_overdue()
        self.assertEqual(self.plan._alerts(), first, "Not again on the same day")
        self._old_run(fields.Datetime.now() - timedelta(days=3))
        self.plan.invalidate_recordset()
        self.assertEqual(self.plan.health, "late")

    def test_alert_text_is_escaped(self):
        self.plan._alert("Title", "<img src=x onerror=alert(1)>")
        self.assertNotIn("<img", self.plan._alerts()[0].note)

    def test_secrets(self):
        s = self.Storage.create({"name": "S", "type": "s3", "bucket": "bucket", "username": "u",
                                 "secret_input": "very-secret-value"})
        self.assertEqual(s.secret, "very-secret-value")
        s.invalidate_recordset()
        shown = s.read([name for name in s._fields if name not in ("secret", "private_key")])
        self.assertNotIn("very-secret-value", str(shown))
        self.assertTrue(s.has_secret)
        s.write({"name": "Renamed", "secret_input": False})
        self.assertEqual(s.secret, "very-secret-value", "An empty box does not erase the saved value")
        self.assertFalse(s.copy({"name": "Copy"}).secret)
        s.action_clear_secrets()
        self.assertFalse(s.has_secret)

    def test_bad_storage_settings(self):
        bad = [
            {"folder": "relative/path"}, {"folder": config.filestore(self.env.cr.dbname) + "/x"},
            {"folder": os.path.dirname(FAKES)}, {"type": "sftp", "host": "h"},
            {"type": "sftp", "host": "sftp://h/x", "username": "u", "folder": "/f"},
            {"type": "s3", "bucket": "b!", "username": "u"},
            {"type": "s3", "bucket": "bucket", "username": "u", "endpoint": "http://s3.example.com"},
            {"type": "s3", "bucket": "bucket", "username": "u", "endpoint": "ftp://x"}]
        for values in bad:
            with self.assertRaises(ValidationError, msg=str(values)), self.cr.savepoint():
                self.Storage.create(dict(values, name="Bad"))

    def test_access(self):
        user = new_test_user(self.env, "backup_reader", groups="base.group_user")
        run = self._old_run(fields.Datetime.now())
        for record in (self.plan, self.storage, run):
            with self.assertRaises(AccessError):
                record.with_user(user).read(["name"])
        with self.assertRaises(AccessError):
            self.plan.with_user(user).action_backup_now()
        admin = new_test_user(self.env, "backup_admin", groups="base.group_system")
        run.with_user(admin).keep = True
        with self.assertRaises(AccessError):
            run.with_user(admin).file_name = "something_else.zip"
        with self.assertRaises(AccessError):
            self.Run.with_user(admin).create({"name": "Forged"})
        with self.assertRaises(UserError):
            run.with_user(admin).unlink()
        with self.assertRaises(UserError):
            self.storage.with_user(admin).unlink()

    def test_admin_of_another_company(self):
        """A backup holds the whole database, so it belongs to no single company."""
        company = self.env["res.company"].create({"name": "Second company"})
        admin = new_test_user(self.env, "admin_two", groups="base.group_system", company_id=company.id,
                              company_ids=[(6, 0, company.ids)])
        with patch.object(type(self.Run), "_launch"):
            action = self.plan.with_user(admin).with_company(company).action_backup_now()
        self.assertEqual(self.Run.with_user(admin).browse(action["res_id"]).plan_id, self.plan)

    def test_fresh_install(self):
        plan = self.env.ref("scidecs_backup_check.plan_nightly")
        self.assertFalse(plan.enabled)
        self.assertEqual(plan.storage_id.folder, self.Storage._default_folder())
        self.assertEqual(plan.health, "new")
        self.Run.sudo().search([]).write({"on_storage": False, "state": "failed"})
        self.Run.search([]).unlink()
        self.Plan.search([]).unlink()
        self.Plan._cron_tick()
        self.assertEqual(self.env["backup.check.usage"]._stats()["plans"], 0)

    def test_stats_are_counts(self):
        self._old_run(fields.Datetime.now())
        text = json.dumps(self.env["backup.check.usage"]._stats())
        self.assertNotIn(self.folder, text)
        self.assertNotIn("Test", text)
