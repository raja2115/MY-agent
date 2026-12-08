"""
Drop-in Flask Error Reporting Connector for the Autonomous Bug-Fixing Agent.

Usage inside any of your Flask websites:
    from flask import Flask
    from connector_flask import attach_error_agent

    app = Flask(__name__)
    attach_error_agent(
        app,
        site_id="site_1",
        webhook_url="http://127.0.0.1:8000/webhook/error",
        agent_token="your-AGENT_WEBHOOK_SECRET",
    )
"""

from __future__ import annotations

import json
import os
import threading
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException


def _post_error_async(webhook_url: str, agent_token: str, payload: dict[str, Any]) -> None:
    """Send error payload to the central agent in a daemon thread without blocking Flask."""

    def _worker() -> None:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Agent-Token": agent_token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            # Never crash the host website if the central agent is unreachable
            pass

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()


def attach_error_agent(
    app: Flask,
    site_id: str | None = None,
    webhook_url: str | None = None,
    agent_token: str | None = None,
) -> None:
    """Register a Flask global exception handler that reports crashes to the agent."""
    resolved_site_id = site_id or os.getenv("AGENT_SITE_ID", "site_1")
    resolved_url = webhook_url or os.getenv(
        "AGENT_WEBHOOK_URL", "http://127.0.0.1:8000/webhook/error"
    )
    resolved_token = agent_token or os.getenv("AGENT_WEBHOOK_SECRET", "")

    @app.errorhandler(Exception)
    def handle_unhandled_exception(exc: Exception):
        # Preserve standard 4xx HTTP responses (e.g., 404 Not Found) without flagging as crashes
        if isinstance(exc, HTTPException) and exc.code is not None and exc.code < 500:
            return exc

        error_type = (
            "api_500"
            if (request.path.startswith("/api") or request.is_json)
            else "backend_exception"
        )
        payload = {
            "site_id": resolved_site_id,
            "error_type": error_type,
            "error_message": f"{type(exc).__name__}: {exc}",
            "stack_trace": traceback.format_exc(),
            "url": request.url,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        _post_error_async(resolved_url, resolved_token, payload)

        if request.path.startswith("/api") or request.is_json:
            return jsonify({"error": "Internal Server Error"}), 500
        return "Internal Server Error", 500
