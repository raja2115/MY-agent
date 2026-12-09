"""Ignis web interface: Admin Login, signed session cookies, and URL auto-onboarding console."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from agent import Settings, SiteConfig, get_live_git_branch

SESSION_COOKIE_NAME = "ignis_session"
SESSION_TTL_SECONDS = 86_400  # 24 hours


class LoginPayload(BaseModel):
    """Credentials submitted to POST /login."""

    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class AddSiteUrlPayload(BaseModel):
    """Payload for connecting a website via the single URL input box (plus optional overrides)."""

    live_url: str = Field(..., min_length=1)
    site_name: str = ""
    repo_path: str = ""
    main_branch: str = "main"
    log_file_path: str | None = None
    verify_command: str = ""
    restart_command: str | None = None
    auto_merge: bool = False
    github_repo: str = ""
    auto_push: bool = False


class UpdateSitePayload(BaseModel):
    """Payload for editing an existing website's Git/verification settings."""

    site_name: str | None = None
    repo_path: str | None = None
    main_branch: str | None = None
    log_file_path: str | None = None
    verify_command: str | None = None
    restart_command: str | None = None
    auto_merge: bool | None = None
    github_repo: str | None = None
    auto_push: bool | None = None


def sign_session_token(username: str, secret: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    """Create an HMAC-SHA256 signed session cookie value."""
    expires = int(time.time()) + ttl_seconds
    raw_payload = f"{username}|{expires}".encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_session_token(token: str | None, secret: str) -> str | None:
    """Validate an HMAC-SHA256 signed session cookie and return username if valid."""
    if not token or "." not in token or not secret:
        return None
    encoded, sig = token.split(".", 1)
    expected_sig = hmac.new(
        secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None

    padding = "=" * (-len(encoded) % 4)
    try:
        decoded = base64.urlsafe_b64decode(encoded + padding).decode("utf-8")
        username, expires_str = decoded.rsplit("|", 1)
        if int(expires_str) < int(time.time()):
            return None
        return username
    except (ValueError, UnicodeDecodeError):
        return None


def verify_admin_credentials(username: str, password: str, settings: Settings) -> bool:
    """Constant-time verification of Ignis admin credentials."""
    user_ok = hmac.compare_digest(username.strip(), settings.admin_username)
    pass_ok = hmac.compare_digest(password, settings.admin_password)
    return user_ok and pass_ok


def normalize_website_url(raw_url: str) -> str:
    """Normalize and validate an HTTP/HTTPS URL entered by the admin."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("Website URL cannot be empty.")
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Please enter a valid http:// or https:// website URL.")
    return cleaned


def generate_site_id(live_url: str, existing_ids: set[str]) -> str:
    """Create a clean unique site_id from the target hostname."""
    parsed = urlparse(live_url)
    host = (parsed.hostname or "site").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", host).strip("_")[:24] or "site"
    if slug not in existing_ids:
        return slug
    index = 2
    while f"{slug}_{index}" in existing_ids:
        index += 1
    return f"{slug}_{index}"


def render_login_page(settings: Settings, error_message: str = "") -> str:
    """Render the Ignis Admin Login HTML page."""
    error_block = (
        f'<div class="error-banner">{html.escape(error_message)}</div>'
        if error_message
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ignis — Admin Login</title>
  <style>
    :root {{
      --bg: #070b14;
      --card: rgba(15, 23, 42, 0.88);
      --border: rgba(148, 163, 184, 0.18);
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #f97316;
      --accent-2: #ef4444;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: 24px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      color: var(--text);
      background:
        radial-gradient(600px circle at 20% 20%, rgba(249, 115, 22, 0.18), transparent 60%),
        radial-gradient(500px circle at 80% 80%, rgba(239, 68, 68, 0.14), transparent 60%),
        var(--bg);
    }}
    .card {{
      width: 100%;
      max-width: 420px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 34px 30px;
      backdrop-filter: blur(14px);
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 12px;
      margin-bottom: 8px;
    }}
    .flame {{
      width: 40px;
      height: 40px;
      border-radius: 11px;
      display: grid;
      place-items: center;
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      font-weight: 800;
      font-size: 20px;
      color: #fff;
      box-shadow: 0 8px 24px rgba(249, 115, 22, 0.35);
    }}
    h1 {{
      margin: 0;
      font-size: 24px;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      margin: 4px 0 22px;
      color: var(--muted);
      font-size: 14px;
      line-height: 1.45;
    }}
    label {{
      display: block;
      margin-bottom: 6px;
      font-size: 13px;
      font-weight: 600;
      color: #cbd5e1;
    }}
    input {{
      width: 100%;
      padding: 12px 14px;
      margin-bottom: 16px;
      border-radius: 10px;
      border: 1px solid rgba(148, 163, 184, 0.25);
      background: rgba(2, 6, 23, 0.75);
      color: var(--text);
      font-size: 14px;
      outline: none;
      transition: border-color 0.15s ease;
    }}
    input:focus {{
      border-color: var(--accent);
    }}
    button {{
      width: 100%;
      padding: 12px 16px;
      border: none;
      border-radius: 10px;
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      color: #fff;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 10px 26px rgba(249, 115, 22, 0.28);
      transition: transform 0.12s ease, opacity 0.12s ease;
    }}
    button:hover {{ opacity: 0.94; transform: translateY(-1px); }}
    .error-banner {{
      margin-bottom: 16px;
      padding: 10px 12px;
      border-radius: 9px;
      background: rgba(239, 68, 68, 0.15);
      border: 1px solid rgba(239, 68, 68, 0.45);
      color: #fca5a5;
      font-size: 13px;
    }}
    .notice {{
      margin-top: 18px;
      padding: 10px 12px;
      border-radius: 9px;
      background: rgba(249, 115, 22, 0.1);
      border: 1px solid rgba(249, 115, 22, 0.35);
      color: #fdba74;
      font-size: 12px;
      line-height: 1.5;
    }}
    code {{
      background: rgba(15, 23, 42, 0.85);
      padding: 2px 5px;
      border-radius: 5px;
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="brand">
      <div class="flame">I</div>
      <div>
        <h1>Ignis</h1>
      </div>
    </div>
    <p class="subtitle">Autonomous Bug-Fixing, Verification &amp; Website Monitoring Console. Sign in as administrator to connect and monitor websites.</p>
    {error_block}
    <form id="login-form" method="post" action="/login">
      <label for="username">Admin Username</label>
      <input id="username" name="username" type="text" autocomplete="username" required value="{html.escape(settings.admin_username)}" />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" placeholder="Enter admin password" required />
      <button type="submit">Sign In to Ignis</button>
    </form>
  </main>
  <script>
    const form = document.getElementById("login-form");
    form.addEventListener("submit", async (e) => {{
      e.preventDefault();
      const username = document.getElementById("username").value;
      const password = document.getElementById("password").value;
      const resp = await fetch("/login", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ username, password }})
      }});
      if (resp.ok) {{
        window.location.href = "/dashboard";
        return;
      }}
      let msg = "Invalid username or password.";
      try {{
        const data = await resp.json();
        if (data.detail) msg = data.detail;
      }} catch (_) {{}}
      let existing = document.querySelector(".error-banner");
      if (!existing) {{
        existing = document.createElement("div");
        existing.className = "error-banner";
        form.parentNode.insertBefore(existing, form);
      }}
      existing.textContent = msg;
    }});
  </script>
</body>
</html>"""


def render_dashboard_page(username: str, settings: Settings) -> str:
    """Render the Ignis Web Console with the single URL input box and live monitoring view."""
    dev_warning = ""
    if settings.using_default_admin_password:
        dev_warning = (
            '<div class="warn-strip">'
            "Using default dev password (<code>ignis-admin</code>). "
            "Set <code>ADMIN_PASSWORD</code> in <code>.env</code> before deploying publicly."
            "</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ignis — Autonomous Agent Console</title>
  <style>
    :root {{
      --bg: #070b14;
      --surface: #0f172a;
      --surface-2: #111c34;
      --border: rgba(148, 163, 184, 0.18);
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #f97316;
      --accent-2: #ef4444;
      --green: #22c55e;
      --red: #ef4444;
      --amber: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      color: var(--text);
      background:
        radial-gradient(800px circle at 15% 0%, rgba(249, 115, 22, 0.14), transparent 55%),
        var(--bg);
    }}
    header {{
      position: sticky;
      top: 0;
      z-index: 20;
      background: rgba(7, 11, 20, 0.88);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
    }}
    .nav {{
      max-width: 1180px;
      margin: 0 auto;
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 12px;
    }}
    .flame {{
      width: 36px;
      height: 36px;
      border-radius: 10px;
      display: grid;
      place-items: center;
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      font-weight: 800;
      font-size: 18px;
      color: #fff;
      box-shadow: 0 6px 18px rgba(249, 115, 22, 0.35);
    }}
    .brand-title {{ font-size: 18px; font-weight: 800; letter-spacing: -0.02em; }}
    .brand-sub {{ font-size: 12px; color: var(--muted); }}
    .nav-right {{ display: flex; align-items: center; gap: 10px; }}
    .pill {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 11px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.8);
      color: #cbd5e1;
      text-decoration: none;
    }}
    .dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 10px var(--green);
    }}
    .btn-ghost {{
      padding: 7px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: transparent;
      color: #e2e8f0;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-ghost:hover {{ background: rgba(148, 163, 184, 0.12); }}
    .container {{
      max-width: 1180px;
      margin: 0 auto;
      padding: 26px 24px 60px;
    }}
    .warn-strip {{
      margin-bottom: 18px;
      padding: 10px 14px;
      border-radius: 10px;
      background: rgba(249, 115, 22, 0.12);
      border: 1px solid rgba(249, 115, 22, 0.35);
      color: #fdba74;
      font-size: 13px;
    }}
    .hero-card {{
      background: linear-gradient(180deg, rgba(17, 28, 52, 0.92), rgba(15, 23, 42, 0.92));
      border: 1px solid rgba(249, 115, 22, 0.28);
      border-radius: 16px;
      padding: 26px;
      margin-bottom: 24px;
      box-shadow: 0 18px 45px rgba(0, 0, 0, 0.35);
    }}
    .hero-card h2 {{ margin: 0 0 6px; font-size: 21px; }}
    .hero-card p {{ margin: 0 0 18px; color: var(--muted); font-size: 14px; }}
    .url-bar {{
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .url-bar input[type="url"], .url-bar input[type="text"] {{
      flex: 1 1 360px;
      padding: 14px 16px;
      border-radius: 11px;
      border: 1px solid rgba(148, 163, 184, 0.28);
      background: rgba(2, 6, 23, 0.85);
      color: var(--text);
      font-size: 15px;
      outline: none;
    }}
    .url-bar input:focus {{ border-color: var(--accent); }}
    .btn-primary {{
      padding: 14px 22px;
      border: none;
      border-radius: 11px;
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      color: #fff;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      white-space: nowrap;
      box-shadow: 0 10px 26px rgba(249, 115, 22, 0.28);
    }}
    .btn-primary:disabled {{ opacity: 0.6; cursor: wait; }}
    details.advanced {{
      margin-top: 14px;
      color: var(--muted);
      font-size: 13px;
    }}
    details.advanced summary {{ cursor: pointer; font-weight: 600; color: #cbd5e1; }}
    .adv-grid {{
      margin-top: 12px;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
    }}
    .adv-grid label {{ display: block; font-size: 12px; margin-bottom: 4px; color: var(--muted); }}
    .adv-grid input {{
      width: 100%;
      padding: 9px 11px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: rgba(2, 6, 23, 0.75);
      color: var(--text);
      font-size: 13px;
    }}
    .feedback {{
      margin-top: 14px;
      padding: 12px 14px;
      border-radius: 10px;
      font-size: 13px;
      display: none;
      line-height: 1.5;
    }}
    .feedback.ok {{ display: block; background: rgba(34, 197, 94, 0.12); border: 1px solid rgba(34, 197, 94, 0.35); color: #86efac; }}
    .feedback.err {{ display: block; background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(239, 68, 68, 0.4); color: #fca5a5; }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(195px, 1fr));
      gap: 14px;
      margin-bottom: 24px;
    }}
    .stat-box {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 15px 17px;
    }}
    .stat-label {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .stat-val {{ font-size: 22px; font-weight: 800; margin-top: 6px; word-break: break-word; }}
    .stat-sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; line-height: 1.4; }}
    .section-title {{ font-size: 17px; font-weight: 700; margin: 22px 0 12px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }}
    .filter-bar {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
    .filter-btn {{
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      border: 1px solid var(--border);
      background: var(--surface);
      color: #cbd5e1;
      cursor: pointer;
    }}
    .filter-btn.active {{
      border-color: var(--accent);
      background: rgba(249, 115, 22, 0.18);
      color: #fdba74;
    }}
    .sites-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(350px, 1fr));
      gap: 16px;
    }}
    .site-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 11px;
    }}
    .site-card.connected-card {{ border-color: rgba(34, 197, 94, 0.35); }}
    .site-card.disconnected-card {{ border-color: rgba(239, 68, 68, 0.32); }}
    .site-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }}
    .site-name {{ font-size: 16px; font-weight: 700; }}
    .site-id {{ font-size: 11px; padding: 3px 8px; border-radius: 6px; background: rgba(148, 163, 184, 0.14); color: #cbd5e1; font-family: monospace; }}
    .site-url {{ font-size: 13px; color: #38bdf8; word-break: break-all; text-decoration: none; }}
    .site-url:hover {{ text-decoration: underline; }}
    .badges {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .badge {{ font-size: 11px; font-weight: 700; padding: 4px 9px; border-radius: 999px; }}
    .badge-ok {{ background: rgba(34, 197, 94, 0.16); color: #4ade80; }}
    .badge-err {{ background: rgba(239, 68, 68, 0.16); color: #f87171; }}
    .badge-idle {{ background: rgba(148, 163, 184, 0.15); color: #cbd5e1; }}
    .badge-mode {{ background: rgba(249, 115, 22, 0.16); color: #fdba74; }}
    .badge-branch {{ background: rgba(56, 189, 248, 0.15); color: #7dd3fc; font-family: monospace; }}
    .badge-top {{ background: linear-gradient(135deg, rgba(249, 115, 22, 0.28), rgba(239, 68, 68, 0.28)); color: #fed7aa; border: 1px solid rgba(249, 115, 22, 0.45); }}
    .metrics-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      background: rgba(2, 6, 23, 0.45);
      border: 1px solid rgba(148, 163, 184, 0.12);
      border-radius: 10px;
      padding: 10px 12px;
    }}
    .metric-item {{ font-size: 12px; }}
    .metric-k {{ color: var(--muted); font-size: 11px; display: block; }}
    .metric-v {{ color: var(--text); font-weight: 700; margin-top: 2px; display: block; }}
    .site-meta {{ font-size: 12px; color: var(--muted); line-height: 1.5; }}
    details.site-details {{ font-size: 12px; color: var(--muted); }}
    details.site-details summary {{ cursor: pointer; color: #cbd5e1; font-weight: 600; }}
    .details-box {{
      margin-top: 8px;
      padding: 10px;
      border-radius: 8px;
      background: rgba(2, 6, 23, 0.65);
      border: 1px solid rgba(148, 163, 184, 0.14);
      line-height: 1.55;
    }}
    .site-actions {{ display: flex; gap: 8px; margin-top: 4px; flex-wrap: wrap; }}
    .btn-sm {{
      padding: 7px 11px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: #e2e8f0;
      cursor: pointer;
    }}
    .btn-sm:hover {{ border-color: var(--accent); }}
    .btn-danger:hover {{ border-color: var(--red); color: #fca5a5; }}
    .jobs-panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px 18px;
      overflow-x: auto;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }}
    pre.snippet {{
      background: #020617;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-x: auto;
      font-size: 12px;
      color: #e2e8f0;
      line-height: 1.5;
    }}
    dialog {{
      max-width: 680px;
      width: 92%;
      border: 1px solid var(--border);
      border-radius: 14px;
      background: var(--surface);
      color: var(--text);
      padding: 22px;
    }}
    dialog::backdrop {{ background: rgba(2, 6, 23, 0.78); }}
  </style>
</head>
<body>
  <header>
    <div class="nav">
      <div class="brand">
        <div class="flame">I</div>
        <div>
          <div class="brand-title">Ignis</div>
          <div class="brand-sub">Autonomous AI Bug-Fixing &amp; Website Agent</div>
        </div>
      </div>
      <div class="nav-right">
        <span class="pill"><span class="dot"></span>Watcher Active ({settings.watcher_interval_seconds}s)</span>
        <span class="pill">Admin: {html.escape(username)}</span>
        <a class="pill" href="/docs" target="_blank">API Docs</a>
        <form method="post" action="/logout" style="margin:0;">
          <button class="btn-ghost" type="submit">Sign Out</button>
        </form>
      </div>
    </div>
  </header>

  <main class="container">
    {dev_warning}

    <section class="hero-card">
      <h2>Connect Any Website to Ignis</h2>
      <p>Enter a website URL below. Ignis immediately accesses the URL, inspects its live HTTP health, registers it for 60-second autonomous monitoring, and dispatches repairs if an error is detected.</p>
      <form id="add-site-form">
        <div class="url-bar">
          <input id="live-url-input" name="live_url" type="text" placeholder="https://your-website.com" required />
          <button id="connect-btn" class="btn-primary" type="submit">Connect &amp; Monitor</button>
        </div>
        <details class="advanced">
          <summary>Advanced: Attach Local Git Repo &amp; Verify Command (optional)</summary>
          <div class="adv-grid">
            <div>
              <label for="site-name-input">Website Name (auto-detected if empty)</label>
              <input id="site-name-input" type="text" placeholder="My Production App" />
            </div>
            <div>
              <label for="repo-path-input">Local Git Repo Path</label>
              <input id="repo-path-input" type="text" placeholder="D:\\projects\\my-site" />
            </div>
            <div>
              <label for="verify-cmd-input">Verify Command</label>
              <input id="verify-cmd-input" type="text" placeholder="pytest -q or npm run build" />
            </div>
            <div>
              <label for="log-path-input">Error Log File Path</label>
              <input id="log-path-input" type="text" placeholder="/var/log/site/error.log" />
            </div>
          </div>
        </details>
      </form>
      <div id="connect-feedback" class="feedback"></div>
    </section>

    <section class="stats">
      <div class="stat-box">
        <div class="stat-label">Connection Status</div>
        <div class="stat-val" id="stat-conn">0 / 0</div>
        <div class="stat-sub" id="stat-conn-sub">0 connected · 0 disconnected</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">Most Used Website</div>
        <div class="stat-val" id="stat-most-used" style="font-size:17px;">—</div>
        <div class="stat-sub" id="stat-most-used-sub">Based on visitors, checks &amp; events</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">AI Token Usage</div>
        <div class="stat-val" id="stat-tokens">0</div>
        <div class="stat-sub" id="stat-tokens-sub">0 prompt · 0 completion</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">Website Visitors</div>
        <div class="stat-val" id="stat-visitors">0</div>
        <div class="stat-sub" id="stat-visitors-sub">0 unique · 0 active (5m)</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">Ignis Running Time</div>
        <div class="stat-val" id="stat-agent-uptime">0s</div>
        <div class="stat-sub" id="stat-jobs-sub">0 active · 0 reports</div>
      </div>
    </section>

    <div class="section-title">
      <span>Website Telemetry &amp; Connection Details</span>
      <div class="filter-bar">
        <button class="filter-btn active" id="filter-all" type="button" onclick="setSiteFilter('all')">All (0)</button>
        <button class="filter-btn" id="filter-connected" type="button" onclick="setSiteFilter('connected')">Connected Only (0)</button>
        <button class="filter-btn" id="filter-disconnected" type="button" onclick="setSiteFilter('disconnected')">Disconnected (0)</button>
        <button class="btn-sm" type="button" onclick="loadDashboard()">Refresh</button>
      </div>
    </div>
    <section id="sites-grid" class="sites-grid"></section>

    <div class="section-title"><span>Recent Autonomous Repair Jobs &amp; Diagnostics</span></div>
    <section class="jobs-panel">
      <table>
        <thead>
          <tr>
            <th>Site</th>
            <th>Status</th>
            <th>Branch / Commit</th>
            <th>Tokens / Model</th>
            <th>Details &amp; Notes</th>
            <th>Timestamp</th>
          </tr>
        </thead>
        <tbody id="jobs-tbody">
          <tr><td colspan="6" style="color:var(--muted);">No repair jobs recorded yet.</td></tr>
        </tbody>
      </table>
    </section>
  </main>

  <dialog id="snippet-dialog">
    <h3 style="margin-top:0;">Connector &amp; Visitor Tracking Snippet</h3>
    <p style="color:var(--muted);font-size:13px;">Paste this inside the <code>&lt;head&gt;</code> of your website (and redeploy it) so Ignis tracks live visitors and frontend JS errors:</p>
    <pre id="snippet-code" class="snippet"></pre>
    <p style="color:var(--muted);font-size:12px;margin:10px 0 6px;">Or use a zero-JS 1-line visitor pixel:</p>
    <pre id="pixel-code" class="snippet"></pre>
    <p style="color:#fdba74;font-size:12px;margin:10px 0 0;line-height:1.45;">
      <strong>Note:</strong> A local <code>http://127.0.0.1:8000</code> URL only receives visits from your own browser. For public visitors on Netlify or remote devices, expose Ignis via HTTPS (e.g. Cloudflare Tunnel or ngrok) and replace <code>127.0.0.1:8000</code> with that public HTTPS URL.
    </p>
    <div id="snippet-test-msg" style="font-size:12px;color:#4ade80;margin-top:8px;"></div>
    <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:14px;flex-wrap:wrap;">
      <button class="btn-sm" type="button" onclick="copySnippetCode()">Copy Script</button>
      <button class="btn-sm" type="button" onclick="testVisitFromModal()">Test Visit (+1)</button>
      <button class="btn-sm" type="button" onclick="document.getElementById('snippet-dialog').close()">Close</button>
    </div>
  </dialog>

  <dialog id="edit-site-dialog">
    <h3 style="margin-top:0;">Edit Website &amp; Auto-Fix Config</h3>
    <form id="edit-site-form" class="adv-grid" style="grid-template-columns:1fr;">
      <input id="edit-site-id" type="hidden" />
      <div>
        <label for="edit-site-name">Website Name</label>
        <input id="edit-site-name" type="text" required />
      </div>
      <div>
        <label for="edit-repo-path">Local Git Repo Path</label>
        <input id="edit-repo-path" type="text" placeholder="D:\\projects\\my-site" />
      </div>
      <div>
        <label for="edit-github-repo">GitHub Repo (for Cloud / Auto-Push, e.g. user/repo)</label>
        <input id="edit-github-repo" type="text" placeholder="raja2115/E_COMMURSE-MY-SHOP" />
      </div>
      <div>
        <label for="edit-main-branch">Main Branch</label>
        <input id="edit-main-branch" type="text" placeholder="main" />
      </div>
      <div>
        <label for="edit-verify-cmd">Verify Command (required for autonomous Git fixes)</label>
        <input id="edit-verify-cmd" type="text" placeholder="npm run build or pytest -q" />
      </div>
      <div>
        <label for="edit-log-path">Log File Path (optional)</label>
        <input id="edit-log-path" type="text" placeholder="/var/log/site/error.log" />
      </div>
      <div>
        <label for="edit-restart-cmd">Restart Command (optional)</label>
        <input id="edit-restart-cmd" type="text" placeholder="pm2 restart site" />
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <input id="edit-auto-merge" type="checkbox" style="width:auto;" />
        <label for="edit-auto-merge" style="margin:0;">Fast-forward merge verified fixes to main branch</label>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <input id="edit-auto-push" type="checkbox" style="width:auto;" />
        <label for="edit-auto-push" style="margin:0;">Auto-push verified fixes to GitHub (origin)</label>
      </div>
      <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:6px;">
        <button class="btn-sm" type="button" onclick="document.getElementById('edit-site-dialog').close()">Cancel</button>
        <button class="btn-primary" style="padding:9px 16px;font-size:13px;" type="submit">Save Changes</button>
      </div>
    </form>
  </dialog>

  <dialog id="job-report-dialog">
    <h3 id="report-title" style="margin-top:0;">Repair Job Report</h3>
    <div id="report-body" style="font-size:13px;line-height:1.55;color:#cbd5e1;"></div>
    <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:14px;">
      <button class="btn-sm" type="button" onclick="document.getElementById('job-report-dialog').close()">Close</button>
    </div>
  </dialog>

  <script>
    let currentFilter = "all";
    let lastDashboardData = null;
    let lastFetchedAtMs = Date.now();

    function escapeHtml(val) {{
      return String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function formatDuration(totalSeconds) {{
      const s = Math.max(0, Math.floor(Number(totalSeconds) || 0));
      const d = Math.floor(s / 86400);
      const h = Math.floor((s % 86400) / 3600);
      const m = Math.floor((s % 3600) / 60);
      const sec = s % 60;
      const parts = [];
      if (d > 0) parts.push(d + "d");
      if (h > 0 || d > 0) parts.push(String(h).padStart(2, "0") + "h");
      parts.push(String(m).padStart(2, "0") + "m");
      parts.push(String(sec).padStart(2, "0") + "s");
      return parts.join(" ");
    }}

    function formatTime(isoStr) {{
      if (!isoStr) return "—";
      const dt = new Date(isoStr);
      if (Number.isNaN(dt.getTime())) return isoStr;
      return dt.toLocaleString();
    }}

    function setSiteFilter(mode) {{
      currentFilter = mode;
      document.getElementById("filter-all").classList.toggle("active", mode === "all");
      document.getElementById("filter-connected").classList.toggle("active", mode === "connected");
      document.getElementById("filter-disconnected").classList.toggle("active", mode === "disconnected");
      if (lastDashboardData) renderSites(lastDashboardData);
    }}

    function showFeedback(message, isError) {{
      const el = document.getElementById("connect-feedback");
      el.className = "feedback " + (isError ? "err" : "ok");
      el.innerHTML = message;
    }}

    let snippetSiteId = "";

    function openSnippet(siteId) {{
      snippetSiteId = siteId;
      const origin = window.location.origin;
      const snippet = [
        "<script>",
        "  window.__AUTO_FIX_AGENT_CONFIG__ = {{",
        '    siteId: "' + siteId + '",',
        '    webhookUrl: "' + origin + '/webhook/error",',
        '    visitUrl: "' + origin + '/webhook/visit",',
        '    pixelUrl: "' + origin + '/pixel/visit.gif",',
        '    agentToken: "YOUR_AGENT_WEBHOOK_SECRET"',
        "  }};",
        "<\\/script>",
        '<script src="' + origin + '/connector_snippet.js"><\\/script>'
      ].join("\\n");
      document.getElementById("snippet-code").textContent = snippet;
      document.getElementById("pixel-code").textContent =
        '<img src="' + origin + '/pixel/visit.gif?site_id=' + siteId + '" alt="" style="display:none" />';
      document.getElementById("snippet-test-msg").textContent = "";
      document.getElementById("snippet-dialog").showModal();
    }}

    async function copySnippetCode() {{
      const txt = document.getElementById("snippet-code").textContent;
      try {{
        await navigator.clipboard.writeText(txt);
        document.getElementById("snippet-test-msg").textContent = "Copied snippet to clipboard.";
      }} catch (_e) {{
        document.getElementById("snippet-test-msg").textContent = "Copy failed — select and copy manually.";
      }}
    }}

    async function testVisitFromModal() {{
      if (!snippetSiteId) return;
      const resp = await fetch("/webhook/visit", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          site_id: snippetSiteId,
          visitor_id: "admin_test_browser",
          url: window.location.href
        }})
      }});
      if (resp.ok) {{
        document.getElementById("snippet-test-msg").textContent = "Recorded +1 test visit for " + snippetSiteId + ".";
        await loadDashboard();
      }} else {{
        document.getElementById("snippet-test-msg").textContent = "Visit test returned HTTP " + resp.status;
      }}
    }}

    async function probeSite(siteId) {{
      const resp = await fetch("/api/sites/" + encodeURIComponent(siteId) + "/probe", {{ method: "POST" }});
      if (resp.status === 401) {{ window.location.href = "/login"; return; }}
      await loadDashboard();
    }}

    async function disconnectSite(siteId) {{
      const resp = await fetch("/api/sites/" + encodeURIComponent(siteId) + "/disconnect", {{ method: "POST" }});
      if (resp.status === 401) {{ window.location.href = "/login"; return; }}
      await loadDashboard();
    }}

    async function reconnectSite(siteId) {{
      const resp = await fetch("/api/sites/" + encodeURIComponent(siteId) + "/connect", {{ method: "POST" }});
      if (resp.status === 401) {{ window.location.href = "/login"; return; }}
      await loadDashboard();
    }}

    async function removeSite(siteId) {{
      const resp = await fetch("/api/sites/" + encodeURIComponent(siteId), {{ method: "DELETE" }});
      if (resp.status === 401) {{ window.location.href = "/login"; return; }}
      await loadDashboard();
    }}

    function renderConnectionBadge(site) {{
      const st = site.connection_status || "PENDING";
      const probe = site.last_probe;
      if (site.enabled === false) {{
        return '<span class="badge badge-err">DISCONNECTED (Paused)</span>';
      }}
      if (st === "CONNECTED") {{
        const code = probe && probe.status_code ? ("HTTP " + probe.status_code + " · ") : "";
        return '<span class="badge badge-ok">CONNECTED (' + escapeHtml(code + site.latency_ms + "ms") + ')</span>';
      }}
      if (st === "DISCONNECTED") {{
        const err = probe && probe.status_code ? ("HTTP " + probe.status_code) : ((probe && probe.error) || "Unreachable");
        return '<span class="badge badge-err">DISCONNECTED (' + escapeHtml(err) + ')</span>';
      }}
      return '<span class="badge badge-idle">PENDING PROBE</span>';
    }}

    function renderSites(data) {{
      const grid = document.getElementById("sites-grid");
      const elapsedSec = Math.max(0, (Date.now() - lastFetchedAtMs) / 1000);

      const filtered = data.sites.filter((site) => {{
        if (currentFilter === "connected") return site.connection_status === "CONNECTED";
        if (currentFilter === "disconnected") return site.connection_status === "DISCONNECTED";
        return true;
      }});

      if (!filtered.length) {{
        const msg = currentFilter === "connected"
          ? "No websites are currently CONNECTED. Connect a live URL above or switch to All."
          : "No websites match this filter.";
        grid.innerHTML = '<div class="site-card" style="color:var(--muted);">' + msg + '</div>';
        return;
      }}

      grid.innerHTML = filtered.map((site) => {{
        const isConnected = site.connection_status === "CONNECTED";
        const cardClass = isConnected ? "connected-card" : (site.connection_status === "DISCONNECTED" ? "disconnected-card" : "");
        const liveRunning = (site.running_seconds || 0) + (isConnected ? elapsedSec : 0);
        const uptimeLabel = site.uptime_percent !== null && site.uptime_percent !== undefined
          ? (site.uptime_percent + "%")
          : "—";
        const mostUsedBadge = site.is_most_used
          ? '<span class="badge badge-top">MOST USED</span>'
          : '';
        const branchBadge = '<span class="badge badge-branch">branch: ' + escapeHtml(site.running_branch || "N/A") + (site.running_commit ? (" @" + escapeHtml(site.running_commit)) : "") + '</span>';
        const modeBadge = site.repo_path
          ? '<span class="badge badge-mode">Git Auto-Patch</span>'
          : '<span class="badge badge-idle">URL Monitor</span>';

        return (
          '<article class="site-card ' + cardClass + '">' +
            '<div class="site-top">' +
              '<div class="site-name">' + escapeHtml(site.site_name) + '</div>' +
              '<span class="site-id">' + escapeHtml(site.site_id) + '</span>' +
            '</div>' +
            '<a class="site-url" href="' + escapeHtml(site.live_url) + '" target="_blank" rel="noopener">' + escapeHtml(site.live_url) + '</a>' +
            '<div class="badges">' + renderConnectionBadge(site) + mostUsedBadge + branchBadge + modeBadge + '</div>' +

            '<div class="metrics-grid">' +
              '<div class="metric-item"><span class="metric-k">Website Running Time</span><span class="metric-v live-site-timer" data-base="' + escapeHtml(site.running_seconds || 0) + '" data-conn="' + (isConnected ? "1" : "0") + '">' + formatDuration(liveRunning) + ' (' + escapeHtml(uptimeLabel) + ')</span></div>' +
              '<div class="metric-item"><span class="metric-k">Connect Timing</span><span class="metric-v">' + escapeHtml(formatTime(site.connected_at)) + '</span></div>' +
              '<div class="metric-item"><span class="metric-k">Visitors (Total / Unique / 5m)</span><span class="metric-v">' + escapeHtml(site.total_visits) + ' / ' + escapeHtml(site.unique_visitors) + ' / ' + escapeHtml(site.active_visitors_5m) + '</span></div>' +
              '<div class="metric-item"><span class="metric-k">AI Token Usage</span><span class="metric-v">' + escapeHtml(site.total_tokens) + ' tok (' + escapeHtml(site.prompt_tokens) + 'p / ' + escapeHtml(site.completion_tokens) + 'c)</span></div>' +
            '</div>' +

            '<details class="site-details">' +
              '<summary>All Telemetry &amp; Connection Details</summary>' +
              '<div class="details-box">' +
                '<div><strong>Connection State:</strong> ' + escapeHtml(site.connection_status) + ' (Checks: ' + escapeHtml(site.successful_checks) + ' ok / ' + escapeHtml(site.failed_checks) + ' failed)</div>' +
                '<div><strong>Online Since:</strong> ' + escapeHtml(formatTime(site.online_since)) + '</div>' +
                '<div><strong>Last Checked:</strong> ' + escapeHtml(formatTime(site.last_checked_at)) + ' (' + escapeHtml(site.latency_ms) + 'ms)</div>' +
                '<div><strong>Last Connected:</strong> ' + escapeHtml(formatTime(site.last_connected_at)) + '</div>' +
                '<div><strong>Last Disconnected:</strong> ' + escapeHtml(formatTime(site.last_disconnected_at)) + '</div>' +
                '<div><strong>Active Branch:</strong> <code>' + escapeHtml(site.running_branch) + '</code> (' + escapeHtml(site.branch_source) + ')</div>' +
                '<div><strong>Errors / Repairs:</strong> ' + escapeHtml(site.total_errors) + ' errors · ' + escapeHtml(site.total_repairs) + ' repair runs</div>' +
                '<div><strong>Repo Path:</strong> <code>' + escapeHtml(site.repo_path || "URL-only mode") + '</code></div>' +
                (site.last_probe && site.last_probe.page_title ? ('<div><strong>Page Title:</strong> ' + escapeHtml(site.last_probe.page_title) + '</div>') : '') +
                (site.last_notes ? ('<div><strong>Latest Note:</strong> ' + escapeHtml(site.last_notes) + '</div>') : '') +
              '</div>' +
            '</details>' +

            '<div class="site-actions">' +
              '<button class="btn-sm" type="button" onclick="probeSite(\\'' + escapeHtml(site.site_id) + '\\')">Probe Now</button>' +
              '<button class="btn-sm" type="button" onclick="openEditModal(\\'' + escapeHtml(site.site_id) + '\\')">Edit Config</button>' +
              '<button class="btn-sm" type="button" onclick="openSnippet(\\'' + escapeHtml(site.site_id) + '\\')">Connector Snippet</button>' +
              (site.enabled === false
                ? '<button class="btn-sm" style="border-color:rgba(34,197,94,0.5);color:#4ade80;" type="button" onclick="reconnectSite(\\'' + escapeHtml(site.site_id) + '\\')">Reconnect</button>'
                : '<button class="btn-sm btn-danger" type="button" onclick="disconnectSite(\\'' + escapeHtml(site.site_id) + '\\')">Disconnect</button>') +
              '<button class="btn-sm btn-danger" type="button" onclick="removeSite(\\'' + escapeHtml(site.site_id) + '\\')">Remove</button>' +
            '</div>' +
          '</article>'
        );
      }}).join("");
    }}

    async function loadDashboard() {{
      const resp = await fetch("/api/dashboard");
      if (resp.status === 401) {{
        window.location.href = "/login";
        return;
      }}
      const data = await resp.json();
      lastDashboardData = data;
      lastFetchedAtMs = Date.now();

      document.getElementById("stat-conn").textContent = data.connected_count + " / " + data.sites.length;
      document.getElementById("stat-conn-sub").textContent = data.connected_count + " connected · " + data.disconnected_count + " disconnected";

      if (data.most_used_site) {{
        document.getElementById("stat-most-used").textContent = data.most_used_site.site_name;
        document.getElementById("stat-most-used-sub").textContent =
          data.most_used_site.total_visits + " visits · " + data.most_used_site.total_checks + " checks · " + data.most_used_site.total_errors + " errors";
      }} else {{
        document.getElementById("stat-most-used").textContent = "—";
      }}

      document.getElementById("stat-tokens").textContent = data.total_tokens.toLocaleString();
      document.getElementById("stat-tokens-sub").textContent =
        data.prompt_tokens.toLocaleString() + " prompt · " + data.completion_tokens.toLocaleString() + " completion";

      document.getElementById("stat-visitors").textContent = data.total_visits.toLocaleString();
      document.getElementById("stat-visitors-sub").textContent =
        data.total_unique_visitors + " unique · " + data.total_active_visitors_5m + " active (5m)";

      document.getElementById("stat-agent-uptime").textContent = formatDuration(data.agent_uptime_seconds);
      document.getElementById("stat-jobs-sub").textContent =
        data.active_jobs + " active · " + data.recent_results.length + " reports";

      document.getElementById("filter-all").textContent = "All (" + data.sites.length + ")";
      document.getElementById("filter-connected").textContent = "Connected Only (" + data.connected_count + ")";
      document.getElementById("filter-disconnected").textContent = "Disconnected (" + data.disconnected_count + ")";

      renderSites(data);

      const tbody = document.getElementById("jobs-tbody");
      if (!data.recent_results.length) {{
        tbody.innerHTML = '<tr><td colspan="6" style="color:var(--muted);">No repair jobs recorded yet.</td></tr>';
      }} else {{
        tbody.innerHTML = data.recent_results.slice().reverse().map((job) => {{
          const stClass = job.status === "FIXED_AND_VERIFIED" ? "badge-ok" : "badge-err";
          const patchBadge = job.patch_applied
            ? ' <span class="badge badge-ok">PATCH APPLIED</span>'
            : (job.fix_attempted ? ' <span class="badge badge-idle">ATTEMPTED</span>' : ' <span class="badge badge-idle">SKIPPED</span>');
          const pushBadge = job.pushed_to_github ? ' <span class="badge badge-ok">PUSHED</span>' : '';
          const detailText = job.fix_summary || job.notes || job.error_message || "";
          return (
            '<tr>' +
              '<td><strong>' + escapeHtml(job.site_name) + '</strong><br><span style="color:var(--muted);font-size:11px;">' + escapeHtml(job.site_id) + ' · ' + escapeHtml(job.source) + '</span></td>' +
              '<td><span class="badge ' + stClass + '">' + escapeHtml(job.status) + '</span>' + patchBadge + pushBadge + '<br><span style="color:var(--muted);font-size:11px;">' + escapeHtml(job.attempts_used) + ' attempt(s)</span></td>' +
              '<td><code>' + escapeHtml(job.branch_name || "-") + '</code><br><span style="color:var(--muted);font-size:11px;">' + escapeHtml(job.commit_sha || "") + '</span></td>' +
              '<td><strong>' + escapeHtml(job.total_tokens || 0) + ' tok</strong><br><span style="color:var(--muted);font-size:11px;">' + escapeHtml(job.model_used || "no LLM call") + '</span></td>' +
              '<td style="max-width:300px;font-size:12px;color:#cbd5e1;">' + escapeHtml(detailText) + '<div style="margin-top:6px;"><button class="btn-sm" type="button" onclick="openJobReport(\\'' + escapeHtml(job.job_id) + '\\')">View Report</button></div></td>' +
              '<td style="color:var(--muted);font-size:12px;">' + escapeHtml(formatTime(job.timestamp)) + '</td>' +
            '</tr>'
          );
        }}).join("");
      }}
    }}

    function openEditModal(siteId) {{
      if (!lastDashboardData) return;
      const site = lastDashboardData.sites.find((s) => s.site_id === siteId);
      if (!site) return;
      document.getElementById("edit-site-id").value = site.site_id;
      document.getElementById("edit-site-name").value = site.site_name || "";
      document.getElementById("edit-repo-path").value = site.repo_path || "";
      document.getElementById("edit-github-repo").value = site.github_repo || "";
      document.getElementById("edit-main-branch").value = site.main_branch || "main";
      document.getElementById("edit-verify-cmd").value = site.verify_command || "";
      document.getElementById("edit-log-path").value = site.log_file_path || "";
      document.getElementById("edit-restart-cmd").value = site.restart_command || "";
      document.getElementById("edit-auto-merge").checked = Boolean(site.auto_merge);
      document.getElementById("edit-auto-push").checked = Boolean(site.auto_push);
      document.getElementById("edit-site-dialog").showModal();
    }}

    function openJobReport(jobId) {{
      if (!lastDashboardData) return;
      const job = lastDashboardData.recent_results.find((j) => j.job_id === jobId);
      if (!job) return;
      document.getElementById("report-title").textContent = job.site_name + " — " + job.status;
      const traceHtml = (job.execution_trace || []).length
        ? '<h4>Backend Execution Trace</h4><ol style="margin:6px 0 12px 18px;padding:0;">' +
          job.execution_trace.map((step) =>
            '<li><code>' + escapeHtml(step.step) + '</code> [' + escapeHtml(step.status) + ']: ' + escapeHtml(step.detail) + '</li>'
          ).join("") + '</ol>'
        : '';
      document.getElementById("report-body").innerHTML =
        '<div><strong>Fix Attempted:</strong> ' + (job.fix_attempted ? 'Yes' : 'No') + ' &nbsp;|&nbsp; <strong>Patch Applied:</strong> ' + (job.patch_applied ? 'Yes' : 'No') + '</div>' +
        '<div><strong>Target Files:</strong> <code>' + escapeHtml((job.target_files || []).join(", ") || "None") + '</code></div>' +
        '<div><strong>Error:</strong> ' + escapeHtml(job.error_message || "N/A") + '</div>' +
        '<div><strong>Root Cause:</strong> ' + escapeHtml(job.root_cause || "N/A") + '</div>' +
        '<div><strong>Fix Summary:</strong> ' + escapeHtml(job.fix_summary || "N/A") + '</div>' +
        '<div><strong>Notes:</strong> ' + escapeHtml(job.notes || "None") + '</div>' +
        '<div><strong>Tokens:</strong> ' + escapeHtml(job.total_tokens || 0) + ' (' + escapeHtml(job.prompt_tokens || 0) + ' prompt / ' + escapeHtml(job.completion_tokens || 0) + ' completion)</div>' +
        '<div><strong>Modified Files:</strong> <code>' + escapeHtml((job.modified_files || []).join(", ") || "None") + '</code></div>' +
        '<div><strong>Pushed to GitHub:</strong> ' + (job.pushed_to_github ? 'Yes' : 'No') + '</div>' +
        traceHtml +
        (job.push_output ? ('<h4>GitHub Push Output</h4><pre class="snippet">' + escapeHtml(job.push_output) + '</pre>') : '') +
        (job.git_diff ? ('<h4>Unified Git Diff</h4><pre class="snippet">' + escapeHtml(job.git_diff) + '</pre>') : '') +
        (job.verify_output ? ('<h4>Verification Output (<code>' + escapeHtml(job.verify_command || "") + '</code>)</h4><pre class="snippet">' + escapeHtml(job.verify_output) + '</pre>') : '');
      document.getElementById('job-report-dialog').showModal();
    }}

    document.getElementById("edit-site-form").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const siteId = document.getElementById("edit-site-id").value;
      const payload = {{
        site_name: document.getElementById("edit-site-name").value.trim(),
        repo_path: document.getElementById("edit-repo-path").value.trim(),
        github_repo: document.getElementById("edit-github-repo").value.trim(),
        main_branch: document.getElementById("edit-main-branch").value.trim() || "main",
        verify_command: document.getElementById("edit-verify-cmd").value.trim(),
        log_file_path: document.getElementById("edit-log-path").value.trim() || null,
        restart_command: document.getElementById("edit-restart-cmd").value.trim() || null,
        auto_merge: document.getElementById("edit-auto-merge").checked,
        auto_push: document.getElementById("edit-auto-push").checked
      }};
      const resp = await fetch("/api/sites/" + encodeURIComponent(siteId), {{
        method: "PATCH",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(payload)
      }});
      if (resp.status === 401) {{ window.location.href = "/login"; return; }}
      document.getElementById("edit-site-dialog").close();
      await loadDashboard();
    }});

    // Live 1-second timer tick for website & agent running durations
    setInterval(() => {{
      if (!lastDashboardData) return;
      const elapsedSec = Math.max(0, (Date.now() - lastFetchedAtMs) / 1000);
      document.getElementById("stat-agent-uptime").textContent = formatDuration((lastDashboardData.agent_uptime_seconds || 0) + elapsedSec);
      document.querySelectorAll(".live-site-timer").forEach((el) => {{
        if (el.getAttribute("data-conn") === "1") {{
          const base = Number(el.getAttribute("data-base") || 0);
          const suffix = el.textContent.includes("(") ? (" (" + el.textContent.split("(")[1]) : "";
          el.textContent = formatDuration(base + elapsedSec) + suffix;
        }}
      }});
    }}, 1000);

    document.getElementById("add-site-form").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const btn = document.getElementById("connect-btn");
      btn.disabled = true;
      btn.textContent = "Connecting...";
      try {{
        const payload = {{
          live_url: document.getElementById("live-url-input").value.trim(),
          site_name: document.getElementById("site-name-input").value.trim(),
          repo_path: document.getElementById("repo-path-input").value.trim(),
          verify_command: document.getElementById("verify-cmd-input").value.trim(),
          log_file_path: document.getElementById("log-path-input").value.trim() || null
        }};
        const resp = await fetch("/api/sites", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(payload)
        }});
        if (resp.status === 401) {{ window.location.href = "/login"; return; }}
        const data = await resp.json();
        if (!resp.ok) {{
          showFeedback(escapeHtml(data.detail || "Failed to connect website."), true);
          return;
        }}
        const probe = data.probe || {{}};
        const probeSummary = probe.ok
          ? ("Reached with HTTP " + probe.status_code + " in " + probe.latency_ms + "ms" + (probe.page_title ? (" — Title: <strong>" + escapeHtml(probe.page_title) + "</strong>") : ""))
          : ("Probe reported: " + escapeHtml(probe.error || ("HTTP " + probe.status_code)) + " — Ignis auto-dispatched an investigation.");
        showFeedback(
          "Connected <strong>" + escapeHtml(data.site.site_name) + "</strong> (<code>" + escapeHtml(data.site.site_id) + "</code>). " + probeSummary,
          false
        );
        document.getElementById("live-url-input").value = "";
        await loadDashboard();
      }} catch (err) {{
        showFeedback("Network error while connecting website: " + escapeHtml(err), true);
      }} finally {{
        btn.disabled = false;
        btn.textContent = "Connect & Monitor";
      }}
    }});

    loadDashboard();
    setInterval(loadDashboard, 15000);
  </script>
</body>
</html>"""


def _require_admin_user(request: Request, settings: Settings) -> str:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    username = verify_session_token(token, settings.admin_session_secret)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required.",
        )
    return username


def create_ignis_router(
    settings: Settings,
    coordinator: Any,
    watcher: Any,
    sites_path: str | Any = None,
) -> APIRouter:
    """Create the FastAPI APIRouter for the Ignis Admin Login and Website Console."""
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def root_redirect(request: Request) -> RedirectResponse:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        target = (
            "/dashboard"
            if verify_session_token(token, settings.admin_session_secret)
            else "/login"
        )
        return RedirectResponse(url=target, status_code=status.HTTP_302_FOUND)

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if verify_session_token(token, settings.admin_session_secret):
            return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
        return HTMLResponse(content=render_login_page(settings))

    @router.post("/login")
    async def login_submit(payload: LoginPayload, response: Response) -> dict[str, Any]:
        if not verify_admin_credentials(payload.username, payload.password, settings):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin username or password.",
            )
        token = sign_session_token(payload.username.strip(), settings.admin_session_secret)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
            path="/",
        )
        return {"ok": True, "username": payload.username.strip()}

    @router.post("/logout")
    async def logout() -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    @router.get("/dashboard", response_class=HTMLResponse)
    async def dashboard_page(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = verify_session_token(token, settings.admin_session_secret)
        if not username:
            return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
        return HTMLResponse(content=render_dashboard_page(username=username, settings=settings))

    @router.get("/api/dashboard")
    async def api_dashboard(request: Request) -> dict[str, Any]:
        _require_admin_user(request, settings)
        sites_list: list[dict[str, Any]] = []
        total_prompt = 0
        total_completion = 0
        total_tokens = 0
        total_visits = 0
        total_unique_visitors = 0
        total_active_5m = 0
        connected_count = 0
        disconnected_count = 0

        for site in coordinator.sites.values():
            tel = coordinator.get_telemetry(site.site_id).snapshot()
            branch_info = await asyncio.to_thread(
                get_live_git_branch, site.repo_path, site.main_branch
            )
            if tel["connection_status"] == "CONNECTED":
                connected_count += 1
            elif tel["connection_status"] == "DISCONNECTED":
                disconnected_count += 1

            total_prompt += tel["prompt_tokens"]
            total_completion += tel["completion_tokens"]
            total_tokens += tel["total_tokens"]
            total_visits += tel["total_visits"]
            total_unique_visitors += tel["unique_visitors"]
            total_active_5m += tel["active_visitors_5m"]

            sites_list.append(
                {
                    "site_id": site.site_id,
                    "site_name": site.site_name,
                    "live_url": site.live_url,
                    "repo_path": site.repo_path,
                    "main_branch": site.main_branch,
                    "log_file_path": site.log_file_path,
                    "verify_command": site.verify_command,
                    "restart_command": site.restart_command,
                    "auto_merge": site.auto_merge,
                    "github_repo": site.github_repo,
                    "auto_push": site.auto_push,
                    "enabled": site.enabled,
                    "running_branch": branch_info["branch"],
                    "running_commit": branch_info["commit"],
                    "branch_source": branch_info["source"],
                    "last_probe": watcher.last_probes.get(site.site_id),
                    "is_most_used": False,
                    **tel,
                }
            )

        most_used_site: dict[str, Any] | None = None
        if sites_list:
            top = max(
                sites_list,
                key=lambda s: (
                    1 if s["connection_status"] == "CONNECTED" else 0,
                    s["usage_score"],
                    s["total_visits"],
                    s["total_checks"],
                ),
            )
            top["is_most_used"] = True
            most_used_site = {
                "site_id": top["site_id"],
                "site_name": top["site_name"],
                "total_visits": top["total_visits"],
                "total_checks": top["total_checks"],
                "total_errors": top["total_errors"],
                "usage_score": top["usage_score"],
            }

        agent_uptime = round(max(0.0, time.monotonic() - coordinator.agent_started_mono), 1)
        return {
            "sites": sites_list,
            "connected_count": connected_count,
            "disconnected_count": disconnected_count,
            "most_used_site": most_used_site,
            "total_tokens": total_tokens,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "total_visits": total_visits,
            "total_unique_visitors": total_unique_visitors,
            "total_active_visitors_5m": total_active_5m,
            "agent_started_at": coordinator.agent_started_at,
            "agent_uptime_seconds": agent_uptime,
            "active_jobs": len(coordinator.active_tasks),
            "dedup_cache_entries": await coordinator.dedup.size(),
            "dedup_events": coordinator.dedup_events,
            "recent_results": coordinator.recent_results,
        }

    @router.post("/api/sites", status_code=status.HTTP_201_CREATED)
    async def api_add_site(
        payload: AddSiteUrlPayload, request: Request
    ) -> dict[str, Any]:
        _require_admin_user(request, settings)
        try:
            normalized_url = normalize_website_url(payload.live_url)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        existing_ids = set(coordinator.sites.keys())
        site_id = generate_site_id(normalized_url, existing_ids)
        parsed = urlparse(normalized_url)
        fallback_name = parsed.hostname or site_id

        site = SiteConfig(
            site_id=site_id,
            site_name=payload.site_name.strip() or fallback_name,
            repo_path=payload.repo_path.strip(),
            main_branch=payload.main_branch.strip() or "main",
            live_url=normalized_url,
            log_file_path=payload.log_file_path,
            verify_command=payload.verify_command.strip(),
            restart_command=payload.restart_command,
            auto_merge=payload.auto_merge,
            connected_at=datetime.now(timezone.utc).isoformat(),
        )

        # Register telemetry with connected_at, then probe immediately
        coordinator.get_telemetry(site.site_id)
        probe = await watcher.probe_site_now(site, trigger_on_error=False)
        if not payload.site_name.strip() and probe.get("page_title"):
            site.site_name = str(probe["page_title"])[:80]

        coordinator.add_site(site, sites_path=sites_path)

        # Trigger automatic bug repair if the initial probe found 5xx or unreachable error
        if not probe.get("ok"):
            await watcher.handle_failed_probe(site, probe)

        return {"site": site.model_dump(), "probe": probe}

    @router.patch("/api/sites/{site_id}")
    async def api_update_site(
        site_id: str, payload: UpdateSitePayload, request: Request
    ) -> dict[str, Any]:
        _require_admin_user(request, settings)
        if site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown site_id: {site_id}"
            )
        updates = payload.model_dump(exclude_none=True)
        updated = coordinator.update_site(site_id, updates, sites_path=sites_path)
        return {"site": updated.model_dump()}

    @router.post("/api/sites/{site_id}/disconnect")
    async def api_disconnect_site(site_id: str, request: Request) -> dict[str, Any]:
        _require_admin_user(request, settings)
        if site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown site_id: {site_id}"
            )
        updated = coordinator.set_site_enabled(site_id, False, sites_path=sites_path)
        return {"site": updated.model_dump(), "status": "disconnected"}

    @router.post("/api/sites/{site_id}/connect")
    async def api_reconnect_site(site_id: str, request: Request) -> dict[str, Any]:
        _require_admin_user(request, settings)
        if site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown site_id: {site_id}"
            )
        updated = coordinator.set_site_enabled(site_id, True, sites_path=sites_path)
        probe = await watcher.probe_site_now(updated, trigger_on_error=True)
        return {"site": updated.model_dump(), "probe": probe, "status": "connected"}

    @router.post("/api/sites/{site_id}/probe")
    async def api_probe_site(site_id: str, request: Request) -> dict[str, Any]:
        _require_admin_user(request, settings)
        site = coordinator.sites.get(site_id)
        if site is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown site_id: {site_id}"
            )
        probe = await watcher.probe_site_now(site, trigger_on_error=True)
        return {"site_id": site_id, "probe": probe}

    @router.delete("/api/sites/{site_id}")
    async def api_remove_site(site_id: str, request: Request) -> dict[str, Any]:
        _require_admin_user(request, settings)
        if site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown site_id: {site_id}"
            )
        coordinator.remove_site(site_id, sites_path=sites_path)
        watcher.last_probes.pop(site_id, None)
        return {"removed": site_id}

    return router
