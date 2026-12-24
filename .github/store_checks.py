"""Store and code checks run by CI before a merge or an Odoo Apps Store scan.

Usage: python .github/store_checks.py <module_folder>
"""
import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

module = sys.argv[1]
errors = []


def fail(msg):
    errors.append(msg)


# Manifest
src = open(os.path.join(module, "__manifest__.py"), encoding="utf-8").read()
manifest = ast.literal_eval(src[src.index("{"):])
name = manifest.get("name", "")
if not name or len(name) > 25:
    fail(f"manifest name must be 1-25 characters for the store, got {len(name)}: {name!r}")
version = manifest.get("version", "")
series = version[:4]
if series not in ("17.0", "18.0", "19.0", "20.0") or not re.fullmatch(r"\d+\.0\.\d+\.\d+\.\d+", version):
    fail(f"version must look like <series>.x.y.z, got {version!r}")
branch = os.environ.get("GITHUB_BASE_REF") or os.environ.get("GITHUB_REF_NAME", "")
expected = {"17.0": "17.0", "18.0": "18.0", "19.0": "19.0", "20.0": "20.0", "main": "19.0"}.get(branch)
if expected and series != expected:
    fail(f"branch {branch} must carry Odoo {expected}, manifest says {version}")
if manifest.get("license") != "LGPL-3":
    fail("license must be LGPL-3")
if "price" in manifest or "currency" in manifest:
    fail("free app: remove price/currency from the manifest")
for f in manifest.get("data", []) + manifest.get("demo", []):
    if not os.path.exists(os.path.join(module, f)):
        fail(f"manifest data file missing: {f}")

# Python and XML must parse
for root, _dirs, files in os.walk("."):
    if "/.git" in root:
        continue
    for f in files:
        p = os.path.join(root, f)
        if f.endswith(".py"):
            try:
                compile(open(p, encoding="utf-8").read(), p, "exec")
            except SyntaxError as e:
                fail(f"python syntax error: {p}: {e}")
        elif f.endswith(".xml"):
            try:
                ET.parse(p)
            except ET.ParseError as e:
                fail(f"invalid XML: {p}: {e}")

# Store page
desc = os.path.join(module, "static", "description")
for f in ("index.html", "icon.png"):
    if not os.path.exists(os.path.join(desc, f)):
        fail(f"store page file missing: {desc}/{f}")


class Page(HTMLParser):
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            fail("store page must not contain <script>")
        if tag == "img":
            if not a.get("alt"):
                fail(f"image without alt text: {a.get('src')}")
            s = a.get("src", "")
            if s and not s.startswith(("http", "data:")) and not os.path.exists(os.path.join(desc, s)):
                fail(f"store page image missing: {s}")


index = os.path.join(desc, "index.html")
if os.path.exists(index):
    Page().feed(open(index, encoding="utf-8").read())

# Publication hygiene: no local paths, keys or dumps in tracked files
tracked = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.split()
bad = re.compile(r"/Users/[a-z]|/private/tmp/|/home/runner|BEGIN (RSA |OPENSSH )?PRIVATE KEY|ghp_[A-Za-z0-9]{20}|sk-[A-Za-z0-9]{20}")
for f in tracked:
    if f.startswith(".github/"):
        continue
    if f.endswith((".sql", ".dump", ".pgdump")):
        fail(f"database dump in repo: {f}")
    if f.endswith((".png", ".jpg", ".jpeg", ".gif", ".ico", ".xlsx", ".xls", ".pdf", ".woff2")):
        continue
    try:
        if bad.search(open(f, encoding="utf-8", errors="ignore").read()):
            fail(f"local path or secret in {f}")
    except IsADirectoryError:
        pass

if errors:
    print("Store checks FAILED:")
    for e in errors:
        print("  -", e)
    sys.exit(1)
print(f"Store checks passed: {name} {version}")
