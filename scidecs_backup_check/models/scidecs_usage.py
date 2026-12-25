# -*- coding: utf-8 -*-
"""Usage reporting and update alerts.

Once a day, and right after install, upgrade or a change of the alert contact, the module tells
Scidecs which version runs where, and gets back the latest version and the bug notices that apply
to the installed one. They are shown in Backups > Updates & Alerts,
and each administrator gets one to-do per new version.

What is sent: an anonymous install ID (a hash of the database UUID), the Odoo address
(``web.base.url``), the names of the Odoo companies and the main company's country, Odoo and
module versions and edition, the number of companies and internal users, record counts for this app, and the
contact name, email and phone only when someone entered them for alerts.
Never sent: backups, storage addresses, keys, passwords or any business data.

After an install or upgrade from Apps, an administrator is asked once for an alert contact. Nothing
typed there is sent unless "Send me alerts" is pressed, and Skip is never asked again.

Backups > Updates & Alerts turns it off. A failed request never affects the app; it is tried again an hour later.
"""
import hashlib
import ipaddress
import json
import logging
import re
import urllib.request
from datetime import timedelta
from urllib.parse import urlsplit

from markupsafe import Markup

from odoo import api, fields, models, release
from odoo.exceptions import UserError
from odoo.tools import config

_logger = logging.getLogger(__name__)

APP = "odoo-backup-check"
MODULE = "scidecs_backup_check"
ENDPOINT = "https://odootally-telemetry.vikram-dfa.workers.dev/v1/ping"
P = MODULE + "."
ASKED = "scidecs.contact_asked"  # shared by all Scidecs apps, so a database is asked only once
HEARTBEAT = timedelta(hours=23)
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def config_param(env, key, default=False):
    """Read a system parameter (``get_param`` was replaced by typed getters in Odoo 20)."""
    params = env["ir.config_parameter"].sudo()
    getter = getattr(params, "get_str", None) or params.get_param
    return getter(key) or default


def set_config_param(env, key, value):
    """Write a system parameter (``set_param`` was replaced by typed setters in Odoo 20)."""
    params = env["ir.config_parameter"].sudo()
    setter = getattr(params, "set_str", None) or params.set_param
    return setter(key, value if value not in (None, "") else False)


def classify_url(url):
    """Kind of address Odoo runs on: localhost, private-network, odoo.sh, odoo.com or custom-domain."""
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    if not host:
        return "unknown"
    if host in ("localhost", "0.0.0.0") or host.endswith(".localhost"):
        return "localhost"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback:
            return "localhost"
        return "private-network" if (ip.is_private or ip.is_link_local) else "custom-domain"
    except ValueError:
        pass
    if host.endswith(".odoo.sh"):
        return "odoo.sh"
    if host.endswith(".odoo.com"):
        return "odoo.com"
    if "." not in host or host.endswith((".local", ".lan", ".internal", ".home", ".corp")):
        return "private-network"
    return "custom-domain"


def version_tuple(version):
    """'19.0.1.3.3' or '1.3.3' -> (1, 3, 3)."""
    parts = []
    for piece in str(version or "").split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    tail = parts[2:] if len(parts) >= 5 else parts
    return tuple((tail + [0, 0, 0])[:3])


def safe_https(url):
    url = str(url or "")
    return url if url.startswith("https://") and len(url) < 500 else ""


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


class ScidecsUsage(models.AbstractModel):
    _name = "backup.check.usage"
    _description = "Backup with Restore Check: usage reporting and update alerts"

    # ------------------------------------------------------------------ state
    @api.model
    def _param(self, key, default=False):
        return config_param(self.env, P + key, default)

    @api.model
    def _set(self, key, value):
        set_config_param(self.env, P + key, value)

    @api.model
    def _enabled(self):
        return self._param("usage_reporting", "on") != "off"

    @api.model
    def _module_version(self):
        module = self.env["ir.module.module"].sudo().search([("name", "=", MODULE)], limit=1)
        return module.latest_version or ""

    @api.model
    def _contact(self):
        return {
            "name": (self._param("contact_name") or "").strip(),
            "email": (self._param("contact_email") or "").strip().lower(),
            "phone": (self._param("contact_phone") or "").strip(),
        }

    @api.model
    def _company_names(self):
        return self.env["res.company"].sudo().search([], order="id").mapped("name")

    @api.model
    def _count(self, model, domain=None):
        if model not in self.env:
            return 0
        return self.env[model].sudo().with_context(active_test=False).search_count(domain or [])

    @api.model
    def _count_by(self, model, field, domain=None):
        """{value: count} for a stored selection field, without read_group (changed across versions)."""
        if model not in self.env:
            return {}
        Model = self.env[model].sudo().with_context(active_test=False)
        selection = Model._fields[field].selection
        if callable(selection):
            selection = selection(Model)
        counts = {}
        for value, _label in selection or []:
            n = Model.search_count((domain or []) + [(field, "=", value)])
            if n:
                counts[value] = n
        return counts

    @api.model
    def _stats(self):
        """Record counts for this app. Never names, amounts or other business data."""
        return {
            "plans": self._count("backup.check.plan"),
            "plans_enabled": self._count("backup.check.plan", [("enabled", "=", True)]),
            "storages": self._count_by("backup.check.storage", "type"),
            "runs": self._count_by("backup.check.run", "state"),
            "restore_checks": self._count_by("backup.check.run", "check_restore"),
        }

    # ------------------------------------------------------------------ payload
    @api.model
    def _payload(self, event):
        env = self.env
        uuid = config_param(env, "database.uuid") or env.cr.dbname
        main = env["res.company"].sudo().search([], order="id", limit=1)
        base_url = config_param(env, "web.base.url") or ""
        enterprise = bool(env["ir.module.module"].sudo().search_count(
            [("name", "=", "web_enterprise"), ("state", "=", "installed")]))
        try:
            stats = self._stats()
        except Exception as err:  # never let a count stop the report
            _logger.info("%s usage counts skipped (%s)", MODULE, err)
            stats = {}
        return {
            "schema": 1,
            "app": APP,
            "event": event,
            "install_id": hashlib.sha256(str(uuid).encode()).hexdigest(),
            "base_url": base_url[:300],
            "url_type": classify_url(base_url),
            "company_name": main.name,
            "company_names": self._company_names(),
            "country": main.country_id.code or None,
            "odoo_version": release.version,
            "odoo_edition": "enterprise" if enterprise else "community",
            "module_version": self._module_version(),
            "companies": env["res.company"].sudo().search_count([]),
            "users": env["res.users"].sudo().search_count([("share", "=", False), ("active", "=", True)]),
            "neutralized": bool(config_param(env, "database.is_neutralized")),
            "stats": stats,
            "contact": self._contact(),
        }

    # ------------------------------------------------------------------ sending
    @api.model
    def _post(self, payload):
        """POST the payload; return the decoded answer or None. Never raises."""
        url = self._param("usage_endpoint") or ENDPOINT
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "%s/%s" % (APP, payload.get("module_version", ""))})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                return json.loads(response.read(65536).decode() or "{}")
        except Exception as err:  # network down, proxy, DNS: try again next hour
            _logger.info("%s update check not reached (%s); retrying later.", MODULE, err)
            return None

    @api.model
    def _due_event(self):
        """Which event to send now, or None."""
        last_sent = self._param("usage_last_sent")
        if not last_sent:
            return "install"
        if self._param("usage_last_version") != self._module_version():
            return "upgrade"
        if self._param("usage_contact_hash") != _hash(self._contact()):
            return "register"
        if self._param("usage_identity_hash") != _hash(self._company_names()):
            return "rename"
        try:
            last = fields.Datetime.to_datetime(last_sent)
        except Exception:
            return "heartbeat"
        if not last or fields.Datetime.now() - last >= HEARTBEAT:
            return "heartbeat"
        return None

    @api.model
    def _report(self, force=None):
        """Send one report if one is due (or ``force`` names the event). Returns the answer."""
        if not self._enabled() or config.get("test_enable") and not self.env.context.get("scidecs_usage_test"):
            return None
        event = force or self._due_event()
        if not event:
            return None
        payload = self._payload(event)
        answer = self._post(payload)
        if not isinstance(answer, dict) or not answer.get("ok"):
            return None
        self._set("usage_last_sent", fields.Datetime.to_string(fields.Datetime.now()))
        self._set("usage_last_version", payload["module_version"])
        self._set("usage_contact_hash", _hash(payload["contact"]))
        self._set("usage_identity_hash", _hash(payload["company_names"]))
        self._store_answer(answer)
        return answer

    @api.model
    def _store_answer(self, answer):
        advisories = []
        for adv in (answer.get("advisories") or [])[:20]:
            if not isinstance(adv, dict) or not adv.get("id"):
                continue
            advisories.append({
                "id": str(adv["id"])[:40],
                "severity": "critical" if adv.get("severity") == "critical" else "important",
                "title": str(adv.get("title") or "")[:200],
                "detail": str(adv.get("detail") or "")[:1000],
                "fixed_in": str(adv.get("fixed_in") or "")[:20],
                "url": safe_https(adv.get("url")),
            })
        self._set("update_latest", str(answer.get("latest") or "")[:20])
        self._set("update_note", str(answer.get("latest_note") or "")[:300])
        self._set("update_url", safe_https(answer.get("download_url")))
        self._set("update_advisories", json.dumps(advisories))

    @api.model
    def _cron_report(self):
        self._report()
        try:
            with self.env.cr.savepoint():
                self._sync_update_todos()
        except Exception:  # a reminder must never stop the update check
            _logger.exception("%s update reminder could not be prepared", MODULE)

    @api.model
    def _trigger_soon(self):
        cron = self.env.ref("%s.cron_scidecs_usage" % MODULE, raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    # ------------------------------------------------------------------ contact prompt
    @api.model
    def _welcome_action(self):
        """Opened once by Odoo after an install or upgrade from Apps (see ``ir.actions.todo``)."""
        contact = self._contact()
        if (not self.env.user.has_group("base.group_system") or not self._enabled()
                or contact["email"] or contact["phone"] or config_param(self.env, ASKED)):
            return self.env["ir.module.module"].next()
        set_config_param(self.env, ASKED, MODULE)
        # A page, not a pop-up: Odoo reloads first, so the new menus are there however it is left.
        path = "/odoo/action-%s" if release.version_info[0] >= 18 else "/web#action=%s"
        return {"type": "ir.actions.act_url", "target": "self", "url": path % (MODULE + ".action_scidecs_welcome")}

    # ------------------------------------------------------------------ display
    @api.model
    def _update_status(self):
        """What is waiting for this database, or ``None`` when it is up to date or reporting is off."""
        if not self._enabled():
            return None
        installed = self._module_version()
        latest = self._param("update_latest") or ""
        try:
            advisories = json.loads(self._param("update_advisories") or "[]")
        except ValueError:
            advisories = []
        current = version_tuple(installed)
        open_ = [a for a in advisories if version_tuple(a.get("fixed_in")) > current]
        newer = latest and version_tuple(latest) > current
        if not open_ and not newer:
            return None
        url = (self._param("update_url") or "").replace("{serie}", release.serie)
        candidates = [a.get("fixed_in") for a in open_] + ([latest] if newer else [])
        return {
            "installed": installed,
            "latest": latest,
            "advisories": open_,
            "critical": any(a.get("severity") == "critical" for a in open_),
            "url": url,
            "target": ".".join(str(n) for n in max(version_tuple(v) for v in candidates)),
        }

    @api.model
    def _sync_update_todos(self):
        """Ask every administrator once per new version to upgrade; clear the to-dos once it is done."""
        status = self._update_status()
        try:
            ids = [int(i) for i in json.loads(self._param("update_todo_ids") or "[]")]
        except (TypeError, ValueError):
            ids = []
        if status and self._param("update_todo_version") == status["target"]:
            return
        if not status and not ids:
            return
        # Only to-dos this app created: their ids are kept in a system parameter.
        self.env["mail.activity"].sudo().browse(ids).exists().filtered(
            lambda a: a.res_model == "res.partner" and MODULE in (a.note or "")).unlink()
        created = []
        if status:
            admins = self.env["res.users"].sudo().search([("share", "=", False)]).filtered(
                lambda user: user.has_group("base.group_system"))
            partner = self.env["res.company"].sudo().search([], order="id", limit=1).partner_id
            for user in admins[:20]:
                created += partner.with_context(mail_activity_quick_update=True).activity_schedule(
                    "mail.mail_activity_data_todo",
                    # Due today: Odoo shows no number on the activity icon for later dates.
                    date_deadline=fields.Date.context_today(self),
                    summary=self.env._("Update Backup with Restore Check to %s", status["target"]),
                    note=self._todo_note(status),
                    user_id=user.id,
                ).ids
        self._set("update_todo_ids", json.dumps(created))
        self._set("update_todo_version", status["target"] if status else "")

    @api.model
    def _todo_note(self, status):
        parts = [Markup("<p>%s</p>") % self.env._(
            "This database runs version %(installed)s of Backup with Restore Check. Version %(target)s is available.",
            installed=status["installed"], target=status["target"])]
        fixes = [a.get("title") for a in status["advisories"]] or [self._param("update_note")]
        fixes = [fix for fix in fixes if fix]
        if fixes:
            parts.append(Markup("<p>%s</p><ul>%s</ul>") % (
                self.env._("It fixes:"), Markup("").join(Markup("<li>%s</li>") % fix for fix in fixes)))
        steps = []
        if status["url"]:
            steps.append(Markup("<a href='%s' target='_blank' rel='noopener'>%s</a>") % (
                status["url"], self.env._("Download the update")))
        steps += [
            self.env._("Replace the folder %s in your addons folder with the new one.", MODULE),
            self.env._("Restart Odoo."),
            self.env._("Open Apps, find Backup with Restore Check and choose Upgrade."),
        ]
        parts.append(Markup("<ol>%s</ol>") % Markup("").join(Markup("<li>%s</li>") % step for step in steps))
        return Markup("").join(parts)

    @api.model
    def _notice_html(self):
        """Banner for the Updates & Alerts screen; empty when up to date."""
        status = self._update_status()
        if not status:
            return False
        installed, latest, url = status["installed"], status["latest"], status["url"]
        open_, critical = status["advisories"], status["critical"]
        parts = []
        if open_:
            parts.append(Markup("<b>%s</b>") % (
                self.env._("Critical bug fixes are waiting for this database.") if critical
                else self.env._("Important fixes are waiting for this database.")))
            items = Markup("").join(
                Markup("<li><b>%s</b> (%s %s)%s</li>") % (
                    a.get("title"), self.env._("fixed in"), a.get("fixed_in"),
                    Markup(" <a href='%s' target='_blank' rel='noopener'>%s</a>") % (a["url"], self.env._("details"))
                    if a.get("url") else "")
                for a in open_)
            parts.append(Markup("<ul class='mb-1'>%s</ul>") % items)
        version_line = self.env._("Installed: %(installed)s. Latest: %(latest)s.", installed=installed, latest=latest or "-")
        parts.append(Markup("<div>%s %s</div>") % (version_line, self._param("update_note") or ""))
        if url:
            parts.append(Markup("<div><a href='%s' target='_blank' rel='noopener'>%s</a> %s</div>") % (
                url, self.env._("Download the update"), self.env._("then replace the app folder, restart Odoo and upgrade the module in Apps.")))
        css = "alert-danger" if critical else "alert-warning"
        return Markup("<div class='alert %s mb-0' role='alert'>%s</div>") % (css, Markup("").join(parts))


class ScidecsUsageSettings(models.TransientModel):
    _name = "backup.check.usage.settings"
    _description = "Backup with Restore Check: updates and alerts"

    usage_reporting = fields.Selection(
        [("on", "On"), ("off", "Off")], string="Usage Reporting & Update Alerts", default="on", required=True,
        help="On: once a day the app reports its version, the Odoo address, company names and record counts "
             "to Scidecs and is told about updates and critical fixes. Off: nothing is sent and no alerts are shown.")
    contact_name = fields.Char(string="Name")
    contact_email = fields.Char(string="Email")
    contact_phone = fields.Char(string="Phone / WhatsApp")
    notice = fields.Html(string="Update Status", compute="_compute_notice", sanitize=False)
    installed_version = fields.Char(string="Installed Version", compute="_compute_notice")

    def _compute_notice(self):
        usage = self.env["backup.check.usage"]
        for rec in self:
            rec.notice = usage._notice_html()
            rec.installed_version = usage._module_version()

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = self.env._("Updates & Alerts")

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        usage = self.env["backup.check.usage"]
        contact = usage._contact()
        values.update({
            "usage_reporting": "on" if usage._enabled() else "off",
            "contact_name": contact["name"],
            "contact_email": contact["email"],
            "contact_phone": contact["phone"],
        })
        return {k: v for k, v in values.items() if k in fields_list}

    def action_welcome_save(self):
        self.ensure_one()
        if not (self.contact_email or "").strip() and not (self.contact_phone or "").strip():
            raise UserError(self.env._("Enter an email or a phone number, or choose Skip."))
        self.action_save()
        return self.action_welcome_skip()

    def action_welcome_skip(self):
        """Go where Odoo goes after an install; this also loads the new menus."""
        return self.env["ir.module.module"].next()

    def action_save(self):
        self.ensure_one()
        email = (self.contact_email or "").strip()
        phone = (self.contact_phone or "").strip()
        if email and not EMAIL_RE.match(email):
            raise UserError(self.env._("Enter a valid email address for update alerts."))
        if phone and len(re.sub(r"\D", "", phone)) < 7:
            raise UserError(self.env._("Enter a valid phone number for update alerts, with country code."))
        usage = self.env["backup.check.usage"]
        usage._set("usage_reporting", self.usage_reporting)
        usage._set("contact_name", (self.contact_name or "").strip())
        usage._set("contact_email", email.lower())
        usage._set("contact_phone", phone)
        if self.usage_reporting == "on":
            usage._trigger_soon()
        return {"type": "ir.actions.act_window_close"}
