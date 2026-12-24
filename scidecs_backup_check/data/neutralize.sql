-- a test copy must not write to, or clean up, the backups of the real database
UPDATE backup_check_plan
   SET enabled = false, next_run = NULL;
UPDATE backup_check_storage
   SET secret = NULL, private_key = NULL;
