"""FastAPI webhook server and 60-second multi-site background active watcher."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from agent import (
    DEFAULT_SITES_PATH,
    BugFixAgent,
    BugReport,
    FixResult,
    Settings,
    SiteConfig,
    compute_error_hash,
    get_live_git_branch,
    load_settings,
    load_sites_config,
    save_sites_config,
)
from notifier import EmailNotifier
from web_ui import create_ignis_router

logger = logging.getLogger("auto_fix_agent.main")


class WebhookErrorPayload(BaseModel):
    """Schema for incoming real-time error webhooks on POST /webhook/error."""

    site_id: str = Field(..., min_length=1)
    error_type: str = "frontend_js"
    error_message: str = Field(..., min_length=1)
    stack_trace: str = ""
    url: str = ""
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class VisitPayload(BaseModel):
    """Schema for live visitor beacon reports on POST /webhook/visit."""

    site_id: str = Field(..., min_length=1)
    visitor_id: str = "anon"
    url: str = ""
    referrer: str = ""
    token: str | None = None
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


@dataclass
class SiteTelemetry:
    """Live connection timing, uptime, visitor, and AI token usage stats per website."""

    connected_at: str
    status: str = "PENDING"
    online_since_mono: float | None = None
    online_since_iso: str = ""
    accumulated_online_seconds: float = 0.0
    last_online_tick_mono: float | None = None
    last_checked_at: str = ""
    last_connected_at: str = ""
    last_disconnected_at: str = ""
    last_latency_ms: int = 0
    total_checks: int = 0
    successful_checks: int = 0
    failed_checks: int = 0
    total_visits: int = 0
    unique_visitors: set[str] = field(default_factory=set)
    visitor_last_seen: dict[str, float] = field(default_factory=dict)
    last_visit_at: str = ""
    total_errors: int = 0
    total_repairs: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    last_model: str = ""
    last_notes: str = ""

    def record_probe(
        self, ok: bool, latency_ms: int, checked_at: str, note: str = ""
    ) -> None:
        now = time.monotonic()
        if self.status == "CONNECTED" and self.last_online_tick_mono is not None:
            self.accumulated_online_seconds += max(0.0, now - self.last_online_tick_mono)

        self.total_checks += 1
        self.last_latency_ms = latency_ms
        self.last_checked_at = checked_at
        if note:
            self.last_notes = note

        if ok:
            self.successful_checks += 1
            if self.status != "CONNECTED":
                self.online_since_mono = now
                self.online_since_iso = checked_at
            self.status = "CONNECTED"
            self.last_connected_at = checked_at
            self.last_online_tick_mono = now
        else:
            self.failed_checks += 1
            self.status = "DISCONNECTED"
            self.online_since_mono = None
            self.online_since_iso = ""
            self.last_online_tick_mono = None
            self.last_disconnected_at = checked_at

    def mark_disconnected(self, reason: str = "Disconnected by admin") -> None:
        """Pause live monitoring and mark the site disconnected manually."""
        now = time.monotonic()
        if self.status == "CONNECTED" and self.last_online_tick_mono is not None:
            self.accumulated_online_seconds += max(0.0, now - self.last_online_tick_mono)
        self.status = "DISCONNECTED"
        self.online_since_mono = None
        self.online_since_iso = ""
        self.last_online_tick_mono = None
        self.last_disconnected_at = datetime.now(timezone.utc).isoformat()
        self.last_notes = reason

    def record_visit(self, visitor_id: str, timestamp: str) -> None:
        now = time.monotonic()
        vid = (visitor_id or "anon").strip()[:120]
        self.total_visits += 1
        self.unique_visitors.add(vid)
        self.visitor_last_seen[vid] = now
        self.last_visit_at = timestamp
        # Prune active visitors older than 1 hour from sliding map
        if len(self.visitor_last_seen) > 2000:
            cutoff = now - 3600
            self.visitor_last_seen = {
                k: ts for k, ts in self.visitor_last_seen.items() if ts >= cutoff
            }

    def record_repair(self, result: FixResult) -> None:
        self.total_repairs += 1
        if isinstance(result.prompt_tokens, (int, float)):
            self.prompt_tokens += int(result.prompt_tokens)
        if isinstance(result.completion_tokens, (int, float)):
            self.completion_tokens += int(result.completion_tokens)
        if isinstance(result.total_tokens, (int, float)):
            self.total_tokens += int(result.total_tokens)
        if isinstance(result.model_used, str) and result.model_used:
            self.last_model = result.model_used
        if isinstance(result.notes, str) and result.notes:
            self.last_notes = result.notes

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        running_seconds = self.accumulated_online_seconds
        continuous_seconds = 0.0
        if self.status == "CONNECTED":
            if self.last_online_tick_mono is not None:
                running_seconds += max(0.0, now - self.last_online_tick_mono)
            if self.online_since_mono is not None:
                continuous_seconds = max(0.0, now - self.online_since_mono)

        active_5m = sum(
            1 for ts in self.visitor_last_seen.values() if (now - ts) <= 300.0
        )
        uptime_pct = (
            round((self.successful_checks / self.total_checks) * 100.0, 1)
            if self.total_checks > 0
            else None
        )
        usage_score = (
            (self.total_visits * 3) + (self.total_errors * 2) + self.total_checks
        )
        return {
            "connection_status": self.status,
            "connected_at": self.connected_at,
            "online_since": self.online_since_iso,
            "running_seconds": round(running_seconds, 1),
            "continuous_uptime_seconds": round(continuous_seconds, 1),
            "uptime_percent": uptime_pct,
            "last_checked_at": self.last_checked_at,
            "last_connected_at": self.last_connected_at,
            "last_disconnected_at": self.last_disconnected_at,
            "latency_ms": self.last_latency_ms,
            "total_checks": self.total_checks,
            "successful_checks": self.successful_checks,
            "failed_checks": self.failed_checks,
            "total_visits": self.total_visits,
            "unique_visitors": len(self.unique_visitors),
            "active_visitors_5m": active_5m,
            "last_visit_at": self.last_visit_at,
            "total_errors": self.total_errors,
            "total_repairs": self.total_repairs,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "last_model": self.last_model,
            "last_notes": self.last_notes,
            "usage_score": usage_score,
        }

    def to_persisted(self) -> dict[str, Any]:
        return {
            "connected_at": self.connected_at,
            "accumulated_online_seconds": round(self.accumulated_online_seconds, 1),
            "last_connected_at": self.last_connected_at,
            "last_disconnected_at": self.last_disconnected_at,
            "total_checks": self.total_checks,
            "successful_checks": self.successful_checks,
            "failed_checks": self.failed_checks,
            "total_visits": self.total_visits,
            "unique_visitors": sorted(self.unique_visitors)[-5000:],
            "last_visit_at": self.last_visit_at,
            "total_errors": self.total_errors,
            "total_repairs": self.total_repairs,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "last_model": self.last_model,
            "last_notes": self.last_notes,
        }

    def load_persisted(self, data: dict[str, Any]) -> None:
        if data.get("connected_at"):
            self.connected_at = str(data["connected_at"])
        self.accumulated_online_seconds = float(data.get("accumulated_online_seconds", 0.0))
        self.last_connected_at = str(data.get("last_connected_at", ""))
        self.last_disconnected_at = str(data.get("last_disconnected_at", ""))
        self.total_checks = int(data.get("total_checks", 0))
        self.successful_checks = int(data.get("successful_checks", 0))
        self.failed_checks = int(data.get("failed_checks", 0))
        self.total_visits = int(data.get("total_visits", 0))
        self.unique_visitors = set(data.get("unique_visitors") or [])
        self.last_visit_at = str(data.get("last_visit_at", ""))
        self.total_errors = int(data.get("total_errors", 0))
        self.total_repairs = int(data.get("total_repairs", 0))
        self.prompt_tokens = int(data.get("prompt_tokens", 0))
        self.completion_tokens = int(data.get("completion_tokens", 0))
        self.total_tokens = int(data.get("total_tokens", 0))
        self.last_model = str(data.get("last_model", ""))
        if not self.last_notes and data.get("last_notes"):
            self.last_notes = str(data["last_notes"])


class DeduplicationCache:
    """Cooldown cache preventing repeated processing of identical errors."""

    def __init__(self, cooldown_seconds: int = 1800) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._seen: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def should_process(self, error_hash: str) -> bool:
        """Return True and record timestamp if error_hash is outside cooldown window."""
        now = time.monotonic()
        async with self._lock:
            self._prune(now)
            last_seen = self._seen.get(error_hash)
            if last_seen is not None and (now - last_seen) < self.cooldown_seconds:
                return False
            self._seen[error_hash] = now
            return True

    async def size(self) -> int:
        now = time.monotonic()
        async with self._lock:
            self._prune(now)
            return len(self._seen)

    def _prune(self, now: float) -> None:
        expired = [
            key
            for key, ts in self._seen.items()
            if (now - ts) >= self.cooldown_seconds
        ]
        for key in expired:
            del self._seen[key]


def parse_log_errors(new_text: str) -> list[tuple[str, str]]:
    """Extract (error_message, stack_trace) pairs from newly tailed log lines."""
    if not new_text.strip():
        return []

    lines = new_text.splitlines()
    results: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "Traceback (most recent call last):" in line:
            tb_lines = [line]
            i += 1
            while i < len(lines):
                curr = lines[i]
                tb_lines.append(curr)
                i += 1
                # Python tracebacks end at the first non-indented exception line after 'File ...'
                if (
                    curr.strip()
                    and not curr.startswith((" ", "\t", "File ", "During handling", "The above exception"))
                    and re.match(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning)?(?::.*)?$", curr.strip())
                ):
                    break
            tb_text = "\n".join(tb_lines)
            err_msg = tb_lines[-1].strip() if tb_lines else "Unhandled Python traceback"
            results.append((err_msg, tb_text))
            continue

        if re.search(r"\b(ERROR|CRITICAL|FATAL|UnhandledPromiseRejection|Uncaught)\b", line):
            results.append((line.strip()[:500], line.strip()))
        i += 1

    return results


class RepairCoordinator:
    """Coordinates deduplication, per-site locking, agent execution, and email reporting."""

    def __init__(
        self,
        settings: Settings,
        sites: dict[str, SiteConfig],
        agent: BugFixAgent,
        notifier: EmailNotifier,
        telemetry_path: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.sites = sites
        self.agent = agent
        self.notifier = notifier
        self.telemetry_path = Path(telemetry_path) if telemetry_path else None
        self.dedup = DeduplicationCache(cooldown_seconds=settings.dedup_cooldown_seconds)
        self.site_locks: dict[str, asyncio.Lock] = {
            site_id: asyncio.Lock() for site_id in sites
        }
        now_iso = datetime.now(timezone.utc).isoformat()
        self.agent_started_at = now_iso
        self.agent_started_mono = time.monotonic()
        self.telemetry: dict[str, SiteTelemetry] = {
            site_id: SiteTelemetry(
                connected_at=site.connected_at or now_iso,
                status="PENDING" if site.enabled else "DISCONNECTED",
                last_notes="" if site.enabled else "Disconnected by admin",
            )
            for site_id, site in sites.items()
        }
        self._load_telemetry()
        self.active_tasks: set[asyncio.Task[Any]] = set()
        self.recent_results: list[dict[str, Any]] = []
        self.dedup_events: list[dict[str, Any]] = []

    def _load_telemetry(self) -> None:
        if not self.telemetry_path or not self.telemetry_path.is_file():
            return
        try:
            raw = json.loads(self.telemetry_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for site_id, item in raw.items():
                    if site_id in self.telemetry and isinstance(item, dict):
                        self.telemetry[site_id].load_persisted(item)
        except Exception as exc:
            logger.warning("Failed loading telemetry state: %s", exc)

    def _save_telemetry(self) -> None:
        if not self.telemetry_path:
            return
        try:
            payload = {
                site_id: tel.to_persisted()
                for site_id, tel in self.telemetry.items()
            }
            self.telemetry_path.write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Failed saving telemetry state: %s", exc)

    def get_telemetry(self, site_id: str) -> SiteTelemetry:
        tel = self.telemetry.get(site_id)
        if tel is None:
            site = self.sites.get(site_id)
            tel = SiteTelemetry(
                connected_at=(
                    site.connected_at
                    if site and site.connected_at
                    else datetime.now(timezone.utc).isoformat()
                )
            )
            self.telemetry[site_id] = tel
        return tel

    def record_visit(self, site_id: str, visitor_id: str, timestamp: str) -> bool:
        site = self.sites.get(site_id)
        if site is None:
            raise KeyError(f"Unknown site_id: {site_id}")
        if not site.enabled:
            return False
        self.get_telemetry(site_id).record_visit(visitor_id, timestamp)
        self._save_telemetry()
        return True

    async def submit_bug(
        self, bug: BugReport, source: str = "webhook"
    ) -> dict[str, Any]:
        """Deduplicate and schedule bug repair in the background."""
        site = self.sites.get(bug.site_id)
        if site is None:
            raise KeyError(f"Unknown site_id: {bug.site_id}")
        if not site.enabled:
            logger.info("Ignored %s bug for disconnected site %s", source, bug.site_id)
            return {"status": "disconnected", "site_id": bug.site_id}

        self.get_telemetry(bug.site_id).total_errors += 1
        error_hash = compute_error_hash(
            bug.site_id, bug.error_message, bug.stack_trace, bug.error_type
        )
        accepted = await self.dedup.should_process(error_hash)
        if not accepted:
            logger.info(
                "Deduplicated %s bug for %s (hash=%s)",
                source,
                bug.site_id,
                error_hash[:12],
            )
            self.dedup_events.append(
                {
                    "site_id": bug.site_id,
                    "source": source,
                    "error_hash": error_hash[:12],
                    "error_message": bug.error_message[:160],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            if len(self.dedup_events) > 50:
                self.dedup_events = self.dedup_events[-50:]
            return {
                "status": "deduplicated",
                "site_id": bug.site_id,
                "error_hash": error_hash,
            }

        job_id = uuid.uuid4().hex[:12]
        task = asyncio.create_task(
            self._run_repair_job(job_id=job_id, site=site, bug=bug, source=source)
        )
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

        logger.info(
            "Queued repair job %s from %s for %s (%s)",
            job_id,
            source,
            bug.site_id,
            error_hash[:12],
        )
        return {
            "status": "queued",
            "job_id": job_id,
            "site_id": bug.site_id,
            "error_hash": error_hash,
        }

    async def _run_repair_job(
        self, job_id: str, site: SiteConfig, bug: BugReport, source: str
    ) -> None:
        lock = self.site_locks.setdefault(site.site_id, asyncio.Lock())
        async with lock:
            logger.info(
                "Starting repair job %s for %s (source=%s)",
                job_id,
                site.site_id,
                source,
            )
            result: FixResult = await asyncio.to_thread(self.agent.process_bug, site, bug)
            await asyncio.to_thread(self.notifier.send_report, result)
            self.get_telemetry(site.site_id).record_repair(result)
            self._save_telemetry()

            branch_info = await asyncio.to_thread(
                get_live_git_branch, site.repo_path, site.main_branch
            )

            self.recent_results.append(
                {
                    "job_id": job_id,
                    "source": source,
                    "site_id": result.site_id,
                    "site_name": result.site_name,
                    "status": result.status,
                    "branch_name": result.branch_name or branch_info["branch"],
                    "commit_sha": result.commit_sha or branch_info["commit"],
                    "attempts_used": result.attempts_used,
                    "fix_attempted": result.fix_attempted,
                    "patch_applied": result.patch_applied,
                    "target_files": result.target_files,
                    "execution_trace": result.execution_trace,
                    "model_used": result.model_used,
                    "prompt_tokens": result.prompt_tokens,
                    "completion_tokens": result.completion_tokens,
                    "total_tokens": result.total_tokens,
                    "error_message": result.error_message,
                    "stack_trace": result.stack_trace[:4000],
                    "root_cause": result.root_cause,
                    "fix_summary": result.fix_summary,
                    "modified_files": result.modified_files,
                    "git_diff": result.git_diff[:12000],
                    "verify_command": result.verify_command,
                    "verify_output": result.verify_output[:8000],
                    "pushed_to_github": result.pushed_to_github,
                    "push_output": result.push_output[:2000],
                    "pr_url_hint": result.pr_url_hint,
                    "restart_output": result.restart_output[:2000],
                    "notes": result.notes,
                    "timestamp": result.timestamp,
                }
            )
            if len(self.recent_results) > 50:
                self.recent_results = self.recent_results[-50:]

    def add_site(
        self, site: SiteConfig, sites_path: str | Path | None = None
    ) -> None:
        """Register a new website dynamically and persist it to sites.json."""
        if not site.connected_at:
            site.connected_at = datetime.now(timezone.utc).isoformat()
        self.sites[site.site_id] = site
        self.site_locks.setdefault(site.site_id, asyncio.Lock())
        self.telemetry.setdefault(
            site.site_id, SiteTelemetry(connected_at=site.connected_at)
        )
        if sites_path is not None:
            save_sites_config(self.sites, sites_path=sites_path)

    def update_site(
        self,
        site_id: str,
        updates: dict[str, Any],
        sites_path: str | Path | None = None,
    ) -> SiteConfig:
        """Update an existing site's configuration and persist sites.json."""
        existing = self.sites.get(site_id)
        if existing is None:
            raise KeyError(f"Unknown site_id: {site_id}")
        merged = existing.model_copy(update=updates)
        self.sites[site_id] = merged
        if sites_path is not None:
            save_sites_config(self.sites, sites_path=sites_path)
        return merged

    def set_site_enabled(
        self,
        site_id: str,
        enabled: bool,
        sites_path: str | Path | None = None,
    ) -> SiteConfig:
        """Disconnect (pause) or reconnect (resume) monitoring for a site."""
        updates: dict[str, Any] = {"enabled": enabled}
        if enabled:
            updates["connected_at"] = datetime.now(timezone.utc).isoformat()
        updated = self.update_site(site_id, updates, sites_path=sites_path)
        tel = self.get_telemetry(site_id)
        if not enabled:
            tel.mark_disconnected("Disconnected by admin")
        else:
            tel.connected_at = updated.connected_at
            tel.last_notes = ""
        return updated

    def remove_site(
        self, site_id: str, sites_path: str | Path | None = None
    ) -> None:
        """Remove a website from active monitoring and persist sites.json."""
        self.sites.pop(site_id, None)
        self.site_locks.pop(site_id, None)
        self.telemetry.pop(site_id, None)
        if sites_path is not None:
            save_sites_config(self.sites, sites_path=sites_path)

    async def shutdown(self) -> None:
        """Cancel pending repair tasks gracefully and save telemetry on server shutdown."""
        self._save_telemetry()
        if not self.active_tasks:
            return
        tasks = list(self.active_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ActiveWatcher:
    """Background 60-second health-check and log-tailing watcher across all sites."""

    def __init__(
        self,
        coordinator: RepairCoordinator,
        interval_seconds: int = 60,
        start_logs_at_end: bool = True,
    ) -> None:
        self.coordinator = coordinator
        self.interval_seconds = interval_seconds
        self._log_offsets: dict[str, int] = {}
        self.last_probes: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        if start_logs_at_end:
            for site in coordinator.sites.values():
                if site.log_file_path:
                    p = Path(site.log_file_path)
                    if p.is_file():
                        try:
                            self._log_offsets[site.site_id] = p.stat().st_size
                        except OSError:
                            self._log_offsets[site.site_id] = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        logger.info(
            "Background ActiveWatcher started (interval=%ds, sites=%d)",
            self.interval_seconds,
            len(self.coordinator.sites),
        )
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error inside ActiveWatcher poll cycle")

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.interval_seconds
                )
            except asyncio.TimeoutError:
                continue

    async def poll_once(self) -> None:
        """Run one full health check + log tail pass across all enabled sites."""
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            for site in list(self.coordinator.sites.values()):
                if not site.enabled:
                    continue
                await self._check_live_url(client, site)
                await self._tail_log_file(site)

    async def probe_site_now(
        self, site: SiteConfig, trigger_on_error: bool = True
    ) -> dict[str, Any]:
        """Immediately probe a site's live_url and optionally submit an error if it fails."""
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            return await self._check_live_url(
                client, site, trigger_on_error=trigger_on_error
            )

    async def handle_failed_probe(
        self, site: SiteConfig, probe: dict[str, Any]
    ) -> None:
        """Submit a bug report for a failed URL probe."""
        status_code = probe.get("status_code")
        if status_code is not None and status_code >= 500:
            err_msg = f"Health check returned HTTP {status_code} for {site.live_url}"
        else:
            err_msg = f"Health check failed for {site.live_url}: {probe.get('error', 'Unknown error')}"
        bug = BugReport(
            site_id=site.site_id,
            error_type="api_500",
            error_message=err_msg,
            stack_trace=str(probe.get("response_snippet", ""))[:2000],
            url=site.live_url,
        )
        await self.coordinator.submit_bug(bug, source="watcher_http")

    async def _check_live_url(
        self,
        client: httpx.AsyncClient,
        site: SiteConfig,
        trigger_on_error: bool = True,
    ) -> dict[str, Any]:
        checked_at = datetime.now(timezone.utc).isoformat()
        if not site.live_url:
            probe = {
                "ok": False,
                "status_code": None,
                "latency_ms": 0,
                "page_title": "",
                "error": "No live_url configured",
                "checked_at": checked_at,
            }
            self.last_probes[site.site_id] = probe
            return probe

        started = time.perf_counter()
        try:
            resp = await client.get(site.live_url)
            latency_ms = round((time.perf_counter() - started) * 1000)
            title_match = re.search(
                r"<title[^>]*>(.*?)</title>", resp.text[:32_000], re.IGNORECASE | re.DOTALL
            )
            page_title = (
                html.unescape(re.sub(r"\s+", " ", title_match.group(1)).strip())
                if title_match
                else ""
            )
            is_ok = resp.status_code < 500
            probe = {
                "ok": is_ok,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "page_title": page_title,
                "error": "" if is_ok else f"HTTP {resp.status_code}",
                "response_snippet": "" if is_ok else resp.text[:2000],
                "checked_at": checked_at,
            }
            self.last_probes[site.site_id] = probe
            self.coordinator.get_telemetry(site.site_id).record_probe(
                ok=is_ok,
                latency_ms=latency_ms,
                checked_at=checked_at,
                note=probe["error"],
            )
            if not is_ok and trigger_on_error:
                await self.handle_failed_probe(site, probe)
            return probe
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            latency_ms = round((time.perf_counter() - started) * 1000)
            probe = {
                "ok": False,
                "status_code": None,
                "latency_ms": latency_ms,
                "page_title": "",
                "error": f"{type(exc).__name__}: {exc}",
                "response_snippet": "",
                "checked_at": checked_at,
            }
            self.last_probes[site.site_id] = probe
            self.coordinator.get_telemetry(site.site_id).record_probe(
                ok=False,
                latency_ms=latency_ms,
                checked_at=checked_at,
                note=probe["error"],
            )
            if trigger_on_error:
                await self.handle_failed_probe(site, probe)
            return probe

    async def _tail_log_file(self, site: SiteConfig) -> None:
        if not site.log_file_path:
            return
        log_path = Path(site.log_file_path)
        if not log_path.is_file():
            return

        try:
            file_size = log_path.stat().st_size
            offset = self._log_offsets.get(site.site_id, 0)
            if file_size < offset:
                # Log rotated or truncated
                offset = 0
            if file_size == offset:
                return

            with log_path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(offset)
                new_text = f.read()
                self._log_offsets[site.site_id] = f.tell()
        except OSError as exc:
            logger.warning("Failed reading log file for %s: %s", site.site_id, exc)
            return

        for error_msg, stack_trace in parse_log_errors(new_text):
            bug = BugReport(
                site_id=site.site_id,
                error_type="backend_exception",
                error_message=error_msg,
                stack_trace=stack_trace,
                url=site.live_url,
            )
            await self.coordinator.submit_bug(bug, source="watcher_log")


def _verify_token(provided_token: str | None, expected_secret: str) -> None:
    if not expected_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AGENT_WEBHOOK_SECRET is not configured on the agent server.",
        )
    if not provided_token or not hmac.compare_digest(provided_token, expected_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Agent-Token header.",
        )


def create_app(
    settings: Settings | None = None,
    sites: dict[str, SiteConfig] | None = None,
    agent: BugFixAgent | None = None,
    notifier: EmailNotifier | None = None,
    start_watcher: bool = True,
    sites_path: str | Path | None = DEFAULT_SITES_PATH,
) -> FastAPI:
    """Create and wire the FastAPI application, Ignis web UI, and active watcher."""
    resolved_settings = settings or load_settings()
    resolved_sites = (
        sites
        if sites is not None
        else load_sites_config(sites_path or DEFAULT_SITES_PATH)
    )
    resolved_agent = agent or BugFixAgent(settings=resolved_settings)
    resolved_notifier = notifier or EmailNotifier(settings=resolved_settings)

    resolved_telemetry_path = (
        Path(sites_path).with_name("telemetry_state.json") if sites_path else None
    )
    coordinator = RepairCoordinator(
        settings=resolved_settings,
        sites=resolved_sites,
        agent=resolved_agent,
        notifier=resolved_notifier,
        telemetry_path=resolved_telemetry_path,
    )
    watcher = ActiveWatcher(
        coordinator=coordinator,
        interval_seconds=resolved_settings.watcher_interval_seconds,
        start_logs_at_end=True,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_watcher:
            watcher.start()
        try:
            yield
        finally:
            await watcher.stop()
            await coordinator.shutdown()

    application = FastAPI(
        title="Ignis — Autonomous Multi-Site Bug-Fixing Agent",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Allow browser connector_snippet.js from all managed websites (including HTTPS -> localhost PNA)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["POST", "GET", "OPTIONS"],
        allow_headers=["Content-Type", "X-Agent-Token"],
        allow_private_network=True,
    )

    application.state.settings = resolved_settings
    application.state.coordinator = coordinator
    application.state.watcher = watcher

    application.include_router(
        create_ignis_router(
            settings=resolved_settings,
            coordinator=coordinator,
            watcher=watcher,
            sites_path=sites_path,
        )
    )

    @application.get("/connector_snippet.js")
    async def serve_connector_snippet() -> FileResponse:
        snippet_path = Path(__file__).resolve().parent / "connector_snippet.js"
        return FileResponse(snippet_path, media_type="application/javascript")

    @application.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "managed_sites": list(coordinator.sites.keys()),
            "active_jobs": len(coordinator.active_tasks),
        }

    @application.get("/status")
    async def agent_status(
        x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    ) -> dict[str, Any]:
        _verify_token(x_agent_token, resolved_settings.agent_webhook_secret)
        return {
            "managed_sites": [
                {
                    "site_id": s.site_id,
                    "site_name": s.site_name,
                    "live_url": s.live_url,
                    "locked": coordinator.site_locks[s.site_id].locked(),
                }
                for s in coordinator.sites.values()
            ],
            "active_jobs": len(coordinator.active_tasks),
            "dedup_cache_entries": await coordinator.dedup.size(),
            "recent_results": coordinator.recent_results,
        }

    @application.post("/webhook/error", status_code=status.HTTP_202_ACCEPTED)
    async def receive_error_webhook(
        payload: WebhookErrorPayload,
        request: Request,
        x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    ) -> dict[str, Any]:
        _verify_token(x_agent_token, resolved_settings.agent_webhook_secret)

        if payload.site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown site_id '{payload.site_id}'. Register it in sites.json.",
            )

        bug = BugReport(
            site_id=payload.site_id,
            error_type=payload.error_type,
            error_message=payload.error_message,
            stack_trace=payload.stack_trace,
            url=payload.url or str(request.headers.get("referer", "")),
            timestamp=payload.timestamp,
        )
        return await coordinator.submit_bug(bug, source="webhook")

    @application.post("/webhook/visit", status_code=status.HTTP_202_ACCEPTED)
    async def receive_visit_webhook(
        payload: VisitPayload,
        request: Request,
    ) -> dict[str, Any]:
        if payload.site_id not in coordinator.sites:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown site_id '{payload.site_id}'.",
            )
        visitor_id = (payload.visitor_id or "").strip()
        if not visitor_id or visitor_id == "anon":
            client_ip = request.client.host if request.client else "local"
            ua = request.headers.get("user-agent", "")
            visitor_id = "fp_" + hashlib.sha256(f"{client_ip}|{ua}".encode("utf-8")).hexdigest()[:16]
        recorded = coordinator.record_visit(
            site_id=payload.site_id,
            visitor_id=visitor_id,
            timestamp=payload.timestamp,
        )
        return {
            "status": "recorded" if recorded else "disconnected",
            "site_id": payload.site_id,
        }

    @application.get("/pixel/visit.gif")
    async def receive_visit_pixel(
        site_id: str,
        request: Request,
        vid: str = "",
    ) -> Response:
        if site_id in coordinator.sites:
            visitor_id = vid.strip()
            if not visitor_id:
                client_ip = request.client.host if request.client else "local"
                ua = request.headers.get("user-agent", "")
                visitor_id = "fp_" + hashlib.sha256(f"{client_ip}|{ua}".encode("utf-8")).hexdigest()[:16]
            coordinator.record_visit(
                site_id=site_id,
                visitor_id=visitor_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        gif_bytes = (
            b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff"
            b"\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00"
            b"\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
        )
        return Response(
            content=gif_bytes,
            media_type="image/gif",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    return application


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )


_default_settings = load_settings()
_configure_logging(_default_settings.log_level)
app = create_app(settings=_default_settings)


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=_default_settings.agent_host,
        port=_default_settings.agent_port,
        reload=False,
    )
