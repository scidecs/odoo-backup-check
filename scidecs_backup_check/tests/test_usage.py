# -*- coding: utf-8 -*-
import json
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..models.scidecs_usage import APP, ASKED, MODULE, classify_url, set_config_param, version_tuple


@tagged("post_install", "-at_install")
class TestScidecsUsage(TransactionCase):

    def setUp(self):
        super().setUp()
        self.usage = self.env["backup.check.usage"].with_context(scidecs_usage_test=True)

    def test_classify_url(self):
        self.assertEqual(classify_url("http://localhost:8069"), "localhost")
        self.assertEqual(classify_url("http://127.0.0.1:8069"), "localhost")
        self.assertEqual(classify_url("http://192.168.1.20:8069"), "private-network")
        self.assertEqual(classify_url("https://acme.odoo.com"), "odoo.com")
        self.assertEqual(classify_url("https://acme-main-123.dev.odoo.sh"), "odoo.sh")
        self.assertEqual(classify_url("https://erp.acme.in"), "custom-domain")
        self.assertEqual(version_tuple("19.0.1.2.3"), (1, 2, 3))

    def test_payload(self):
        payload = self.usage._payload("install")
        self.assertEqual(payload["app"], APP)
        self.assertEqual(len(payload["install_id"]), 64)
        self.assertIsInstance(payload["stats"], dict)
        self.assertIn(self.env.company.name, payload["company_names"])
        text = json.dumps(payload)
        for secret in ("api_key", "password", "token"):
            self.assertNotIn(secret, text)

    def test_report_and_notice(self):
        answer = {"ok": True, "latest": "9.9.9", "latest_note": "Newer", "download_url":
                  "https://apps.odoo.com/apps/modules/{serie}/" + MODULE,
                  "advisories": [{"id": "X-1", "severity": "critical", "title": "Bug", "fixed_in": "9.9.9"}]}
        with patch.object(type(self.usage), "_post", return_value=answer) as post:
            self.assertTrue(self.usage._report(force="install"))
        self.assertEqual(post.call_args[0][0]["event"], "install")
        self.assertIsNone(self.usage._due_event())
        notice = self.usage._notice_html()
        self.assertIn("Bug", notice)
        self.assertIn("alert-danger", notice)

    def _answer(self, latest, advisories=()):
        self.usage._store_answer({"ok": True, "latest": latest, "latest_note": "Fixes", "advisories": list(advisories),
                                  "download_url": "https://apps.odoo.com/apps/modules/{serie}/" + MODULE})
        self.usage._sync_update_todos()
        ids = json.loads(self.usage._param("update_todo_ids") or "[]")
        return self.env["mail.activity"].browse(ids).exists()

    def test_update_todo_once_per_version_and_cleared(self):
        admin = self.env.ref("base.user_admin")
        installed = ".".join(self.usage._module_version().split(".")[2:])
        self.assertFalse(self._answer(installed), "Up to date: nobody is disturbed")
        todos = self._answer("9.9.8")
        self.assertIn(admin, todos.user_id)
        self.assertTrue(all(user.has_group("base.group_system") for user in todos.user_id))
        self.assertEqual(len(todos), len(todos.user_id))
        mine = todos.filtered(lambda a: a.user_id == admin)
        self.assertIn("9.9.8", mine.summary)
        self.assertIn("apps.odoo.com", mine.note)
        self.assertEqual(mine.date_deadline, fields.Date.context_today(mine), "Counted on the activity icon")
        self.assertEqual(self._answer("9.9.8"), todos, "Same version: no second to-do")
        mine.unlink()
        self.assertNotIn(admin, self._answer("9.9.8").user_id, "Dismissed: not asked again for this version")
        newer = self._answer("9.9.9", [{"id": "X", "severity": "critical", "title": "<b>Bug</b>", "fixed_in": "9.9.9"}])
        self.assertIn(admin, newer.user_id)
        self.assertFalse((todos - mine).exists())
        self.assertNotIn("<b>Bug</b>", newer[0].note)
        self.assertFalse(self._answer(installed), "Upgraded: the to-dos are removed")
        self.assertFalse(newer.exists())

    def test_update_todo_respects_off_switch(self):
        self.usage._set("usage_reporting", "off")
        self.assertFalse(self._answer("9.9.9"))

    def test_off_switch(self):
        self.usage._set("usage_reporting", "off")
        with patch.object(type(self.usage), "_post") as post:
            self.assertIsNone(self.usage._report(force="heartbeat"))
        post.assert_not_called()
        self.assertFalse(self.usage._notice_html())

    def test_settings_screen(self):
        Settings = self.env["backup.check.usage.settings"]
        with self.assertRaises(UserError):
            Settings.create({"contact_email": "not-an-email"}).action_save()
        Settings.create({"contact_name": "R", "contact_email": "R@Example.in",
                         "contact_phone": "+91 98765 43210"}).action_save()
        self.assertEqual(self.usage._contact()["email"], "r@example.in")
        self.assertEqual(self.usage._due_event(), "install")
        self.assertTrue(self.env.ref(MODULE + ".cron_scidecs_usage"))
        self.assertTrue(self.env.ref(MODULE + ".menu_scidecs_usage_settings"))

    def test_contact_prompt_asked_once(self):
        todo = self.env.ref(MODULE + ".todo_scidecs_welcome")
        self.assertEqual(todo.sequence, 100, "Other apps' set-up screens go first")
        self.assertEqual(todo.action_id.type, "ir.actions.server")
        usage = self.usage.with_user(self.env.ref("base.user_admin"))
        set_config_param(self.env, ASKED, "")
        for key in ("contact_name", "contact_email", "contact_phone"):
            self.usage._set(key, "")
        action = self.env["ir.actions.server"].browse(todo.action_id.id).with_user(self.env.ref("base.user_admin")).run()
        self.assertIn(MODULE + ".action_scidecs_welcome", action["url"])
        self.assertEqual(self.env.ref(MODULE + ".action_scidecs_welcome").res_model, "backup.check.usage.settings")
        self.assertNotIn("welcome", usage._welcome_action().get("url", ""), "Asked only once")

    def test_contact_prompt_not_shown(self):
        usage = self.usage.with_user(self.env.ref("base.user_admin"))
        set_config_param(self.env, ASKED, "")
        self.usage._set("contact_phone", "+91 98765 43210")
        self.assertNotIn("welcome", usage._welcome_action().get("url", ""), "Contact known")
        self.usage._set("contact_phone", "")
        self.usage._set("usage_reporting", "off")
        self.assertNotIn("welcome", usage._welcome_action().get("url", ""), "Reporting off")

    def test_contact_prompt_buttons(self):
        Settings = self.env["backup.check.usage.settings"].with_user(self.env.ref("base.user_admin"))
        for key in ("contact_name", "contact_email", "contact_phone"):
            self.usage._set(key, "")
        with self.assertRaises(UserError):
            Settings.create({"contact_name": "Asha"}).action_welcome_save()
        Settings.create({"contact_email": "asha@example.in"}).action_welcome_skip()
        self.assertFalse(self.usage._contact()["email"], "Skip saves nothing")
        self.assertTrue(Settings.create({"contact_email": "asha@example.in"}).action_welcome_save()["type"])
        self.assertEqual(self.usage._contact()["email"], "asha@example.in")
