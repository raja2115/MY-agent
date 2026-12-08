"""HTML + plain-text SMTP email reporter for verified fixes and manual review alerts."""

from __future__ import annotations

import html
import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from agent import FixResult, Settings

logger = logging.getLogger("auto_fix_agent.notifier")


def build_subject(result: FixResult) -> str:
    """Build the standardized notification subject line."""
    status_label = (
        "FIXED & VERIFIED"
        if result.status == "FIXED_AND_VERIFIED"
        else "NEEDS MANUAL REVIEW"
    )
    return f"[Auto-Fix Agent] {result.site_name} - {status_label}"


def _format_diff_html(diff_text: str) -> str:
    """Render unified git diff lines with readable color coding."""
    if not diff_text.strip():
        return '<p style="color:#64748b;margin:0;">No diff generated.</p>'

    styled_lines: list[str] = []
    for line in diff_text.splitlines():
        escaped = html.escape(line)
        if line.startswith(("+++", "---", "diff --git", "index ")):
            styled_lines.append(
                f'<span style="color:#94a3b8;font-weight:600;">{escaped}</span>'
            )
        elif line.startswith("@@"):
            styled_lines.append(f'<span style="color:#38bdf8;">{escaped}</span>')
        elif line.startswith("+"):
            styled_lines.append(
                f'<span style="color:#4ade80;background-color:rgba(34,197,94,0.12);display:inline-block;width:100%;">{escaped}</span>'
            )
        elif line.startswith("-"):
            styled_lines.append(
                f'<span style="color:#f87171;background-color:rgba(239,68,68,0.12);display:inline-block;width:100%;">{escaped}</span>'
            )
        else:
            styled_lines.append(f'<span style="color:#e2e8f0;">{escaped}</span>')

    return (
        '<pre style="background:#0f172a;color:#e2e8f0;padding:14px;border-radius:6px;'
        "overflow-x:auto;font-family:Consolas,'Courier New',monospace;font-size:12px;"
        'line-height:1.5;margin:0;">' + "\n".join(styled_lines) + "</pre>"
    )


def render_plain_text(result: FixResult) -> str:
    """Render a clean plain-text report body."""
    status_label = (
        "FIXED & VERIFIED"
        if result.status == "FIXED_AND_VERIFIED"
        else "NEEDS MANUAL REVIEW"
    )
    modified_list = (
        "\n".join(f"  - {path}" for path in result.modified_files)
        if result.modified_files
        else "  (none)"
    )

    sections = [
        f"STATUS: {status_label}",
        f"Website Name: {result.site_name}",
        f"Site ID: {result.site_id}",
        f"Timestamp: {result.timestamp}",
        f"Error Type: {result.error_type}",
        f"URL: {result.url or 'N/A'}",
        f"Safety Branch: {result.branch_name or 'N/A'}",
        f"Commit SHA: {result.commit_sha or 'N/A'}",
        f"Merged to Main: {'Yes' if result.merged_to_main else 'No'}",
        f"Model Used: {result.model_used or 'N/A'} (Attempts: {result.attempts_used})",
        "",
        "=== ORIGINAL ERROR MESSAGE ===",
        result.error_message or "(empty)",
        "",
        "=== STACK TRACE ===",
        result.stack_trace or "(no stack trace provided)",
        "",
        "=== AI ROOT CAUSE ANALYSIS ===",
        result.root_cause or "(not available)",
        "",
        "=== AI FIX SUMMARY ===",
        result.fix_summary or "(not available)",
        "",
        "=== MODIFIED FILES ===",
        modified_list,
        "",
        "=== UNIFIED CODE DIFF ===",
        result.git_diff or "(no diff generated)",
        "",
        "=== VERIFICATION COMMAND EXECUTED ===",
        result.verify_command or "(none)",
        "",
        "=== FULL VERIFICATION TERMINAL OUTPUT ===",
        result.verify_output or "(no output captured)",
    ]

    if result.restart_output:
        sections.extend(["", "=== RESTART COMMAND OUTPUT ===", result.restart_output])
    if result.notes:
        sections.extend(["", "=== AGENT NOTES ===", result.notes])

    return "\n".join(sections)


def render_html(result: FixResult) -> str:
    """Render a responsive, escaped HTML report body."""
    is_fixed = result.status == "FIXED_AND_VERIFIED"
    status_label = "FIXED &amp; VERIFIED" if is_fixed else "NEEDS MANUAL REVIEW"
    badge_bg = "#16a34a" if is_fixed else "#dc2626"
    border_accent = "#22c55e" if is_fixed else "#ef4444"

    files_html = (
        "<ul style='margin:6px 0 0 18px;padding:0;'>"
        + "".join(
            f"<li><code>{html.escape(path)}</code></li>"
            for path in result.modified_files
        )
        + "</ul>"
        if result.modified_files
        else "<p style='color:#64748b;margin:0;'>None</p>"
    )

    notes_block = ""
    if result.notes:
        notes_block = (
            "<h3 style='margin:20px 0 8px;color:#0f172a;'>Agent Notes</h3>"
            f"<pre style='background:#fff7ed;border:1px solid #fed7aa;color:#9a3412;"
            f"padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px;'>"
            f"{html.escape(result.notes)}</pre>"
        )

    restart_block = ""
    if result.restart_output:
        restart_block = (
            "<h3 style='margin:20px 0 8px;color:#0f172a;'>Restart Command Output</h3>"
            f"<pre style='background:#f8fafc;border:1px solid #cbd5e1;color:#0f172a;"
            f"padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px;'>"
            f"{html.escape(result.restart_output)}</pre>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#1e293b;">
  <div style="max-width:780px;margin:0 auto;background:#ffffff;border-radius:10px;border:1px solid #e2e8f0;border-top:5px solid {border_accent};overflow:hidden;">
    <div style="padding:20px 24px;border-bottom:1px solid #e2e8f0;background:#f8fafc;">
      <span style="display:inline-block;padding:4px 10px;border-radius:999px;background:{badge_bg};color:#ffffff;font-size:12px;font-weight:700;letter-spacing:0.4px;">
        {status_label}
      </span>
      <h2 style="margin:10px 0 4px;color:#0f172a;font-size:20px;">{html.escape(result.site_name)}</h2>
      <p style="margin:0;color:#475569;font-size:13px;">
        <strong>site_id:</strong> <code>{html.escape(result.site_id)}</code> &nbsp;|&nbsp;
        <strong>Timestamp:</strong> {html.escape(result.timestamp)} &nbsp;|&nbsp;
        <strong>Type:</strong> <code>{html.escape(result.error_type)}</code>
      </p>
    </div>

    <div style="padding:22px 24px;">
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:16px;">
        <tr>
          <td style="padding:6px 0;color:#64748b;width:150px;"><strong>URL</strong></td>
          <td style="padding:6px 0;color:#0f172a;">{html.escape(result.url or 'N/A')}</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;"><strong>Git Branch</strong></td>
          <td style="padding:6px 0;color:#0f172a;"><code>{html.escape(result.branch_name or 'N/A')}</code></td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;"><strong>Commit SHA</strong></td>
          <td style="padding:6px 0;color:#0f172a;"><code>{html.escape(result.commit_sha or 'N/A')}</code> (Merged to main: {'Yes' if result.merged_to_main else 'No'})</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;"><strong>AI Model / Attempts</strong></td>
          <td style="padding:6px 0;color:#0f172a;"><code>{html.escape(result.model_used or 'N/A')}</code> ({result.attempts_used} attempt(s))</td>
        </tr>
      </table>

      <h3 style="margin:20px 0 8px;color:#0f172a;">Original Error Message</h3>
      <pre style="background:#fef2f2;border:1px solid #fecaca;color:#991b1b;padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px;margin:0;">{html.escape(result.error_message or '(empty)')}</pre>

      <h3 style="margin:20px 0 8px;color:#0f172a;">Stack Trace</h3>
      <pre style="background:#0f172a;color:#cbd5e1;padding:12px;border-radius:6px;overflow-x:auto;font-size:12px;line-height:1.45;margin:0;">{html.escape(result.stack_trace or '(no stack trace provided)')}</pre>

      <h3 style="margin:20px 0 8px;color:#0f172a;">AI Root Cause Analysis</h3>
      <p style="margin:0;line-height:1.55;font-size:14px;color:#1e293b;">{html.escape(result.root_cause or '(not available)')}</p>

      <h3 style="margin:20px 0 8px;color:#0f172a;">Fix Summary</h3>
      <p style="margin:0;line-height:1.55;font-size:14px;color:#1e293b;">{html.escape(result.fix_summary or '(not available)')}</p>

      <h3 style="margin:20px 0 8px;color:#0f172a;">Modified Files</h3>
      {files_html}

      <h3 style="margin:20px 0 8px;color:#0f172a;">Unified Code Diff</h3>
      {_format_diff_html(result.git_diff)}

      <h3 style="margin:20px 0 8px;color:#0f172a;">Verification Command &amp; Terminal Output</h3>
      <p style="margin:0 0 8px;font-size:13px;"><code>{html.escape(result.verify_command or '(none)')}</code></p>
      <pre style="background:#0f172a;color:#e2e8f0;padding:12px;border-radius:6px;overflow-x:auto;font-size:12px;line-height:1.45;margin:0;">{html.escape(result.verify_output or '(no output captured)')}</pre>

      {restart_block}
      {notes_block}
    </div>
  </div>
</body>
</html>"""


class EmailNotifier:
    """Sends HTML + plain-text bug fix reports via SMTP."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def send_report(self, result: FixResult) -> bool:
        """Send an email report for the given FixResult. Returns True on success."""
        if not (
            self.settings.smtp_host
            and self.settings.smtp_user
            and self.settings.smtp_pass
            and self.settings.notify_email
        ):
            logger.warning(
                "SMTP settings incomplete; skipping email notification for %s (%s).",
                result.site_id,
                result.status,
            )
            return False

        msg = MIMEMultipart("alternative")
        msg["Subject"] = build_subject(result)
        msg["From"] = self.settings.smtp_user
        msg["To"] = self.settings.notify_email

        plain_body = render_plain_text(result)
        html_body = render_html(result)
        msg.attach(MIMEText(plain_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        try:
            if self.settings.smtp_port == 465:
                with smtplib.SMTP_SSL(
                    self.settings.smtp_host, self.settings.smtp_port, timeout=30
                ) as server:
                    server.login(self.settings.smtp_user, self.settings.smtp_pass)
                    server.sendmail(
                        self.settings.smtp_user,
                        [self.settings.notify_email],
                        msg.as_string(),
                    )
            else:
                with smtplib.SMTP(
                    self.settings.smtp_host, self.settings.smtp_port, timeout=30
                ) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(self.settings.smtp_user, self.settings.smtp_pass)
                    server.sendmail(
                        self.settings.smtp_user,
                        [self.settings.notify_email],
                        msg.as_string(),
                    )
            logger.info(
                "Sent '%s' notification email to %s",
                msg["Subject"],
                self.settings.notify_email,
            )
            return True
        except Exception as exc:
            logger.exception("Failed to send SMTP notification email: %s", exc)
            return False
