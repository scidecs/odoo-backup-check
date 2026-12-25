# Backup with Restore Check

Automatic backups that are checked, not just saved. Free, LGPL-3, for Odoo 17, 18, 19 and 20, Community and Enterprise.
Published by [Scidecs](https://www.scidecs.com).

## What it does

- **Backs up on a schedule**: every few hours, daily or weekly. Either one zip with the database and the attachments
  (the same layout as Odoo's own backup) or the database only, as a PostgreSQL custom dump.
- **Stores it** in a folder on the server, on an SFTP server or in S3-compatible storage.
- **Checks it**, at two levels that are named for what they are:

| Check | What really happens |
|---|---|
| File check | The stored file is read again from start to end. Its SHA-256 checksum must match what was written, the archive must be intact and the database dump must be complete. For SFTP and S3 the file is downloaded again for this. If you switch that off, the result says that only the size was compared. |
| Restore check | The backup is restored into a temporary database. The number of records in **every** table is compared with the moment of the backup. Then the temporary database is removed. If it cannot be done, the result says "Not done" and why. |

- **Keeps** the most recent backups, one per week and one per month, and deletes older ones.
- **Alerts** administrators with a to-do and an email when a backup fails, or when there has been no good one for a number of days
  (2 unless you change it; enter 8 for a weekly plan).

## Requirements

- An Odoo server you run yourself, on Linux or macOS. Not Odoo Online, which takes no custom modules. Not Windows servers.
- Odoo.sh: not tested. Expect the restore check to report "Not done" if the database user may not create databases.
- The PostgreSQL client tools (`pg_dump`, `psql`, `pg_restore`), at least as new as the database server. The app looks in
  Odoo's `pg_path`, the `PATH` and the usual install folders, and tells you if they are missing or too old.
- SFTP only: the Python library `paramiko`. S3 needs nothing extra.
- Restore check only: a PostgreSQL user that may create databases, and free disk space for a second copy of the database.

## Set-up

1. Install the app and open **Backups > Plans**. A plan called *Nightly backup* is ready; its schedule is off.
2. Open it and press **Check Set-up** to see what works on this server.
3. Press **Back Up Now** and look at the result.
4. Add an SFTP or S3 storage under **Backups > Storage**, press **Test Connection**, and choose it on the plan.
5. Tick **Run on Schedule**.

## Restoring a backup

- **Zip**: Odoo's database manager (`/web/database/manager`), *Restore Database*. Restore under a new name first, and
  choose "neutralize" (or "this database is a copy") if the original keeps running.
- **Dump**: `createdb new_name`, then `pg_restore --no-owner -d new_name file.dump`. Attachments are not in this file.

## How it is kept safe

- **The temporary database.** Its name is random (`scidecs_restorecheck_` and 20 characters) and creation fails if the name exists.
  It is created as a PostgreSQL *template* database, which Odoo leaves out of its database list, so no Odoo server opens it or runs its
  scheduled jobs. Odoo is never started on the copy, and its scheduled jobs, mail servers and webhooks are switched off after the restore.
- **Dropping.** The app only drops a database it created in the same run, identified by PostgreSQL's own object id. If
  the server is killed in the middle of a check, the temporary database stays. The app then shows its name and the command to remove it, and does not remove it.
- **Retention.** Only files this app recorded are deleted, only after a newer backup is good, and only if name, place and size
  still match. The newest backup that passed a restore check is always kept.
- **Copies of your database.** A neutralized copy makes no backups, but it still holds the saved storage password: use
  *Remove Saved Password* there before you hand the copy to someone. Any copy never deletes the files of the original.
- **Secrets.** Passwords and keys can be read by administrators only, are never sent back to the browser and are never
  written to a log. They are stored in the database and so are part of every backup: use an account that reaches only the backup folder.
- **SFTP identity.** The first connection test saves the server's fingerprint. If another server answers later, nothing is sent.
- **Long backups.** The backup runs as its own low-priority process, so Odoo's worker time limits do not cut it short. It stops after 24 hours.

## Known limits

- Backup files are not encrypted by the app. Protect the storage, or use the encryption your storage offers.
- The restore check compares record counts, not the content of each field, and it does not start Odoo on the copy.
- The restore check covers the database. Attachments are checked in the file check, against the checksum in their name.
- Alerts are sent by Odoo itself. If the whole server is down, no alert goes out.
- A backup holds the whole database, so it covers all companies. Only administrators see this app.
- One backup runs at a time. A zip can only be read by Odoo's database manager if it fits the upload limit of your web server.
- SFTP and S3 were tested against stand-ins on a local machine, not against a real SFTP server or a cloud provider. The S3 signature is
  checked against Amazon's published examples.

## For developers

`scripts/make_series.py <17|18|19|20> <folder>` writes the module for one Odoo version. The backup engine in
`scidecs_backup_engine/` is plain Python, never imports Odoo and gets its secrets on standard input.

S3 signing follows <https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html>.

## Usage reporting and update alerts

The app checks once a day for updates and critical fixes and shows them in *Backups > Updates & Alerts*. The daily report
contains an install ID, the Odoo address, company names and country, Odoo and app versions, user counts,
record counts for this app and an alert contact if you entered one. Never backups, storage addresses, keys, passwords or any business data.
Turn it off on the same screen. Each administrator gets one to-do per new version, removed after the upgrade.

After an install or upgrade from Apps, an administrator is asked once for an email or phone number for update alerts and set-up help.
*Skip* sends no contact details and you are not asked again. The daily usage report is separate: see it, or turn it off, in Updates & Alerts.
