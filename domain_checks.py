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

"""Task-agnostic environment probe, engineering checklists, and preflight audits.

Zero task-specific logic or hard-coded answers. Everything here runs read-only
inside the task container with pure Python stdlib (gracefully using optional
libraries if present):
1. `build_env_probe_command`: captures a compact 1-second snapshot of project
   files, installed engineering Python packages, CLI tools, and CPU/RAM limits
   so the agent skips 5-15 wasted exploration turns per task.
2. `build_checklist`: adds concise general engineering checks weighted by the
   disciplines detected in the prompt (Mechanical, Electrical, Structural, Civil).
3. `build_preflight_command`: catches deterministic deliverable defects (empty
   or corrupt zips, JSON NaN/Inf, CSV/XLSX formula errors and uncached formulas,
   malformed IFC/DXF headers, DOCX placeholders, PDF markers, Python syntax
   errors) before spending LLM verifier tokens.
"""

from __future__ import annotations

import json
import re

PATH_HINT_RE = re.compile(r"/(?:app|filesystem)/[A-Za-z0-9._/\-]+")

DISCIPLINE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "mechanical": (
        "hvac",
        "chilled water",
        "chilled-water",
        "piping",
        "pipe",
        "duct",
        "cooling",
        "condenser",
        "pump",
        "sprinkler",
        "ashrae",
        "fire",
        "cfd",
        "les ",
        "mesh",
        "flush",
        "passivation",
        "life-cycle cost",
        "lcc",
        "mep",
    ),
    "electrical": (
        "electrical",
        "voltage drop",
        "ampacity",
        "feeder",
        "cable",
        "wire schedule",
        "13.8 kv",
        "medium-voltage",
        "low-voltage",
        "duct-bank",
        "duct bank",
        "solar",
        "pv ",
        "interconnection",
        "backfeed",
        "division 26",
        "nec",
        "ieee",
        "device takeoff",
        "switchgear",
    ),
    "structural": (
        "structural",
        "seismic",
        "wind",
        "diaphragm",
        "shear wall",
        "shear-wall",
        "roof deck",
        "steel",
        "beam",
        "column",
        "lateral load",
        "asce 7",
        "aisc",
        "aci 318",
        "lrfd",
        "asd",
        "eor ",
    ),
    "civil": (
        "civil",
        "geotechnical",
        "footing",
        "settlement",
        "clay",
        "soil",
        "boring",
        "compaction",
        "earthwork",
        "shoring",
        "excavation",
        "groundwater",
        "spillway",
        "stormwater",
        "aggregate pier",
        "landscape",
        "estimate",
        "site model",
        "campus",
    ),
}

DISCIPLINE_CHECKLISTS: dict[str, str] = {
    "mechanical": (
        "- Mechanical/MEP checks: verify mass/flow/energy balance, pressure drop"
        " and velocity limits, equipment sizing and LCC discount/escalation"
        " assumptions, 3D piping/duct/cable-tray clash clearances (check grid"
        " offsets, beam depths, and sprinkler elevations explicitly in code),"
        " and strict SI vs IP units (GPM vs L/s, BTU/h vs kW, psi vs kPa, in vs mm)."
    ),
    "electrical": (
        "- Electrical checks: verify ampacity with all derating factors (ambient"
        " temp, conduit fill, duct-bank mutual heating, bundling), voltage drop"
        " % (single-phase 2x vs three-phase sqrt(3)x), breaker/AIC/fault ratings,"
        " exact drawing device/feeder counts (cross-check sheets and schedules),"
        " and NEC/IEEE/spec clause citations matching the governing project revision."
    ),
    "structural": (
        "- Structural checks: verify load combinations (LRFD vs ASD consistency,"
        " never mix factored and service loads), governing load path and global"
        " equilibrium (sum of reactions = applied forces), diaphragm unit shear"
        " and chord/collector forces, and demand/capacity ratios <= 1.0."
    ),
    "civil": (
        "- Civil/geotech checks: verify groundwater depth, soil unit weights,"
        " effective vs total stress, factor of safety / allowable bearing and"
        " settlement limits, datum/elevation consistency, spec acceptance"
        " criteria, and stormwater/grading continuity."
    ),
}

UNIVERSAL_CHECKLIST = (
    "- Hard-constraint rule: a single broken hard constraint (missing file,"
    " wrong path, safety/code violation, infeasible geometry, formula error)"
    " caps constrained-optimization scores at 0.4. Verify EVERY hard constraint"
    " explicitly with Python assertions.\n"
    "- Single source of truth: compute all values once into a JSON/Python state"
    " and generate every schedule, CAD/IFC, PDF, and memo from that state so"
    " cross-artifact agreement checks pass.\n"
    "- Active revisions & complete inventory: check all project files for"
    " addenda, AHJ letters, and field scans superseding older drafts; keep"
    " constraint registers high-recall as well as high-precision.\n"
    "- Units & rounding: recompute key numbers and total costs from raw inputs"
    " (never skip connections/accessories); confirm units match headers.\n"
    "- Deliverables: confirm exact required path (watch out for nested folders"
    " like `/filesystem/filesystem/...`), exact format/zip layout, recalculated"
    " spreadsheet cached values, and zero placeholder text (TODO/TBD/INSERT)."
)


def extract_deliverable_paths(instruction: str) -> list[str]:
  """Extracts likely required deliverable paths (absolute) from the prompt."""
  found: list[str] = []
  for raw in PATH_HINT_RE.findall(instruction or ""):
    cleaned = raw.rstrip(".,;:)]}'\"")
    low = cleaned.lower()
    base = low.rsplit("/", 1)[-1]
    is_output_path = (
        "/output/" in low
        or low.endswith("/output")
        or "/submission/" in low
        or low.endswith("/submission")
        or base in ("submission.zip", "model.ifc", "solution.py")
    )
    if is_output_path and cleaned not in found:
      found.append(cleaned)
  return found[:15]


def extract_path_hints(instruction: str, workdir: str) -> list[str]:
  """Extracts plausible output/work directory paths from the task prompt."""
  found: list[str] = []
  for raw in PATH_HINT_RE.findall(instruction or ""):
    cleaned = raw.rstrip(".,;:)]}'\"")
    if cleaned and cleaned not in found:
      found.append(cleaned)
  for default in (workdir, "/app/output", "/app/files", "/filesystem"):
    if default and default not in found:
      found.append(default)
  return found[:25]


def detect_disciplines(instruction: str) -> list[str]:
  """Detects matching engineering disciplines using general keyword counts."""
  text = (instruction or "").lower()
  scored: list[tuple[int, str]] = []
  for discipline, words in DISCIPLINE_KEYWORDS.items():
    hits = sum(1 for word in words if word in text)
    if hits > 0:
      scored.append((hits, discipline))
  scored.sort(reverse=True)
  return [d for _, d in scored[:2]]


def build_checklist(instruction: str) -> str:
  """Builds a concise, task-agnostic verification checklist."""
  lines = [UNIVERSAL_CHECKLIST]
  for discipline in detect_disciplines(instruction):
    lines.append(DISCIPLINE_CHECKLISTS[discipline])
  return "\n".join(lines)


def build_env_probe_command(workdir: str, instruction: str = "") -> str:
  """Returns a fast read-only command summarizing container files and tools."""
  wd_literal = json.dumps(workdir or "/")
  deliv_literal = json.dumps(extract_deliverable_paths(instruction))
  script = f"""import importlib.util, json, os, shutil

ROOTS = []
for p in ({wd_literal}, "/app/files", "/app/output", "/filesystem"):
  if p and os.path.isdir(p) and p not in ROOTS:
    ROOTS.append(p)

PKG_LIST = [
  "numpy", "scipy", "pandas", "openpyxl", "xlsxwriter", "docx", "pypdf",
  "fitz", "pymupdf", "pdfplumber", "ezdxf", "ifcopenshell", "shapely", "trimesh",
  "pint", "matplotlib", "PIL", "sympy", "networkx", "ortools",
]
CLI_LIST = [
  "python3", "libreoffice", "soffice", "pdftotext", "pdftoppm",
  "tesseract", "zip", "unzip", "jq", "sqlite3",
]

SKIP = {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}}
files_summary = {{}}
task_output_dirs = []
for root in ROOTS:
  entries = []
  ext_counts = {{}}
  total = 0
  for dirpath, dirs, files in os.walk(root):
    dirs[:] = [d for d in sorted(dirs) if d not in SKIP]
    depth = dirpath[len(root):].count(os.sep)
    if "output" in dirs and ("task.md" in files or "instructions.md" in files or "prompt.md" in files):
      cand = os.path.join(dirpath, "output")
      if cand not in task_output_dirs:
        task_output_dirs.append(cand)
    if depth > 5:
      dirs[:] = []
      continue
    for fn in sorted(files):
      total += 1
      ext = os.path.splitext(fn)[1].lower() or "(noext)"
      ext_counts[ext] = ext_counts.get(ext, 0) + 1
      if len(entries) < 80:
        rel = os.path.relpath(os.path.join(dirpath, fn), root)
        try:
          sz = os.path.getsize(os.path.join(dirpath, fn))
        except OSError:
          sz = -1
        entries.append(f"{{rel}} ({{sz}}B)")
  files_summary[root] = {{
    "files_seen_depth3": total,
    "ext_counts": dict(sorted(ext_counts.items(), key=lambda x: -x[1])[:12]),
    "sample": entries,
  }}

installed_pkgs = [p for p in PKG_LIST if importlib.util.find_spec(p) is not None]
available_cli = [c for c in CLI_LIST if shutil.which(c) is not None]

print(json.dumps({{
  "workdir": {wd_literal},
  "cpus": os.cpu_count(),
  "expected_deliverable_paths": {deliv_literal},
  "task_output_dirs_next_to_task_md": task_output_dirs,
  "python_pkgs": installed_pkgs,
  "cli_tools": available_cli,
  "dirs": files_summary,
}}, indent=2))
"""
  return f"python3 - <<'__PLE_PROBE__'\n{script}__PLE_PROBE__"


def build_preflight_command(
    path_hints: list[str],
    expected_paths: list[str] | None = None,
) -> str:
  """Returns a read-only bash command running a pure-stdlib deliverable audit.

  Checks exact required deliverable placement (catching empty `output/` folders
  beside `task.md` when deliverables were mistakenly written one level up),
  non-zero sizes, zip integrity (including member inspection), JSON/CSV
  parseability and NaN/Inf values, Excel formula errors and uncached formulas,
  IFC and DXF syntax/entity sanity, DOCX zip/placeholder checks, PDF
  header/trailer checks, and Python syntax compilation.
  """
  hints_literal = json.dumps(path_hints)
  expected_literal = json.dumps(expected_paths or [])
  script = f"""import io, json, math, os, re, shutil, zipfile

HINTS = {hints_literal}
EXPECTED = {expected_literal}
ERR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
PLACEHOLDER_RE = re.compile(r"\\b(?:TODO|TBD|FIXME|LOREM IPSUM)\\b|\\[INSERT[^\\]]*\\]", re.I)
MAX_FILES = 150
MAX_TEXT_BYTES = 2_000_000
HAS_LIBREOFFICE = bool(shutil.which("libreoffice") or shutil.which("soffice"))

critical = []
warnings = []
summary = []
seen = set()
checked = 0
basename_index = {{}}

def index_roots():
  skip = {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}}
  for base_root in ("/filesystem", "/app"):
    if not os.path.isdir(base_root):
      continue
    for r, dirs, files in os.walk(base_root):
      dirs[:] = [d for d in sorted(dirs) if d not in skip]
      if r[len(base_root):].count(os.sep) > 4:
        dirs[:] = []
        continue
      for fn in files:
        fp = os.path.join(r, fn)
        basename_index.setdefault(fn.lower(), []).append(fp)

def check_expected_placement():
  # 1. Explicit absolute deliverable paths extracted from the prompt
  for ep in EXPECTED:
    if ep.endswith("/output") or ep.endswith("/submission"):
      if not os.path.isdir(ep) or not any(os.scandir(ep)):
        critical.append(f"MISSING_REQUIRED_DIR: {{ep}} is missing or empty")
    else:
      if not os.path.isfile(ep) or os.path.getsize(ep) == 0:
        bn = os.path.basename(ep).lower()
        elsewhere = [p for p in basename_index.get(bn, []) if os.path.realpath(p) != os.path.realpath(ep)]
        if elsewhere:
          critical.append(
              f"WRONG_PATH: required file {{ep}} is missing/empty, but matching file(s) exist at {{elsewhere[:5]}}"
          )
        else:
          critical.append(f"MISSING_REQUIRED_FILE: {{ep}} is missing or empty")

  # 2. Catch relative `output/` trap: task folder contains task.md + EMPTY output/
  #    while outputs were mistakenly written to /filesystem/output/ or /app/output/
  skip = {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}}
  parent_nonempty = []
  for up in ("/filesystem/output", "/app/output"):
    if os.path.isdir(up) and any(os.scandir(up)):
      parent_nonempty.append(up)
  for base_root in ("/filesystem", "/app"):
    if not os.path.isdir(base_root):
      continue
    for r, dirs, files in os.walk(base_root):
      dirs[:] = [d for d in sorted(dirs) if d not in skip]
      if r[len(base_root):].count(os.sep) > 3:
        dirs[:] = []
        continue
      if "output" in dirs and ("task.md" in files or "instructions.md" in files or "prompt.md" in files):
        t_out = os.path.join(r, "output")
        if not any(os.scandir(t_out)) and parent_nonempty:
          critical.append(
              f"MISPLACED_OUTPUT: task output folder {{t_out}} (next to task.md) is EMPTY, "
              f"while files were written to {{parent_nonempty}}! Put deliverables in the exact required task output folder."
          )
        elif not any(os.scandir(t_out)):
          warnings.append(f"EMPTY_TASK_OUTPUT_DIR: {{t_out}} (next to task.md) is empty")

def add_file(p):
  global checked
  rp = os.path.realpath(p)
  if rp in seen or checked >= MAX_FILES or not os.path.isfile(rp):
    return
  parts = set(rp.split(os.sep))
  if parts & {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}}:
    return
  seen.add(rp)
  checked += 1
  inspect_file(rp, None)

def check_json_obj(label, obj):
  if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
    critical.append(f"{{label}}: contains NaN/Inf value")
  elif isinstance(obj, dict):
    for v in list(obj.values())[:2000]:
      check_json_obj(label, v)
  elif isinstance(obj, list):
    for v in obj[:2000]:
      check_json_obj(label, v)

def inspect_bytes(label, ext, data):
  if len(data) == 0:
    critical.append(f"{{label}}: file is empty (0 bytes)")
    return
  if ext == ".json":
    try:
      obj = json.loads(data.decode("utf-8"))
      check_json_obj(label, obj)
    except Exception as exc:
      critical.append(f"{{label}}: invalid JSON ({{exc}})")
  elif ext in (".csv", ".tsv"):
    txt = data[:MAX_TEXT_BYTES].decode("utf-8", "replace")
    rows = [r for r in txt.splitlines() if r.strip()]
    if len(rows) <= 1:
      warnings.append(f"{{label}}: CSV/TSV has {{len(rows)}} non-empty line(s)")
    hits = [t for t in ERR_TOKENS if t in txt]
    if hits:
      critical.append(f"{{label}}: spreadsheet error tokens found: {{hits}}")
    if re.search(r"(?:^|[,\\t ])(?:nan|inf|-inf)(?:$|[,\\t ])", txt, re.I):
      warnings.append(f"{{label}}: possible NaN/Inf literal in tabular data")
  elif ext == ".ifc":
    txt = data[:MAX_TEXT_BYTES].decode("utf-8", "replace")
    if "ISO-10303-21;" not in txt[:512]:
      critical.append(f"{{label}}: missing ISO-10303-21; IFC header")
    tail = data[-512:].decode("utf-8", "replace")
    if "END-ISO-10303-21;" not in tail:
      critical.append(f"{{label}}: missing END-ISO-10303-21; IFC footer (possibly truncated)")
    if "IFCPROJECT" not in txt.upper():
      critical.append(f"{{label}}: missing IFCPROJECT entity")
    ids = re.findall(r"^\\s*#(\\d+)\\s*=", txt, re.M)
    dup_ids = len(ids) - len(set(ids))
    if dup_ids > 0:
      dup_list = sorted({{i for i in ids if ids.count(i) > 1}})[:10]
      critical.append(f"IFC_DUPLICATE_ID: {{label}} has {{dup_ids}} duplicate entity ID(s): {{dup_list}} (causes null/broken geometry!)")
    # Pure-stdlib STEP entity/reference/geometry checks (works even without ifcopenshell)
    ent_map = {{}}
    bad_parens = []
    bad_pointlists = []
    bad_extrusions = []
    bad_shapes = []
    bad_inline = []
    dangling_refs = []
    inline_obj_re = re.compile(
        r"\\bIFC(?:INDEXEDPOLYCURVE|POLYLINE|CARTESIANPOINT|CARTESIANPOINTLIST[23]D"
        r"|DIRECTION|AXIS2PLACEMENT[23]D|ARBITRARYCLOSEDPROFILEDEF|RECTANGLEPROFILEDEF"
        r"|CIRCLEPROFILEDEF|EXTRUDEDAREASOLID|SHAPEREPRESENTATION|PRODUCTDEFINITIONSHAPE"
        r"|LOCALPLACEMENT)\\s*\\(",
        re.I,
    )
    for raw_ln in txt.splitlines():
      ln = raw_ln.strip()
      m = re.match(r"^#(\\d+)\\s*=\\s*([A-Z0-9_]+)\\((.*)\\)\\s*;$", ln)
      if not m:
        continue
      eid, etype, eargs = m.group(1), m.group(2).upper(), m.group(3)
      ent_map.setdefault(eid, (etype, eargs))
      if eargs.count("(") != eargs.count(")"):
        bad_parens.append(f"#{{eid}}={{etype}}")
      m_inl = inline_obj_re.search(eargs)
      if m_inl:
        bad_inline.append(f"#{{eid}}({{etype}}) nests {{m_inl.group(0)}} inline — assign it a top-level #id and reference #id!")
      if etype in ("IFCCARTESIANPOINTLIST2D", "IFCCARTESIANPOINTLIST3D"):
        if re.match(r"^\\s*\\(\\s*\\(\\s*\\(", eargs):
          bad_pointlists.append(f"#{{eid}}={{etype}} (extra wrapping parens; expected ((x1,y1),(x2,y2)))")
      elif etype == "IFCEXTRUDEDAREASOLID":
        parts = [p.strip() for p in eargs.split(",")]
        if len(parts) != 4:
          bad_extrusions.append(f"#{{eid}}: expected 4 args, got {{len(parts)}}")
        else:
          try:
            depth = float(parts[3])
            if depth <= 0:
              bad_extrusions.append(f"#{{eid}}: non-positive extrusion depth {{depth}}")
          except ValueError:
            bad_extrusions.append(f"#{{eid}}: invalid depth {{parts[3]!r}}")
      elif etype == "IFCSHAPEREPRESENTATION":
        if re.search(r",\\s*\\(\\s*\\)\\s*$", eargs):
          bad_shapes.append(f"#{{eid}}: empty Items list")
    for eid, (etype, eargs) in ent_map.items():
      for ref in re.findall(r"#(\\d+)", eargs):
        if ref not in ent_map:
          dangling_refs.append(f"#{{eid}}({{etype}})->#{{ref}}")
    if bad_parens:
      critical.append(f"IFC_UNBALANCED_PARENS: {{label}}: {{bad_parens[:8]}}")
    if bad_pointlists:
      critical.append(f"IFC_BAD_POINTLIST_SYNTAX: {{label}}: {{bad_pointlists[:8]}}")
    if bad_extrusions:
      critical.append(f"IFC_BAD_EXTRUDED_SOLID: {{label}}: {{bad_extrusions[:8]}}")
    if bad_shapes:
      critical.append(f"IFC_BAD_SHAPE_REP: {{label}}: {{bad_shapes[:8]}}")
    if bad_inline:
      critical.append(f"IFC_INLINE_ENTITY: {{label}} illegally nests entity instance(s) inline (invalid ISO-10303-21 STEP!): {{bad_inline[:8]}}")
    if dangling_refs:
      critical.append(f"IFC_DANGLING_REF: {{label}} has {{len(dangling_refs)}} missing #ref(s): {{dangling_refs[:10]}}")
    # Validate JSON payloads embedded inside STEP IFCTEXT('...') / IFCLABEL('...')
    bad_emb_json = []
    for m_json in re.finditer(r"IFC(?:TEXT|LABEL)\\('((?:''|[^'])*)'\\)", txt, re.I):
      val = m_json.group(1).replace("''", "'").strip()
      if val.startswith(("{{", "[")):
        try:
          obj = json.loads(val)
          check_json_obj(f"{{label}}[IFCTEXT]", obj)
        except Exception as jexc:
          bad_emb_json.append(f"{{str(jexc)[:90]}} (snippet: {{val[:80]!r}})")
    if bad_emb_json:
      critical.append(
          f"IFC_BAD_EMBEDDED_JSON: {{label}} has {{len(bad_emb_json)}} invalid JSON string(s) inside "
          f"IFCTEXT/IFCLABEL (do NOT double double-quotes \"\" in STEP strings; only escape ' as ''!): "
          f"{{bad_emb_json[:5]}}"
      )
    geom_hits = len(re.findall(r"IFC(?:WALL|SLAB|BEAM|COLUMN|PIPE|CABLE|DUCT|FLOW|SITE|BUILDING|SPACE|FIXTURE)", txt, re.I))
    summary.append(f"{{label}}: IFC syntax checked ({{len(data)}} B, ~{{len(ids)}} entities, dup={{dup_ids}}, geom={{geom_hits}})")
    if geom_hits == 0:
      warnings.append(f"{{label}}: no common building/MEP entities detected in IFC preview")
    # Deep geometry check: catch un-tessellatable Body shapes (EXTRACTION_FAILED=0.0)
    try:
      import ifcopenshell, ifcopenshell.geom, tempfile
      with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as tf:
        tf.write(data)
        tmp_ifc = tf.name
      try:
        model = ifcopenshell.open(tmp_ifc)
        try:
          import ifcopenshell.validate
          v_logger = ifcopenshell.validate.json_logger()
          ifcopenshell.validate.validate(model, v_logger)
          v_errs = [
              f"{{s.get('type','err')}}: {{str(s.get('message',''))[:100]}}"
              for s in getattr(v_logger, "statements", [])
              if str(s.get("level", "")).lower() in ("error", "critical")
          ]
          if v_errs:
            critical.append(
                f"IFC_SCHEMA_EXPRESS_ERROR: {{label}} has {{len(v_errs)}} schema/EXPRESS violation(s): "
                f"{{v_errs[:6]}}"
            )
        except Exception:
          pass
        settings = ifcopenshell.geom.settings()
        bad_bodies = []
        body_checked = 0
        for prod in model.by_type("IfcProduct"):
          rep = getattr(prod, "Representation", None)
          if not rep:
            continue
          has_body = any(
              getattr(r, "RepresentationIdentifier", "") == "Body"
              for r in (getattr(rep, "Representations", None) or [])
          )
          if not has_body:
            continue
          body_checked += 1
          if body_checked > 400:
            break
          try:
            sh = ifcopenshell.geom.create_shape(settings, prod)
            if not sh or not getattr(sh.geometry, "verts", None):
              bad_bodies.append(f"{{prod.is_a()}}({{getattr(prod, 'Name', prod.GlobalId)}}): empty verts")
          except Exception as gexc:
            bad_bodies.append(f"{{prod.is_a()}}({{getattr(prod, 'Name', prod.GlobalId)}}): {{str(gexc)[:100]}}")
        if bad_bodies:
          critical.append(
              f"IFC_NO_TESSELLATABLE_BODY: {{label}} has {{len(bad_bodies)}}/{{body_checked}} product(s) "
              f"whose 'Body' shape fails ifcopenshell.geom.create_shape (causes EXTRACTION_FAILED=0.0!): "
              f"{{bad_bodies[:8]}}"
          )
        elif body_checked > 0:
          summary.append(f"{{label}}: IFC geom OK ({{body_checked}} Body shapes tessellated)")
      finally:
        try:
          os.unlink(tmp_ifc)
        except OSError:
          pass
    except ImportError:
      warnings.append(
          f"{{label}}: ifcopenshell not installed; pure-stdlib STEP checks ran — "
          f"verify IFC entity syntax strictly against any example.ifc/contract in the workspace"
      )
    except Exception as exc:
      critical.append(f"IFC_OPEN_ERROR: {{label}} failed ifcopenshell.open ({{str(exc)[:140]}})")
  elif ext == ".dxf":
    txt = data[:MAX_TEXT_BYTES].decode("utf-8", "replace")
    tail = data[-512:].decode("utf-8", "replace")
    if "SECTION" not in txt[:4096]:
      critical.append(f"{{label}}: DXF missing SECTION marker near start")
    if "EOF" not in tail:
      warnings.append(f"{{label}}: DXF missing EOF marker near end")
    summary.append(f"{{label}}: DXF checked ({{len(data)}} B)")
  elif ext == ".xlsx":
    try:
      with zipfile.ZipFile(io.BytesIO(data)) as zf:
        bad = zf.testzip()
        if bad:
          critical.append(f"{{label}}: corrupt xlsx zip entry {{bad}}")
          return
        names = zf.namelist()
        if "xl/workbook.xml" not in names:
          critical.append(f"{{label}}: missing xl/workbook.xml")
          return
    except Exception as exc:
      critical.append(f"{{label}}: invalid xlsx container ({{exc}})")
      return
    try:
      import openpyxl
      wb_f = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=True)
      wb_v = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
      err_cells = 0
      blank_formula_cells = 0
      for sname in wb_f.sheetnames:
        ws_f, ws_v = wb_f[sname], wb_v[sname]
        for rf, rv in zip(ws_f.iter_rows(values_only=True), ws_v.iter_rows(values_only=True)):
          for cf, cv in zip(rf, rv):
            if isinstance(cv, str) and any(t in cv for t in ERR_TOKENS):
              err_cells += 1
            elif isinstance(cf, str) and cf.startswith("=") and cv is None:
              blank_formula_cells += 1
      wb_f.close(); wb_v.close()
      if err_cells:
        critical.append(f"{{label}}: {{err_cells}} Excel formula error cell(s)")
      if blank_formula_cells:
        msg = (
            f"UNCACHED_EXCEL_FORMULAS: {{label}} has {{blank_formula_cells}} formula cell(s) "
            f"with no cached value (openpyxl data_only=True reads None!). "
            f"Run `python3 /tmp/ple_tools.py recalc <path.xlsx>` and repack any zip!"
        )
        if HAS_LIBREOFFICE:
          critical.append(msg)
        else:
          warnings.append(msg)
      summary.append(f"{{label}}: XLSX checked ({{len(data)}} B, errs={{err_cells}}, uncached_formulas={{blank_formula_cells}})")
    except ImportError:
      with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for nm in zf.namelist():
          if nm.startswith("xl/worksheets/") and nm.endswith(".xml"):
            xml_txt = zf.read(nm)[:MAX_TEXT_BYTES].decode("utf-8", "replace")
            if any(t in xml_txt for t in ERR_TOKENS):
              critical.append(f"{{label}}!{{nm}}: Excel error token in XML")
      summary.append(f"{{label}}: XLSX container ok ({{len(data)}} B; openpyxl unavailable)")
    except Exception as exc:
      warnings.append(f"{{label}}: openpyxl inspection skipped ({{exc}})")
  elif ext == ".docx":
    try:
      with zipfile.ZipFile(io.BytesIO(data)) as zf:
        bad = zf.testzip()
        if bad:
          critical.append(f"{{label}}: corrupt docx zip entry {{bad}}")
          return
        if "word/document.xml" not in zf.namelist():
          critical.append(f"{{label}}: missing word/document.xml")
          return
        xml_txt = zf.read("word/document.xml")[:MAX_TEXT_BYTES].decode("utf-8", "replace")
        plain = re.sub(r"<[^>]+>", " ", xml_txt)
        plain = re.sub(r"\\s+", " ", plain).strip()
        if len(plain) < 20:
          warnings.append(f"{{label}}: DOCX body text looks very short ({{len(plain)}} chars)")
        ph = PLACEHOLDER_RE.findall(plain)
        if ph:
          warnings.append(f"{{label}}: possible placeholder text: {{sorted(set(ph))[:5]}}")
        summary.append(f"{{label}}: DOCX ok ({{len(data)}} B, ~{{len(plain)}} text chars)")
    except Exception as exc:
      critical.append(f"{{label}}: invalid docx ({{exc}})")
  elif ext == ".pdf":
    if not data[:16].lstrip().startswith(b"%PDF-"):
      critical.append(f"{{label}}: missing %PDF- header")
    if b"%%EOF" not in data[-1024:]:
      warnings.append(f"{{label}}: missing %%EOF trailer in last 1024 bytes")
    summary.append(f"{{label}}: PDF checked ({{len(data)}} B)")
  elif ext in (".md", ".txt", ".py"):
    txt = data[:MAX_TEXT_BYTES].decode("utf-8", "replace")
    ph = PLACEHOLDER_RE.findall(txt)
    if ph and ext in (".md", ".txt"):
      warnings.append(f"{{label}}: possible placeholder text: {{sorted(set(ph))[:5]}}")
    if ext == ".py":
      try:
        compile(txt, label, "exec")
      except SyntaxError as exc:
        critical.append(f"{{label}}: Python SyntaxError line {{exc.lineno}}: {{exc.msg}}")

def inspect_file(path, label=None):
  label = label or path
  ext = os.path.splitext(path)[1].lower()
  try:
    size = os.path.getsize(path)
  except OSError as exc:
    critical.append(f"{{label}}: cannot stat ({{exc}})")
    return
  if size == 0:
    critical.append(f"{{label}}: file is empty (0 bytes)")
    return
  if ext == ".zip":
    try:
      with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad:
          critical.append(f"{{label}}: corrupt zip member {{bad}}")
          return
        members = [i for i in zf.infolist() if not i.is_dir()]
        if not members:
          critical.append(f"{{label}}: zip archive has 0 files")
          return
        summary.append(f"{{label}}: ZIP ok ({{size}} B, {{len(members)}} files)")
        for info in members[:40]:
          m_ext = os.path.splitext(info.filename)[1].lower()
          if info.file_size == 0:
            critical.append(f"{{label}}::{{info.filename}}: empty file inside zip")
          elif m_ext in (".json", ".csv", ".tsv", ".ifc", ".dxf", ".xlsx", ".docx", ".pdf", ".md", ".txt", ".py") and info.file_size <= 25_000_000:
            inspect_bytes(f"{{label}}::{{info.filename}}", m_ext, zf.read(info.filename))
    except Exception as exc:
      critical.append(f"{{label}}: invalid zip ({{exc}})")
    return
  if ext in (".json", ".csv", ".tsv", ".ifc", ".dxf", ".xlsx", ".docx", ".pdf", ".md", ".txt", ".py") and size <= 25_000_000:
    try:
      with open(path, "rb") as fh:
        inspect_bytes(label, ext, fh.read())
    except Exception as exc:
      warnings.append(f"{{label}}: read skipped ({{exc}})")
  else:
    summary.append(f"{{label}}: exists ({{size}} B)")

def audit_register_coverage():
  # Detect sparse constraint/compliance registers vs ALL active source docs.
  # Missing constraint rows trigger `register forfeit`, wiping out passed checks.
  doc_exts = {{".pdf", ".docx", ".doc", ".xlsx", ".csv", ".txt", ".md"}}
  skip = {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache", "output", "templates"}}
  project_docs = []
  for base_root in ("/filesystem", "/app"):
    if not os.path.isdir(base_root):
      continue
    for r, dirs, files in os.walk(base_root):
      dirs[:] = [d for d in sorted(dirs) if d not in skip]
      if r[len(base_root):].count(os.sep) > 5:
        dirs[:] = []
        continue
      for fn in sorted(files):
        ext = os.path.splitext(fn)[1].lower()
        low_fn = fn.lower()
        if ext in doc_exts and low_fn not in ("task.md", "instructions.md", "prompt.md", "readme.txt", "readme.md", "sha256sums"):
          # Skip files sitting directly in output/submission or scratch helper scripts
          if "output" not in r.lower() and "submission" not in r.lower():
            project_docs.append(fn)
  unique_docs = sorted(set(project_docs))

  # Locate constraint/compliance registers: standalone files OR sheets inside .xlsx deliverables
  reg_candidates = []
  def scan_xlsx_for_reg(label, data):
    try:
      import openpyxl
      wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
      for sn in wb.sheetnames:
        sl = sn.lower()
        if any(k in sl for k in ("register", "constraint", "compliance", "requirement")):
          ws = wb[sn]
          rows = [r for r in ws.iter_rows(values_only=True) if r and any(x is not None and str(x).strip() != "" for x in r)]
          rc = max(0, len(rows) - 1)
          blob = " ".join(str(x) for r in rows for x in r if x is not None).lower()
          reg_candidates.append((f"{{label}}[{{sn}}]", rc, blob))
      wb.close()
    except Exception:
      pass

  for path_list in basename_index.values():
    for fp in path_list:
      low_fp = fp.lower()
      bn = os.path.basename(low_fp)
      ext = os.path.splitext(bn)[1].lower()
      if "output" not in low_fp and "submission" not in low_fp:
        continue
      if ext == ".zip" and "submission" in bn:
        try:
          with zipfile.ZipFile(fp) as zf:
            for nm in zf.namelist():
              mbn = os.path.basename(nm).lower()
              if mbn.endswith(".csv") and any(k in mbn for k in ("register", "constraint", "compliance")):
                txt = zf.read(nm).decode("utf-8", "replace")
                lines = [ln for ln in txt.splitlines() if ln.strip()]
                reg_candidates.append((f"{{fp}}::{{nm}}", max(0, len(lines) - 1), txt.lower()))
              elif mbn.endswith(".xlsx"):
                scan_xlsx_for_reg(f"{{fp}}::{{nm}}", zf.read(nm))
        except Exception:
          pass
      elif ext == ".csv" and any(k in bn for k in ("register", "constraint", "compliance")):
        try:
          txt = open(fp, "r", encoding="utf-8", errors="replace").read()
          lines = [ln for ln in txt.splitlines() if ln.strip()]
          reg_candidates.append((fp, max(0, len(lines) - 1), txt.lower()))
        except Exception:
          pass
      elif ext == ".xlsx":
        try:
          scan_xlsx_for_reg(fp, open(fp, "rb").read())
        except Exception:
          pass

  if not reg_candidates:
    return
  # Prefer the richest matching register sheet/file
  best_label, row_count, text_blob = max(reg_candidates, key=lambda x: x[1])
  norm_blob = re.sub(r"[^a-z0-9]+", "", text_blob)
  id_re = re.compile(r"^([A-Za-z]{{2,6}}[-_][A-Za-z0-9]{{1,6}}(?:[-_]\\d{{2,4}})?)", re.I)
  uncited = []
  for fn in unique_docs:
    stem = os.path.splitext(fn)[0]
    norm_stem = re.sub(r"[^a-z0-9]+", "", stem.lower())[:14]
    m_id = id_re.match(stem)
    short_id = m_id.group(1).lower() if m_id else ""
    norm_id = re.sub(r"[^a-z0-9]+", "", short_id)
    cited = (
        (len(norm_stem) >= 6 and norm_stem in norm_blob)
        or (len(short_id) >= 4 and short_id in text_blob)
        or (len(norm_id) >= 4 and norm_id in norm_blob)
    )
    if not cited:
      uncited.append(fn)
  summary.append(
      f"{{best_label}}: REGISTER rows={{row_count}}, project_docs={{len(unique_docs)}}, uncited_docs={{len(uncited)}}"
  )
  if len(unique_docs) >= 6 and row_count < 20:
    critical.append(
        f"LOW_REGISTER_COVERAGE: {{best_label}} has only {{row_count}} constraint row(s) "
        f"across {{len(unique_docs)}} project documents! Sparse registers trigger register-forfeit penalties. "
        f"Read uncited active docs and register EVERY real atomic constraint (never invent fake rows). "
        f"Uncited sample: {{uncited[:15]}}"
    )
  elif len(unique_docs) >= 6 and len(uncited) > (len(unique_docs) * 3) // 5:
    warnings.append(
        f"UNCITED_ACTIVE_DOCS: {{len(uncited)}}/{{len(unique_docs)}} project docs are NOT cited in {{best_label}}. "
        f"Review uncited files for real missed limits/modifiers ONLY (do NOT pad generic rows). Sample: {{uncited[:15]}}"
    )
  elif len(unique_docs) >= 6 and len(uncited) > len(unique_docs) // 3:
    warnings.append(
        f"SOME_UNCITED_DOCS: {{len(uncited)}}/{{len(unique_docs)}} project docs not cited in {{best_label}}. "
        f"Sample: {{uncited[:15]}}"
    )


index_roots()
check_expected_placement()
audit_register_coverage()
deliverable_exts = {{".zip", ".ifc", ".dxf", ".xlsx", ".docx", ".pdf", ".json", ".csv", ".tsv", ".py", ".md"}}
strict_hint_dirs = {{"/app/output", "/app/files"}}
for hint in HINTS:
  if os.path.isfile(hint):
    add_file(hint)
  elif os.path.isdir(hint):
    for root, dirs, files in os.walk(hint):
      dirs[:] = [d for d in sorted(dirs) if d not in {{".git", "__pycache__", "node_modules", ".venv", ".helpers_cache"}}]
      depth = root[len(hint):].count(os.sep)
      if depth > 4:
        dirs[:] = []
        continue
      for fn in sorted(files):
        fp = os.path.join(root, fn)
        ext = os.path.splitext(fn)[1].lower()
        low = fp.lower()
        # Catch both explicit output/submission folders and deliverables placed directly under hinted roots
        is_candidate = (
          "output" in low
          or "submission" in low
          or hint in strict_hint_dirs
          or fn.lower() in ("solution.py", "model.ifc", "submission.zip")
        )
        if ext in deliverable_exts and is_candidate:
          add_file(fp)

print(json.dumps({{
  "files_checked": checked,
  "critical": critical[:30],
  "warnings": warnings[:30],
  "summary": summary[:40],
}}, indent=2))
"""
  return f"python3 - <<'__PLE_AUDIT__'\n{script}__PLE_AUDIT__"


def parse_preflight_output(output: str) -> dict:
  """Parses the JSON payload emitted by `build_preflight_command`."""
  text = (output or "").strip()
  start = text.find("{")
  end = text.rfind("}")
  if start == -1 or end <= start:
    return {
        "files_checked": 0,
        "critical": [],
        "warnings": [f"preflight audit did not return JSON: {text[:200]}"],
        "summary": [],
    }
  try:
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
      raise ValueError("not an object")
    return {
        "files_checked": int(data.get("files_checked", 0) or 0),
        "critical": [str(x) for x in data.get("critical", [])],
        "warnings": [str(x) for x in data.get("warnings", [])],
        "summary": [str(x) for x in data.get("summary", [])],
    }
  except (TypeError, ValueError) as exc:
    return {
        "files_checked": 0,
        "critical": [],
        "warnings": [f"preflight JSON parse error: {exc}"],
        "summary": [],
    }
