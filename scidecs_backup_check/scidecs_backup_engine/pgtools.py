# -*- coding: utf-8 -*-
"""PostgreSQL side: find the tools, count records, and the temporary database of the restore check.

Connection details come from the PG* environment variables, set from Odoo's own configuration.
"""
import glob
import os
import re
import secrets
import shutil
import signal
import subprocess
from contextlib import closing

import psycopg2
from psycopg2 import sql

PREFIX = "scidecs_restorecheck_"
TEMP_RE = re.compile(r"^scidecs_restorecheck_[0-9a-f]{20}$")
TOOL_DIRS = (
    "/usr/lib/postgresql/*/bin", "/usr/pgsql-*/bin", "/opt/homebrew/opt/postgresql@*/bin",
    "/usr/local/opt/postgresql@*/bin", "/usr/local/pgsql/bin")
USER_SCHEMA = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
# Shown by name in the result; every other table is compared as well.
KEY_TABLES = [
    ("res_users", "Users"), ("res_partner", "Contacts"), ("res_company", "Companies"),
    ("ir_attachment", "Attachments"), ("mail_message", "Messages"), ("product_template", "Products"),
    ("crm_lead", "Leads"), ("sale_order", "Sales orders"), ("purchase_order", "Purchase orders"),
    ("account_move", "Invoices and journal entries"), ("account_move_line", "Journal items"),
    ("stock_move", "Stock moves"), ("stock_quant", "Stock on hand lines"), ("hr_employee", "Employees"),
    ("project_task", "Tasks")]


class PgError(Exception):
    """A problem to show to the administrator as it is."""


def connect(dbname):
    conn = psycopg2.connect(dbname=dbname, connect_timeout=30)
    conn.autocommit = True
    return conn


def fetch(conn, query, params=None):
    with conn.cursor() as cr:
        cr.execute(query, params)
        return cr.fetchall()


# ---------------------------------------------------------------------- tools
def tool_version(path):
    """Major version of a PostgreSQL client program, or None."""
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20, check=True).stdout
        return int(re.search(r"\) (\d+)", out).group(1))
    except (OSError, subprocess.SubprocessError, AttributeError):
        return None


def find_tools(server_major, pg_path=None):
    """Folder with a pg_dump at least as new as the server: Odoo's pg_path, PATH, then the usual folders."""
    folders = [pg_path] if pg_path else []
    on_path = shutil.which("pg_dump")
    if on_path:
        folders.append(os.path.dirname(on_path))
    usual = [f for pattern in TOOL_DIRS for f in glob.glob(pattern)]
    versions = {f: tool_version(os.path.join(f, "pg_dump")) for f in folders + usual}
    usual.sort(key=lambda f: versions[f] or 0)
    seen = [v for v in versions.values() if v]
    for folder in folders + usual:
        if versions[folder] and versions[folder] >= server_major:
            return folder, versions[folder]
    if seen:
        raise PgError("pg_dump %s on this server is older than the database server (%s), so it cannot back it up. "
                      "Install the PostgreSQL %s client tools." % (max(seen), server_major, server_major))
    raise PgError("pg_dump was not found on this server. Install the PostgreSQL %s client tools "
                  "(for example the package postgresql-client-%s)." % (server_major, server_major))


# ---------------------------------------------------------------------- counting
def count_tables(cr):
    """{table: number of records} for every table outside the system schemas."""
    cr.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'r' AND c.relpersistence <> 't' AND " + USER_SCHEMA + " AND NOT EXISTS ("
        "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e') "
        "ORDER BY 1, 2")
    counts = {}
    for schema, table in cr.fetchall():
        cr.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table)))
        counts[table if schema == "public" else "%s.%s" % (schema, table)] = cr.fetchone()[0]
    return counts


def compare_counts(expected, found):
    """[(table, expected or None, found or None)] for every difference."""
    return [(t, expected.get(t), found.get(t)) for t in sorted(set(expected) | set(found))
            if expected.get(t) != found.get(t)]


# ---------------------------------------------------------------------- may we restore here?
def restore_obstacle(dbname, allow_unknown_space):
    """Why a real restore cannot be done on this server, or None."""
    with closing(connect("postgres")) as conn:
        if not fetch(conn, "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")[0][0]:
            return ("The PostgreSQL user of Odoo may not create databases. "
                    "To allow the check, a database administrator can run: ALTER ROLE ... CREATEDB")
        size = fetch(conn, "SELECT pg_database_size(%s)", (dbname,))[0][0]
        free = database_free_space(conn)
    needed = int(size * 1.3) + 200 * 1024 ** 2
    if free is None:
        return None if allow_unknown_space else (
            "The free disk space of the database server cannot be read from here. If you know that it has at least "
            "%s free, tick 'Restore even if free space is unknown' on the backup plan." % human(needed))
    if free < needed:
        return "Not enough disk space on the database server: %s free, %s needed." % (human(free), human(needed))
    return None


def database_free_space(conn):
    """Free bytes on the disk of the database server, only when it is certainly this machine."""
    host = os.environ.get("PGHOST") or ""
    if host and not host.startswith("/") and host not in ("localhost", "127.0.0.1", "::1"):
        return None
    try:
        path = fetch(conn, "SHOW data_directory")[0][0]
    except psycopg2.Error:
        # An ordinary role may not read the setting. Debian and Red Hat packages use these folders.
        major = conn.server_version // 10000
        path = next((p for p in ("/var/lib/postgresql/%s/main" % major, "/var/lib/pgsql/%s/data" % major,
                                 "/var/lib/pgsql/data") if os.path.isdir(p)), "")
    # A database in a container is reached on localhost too, but its folder does not exist here.
    if not path or not os.path.isdir(path):
        return None
    return shutil.disk_usage(path).free


def human(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return "%d %s" % (size, unit) if unit == "B" else "%.1f %s" % (size, unit)
        size /= 1024
    return "%.1f TB" % size


# ---------------------------------------------------------------------- temporary database
class TempDatabase:
    """A database created, used and dropped within one run.

    * The name is random. CREATE DATABASE fails if it exists, so an existing database is never reused.
    * It is created as a *template* database. Odoo leaves templates out of its database list, so no Odoo
      server ever sees it, opens it, or runs its scheduled jobs.
    * ``drop`` works only on the database this very object created: the PostgreSQL object id noted right after
      creation must still belong to that name. There is no way to pass in another name.
    """

    def __init__(self, on_name=None):
        self.name = PREFIX + secrets.token_hex(10)
        self._created = False
        self._oid = None
        self._on_name = on_name or (lambda name: None)  # told the name while the database exists

    def _run(self, conn, query):
        with conn.cursor() as cr:
            cr.execute(sql.SQL(query).format(db=sql.Identifier(self.name)))

    def _find_oid(self, conn):
        rows = fetch(conn, "SELECT oid FROM pg_database WHERE datname = %s", (self.name,))
        return rows[0][0] if rows else None

    def create(self):
        self._on_name(self.name)
        with closing(connect("postgres")) as conn:
            # A stop request must not fall between creating the database and noting that we did.
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGALRM})
            try:
                self._run(conn, "CREATE DATABASE {db} WITH TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' "
                                "IS_TEMPLATE true")
                self._created = True
                self._oid = self._find_oid(conn)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
            self._run(conn, "REVOKE ALL ON DATABASE {db} FROM PUBLIC")
            self._run(conn, "COMMENT ON DATABASE {db} IS 'Temporary copy of a Scidecs restore check'")

    def drop(self):
        if not self._created:
            self._on_name("")
            return
        if self._oid is None or not TEMP_RE.match(self.name):
            raise PgError("Refused to drop %r: not known to be created by this run." % self.name)
        with closing(connect("postgres")) as conn:
            if self._find_oid(conn) != self._oid:
                raise PgError("Refused to drop %s: it is not the database this run created." % self.name)
            # Closed to connections before it stops being a template: Odoo never gets to see it.
            self._run(conn, "ALTER DATABASE {db} WITH ALLOW_CONNECTIONS false")
            fetch(conn, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datid = %s", (self._oid,))
            self._run(conn, "ALTER DATABASE {db} WITH IS_TEMPLATE false")
            self._run(conn, "DROP DATABASE {db}")
        self._created, self._oid = False, None
        self._on_name("")

    def __enter__(self):
        try:
            self.create()
        except BaseException:
            self.drop()
            raise
        return self

    def __exit__(self, *exc):
        self.drop()


def prepare_unaccent(source, target):
    """Odoo marks unaccent() as immutable outside of what pg_dump saves; indexes need it on the copy too."""
    if fetch(source, "SELECT 1 FROM pg_proc p JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e' "
                     "WHERE p.proname = 'unaccent' AND p.provolatile = 'i'"):
        with target.cursor() as cr:
            cr.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
            cr.execute("ALTER FUNCTION unaccent(text) IMMUTABLE")


def silence(conn):
    """Switch off everything that could act on the copy. Only updates, so record counts stay comparable.

    Nothing starts Odoo on the copy; this is a second lock on the same door.
    """
    statements = [
        ("ir_cron", "active", "UPDATE ir_cron SET active = false"),
        ("ir_mail_server", "active", "UPDATE ir_mail_server SET active = false"),
        ("ir_mail_server", "smtp_pass", "UPDATE ir_mail_server SET smtp_pass = NULL"),
        ("fetchmail_server", "active", "UPDATE fetchmail_server SET active = false"),
        ("ir_act_server", "webhook_url", "UPDATE ir_act_server SET webhook_url = 'disabled' WHERE state = 'webhook'"),
        ("backup_check_plan", "enabled", "UPDATE backup_check_plan SET enabled = false"),
        ("backup_check_storage", "secret", "UPDATE backup_check_storage SET secret = NULL, private_key = NULL"),
    ]
    for table, column, statement in statements:
        if fetch(conn, "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                       "AND table_name = %s AND column_name = %s", (table, column)):
            with conn.cursor() as cr:
                cr.execute(statement)


ERROR_RE = re.compile(r"^psql:.*?: \S+:\s+([0-9A-Z]{5}): (.*)$")


def restore_errors(text):
    """Real errors in what psql printed (with VERBOSITY=verbose, so the check works in any language)."""
    errors = []
    for line in text.splitlines():
        found = ERROR_RE.match(line)
        if not found:
            continue
        code, message = found.groups()
        if code[:2] in ("00", "01", "02"):  # notices and warnings
            continue
        if code == "42704" and ("configuration parameter" in message or "_timeout" in message):  # newer pg_dump, older server
            continue
        if code == "42501" and "extension" in message:  # comment on an extension owned by the superuser
            continue
        errors.append(message[:300])
    return errors
