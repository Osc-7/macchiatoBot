# 飞书 / Lark 接入指南

本文说明如何通过飞书官方 WebSocket 长连接网关将 **macchiatoBot** 接入飞书（或国际版 Lark），无需公网 IP、域名或内网穿透。

## 1. 安装飞书可选扩展

```bash
# 仓库源码开发：
uv sync --extra feishu     # 或 uv sync --all-extras

# PyPI 全局安装：
uv tool install 'macchiato-bot[feishu]'
```

## 2. 配置凭据

在 `config/config.yaml` 中开启 `feishu` 段（也可通过 `macchiato init --enable-feishu` 生成）：

```yaml
feishu:
  enabled: true
  app_id: ${FEISHU_APP_ID}
  app_secret: ${FEISHU_APP_SECRET}
  verification_token: ${FEISHU_VERIFICATION_TOKEN}
  encrypt_key: ${FEISHU_ENCRYPT_KEY}
  base_url: "https://open.feishu.cn"    # 国际版 Lark: https://open.larksuite.com
  automation_activity_enabled: true
  automation_activity_chat_id: ${FEISHU_AUTOMATION_CHAT_ID}
  reply_format: markdown_card
  assistant_reply_stream: true
  assistant_cardkit_stream: true
```

在 `.env` 中填写密钥：

```dotenv
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx
FEISHU_VERIFICATION_TOKEN=
FEISHU_ENCRYPT_KEY=
FEISHU_AUTOMATION_CHAT_ID=oc_xxx
```

在飞书开放平台应用后台完成以下设置：
1. 开启「机器人」能力并申请消息与卡片权限（使用 CardKit 流式卡片需开启 `cardkit:card:write`）。
2. 在「事件与回调」中选择「使用长连接接收事件」，订阅 `im.message.receive_v1` 以及卡片交互回调 `card.action.trigger`。

启动前可先做一键自检：

```bash
macchiato doctor
```

## 3. 启动 Daemon 与飞书网关

```bash
# 终端 1：启动 daemon
macchiato-daemon               # 或 uv run automation_daemon.py

# 终端 2：启动飞书长连接网关
macchiato-feishu               # 或 uv run feishu_ws_gateway.py
```

## 4. 生产部署

- **systemd**：
  ```bash
  sudo ./deploy/systemd/install.sh --with-feishu
  sudo systemctl enable --now macchiato-automation.service macchiato-feishu-gateway.service
  ```
- **Docker Compose**：
  ```bash
  docker compose --profile feishu up -d --build
  ```

完整部署与代理/资源限制配置见 [deploy/README.md](../deploy/README.md)。

## 5. 常见问题

- **飞书收到消息但无回复**：
  1. 执行 `macchiato doctor --require-daemon`，确认配置、飞书 SDK/凭据及 daemon IPC 正常。
  2. 确认 `feishu.enabled: true`，且 daemon 日志无鉴权报错。
- **审批卡片点击报错 `200671`**：
  检查飞书后台是否已在长连接模式下订阅卡片回调事件 `card.action.trigger`。
