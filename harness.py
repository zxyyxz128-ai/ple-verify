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

"""PLE-Verify agent harness: Planner -> Worker -> Preflight Audit -> Verifier.

Key improvements over the baseline `plan-verify` sample:
1. Read-only deterministic preflight audit (`domain_checks.py`) runs in the
   task container before the LLM verifier (zero LLM cost), catching broken
   zips, NaN/Inf, Excel formula errors/uncached values, IFC header/footer
   errors, DOCX placeholders, PDF markers, and Python syntax errors.
2. Fixes silent false-PASS: an empty verifier reply or a PASS issued while
   critical preflight issues remain (or without reading any files) does NOT
   pass silently.
3. Native MCP tool discovery via `taskbridge.MCPClient` so tasks that expose
   MCP servers work seamlessly (and `kit check` stays warning-free).
4. Proactive context compaction before hitting HTTP 400 (preserving recent
   tool outputs and Claude thinking blocks) plus reactive 400 fallback.
5. Cross-model compatibility guards: optional streaming (`USE_STREAMING=1`),
   safe fallback if an endpoint rejects `reasoning_effort` or
   `max_completion_tokens`, and env-based ablation toggles (`ENABLE_PLANNER`,
   `ENABLE_PREFLIGHT`, `ENABLE_VERIFIER`, `MAX_TURNS`) for clean experiments.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
from typing import Any

import container_tools
import domain_checks
import taskbridge

MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
RETRY_WAITS = (5, 15, 30, 60, 120, 180, 300, 300)
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WRAP_UP = {
    "role": "user",
    "content": (
        "Time or turn budget is up for this step. Stop calling tools and reply"
        " with your answer."
    ),
}
TOOL_NAME_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]")
DEFAULT_WRAP_UP_SEC = 240
RESULT_CHARS = 20_000
CUT_KEEP = 1000
KEEP_RECENT_TOOL_MSGS = 6
MAX_NUDGES = 3
PLAN_SHARE = 0.08
CHECK_SHARE = 0.22
MIN_STEP_SEC = 120

PLANNER_PROMPT = """You plan a long-horizon engineering task that another engineer will execute in a Linux container with no internet access.
Inspect the task files with your read-only tools (bash starts in {workdir}). Do NOT create or modify any file.
Then write a crisp, structured plan covering:
1. Complete file & revision inventory: run `python3 /tmp/ple_tools.py batch_peek <project_dir>` FIRST to see EVERY project file (addenda, agency/AHJ letters, wage/cost mods, soil/groundwater reports, environmental/tree surveys, field scans, catalogues, templates) in one call. Explicitly flag which revisions supersede older drafts.
2. Exact deliverables: every required filename, path, format, sheet/tab name, DXF/IFC layer, PDF section, or zip layout.
3. Atomic governing-constraint & modifier checklist: map EVERY distinct binding constraint and cost/design modifier from EVERY active file (one atomic constraint per row — typically 25–50+ in multi-file packages!). Missing constraints cause `register forfeit`, wiping out credit even for passing calculations. Aim for BOTH high recall AND high precision (only real verified requirements, never guesses).
4. Single-source-of-truth workflow & verification commands: define how one Python model/JSON state will generate ALL deliverables consistently, and exact checks to recompute numbers, totals/costs, and hard constraints.

Domain reminders:
{checklist}"""

WORKER_PROMPT = """You are an expert licensed-level engineer working in a Linux container with no internet access.
Your tools act inside the container; bash starts in {workdir}.
Rules:
- Exhaustive reading (ZERO skipped files): run `python3 /tmp/ple_tools.py batch_peek <project_dir>` on turn 1–2, then read EVERY active document, addendum, wage/cost modifier, soil/groundwater log, environmental/tree survey, AHJ/agency letter, scan, schedule, and catalogue in full — never skip appendices or small PDFs/CSVs! Never rely on a preliminary/superseded revision when a newer revision or field measurement overrides it.
- Single source of truth: build a Python solver that saves ALL verified inputs, geometry, governing parameters, quantities, unit costs, and calculated results into ONE state file (e.g. `design_state.json`). Generate ALL deliverables (`.xlsx`, `.dxf`, `.ifc`, `.pdf`, `.md`, CSV/register) directly from that single state so every file agrees identically.
- Edit scripts in place using small targeted patches (never rewrite a 400+ line script from scratch as `analysis2.py` / `analysis3.py`) to save turns and output tokens.
- Checkpoint deliverables early: write a complete, real v1 of every required deliverable to its EXACT required path before ~45% of your turn budget is spent, then refine accuracy and re-save in place. A finished package in the wrong place or unfinished in `/tmp` scores 0.0.
- Atomic high-recall constraint register (prevents `register forfeit`!): in many engineering graders, failing to register a constraint FORFEITS credit even if your design actually satisfies it! Populate the register systematically document-by-document with ONE atomic constraint per row (exact document ID, section/clause, numeric limit/modifier + unit, governing status). Aim for complete coverage of ALL active docs (often 25–50+ rows) while keeping precision high (zero fabricated rows, and NEVER cite superseded/withdrawn/older-year drafts as governing).
- Geometry, grid & catalogue assertions: whenever dividing a roof, floor, or site into zones/bays, assert in Python that uncovered area/cells == 0, overlaps == 0, every boundary snaps to exact structural/framing grid lines, and piece/zone counts stay within limits. Every code/material/equipment/system label (e.g. deck, SFRS, pipe, cable, fixture) must match the EXACT spelling from the active source catalogue/template — never invent aliases.
- Compute everything with Python, never mentally. Double-check units at every conversion boundary, sum all cost/quantity line items completely (do not drop connections, accessories, or tie-downs), and assert every hard constraint explicitly.
- For spreadsheets (.xlsx) with formulas, recalculate cached values (e.g. LibreOffice --headless --convert-to xlsx if installed) and confirm zero error cells.
- If a deliverable is a Python script (e.g. solution.py), execute it end-to-end inside the container and verify exit code 0 and generated outputs.
- Write every deliverable to its EXACT required path and format (watch out when `task.md` sits inside a task subfolder like `<task_dir>/task.md` — `output/submission.zip` means `<task_dir>/output/submission.zip`, NOT `/filesystem/output/submission.zip`!), follow the exact structure of any reference/example file or schema contract provided, run any local validation/client script in the project folder against your deliverable, then re-open the final saved files in Python and quote ONLY numbers printed from the actual files — never estimate or invent counts/totals in your summary.
- When complete, reply without calling a tool: list each deliverable path and its verified numbers read straight from the saved deliverables.

Domain reminders:
{checklist}"""

VERIFIER_PROMPT = """You are an independent, skeptical engineering reviewer checking another engineer's deliverables in a Linux container.
You have the task prompt, the plan, an automated preflight audit report, and the engineer's summary.
NEVER trust the engineer's summary claims blindly — summaries frequently overstate counts, compliance, or costs.
Open and inspect the actual saved deliverables inside `submission.zip` / output paths using Python (bash starts in {workdir}). Do NOT create or modify any file.
Mandatory audit checks (execute in Python and print exact results):
1. Exact deliverable paths, archive members, sheet/layer names, formats, and file integrity (plus every critical item/warning in the preflight audit).
2. Summary-vs-actual audit: print actual row counts, total cost sums (verifying every line item & unit price against source catalogues), governing capacities, and max demands directly from the saved files; flag ANY discrepancy vs the summary or task caps.
3. Cross-artifact agreement audit: compare key quantities, reactions/demands, geometry/elevations, and governing parameters across ALL deliverables (e.g. Excel ↔ PDF ↔ DXF/IFC ↔ Markdown ↔ register); flag any mismatch.
4. Exhaustive document & revision audit: list all project files and verify that NO active revision, addendum, agency letter, or field scan was ignored, superseded docs are not cited as governing, and constraint registers cover all major governing requirements (not just a partial sample).
5. Independent physics/math/geometry/enum check: recompute the critical governing values from raw inputs; verify 100% spatial/zone coverage (zero uncovered cells, zero overlaps, exact grid-line alignment, count caps), exact catalogue/template enum spelling matches, as-built pier/device/opening counts, and every hard constraint explicitly.

If EVERY single check above passes AND there are zero unaddressed critical issues, reply with the single word PASS and nothing else.
Otherwise reply with a numbered list of concrete, actionable gaps citing exact file paths, printed actual values, and expected values.

Domain reminders:
{checklist}"""


@dataclasses.dataclass
class Config:
  """Runtime settings loaded from environment variables."""

  model: str
  effort: str | None
  planner_effort: str | None
  worker_effort: str | None
  verifier_effort: str | None
  max_output_tokens: int
  compact_chars: int
  enable_env_probe: bool
  enable_container_tools: bool
  enable_planner: bool
  enable_preflight: bool
  enable_verifier: bool
  max_fix_rounds: int
  max_turns: int
  use_streaming: bool
  call_timeout_sec: int
  sdk_max_retries: int
  wrap_up_sec: int
  cache_mark: bool


def _env_bool(name: str, default: bool) -> bool:
  raw = os.environ.get(name)
  if raw is None:
    return default
  return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _env_int(name: str, default: int, minimum: int = 0) -> int:
  raw = os.environ.get(name)
  if not raw:
    return default
  try:
    return max(minimum, int(raw))
  except ValueError:
    return default


def _parse_effort(env_name: str, fallback: str | None) -> str | None:
  raw = os.environ.get(env_name, "").strip().lower()
  if raw in ("none", "off", "omit", "default"):
    return None
  return raw or fallback


def load_config() -> Config:
  """Reads runtime configuration from environment variables."""
  model = os.environ["MODEL_NAME"]
  default_effort = (
      "max" if any(m in model.lower() for m in MAX_EFFORT_MODELS) else "high"
  )
  effort = _parse_effort("REASONING_EFFORT", default_effort)
  return Config(
      model=model,
      effort=effort,
      planner_effort=_parse_effort("PLANNER_EFFORT", effort),
      worker_effort=_parse_effort("WORKER_EFFORT", effort),
      verifier_effort=_parse_effort("VERIFIER_EFFORT", effort),
      max_output_tokens=_env_int("MAX_OUTPUT_TOKENS", 32000, minimum=256),
      compact_chars=_env_int("COMPACT_CHARS", 320_000, minimum=20_000),
      enable_env_probe=_env_bool("ENABLE_ENV_PROBE", True),
      enable_container_tools=_env_bool("ENABLE_CONTAINER_TOOLS", True),
      enable_planner=_env_bool("ENABLE_PLANNER", True),
      enable_preflight=_env_bool("ENABLE_PREFLIGHT", True),
      enable_verifier=_env_bool("ENABLE_VERIFIER", True),
      max_fix_rounds=_env_int("MAX_FIX_ROUNDS", 2, minimum=0),
      max_turns=_env_int("MAX_TURNS", 120, minimum=4),
      use_streaming=_env_bool("USE_STREAMING", False),
      call_timeout_sec=_env_int("CALL_TIMEOUT_SEC", 900, minimum=30),
      sdk_max_retries=_env_int("SDK_MAX_RETRIES", 2, minimum=0),
      wrap_up_sec=_env_int("WRAP_UP_SEC", DEFAULT_WRAP_UP_SEC, minimum=30),
      cache_mark="claude" in model.lower(),
  )


def _tool_def(name: str, description: str, **params: str) -> dict[str, Any]:
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": {k: {"type": v} for k, v in params.items()},
              "required": list(params),
          },
      },
  }


BASE_TOOLS = [
    _tool_def(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        command="string",
    ),
    _tool_def("read_file", "Read a text file from the task container.", path="string"),
    _tool_def(
        "write_file",
        "Create or overwrite a file in the task container; parent folders are created.",
        path="string",
        content="string",
    ),
]
BASE_READ_ONLY = BASE_TOOLS[:2]


@dataclasses.dataclass
class SessionState:
  """Mutable per-task state shared across Planner/Worker/Verifier steps."""

  config: Config
  client: Any
  turns_used: int = 0
  drop_reasoning_effort: bool = False
  use_max_tokens_key: bool = False
  mcp_registry: dict[str, tuple[taskbridge.MCPClient, str]] = dataclasses.field(
      default_factory=dict
  )
  mcp_tools: list[dict[str, Any]] = dataclasses.field(default_factory=list)


def clip(text: str, limit: int = RESULT_CHARS) -> str:
  """Middle-truncates long strings so both headers and errors stay visible."""
  if len(text) <= limit:
    return text
  half = limit // 2
  return (
      f"{text[:half]}\n[... {len(text) - limit} characters cut"
      f" ...]\n{text[-half:]}"
  )


def marked(messages: list[dict[str, Any]], cache_mark: bool) -> list[dict[str, Any]]:
  """Adds ephemeral cache breakpoints on Claude system and latest messages."""
  if not cache_mark:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


def _estimate_chars(messages: list[dict[str, Any]]) -> int:
  total = 0
  for m in messages:
    c = m.get("content")
    if isinstance(c, str):
      total += len(c)
    elif c is not None:
      total += len(json.dumps(c, ensure_ascii=False, default=str))
    tc = m.get("tool_calls")
    if tc:
      total += len(json.dumps(tc, ensure_ascii=False, default=str))
  return total


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    force: bool = False,
    keep_recent: int = KEEP_RECENT_TOOL_MSGS,
    cut_keep: int = CUT_KEEP,
) -> int:
  """Truncates stale large tool outputs while preserving thinking blocks.

  When `force=False`, keeps the newest `keep_recent` tool messages untouched so
  active debugging context stays intact. When `force=True` (after a 400
  context-overflow error), falls back to cutting the older half of any long
  tool message.
  """
  long_idx = [
      idx
      for idx, msg in enumerate(messages)
      if msg.get("role") == "tool"
      and isinstance(msg.get("content"), str)
      and len(msg["content"]) > 2 * cut_keep
  ]
  if not long_idx:
    return 0
  candidates = long_idx if force else long_idx[:-keep_recent] if len(long_idx) > keep_recent else []
  if not candidates:
    return 0
  # Trim in a coarser batch (75% of stale long tool outputs) so prefix caching
  # stays intact across subsequent turns instead of invalidating every turn.
  batch_size = max(1, len(candidates) // 2) if force else max(1, (len(candidates) * 3) // 4)
  cut = candidates[:batch_size]
  for idx in cut:
    messages[idx]["content"] = (
        messages[idx]["content"][:cut_keep]
        + "\n[... compacted to save context; re-run tool if needed]"
    )
  return len(cut)


async def discover_mcp_tools(session: Any, state: SessionState) -> None:
  """Initializes task MCP servers and registers their tools safely."""
  if not session.mcp_servers:
    return
  for idx, srv in enumerate(session.mcp_servers):
    url = srv.get("url")
    if not isinstance(url, str) or not url:
      continue
    raw_name = str(srv.get("name") or f"srv{idx}")
    safe_srv = TOOL_NAME_SAFE_RE.sub("_", raw_name)[:20]
    mcp = taskbridge.MCPClient(session, url, client="ple-verify")
    try:
      await mcp.initialize()
      tools = await mcp.list_tools()
    except Exception as exc:
      await session.log(f"MCP server {raw_name!r} unavailable: {exc}")
      continue
    for t in tools:
      tname = t["name"]
      alias = TOOL_NAME_SAFE_RE.sub("_", f"mcp__{safe_srv}__{tname}")[:64]
      while alias in state.mcp_registry:
        alias = f"{alias[:60]}_{len(state.mcp_registry)}"
      state.mcp_registry[alias] = (mcp, tname)
      schema = t.get("inputSchema") or {"type": "object", "properties": {}}
      if "type" not in schema:
        schema = {"type": "object", "properties": {}}
      state.mcp_tools.append({
          "type": "function",
          "function": {
              "name": alias,
              "description": (t.get("description") or f"MCP tool {tname}")[:1024],
              "parameters": schema,
          },
      })
    await session.log(f"MCP server {raw_name!r}: registered {len(tools)} tool(s)")


async def run_tool(session: Any, state: SessionState, fn: dict[str, Any]) -> str:
  """Executes one local or MCP tool call and returns a clipped string."""
  name = fn.get("name", "")
  try:
    args = json.loads(fn.get("arguments") or "{}")
    if not isinstance(args, dict):
      raise TypeError("arguments must be a JSON object")
    fn["arguments"] = json.dumps(args, allow_nan=False)
  except (TypeError, ValueError) as exc:
    fn["arguments"] = "{}"
    return f"error: invalid JSON arguments ({exc}); send the call again"
  try:
    if name == "bash":
      result = await session.exec(args["command"])
      return clip(f"exit code {result['exit_code']}\n{result['output']}")
    if name == "read_file":
      data = await session.read_file(args["path"])
      return clip(data.decode("utf-8", "replace"))
    if name == "write_file":
      written = await session.write_file(args["path"], args["content"])
      return f"wrote {written} bytes to {args['path']}"
    if name in state.mcp_registry:
      mcp, remote_name = state.mcp_registry[name]
      out = await mcp.call_tool(remote_name, args)
      return clip(json.dumps(out, ensure_ascii=False, default=str))
    return f"error: unknown tool {name!r}"
  except (taskbridge.TaskError, taskbridge.MCPError, KeyError, ValueError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


async def _call_model(
    state: SessionState,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    wrap_up: bool,
    effort: str | None = None,
) -> tuple[dict[str, Any], str, str, dict[str, int] | None]:
  """Calls the chat-completions endpoint (buffered or streaming).

  Returns `(turn_dict, text_content, finish_reason, usage_dict_or_None)`.
  """
  cfg = state.config
  kwargs: dict[str, Any] = {
      "model": cfg.model,
      "messages": marked(messages, cfg.cache_mark),
      "tools": tools,
      "tool_choice": "none" if wrap_up else "auto",
  }
  if state.use_max_tokens_key:
    kwargs["max_tokens"] = cfg.max_output_tokens
  else:
    kwargs["max_completion_tokens"] = cfg.max_output_tokens
  active_effort = cfg.effort if effort is None else effort
  if active_effort and not state.drop_reasoning_effort:
    kwargs["reasoning_effort"] = active_effort

  if not cfg.use_streaming:
    reply = await state.client.chat.completions.create(**kwargs)
    msg = reply.choices[0].message
    finish = reply.choices[0].finish_reason or "stop"
    turn = msg.model_dump(exclude_none=True)
    usage = None
    if reply.usage:
      details = getattr(reply.usage, "prompt_tokens_details", None)
      usage = {
          "input": reply.usage.prompt_tokens or 0,
          "output": reply.usage.completion_tokens or 0,
          "cached": getattr(details, "cached_tokens", 0) or 0,
      }
    return turn, (msg.content or ""), finish, usage

  # Streaming mode keeps idle proxies alive during long reasoning responses.
  kwargs["stream"] = True
  kwargs["stream_options"] = {"include_usage": True}
  stream = await state.client.chat.completions.create(**kwargs)
  text_parts: list[str] = []
  tc_map: dict[int, dict[str, Any]] = {}
  finish = ""
  usage = None
  async for chunk in stream:
    if getattr(chunk, "usage", None):
      details = getattr(chunk.usage, "prompt_tokens_details", None)
      usage = {
          "input": chunk.usage.prompt_tokens or 0,
          "output": chunk.usage.completion_tokens or 0,
          "cached": getattr(details, "cached_tokens", 0) or 0,
      }
    if not getattr(chunk, "choices", None):
      continue
    choice = chunk.choices[0]
    if getattr(choice, "finish_reason", None):
      finish = choice.finish_reason
    delta = getattr(choice, "delta", None)
    if not delta:
      continue
    if getattr(delta, "content", None):
      text_parts.append(delta.content)
    for tc in getattr(delta, "tool_calls", None) or []:
      idx = tc.index if tc.index is not None else 0
      slot = tc_map.setdefault(
          idx,
          {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
      )
      if tc.id:
        slot["id"] = tc.id
      if getattr(tc, "function", None):
        if tc.function.name:
          slot["function"]["name"] += tc.function.name
        if tc.function.arguments:
          slot["function"]["arguments"] += tc.function.arguments
  if not finish:
    raise RuntimeError("stream ended without finish_reason")
  text = "".join(text_parts)
  turn = {"role": "assistant", "content": text}
  if tc_map:
    turn["tool_calls"] = [tc_map[k] for k in sorted(tc_map)]
  return turn, text, finish, usage


def _is_hard_quota_exhausted(err_text: str) -> bool:
  """Detects unrecoverable per-day/billing 429 limits so we fail fast cleanly."""
  low = err_text.lower()
  if "perday" in low or "requests per day" in low or "daily quota" in low:
    return True
  m = re.search(r"retrydelay['\"]?\s*[:=]\s*['\"]?(\d+)", low)
  if m and int(m.group(1)) > 600:
    return True
  return False


async def _recover(
    session: Any,
    state: SessionState,
    messages: list[dict[str, Any]],
    exc: Exception,
    waits: Any,
    until: float,
) -> bool:
  """Recovers from context overflow, unsupported optional params, or 429/5xx."""
  status = getattr(exc, "status_code", None)
  err_text = str(exc)
  low = err_text.lower()
  if status == 429 and _is_hard_quota_exhausted(err_text):
    await session.log(f"hard daily quota exhausted (skipping retries): {err_text[:200]}")
    return False
  if status == 400:
    if CONTEXT_FULL.search(err_text):
      n = compact_messages(messages, force=True)
      if n:
        await session.log(f"context full (400): compacted {n} tool result(s)")
        return True
      return False
    if (
        not state.drop_reasoning_effort
        and state.config.effort
        and "reasoning_effort" in low
    ):
      state.drop_reasoning_effort = True
      await session.log("endpoint rejected reasoning_effort; retrying without it")
      return True
    if not state.use_max_tokens_key and "max_completion_tokens" in low:
      state.use_max_tokens_key = True
      await session.log(
          "endpoint rejected max_completion_tokens; retrying with max_tokens"
      )
      return True
    return False

  wait = next(waits, None)
  is_network_err = isinstance(exc, (ConnectionError, TimeoutError, OSError)) or (
      type(exc).__name__ in ("APIConnectionError", "APITimeoutError", "APIError")
  )
  is_stream_drop = isinstance(exc, RuntimeError) and "finish_reason" in low
  retryable_status = status in (408, 409, 429) or (
      isinstance(status, int) and status >= 500
  )
  if wait is None or not (
      retryable_status or (status is None and (is_network_err or is_stream_drop))
  ):
    return False
  left = session.time_left()
  if left is not None and left > until:
    wait = min(wait, max(1.0, left - until))
  await session.log(
      f"model call failed ({err_text[:200]}); retrying in {wait:.0f} s"
  )
  await asyncio.sleep(wait)
  return True


async def run_agent(
    session: Any,
    state: SessionState,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    until: float,
    *,
    final: bool = False,
    effort: str | None = None,
) -> tuple[str, int]:
  """Runs one role's tool-calling loop until completion or deadline.

  Returns `(final_text, tool_calls_executed)`.
  """
  nudges, head, waits = 0, "", iter(RETRY_WAITS)
  tool_calls_made = 0
  milestone_sent = False
  cfg = state.config
  while True:
    if _estimate_chars(messages) > cfg.compact_chars:
      cut = compact_messages(messages, force=False)
      if cut:
        await session.log(f"proactive compaction: trimmed {cut} old tool result(s)")

    left = session.time_left()
    turns_left = cfg.max_turns - state.turns_used
    wrap_up = (left is not None and left < until) or turns_left <= 1
    if wrap_up and messages[-1:] != [WRAP_UP]:
      messages.append(dict(WRAP_UP))

    if left is None:
      timeout = None
    elif wrap_up:
      timeout = max(5.0, min(cfg.wrap_up_sec, left))
    else:
      timeout = max(5.0, left - until)

    try:
      turn, content, finish, usage = await asyncio.wait_for(
          _call_model(state, messages, tools, wrap_up, effort=effort),
          timeout,
      )
    except asyncio.TimeoutError:
      if wrap_up:
        return head, tool_calls_made
      continue
    except Exception as exc:
      if await _recover(session, state, messages, exc, waits, until):
        continue
      raise

    state.turns_used += 1
    waits = iter(RETRY_WAITS)
    if usage:
      await session.usage(cfg.model, usage["input"], usage["output"], usage["cached"])

    cut = finish == "length"
    text = head + content
    if final and text:
      session.final_message = text

    tcalls = turn.get("tool_calls") or []
    if wrap_up or not tcalls:
      turn.pop("tool_calls", None)
      if content:
        messages.append(turn)
      if wrap_up or (content and not cut) or nudges == MAX_NUDGES:
        return text, tool_calls_made
      nudges, head = nudges + 1, text
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue exactly where it stopped."
              if cut
              else "Continue, and finish with your answer."
          ),
      })
      continue

    nudges, head = 0, ""
    messages.append(turn)
    for call in tcalls:
      fn = call["function"]
      await session.log(f"{fn.get('name')} {str(fn.get('arguments', ''))[:200]}")
      result = await run_tool(session, state, fn)
      tool_calls_made += 1
      messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": result}
      )

    if left is not None:
      mins = max(0, int(((session.time_left() or 0) - until) // 60))
      turns_rem = max(0, cfg.max_turns - state.turns_used)
      messages[-1]["content"] += f"\n[{mins} min | {turns_rem} turns left]"
    if (
        final
        and not milestone_sent
        and state.turns_used >= max(3, cfg.max_turns // 2)
        and not wrap_up
    ):
      milestone_sent = True
      messages[-1]["content"] += (
          "\n[MILESTONE: >=50% of turn budget used. Edit scripts in place and"
          " write complete deliverables to the EXACT required output path now,"
          " then refine and verify.]"
      )


def _conversation(system: str, session: Any, prompt: str, checklist: str) -> list[dict[str, Any]]:
  return [
      {
          "role": "system",
          "content": system.format(workdir=session.workdir, checklist=checklist),
      },
      {"role": "user", "content": prompt},
  ]


async def inject_container_tools(session: Any) -> bool:
  """Writes `/tmp/ple_tools.py` inside the task container (never touches deliverables)."""
  try:
    await session.write_file(
        container_tools.CONTAINER_TOOL_PATH, container_tools.HELPER_SCRIPT
    )
    await session.log(f"injected {container_tools.CONTAINER_TOOL_PATH}")
    return True
  except Exception as exc:
    await session.log(f"container_tools injection skipped: {exc}")
    return False


async def run_env_probe(session: Any, instruction: str = "") -> str:
  """Runs the zero-token read-only container environment snapshot."""
  cmd = domain_checks.build_env_probe_command(session.workdir, instruction)
  try:
    result = await session.exec(cmd, timeout_sec=30)
  except Exception as exc:
    await session.log(f"env_probe skipped: {exc}")
    return ""
  out = clip((result.get("output") or "").strip(), limit=6_000)
  await session.log(f"env_probe: {len(out)} chars")
  return out


async def run_preflight(session: Any, instruction: str) -> dict[str, Any]:
  """Runs the zero-token read-only deliverable audit inside the container."""
  hints = domain_checks.extract_path_hints(instruction, session.workdir)
  expected = domain_checks.extract_deliverable_paths(instruction)
  cmd = domain_checks.build_preflight_command(hints, expected)
  try:
    result = await session.exec(cmd, timeout_sec=60)
  except Exception as exc:
    return {
        "files_checked": 0,
        "critical": [],
        "warnings": [f"preflight exec error: {exc}"],
        "summary": [],
    }
  report = domain_checks.parse_preflight_output(result.get("output", ""))
  await session.log(
      f"preflight: files={report['files_checked']}"
      f" critical={len(report['critical'])}"
      f" warnings={len(report['warnings'])}"
  )
  return report


def _format_preflight(report: dict[str, Any] | None) -> str:
  if not report:
    return "(preflight audit disabled)"
  return clip(json.dumps(report, indent=2), limit=8_000)


def _is_explicit_pass(verdict: str) -> bool:
  """Only an explicit PASS passes; empty/truncated replies do NOT pass."""
  cleaned = verdict.strip("*_. \r\n\t").upper()
  return cleaned == "PASS"


def _make_client(cfg: Config) -> Any:
  import openai

  return openai.AsyncOpenAI(
      max_retries=cfg.sdk_max_retries, timeout=cfg.call_timeout_sec
  )


def _is_transient_outage(exc: Exception) -> bool:
  status = getattr(exc, "status_code", None)
  if isinstance(status, int) and (status in (408, 409, 429) or status >= 500):
    return True
  return isinstance(exc, (ConnectionError, TimeoutError, OSError)) or (
      type(exc).__name__ in ("APIConnectionError", "APITimeoutError")
  )


async def solve(
    session: Any,
    *,
    client: Any | None = None,
    config: Config | None = None,
) -> str:
  """Runs the full PLE-Verify pipeline for a single task session."""
  cfg = config or load_config()
  state = SessionState(config=cfg, client=client or _make_client(cfg))
  await discover_mcp_tools(session, state)

  total = session.time_left()
  effective_wrap_up = (
      cfg.wrap_up_sec if total is None else min(cfg.wrap_up_sec, max(15.0, total * 0.15))
  )
  task = session.instruction
  checklist = domain_checks.build_checklist(task)
  worker_tools = BASE_TOOLS + state.mcp_tools
  read_only_tools = BASE_READ_ONLY + state.mcp_tools

  def until(share: float) -> float:
    return 0.0 if total is None else total * share

  def has_time(wrap_up: float) -> bool:
    left = session.time_left()
    turns_ok = (cfg.max_turns - state.turns_used) >= 3
    min_sec = MIN_STEP_SEC if total is None or total >= 1200 else max(10.0, total * 0.05)
    time_ok = left is None or (left - wrap_up) >= min_sec
    return turns_ok and time_ok

  # 0. Optional zero-token Environment Probe + reusable CLI toolkit in /tmp
  tools_ready = (
      await inject_container_tools(session) if cfg.enable_container_tools else False
  )
  tools_block = (
      f"\n\n## Pre-Installed Container Helper\n{container_tools.install_note()}"
      if tools_ready
      else ""
  )
  env_snapshot = await run_env_probe(session, task) if cfg.enable_env_probe else ""
  env_block = (
      f"\n\n## Container Environment Snapshot\n```json\n{env_snapshot}\n```"
      if env_snapshot
      else ""
  ) + tools_block

  # 1. Optional Planner (read-only exploration + hard-constraint mapping)
  plan = ""
  if cfg.enable_planner and has_time(until(1.0 - PLAN_SHARE)):
    plan, _ = await run_agent(
        session,
        state,
        _conversation(PLANNER_PROMPT, session, task + env_block, checklist),
        read_only_tools,
        until(1.0 - PLAN_SHARE),
        effort=cfg.planner_effort,
    )
    await session.log(f"plan: {plan[:1000]}")

  # 2. Worker (executes the task and creates deliverables)
  worker_prompt = f"{task}{env_block}\n\n## Plan\n{plan}" if plan else task + env_block
  work = _conversation(WORKER_PROMPT, session, worker_prompt, checklist)
  worker_until = until(CHECK_SHARE) if cfg.enable_verifier else effective_wrap_up
  summary, _ = await run_agent(
      session,
      state,
      work,
      worker_tools,
      worker_until,
      final=True,
      effort=cfg.worker_effort,
  )

  # 3. Preflight Audit -> Independent Verifier -> Targeted Fix Loop
  if not cfg.enable_verifier:
    return (
      summary
      or session.final_message
      or f"Completed engineering workflow under {session.workdir}."
  )

  for round_idx in range(cfg.max_fix_rounds):
    verifier_until = until(CHECK_SHARE / (2 ** (round_idx + 1)))
    if not has_time(verifier_until):
      break

    preflight = await run_preflight(session, task) if cfg.enable_preflight else None
    critical = (preflight or {}).get("critical", [])

    review_prompt = (
        f"## Task\n{task}\n\n"
        + (f"## Plan\n{plan}\n\n" if plan else "")
        + f"## Automated Preflight Audit\n{_format_preflight(preflight)}\n\n"
        + f"## Engineer's Summary\n{summary}"
    )
    try:
      verdict, v_tools = await run_agent(
          session,
          state,
          _conversation(VERIFIER_PROMPT, session, review_prompt, checklist),
          read_only_tools,
          verifier_until,
          effort=cfg.verifier_effort,
      )
    except Exception as exc:
      if (summary or session.final_message) and _is_transient_outage(exc):
        await session.log(
            f"verifier stopped by outage ({exc}); keeping completed worker summary"
        )
        break
      raise
    await session.log(f"verifier r{round_idx + 1} (tools={v_tools}): {verdict[:1000]}")

    explicit_pass = _is_explicit_pass(verdict)
    # Never silently pass on empty output or when critical preflight bugs remain.
    if explicit_pass and not critical and v_tools > 0:
      break

    if not has_time(effective_wrap_up):
      break

    gap_parts: list[str] = []
    if critical:
      gap_parts.append(
          "Automated preflight audit found CRITICAL issues:\n"
          + "\n".join(f"- {c}" for c in critical)
      )
    if verdict.strip() and not explicit_pass:
      gap_parts.append(f"Reviewer gaps:\n{verdict}")
    elif not verdict.strip():
      gap_parts.append(
          "Reviewer returned an empty reply; re-check every deliverable path,"
          " format, calculation, and hard constraint directly before replying."
      )
    elif explicit_pass and v_tools == 0:
      gap_parts.append(
          "Reviewer did not open any deliverable files; verify every required"
          " output file exists, is valid, and matches recomputed numbers."
      )

    if not gap_parts:
      break

    work.append({
        "role": "user",
        "content": (
            "Checks found the following issues before submission:\n\n"
            + "\n\n".join(gap_parts)
            + "\n\nFix every real issue, re-run verification checks, and reply"
            " with your updated summary."
        ),
    })
    fix_until = (
        effective_wrap_up if round_idx == cfg.max_fix_rounds - 1 else verifier_until
    )
    try:
      new_summary, _ = await run_agent(
          session,
          state,
          work,
          worker_tools,
          fix_until,
          final=True,
          effort=cfg.worker_effort,
      )
      summary = new_summary or summary
    except Exception as exc:
      if (summary or session.final_message) and _is_transient_outage(exc):
        await session.log(
            f"fix round stopped by outage ({exc}); keeping prior completed summary"
        )
        break
      raise

  # Final zero-LLM-cost preflight safety gate so the last fix round never
  # introduces a silent regression (e.g. duplicate IFC IDs, bad syntax, wrong path).
  if cfg.enable_preflight and has_time(effective_wrap_up):
    final_pf = await run_preflight(session, task)
    final_crit = final_pf.get("critical", [])
    if final_crit:
      await session.log(f"post-fix preflight caught {len(final_crit)} critical issue(s)")
      work.append({
          "role": "user",
          "content": (
              "FINAL automated preflight after your last edit caught CRITICAL"
              " issues that would break grading:\n"
              + "\n".join(f"- {c}" for c in final_crit)
              + "\n\nFix ONLY these critical issues right now, re-verify, and"
              " reply with your short updated summary."
          ),
      })
      try:
        new_summary, _ = await run_agent(
            session,
            state,
            work,
            worker_tools,
            effective_wrap_up,
            final=True,
            effort=cfg.worker_effort,
        )
        summary = new_summary or summary
      except Exception as exc:
        if (summary or session.final_message) and _is_transient_outage(exc):
          await session.log(
              f"post-fix stopped by outage ({exc}); keeping prior completed summary"
          )
        else:
          raise

  return (
      summary
      or session.final_message
      or f"Completed engineering workflow under {session.workdir}."
  )
