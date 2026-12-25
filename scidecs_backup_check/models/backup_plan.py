# -*- coding: utf-8 -*-
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, available_timezones

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config
from odoo.tools.misc import exec_pg_environ

from ..scidecs_backup_engine import pgtools
from .backup_run import ENGINE
from .compat import check_write, in_test, sql_constraints
from .scidecs_usage import config_param

_logger = logging.getLogger(__name__)
WAIT = 20  # seconds the Back Up Now button waits, so that a small database shows its result at once


class BackupPlan(models.Model):
    _name = "backup.check.plan"
    _description = "Backup Plan"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "sequence, id"

    name = fields.Char(required=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    storage_id = fields.Many2one("backup.check.storage", required=True, ondelete="restrict")
    storage_warning = fields.Char(related="storage_id.warning")
    storage_type = fields.Selection(related="storage_id.type")
    format = fields.Selection(
        [("zip", "Database and attachments (zip)"), ("dump", "Database only (dump)")], required=True, default="zip")

    enabled = fields.Boolean(string="Run on Schedule", copy=False, tracking=True)
    frequency = fields.Selection(
        [("hours", "Every few hours"), ("daily", "Every day"), ("weekly", "Every week")], required=True, default="daily")
    every_hours = fields.Integer(string="Hours Between Backups", default=6)
    weekday = fields.Selection(
        [("0", "Monday"), ("1", "Tuesday"), ("2", "Wednesday"), ("3", "Thursday"), ("4", "Friday"),
         ("5", "Saturday"), ("6", "Sunday")], default="6")
    hour = fields.Float(string="At", default=2.0)
    tz = fields.Selection("_tz_list", string="Time Zone", required=True, default=lambda self: self._default_tz())
    next_run = fields.Datetime(string="Next Backup", compute="_compute_next_run", store=True, copy=False)

    read_back = fields.Boolean(
        string="Read the File Back", default=True,
        help="SFTP and S3: download the stored file again and check that copy. This proves that the file on the "
             "storage is intact, and costs the traffic of one download per backup.")
    restore_check = fields.Selection(
        [("always", "After every backup"), ("weekly", "Once a week"), ("never", "Never")],
        required=True, default="weekly",
        help="Restores the backup into a temporary database, compares the number of records in every table, "
             "and removes the temporary database.")
    allow_unknown_space = fields.Boolean(
        string="Restore Even if Free Space Is Unknown",
        help="Needed when PostgreSQL runs on another server or in a container. Tick it only if you know that the "
             "database server has room for a second copy of this database.")

    keep_last = fields.Integer(string="Most Recent", default=7)
    keep_weekly = fields.Integer(
        string="Weekly", default=4, help="For how many weeks to keep one backup per week: the newest of that week.")
    keep_monthly = fields.Integer(
        string="Monthly", default=6, help="For how many months to keep one backup per month: the newest of that month.")

    alert_days = fields.Integer(
        string="Alert After (Days)", default=2,
        help="Alert when there has been no good backup for this many days. 0 switches this alert off. "
             "For a weekly plan, enter 8.")
    alert_email = fields.Boolean(string="Also Send an Email", default=True)
    alert_user_ids = fields.Many2many(
        "res.users", string="People to Alert", domain=[("share", "=", False)],
        help="Leave empty to alert every administrator.")
    last_alert = fields.Datetime(readonly=True, copy=False)
    enabled_since = fields.Datetime(readonly=True, copy=False)

    run_ids = fields.One2many("backup.check.run", "plan_id", string="Backups")
    run_count = fields.Integer(compute="_compute_last")
    last_run_id = fields.Many2one("backup.check.run", compute="_compute_last")
    last_good = fields.Datetime(string="Last Good Backup", compute="_compute_last")
    last_restore = fields.Datetime(string="Last Good Restore", compute="_compute_last",
                                   help="Date of the newest backup that passed the restore check.")
    health = fields.Selection(
        [("new", "No backup yet"), ("running", "Running"), ("good", "Good"), ("late", "Too old"),
         ("failed", "Last backup failed")], compute="_compute_last")
    setup_report = fields.Html(readonly=True, copy=False, sanitize=False)

    sql_constraints(
        locals(),
        ("every_hours_min", "CHECK(every_hours BETWEEN 1 AND 168)", "Choose between 1 and 168 hours."),
        ("hour_range", "CHECK(hour >= 0 AND hour < 24)", "Choose a time between 00:00 and 23:59."),
        ("keep_positive", "CHECK(keep_last >= 0 AND keep_weekly >= 0 AND keep_monthly >= 0)",
         "The number of backups to keep cannot be negative."),
        ("alert_days_positive", "CHECK(alert_days >= 0)", "The number of days cannot be negative."))

    @api.model
    def _tz_list(self):
        areas = ("Africa/", "America/", "Antarctica/", "Arctic/", "Asia/", "Atlantic/", "Australia/", "Europe/",
                 "Indian/", "Pacific/")
        return [("UTC", "UTC")] + [(name, name) for name in sorted(available_timezones()) if name.startswith(areas)]

    @api.model
    def _default_tz(self):
        name = self.env.user.tz
        return name if name in dict(self._tz_list()) else "UTC"

    # ------------------------------------------------------------------ schedule
    @api.depends("enabled", "active", "frequency", "every_hours", "weekday", "hour", "tz")
    def _compute_next_run(self):
        for plan in self:
            plan.next_run = plan._next_after(fields.Datetime.now()) if plan.enabled and plan.active else False

    def _local_time(self, moment):
        return moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(self.tz or "UTC"))

    def _next_after(self, moment):
        """First scheduled time after ``moment`` (naive UTC)."""
        self.ensure_one()
        if self.frequency == "hours":
            return moment + timedelta(hours=self.every_hours or 1)
        zone, local = ZoneInfo(self.tz or "UTC"), self._local_time(moment)
        minutes = min(round((self.hour or 0) * 60), 1439)
        for days in range(9):
            day = local.date() + timedelta(days=days)
            if self.frequency == "weekly" and str(day.weekday()) != (self.weekday or "0"):
                continue
            found = datetime(day.year, day.month, day.day, minutes // 60, minutes % 60, tzinfo=zone)
            found = found.astimezone(timezone.utc).replace(tzinfo=None)
            if found > moment:
                return found
        raise ValueError("no scheduled time found")

    def write(self, vals):
        if vals.get("enabled"):
            self.filtered(lambda plan: not plan.enabled).enabled_since = fields.Datetime.now()
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("enabled"):
                vals["enabled_since"] = fields.Datetime.now()
        return super().create(vals_list)

    # ------------------------------------------------------------------ status
    @api.depends("run_ids.state", "run_ids.check_restore", "alert_days")
    def _compute_last(self):
        Run = self.env["backup.check.run"]
        now = fields.Datetime.now()
        for plan in self:
            mine = [("plan_id", "=", plan._origin.id)]
            plan.run_count = Run.search_count(mine)
            plan.last_run_id = last = Run.search(mine, limit=1)
            plan.last_good = good = Run.search(mine + [("state", "=", "done")], limit=1).started
            plan.last_restore = Run.search(mine + [("check_restore", "=", "passed")], limit=1).started
            if not last:
                plan.health = "new"
            elif last.state == "running":
                plan.health = "running"
            elif last.state == "failed":
                plan.health = "failed"
            else:
                late = plan.enabled and plan.alert_days and good < now - timedelta(days=plan.alert_days)
                plan.health = "late" if late else "good"

    # ------------------------------------------------------------------ run
    @api.model
    def _is_neutralized(self):
        return str(config_param(self.env, "database.is_neutralized") or "").lower() in ("true", "1", "t")

    def action_backup_now(self):
        self.ensure_one()
        check_write(self)
        if self._is_neutralized():
            raise UserError(self.env._("This is a neutralized test copy of a database. It makes no backups, so that it "
                                       "cannot touch the backups of the real one."))
        run = self.env["backup.check.run"]._start(self)
        run._launch(wait=WAIT)
        return self._open_run(run)

    def _open_run(self, run):
        return {"type": "ir.actions.act_window", "res_model": "backup.check.run", "res_id": run.id,
                "view_mode": "form", "views": [(False, "form")]}

    def action_view_runs(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("scidecs_backup_check.action_backup_run")
        action.update(domain=[("plan_id", "=", self.id)], context={})
        return action

    @api.model
    def _crons_without_end(self):
        """Odoo 17 switches a scheduled job off after one call unless told otherwise; later versions never do."""
        crons = self.env["ir.cron"].sudo()
        if "numbercall" in crons._fields:
            for name in ("cron_backup_tick", "cron_scidecs_usage"):
                crons |= self.env.ref("scidecs_backup_check." + name, raise_if_not_found=False) or crons
            crons.write({"numbercall": -1, "doall": False})

    @api.model
    def _cron_tick(self):
        """Every few minutes: take over results, start what is due, and look for missing backups."""
        self.env["backup.check.run"]._collect_all()
        if self._is_neutralized():
            return
        self._check_overdue()
        now = fields.Datetime.now()
        for plan in self.search([("enabled", "=", True), ("next_run", "<=", now)], order="next_run, id"):
            if self.env["backup.check.run"].search_count([("state", "=", "running")]):
                return  # one at a time; this plan keeps its turn
            # A missed time (server off) is made up for once, not once per missed day.
            plan.next_run = plan._next_after(now)
            run = self.env["backup.check.run"]._start(plan, "schedule")
            run._launch(wait=0 if in_test() else 30)

    def _restore_due(self):
        """(restore now?, status if not, explanation)."""
        self.ensure_one()
        if self.restore_check == "never":
            return False, "not_done", self.env._("Switched off on the backup plan.")
        if self.restore_check == "weekly":
            last = self.env["backup.check.run"].search(
                [("plan_id", "=", self.id), ("check_restore", "in", ("passed", "failed"))], limit=1)
            # A few hours of slack, so a weekly check does not slip by one backup each time.
            if last.check_restore == "passed" and last.started > fields.Datetime.now() - timedelta(days=6, hours=18):
                return False, "not_due", self.env._(
                    "Restored on trial once a week. Last passed on %s.", self._local_time(last.started).strftime("%Y-%m-%d"))
        return True, "", ""

    # ------------------------------------------------------------------ retention
    def _expired_runs(self, new_run):
        """Earlier backups to delete once ``new_run`` is good. Only files recorded by this very database."""
        self.ensure_one()
        Run = self.env["backup.check.run"]
        if not self.keep_last or not new_run.db_uuid:
            return Run
        files = Run.search([
            ("plan_id", "=", self.id), ("on_storage", "=", True), ("state", "!=", "running"),
            ("id", "!=", new_run.id), ("storage_id", "=", new_run.storage_id.id), ("location", "=", new_run.location),
            ("db_uuid", "=", new_run.db_uuid), ("db_name", "=", new_run.db_name)], order="started desc, id desc")
        good = files.filtered(lambda run: run.state == "done")
        keep = files.filtered("keep") | good[:self.keep_last - 1]
        # The newest backup that was really restored stays until a newer one passes the same test.
        keep |= good.filtered(lambda run: run.check_restore == "passed")[:1]
        for count, period in ((self.keep_weekly, lambda d: d.isocalendar()[:2]),
                              (self.keep_monthly, lambda d: (d.year, d.month))):
            newest = {}
            for run in new_run | good:  # newest first
                newest.setdefault(period(self._local_time(run.started)), run)
            for key in sorted(newest, reverse=True)[:count]:
                keep |= newest[key]
        return files - keep

    # ------------------------------------------------------------------ alerts
    def _after_run(self, run):
        self.ensure_one()
        if run.state == "done":
            self._clear_alerts()
            self.last_alert = False
            if run.leftover_db:
                self._alert(self.env._("Backup needs attention: %s", self.name), run.warnings)
        else:
            self._alert(self.env._("Backup failed: %s", self.name), run._problem_text())

    @api.model
    def _check_overdue(self):
        now = fields.Datetime.now()
        for plan in self.search([("enabled", "=", True), ("alert_days", ">", 0)]):
            limit = now - timedelta(days=plan.alert_days)
            since = max(filter(None, (plan.last_good, plan.enabled_since)), default=plan.create_date)
            if since > limit or (plan.last_alert and plan.last_alert > now - timedelta(hours=23)):
                continue
            text = self.env._("The last good backup is from %s (UTC).", fields.Datetime.to_string(plan.last_good)) \
                if plan.last_good else self.env._("There is no good backup yet.")
            plan._alert(self.env._("No good backup for %(days)s days: %(plan)s", days=plan.alert_days, plan=plan.name), text)

    def _alert_users(self):
        users = self.alert_user_ids.filtered("active") or self.env["res.users"].search([("share", "=", False)])
        # The backup screens are for administrators only; nobody else can act on the alert.
        return users.filtered(lambda user: user.has_group("base.group_system"))[:20]

    def _alerts(self):
        return self.env["mail.activity"].sudo().search([
            ("res_model", "=", self._name), ("res_id", "in", self.ids),
            ("activity_type_id", "=", self.env.ref("mail.mail_activity_data_todo").id), ("automated", "=", True)])

    def _clear_alerts(self):
        self._alerts().unlink()

    def _alert(self, title, text):
        """One open to-do per person and plan, always with the latest problem; plus an email if wanted."""
        self.ensure_one()
        self._clear_alerts()
        self.last_alert = fields.Datetime.now()
        note = Markup("<p>%s</p>") % (text or "")
        users = self._alert_users()
        for user in users:
            self.with_context(mail_activity_quick_update=True).activity_schedule(
                "mail.mail_activity_data_todo", date_deadline=fields.Date.context_today(self), summary=title,
                note=note, user_id=user.id, automated=True)
        if not self.alert_email:
            return
        for user in users.filtered("email"):
            self.env["mail.mail"].sudo().create({
                "subject": "[%s] %s" % (self.env.cr.dbname, title), "email_to": user.email_formatted,
                "auto_delete": True,
                "body_html": note + Markup("<p>%s</p>") % self.env._(
                    "Open Backups in Odoo to see the details. Database: %s", self.env.cr.dbname)})

    # ------------------------------------------------------------------ set-up check
    def action_check_setup(self):
        """Say before the first backup what will work on this server, and what will not."""
        self.ensure_one()
        check_write(self)
        found, lines = self._probe_server(), []
        lines.append((not found["tools_error"], found["tools_error"] or self.env._(
            "pg_dump %(version)s fits database server %(major)s (%(folder)s).",
            version=found["version"], major=found["major"], folder=found["folder"])))
        lines.append((True, self.env._("Database size: %s.", pgtools.human(found["size"]))))
        if self.storage_type == "local":
            path = self.storage_id.folder
            while not os.path.isdir(path):
                path = os.path.dirname(path)
            lines.append((True, self.env._("Free space for backups: %s.", pgtools.human(shutil.disk_usage(path).free))))
        elif not self.storage_id.last_test_ok:
            lines.append((False, self.env._("The storage was not tested yet. Open it and use Test Connection.")))
        obstacle = found["obstacle"]
        lines.append((not obstacle, self.env._("Restore check: %s", obstacle or self.env._("possible on this server."))))
        self.setup_report = Markup("<ul class='list-unstyled mb-0'>%s</ul>") % Markup("").join(
            Markup("<li><i class='fa %s me-2'></i>%s</li>") % (
                "fa-check text-success" if ok else "fa-exclamation-triangle text-warning", text)
            for ok, text in lines)

    def _probe_server(self):
        """Ask the backup process itself, so the answer holds for the environment it really runs in."""
        done = subprocess.run(
            [sys.executable, ENGINE, "--probe"], capture_output=True, text=True, timeout=90, check=False,
            env=exec_pg_environ(), input=json.dumps({
                "db": self.env.cr.dbname, "pg_path": config["pg_path"] or "",
                "allow_unknown_space": self.allow_unknown_space}))
        try:
            return json.loads(done.stdout)
        except ValueError:
            _logger.warning("Backup set-up check failed: %s", done.stderr[-2000:])
            raise UserError(self.env._("The set-up check could not run. The server log has the details.")) from None
