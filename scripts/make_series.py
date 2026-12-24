#!/usr/bin/env python3
"""Copy the module into <dest> in the form one Odoo series needs: make_series.py <18|19|20> <dest>"""
import pathlib, re, shutil, sys
series, dest = sys.argv[1], pathlib.Path(sys.argv[2])
assert series in ("18", "19", "20")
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
print("%s for Odoo %s in %s" % (src.name, series, dest))
