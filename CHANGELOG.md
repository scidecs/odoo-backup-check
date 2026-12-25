# Changelog

## 1.0.1 (December 2026)

Clearer screens. No change to your backups, plans or settings.

- After an install or upgrade from Apps, an administrator can leave an email or phone number for update alerts and set-up help. It is asked once and can be skipped
- *State* is now called *Status*, and the backup duration is shown in minutes and seconds
- Shorter labels on the plan: *Weekly* and *Monthly* under Backups to Keep, *Alert After (Days)* and *Last Good Restore*, each with an explanation
- Storage says *User* and *Password* for SFTP, and *Access Key ID* and *Secret Key* for S3
- New store page and banner with a picture of every area

## 1.0.0 (December 2026)

First release for Odoo 17, 18, 19 and 20.

- Backup plans: hourly, daily or weekly, as zip with attachments or as database dump
- Storage: folder on the server, SFTP, S3-compatible
- File check: checksum, archive and dump read from start to end, on the stored copy
- Restore check: real restore into a temporary database, record counts of every table compared, database removed
- Retention: most recent, weekly and monthly backups, and "Keep Forever"
- Alerts by to-do and email for failed and missing backups
- Daily usage report (counts only) and update alerts, which can be switched off
