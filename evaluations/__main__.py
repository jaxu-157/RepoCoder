"""python -m evaluations [--live] [--localize] [--out PATH]"""

import argparse
import json
import os
import platform
import time
import unittest
from pathlib import Path

CHECKS = {
    **{name:"test_execution_policy.Policies.test_"+name for name in
       ("recovery","source","replay_scope","read_only_repair","tab","skill","workflow_experience","web_document","citation_phases","old_views_only","discovery","sharing")},
    "self-test-repair": "test_selftest.SelfTestFlow.test_real_failure_fix_and_freshness",
    "stale-evidence": "test_harness.HarnessTests.test_assertions_require_fresh_results_and_actual_targets",
    "loop-control": "test_harness.HarnessTests.test_real_graph_pauses_fourth_failed_read_but_accepts_an_alternative",
    "interrupted-write": "test_harness.HarnessTests.test_interrupted_write_needs_readback",
    "resume": "test_model_profiles.ModelProfiles.test_actual_agent_reopens_checkpoint_after_tool_and_pause",
    "context-compaction": "test_context_window.ContextWindowTests.test_full_request_over_budget_triggers_another_compaction",
    "undo-conflict": "test_workspace_knowledge.WorkspaceKnowledgeTests.test_real_turn_and_ui_undo_protect_local_edits",
    "browser-evidence": "test_harness.HarnessTests.test_failed_navigation_cycle_and_healthy_todomvc",
}


def replay():
    for name, key in CHECKS.items():
        test = "tests." + key
        suite = unittest.defaultTestLoader.loadTestsFromName(test)
        result = unittest.TestResult()
        suite.run(result)
        passed = result.wasSuccessful() and result.testsRun == 1 and not result.skipped
        info = {"id": name, "test": test, "status": "passed" if passed else "failed"}
        if not passed:
            info["reason"] = "See python -m unittest " + test
        yield info


def summarize(group, cases):
    summary = {
        "recorded": len(cases),
        "errors": sum(r["status"] == "error" for r in cases),
    }
    if group == "localization":
        scored = [r for r in cases if "recall" in r]
        summary.update(
            scored=len(scored),
            hits=sum(r["status"] == "hit" for r in scored),
            mean_recall=sum(r["recall"] for r in scored) / len(scored)
            if scored
            else None,
        )
    else:
        summary["passed"] = sum(r["status"] == "passed" for r in cases)
    if group == "live":
        calls = [c for r in cases for c in r.get("usage", [])]
        summary["requests"] = len(calls)
        for key in ("input_tokens", "output_tokens", "cached_tokens"):
            summary[key] = (
                sum(c[key] for c in calls)
                if calls and all(c.get(key) is not None for c in calls)
                else None
            )
    return summary


def save(folder, group, cases, expected, **meta):
    records = []
    for row in cases:
        records.append(row)
        print(group, row["id"], row["status"], row.get("error", ""), flush=True)
        report = {
            "suite": group,
            "python": platform.python_version(),
            "platform": platform.system(),
            "expected": expected,
            **meta,
            "summary": summarize(group, records),
            "cases": records,
        }
        (folder / (group + ".json")).write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
        )
    print(summarize(group, records))
    return len(records) == expected and all(
        r["status"] not in ("failed", "error") for r in records
    )


def main():
    parser = argparse.ArgumentParser(description="RepoCoder capability smoke checks")
    parser.add_argument(
        "--control",
        action="store_true",
        help="verify rejection of a known bad patch without an API call",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="two billable DeepSeek tasks (up to 12 requests)",
    )
    parser.add_argument(
        "--localize",
        action="store_true",
        help="fetch public Loc-Bench rows and repository archives",
    )
    parser.add_argument(
        "--out", type=Path, default=Path("eval-runs") / time.strftime("%Y%m%d-%H%M%S")
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    print("Results:", args.out, flush=True)
    ok = True
    if not args.localize and not args.live and not args.control:
        ok = save(args.out, "offline", replay(), len(CHECKS))
    if args.control:
        from .control import check

        ok = save(args.out, "control", check(), 1)
    if args.live:
        from .cases import CASES
        from .coding import CALLS, run

        ok = (
            save(
                args.out,
                "live",
                run(CASES),
                len(CASES),
                max_calls=CALLS,
                output_limit=512,
            )
            and ok
        )
    if args.localize:
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
        from .localize import REVISION, ROWS
        from .localize import run as localize

        ok = (
            save(
                args.out,
                "localization",
                localize(),
                len(ROWS),
                dataset="czlll/Loc-Bench_V1",
                revision=REVISION,
            )
            and ok
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
