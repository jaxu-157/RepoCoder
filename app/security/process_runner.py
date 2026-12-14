import subprocess
from pathlib import Path
from app.security.sandbox.windows import run_sandboxed_process


def run_process(
    argv: list[str],
    cwd: Path,
    timeout: int,
    input_text: str | None = None,
    readable_paths: tuple[Path, ...] = (),
    *, readonly: bool = False,
) -> subprocess.CompletedProcess[str]:
    return run_sandboxed_process(
        argv=argv,
        cwd=cwd,
        timeout=timeout,
        input_text=input_text,
        readable_paths=readable_paths, readonly=readonly,
    )
