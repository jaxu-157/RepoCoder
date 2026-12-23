from dataclasses import dataclass
from pathlib import Path
from app.security.external_files import ExternalFileGrant


@dataclass(frozen=True)
class WorkspaceContext:
    root: Path
    max_model_calls: int = 10
    objective: str = ""
    permission_mode: str = "ask"
    task_id: int | None = None
    external_files: tuple[ExternalFileGrant, ...] = ()
    mcp_tools: tuple = ()
    mcp_policies: dict[str, dict] | None = None
    mcp_fingerprint: str = ""
    mcp_unavailable: tuple[str, ...] = ()
    run_id: int | None = None
    agent_id: int | None = None
    sandbox_scope: str = ""
    readonly: bool = False
    initial_calls: int = 0
    thread_history: tuple = ()
    agent_profile: str = "general"
