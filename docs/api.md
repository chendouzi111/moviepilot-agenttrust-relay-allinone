# 接口说明

## 插件 API（`/api/v1/plugin/AgentTrustRelay/*`）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/relay/status` | 管理员 | 中转连接状态（connected / site_id / devices） |
| GET | `/relay/pair/qr` | 管理员 | 生成绑定二维码（含随机 `confirm_code`，120 秒有效） |
| POST | `/relay/unpair` | 管理员 | 解绑设备 |
| GET | `/trusted` | API Key | 查询授信用户名单 |
| GET | `/check` | 登录 | 当前用户是否可使用智能体 |
| GET | `/notifications?limit=30` | 登录 | 当前用户的通知聚合 |
| POST | `/wx/bind` | 登录 | 绑定微信 openid（`wx.login` code 换取） |
| POST | `/wx/quota` | 登录 | 上报订阅消息授权次数 |
| GET | `/wx/status` | 登录 | 微信绑定与剩余推送次数 |
| GET | `/site/status` | 管理员 | 站点状态与用户数据 |
| POST | `/site/signin/start` | 管理员 | 开始站点签到 |
| GET | `/site/signin/result` | 管理员 | 查询签到结果 |
| POST | `/site/refresh/start` | 管理员 | 开始站点刷新 |
| GET | `/site/refresh/result` | 管理员 | 查询刷新结果 |
| POST | `/site/keep/start` | 管理员 | 开始保号现场查询 |
| GET | `/site/keep/result` | 管理员 | 查询保号结果（首次无缓存时自动用快照计算） |
| GET | `/admin/plugins` | 管理员 | 已安装插件列表 |
| POST | `/admin/plugin/toggle` | 管理员 | 启用/停用插件（配置 `enabled` 位） |
| POST | `/admin/plugin/reload` | 管理员 | 重载插件 |
| GET | `/admin/system` | 管理员 | 系统状态摘要 |
| POST | `/net/check` | 管理员 | GitHub 等网络检测 |

## Gateway API（`/api/relay/*`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/auth/wx` | `{code}` → `{token, sites[]}`（只返回该 openid 绑定的站点） |
| GET | `/sites` | 当前 openid 的绑定站点与设备 |
| POST | `/site/pair/create` | 插件后端调用（`X-Site-Id` + `X-Site-Secret`）→ 配对 token、二维码、`confirm_code` |
| POST | `/pair/info` | `{token}` → 站点名称 / 公钥 / 指纹 / 本次安全码 / 有效期 |
| POST | `/pair/complete` | `{token, device_id, device_pubkey}` → 绑定 openid ↔ site ↔ device |
| POST | `/rpc/{site_id}` | `{device_id, box, stream}` → 经 WSS 转发给 NAS；`stream=true` 返回 NDJSON 加密片段 |
| WS | `/connector/ws` | NAS Connector 出站长连接（hello 认证） |
| GET | `/healthz` | 健康检查 `{ok, sites_online}` |

## 加密信封

- 设备 X25519 密钥对由小程序生成，私钥只存本机；公钥在配对时经 Gateway 交给插件。
- 请求：`box = base64(nonce(24) + secretbox(json(inner), nonce, shared_key))`，`inner = {method, path, headers, body_b64}`。
- 响应：同样用 `shared_key` 加密；流式响应第一段是 JSON 头（含 status），之后是原始 SSE 字节。
- Gateway 只看到 `{site_id, device_id, box}`，无法解密。
