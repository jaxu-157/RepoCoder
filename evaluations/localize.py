"""Read-only file localization on a fixed convenience sample, no model calls."""

import io
import os
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import httpx

from app.agent.context.index import CODE, DOCS
from app.agent.context.retrieval import search
from app.persistence import db
from app.persistence.local import allowed

REVISION = "c44cf3b74e07ca642cec841b471a9939907c12a7"
ROWS = (0, 1, 5, 7, 13, 17, 25, 26, 32, 42)
DATA = (
    "https://datasets-server.huggingface.co/rows?dataset=czlll%2FLoc-Bench_V1"
    "&config=default&split=test&offset=0&length=60"
)


def sources(http, repo, sha, root):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(
        "[a-f0-9]{40}", sha
    ):
        raise ValueError("Invalid source revision")
    buf = io.BytesIO()
    with http.stream(
        "GET", f"https://codeload.github.com/{repo}/zip/{sha}"
    ) as response:
        response.raise_for_status()
        for block in response.iter_bytes():
            buf.write(block)
            if buf.tell() > 50_000_000:
                raise ValueError("Archive too large")
    size = count = 0
    with ZipFile(buf) as archive:
        for entry in archive.infolist():
            name = entry.filename.partition("/")[2]
            rel = PurePosixPath(name)
            if (
                entry.is_dir()
                or rel.suffix.lower() not in CODE | DOCS
                or "\\" in name
                or not allowed(name)
                or rel.is_absolute()
                or any(
                    Path(s).is_reserved() or s.endswith((" ", ".")) for s in rel.parts
                )
            ):
                continue
            dest = root / rel
            if not dest.resolve().is_relative_to(root) or dest.exists():
                raise ValueError("Invalid or conflicting archive path")
            size += entry.file_size
            count += 1
            if count > 20000 or size > 100_000_000 or entry.file_size > 10_000_000:
                raise ValueError("Source tree too large")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(entry))
    if not count:
        raise ValueError("Empty repository")


def run():
    with (
        httpx.Client(timeout=35) as http,
        patch.dict(os.environ, REPOCODER_VECTOR="local"),
    ):
        response = http.get(DATA)
        response.raise_for_status()
        if response.headers.get("x-revision") != REVISION:
            raise ValueError("Loc-Bench_V1 revision mismatch")
        cases = {v["row_idx"]: v["row"] for v in response.json()["rows"]}
        for idx in ROWS:
            case = cases[idx]
            report = {
                "id": case["instance_id"],
                "row": idx,
                "base": case["base_commit"],
            }
            try:
                with TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve() / "repo"
                    root.mkdir()
                    sources(http, case["repo"], report["base"], root)
                    with patch.object(db, "DB_PATH", root.parent / "eval.db"):
                        result = search(root, case["problem_statement"], limit=12)
                    ranked = list(dict.fromkeys(h["path"] for h in result["results"]))[
                        :5
                    ]
                    gold = set(
                        re.findall(r"^--- a/(.+?)\r?$", case["patch"], re.MULTILINE)
                    )
                    if not gold:
                        raise ValueError("Missing reference paths")
                    hits = gold.intersection(ranked)
                    report.update(
                        status="hit" if hits else "miss",
                        top5=ranked,
                        gold=sorted(gold),
                        recall=len(hits) / len(gold),
                        limited=result["limited"],
                        channels=result["channels"],
                        milliseconds=result["latency_ms"],
                    )
            except Exception as error:  # noqa: BLE001 - preserve all sampled IDs even if a download fails
                report.update(status="error", error=type(error).__name__)
                if isinstance(error, httpx.HTTPStatusError):
                    report["http_status"] = error.response.status_code
            yield report
