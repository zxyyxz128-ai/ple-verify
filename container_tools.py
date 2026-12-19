# Copyright 2026 Suraj / PLE-Verify contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""General-purpose engineering file helper injected into `/tmp/ple_tools.py`.

Zero external hard dependencies and zero task-specific logic. Gives the agent a
single reliable CLI inside any Linux task container so it stops wasting turns
on missing-library ImportErrors or rewriting PDF/IFC/DXF/XLSX/DOCX parsers:

  python3 /tmp/ple_tools.py inventory <dir>
  python3 /tmp/ple_tools.py batch_peek <dir> [--chars 450]
  python3 /tmp/ple_tools.py pdf <file.pdf> [--start 1] [--end 5]
  python3 /tmp/ple_tools.py docx <file.docx>
  python3 /tmp/ple_tools.py xlsx <file.xlsx> [--sheet NAME] [--rows 20]
  python3 /tmp/ple_tools.py recalc <file.xlsx>
  python3 /tmp/ple_tools.py ifc <file.ifc>
  python3 /tmp/ple_tools.py dxf <file.dxf>
  python3 /tmp/ple_tools.py zip <file.zip>
"""

from __future__ import annotations

CONTAINER_TOOL_PATH = "/tmp/ple_tools.py"

HELPER_SCRIPT = r'''#!/usr/bin/env python3
"""Read-only engineering file inspection toolkit (plus opt-in xlsx recalc)."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

ERR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}


def cmd_inventory(root):
  if not os.path.isdir(root):
    print(f"ERROR: not a directory: {root}")
    return 1
  rows = []
  for r, dirs, files in os.walk(root):
    dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
    for fn in sorted(files):
      fp = os.path.join(r, fn)
      try:
        sz = os.path.getsize(fp)
      except OSError:
        sz = -1
      rows.append((os.path.relpath(fp, root), sz))
  print(f"Total files under {root}: {len(rows)}")
  for rel, sz in rows[:200]:
    print(f"  {rel} ({sz} B)")
  if len(rows) > 200:
    print(f"  ... ({len(rows) - 200} more files)")
  return 0


def cmd_batch_peek(root, chars=450):
  """Prints filename, size, and a short text preview of every doc under root."""
  if not os.path.isdir(root):
    print(f"ERROR: not a directory: {root}")
    return 1
  doc_exts = {".pdf", ".docx", ".md", ".txt", ".csv", ".tsv", ".json", ".xml", ".xlsx"}
  files = []
  for r, dirs, fns in os.walk(root):
    dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
    for fn in sorted(fns):
      ext = os.path.splitext(fn)[1].lower()
      if ext in doc_exts:
        files.append(os.path.join(r, fn))
  print(f"BATCH_PEEK {root}: {len(files)} readable doc(s)")
  # Auto-scale preview width so ALL docs fit inside the harness's 20k-char tool
  # output clip limit instead of silently truncating files in the middle.
  per_file_budget = max(90, 15500 // max(1, min(len(files), 120)) - 65)
  eff_chars = min(chars, per_file_budget)
  if eff_chars < chars:
    print(f"(auto-scaled snippet to {eff_chars} chars/doc so zero files get truncated)")
  for fp in files[:120]:
    rel = os.path.relpath(fp, root)
    ext = os.path.splitext(fp)[1].lower()
    sz = os.path.getsize(fp) if os.path.exists(fp) else -1
    snippet = ""
    try:
      if ext in {".md", ".txt", ".csv", ".tsv", ".json", ".xml"}:
        with open(fp, "r", encoding="utf-8", errors="replace") as fh:
          snippet = fh.read(eff_chars * 2)
      elif ext == ".docx":
        with zipfile.ZipFile(fp) as zf:
          raw = zf.read("word/document.xml").decode("utf-8", "replace")
        snippet = re.sub(r"<[^>]+>", " ", raw)
      elif ext == ".xlsx":
        import openpyxl
        wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
        parts = [f"sheets={wb.sheetnames}"]
        for sn in wb.sheetnames[:3]:
          row1 = next(wb[sn].iter_rows(values_only=True), None)
          if row1:
            parts.append(f"{sn}:{list(row1)[:6]}")
        wb.close()
        snippet = " | ".join(parts)
      elif ext == ".pdf":
        if shutil.which("pdftotext"):
          p = subprocess.run(["pdftotext", "-f", "1", "-l", "1", fp, "-"], capture_output=True, text=True, timeout=10)
          snippet = p.stdout
        else:
          try:
            import pymupdf as _fitz
          except ImportError:
            import fitz as _fitz
          d = _fitz.open(fp)
          snippet = f"({len(d)}p) " + (d[0].get_text("text") if len(d) else "")
          d.close()
    except Exception as exc:
      snippet = f"[preview error: {exc}]"
    snippet = re.sub(r"\s+", " ", snippet).strip()[:eff_chars]
    print(f"- {rel} ({sz} B): {snippet}")
  if len(files) > 120:
    print(f"... ({len(files) - 120} more docs omitted)")
  return 0


def cmd_pdf(path, start=1, end=10):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  try:
    import pymupdf as fitz
    doc = fitz.open(path)
    print(f"PDF {path}: {len(doc)} pages (via pymupdf)")
    for i in range(max(0, start - 1), min(len(doc), end)):
      print(f"\n--- PAGE {i + 1} ---")
      print(doc[i].get_text("text")[:8000])
    doc.close()
    return 0
  except ImportError:
    pass
  try:
    import fitz
    doc = fitz.open(path)
    print(f"PDF {path}: {len(doc)} pages (via fitz)")
    for i in range(max(0, start - 1), min(len(doc), end)):
      print(f"\n--- PAGE {i + 1} ---")
      print(doc[i].get_text("text")[:8000])
    doc.close()
    return 0
  except ImportError:
    pass
  try:
    import pdfplumber
    with pdfplumber.open(path) as pdf:
      print(f"PDF {path}: {len(pdf.pages)} pages (via pdfplumber)")
      for i in range(max(0, start - 1), min(len(pdf.pages), end)):
        print(f"\n--- PAGE {i + 1} ---")
        print((pdf.pages[i].extract_text() or "")[:8000])
    return 0
  except ImportError:
    pass
  try:
    from pypdf import PdfReader
    rd = PdfReader(path)
    print(f"PDF {path}: {len(rd.pages)} pages (via pypdf)")
    for i in range(max(0, start - 1), min(len(rd.pages), end)):
      print(f"\n--- PAGE {i + 1} ---")
      print((rd.pages[i].extract_text() or "")[:8000])
    return 0
  except ImportError:
    pass
  if shutil.which("pdftotext"):
    cmd = ["pdftotext", "-f", str(start), "-l", str(end), "-layout", path, "-"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    print(p.stdout[:30000])
    return p.returncode
  print("ERROR: no PDF library (pymupdf/fitz/pdfplumber/pypdf/pdftotext) available")
  return 1


def cmd_docx(path):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  try:
    from docx import Document
    doc = Document(path)
    print(f"DOCX {path}: {len(doc.paragraphs)} paragraphs, {len(doc.tables)} tables")
    for p in doc.paragraphs:
      if p.text.strip():
        print(p.text)
    for ti, tbl in enumerate(doc.tables):
      print(f"\n[TABLE {ti + 1}]")
      for row in tbl.rows[:50]:
        print(" | ".join(c.text.replace("\n", " ").strip() for c in row.cells))
    return 0
  except ImportError:
    pass
  with zipfile.ZipFile(path) as zf:
    data = zf.read("word/document.xml").decode("utf-8", "replace")
  try:
    root = ET.fromstring(data)
    text = " ".join(t.strip() for t in root.itertext() if t.strip())
  except ET.ParseError:
    text = re.sub(r"<[^>]+>", " ", data)
  print(re.sub(r"\s+", " ", text)[:25000])
  return 0


def cmd_xlsx(path, sheet=None, max_rows=20):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  import openpyxl
  wb_f = openpyxl.load_workbook(path, data_only=False, read_only=True)
  wb_v = openpyxl.load_workbook(path, data_only=True, read_only=True)
  print(f"XLSX {path}: sheets={wb_f.sheetnames}")
  targets = [sheet] if sheet and sheet in wb_f.sheetnames else wb_f.sheetnames
  for sname in targets:
    ws_f, ws_v = wb_f[sname], wb_v[sname]
    n_rows = 0
    n_form = 0
    n_err = 0
    n_uncached = 0
    preview = []
    for rf, rv in zip(ws_f.iter_rows(values_only=True), ws_v.iter_rows(values_only=True)):
      n_rows += 1
      if n_rows <= max_rows:
        preview.append(list(rv if any(x is not None for x in rv) else rf)[:15])
      for cf, cv in zip(rf, rv):
        if isinstance(cf, str) and cf.startswith("="):
          n_form += 1
          if cv is None:
            n_uncached += 1
        if isinstance(cv, str) and any(tok in cv for tok in ERR_TOKENS):
          n_err += 1
    print(
        f"\n[Sheet: {sname}] rows={n_rows}, formulas={n_form},"
        f" errors={n_err}, uncached_formulas={n_uncached}"
    )
    for r in preview:
      if any(x is not None for x in r):
        print(" ", r)
  wb_f.close()
  wb_v.close()
  return 0


def cmd_recalc(path):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  lo = shutil.which("libreoffice") or shutil.which("soffice")
  if not lo:
    print("ERROR: libreoffice/soffice not installed in container")
    return 1
  with tempfile.TemporaryDirectory() as tmp:
    p = subprocess.run(
        [lo, "--headless", "--convert-to", "xlsx", "--outdir", tmp, path],
        capture_output=True,
        text=True,
        timeout=90,
    )
    out_file = os.path.join(tmp, os.path.basename(path))
    if p.returncode != 0 or not os.path.isfile(out_file):
      print(f"ERROR: libreoffice failed rc={p.returncode}: {p.stderr[:500]}")
      return 1
    shutil.copy2(out_file, path)
  print(f"Recalculated cached values in {path}")
  return cmd_xlsx(path, max_rows=5)


def cmd_ifc(path):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  try:
    import ifcopenshell
    m = ifcopenshell.open(path)
    counts = {}
    for ent in m:
      t = ent.is_a()
      counts[t] = counts.get(t, 0) + 1
    top = sorted(counts.items(), key=lambda x: -x[1])[:25]
    print(f"IFC {path}: schema={m.schema}, total_entities={sum(counts.values())}")
    for k, v in top:
      print(f"  {k}: {v}")
    for key in ("IfcBuildingStorey", "IfcUnitAssignment"):
      ents = m.by_type(key)
      if ents:
        print(f"  [{key}]: {[getattr(e, 'Name', str(e)) for e in ents[:12]]}")
    try:
      import ifcopenshell.geom
      settings = ifcopenshell.geom.settings()
      ok_n = 0
      bad_list = []
      for prod in m.by_type("IfcProduct"):
        rep = getattr(prod, "Representation", None)
        if not rep:
          continue
        if not any(getattr(r, "RepresentationIdentifier", "") == "Body" for r in (getattr(rep, "Representations", None) or [])):
          continue
        if ok_n + len(bad_list) >= 300:
          break
        try:
          sh = ifcopenshell.geom.create_shape(settings, prod)
          if sh and getattr(sh.geometry, "verts", None):
            ok_n += 1
          else:
            bad_list.append(f"{prod.is_a()}({getattr(prod, 'Name', prod.GlobalId)}): empty verts")
        except Exception as gexc:
          bad_list.append(f"{prod.is_a()}({getattr(prod, 'Name', prod.GlobalId)}): {str(gexc)[:80]}")
      print(f"  [geom Body check]: ok={ok_n}, failed={len(bad_list)}")
      for b in bad_list[:10]:
        print(f"    BAD BODY: {b}")
    except ImportError:
      pass
    return 0
  except ImportError:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
      txt = fh.read(2_000_000)
    ids = re.findall(r"^#\d+\s*=\s*([A-Z0-9_]+)\(", txt, re.M)
    counts = {}
    for t in ids:
      counts[t] = counts.get(t, 0) + 1
    print(f"IFC {path} (regex fallback): entities_scanned={len(ids)}")
    for k, v in sorted(counts.items(), key=lambda x: -x[1])[:25]:
      print(f"  {k}: {v}")
    return 0


def cmd_dxf(path):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  import ezdxf
  doc = ezdxf.readfile(path)
  msp = doc.modelspace()
  by_layer = {}
  by_type = {}
  for e in msp:
    ly = e.dxf.layer
    tp = e.dxftype()
    by_layer[ly] = by_layer.get(ly, 0) + 1
    by_type[tp] = by_type.get(tp, 0) + 1
  insunits = doc.header.get("$INSUNITS", "unset")
  print(f"DXF {path}: version={doc.dxfversion}, $INSUNITS={insunits}, entities={len(msp)}")
  print("  layers:", dict(sorted(by_layer.items())))
  print("  types:", dict(sorted(by_type.items(), key=lambda x: -x[1])[:15]))
  return 0


def cmd_zip(path):
  if not os.path.isfile(path):
    print(f"ERROR: missing file: {path}")
    return 1
  with zipfile.ZipFile(path) as zf:
    bad = zf.testzip()
    print(f"ZIP {path}: corrupt_member={bad}, members={len(zf.infolist())}")
    for info in zf.infolist():
      print(f"  {info.filename} ({info.file_size} B)")
  return 0 if bad is None else 1


def main(argv):
  if len(argv) < 3:
    print(__doc__.strip())
    return 2
  sub, path = argv[1], argv[2]
  if sub == "inventory":
    return cmd_inventory(path)
  if sub == "batch_peek":
    ch = int(argv[argv.index("--chars") + 1]) if "--chars" in argv else 450
    return cmd_batch_peek(path, ch)
  if sub == "pdf":
    st = int(argv[argv.index("--start") + 1]) if "--start" in argv else 1
    en = int(argv[argv.index("--end") + 1]) if "--end" in argv else 10
    return cmd_pdf(path, st, en)
  if sub == "docx":
    return cmd_docx(path)
  if sub == "xlsx":
    sh = argv[argv.index("--sheet") + 1] if "--sheet" in argv else None
    rw = int(argv[argv.index("--rows") + 1]) if "--rows" in argv else 20
    return cmd_xlsx(path, sh, rw)
  if sub == "recalc":
    return cmd_recalc(path)
  if sub == "ifc":
    return cmd_ifc(path)
  if sub == "dxf":
    return cmd_dxf(path)
  if sub == "zip":
    return cmd_zip(path)
  print(f"ERROR: unknown subcommand {sub!r}")
  return 2


if __name__ == "__main__":
  raise SystemExit(main(sys.argv))
'''


def install_note() -> str:
  """One-line prompt hint describing the injected `/tmp/ple_tools.py` helper."""
  return (
      "Helper CLI available at `/tmp/ple_tools.py` (prefer it over writing"
      " ad-hoc parser scripts): `inventory <dir>`, `batch_peek <dir> [--chars 450]`"
      " (triage ALL project docs/PDFs/DOCX/XLSX/CSVs in ONE call so zero files"
      " are skipped!), `pdf <f> [--start N --end M]`, `docx <f>`,"
      " `xlsx <f> [--sheet S --rows N]`, `recalc <f.xlsx>` (LibreOffice),"
      " `ifc <f>`, `dxf <f>`, `zip <f>`."
  )
