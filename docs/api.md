# 接口文档（微信互联网关版 / AgentTrustRelay）

## 通用约定

- 插件路由前缀：`/api/v1/plugin/AgentTrustRelay`
- 认证：
  - `X-API-KEY: <MoviePilot API_TOKEN>`（管理员 API Key）
  - `Authorization: Bearer <token>`（MoviePilot 登录返回的 JWT）
  - `bear` 路由接受以上两种；`apikey` 只接受 API Key；`allow_anonymous` 用于插件页按钮/内嵌网关代理（匿名但有 nonce 或网关自身鉴权）。
- 响应信封：大多返回 `{success: bool, message?: string, data?: any}`；失败 HTTP 状态码或 `success:false`。

## 1. 插件 API

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/relay/status` | 管理员 | 连接状态（gateway_url/site_id/devices/connected/last_error） |
| GET | `/relay/pair/qr` | 管理员 | 生成绑定二维码（qr_data_uri、confirm_code、expires_in） |
| POST | `/relay/unpair` | 管理员 | 解绑设备 `device_id` |
| POST | `/cert/renew` | 页面 nonce（匿名） | 手动续签免费 SSL 证书；body `{nonce}`；仅 `esa_enabled=true` 有效 |
| GET | `/trusted` | API Key | 查询授信名单与插件启用状态 |
| GET | `/check` | 登录 | 返回 `{username, super_user, trusted, allowed, enabled}` |
| GET | `/notifications?limit=30` | 登录 | 当前登录用户的订阅/下载/入库通知 |
| POST | `/wx/bind` | 登录 | body `{code}`：`wx.login` code 换用户标识并绑定 |
| POST | `/wx/quota` | 登录 | body `{count?, event_id?}`：上报订阅授权次数 |
| GET | `/wx/status` | 登录 | 返回 `{bound, quota, push_ready}` |
| GET | `/site/status` | 管理员 | 站点状态与用户数据 |
| POST | `/site/signin/start` | 管理员 | 启动站点签到后台任务 |
| GET | `/site/signin/result` | 管理员 | 查询签到结果 |
| POST | `/site/refresh/start` | 管理员 | 启动站点刷新任务（连接测试+用户数据） |
| GET | `/site/refresh/result` | 管理员 | 查询站点刷新结果 |
| POST | `/site/keep/start` | 管理员 | 启动保号现场查询 |
| GET | `/site/keep/result` | 管理员 | 查询保号现场结果（要求/当前/缺口） |
| GET | `/admin/plugins?page=&count=` | 管理员 | 已安装插件列表 |
| POST | `/admin/plugin/toggle?id=&enabled=0|1` | 管理员 | 启用/停用插件（只改配置 enabled，不卸载实例） |
| POST | `/admin/plugin/reload?id=` | 管理员 | 重载插件 |
| GET | `/admin/system` | 管理员 | 系统状态摘要（版本/CPU/内存/存储等） |
| POST | `/net/check` | 管理员 | 网络检测（GitHub 等） |

### 内嵌网关代理路由

仅 `gateway_enabled=true` 时可用：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/POST/PUT/DELETE/PATCH/OPTIONS | `/api/relay/{rest:path}` | 转发到内嵌 Gateway 的 `/api/relay/*` |
| GET/POST/PUT/DELETE/PATCH/OPTIONS | `/api/admin/{rest:path}` | 转发到内嵌 Gateway 的 `/api/admin/*` |

关闭内嵌网关时以上代理返回 `404 {"success":false,"detail":"内嵌网关服务未开启"}`。

## 2. 内嵌 Gateway 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/relay/healthz` | 健康检查 `{ok, sites_online}` |
| POST | `/api/relay/auth/wx` | 小程序 `wx.login` code 登录，返回 token 与绑定站点 |
| GET | `/api/relay/sites` | 当前用户绑定站点列表 |
| GET | `/api/relay/wx/config` | 小程序配置是否就绪（不返回 Secret） |
| POST | `/api/relay/wx/bind` | 插件代绑微信用户 |
| GET/POST | `/api/relay/wx/quota` | 查询/上报订阅消息额度（Hub 模式走 Hub） |
| POST | `/api/relay/wx/subscribe/send` | 发送订阅消息（Hub 模式由 Hub 发送） |
| POST | `/api/relay/site/pair/create` | 插件创建配对（`X-Site-Id`/`X-Site-Secret`） |
| POST | `/api/relay/pair/info` | 小程序查询配对信息 |
| POST | `/api/relay/pair/complete` | 小程序完成配对（device 公钥） |
| POST | `/api/relay/site/unbind` | 插件通知解绑设备 |
| GET | `/api/relay/site/members` | 站点成员列表与绑定上限 |
| POST | `/api/relay/rpc/{site_id}` | 端到端加密 RPC/流式转发 |
| WS | `/api/relay/connector/ws` | 插件连接器出站 WSS |
| GET | `/api/admin/*` | 网关管理页接口（状态/初始化/登录/Hub/站点授权等） |

> 旧 `/api/relay/wx/resolve`（旧 openid 迁移）已移除。

## 3. 加密信封（E2E）

- 请求：`{site_id, device_id, box}`，`box = base64(nonce24 + secretbox(json(inner), nonce, shared_key))`
- `inner = {method, path, headers, body_b64}`
- 响应：同样加密；流式响应首段为 JSON 头（含 status），后续为加密 SSE 分片。
- Gateway 只转发密文，无法解密账号密码、JWT、聊天内容、订阅与通知明文。

## 4. 示例

```bash
# 查询连接状态（管理员）
curl -H "X-API-KEY: $MP_API_TOKEN" \
  https://mp.example.com/api/v1/plugin/AgentTrustRelay/relay/status

# 检查当前用户是否可使用智能体（用户 JWT）
curl -H "Authorization: Bearer $USER_JWT" \
  https://mp.example.com/api/v1/plugin/AgentTrustRelay/check
```
