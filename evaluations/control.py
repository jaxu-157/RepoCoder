"""A deliberately flawed patch proves that the hidden verifier can reject it."""

from pathlib import Path
from tempfile import TemporaryDirectory

from .cases import CASES
from .coding import grade, tests, write


def check():
    case = CASES[0]
    with TemporaryDirectory() as folder:
        base = Path(folder).resolve()
        work = base / "repo"
        write(work, case.files)
        # Deliberate bug: equal amounts can belong to distinct transactions.
        report = work / "report.py"
        report.write_text(
            report.read_text(encoding="utf8").replace(
                "sum(row['cents'] for row in settled(rows))",
                "sum({row['cents'] for row in settled(rows)})",
            ),
            encoding="utf8",
        )
        public = tests(work, "test_public")
        verdict = grade(case, work, base / "verifier")
        detected = (
            public.returncode == 0
            and "Ran 2 tests" in public.stderr
            and verdict.get("exit_code") == 1
            and "FAIL: test_equal_values" in verdict.get("verifier", "")
        )
        yield {
            "id": "amount-instead-of-id",
            "status": "passed" if detected else "failed",
            "public_log": public.stderr,
            "candidate": verdict,
        }
