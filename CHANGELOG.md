# Changelog

## 1.0.0 (December 2026)

First release for Odoo 17, 18, 19 and 20.

- Backup plans: hourly, daily or weekly, as zip with attachments or as database dump
- Storage: folder on the server, SFTP, S3-compatible
- File check: checksum, archive and dump read from start to end, on the stored copy
- Restore check: real restore into a temporary database, record counts of every table compared, database removed
- Retention: most recent, weekly and monthly backups, and "Keep Forever"
- Alerts by to-do and email for failed and missing backups
- Daily usage report (counts only) and update alerts, which can be switched off
