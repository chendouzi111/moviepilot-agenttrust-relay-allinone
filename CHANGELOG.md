## 2026-12-26 — v2.11.2

- 修复网关管理页保存 Hub Secret 时重复加密（`enc_secret` + `setting_set(encrypted=True)`）导致保存后 Hub 仍未就绪的问题；现在保存即生效。

## 2026-12-26 — v2.11.1

- 修复内嵌网关读取 `hub_gateway_secret_enc` 时 `setting_get` 已解密又被 `dec_secret` 二次解密，导致 Hub 一直显示未配置/未就绪的问题。

## 2026-12-26 — v2.11.0

- **架构收口：Hub 是必须的中心服务，不存在“可选 Hub”。** 插件配置表单移除 Hub 地址/Gateway ID/Gateway Secret 字段（旧配置自动清理）；小程序 AppID/AppSecret/订阅模板 ID 只在 Hub 管理页配置。
- 插件页增加「网关管理页」地址与按钮：`<网关访问域名>/api/v1/plugin/AgentTrustRelay/gateway-admin`；提示第一次进入需先设置管理员账号和密码。
- 内嵌网关管理页只配置 Hub 地址、Gateway ID、Gateway Secret（必选，保存后立即生效）与 Gateway 公开地址/站点授权；不再让用户配置小程序信息。
- 内嵌网关查询 Hub 就绪状态改为经网关 `/api/relay/wx/config`；未配置 Hub 时插件页阻止生成二维码并提示先到网关管理页配置。

## 2026-12-26 — v2.10.5

- 修复手动「立即续签证书」：当前证书有效且距到期超过续签窗口时不再强制调用 ApplyCertificate 重复申请（之前会生成新的 pending 证书，90 秒等待超时后误报申请失败）。
- 只有证书缺失、即将到期或上次申请失败时才真正重新申请。

## 2026-12-26 — v2.10.4

- 修复 ESA 回源规则同步 400：回源规则名改为按访问域名生成唯一名称 (`allinone-origin-<hash>`)，不再与 fn.jyking.top 的旧规则重名导致 `ConfigConflicts`。
- 免费 SSL 证书只申请对外访问的「网关访问域名」，不再把隐藏派生回源子域名加入证书 SAN，避免回源子域名 HTTP DCV 一直 pending。
- 修复后实测 mp.jyking.top 证书申请成功并返回 OK。

## 2026-12-25 — v2.10.3

- 修复 IPv6 线路一探测结果被旧缓存覆盖的问题：插件页线路一地址现在显示实际探测到的 IPv6（此前当前地址正确但线路一显示「尚未探测」）。

## 2026-12-25 — v2.10.2

- 启用插件并打开 ESA 开关后，立即注册 IPv6 检测服务；即使还没填写阿里云 AccessKey/网关访问域名，也会按双线路自动获取 IPv6 并显示在插件页 IPv6 卡片中（线路一测速站优先、线路二文件回退）。
- 阿里云配置完整后再执行 ESA 解析/回源/证书同步，未配置时只更新 IPv6 展示状态，不调用阿里云接口。

## 2026-12-25 — v2.10.1

- 将「网关访问域名」字段从网关服务区移到 ESA 自动配置区，与阿里云 AccessKey、回源端口、证书配置放在一起；网关服务区只保留内嵌网关与 Hub 配置（ESA 关闭时该字段仍可用于填写绑定二维码使用的公开域名）。

## 2026-12-25 — v2.10.0

- 配置表单开关即时联动：`gateway_enabled`、`esa_enabled` 切换后立即显示/隐藏对应配置，不再需要保存后关闭重开插件；ESA 开关移到 ESA 配置旁边。
- 域名配置简化：只填一个「网关访问域名」，绑定二维码、ESA 回源与免费证书统一使用该域名；回源子域名由插件自动派生，不再让用户填写 DDNS 域名和回源/小程序访问域名两个值。
- IPv6 双线路可视化：插件页新增 IPv6 卡片，显示当前使用的 IPv6 地址、获取线路（线路一：容器内测速站 / 线路二：IPv6 文件）、两条线路各自获取到的地址与最近检测时间。
- 表单项「宿主 IPv6 文件（回退）」更名为「线路二 IPv6 文件」。

## 2026-12-25 — v2.9.0

- 架构收口：内置网关固定接入中心服务 Hub，只负责小程序到 MoviePilot 的加密中转、站点配对与连接器；小程序 AppID、AppSecret、订阅消息模板 ID 统一只在 Hub 管理页配置。
- 插件配置表单移除 `wx_appid`、`wx_appsecret`、`wx_template_id` 与 `hub_enabled` 开关；旧配置在初始化时自动清理。
- 内嵌网关管理页移除小程序配置区域，只保留 Gateway 公开地址、站点授权与 Hub 连接信息。
- 未配置 Hub 时插件页提示先填写 Hub 地址、Gateway ID、Gateway Secret，避免误以为仍需在插件内填写小程序信息。

## 2026-12-25 — v2.8.0

- ESA IPv6 改为双通道获取：优先在容器内低频（最多每 10 分钟一次）访问测速站 `result.php` 获取当前出口 IPv6，失败时回退读取宿主 IPv6 文件。
- 增加地址稳定性判断：只接受公网 IPv6；新地址需连续两次观察一致且间隔 ≥10 分钟才更新 ESA，过滤临时/隐私地址轮换；宿主 IPv6 变化后通过 NAT 下一次探测即可感知。
- 兼容方案一 Docker bridge IPv6 NAT（需给 MoviePilot 容器接入 enable_ipv6 网络）；未启用时继续使用宿主文件回退。

## 2026-12-25 — v2.6.0

- 内嵌网关管理安全加固：管理员登录锁定改为按真实客户端 IP（Nginx `X-Real-IP` / XFF 最后一跳）独立计数，修复反向代理后所有用户共用 127.0.0.1 被全局锁定，以及客户端伪造 XFF 首跳绕过限流的问题。
- 内嵌网关代理转发 Cookie 与真实客户端 IP，修复通过插件代理访问内嵌网关管理 API 时无法保持登录会话的问题。
- 与独立网关仓库 `moviepilot-relay-gateway` 同步管理页安全修复。

# 更新日志

## 2026-12-24

- 项目更名：`AgentTrustRelayStd` 微信互联标准版，`AgentTrustRelay` 微信互联网关版；配套小程序改名为「MP小程序公共版」。
- 微信互联标准版：插件配置 `gateway_url` 只需填写网关域名，插件自动识别独立网关或插件版网关，并生成对应的 HTTP/WebSocket 地址。

## 2026-12-24

- 插件升级到 1.1.0：移除 `wechat_appid` / `wechat_appsecret` / `wechat_template_id` / `wechat_state` 配置项；微信绑定与订阅消息推送统一通过 Gateway 接口完成。
- Gateway 新增 `/api/relay/wx/config`、`/api/relay/wx/bind`、`/api/relay/wx/subscribe/send`（站点凭据鉴权）；新增 `RELAY_WX_TEMPLATE_ID`、`RELAY_WX_STATE` 环境变量。

## 未发布

- 新增 `POST /api/relay/site/unbind`：小程序可解绑自己的 NAS，网关删除 membership/device 并通知 Connector 移除设备公钥。
- 插件连接器支持处理 `unpair_device` 消息。

## AgentTrustRelay v1.0.0 (2026-12-23)

- 共享版（方案 C）「微信互联中转」插件 1.0.0：集成原 AgentTrust 全部能力（授信名单/校验、通知聚合、微信订阅消息推送、站点状态/签到/刷新/保号查询、插件管理、系统状态、GitHub 网络检测）。
- 保号查询内置 PT 站点保号状态规则（`deps/ptdepiler_rules/`，258 个站点规则），不依赖 PTDepilerMp。
- 站点签到自给执行：优先复用已加载的 `PTSiteSignIn` 实例，否则本地构造实例执行。
- 绑定二维码每次随机生成 `confirm_code`（本次安全码），120 秒有效。
- 微信订阅消息推送：下载开始事件缺少主演/评分时，按片名+年份搜索媒体详情补齐。
- 新增 Relay Gateway 源码（FastAPI + SQLite 盲中转）与 Nginx 反代示例。
- 共享版小程序请求路径统一为 `/api/v1/plugin/AgentTrustRelay/*`。

## AgentTrustRelay v0.1.0

- 初始版本：端到端加密（NaCl box）WSS 连接器、微信扫码配对、本地 API/SSE 转发。
