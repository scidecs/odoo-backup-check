# -*- coding: utf-8 -*-
{
    "name": "Backup with Restore Check",
    "summary": "Automatic backups that are checked, not just saved",
    "description": """
Backup with Restore Check
=========================
Automatic backups that are checked, not just saved. Free, for Odoo 17, 18, 19 and 20, Community and Enterprise.

* Scheduled backups of the database, with or without attachments
* Stored in a folder, on an SFTP server or on S3-compatible storage
* File check: the stored file is read again from start to end and compared with its checksum
* Restore check: the backup is restored into a temporary database, every table is counted and compared,
  and the temporary database is removed
* Retention by day, week and month, and alerts when a backup fails or is missing

For servers you run yourself (Linux or macOS). Not for Odoo Online.
""",
    "version": "18.0.1.0.1",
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
        "data/backup_data.xml",
        "views/backup_run_views.xml",
        "views/backup_storage_views.xml",
        "views/backup_plan_views.xml",
        "views/menus.xml",
        "data/scidecs_usage_data.xml",
    ],
    "images": ["static/description/cover.png"],
    "application": True,
    "installable": True,
    "auto_install": False,
}
