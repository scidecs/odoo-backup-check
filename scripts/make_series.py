#!/usr/bin/env python3
"""Copy the module into <dest> in the form one Odoo series needs: make_series.py <17|18|19|20> <dest>

Files under overlays/<series>/ replace the converted ones, for the few places where a rule is not enough.
"""
import pathlib, re, shutil, sys
series, dest = sys.argv[1].split(".")[0], pathlib.Path(sys.argv[2])
assert series in ("17", "18", "19", "20")
root = pathlib.Path(__file__).resolve().parent.parent
src = next(p.parent for p in root.glob("*/__manifest__.py"))
mod = dest / src.name
shutil.rmtree(mod, ignore_errors=True)
shutil.copytree(src, mod, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
man = mod / "__manifest__.py"
text = re.sub(r'"version": "\d+\.0\.', '"version": "%s.0.' % series, man.read_text())
if series == "20":  # Odoo 20 replaced ir.model.access and ir.rule with ir.access
    old = '"security/ir.model.access.csv",\n        "security/ir_rule_data.xml",'
    assert old in text, "security entries not found in the manifest"
    text = text.replace(old, '"security/ir.access.csv",')
    (mod / "security/ir.model.access.csv").unlink(); (mod / "security/ir_rule_data.xml").unlink()
else:
    (mod / "security/ir.access.csv").unlink()
man.write_text(text)
if series == "17":  # list views were called tree, and env._ and <chatter/> did not exist
    def modes(m):
        return m.group(1) + re.sub(r"\blist\b", "tree", m.group(2)) + m.group(3)
    for f in mod.rglob("*.xml"):
        if "static" in f.parts:
            continue
        t = o = f.read_text()
        t = re.sub(r"<(/?)list\b", r"<\1tree", t)
        t = re.sub(r'(<field name="view_mode">)([^<]*)(</field>)', modes, t)
        t = re.sub(r'(\b(?:mode|view_mode)=")([^"]*)(")', modes, t)
        t = re.sub(r'(\bexpr=")([^"]*)(")', lambda m: m.group(1) + re.sub(r"(/)list\b", r"\1tree", m.group(2)) + m.group(3), t)
        t = re.sub(r"<chatter\b[^>]*/>", '<div class="oe_chatter"><field name="message_follower_ids"/><field name="activity_ids"/><field name="message_ids"/></div>', t)
        # In 17 a card opens its record only from an element with this class.
        t = re.sub(r'<t t-name="card">(.*?)</t>(\s*</templates>)',
                   r'<t t-name="kanban-box"><div class="oe_kanban_global_click">\1</div></t>\2', t, flags=re.S)
        # Until 17 a scheduled job stops after "numbercall" runs, one by default.
        if "numbercall" not in t:
            t = re.sub(r'(<field name="interval_type">\w+</field>)', r'\1<field name="numbercall">-1</field>', t)
        if t != o:
            f.write_text(t)
    for f in mod.rglob("*.py"):
        t = o = f.read_text()
        t = re.sub(r"""(["']view_mode["']\s*[:=]\s*["'])([^"']*)(["'])""", modes, t)
        t = re.sub(r"""((?:False|None|\.id|\bid|\))\s*,\s*["'])(list)(["']\s*[)\]])""", modes, t)
        t, n = re.subn(r"\b(?:\w+\.)*env\._\(", "_(", t)
        if n and not re.search(r"^from odoo import [^\n]*(?<!\w)_(?!\w)", t, re.M):
            t = re.sub(r"^(from odoo|import )", r"from odoo import _\n\1", t, count=1, flags=re.M)
        if t != o:
            f.write_text(t)
over = root / "overlays" / series
if over.is_dir():
    shutil.copytree(over, dest, dirs_exist_ok=True)
print("%s for Odoo %s in %s" % (src.name, series, dest))
