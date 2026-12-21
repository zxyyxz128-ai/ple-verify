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

"""Zero-cost offline unit and mock-integration tests (no Docker or API key)."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Allow running zero-dependency offline tests even when websockets isn't installed locally.
if "websockets" not in sys.modules:
  try:
    import websockets  # noqa: F401
  except ImportError:
    ws_mod = types.ModuleType("websockets")
    ws_asyncio = types.ModuleType("websockets.asyncio")
    ws_server = types.ModuleType("websockets.asyncio.server")
    ws_server.serve = None
    ws_exc = types.ModuleType("websockets.exceptions")
    ws_exc.ConnectionClosed = type("ConnectionClosed", (Exception,), {})
    sys.modules["websockets"] = ws_mod
    sys.modules["websockets.asyncio"] = ws_asyncio
    sys.modules["websockets.asyncio.server"] = ws_server
    sys.modules["websockets.exceptions"] = ws_exc

import container_tools
import domain_checks
import harness


class FakeUsage:
  def __init__(self, inp: int = 10, out: int = 5, cached: int = 0):
    self.prompt_tokens = inp
    self.completion_tokens = out
    self.prompt_tokens_details = types.SimpleNamespace(cached_tokens=cached)


class FakeMessage:
  def __init__(self, content: str = "", tool_calls: list[dict] | None = None):
    self.role = "assistant"
    self.content = content
    self.tool_calls = tool_calls

  def model_dump(self, exclude_none: bool = True) -> dict:
    d = {"role": self.role, "content": self.content}
    if self.tool_calls is not None:
      d["tool_calls"] = self.tool_calls
    return d


class FakeReply:
  def __init__(self, content: str = "", tool_calls=None, finish_reason: str = "stop"):
    self.choices = [
        types.SimpleNamespace(
            message=FakeMessage(content, tool_calls),
            finish_reason=finish_reason,
        )
    ]
    self.usage = FakeUsage()


class FakeAPIError(Exception):
  def __init__(self, status_code: int, message: str):
    super().__init__(message)
    self.status_code = status_code


class FakeCompletions:
  def __init__(self, script: list):
    self.script = list(script)
    self.calls: list[dict] = []

  async def create(self, **kwargs):
    self.calls.append(kwargs)
    if not self.script:
      raise AssertionError("Unexpected extra model call")
    nxt = self.script.pop(0)
    if isinstance(nxt, Exception):
      raise nxt
    return nxt


class FakeClient:
  def __init__(self, script: list):
    self.chat = types.SimpleNamespace(completions=FakeCompletions(script))


class FakeSession:
  def __init__(self, instruction: str, workdir: str = "/app", budget: float = 3600.0):
    self.instruction = instruction
    self.workdir = workdir
    self._budget = budget
    self.final_message = ""
    self.mcp_servers: list[dict] = []
    self.logs: list[str] = []
    self.usages: list[tuple] = []
    self.files: dict[str, bytes] = {}
    self.exec_calls: list[str] = []

  def time_left(self) -> float:
    return self._budget

  async def log(self, text: str) -> None:
    self.logs.append(text)

  async def usage(self, model: str, inp: int, out: int, cached: int = 0) -> None:
    self.usages.append((model, inp, out, cached))

  async def exec(self, command: str, timeout_sec: int = 120) -> dict:
    self.exec_calls.append(command)
    if "__PLE_PROBE__" in command:
      return {
          "exit_code": 0,
          "output": json.dumps({
              "workdir": self.workdir,
              "cpus": 2,
              "python_pkgs": ["numpy", "openpyxl"],
              "cli_tools": ["python3"],
              "dirs": {},
          }),
      }
    if "__PLE_AUDIT__" in command:
      return {
          "exit_code": 0,
          "output": json.dumps({
              "files_checked": 1,
              "critical": [],
              "warnings": [],
              "summary": ["/app/output/submission.zip: ZIP ok"],
          }),
      }
    return {"exit_code": 0, "output": "ok"}

  async def read_file(self, path: str) -> bytes:
    return self.files.get(path, b"sample content")

  async def write_file(self, path: str, data: str | bytes) -> int:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    self.files[path] = raw
    return len(raw)

  async def http(self, url, method, headers, body, timeout_sec=120) -> dict:
    req = json.loads(body.decode("utf-8"))
    rid = req.get("id")
    m = req.get("method")
    if m == "initialize":
      res = {"protocolVersion": "2025-06-18", "capabilities": {}}
    elif m == "notifications/initialized":
      return {"status": 202, "headers": {}, "body": b"", "truncated": False}
    elif m == "tools/list":
      res = {
          "tools": [{
              "name": "ping",
              "description": "Echo test",
              "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}},
          }]
      }
    elif m == "tools/call":
      res = {"content": [{"type": "text", "text": f"pong:{req['params']['arguments'].get('msg', '')}"}]}
    else:
      res = {}
    return {
        "status": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}).encode("utf-8"),
        "truncated": False,
    }


def _cfg(**overrides) -> harness.Config:
  base = dict(
      model="test-model",
      effort="high",
      planner_effort="high",
      worker_effort="high",
      verifier_effort="high",
      max_output_tokens=2048,
      compact_chars=320_000,
      enable_env_probe=True,
      enable_container_tools=True,
      enable_planner=True,
      enable_preflight=True,
      enable_verifier=True,
      max_fix_rounds=2,
      max_turns=20,
      use_streaming=False,
      call_timeout_sec=180,
      sdk_max_retries=2,
      wrap_up_sec=240,
      cache_mark=False,
  )
  base.update(overrides)
  return harness.Config(**base)


def test_preflight_script_runs_and_catches_bugs() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    out_dir = pathlib.Path(tmp) / "output"
    out_dir.mkdir()
    # Valid files
    good_zip = out_dir / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
      zf.writestr("report.md", "# Report\nAll checks complete.\n")
      zf.writestr("data.json", json.dumps({"ok": True, "val": 12.5}))
    # Broken files
    bad_json = out_dir / "bad.json"
    bad_json.write_text('{"x": NaN}', encoding="utf-8")
    bad_ifc = out_dir / "broken.ifc"
    bad_ifc.write_text("NOT AN IFC", encoding="utf-8")
    bad_py = out_dir / "oops.py"
    bad_py.write_text("def broken(:\n  pass\n", encoding="utf-8")
    empty_file = out_dir / "empty.csv"
    empty_file.write_bytes(b"")
    todo_docx = out_dir / "draft.docx"
    with zipfile.ZipFile(todo_docx, "w") as zf:
      zf.writestr(
          "word/document.xml",
          "<w:document><w:body><w:p>Engineering memo with TODO item pending.</w:p></w:body></w:document>",
      )

    cmd = domain_checks.build_preflight_command([str(out_dir)])
    # Extract the embedded python script directly so Windows PowerShell isn't required.
    script = cmd.split("\n", 1)[1].rsplit("__PLE_AUDIT__", 1)[0]
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    report = domain_checks.parse_preflight_output(proc.stdout)
    crit_text = "\n".join(report["critical"])
    warn_text = "\n".join(report["warnings"])
    assert report["files_checked"] == 6, report
    assert "bad.json" in crit_text and "NaN" in crit_text, report
    assert "broken.ifc" in crit_text, report
    assert "oops.py" in crit_text and "SyntaxError" in crit_text, report
    assert "empty.csv" in crit_text, report
    assert "draft.docx" in warn_text and "TODO" in warn_text, report


def test_discipline_checklist() -> None:
  cl = domain_checks.build_checklist(
      "Size a 13.8 kV feeder cable schedule for voltage drop and ampacity."
  )
  assert "Electrical checks:" in cl
  assert "Hard-constraint rule:" in cl


def test_compaction_preserves_recent_and_thinking() -> None:
  long_txt = "A" * 5000
  msgs = [
      {"role": "system", "content": "sys"},
      {"role": "assistant", "content": "think", "thinking": {"signature": "sig1"}},
      {"role": "tool", "tool_call_id": "1", "content": long_txt},
      {"role": "tool", "tool_call_id": "2", "content": long_txt},
      {"role": "tool", "tool_call_id": "3", "content": long_txt},
      {"role": "tool", "tool_call_id": "4", "content": long_txt},
  ]
  cut = harness.compact_messages(msgs, force=False, keep_recent=2, cut_keep=200)
  assert cut == 1, cut
  assert "compacted" in msgs[2]["content"]
  assert msgs[4]["content"] == long_txt
  assert msgs[5]["content"] == long_txt
  assert msgs[1]["thinking"]["signature"] == "sig1"


def test_empty_verifier_does_not_silently_pass() -> None:
  async def _run():
    sess = FakeSession("Deliver /app/output/submission.zip")
    client = FakeClient([
        FakeReply("Plan: produce /app/output/submission.zip"),
        FakeReply("Initial summary"),
        # Verifier r1 keeps returning empty string (initial + MAX_NUDGES=3)
        # -> MUST NOT silently PASS!
        FakeReply(""),
        FakeReply(""),
        FakeReply(""),
        FakeReply(""),
        # Fix round worker updates summary
        FakeReply("Re-checked summary"),
        # Verifier r2 reads file then returns PASS
        FakeReply(
            "",
            tool_calls=[{
                "id": "v1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "/app/output/a.txt"}'},
            }],
        ),
        FakeReply("PASS"),
    ])
    out = await harness.solve(sess, client=client, config=_cfg())
    assert out == "Re-checked summary", out
    assert len(client.chat.completions.calls) == 9
    assert any("empty reply" in str(c["messages"]).lower() for c in client.chat.completions.calls)

  asyncio.run(_run())


def test_reasoning_effort_fallback_and_mcp() -> None:
  async def _run():
    sess = FakeSession("Use MCP ping tool")
    sess.mcp_servers = [{"name": "demo", "url": "http://localhost:9000/mcp"}]
    client = FakeClient([
        # First call rejects reasoning_effort with HTTP 400 -> retry without it
        FakeAPIError(400, "Unknown parameter: 'reasoning_effort'"),
        FakeReply(
            "",
            tool_calls=[{
                "id": "m1",
                "type": "function",
                "function": {"name": "mcp__demo__ping", "arguments": '{"msg": "hi"}'},
            }],
        ),
        FakeReply("Done with pong:hi"),
    ])
    out = await harness.solve(
        sess,
        client=client,
        config=_cfg(enable_planner=False, enable_verifier=False),
    )
    assert out == "Done with pong:hi", out
    assert "reasoning_effort" in client.chat.completions.calls[0]
    assert "reasoning_effort" not in client.chat.completions.calls[1]
    tool_msg = [m for m in client.chat.completions.calls[2]["messages"] if m["role"] == "tool"][0]
    assert "pong:hi" in tool_msg["content"]

  asyncio.run(_run())


def test_env_probe_script_runs_and_reports_json() -> None:
  cmd = domain_checks.build_env_probe_command(str(ROOT))
  script = cmd.split("\n", 1)[1].rsplit("__PLE_PROBE__", 1)[0]
  proc = subprocess.run(
      [sys.executable, "-c", script],
      capture_output=True,
      text=True,
      check=True,
  )
  data = json.loads(proc.stdout)
  assert "python_pkgs" in data and "cli_tools" in data and "dirs" in data, data
  assert "python3" in data["cli_tools"] or "cpus" in data


def test_preflight_catches_wrong_path_and_empty_output_dir() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fs_root = pathlib.Path(tmp) / "filesystem"
    task_dir = fs_root / "sample_task_dir"
    (task_dir / "output").mkdir(parents=True)
    (task_dir / "task.md").write_text("Write output/submission.zip", encoding="utf-8")
    wrong_out = fs_root / "output"
    wrong_out.mkdir(parents=True)
    wrong_zip = wrong_out / "submission.zip"
    with zipfile.ZipFile(wrong_zip, "w") as zf:
      zf.writestr("report.md", "ok")

    expected = [str(task_dir / "output" / "submission.zip")]
    cmd = domain_checks.build_preflight_command([str(fs_root)], expected)
    script = cmd.split("\n", 1)[1].rsplit("__PLE_AUDIT__", 1)[0]
    # Point the script's root scanner at our temp dir instead of /filesystem
    script = script.replace('("/filesystem", "/app")', f'({json.dumps(str(fs_root))},)')
    script = script.replace('("/filesystem/output", "/app/output")', f'({json.dumps(str(wrong_out))},)')
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    report = domain_checks.parse_preflight_output(proc.stdout)
    crit = "\n".join(report["critical"])
    assert "WRONG_PATH" in crit, report
    assert "MISPLACED_OUTPUT" in crit, report


def test_container_tools_cli_works() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    tp = pathlib.Path(tmp) / "ple_tools.py"
    tp.write_text(container_tools.HELPER_SCRIPT, encoding="utf-8")
    zp = pathlib.Path(tmp) / "sample.zip"
    with zipfile.ZipFile(zp, "w") as zf:
      zf.writestr("a.txt", "hello")
    doc = pathlib.Path(tmp) / "sample.docx"
    with zipfile.ZipFile(doc, "w") as zf:
      zf.writestr(
          "word/document.xml",
          "<w:document><w:body><w:p>Bearing capacity verified.</w:p></w:body></w:document>",
      )
    ifc = pathlib.Path(tmp) / "sample.ifc"
    ifc.write_text("ISO-10303-21;\n#1=IFCPROJECT('1');\n#2=IFCWALL('2');\nEND-ISO-10303-21;\n", encoding="utf-8")
    for args in (
        ["inventory", tmp],
        ["batch_peek", tmp],
        ["zip", str(zp)],
        ["docx", str(doc)],
        ["ifc", str(ifc)],
    ):
      p = subprocess.run([sys.executable, str(tp)] + args, capture_output=True, text=True, check=True)
      assert p.stdout.strip(), (args, p.stderr)


def test_milestone_nudge_and_nonempty_fallback() -> None:
  async def _run():
    sess = FakeSession("Write /app/output/report.md")
    client = FakeClient([
        FakeReply("", tool_calls=[{
            "id": "t1", "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "echo 1"}'},
        }]),
        FakeReply("", tool_calls=[{
            "id": "t2", "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "echo 2"}'},
        }]),
        FakeReply("", tool_calls=[{
            "id": "t3", "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "echo 3"}'},
        }]),
        # Hit wrap-up with empty reply -> fallback must still be non-empty!
        FakeReply(""),
    ])
    out = await harness.solve(
        sess,
        client=client,
        config=_cfg(enable_planner=False, enable_verifier=False, max_turns=4),
    )
    assert out.strip(), "final message must not be empty"
    all_msgs = json.dumps(client.chat.completions.calls[-1]["messages"])
    assert "MILESTONE" in all_msgs, "expected 50% turn milestone nudge"

  asyncio.run(_run())


def test_preflight_flags_sparse_constraint_register() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fs_root = pathlib.Path(tmp) / "filesystem"
    proj = fs_root / "task" / "project"
    out = fs_root / "task" / "output"
    proj.mkdir(parents=True)
    out.mkdir(parents=True)
    for i in range(8):
      (proj / f"DOC-2026-{i:02d}_Spec_Clause.txt").write_text(
          f"Requirement {i}: limit is {i+10}", encoding="utf-8"
      )
    reg = out / "constraint_register.csv"
    reg.write_text(
        "id,source,limit\nR1,DOC-2026-00,10\nR2,DOC-2026-01,11\nR3,DOC-2026-02,12\n",
        encoding="utf-8",
    )
    cmd = domain_checks.build_preflight_command([str(fs_root)], [str(out)])
    script = cmd.split("\n", 1)[1].rsplit("__PLE_AUDIT__", 1)[0]
    script = script.replace('("/filesystem", "/app")', f'({json.dumps(str(fs_root))},)')
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    report = domain_checks.parse_preflight_output(proc.stdout)
    crit = "\n".join(report["critical"])
    assert "LOW_REGISTER_COVERAGE" in crit, report


def test_batch_peek_auto_scales_for_many_docs() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    tp = pathlib.Path(tmp) / "ple_tools.py"
    tp.write_text(container_tools.HELPER_SCRIPT, encoding="utf-8")
    docs_dir = pathlib.Path(tmp) / "docs"
    docs_dir.mkdir()
    for i in range(65):
      (docs_dir / f"DOC-{i:02d}_Spec.txt").write_text(f"Document {i} rule: " + ("X" * 800), encoding="utf-8")
    p = subprocess.run([sys.executable, str(tp), "batch_peek", str(docs_dir)], capture_output=True, text=True, check=True)
    assert len(p.stdout) < 20_000, f"batch_peek output too large: {len(p.stdout)}"
    assert "DOC-00_Spec.txt" in p.stdout and "DOC-64_Spec.txt" in p.stdout, "missing docs after auto-scale"
    assert "auto-scaled snippet" in p.stdout


def test_hard_daily_quota_fails_fast() -> None:
  msg = (
      "Error code: 429 - GenerateRequestsPerDayPerProjectPerModel-FreeTier "
      "'retryDelay': '55894s'"
  )
  assert harness._is_hard_quota_exhausted(msg)
  assert not harness._is_hard_quota_exhausted("Error code: 429 - rate limit per minute")

  async def _run():
    sess = FakeSession("Deliver /app/output/a.txt")
    client = FakeClient([FakeAPIError(429, msg)])
    raised = False
    try:
      await harness.solve(
          sess,
          client=client,
          config=_cfg(enable_planner=False, enable_verifier=False),
      )
    except FakeAPIError:
      raised = True
    assert raised and len(client.chat.completions.calls) == 1

  asyncio.run(_run())


def test_preflight_catches_ifc_step_bugs_without_ifcopenshell() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    out_dir = pathlib.Path(tmp) / "output"
    out_dir.mkdir()
    ifc = out_dir / "model.ifc"
    ifc.write_text(
        "ISO-10303-21;\n"
        "DATA;\n"
        "#1=IFCPROJECT('p1',$,'Site',$,$,$,$,$,$);\n"
        "#100=IFCBUILDING('b1',$,'DH',$,$,$,$,$,$,$,$,$);\n"
        "#100=IFCBUILDING('b1',$,'DH',$,$,$,#9999,$,$,$,$,$);\n"
        "#1100=IFCCARTESIANPOINTLIST2D((((0,0),(10,0),(10,10),(0,10))));\n"
        "#4100=IFCEXTRUDEDAREASOLID(#3100,#9,#7,-5.0);\n"
        "#5100=IFCSHAPEREPRESENTATION(#10,'Body','SweptSolid',());\n"
        "#18=IFCARBITRARYCLOSEDPROFILEDEF(.AREA.,$,IFCINDEXEDPOLYCURVE(#17,(IFCLINEINDEX((1,2,3,4,5))),$));\n"
        "#280=IFCPROPERTYSINGLEVALUE('json',$,IFCTEXT('{\"\"k\"\": 1}'));\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n",
        encoding="utf-8",
    )
    cmd = domain_checks.build_preflight_command([str(out_dir)])
    script = cmd.split("\n", 1)[1].rsplit("__PLE_AUDIT__", 1)[0]
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    report = domain_checks.parse_preflight_output(proc.stdout)
    crit = "\n".join(report["critical"])
    assert "IFC_DUPLICATE_ID" in crit, report
    assert "IFC_BAD_POINTLIST_SYNTAX" in crit, report
    assert "IFC_BAD_EXTRUDED_SOLID" in crit, report
    assert "IFC_BAD_SHAPE_REP" in crit, report
    assert "IFC_DANGLING_REF" in crit, report
    assert "IFC_INLINE_ENTITY" in crit, report
    assert "IFC_BAD_EMBEDDED_JSON" in crit, report


def test_transient_503_after_worker_preserves_summary() -> None:
  async def _run():
    sess = FakeSession("Deliver /app/output/memo.docx")
    # Save original waits and shorten for fast unit test
    orig = harness.RETRY_WAITS
    harness.RETRY_WAITS = ()
    try:
      client = FakeClient([
          FakeReply("Worker finished memo.docx with verified numbers."),
          FakeAPIError(503, "UNAVAILABLE"),
      ])
      out = await harness.solve(
          sess,
          client=client,
          config=_cfg(enable_planner=False, enable_preflight=False, enable_verifier=True),
      )
      assert out == "Worker finished memo.docx with verified numbers.", out
    finally:
      harness.RETRY_WAITS = orig

  asyncio.run(_run())


def test_submission_yaml_validates_with_ple_kit() -> None:
  ple_root = ROOT.parent / "ple"
  if not ple_root.exists():
    return
  sys.path.insert(0, str(ple_root))
  try:
    from kit import spec
  except ImportError:
    print("SKIP kit.spec import (pyyaml not installed locally)")
    return
  text = (ROOT / "submission.yaml").read_text(encoding="utf-8")
  sub = spec.parse(text)
  assert sub.name == "ple-verify"
  assert sub.model.api == "google-cloud/gemini-3.8-flash"


if __name__ == "__main__":
  tests = [
      test_env_probe_script_runs_and_reports_json,
      test_container_tools_cli_works,
      test_batch_peek_auto_scales_for_many_docs,
      test_preflight_script_runs_and_catches_bugs,
      test_preflight_catches_wrong_path_and_empty_output_dir,
      test_preflight_flags_sparse_constraint_register,
      test_preflight_catches_ifc_step_bugs_without_ifcopenshell,
      test_discipline_checklist,
      test_compaction_preserves_recent_and_thinking,
      test_empty_verifier_does_not_silently_pass,
      test_reasoning_effort_fallback_and_mcp,
      test_milestone_nudge_and_nonempty_fallback,
      test_hard_daily_quota_fails_fast,
      test_transient_503_after_worker_preserves_summary,
      test_submission_yaml_validates_with_ple_kit,
  ]
  for fn in tests:
    fn()
    print(f"PASS {fn.__name__}")
  print(f"\nAll {len(tests)} offline tests passed!")
