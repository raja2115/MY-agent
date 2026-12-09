"""Autonomous AI bug-fixing, verification, and Git safety-branch pipeline."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, Field

logger = logging.getLogger("auto_fix_agent.agent")

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_FIX_ATTEMPTS = 3
VERIFY_TIMEOUT_SECONDS = 120
RESTART_TIMEOUT_SECONDS = 60
OPENROUTER_TIMEOUT_SECONDS = 90
MAX_CONTEXT_CHARS = 60_000
MAX_TREE_ENTRIES = 250

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "env",
        ".pytest_cache",
        ".mypy_cache",
        ".next",
        "dist",
        "build",
    }
)

COMMON_ENTRYPOINTS = (
    "app.py",
    "main.py",
    "server.py",
    "wsgi.py",
    "asgi.py",
    "index.js",
    "server.js",
    "app.js",
    "src/index.ts",
    "src/index.tsx",
    "src/App.tsx",
    "src/App.jsx",
    "src/main.py",
    "requirements.txt",
    "package.json",
)


class SiteConfig(BaseModel):
    """Configuration entry for a single managed website in sites.json."""

    site_id: str
    site_name: str
    repo_path: str = ""
    main_branch: str = "main"
    live_url: str
    log_file_path: str | None = None
    verify_command: str = ""
    restart_command: str | None = None
    allowed_extensions: list[str] = Field(
        default_factory=lambda: [".py", ".html", ".js", ".css", ".jsx", ".ts", ".tsx"]
    )
    auto_merge: bool = False
    github_repo: str = ""
    auto_push: bool = False
    connected_at: str = ""
    enabled: bool = True


class BugReport(BaseModel):
    """Normalized bug report submitted by webhook or background watcher."""

    site_id: str
    error_type: str
    error_message: str
    stack_trace: str = ""
    url: str = ""
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


@dataclass
class Settings:
    """Runtime settings loaded from .env."""

    openrouter_api_key: str
    openrouter_primary_model: str
    openrouter_fallback_model: str
    agent_webhook_secret: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    notify_email: str
    agent_host: str = "0.0.0.0"
    agent_port: int = 8000
    watcher_interval_seconds: int = 60
    dedup_cooldown_seconds: int = 1800
    auto_merge_to_main: bool = False
    auto_push_to_github: bool = False
    github_token: str = ""
    log_level: str = "INFO"
    admin_username: str = "admin"
    admin_password: str = "Ignis@04"
    admin_session_secret: str = ""
    using_default_admin_password: bool = False


@dataclass
class FixResult:
    """Outcome of processing a single bug report through the verification pipeline."""

    status: Literal["FIXED_AND_VERIFIED", "NEEDS_MANUAL_REVIEW"]
    site_id: str
    site_name: str
    timestamp: str
    error_type: str
    error_message: str
    stack_trace: str
    url: str
    branch_name: str = ""
    commit_sha: str = ""
    merged_to_main: bool = False
    pushed_to_github: bool = False
    push_output: str = ""
    pr_url_hint: str = ""
    restart_output: str = ""
    root_cause: str = ""
    fix_summary: str = ""
    modified_files: list[str] = field(default_factory=list)
    git_diff: str = ""
    verify_command: str = ""
    verify_output: str = ""
    attempts_used: int = 0
    fix_attempted: bool = False
    patch_applied: bool = False
    target_files: list[str] = field(default_factory=list)
    execution_trace: list[dict[str, Any]] = field(default_factory=list)
    model_used: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    notes: str = ""


def load_settings(env_path: str | Path | None = None) -> Settings:
    """Load configuration secrets from .env using python-dotenv."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    raw_admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    using_default_pw = not raw_admin_password
    resolved_admin_password = raw_admin_password or "Ignis@04"
    webhook_secret = os.getenv("AGENT_WEBHOOK_SECRET", "").strip()
    session_secret = (
        os.getenv("ADMIN_SESSION_SECRET", "").strip()
        or webhook_secret
        or hashlib.sha256(f"ignis::{resolved_admin_password}".encode("utf-8")).hexdigest()
    )

    return Settings(
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        openrouter_primary_model=os.getenv(
            "OPENROUTER_PRIMARY_MODEL", "anthropic/claude-sonnet-4"
        ).strip(),
        openrouter_fallback_model=os.getenv(
            "OPENROUTER_FALLBACK_MODEL", "google/gemini-2.5-pro"
        ).strip(),
        agent_webhook_secret=webhook_secret,
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=int(os.getenv("SMTP_PORT", "587")),
        smtp_user=os.getenv("SMTP_USER", "").strip(),
        smtp_pass=os.getenv("SMTP_PASS", "").strip(),
        notify_email=os.getenv("NOTIFY_EMAIL", "").strip(),
        agent_host=os.getenv("AGENT_HOST", "0.0.0.0").strip(),
        agent_port=int(os.getenv("AGENT_PORT", "8000")),
        watcher_interval_seconds=int(os.getenv("WATCHER_INTERVAL_SECONDS", "60")),
        dedup_cooldown_seconds=int(os.getenv("DEDUP_COOLDOWN_SECONDS", "1800")),
        auto_merge_to_main=os.getenv("AUTO_MERGE_TO_MAIN", "false").strip().lower()
        in {"1", "true", "yes", "on"},
        auto_push_to_github=os.getenv("AUTO_PUSH_TO_GITHUB", "false").strip().lower()
        in {"1", "true", "yes", "on"},
        github_token=os.getenv("GITHUB_TOKEN", "").strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        admin_username=os.getenv("ADMIN_USERNAME", "admin").strip() or "admin",
        admin_password=resolved_admin_password,
        admin_session_secret=session_secret,
        using_default_admin_password=using_default_pw,
    )


DEFAULT_SITES_PATH = Path(__file__).resolve().parent / "sites.json"


def load_sites_config(sites_path: str | Path = DEFAULT_SITES_PATH) -> dict[str, SiteConfig]:
    """Load and validate site definitions from sites.json keyed by site_id."""
    path = Path(sites_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("sites.json must contain a JSON array of site objects.")
    sites: dict[str, SiteConfig] = {}
    for item in raw:
        site = SiteConfig.model_validate(item)
        if site.site_id in sites:
            raise ValueError(f"Duplicate site_id found in sites.json: {site.site_id}")
        sites[site.site_id] = site
    return sites


def save_sites_config(
    sites: dict[str, SiteConfig], sites_path: str | Path = DEFAULT_SITES_PATH
) -> None:
    """Persist site definitions cleanly back to sites.json."""
    path = Path(sites_path)
    serialized = [site.model_dump() for site in sites.values()]
    path.write_text(json.dumps(serialized, indent=2) + "\n", encoding="utf-8")


def extract_top_stack_frame(stack_trace: str) -> str:
    """Extract the first meaningful stack frame from a Python or JS stack trace."""
    if not stack_trace:
        return ""
    lines = [line.strip() for line in stack_trace.splitlines() if line.strip()]
    py_matches = re.findall(r'File "([^"]+)", line (\d+)(?:, in ([^\n]+))?', stack_trace)
    if py_matches:
        # Use the innermost frame (last in Python traceback) for exact crash location
        file_path, line_no, func_name = py_matches[-1]
        return f"{Path(file_path).name}:{line_no}:{func_name}".strip(":")

    for line in lines:
        if line.startswith("at ") or re.search(r":\d+(?::\d+)?\)?$", line):
            return line
    return lines[0]


def compute_error_hash(
    site_id: str, error_message: str, stack_trace: str, error_type: str = ""
) -> str:
    """Compute a deterministic deduplication hash from site_id, type, message, and top frame."""
    top_frame = extract_top_stack_frame(stack_trace)
    normalized_msg = re.sub(r"\s+", " ", error_message.strip())
    normalized_type = error_type.strip().lower()
    payload = f"{site_id.strip()}::{normalized_type}::{normalized_msg}::{top_frame}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_env_file(path: Path) -> bool:
    """Return True if path refers to a .env or sensitive credential/key file."""
    name = path.name.lower()
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    if name in {"credentials.json", ".npmrc", ".pypirc", "id_rsa", "id_ed25519"}:
        return True
    if name.startswith("secrets.") or name.endswith((".pem", ".key", ".p12", ".pfx")):
        return True
    return False


def _is_excluded_path(rel_path: Path) -> bool:
    """Return True if any path segment is excluded or if it is a .env file."""
    if _is_env_file(rel_path):
        return True
    return any(part in EXCLUDED_DIRS for part in rel_path.parts)


def _run_subprocess(
    command: str | list[str],
    cwd: Path,
    timeout: int,
    shell: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess with UTF-8 output capture and safe error decoding."""
    return subprocess.run(
        command,
        cwd=str(cwd),
        shell=shell,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _run_git(repo_path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a git CLI command inside repo_path."""
    return _run_subprocess(["git", *args], cwd=repo_path, timeout=30, shell=False)


def get_live_git_branch(
    repo_path_str: str, fallback_branch: str = "main"
) -> dict[str, str]:
    """Return the active Git branch and short commit SHA for a site's repo_path."""
    if not repo_path_str or not repo_path_str.strip():
        return {"branch": fallback_branch or "N/A", "commit": "", "source": "url_only"}
    repo_path = Path(repo_path_str)
    if not repo_path.is_dir():
        return {"branch": fallback_branch or "main", "commit": "", "source": "configured"}
    try:
        br_proc = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
        sha_proc = _run_git(repo_path, ["rev-parse", "--short", "HEAD"])
        if br_proc.returncode == 0 and br_proc.stdout.strip():
            return {
                "branch": br_proc.stdout.strip(),
                "commit": sha_proc.stdout.strip() if sha_proc.returncode == 0 else "",
                "source": "git_live",
            }
    except OSError:
        pass
    return {"branch": fallback_branch or "main", "commit": "", "source": "configured"}


def _format_cmd_output(proc: subprocess.CompletedProcess[str]) -> str:
    """Combine stdout, stderr, and exit code into a readable log block."""
    parts: list[str] = [f"Exit code: {proc.returncode}"]
    if proc.stdout and proc.stdout.strip():
        parts.append(f"--- STDOUT ---\n{proc.stdout.rstrip()}")
    if proc.stderr and proc.stderr.strip():
        parts.append(f"--- STDERR ---\n{proc.stderr.rstrip()}")
    return "\n".join(parts)


def _parse_stack_trace_locations(stack_trace: str) -> list[tuple[str, int]]:
    """Extract (file_path, line_number) candidates from Python/JS/generic stack traces."""
    locations: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    patterns = [
        re.compile(r'File "([^"]+)", line (\d+)'),
        re.compile(
            r"(?:at\s+.*?\(|@|\s)((?:[A-Za-z]:\\|/)?[^\s():\"']+\.(?:py|js|jsx|ts|tsx|html|css)):(\d+)(?::\d+)?"
        ),
        re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|js|jsx|ts|tsx|html|css)):(\d+)"),
    ]
    for pattern in patterns:
        for match in pattern.finditer(stack_trace):
            raw_path, line_str = match.group(1), match.group(2)
            # Strip URL origin if stack trace includes https://domain.com/path/file.js
            url_match = re.match(r"^https?://[^/]+/(.+)$", raw_path)
            if url_match:
                raw_path = url_match.group(1)
            key = (raw_path.strip(), int(line_str))
            if key not in seen:
                seen.add(key)
                locations.append(key)
    return locations


def _build_file_tree(repo_path: Path) -> tuple[list[str], list[Path]]:
    """Collect a bounded list of repository relative file paths, skipping excluded dirs."""
    tree_lines: list[str] = []
    all_files: list[Path] = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        rel_root = Path(root).relative_to(repo_path)
        for fname in sorted(files):
            rel_file = fname if rel_root == Path(".") else rel_root / fname
            rel_path = Path(rel_file)
            if _is_excluded_path(rel_path):
                continue
            all_files.append(rel_path)
            if len(tree_lines) < MAX_TREE_ENTRIES:
                tree_lines.append(rel_path.as_posix())
    if len(all_files) > MAX_TREE_ENTRIES:
        tree_lines.append(f"... ({len(all_files) - MAX_TREE_ENTRIES} more files omitted)")
    return tree_lines, all_files


def _resolve_candidate_in_repo(
    candidate: str, repo_path: Path, repo_files: list[Path]
) -> Path | None:
    """Resolve a stack-trace path (local, relative, or container path) inside repo_path."""
    normalized = candidate.replace("\\", "/").lstrip("./")
    direct = (repo_path / normalized).resolve()
    repo_resolved = repo_path.resolve()
    try:
        rel = direct.relative_to(repo_resolved)
        if direct.is_file() and not _is_excluded_path(rel):
            return rel
    except ValueError:
        pass

    # Fallback: match longest trailing path segments (handles Docker /app/... or URL paths)
    parts = [p for p in Path(normalized).parts if p not in ("/", "\\", "")]
    for start in range(len(parts)):
        suffix = Path(*parts[start:]).as_posix()
        for repo_file in repo_files:
            if repo_file.as_posix() == suffix or repo_file.as_posix().endswith("/" + suffix):
                return repo_file
    return None


def _extract_symbol_hints(error_message: str) -> list[str]:
    """Extract likely function, variable, or key names from an error message."""
    if not error_message:
        return []
    candidates = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\b", error_message)
    stop_words = {
        "Error", "TypeError", "ReferenceError", "SyntaxError", "ValueError",
        "KeyError", "AttributeError", "ZeroDivisionError", "RuntimeError",
        "defined", "undefined", "null", "None", "cannot", "read", "property",
        "properties", "reading", "object", "function", "missing", "failed",
        "HTTP", "http", "https", "Uncaught", "Unhandled", "Promise",
    }
    hints: list[str] = []
    for tok in candidates:
        if tok not in stop_words and tok not in hints:
            hints.append(tok)
    return hints[:5]


def extract_context(
    repo_path: Path,
    stack_trace: str,
    allowed_extensions: list[str],
    error_message: str = "",
    url: str = "",
) -> dict[str, Any]:
    """Build project tree and read relevant source files safely."""
    tree_lines, repo_files = _build_file_tree(repo_path)
    locations = _parse_stack_trace_locations(stack_trace)

    selected_files: list[tuple[Path, int | None]] = []
    seen_paths: set[Path] = set()

    for raw_path, line_no in locations:
        resolved_rel = _resolve_candidate_in_repo(raw_path, repo_path, repo_files)
        if resolved_rel is not None and resolved_rel not in seen_paths:
            seen_paths.add(resolved_rel)
            selected_files.append((resolved_rel, line_no))

    # Match URL path if stack trace had no direct file hit
    if not selected_files and url:
        url_path = re.sub(r"^https?://[^/]+", "", url).split("?")[0].strip("/")
        if url_path:
            resolved_url = _resolve_candidate_in_repo(url_path, repo_path, repo_files)
            if resolved_url is not None and resolved_url not in seen_paths:
                seen_paths.add(resolved_url)
                selected_files.append((resolved_url, None))

    # Search repo files for symbol hints from error_message
    ext_set = {e.lower() for e in allowed_extensions}
    if not selected_files and error_message:
        hints = _extract_symbol_hints(error_message)
        for repo_file in repo_files:
            if repo_file.suffix.lower() not in ext_set:
                continue
            try:
                text = (repo_path / repo_file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if any(hint in text for hint in hints):
                seen_paths.add(repo_file)
                selected_files.append((repo_file, None))
                if len(selected_files) >= 5:
                    break

    # Add common entrypoints if stack trace & symbol search yielded no local files
    if not selected_files:
        repo_set = {p.as_posix(): p for p in repo_files}
        for entry in COMMON_ENTRYPOINTS:
            if entry in repo_set and repo_set[entry] not in seen_paths:
                seen_paths.add(repo_set[entry])
                selected_files.append((repo_set[entry], None))
        if not selected_files:
            ext_set = {e.lower() for e in allowed_extensions}
            for repo_file in repo_files:
                if repo_file.suffix.lower() in ext_set and repo_file not in seen_paths:
                    seen_paths.add(repo_file)
                    selected_files.append((repo_file, None))
                    if len(selected_files) >= 5:
                        break

    file_contents: dict[str, str] = {}
    used_chars = 0
    for rel_path, _line_no in selected_files:
        if _is_excluded_path(rel_path):
            continue
        full_path = repo_path / rel_path
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if used_chars + len(content) > MAX_CONTEXT_CHARS and file_contents:
            break
        file_contents[rel_path.as_posix()] = content[:MAX_CONTEXT_CHARS]
        used_chars += len(file_contents[rel_path.as_posix()])

    return {
        "file_tree": tree_lines,
        "stack_locations": [{"path": p, "line": ln} for p, ln in locations],
        "files": file_contents,
    }


def _strip_json_fences(raw_text: str) -> str:
    """Extract JSON content even if wrapped in markdown code fences."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        return fence_match.group(1)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


class OpenRouterError(RuntimeError):
    """Raised when OpenRouter fails to produce a valid patch response."""


class OpenRouterClient:
    """HTTP client for OpenRouter Chat Completions with automatic 429/503 fallback."""

    def __init__(
        self,
        api_key: str,
        primary_model: str,
        fallback_model: str,
        api_url: str = OPENROUTER_API_URL,
        timeout: int = OPENROUTER_TIMEOUT_SECONDS,
    ) -> None:
        self.api_key = api_key
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.api_url = api_url
        self.timeout = timeout
        self.last_usage: dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

    def generate_patch(
        self, messages: list[dict[str, str]]
    ) -> tuple[dict[str, Any], str]:
        """Request a structured JSON patch, falling back on HTTP 429 or 503."""
        self.last_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        if not self.api_key:
            raise OpenRouterError("OPENROUTER_API_KEY is not configured in .env.")

        models_to_try = [self.primary_model]
        if self.fallback_model and self.fallback_model != self.primary_model:
            models_to_try.append(self.fallback_model)

        last_error: Exception | None = None
        for idx, model in enumerate(models_to_try):
            try:
                raw_content = self._request_completion(model=model, messages=messages)
                parsed = self._parse_patch_json(raw_content)
                return parsed, model
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                last_error = exc
                if status in (429, 503) and idx < len(models_to_try) - 1:
                    logger.warning(
                        "OpenRouter returned HTTP %s for model %s; falling back to %s",
                        status,
                        model,
                        models_to_try[idx + 1],
                    )
                    continue
                raise OpenRouterError(
                    f"OpenRouter HTTP {status} on {model}: {exc.response.text[:400]}"
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if idx < len(models_to_try) - 1:
                    logger.warning(
                        "OpenRouter request error on %s (%s); trying fallback %s",
                        model,
                        exc,
                        models_to_try[idx + 1],
                    )
                    continue
                raise OpenRouterError(f"OpenRouter failed on {model}: {exc}") from exc

        raise OpenRouterError(f"OpenRouter failed: {last_error}")

    def _request_completion(self, model: str, messages: list[dict[str, str]]) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://localhost/auto-fix-agent",
            "X-Title": "Autonomous Bug-Fixing Agent",
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(self.api_url, headers=headers, json=payload)
            if resp.status_code == 400 and "response_format" in resp.text.lower():
                # Some providers reject response_format; retry cleanly without it
                payload.pop("response_format", None)
                resp = client.post(self.api_url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise ValueError(f"OpenRouter response contained no choices: {data}")
        usage = data.get("usage") or {}
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        t_tok = int(usage.get("total_tokens") or (p_tok + c_tok))
        self.last_usage = {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
        }
        content = choices[0].get("message", {}).get("content", "")
        if not content:
            raise ValueError("OpenRouter returned empty assistant message content.")
        return content

    @staticmethod
    def _parse_patch_json(raw_content: str) -> dict[str, Any]:
        cleaned = _strip_json_fences(raw_content)
        data = json.loads(cleaned)
        if not isinstance(data, dict):
            raise ValueError("AI response JSON must be an object.")
        for key in ("root_cause", "fix_summary", "edits"):
            if key not in data:
                raise ValueError(f"AI response JSON missing required key: {key}")
        if not isinstance(data["edits"], list):
            raise ValueError("AI response 'edits' field must be a list.")
        for edit in data["edits"]:
            if not isinstance(edit, dict):
                raise ValueError("Each edit entry must be an object.")
            if "file_path" not in edit or "new_content" not in edit:
                raise ValueError("Each edit must include 'file_path' and 'new_content'.")
        return data


class BugFixAgent:
    """Executes the Git safety branch -> OpenRouter fix -> verify -> commit/rollback loop."""

    def __init__(
        self,
        settings: Settings,
        openrouter_client: OpenRouterClient | None = None,
    ) -> None:
        self.settings = settings
        self.llm = openrouter_client or OpenRouterClient(
            api_key=settings.openrouter_api_key,
            primary_model=settings.openrouter_primary_model,
            fallback_model=settings.openrouter_fallback_model,
        )

    def process_bug(self, site: SiteConfig, bug: BugReport) -> FixResult:
        """Run the full autonomous bug-fixing pipeline for a single bug report."""
        result = FixResult(
            status="NEEDS_MANUAL_REVIEW",
            site_id=site.site_id,
            site_name=site.site_name,
            timestamp=bug.timestamp,
            error_type=bug.error_type,
            error_message=bug.error_message,
            stack_trace=bug.stack_trace,
            url=bug.url,
            verify_command=site.verify_command,
        )
        result.execution_trace.append(
            {
                "step": "error_received",
                "status": "ok",
                "detail": f"{bug.error_type}: {self._redact_secrets(bug.error_message[:200])}",
            }
        )

        local_repo_exists = bool(site.repo_path.strip()) and Path(site.repo_path).is_dir()
        if not local_repo_exists and site.github_repo.strip():
            return self._process_github_cloud_repo(site, bug, result)

        if not site.repo_path.strip():
            result.notes = (
                "URL-only monitoring mode: no local repo_path or github_repo configured for autonomous patching. "
                "Add repo_path (local) or github_repo (cloud) in sites.json or Ignis dashboard to enable Git auto-repair."
            )
            return result

        repo_path = Path(site.repo_path).resolve()
        if not repo_path.is_dir():
            result.notes = f"Repository path does not exist: {repo_path}"
            return result

        return self._run_on_repo(site, bug, repo_path, result, is_temp_clone=False)

    def _redact_secrets(self, text: str) -> str:
        """Redact configured secrets from any command output or error message."""
        if not text:
            return text
        cleaned = text
        for secret in (self.settings.github_token, self.settings.openrouter_api_key):
            if secret:
                cleaned = cleaned.replace(secret, "***")
        return cleaned

    def _process_github_cloud_repo(
        self, site: SiteConfig, bug: BugReport, result: FixResult
    ) -> FixResult:
        """Clone a GitHub repository into a temp directory when running on a cloud host."""
        gh_repo = site.github_repo.strip()

        if gh_repo.startswith(("http://", "https://", "file://")) or Path(gh_repo).is_dir():
            clone_url = gh_repo
        else:
            if not self.settings.github_token:
                result.notes = (
                    f"Cloud mode: GITHUB_TOKEN is required in .env to clone and push '{gh_repo}'."
                )
                return result
            clone_url = f"https://x-access-token:{self.settings.github_token}@github.com/{gh_repo}.git"

        with tempfile.TemporaryDirectory(prefix="ignis-cloud-") as tmp_dir:
            clone_target = Path(tmp_dir) / "repo"
            clone_proc = _run_subprocess(
                ["git", "clone", "--branch", site.main_branch, clone_url, str(clone_target)],
                cwd=Path(tmp_dir),
                timeout=60,
                shell=False,
            )
            if clone_proc.returncode != 0:
                err_out = _format_cmd_output(clone_proc)
                if self.settings.github_token:
                    err_out = err_out.replace(self.settings.github_token, "***")
                result.notes = f"Failed to clone '{gh_repo}':\n{err_out}"
                return result

            _run_git(clone_target, ["config", "user.name", "Ignis Auto-Fix Agent"])
            _run_git(clone_target, ["config", "user.email", "ignis@auto-fix.local"])
            return self._run_on_repo(site, bug, clone_target, result, is_temp_clone=True)

    def _run_on_repo(
        self,
        site: SiteConfig,
        bug: BugReport,
        repo_path: Path,
        result: FixResult,
        is_temp_clone: bool = False,
    ) -> FixResult:

        git_check = _run_git(repo_path, ["rev-parse", "--is-inside-work-tree"])
        if git_check.returncode != 0 or git_check.stdout.strip() != "true":
            result.notes = f"Target directory is not a valid Git repository: {repo_path}"
            return result

        # Ensure clean working tree before touching branches
        status_proc = _run_git(repo_path, ["status", "--porcelain"])
        if status_proc.returncode != 0:
            result.notes = f"Failed to inspect git status:\n{_format_cmd_output(status_proc)}"
            return result
        if status_proc.stdout.strip():
            result.notes = (
                "Repository has uncommitted changes; aborting auto-fix to protect local work.\n"
                + status_proc.stdout.strip()
            )
            return result

        # Ensure we start on main_branch and create a safety branch
        checkout_main = _run_git(repo_path, ["checkout", site.main_branch])
        if checkout_main.returncode != 0:
            result.notes = (
                f"Failed to checkout main branch '{site.main_branch}':\n"
                + _format_cmd_output(checkout_main)
            )
            return result

        branch_stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        safety_branch = f"auto-fix/{site.site_id}-{branch_stamp}"
        # Avoid branch name collision if multiple bugs arrive in the same second
        existing_branch = _run_git(repo_path, ["rev-parse", "--verify", safety_branch])
        if existing_branch.returncode == 0:
            safety_branch = f"{safety_branch}-{os.getpid()}"

        create_branch = _run_git(repo_path, ["checkout", "-b", safety_branch])
        if create_branch.returncode != 0:
            result.notes = (
                f"Failed to create safety branch '{safety_branch}':\n"
                + _format_cmd_output(create_branch)
            )
            return result

        result.branch_name = safety_branch
        result.execution_trace.append(
            {
                "step": "git_safety_branch",
                "status": "ok",
                "detail": f"Created branch {safety_branch} from {site.main_branch}",
            }
        )

        try:
            return self._execute_repair_loop(
                site, bug, repo_path, safety_branch, result, is_temp_clone=is_temp_clone
            )
        except Exception as exc:
            logger.exception("Unexpected error during bug repair for %s", site.site_id)
            result.notes = f"Unexpected agent error: {exc}"
            self._rollback_to_main(repo_path, site.main_branch, safety_branch)
            return result

    def _execute_repair_loop(
        self,
        site: SiteConfig,
        bug: BugReport,
        repo_path: Path,
        safety_branch: str,
        result: FixResult,
        is_temp_clone: bool = False,
    ) -> FixResult:
        context = extract_context(
            repo_path,
            bug.stack_trace,
            site.allowed_extensions,
            error_message=bug.error_message,
            url=bug.url,
        )
        if not context["files"]:
            self._rollback_to_main(repo_path, site.main_branch, safety_branch)
            result.notes = (
                "Could not reliably locate any matching target source file in the repository "
                "from the error message, stack trace, or URL."
            )
            result.execution_trace.append(
                {
                    "step": "context_extraction",
                    "status": "failed",
                    "detail": result.notes,
                }
            )
            result.status = "NEEDS_MANUAL_REVIEW"
            return result

        allowed_targets = set(context["files"].keys())
        result.target_files = sorted(allowed_targets)
        result.execution_trace.append(
            {
                "step": "context_extraction",
                "status": "ok",
                "detail": f"Located target files: {', '.join(result.target_files)}",
            }
        )
        messages = self._build_initial_messages(site, bug, context)

        last_verify_output = ""
        for attempt in range(1, MAX_FIX_ATTEMPTS + 1):
            result.attempts_used = attempt
            if attempt > 1:
                # Reset any edits from the failed previous attempt cleanly
                _run_git(repo_path, ["reset", "--hard", "HEAD"])
                _run_git(repo_path, ["clean", "-fd"])

            result.fix_attempted = True
            try:
                patch_data, model_used = self.llm.generate_patch(messages)
            except OpenRouterError as exc:
                result.notes = self._redact_secrets(str(exc))
                result.execution_trace.append(
                    {
                        "step": f"openrouter_patch_attempt_{attempt}",
                        "status": "failed",
                        "detail": result.notes,
                    }
                )
                break

            usage = getattr(self.llm, "last_usage", None) or {}
            result.prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
            result.completion_tokens += int(usage.get("completion_tokens", 0) or 0)
            result.total_tokens += int(usage.get("total_tokens", 0) or 0)
            result.model_used = model_used
            result.root_cause = str(patch_data.get("root_cause", "")).strip()
            result.fix_summary = str(patch_data.get("fix_summary", "")).strip()
            edits = patch_data.get("edits", [])

            validation_err = self._validate_and_apply_edits(
                repo_path=repo_path,
                edits=edits,
                allowed_extensions=site.allowed_extensions,
                allowed_target_files=allowed_targets,
            )
            if validation_err is not None:
                last_verify_output = f"Patch validation failed: {validation_err}"
                result.verify_output = last_verify_output
                result.execution_trace.append(
                    {
                        "step": f"openrouter_patch_attempt_{attempt}",
                        "status": "failed",
                        "detail": f"Validation failed ({model_used}): {validation_err}",
                    }
                )
                logger.warning(
                    "Attempt %d/%d patch validation failed for %s: %s",
                    attempt,
                    MAX_FIX_ATTEMPTS,
                    site.site_id,
                    validation_err,
                )
                messages.append(
                    {"role": "assistant", "content": json.dumps(patch_data)}
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Attempt {attempt} failed validation: {validation_err}\n"
                            "Please return a corrected JSON patch with valid edits inside "
                            f"allowed extensions {site.allowed_extensions}."
                        ),
                    }
                )
                continue

            result.patch_applied = True
            result.execution_trace.append(
                {
                    "step": f"openrouter_patch_attempt_{attempt}",
                    "status": "ok",
                    "detail": f"Applied {len(edits)} edit(s) via {model_used}",
                }
            )
            modified_paths = [
                self._normalize_edit_path(repo_path, e["file_path"])[0] for e in edits
            ]
            ok, verify_output = self._run_verification(
                repo_path=repo_path,
                verify_command=site.verify_command,
                modified_files=modified_paths,
            )
            last_verify_output = verify_output
            result.verify_output = verify_output
            result.execution_trace.append(
                {
                    "step": f"verify_command_attempt_{attempt}",
                    "status": "ok" if ok else "failed",
                    "detail": f"Command '{site.verify_command or 'syntax-smoke-check'}' {'passed' if ok else 'failed'}",
                }
            )

            if ok:
                return self._finalize_verified_fix(
                    site=site,
                    repo_path=repo_path,
                    safety_branch=safety_branch,
                    result=result,
                    is_temp_clone=is_temp_clone,
                )

            logger.warning(
                "Attempt %d/%d verification failed for %s:\n%s",
                attempt,
                MAX_FIX_ATTEMPTS,
                site.site_id,
                verify_output,
            )
            messages.append({"role": "assistant", "content": json.dumps(patch_data)})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Attempt {attempt} failed verification.\n"
                        f"Command: {site.verify_command}\n"
                        f"Output:\n{verify_output}\n\n"
                        "Analyze the verification error and return a complete corrected JSON patch "
                        "with keys root_cause, fix_summary, and edits."
                    ),
                }
            )

        # All attempts exhausted -> rollback completely so main stays clean
        result.patch_applied = False
        result.verify_output = self._redact_secrets(last_verify_output or result.verify_output)
        self._rollback_to_main(repo_path, site.main_branch, safety_branch)
        if not result.notes:
            result.notes = (
                f"Verification failed after {result.attempts_used} attempt(s); "
                f"reverted cleanly to '{site.main_branch}'."
            )
        result.notes = self._redact_secrets(result.notes)
        result.execution_trace.append(
            {
                "step": "git_rollback",
                "status": "ok",
                "detail": f"Rolled back to {site.main_branch}",
            }
        )
        result.status = "NEEDS_MANUAL_REVIEW"
        return result

    def _build_initial_messages(
        self, site: SiteConfig, bug: BugReport, context: dict[str, Any]
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert autonomous software debugging and repair engineer. "
            "Diagnose the root cause of the reported production bug and produce a minimal, "
            "clean, production-safe fix.\n"
            "You MUST respond strictly with a single valid JSON object containing exactly:\n"
            "{\n"
            '  "root_cause": "Clear explanation of the root cause",\n'
            '  "fix_summary": "Short one-sentence summary of the fix",\n'
            '  "edits": [\n'
            '    {"file_path": "relative/path/to/file.py", "new_content": "FULL updated file content"}\n'
            "  ]\n"
            "}\n"
            "Rules:\n"
            f"- Only modify files with allowed extensions: {site.allowed_extensions}\n"
            "- Never touch .env files, .git, node_modules, or __pycache__.\n"
            "- Provide the COMPLETE updated file content in new_content (not a partial diff).\n"
            "- Ensure the code passes the site verification command cleanly."
        )

        files_section = "\n\n".join(
            f"=== FILE: {path} ===\n{content}"
            for path, content in context["files"].items()
        )
        tree_section = "\n".join(context["file_tree"])

        user_prompt = (
            f"Website: {site.site_name} (site_id={site.site_id})\n"
            f"Verify Command: {site.verify_command}\n"
            f"Error Type: {bug.error_type}\n"
            f"URL: {bug.url or 'N/A'}\n"
            f"Timestamp: {bug.timestamp}\n"
            f"Error Message:\n{bug.error_message}\n\n"
            f"Stack Trace:\n{bug.stack_trace or 'N/A'}\n\n"
            f"Project File Tree:\n{tree_section}\n\n"
            f"Relevant Source Files:\n{files_section or '(No source files matched)'}"
        )

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

    @staticmethod
    def _normalize_edit_path(repo_path: Path, raw_file_path: str) -> tuple[Path, Path]:
        """Resolve an edit target inside repo_path and return (relative_path, absolute_path)."""
        candidate = Path(raw_file_path)
        repo_resolved = repo_path.resolve()
        target = (
            candidate.resolve()
            if candidate.is_absolute()
            else (repo_resolved / candidate).resolve()
        )
        rel = target.relative_to(repo_resolved)
        return rel, target

    def _validate_and_apply_edits(
        self,
        repo_path: Path,
        edits: list[dict[str, Any]],
        allowed_extensions: list[str],
        allowed_target_files: set[str] | None = None,
    ) -> str | None:
        """Validate path safety, extension allowlist, and apply file writes."""
        if not edits:
            return "AI returned an empty 'edits' list; at least one code edit is required."

        allowed_exts = {ext.lower() for ext in allowed_extensions}
        prepared: list[tuple[Path, str]] = []
        any_change = False

        for edit in edits:
            raw_path = str(edit.get("file_path", "")).strip()
            new_content = edit.get("new_content")
            if not raw_path or not isinstance(new_content, str):
                return f"Invalid edit entry: {edit}"
            try:
                rel_path, abs_path = self._normalize_edit_path(repo_path, raw_path)
            except ValueError:
                return f"Refused edit outside repository boundary: {raw_path}"

            if _is_excluded_path(rel_path):
                return f"Refused edit to protected/excluded path: {rel_path.as_posix()}"

            if rel_path.suffix.lower() not in allowed_exts:
                return (
                    f"Extension '{rel_path.suffix}' for '{rel_path.as_posix()}' "
                    f"is not in allowed_extensions {sorted(allowed_exts)}"
                )

            if allowed_target_files is not None and rel_path.as_posix() not in allowed_target_files:
                return (
                    f"Refused edit to unlocated file '{rel_path.as_posix()}'; "
                    f"only identified target files {sorted(allowed_target_files)} may be patched."
                )

            old_content = (
                abs_path.read_text(encoding="utf-8", errors="replace")
                if abs_path.is_file()
                else None
            )
            if old_content != new_content:
                any_change = True
            prepared.append((abs_path, new_content))

        if not any_change:
            return "Proposed edits produced zero file changes."

        for abs_path, new_content in prepared:
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(new_content, encoding="utf-8")

        return None

    def _run_verification(
        self,
        repo_path: Path,
        verify_command: str,
        modified_files: list[Path],
    ) -> tuple[bool, str]:
        """Run syntax smoke checks on edited files plus the site's verify_command."""
        logs: list[str] = []

        # 1. Syntax smoke checks for modified files
        for rel_file in modified_files:
            full_file = repo_path / rel_file
            suffix = rel_file.suffix.lower()
            if suffix == ".py":
                smoke = _run_subprocess(
                    [sys.executable, "-m", "py_compile", str(full_file)],
                    cwd=repo_path,
                    timeout=30,
                    shell=False,
                )
                logs.append(
                    f"[smoke-check] {sys.executable} -m py_compile {rel_file.as_posix()}\n"
                    + _format_cmd_output(smoke)
                )
                if smoke.returncode != 0:
                    return False, "\n\n".join(logs)
            elif suffix == ".js" and shutil.which("node"):
                smoke = _run_subprocess(
                    ["node", "--check", str(full_file)],
                    cwd=repo_path,
                    timeout=30,
                    shell=False,
                )
                logs.append(
                    f"[smoke-check] node --check {rel_file.as_posix()}\n"
                    + _format_cmd_output(smoke)
                )
                if smoke.returncode != 0:
                    return False, "\n\n".join(logs)

        # 2. Primary site verification command (or safe smoke-check fallback if empty)
        if not verify_command.strip():
            logs.append("[verify] (no custom verify_command configured; syntax smoke checks passed)")
            return True, "\n\n".join(logs)

        try:
            verify_proc = _run_subprocess(
                verify_command,
                cwd=repo_path,
                timeout=VERIFY_TIMEOUT_SECONDS,
                shell=True,
            )
        except subprocess.TimeoutExpired as exc:
            stdout_part = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr_part = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            logs.append(
                f"[verify] {verify_command}\n"
                f"Timed out after {VERIFY_TIMEOUT_SECONDS}s.\n"
                f"{stdout_part}\n{stderr_part}".strip()
            )
            return False, "\n\n".join(logs)

        logs.append(f"[verify] {verify_command}\n" + _format_cmd_output(verify_proc))
        return verify_proc.returncode == 0, "\n\n".join(logs)

    def _finalize_verified_fix(
        self,
        site: SiteConfig,
        repo_path: Path,
        safety_branch: str,
        result: FixResult,
        is_temp_clone: bool = False,
    ) -> FixResult:
        """Stage, diff, commit, optionally fast-forward merge, and run restart_command."""
        add_proc = _run_git(repo_path, ["add", "-A"])
        if add_proc.returncode != 0:
            result.notes = f"git add failed:\n{_format_cmd_output(add_proc)}"
            self._rollback_to_main(repo_path, site.main_branch, safety_branch)
            return result

        files_proc = _run_git(repo_path, ["diff", "--cached", "--name-only"])
        diff_proc = _run_git(repo_path, ["diff", "--cached"])
        result.modified_files = [
            line.strip() for line in files_proc.stdout.splitlines() if line.strip()
        ]
        result.git_diff = diff_proc.stdout

        if not result.modified_files:
            result.notes = "No staged changes remained after verification; rolling back."
            self._rollback_to_main(repo_path, site.main_branch, safety_branch)
            return result

        commit_summary = (result.fix_summary or "Resolve reported error")[:72].replace("\n", " ")
        commit_proc = _run_git(
            repo_path,
            ["commit", "-m", f"auto-fix({site.site_id}): {commit_summary}"],
        )
        if commit_proc.returncode != 0:
            result.notes = f"git commit failed:\n{_format_cmd_output(commit_proc)}"
            self._rollback_to_main(repo_path, site.main_branch, safety_branch)
            return result

        sha_proc = _run_git(repo_path, ["rev-parse", "--short", "HEAD"])
        result.commit_sha = sha_proc.stdout.strip()

        should_merge = site.auto_merge or self.settings.auto_merge_to_main
        if should_merge:
            co_main = _run_git(repo_path, ["checkout", site.main_branch])
            if co_main.returncode == 0:
                ff_proc = _run_git(repo_path, ["merge", "--ff-only", safety_branch])
                if ff_proc.returncode == 0:
                    result.merged_to_main = True
                else:
                    result.notes = (
                        f"Fast-forward merge to '{site.main_branch}' failed; "
                        f"verified fix remains committed on '{safety_branch}'."
                    )
                    _run_git(repo_path, ["checkout", safety_branch])
            else:
                result.notes = (
                    f"Could not switch back to '{site.main_branch}' for merge; "
                    f"fix remains on '{safety_branch}'."
                )

        should_push = site.auto_push or self.settings.auto_push_to_github or is_temp_clone
        if should_push:
            push_branch = site.main_branch if result.merged_to_main else safety_branch
            push_proc = _run_git(repo_path, ["push", "-u", "origin", push_branch])
            push_out = self._redact_secrets(_format_cmd_output(push_proc))
            result.push_output = push_out
            result.pushed_to_github = push_proc.returncode == 0
            if (
                result.pushed_to_github
                and not result.merged_to_main
                and site.github_repo.strip()
                and "/" in site.github_repo
                and not site.github_repo.startswith(("http://", "https://", "file://"))
            ):
                result.pr_url_hint = (
                    f"https://github.com/{site.github_repo.strip()}/compare/"
                    f"{site.main_branch}...{safety_branch}?expand=1"
                )
            if not result.pushed_to_github:
                result.notes = (
                    (result.notes + "\n" if result.notes else "")
                    + f"git push to origin/{push_branch} failed:\n{push_out}"
                )

        if site.restart_command:
            try:
                restart_proc = _run_subprocess(
                    site.restart_command,
                    cwd=repo_path,
                    timeout=RESTART_TIMEOUT_SECONDS,
                    shell=True,
                )
                result.restart_output = _format_cmd_output(restart_proc)
            except subprocess.TimeoutExpired:
                result.restart_output = (
                    f"Restart command timed out after {RESTART_TIMEOUT_SECONDS}s."
                )

        result.status = "FIXED_AND_VERIFIED"
        result.execution_trace.append(
            {
                "step": "git_commit_and_push",
                "status": "ok",
                "detail": (
                    f"Committed {result.commit_sha} on {safety_branch}"
                    + (" (merged to main)" if result.merged_to_main else "")
                    + (" (pushed to origin)" if result.pushed_to_github else "")
                ),
            }
        )
        return result

    @staticmethod
    def _rollback_to_main(repo_path: Path, main_branch: str, safety_branch: str) -> None:
        """Reset all unverified changes and return cleanly to main_branch."""
        _run_git(repo_path, ["reset", "--hard", "HEAD"])
        _run_git(repo_path, ["clean", "-fd"])
        _run_git(repo_path, ["checkout", main_branch])
        if safety_branch and safety_branch != main_branch:
            _run_git(repo_path, ["branch", "-D", safety_branch])
