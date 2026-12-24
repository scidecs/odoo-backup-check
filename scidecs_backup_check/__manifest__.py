# -*- coding: utf-8 -*-
{
    "name": "Backup with Restore Check",
    "summary": "Automatic backups that are checked, not just saved",
    "description": """
Backup with Restore Check
=========================
Automatic backups that are checked, not just saved. Free, for Odoo 18, 19 and 20, Community and Enterprise.
""",
    "version": "19.0.1.0.0",
    "category": "Extra Tools",
    "author": "Scidecs",
    "maintainer": "Scidecs",
    "website": "https://www.scidecs.com/contact?source=odoo-store-backup-check",
    "support": "hello@scidecs.com",
    "license": "LGPL-3",
    "depends": ["base", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "security/ir_rule_data.xml",
        "views/menus.xml",
        "data/scidecs_usage_data.xml",
    ],
    "images": ["static/description/cover.png"],
    "application": True,
    "installable": True,
    "auto_install": False,
}
