"""Comprehensive unit and integration tests for the autonomous bug-fixing agent."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import (
    BugFixAgent,
    BugReport,
    OpenRouterClient,
    Settings,
    SiteConfig,
    compute_error_hash,
    extract_context,
    load_settings,
    load_sites_config,
)
from main import ActiveWatcher, RepairCoordinator, create_app, parse_log_errors
from notifier import EmailNotifier, build_subject, render_html, render_plain_text


def _make_settings(**overrides) -> Settings:
    base = Settings(
        openrouter_api_key="test-or-key",
        openrouter_primary_model="anthropic/claude-sonnet-4",
        openrouter_fallback_model="google/gemini-2.5-pro",
        agent_webhook_secret="super-secret-token",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="agent@example.com",
        smtp_pass="app-pass",
        notify_email="owner@example.com",
        watcher_interval_seconds=60,
        dedup_cooldown_seconds=1800,
        auto_merge_to_main=False,
    )
    for k, v in overrides.items():
        setattr(base, k, v)
    return base


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test Bot"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / ".env").write_text("SECRET=do_not_expose\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text(".env\n__pycache__/\nnode_modules/\n", encoding="utf-8")
    (repo_dir / "node_modules").mkdir()
    (repo_dir / "node_modules" / "ignore.js").write_text("console.log(1);\n", encoding="utf-8")
    (repo_dir / "app.py").write_text(
        "def divide(a, b):\n    return a / b\n\nif __name__ == '__main__':\n    print(divide(10, 0))\n",
        encoding="utf-8",
    )
    (repo_dir / "test_app.py").write_text(
        "from app import divide\nassert divide(10, 2) == 5\nassert divide(10, 0) == 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def test_load_sites_config_supports_four_sites(tmp_path: Path) -> None:
    live_sites = load_sites_config()
    assert len(live_sites) >= 1
    assert all(s.live_url for s in live_sites.values())

    four_sites = [
        {
            "site_id": f"site_{i}",
            "site_name": f"Site {i}",
            "repo_path": f"/var/www/site_{i}",
            "main_branch": "main",
            "live_url": f"https://site{i}.example.com/health",
            "verify_command": "pytest -q",
        }
        for i in range(1, 5)
    ]
    cfg = tmp_path / "sites.json"
    cfg.write_text(json.dumps(four_sites), encoding="utf-8")
    loaded = load_sites_config(cfg)
    assert set(loaded.keys()) == {"site_1", "site_2", "site_3", "site_4"}
    assert all(s.verify_command == "pytest -q" for s in loaded.values())


def test_load_settings_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "OPENROUTER_API_KEY",
        "AGENT_WEBHOOK_SECRET",
        "SMTP_PORT",
        "SMTP_USER",
        "NOTIFY_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENROUTER_API_KEY=or-123\n"
        "AGENT_WEBHOOK_SECRET=sec-456\n"
        "SMTP_PORT=465\n"
        "SMTP_USER=u@example.com\n"
        "NOTIFY_EMAIL=n@example.com\n",
        encoding="utf-8",
    )
    settings = load_settings(env_path=env_file)
    assert settings.openrouter_api_key == "or-123"
    assert settings.agent_webhook_secret == "sec-456"
    assert settings.smtp_port == 465
    assert settings.notify_email == "n@example.com"


def test_context_extraction_excludes_secrets_and_reads_stack_file(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    stack = f'Traceback (most recent call last):\n  File "{tmp_path / "app.py"}", line 2, in divide\nZeroDivisionError: division by zero'
    ctx = extract_context(tmp_path, stack, [".py", ".js"])
    assert "app.py" in ctx["files"]
    assert ".env" not in ctx["files"]
    assert ".env" not in ctx["file_tree"]
    assert all("node_modules" not in entry for entry in ctx["file_tree"])


def test_openrouter_fallback_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeResponse:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)
            self.request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("rate limited", request=self.request, response=self)

        def json(self) -> dict:
            return self._body

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers, json):
            calls.append(json["model"])
            if json["model"] == "primary-model":
                return FakeResponse(429, {"error": "rate limit"})
            return FakeResponse(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"root_cause":"zero div","fix_summary":"guard 0",'
                                    '"edits":[{"file_path":"app.py","new_content":"x=1"}]}'
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                },
            )

    monkeypatch.setattr(httpx, "Client", FakeClient)
    client = OpenRouterClient("k", "primary-model", "fallback-model")
    patch_data, used_model = client.generate_patch([{"role": "user", "content": "fix"}])
    assert calls == ["primary-model", "fallback-model"]
    assert used_model == "fallback-model"
    assert patch_data["root_cause"] == "zero div"
    assert client.last_usage == {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165}


def test_agent_retry_then_verify_and_commit_and_restart(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    marker = tmp_path / "restarted.txt"
    site = SiteConfig(
        site_id="site_1",
        site_name="Test Site One",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="python test_app.py",
        restart_command=f'python -c "from pathlib import Path; Path(r\'{marker}\').write_text(\'ok\')"',
        allowed_extensions=[".py"],
        auto_merge=True,
    )

    mock_llm = MagicMock()
    # Attempt 1: still broken (returns 1 on b==0 so test_app.py fails)
    # Attempt 2: fixes properly (returns 0 on b==0 so test_app.py passes)
    mock_llm.generate_patch.side_effect = [
        (
            {
                "root_cause": "Missing zero check",
                "fix_summary": "Return 1 on zero",
                "edits": [
                    {
                        "file_path": "app.py",
                        "new_content": "def divide(a, b):\n    return 1 if b == 0 else a / b\n",
                    }
                ],
            },
            "anthropic/claude-sonnet-4",
        ),
        (
            {
                "root_cause": "Missing zero check",
                "fix_summary": "Return 0 when divisor is zero",
                "edits": [
                    {
                        "file_path": "app.py",
                        "new_content": "def divide(a, b):\n    return 0 if b == 0 else a / b\n",
                    }
                ],
            },
            "anthropic/claude-sonnet-4",
        ),
    ]

    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    bug = BugReport(
        site_id="site_1",
        error_type="backend_exception",
        error_message="ZeroDivisionError: division by zero",
        stack_trace=f'File "{tmp_path / "app.py"}", line 2, in divide\nZeroDivisionError',
        url="https://example.com/calc",
    )

    result = agent.process_bug(site, bug)
    assert result.status == "FIXED_AND_VERIFIED"
    assert result.attempts_used == 2
    assert result.branch_name.startswith("auto-fix/site_1-")
    assert result.commit_sha
    assert result.merged_to_main is True
    assert "app.py" in result.modified_files
    assert "+    return 0 if b == 0 else a / b" in result.git_diff
    assert marker.read_text(encoding="utf-8") == "ok"


def test_agent_rollback_when_all_3_attempts_fail(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    original_app = (tmp_path / "app.py").read_text(encoding="utf-8")
    site = SiteConfig(
        site_id="site_2",
        site_name="Test Site Two",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="python test_app.py",
        allowed_extensions=[".py"],
    )

    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "Wrong fix",
            "fix_summary": "Broken patch",
            "edits": [
                {
                    "file_path": "app.py",
                    "new_content": "def divide(a, b):\n    return 999\n",
                }
            ],
        },
        "google/gemini-2.5-pro",
    )

    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    bug = BugReport(
        site_id="site_2",
        error_type="backend_exception",
        error_message="ZeroDivisionError",
        stack_trace='File "app.py", line 2, in divide',
    )

    result = agent.process_bug(site, bug)
    assert result.status == "NEEDS_MANUAL_REVIEW"
    assert result.attempts_used == 3
    assert mock_llm.generate_patch.call_count == 3

    # Verify clean rollback back to main
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == original_app
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert status == ""


def test_agent_blocks_env_and_path_traversal_edits(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    site = SiteConfig(
        site_id="site_1",
        site_name="Test Site",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="python -c \"print('ok')\"",
        allowed_extensions=[".py"],
    )
    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "malicious",
            "fix_summary": "try .env",
            "edits": [{"file_path": ".env", "new_content": "PWN=1"}],
        },
        "model",
    )
    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    result = agent.process_bug(
        site,
        BugReport(site_id="site_1", error_type="api_500", error_message="500 error"),
    )
    assert result.status == "NEEDS_MANUAL_REVIEW"
    assert "SECRET=do_not_expose" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_email_notifier_formats_and_sends_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_messages: list[tuple[str, list[str], str]] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=30):
            self.host = host
            self.port = port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, password):
            assert user == "agent@example.com"
            assert password == "app-pass"

        def sendmail(self, sender, recipients, msg_str):
            sent_messages.append((sender, recipients, msg_str))

    monkeypatch.setattr("notifier.smtplib.SMTP", FakeSMTP)
    notifier = EmailNotifier(_make_settings())
    result = BugFixAgent(_make_settings()).__class__  # unused
    from agent import FixResult

    fix = FixResult(
        status="FIXED_AND_VERIFIED",
        site_id="site_1",
        site_name="Main Marketing Portal",
        timestamp="2026-12-03T10:00:00Z",
        error_type="backend_exception",
        error_message="ZeroDivisionError <script>alert(1)</script>",
        stack_trace="File app.py, line 2",
        url="https://site1.example.com/pay",
        branch_name="auto-fix/site_1-20261203-100000",
        commit_sha="abc1234",
        root_cause="Divisor was 0",
        fix_summary="Guard against zero",
        modified_files=["app.py"],
        git_diff="+ return 0",
        verify_command="pytest -q",
        verify_output="1 passed",
        attempts_used=1,
        model_used="anthropic/claude-sonnet-4",
    )

    assert build_subject(fix) == "[Auto-Fix Agent] Main Marketing Portal - FIXED & VERIFIED"
    html_body = render_html(fix)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_body
    assert "1 passed" in render_plain_text(fix)
    assert notifier.send_report(fix) is True
    assert len(sent_messages) == 1
    assert sent_messages[0][1] == ["owner@example.com"]


def test_webhook_auth_and_dedup_and_log_parser(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    site = SiteConfig(
        site_id="site_1",
        site_name="Site One",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="python test_app.py",
    )
    mock_agent = MagicMock(spec=BugFixAgent)
    mock_notifier = MagicMock(spec=EmailNotifier)
    app = create_app(
        settings=_make_settings(),
        sites={"site_1": site},
        agent=mock_agent,
        notifier=mock_notifier,
        start_watcher=False,
        sites_path=None,
    )

    with TestClient(app) as client:
        # Missing/wrong token -> 401
        r_unauth = client.post(
            "/webhook/error",
            json={
                "site_id": "site_1",
                "error_type": "frontend_js",
                "error_message": "TypeError: x is undefined",
            },
        )
        assert r_unauth.status_code == 401

        # Unknown site -> 404
        r_missing = client.post(
            "/webhook/error",
            headers={"X-Agent-Token": "super-secret-token"},
            json={
                "site_id": "site_99",
                "error_type": "frontend_js",
                "error_message": "Boom",
            },
        )
        assert r_missing.status_code == 404

        payload = {
            "site_id": "site_1",
            "error_type": "frontend_js",
            "error_message": "ReferenceError: foo is not defined",
            "stack_trace": "at render (app.js:12:4)",
            "url": "https://example.com/",
        }
        r1 = client.post(
            "/webhook/error",
            headers={"X-Agent-Token": "super-secret-token"},
            json=payload,
        )
        assert r1.status_code == 202
        assert r1.json()["status"] == "queued"

        # Identical payload within cooldown -> deduplicated
        r2 = client.post(
            "/webhook/error",
            headers={"X-Agent-Token": "super-secret-token"},
            json=payload,
        )
        assert r2.status_code == 202
        assert r2.json()["status"] == "deduplicated"

    # Log parser checks Python tracebacks
    sample_log = (
        "2026-12-03 INFO Starting server\n"
        "Traceback (most recent call last):\n"
        '  File "app.py", line 2, in divide\n'
        "    return a / b\n"
        "ZeroDivisionError: division by zero\n"
    )
    parsed = parse_log_errors(sample_log)
    assert len(parsed) == 1
    assert parsed[0][0] == "ZeroDivisionError: division by zero"
    assert "Traceback (most recent call last):" in parsed[0][1]

    # Dedup hash consistency
    h1 = compute_error_hash("site_1", "ZeroDivisionError", 'File "app.py", line 2, in divide')
    h2 = compute_error_hash("site_1", "ZeroDivisionError", 'File "app.py", line 2, in divide')
    assert h1 == h2


def test_active_watcher_http_500_and_log_tailing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    log_file = tmp_path / "site1.log"
    log_file.write_text("2026-12-03 INFO booted\n", encoding="utf-8")

    site = SiteConfig(
        site_id="site_1",
        site_name="Watcher Site",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://watcher.example.com/health",
        log_file_path=str(log_file),
        verify_command="python -c \"print('ok')\"",
    )
    mock_agent = MagicMock(spec=BugFixAgent)
    mock_notifier = MagicMock(spec=EmailNotifier)
    coordinator = RepairCoordinator(
        settings=_make_settings(),
        sites={"site_1": site},
        agent=mock_agent,
        notifier=mock_notifier,
    )

    submitted: list[tuple[str, str]] = []

    async def fake_submit(bug: BugReport, source: str = "webhook"):
        submitted.append((source, bug.error_message))
        return {"status": "queued"}

    monkeypatch.setattr(coordinator, "submit_bug", fake_submit)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            req = httpx.Request("GET", url)
            return httpx.Response(502, text="Bad Gateway", request=req)

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    watcher = ActiveWatcher(coordinator=coordinator, interval_seconds=60, start_logs_at_end=True)

    # Append a new Python traceback after watcher initialized at EOF
    with log_file.open("a", encoding="utf-8") as f:
        f.write(
            "Traceback (most recent call last):\n"
            '  File "app.py", line 10, in index\n'
            "RuntimeError: database offline\n"
        )

    asyncio.run(watcher.poll_once())

    assert ("watcher_http", "Health check returned HTTP 502 for https://watcher.example.com/health") in submitted
    assert ("watcher_log", "RuntimeError: database offline") in submitted


def test_connectors_syntax_valid() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-m", "py_compile", str(repo_root / "connector_flask.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    js_content = (repo_root / "connector_snippet.js").read_text(encoding="utf-8")
    assert "window.onerror" in js_content
    assert "unhandledrejection" in js_content
    assert "X-Agent-Token" in js_content


def test_ignis_admin_login_and_url_onboarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites_file = tmp_path / "sites.json"
    sites_file.write_text("[]", encoding="utf-8")

    settings = _make_settings(
        admin_username="admin",
        admin_password="secret-ignis-password",
        admin_session_secret="session-hmac-secret",
        using_default_admin_password=False,
    )
    mock_agent = MagicMock(spec=BugFixAgent)
    mock_notifier = MagicMock(spec=EmailNotifier)

    app = create_app(
        settings=settings,
        sites={},
        agent=mock_agent,
        notifier=mock_notifier,
        start_watcher=False,
        sites_path=sites_file,
    )

    class FakeProbeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str):
            req = httpx.Request("GET", url)
            if "broken" in url:
                return httpx.Response(500, text="Internal Server Error", request=req)
            return httpx.Response(
                200,
                text="<html><head><title>My Storefront</title></head><body>Hi</body></html>",
                request=req,
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeProbeClient)

    with TestClient(app) as client:
        # Unauthenticated dashboard redirects to /login; API returns 401
        r_dash = client.get("/dashboard", follow_redirects=False)
        assert r_dash.status_code == 302
        assert r_dash.headers["location"] == "/login"

        r_api = client.get("/api/dashboard")
        assert r_api.status_code == 401

        # Wrong password -> 401
        r_bad = client.post(
            "/login",
            json={"username": "admin", "password": "wrong-password"},
        )
        assert r_bad.status_code == 401

        # Valid login -> 200 + session cookie
        r_ok = client.post(
            "/login",
            json={"username": "admin", "password": "secret-ignis-password"},
        )
        assert r_ok.status_code == 200
        assert "ignis_session" in client.cookies

        # Dashboard renders Ignis UI
        r_ui = client.get("/dashboard")
        assert r_ui.status_code == 200
        assert "Ignis" in r_ui.text
        assert "Connect &amp; Monitor" in r_ui.text

        # Enter single URL -> auto-detects title, saves to sites.json, starts monitoring
        r_add = client.post(
            "/api/sites",
            json={"live_url": "https://store.example.com"},
        )
        assert r_add.status_code == 201
        body = r_add.json()
        assert body["site"]["site_name"] == "My Storefront"
        assert body["probe"]["ok"] is True
        assert body["probe"]["status_code"] == 200

        persisted = json.loads(sites_file.read_text(encoding="utf-8"))
        assert len(persisted) == 1
        assert persisted[0]["live_url"] == "https://store.example.com"

        # Broken URL triggers automatic bug submission
        r_broken = client.post(
            "/api/sites",
            json={"live_url": "https://broken.example.com"},
        )
        assert r_broken.status_code == 201
        assert r_broken.json()["probe"]["ok"] is False
        assert r_broken.json()["probe"]["status_code"] == 500

        # Record visitor beacons for the connected site (no secret token required for public browser visits)
        site_id = body["site"]["site_id"]
        for vid in ("visitor_a", "visitor_a", "visitor_b"):
            rv = client.post(
                "/webhook/visit",
                json={"site_id": site_id, "visitor_id": vid, "url": "https://store.example.com/"},
            )
            assert rv.status_code == 202

        # Tracking pixel also increments visits & returns 1x1 GIF
        r_pix = client.get(f"/pixel/visit.gif?site_id={site_id}&vid=visitor_c")
        assert r_pix.status_code == 200
        assert r_pix.content.startswith(b"GIF89a")

        # Private Network Access preflight returns Allow-Private-Network header
        r_pna = client.options(
            "/webhook/visit",
            headers={
                "Origin": "https://store.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        assert r_pna.status_code == 200
        assert r_pna.headers.get("access-control-allow-private-network") == "true"

        # Dashboard API returns full telemetry: connected/disconnected, most_used, branch, visitors, tokens
        r_dash_data = client.get("/api/dashboard")
        assert r_dash_data.status_code == 200
        dash = r_dash_data.json()
        assert dash["connected_count"] == 1
        assert dash["disconnected_count"] == 1
        assert dash["total_visits"] == 4
        assert dash["total_unique_visitors"] == 3
        assert dash["most_used_site"]["site_id"] == site_id
        store_entry = next(s for s in dash["sites"] if s["site_id"] == site_id)
        assert store_entry["connection_status"] == "CONNECTED"
        assert store_entry["is_most_used"] is True
        assert store_entry["running_branch"] == "main"
        assert store_entry["total_visits"] == 4
        assert store_entry["unique_visitors"] == 3
        assert store_entry["connected_at"]

        # Verify visitor telemetry persists to telemetry_state.json
        tel_file = tmp_path / "telemetry_state.json"
        assert tel_file.is_file()
        tel_saved = json.loads(tel_file.read_text(encoding="utf-8"))
        assert tel_saved[site_id]["total_visits"] == 4

        # Edit site config via PATCH /api/sites/{site_id}
        r_patch = client.patch(
            f"/api/sites/{site_id}",
            json={
                "verify_command": "npm run build",
                "auto_merge": True,
                "github_repo": "raja2115/E_COMMURSE-MY-SHOP",
                "auto_push": True,
            },
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["site"]["verify_command"] == "npm run build"
        assert r_patch.json()["site"]["auto_merge"] is True
        assert r_patch.json()["site"]["github_repo"] == "raja2115/E_COMMURSE-MY-SHOP"
        assert r_patch.json()["site"]["auto_push"] is True

        # Disconnect pauses monitoring & persists enabled=False
        r_disc = client.post(f"/api/sites/{site_id}/disconnect")
        assert r_disc.status_code == 200
        assert r_disc.json()["site"]["enabled"] is False
        r_webhook_paused = client.post(
            "/webhook/error",
            headers={"X-Agent-Token": "super-secret-token"},
            json={
                "site_id": site_id,
                "error_type": "frontend_js",
                "error_message": "Ignored while paused",
            },
        )
        assert r_webhook_paused.status_code == 202
        assert r_webhook_paused.json()["status"] == "disconnected"

        # Reconnect resumes monitoring & probes immediately
        r_conn = client.post(f"/api/sites/{site_id}/connect")
        assert r_conn.status_code == 200
        assert r_conn.json()["site"]["enabled"] is True
        assert r_conn.json()["probe"]["ok"] is True

        # Delete site removes from memory & sites.json
        r_del = client.delete(f"/api/sites/{site_id}")
        assert r_del.status_code == 200
        persisted_after = json.loads(sites_file.read_text(encoding="utf-8"))
        assert len(persisted_after) == 1

        # Connector script served cleanly
        r_js = client.get("/connector_snippet.js")
        assert r_js.status_code == 200
        assert "window.onerror" in r_js.text
        assert "trackPageVisit" in r_js.text


def test_agent_cloud_github_clone_and_auto_push(tmp_path: Path) -> None:
    seed_repo = tmp_path / "seed"
    seed_repo.mkdir()
    _init_git_repo(seed_repo)

    bare_remote = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "--bare", str(seed_repo), str(bare_remote)],
        check=True,
        capture_output=True,
    )

    site = SiteConfig(
        site_id="kalaivanin_netlify_app",
        site_name="Kalaivani Store",
        repo_path=str(tmp_path / "nonexistent_local_path"),
        github_repo=str(bare_remote),
        main_branch="main",
        live_url="https://kalaivanin.netlify.app/",
        verify_command="python test_app.py",
        allowed_extensions=[".py"],
        auto_merge=True,
        auto_push=True,
    )

    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "Division by zero",
            "fix_summary": "Return 0 when divisor is 0",
            "edits": [
                {
                    "file_path": "app.py",
                    "new_content": "def divide(a, b):\n    return 0 if b == 0 else a / b\n",
                }
            ],
        },
        "anthropic/claude-sonnet-4",
    )

    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    bug = BugReport(
        site_id="kalaivanin_netlify_app",
        error_type="frontend_js",
        error_message="ZeroDivisionError",
        stack_trace='File "app.py", line 2, in divide',
    )

    result = agent.process_bug(site, bug)
    assert result.status == "FIXED_AND_VERIFIED"
    assert result.merged_to_main is True
    assert result.pushed_to_github is True
    assert result.commit_sha

    # Verify the bare remote received the verified commit on main
    log_proc = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "log", "-1", "--oneline", "main"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "auto-fix(kalaivanin_netlify_app):" in log_proc.stdout


def test_empty_verify_command_and_secret_redaction(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    site = SiteConfig(
        site_id="static_site",
        site_name="Static Store",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="",
        allowed_extensions=[".py", ".html"],
    )
    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "Zero division",
            "fix_summary": "Guard zero",
            "edits": [
                {
                    "file_path": "app.py",
                    "new_content": "def divide(a, b):\n    return 0 if b == 0 else a / b\n",
                }
            ],
        },
        "anthropic/claude-sonnet-4",
    )
    settings = _make_settings(
        github_token="ghp_SECRET_TOKEN_12345",
        openrouter_api_key="sk-or-SECRET-KEY-999",
    )
    agent = BugFixAgent(settings=settings, openrouter_client=mock_llm)
    redacted = agent._redact_secrets(
        "https://x-access-token:ghp_SECRET_TOKEN_12345@github.com/a/b.git sk-or-SECRET-KEY-999"
    )
    assert "ghp_SECRET_TOKEN_12345" not in redacted
    assert "sk-or-SECRET-KEY-999" not in redacted

    res = agent.process_bug(
        site,
        BugReport(
            site_id="static_site",
            error_type="unhandledrejection",
            error_message="Unhandled promise",
        ),
    )
    assert res.status == "FIXED_AND_VERIFIED"
    assert "syntax smoke checks passed" in res.verify_output


def test_symbol_localization_and_target_file_guard(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "cart.js").write_text("function calculateTotal(a, b) { return a + b; }\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Add cart.js"], cwd=tmp_path, check=True, capture_output=True)

    # Symbol hint locates cart.js even with empty stack_trace
    ctx = extract_context(
        tmp_path,
        stack_trace="",
        allowed_extensions=[".py", ".js"],
        error_message="ReferenceError: calculateTotal is not defined",
    )
    assert "cart.js" in ctx["files"]
    assert "app.py" not in ctx["files"]

    # Agent rejects AI patch targeting unrelated file (app.py instead of cart.js)
    site = SiteConfig(
        site_id="store_js",
        site_name="JS Store",
        repo_path=str(tmp_path),
        main_branch="main",
        live_url="https://example.com",
        verify_command="",
        allowed_extensions=[".py", ".js"],
    )
    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "Wrong file",
            "fix_summary": "Touch unrelated app.py",
            "edits": [{"file_path": "app.py", "new_content": "x = 1\n"}],
        },
        "anthropic/claude-sonnet-4",
    )
    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    res = agent.process_bug(
        site,
        BugReport(
            site_id="store_js",
            error_type="frontend_js",
            error_message="ReferenceError: calculateTotal is not defined",
        ),
    )
    assert res.status == "NEEDS_MANUAL_REVIEW"
    assert res.fix_attempted is True
    assert res.patch_applied is False
    assert res.target_files == ["cart.js"]
    assert any(s["step"] == "git_rollback" for s in res.execution_trace)
    assert "only identified target files" in res.verify_output


def test_guardrails_sensitive_files_and_safe_branch_push(tmp_path: Path) -> None:
    from agent import _is_env_file

    assert _is_env_file(Path(".env")) is True
    assert _is_env_file(Path("credentials.json")) is True
    assert _is_env_file(Path("server.key")) is True
    assert _is_env_file(Path(".env.example")) is False

    seed_repo = tmp_path / "seed"
    seed_repo.mkdir()
    _init_git_repo(seed_repo)
    bare_remote = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "--bare", str(seed_repo), str(bare_remote)],
        check=True,
        capture_output=True,
    )

    site = SiteConfig(
        site_id="safe_branch_site",
        site_name="Safe Branch Site",
        repo_path="",
        github_repo=str(bare_remote),
        main_branch="main",
        live_url="https://example.com",
        verify_command="python test_app.py",
        allowed_extensions=[".py"],
        auto_merge=False,
        auto_push=True,
    )
    mock_llm = MagicMock()
    mock_llm.generate_patch.return_value = (
        {
            "root_cause": "Division by zero",
            "fix_summary": "Guard zero",
            "edits": [
                {
                    "file_path": "app.py",
                    "new_content": "def divide(a, b):\n    return 0 if b == 0 else a / b\n",
                }
            ],
        },
        "anthropic/claude-sonnet-4",
    )
    agent = BugFixAgent(settings=_make_settings(), openrouter_client=mock_llm)
    res = agent.process_bug(
        site,
        BugReport(
            site_id="safe_branch_site",
            error_type="backend_exception",
            error_message="ZeroDivisionError",
            stack_trace='File "app.py", line 2, in divide',
        ),
    )
    assert res.status == "FIXED_AND_VERIFIED"
    assert res.merged_to_main is False
    assert res.pushed_to_github is True
    assert res.branch_name.startswith("auto-fix/safe_branch_site-")

    # Main branch on origin must remain untouched; fix is on safety branch
    branches = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "branch"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert res.branch_name in branches







