"""Structured per-stage verification ledger for long-horizon incremental review."""
from __future__ import annotations

import re
from pathlib import Path

from app.agent.context.artifacts import version
from app.agent.workflow.evidence import COMMANDS, JOB_READS, READS, WRITES, observe
from app.agent.workflow.selftest import kind, nonempty
from app.agent.workflow.verification import (
    BASELINE_TEST_CRITERION,
    CONTROL,
    DOC_ONLY_EXTS,
    DOC_ONLY_PREFIXES,
)

HISTORICAL_STAGE = re.compile(
    r"克隆|环境|调研|阅读|分析|摸底|基线|原有|改动前|修改前|"
    r"\b(?:clone|setup|env|environment|inspect|research|baseline)\b",
    re.I,
)
SUMMARY_LINE = re.compile(
    r"(?:\d+\s+passed|\d+\s+failed|All checks passed|Success:\s+no issues found|"
    r"OK\b|Ran\s+\d+\s+tests?|Tests?:\s+\d+)",
    re.I,
)
MAX_LEDGER_ENTRIES = 24


def _is_doc_path(raw: str) -> bool:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
    suffix = ("." + name.rsplit(".", 1)[1]) if "." in name else ""
    return suffix in DOC_ONLY_EXTS or name.startswith(DOC_ONLY_PREFIXES)


def _is_test_path(raw: str) -> bool:
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _command_summary(record: dict, obs) -> dict | None:
    argv = record.get("arguments", {}).get("argv")
    if not isinstance(argv, list) or not argv:
        return None
    cmd = " ".join(map(str, argv))[:180]
    runner = kind(argv)
    highlights = [
        line.strip()[:160]
        for line in (obs.text or "").splitlines()
        if SUMMARY_LINE.search(line)
    ]
    return {
        "tool_call_id": record["tool_call_id"],
        "command": cmd,
        "runner": runner or "command",
        "outcome": obs.outcome,
        "summary": highlights[-2:] if highlights else ([(obs.text or "").splitlines()[-1][:160]] if obs.text else []),
    }


def _extract_test_functions(root: Path, rel_paths: list[str]) -> list[str]:
    if not root or not root.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for rel in rel_paths:
        if not _is_test_path(rel):
            continue
        target = (root / rel).resolve()
        if not target.is_file() or not target.is_relative_to(root.resolve()):
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.lstrip()
            if stripped.startswith(("def test_", "async def test_")):
                name = stripped.split("(", 1)[0].replace("async def ", "").replace("def ", "").strip()
                label = f"{rel}::{name}"
                if label not in seen:
                    seen.add(label)
                    found.append(label)
                    if len(found) >= 80:
                        return found
    return found


def build_stage_entry(step: dict, stage_records: list[dict], all_records: list[dict], root: Path | None) -> dict:
    """Capture compact, durable verification evidence for a newly completed stage."""
    step_name = step.get("step", "")
    is_historical = bool(
        BASELINE_TEST_CRITERION.search(step_name) or HISTORICAL_STAGE.search(step_name)
    )

    priority_ids: list[str] = []
    other_ids: list[str] = []
    commands: list[dict] = []
    files_touched: list[str] = []
    files_read: list[str] = []

    # Map job_id -> starting command record for job reads
    job_starts: dict[int, dict] = {}
    for rec in all_records:
        if rec["tool_name"] in COMMANDS:
            obs = observe(rec)
            if obs.job_id is not None:
                job_starts[obs.job_id] = rec

    for rec in stage_records:
        name = rec["tool_name"]
        if name in CONTROL or rec["status"] != "success":
            continue
        obs = observe(rec)
        cid = rec["tool_call_id"]

        if name in COMMANDS | JOB_READS:
            src_rec = job_starts.get(obs.job_id, rec) if name in JOB_READS and obs.job_id is not None else rec
            if obs.outcome == "completed":
                summary = _command_summary(src_rec, obs)
                if summary:
                    summary["tool_call_id"] = cid
                    commands.append(summary)
                priority_ids.append(cid)
            else:
                other_ids.append(cid)
        elif name in WRITES:
            for p in obs.paths:
                if p not in files_touched:
                    files_touched.append(p)
            priority_ids.append(cid)
        elif name in READS:
            for p in obs.paths:
                if p not in files_read:
                    files_read.append(p)
            other_ids.append(cid)
        else:
            other_ids.append(cid)

    # Keep up to 8 most relevant tool_call_ids (prioritizing tests/commands and writes)
    tool_call_ids = list(dict.fromkeys([*priority_ids[-6:], *other_ids[-2:]]))[:8]

    # Snapshot hashes of non-doc code/test files touched in this stage for incremental invalidation
    file_hashes: dict[str, str] = {}
    if root and root.is_dir():
        for p in files_touched:
            if not _is_doc_path(p):
                ver = version(root, p)
                if ver:
                    file_hashes[p] = ver

    test_functions = _extract_test_functions(root, files_touched) if root else []

    return {
        "step": step_name,
        "evidence_note": str(step.get("evidence", ""))[:400],
        "is_historical": is_historical,
        "tool_call_ids": tool_call_ids,
        "commands": commands[-4:],
        "files_touched": files_touched[:20],
        "files_read": files_read[:10],
        "file_hashes": file_hashes,
        "test_functions": test_functions,
    }


def upsert_stage_entries(
    existing: list[dict],
    newly_completed: list[dict],
    stage_records: list[dict],
    all_records: list[dict],
    root: Path | None,
) -> list[dict]:
    """Append or update ledger entries for newly completed plan steps."""
    entries = [dict(e) for e in (existing or []) if isinstance(e, dict) and e.get("step")]
    by_step = {e["step"]: i for i, e in enumerate(entries)}
    for step in newly_completed:
        entry = build_stage_entry(step, stage_records, all_records, root)
        if entry["step"] in by_step:
            entries[by_step[entry["step"]]] = entry
        else:
            by_step[entry["step"]] = len(entries)
            entries.append(entry)
    return entries[-MAX_LEDGER_ENTRIES:]


def evaluate_ledger(
    entries: list[dict],
    root: Path | None,
    version_cache: dict[str, str | None] | None = None,
) -> list[dict]:
    """Evaluate which verified stage entries are still valid vs invalidated by later code edits."""
    cache = version_cache if version_cache is not None else {}
    evaluated: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict) or not entry.get("step"):
            continue
        is_hist = bool(entry.get("is_historical"))
        invalidated_by: list[str] = []
        if not is_hist and root and root.is_dir():
            for rel, saved_ver in (entry.get("file_hashes") or {}).items():
                if not saved_ver or _is_doc_path(rel):
                    continue
                if rel not in cache:
                    cache[rel] = version(root, rel)
                if cache[rel] != saved_ver:
                    invalidated_by.append(rel)
        status = "valid" if not invalidated_by else "needs_recheck"
        item = {
            "step": entry["step"],
            "status": status,
            "is_historical": is_hist,
            "evidence_note": entry.get("evidence_note", ""),
            "tool_call_ids": list(entry.get("tool_call_ids", [])),
            "commands": entry.get("commands", []),
            "files_touched": entry.get("files_touched", []),
        }
        if entry.get("test_functions"):
            item["test_functions"] = entry["test_functions"]
        if invalidated_by:
            item["invalidated_by"] = invalidated_by
        evaluated.append(item)
    return evaluated
