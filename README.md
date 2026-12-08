# Autonomous Multi-Site Bug-Fixing, Verification & Monitoring Agent

A central Python service that monitors **4 websites simultaneously**, captures runtime errors via real-time webhooks and a 60-second background watcher, generates repairs with **OpenRouter** (with automatic fallback on HTTP 429/503), **verifies fixes in an isolated Git safety branch before applying**, rolls back cleanly if verification fails after 3 attempts, and emails a full HTML + plain-text report.

## Project Structure

- `main.py` — FastAPI webhook server (`POST /webhook/error`) + 60-second `ActiveWatcher` + deduplication coordinator
- `agent.py` — Context extraction, OpenRouter AI diagnosis & patch generation, 3-attempt verification retry loop, Git safety branch commit/rollback
- `notifier.py` — HTML + plain-text SMTP email reporter
- `connector_snippet.js` — Drop-in browser error listener (`window.onerror`, `unhandledrejection`)
- `connector_flask.py` — Drop-in Flask backend error handler (`@app.errorhandler(Exception)`)
- `sites.json` — Configuration registry for the 4 managed websites
- `.env.example` / `.gitignore` — Environment template and secret protection
- `requirements.txt` — Python dependencies

## 1. Install Dependencies

```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

## 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

Required variables:
- `OPENROUTER_API_KEY` — Your OpenRouter API key
- `OPENROUTER_PRIMARY_MODEL` — e.g. `anthropic/claude-sonnet-4` or `openai/gpt-4.1`
- `OPENROUTER_FALLBACK_MODEL` — e.g. `google/gemini-2.5-pro` or `deepseek/deepseek-chat-v3-0324`
- `AGENT_WEBHOOK_SECRET` — Shared secret token sent in `X-Agent-Token` by all 4 websites
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `NOTIFY_EMAIL` — SMTP credentials (for Gmail, create an App Password and use port `587`)

## 3. Configure `sites.json`

Edit `sites.json` with the exact local Git `repo_path`, `main_branch`, `live_url`, optional `log_file_path`, `verify_command`, optional `restart_command`, and `allowed_extensions` for each of your 4 websites (`site_1` .. `site_4`).

> **Important:** Each `repo_path` must be an initialized Git repository on a clean working tree.

## 4. Connect All 4 Websites

### Frontend (`connector_snippet.js`)
Copy `connector_snippet.js` to each website's static assets and configure `siteId`, `webhookUrl`, and `agentToken`:

```html
<script>
  window.__AUTO_FIX_AGENT_CONFIG__ = {
    siteId: "site_1",
    webhookUrl: "https://agent.yourdomain.com/webhook/error",
    agentToken: "YOUR_AGENT_WEBHOOK_SECRET"
  };
</script>
<script src="/static/connector_snippet.js"></script>
```

### Python / Flask Backend (`connector_flask.py`)
Copy `connector_flask.py` into your Flask project and attach it:

```python
from flask import Flask
from connector_flask import attach_error_agent

app = Flask(__name__)
attach_error_agent(
    app,
    site_id="site_1",
    webhook_url="http://127.0.0.1:8000/webhook/error",
    agent_token="YOUR_AGENT_WEBHOOK_SECRET",
)
```

## 5. Run the Agent Continuously

Start the server directly:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

Or run as a background `systemd` service on Linux (`/etc/systemd/system/auto-fix-agent.service`):

```ini
[Unit]
Description=Autonomous Multi-Site Bug-Fixing Agent
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/auto-fix-agent
ExecStart=/opt/auto-fix-agent/.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5
EnvironmentFile=/opt/auto-fix-agent/.env

[Install]
WantedBy=multi-user.target
```

Then enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now auto-fix-agent
```

## 6. Run Automated Tests

```bash
pytest -v
```
