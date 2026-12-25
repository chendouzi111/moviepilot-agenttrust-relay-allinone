# AgentTrustRelay · 微信互联网关版

<p align="center">MoviePilot v3 插件（ID：<code>AgentTrustRelay</code>）：内置完整 Relay Gateway，可选阿里云 ESA 自动配置与免费 SSL 证书，为「MP小程序公共版」提供端到端加密中转与全部小程序接口能力。</p>

## 一句话理解

**微信互联网关版 = 微信互联标准版的全部能力 + 内嵌 Relay Gateway + 可选 ESA 边缘网关/自动证书。**

- 不需要单独部署公网 Gateway 服务器：插件自带 Relay Gateway（子进程，默认监听 `127.0.0.1:18778`）。
- **内嵌网关开关**：开启时自动使用本插件服务地址；关闭后可填写外部网关地址，行为与「微信互联标准版」一致。
- **ESA 开关（默认关闭）**：关闭时不显示任何 ESA 配置/页面内容，也不运行 ESA 同步与证书服务；开启后才显示阿里云 AccessKey、DDNS/回源域名、证书等板块。
- **ESA IPv6 双通道**：优先在容器内每 10 分钟从测速站获取当前出口 IPv6（Docker IPv6 NAT 后即宿主机公网地址），失败时回退读取宿主机 IPv6 文件；新地址需连续两次观察一致（≥10 分钟）才更新 ESA，过滤临时地址轮换。
- **Hub 强制接入**：内嵌网关只做小程序到 MoviePilot 的中转、配对与连接器；Hub 是必须的中心服务，插件配置不再填写 Hub 或小程序信息。请在插件页「打开网关管理页」配置 Hub 地址、Gateway ID、Gateway Secret（第一次进入需先设置管理员账号和密码），在 Hub 管理页配置小程序 AppID/AppSecret/模板 ID。
- **内置独立站点能力**：内置独立签到核心（`deps/ptsignin_core`）与 PT 站点保号规则，自动签到全部启用站点，支持定时自动签到；不依赖 `PTSiteSignIn` / `PTDepilerMp` 等第三方插件。
- 已移除「迁移网关旧 openid 数据」功能与配置项。

## 版本与配套关系

| 项目 | 插件 ID / 小程序 | 连接方式 | 内嵌网关 | ESA 自动配置 |
| --- | --- | --- | --- | --- |
| 微信互联标准版 | `AgentTrustRelayStd` / MP小程序公共版 | 插件出站 WSS → 外部 Relay Gateway | 否 | 否 |
| **微信互联网关版（本仓库）** | `AgentTrustRelay` / MP小程序公共版 | 内嵌 Relay Gateway（或关闭开关后接外部网关） | 是（可开关） | 可选（开关，默认关） |
| 微信直连标准版 | `AgentTrust` / MP小程序直连版 | 小程序直连 MoviePilot | 否 | 否 |
| 微信直连网关版 | `AgentTrustGateway` / MP小程序直连版 | 小程序直连 MoviePilot + ESA 边缘网关 | 否 | 可选（开关，默认关） |

当前版本：**2.8.0**（版本历史见 [docs/versions.md](docs/versions.md)）。

## 安装教程

### 方式 A：插件市场索引（推荐）

1. 在 MoviePilot 插件市场添加索引仓库：`https://github.com/chendouzi111/MoviePilot-Plugins`。
2. 搜索「微信互联网关版」，安装 `AgentTrustRelay`，版本 2.8.0。
3. 插件依赖会在安装/启动时自动处理；插件内置依赖在 `plugins.v3/agenttrustrelay/vendor/` 和 `deps/` 中，无需额外安装第三方插件。

### 方式 B：直接本仓库安装

把 `https://github.com/chendouzi111/moviepilot-agenttrust-relay-allinone` 加入插件市场源后安装；或复制到本地插件目录：

```bash
cp -r plugins.v3/agenttrustrelay /config/local-plugins/plugins.v3/
# 合并 package.v3.json 到 /config/local-plugins/package.v3.json 后重载插件
```

详细安装步骤：[docs/install.md](docs/install.md)。

## 配置教程（插件页）

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | 关 | 启用插件 |
| `gateway_enabled` | 开 | 启用内嵌 Relay Gateway；开关即时显示/隐藏对应配置，无需保存重开；开启时 `gateway_url` 自动使用本插件服务地址；Hub 配置在内嵌网关管理页填写（必选） |
| `gateway_url` | 自动 | 开启内嵌网关时为只读自动地址 `ws://127.0.0.1:18778/api/relay/connector/ws`；关闭时可自由填写外部网关域名/地址（与微信互联标准版一致） |
| `site_name` | 我家的 NAS | 站点显示名称（唯一、非空） |
| `auto_signin_enabled/date/time` | 关 | 定时自动站点签到 |
| `esa_enabled` | **关** | ESA 自动配置总开关（紧挨 ESA 配置）；打开即时显示 ESA 字段，关闭时隐藏且不运行 ESA 服务 |
| `aliyun_access_key_id/secret` | 空 | 阿里云 AccessKey（仅 `esa_enabled=true` 时显示） |
| `gateway_domain` / `origin_port` | 空 / 3000 | 网关访问域名（只需填一个，绑定二维码、ESA 回源与证书统一使用；回源子域名自动派生）、MoviePilot 端口 |
| `ipv6_file` | `/config/relay-allinone-host-ipv6.txt` | 线路二 IPv6 文件：线路一（容器内测速站）失败时读取；主通道为线路一 |
| `ssl_auto_enabled` / `ssl_renew_days` | 开 / 30 | 自动申请/续签免费证书与提前续签天数 |
| `public_base_url` | 空 | 仅内嵌网关开启时显示；内置网关公开地址，用于生成绑定二维码，留空自动使用回源域名 |

| 智能助手权限 | — | 统一由 MoviePilot 用户管理 → 用户权限 → 智能助手控制 |

> 安全提示：不要将真实 AccessKey、AppSecret、域名、模板 ID 提交到公开仓库；插件页面与配置只保存在你的 MoviePilot 中。

## 使用教程

1. 安装并启用插件；保持「启用内嵌网关服务」开启时，插件自动启动内置 Relay Gateway 与连接器。
2. 打开内嵌网关管理页填写 Hub 地址、Gateway ID、Gateway Secret（必须），确认「内嵌网关连接：已连接」并生成绑定二维码；小程序 AppID/AppSecret/订阅消息模板 ID 只在 Hub 管理页配置。
3. 打开「MP小程序公共版」→「绑定 NAS」扫描二维码，核对本次安全码后确认绑定。
4. 进入 NAS → 使用 MoviePilot 账号登录，即可使用授信/通知/微信订阅推送/站点状态/签到/保号/插件管理/系统状态等功能。
5. 如需公网自建 ESA：打开 `esa_enabled` 并填写阿里云密钥、DDNS 域名、回源域名；插件会通过双通道获取 IPv6，自动维护 AAAA 记录、Aliyun DNS CNAME、回源规则并申请/续签免费 SSL 证书（本地保存证书公钥 `cert.pem` 与 `meta.json`；ESA 不导出私钥）。
6. 要让容器内测速站通道工作，需给 MoviePilot 容器接入一个 `enable_ipv6: true` 的 Docker 网络（默认 `gateway_mode_ipv6=nat`，容器出站由 Docker NAT 成宿主机 IPv6）；未启用时插件会自动回退宿主 IPv6 文件。
6. 不用内嵌网关时关闭 `gateway_enabled`，按「微信互联标准版」填写外部网关域名即可；此时 Hub 配置区域不显示且不生效。

完整使用说明：[docs/usage.md](docs/usage.md)。

## 接口文档

- 插件接口（`/api/v1/plugin/AgentTrustRelay/*`）：[docs/api.md](docs/api.md)
- 内嵌 Gateway 接口：`/api/v1/plugin/AgentTrustRelay/api/relay/*` 与 `/api/v1/plugin/AgentTrustRelay/api/admin/*`（仅内嵌网关开启时可用）
- 认证：`X-API-KEY`（MoviePilot API_TOKEN）或用户登录返回的 `Authorization: Bearer <token>`；`bear` 路由二者均接受，`apikey` 只接受 API Key；`allow_anonymous` 路由用于插件页二维码/证书按钮（带页面 nonce 校验）。

## 项目架构

```text
plugins.v3/agenttrustrelay/
├─ __init__.py        插件生命周期、配置/表单/页面、连接器、ESA/证书服务、API 路由
├─ trust_api.py       授信/通知/微信绑定/站点/插件/系统等 API 公共实现（hermes 共享）
├─ relay_core.py      出站 WSS 连接器核心（X25519 + NaCl box 端到端加密）
├─ gateway_app.py     FastAPI 内嵌 Relay Gateway 主体（由 gateway_server.py 子进程加载）
├─ gateway_server.py  子进程入口（uvicorn 127.0.0.1:18778）
├─ esa_sync.py        阿里云 ESA/DDNS/CNAME/免费证书 API 封装
├─ selfservice.py     站点签到/保号规则自给执行
├─ vendor/            内置 nacl 等依赖
└─ deps/              内置 PT 站点保号规则
```

连接架构：
```text
MP小程序公共版 ──HTTPS(密文)──▶ MoviePilot 插件路由 /api/v1/plugin/AgentTrustRelay/api/relay/*
                                      │
                                      ▼ 127.0.0.1:18778
                              内嵌 Relay Gateway ◀──WSS 出站(密文)── 本插件连接器
                                      ▲                                  │
                                      └─ 可选 ESA/DDNS/证书同步          ▼
                                                              MoviePilot 本体与站点
```
详细架构与端到端协议：[docs/architecture.md](docs/architecture.md)。

## 版本功能与区别

- 完整版本历史：[docs/versions.md](docs/versions.md)
- 四版差异速览：基础版（外部网关）→ 互联网关版（内嵌网关 + 可选 ESA）；直连标准版（无网关直连 MP）→ 直连网关版（直连 + ESA）。

## 隐私与安全

- 端到端加密：设备 X25519 私钥只存小程序本地；Gateway 只转发密文，不保存 MoviePilot 密码/JWT/聊天明文。
- 内嵌网关关闭时不会启动 18778 端口，也不会暴露 `/api/relay/*` 代理。
- ESA 功能关闭时不出现在页面、不注册服务、不访问阿里云；卸载时会删除本地证书文件与证书数据行。
- 仓库不包含真实密钥、域名、AppID/AppSecret 或用户数据。

## 常见问题

- **插件页显示未连接**：内嵌网关开启时确认 18778 进程正常、`gateway_enabled=true`；关闭时确认外部网关域名可访问、`/api/relay/healthz` 返回正常。
- **修改开关后页面没变化**：保存配置后重新打开插件页（表单/页面按已保存配置条件渲染）。
- **ESA 页面看不到证书/配置**：检查 `esa_enabled` 是否为开启状态（默认关闭）。
- **卸载后残留证书**：插件会延迟检查已安装列表并删除 `/config/relay-allinone/certs` 与 `ssl_cert` 数据；如手动删除过插件目录，请同时清理该目录。


> 启用插件并打开 ESA 开关后，插件会立即按双线路自动检测 IPv6 并在插件页 IPv6 卡片显示当前地址与线路来源，无需等阿里云 AccessKey 填写完成；阿里云配置完整后再同步 ESA 解析、回源与证书。
