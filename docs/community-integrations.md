# Optional Community & Campus Integrations

macchiatoBot includes several optional, domain-specific integrations kept out of the minimal starter configuration and default deployment target. They remain available in the codebase for users who want them.

## 1. Canvas LMS (`canvas`)

Sync assignments, announcements, and course files from any Canvas LMS instance.

**Configuration** (`config/config.yaml`):

```yaml
canvas:
  enabled: true
  base_url: "https://canvas.example.edu/api/v1"
  api_key: "${CANVAS_API_KEY}"
  default_days_ahead: 7
  include_submitted: false
```

Environment variables `CANVAS_API_KEY` and `CANVAS_BASE_URL` override YAML values. See [src/frontend/canvas_integration/README.md](../src/frontend/canvas_integration/README.md) for details.

## 2. Discourse / Shuiyuan Community Connector (`shuiyuan`)

A Discourse forum connector originally built for the SJTU Shuiyuan community (`src/frontend/shuiyuan_integration/`). It runs as a separate process talking to `macchiato-daemon` over authenticated IPC, with isolated `role="user"` Principals per forum user.

**Configuration** (`config/config.yaml`):

```yaml
shuiyuan:
  enabled: true
  site_url: "https://shuiyuan.sjtu.edu.cn"
  user_api_keys:
    - "${SHUIYUAN_KEY_1}"
  owner_username: "your-forum-username"
  invocation_trigger: "【macchiato】"
  allowed_topic_ids: []
```

**Run manually:**

```bash
uv run python -m frontend.shuiyuan_integration.connector
```

**Install as an optional systemd unit:**

```bash
sudo ./deploy/systemd/install.sh --with-shuiyuan
sudo systemctl enable --now macchiato-shuiyuan-connector.service
```

## 3. SJTU Academic Timetable Sync (`sjtu_jw`)

Syncs course timetables from the SJTU academic portal using Playwright (`src/system/tools/sjtu_jw_tools.py`).

**Install optional extra:**

```bash
uv sync --extra campus
# or: uv pip install 'macchiato-bot[campus]'
uv run playwright install chromium
```

**Configuration** (`config/config.yaml`):

```yaml
sjtu_jw:
  cookies_path: "./data/sjtu_jw_cookies.json"
```
