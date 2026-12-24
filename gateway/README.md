# MoviePilot Relay Gateway (Phase 1)

共享小程序云端中转网关。**只做盲中转**：看不到 MoviePilot 账号密码、JWT、聊天内容、订阅与通知明文。

## 接口

- `POST /api/relay/auth/wx` `{code}` → `{token, sites[]}`（只返回该微信 openid 绑定的站点）
- `GET /api/relay/sites` → 同 openid 的绑定站点与设备
- `POST /api/relay/site/pair/create`（插件后端用 `X-Site-Id` + `X-Site-Secret`）→ 一次性配对 token + QR SVG data URI
- `GET /api/relay/wx/config`（站点凭据）→ 微信推送是否就绪（不返回密钥）
- `POST /api/relay/wx/bind`（站点凭据）`{code}` → 用 wx.login code 换 openid（AppID/AppSecret 只在 Gateway）
- `POST /api/relay/wx/subscribe/send`（站点凭据）`{openid, data}` → 用 Gateway 的模板 ID 发送订阅消息
- `POST /api/relay/pair/info` `{token}`（需小程序会话）→ 站点名称 / 公钥 / 指纹 / 有效期
- `POST /api/relay/pair/complete` `{token, device_id, device_pubkey}`（需小程序会话）→ 绑定 openid↔site↔device，并通知 Connector 安装设备公钥
- `POST /api/relay/rpc/{site_id}` `{device_id, box, stream}` → 经 WebSocket 转发给 NAS Connector；`stream=true` 返回 NDJSON，每行 `{"box": "..."}` 为加密流片段
- `WS /api/relay/connector/ws` → NAS Connector 长连接（hello 认证）

## 环境变量

- `RELAY_DB`：SQLite 路径（默认 `gateway/relay.db`）
- `RELAY_WX_APPID` / `RELAY_WX_SECRET`：小程序 AppID/AppSecret（仅网关持有）
- `RELAY_WX_TEMPLATE_ID`：订阅消息模板 ID（仅网关持有）
- `RELAY_WX_STATE`：跳转版本 `developer` / `trial` / `formal`（默认 `trial`）
- `RELAY_WX_MOCK=1`：本地测试时模拟 `jscode2session`
- `RELAY_PUBLIC_BASE_URL`：网关公网地址（写入 QR 内容）
- `RELAY_SESSION_TTL`（默认 30 天）、`RELAY_PAIR_TTL`（默认 120 秒）、`RELAY_REQ_TIMEOUT`（默认 90 秒）

## 本地运行

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
RELAY_WX_MOCK=1 venv/bin/uvicorn app:app --host 127.0.0.1 --port 8787
```

日志与数据库只保存元数据与会话 hash；生产环境请关闭访问日志中的请求体，配置 Nginx 反代 + TLS，并对 `/api/relay/connector/ws` 开启 WebSocket Upgrade、对 `/api/relay/rpc/` 关闭 `proxy_buffering`。
