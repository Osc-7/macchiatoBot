# Feishu / Lark Integration Guide

This guide explains how to connect **macchiatoBot** to Feishu (or Lark International) via the official WebSocket long-connection gateway — no public IP, webhook URL, or tunnel required.

## 1. Install the Optional Feishu Extra

```bash
# From a git checkout:
uv sync --extra feishu     # or: uv sync --all-extras

# Or via PyPI:
uv tool install 'macchiato-bot[feishu]'
```

## 2. Configure Credentials

Add the `feishu` section to `config/config.yaml` (or generate it via `macchiato init --enable-feishu`):

```yaml
feishu:
  enabled: true
  app_id: ${FEISHU_APP_ID}
  app_secret: ${FEISHU_APP_SECRET}
  verification_token: ${FEISHU_VERIFICATION_TOKEN}
  encrypt_key: ${FEISHU_ENCRYPT_KEY}
  base_url: "https://open.feishu.cn"    # Lark International: https://open.larksuite.com
  automation_activity_enabled: true
  automation_activity_chat_id: ${FEISHU_AUTOMATION_CHAT_ID}
  reply_format: markdown_card
  assistant_reply_stream: true
  assistant_cardkit_stream: true
```

Put secrets in `.env`:

```dotenv
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx
FEISHU_VERIFICATION_TOKEN=
FEISHU_ENCRYPT_KEY=
FEISHU_AUTOMATION_CHAT_ID=oc_xxx
```

In the Feishu/Lark Open Platform console:
1. Enable **Bot** capability and grant message/card permissions (`im:message`, `cardkit:card:write` for CardKit streaming).
2. Under **Event Subscriptions**, choose **Long Connection (WebSocket)** mode and subscribe to `im.message.receive_v1` and card action callbacks (`card.action.trigger`).

Verify before launching:

```bash
macchiato doctor
```

## 3. Start Daemon and Gateway

```bash
# Terminal 1: start daemon
macchiato-daemon               # or: uv run automation_daemon.py

# Terminal 2: start Feishu WebSocket gateway
macchiato-feishu               # or: uv run feishu_ws_gateway.py
```

## 4. Production Deployment

- **systemd**:
  ```bash
  sudo ./deploy/systemd/install.sh --with-feishu
  sudo systemctl enable --now macchiato-automation.service macchiato-feishu-gateway.service
  ```
- **Docker Compose**:
  ```bash
  docker compose --profile feishu up -d --build
  ```

See [deploy/README.md](../deploy/README.md) for full deployment instructions.

## 5. Troubleshooting

- **Messages arrive but no reply**:
  1. Run `macchiato doctor --require-daemon` to verify config, credentials, and daemon IPC reachability.
  2. Check `feishu.enabled: true` and confirm the daemon is running.
- **Interactive approval cards fail with error `200671`**:
  Ensure `card.action.trigger` callback is subscribed under long-connection mode in your Feishu app settings.
