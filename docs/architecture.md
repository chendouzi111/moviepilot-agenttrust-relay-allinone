# 项目架构与连接架构

## 1. 项目架构

本仓库是「微信互联网关版」插件独立项目仓库，包含：

```text
plugins.v3/agenttrustrelay/
├─ __init__.py        插件本体：生命周期、配置表单/页面、内嵌网关生命周期、
│                     连接器、ESA/证书服务、API 路由与代理
├─ trust_api.py       授信/通知/微信绑定/站点/插件/系统等公共 API 实现
├─ relay_core.py      出站 WSS 连接器（X25519 + NaCl box 端到端加密）
├─ gateway_app.py     FastAPI Relay Gateway 主体（内嵌网关使用）
├─ gateway_server.py  子进程入口：uvicorn 监听 127.0.0.1:18778
├─ esa_sync.py        阿里云 ESA/DDNS/AliDNS CNAME/免费证书 API 封装
├─ gateway_detect.py  外部网关地址自动识别（关闭内嵌网关时）
├─ selfservice.py     站点签到/保号规则自给执行（不依赖第三方插件）
├─ vendor/            内置依赖（nacl、qrcode 等）
└─ deps/              内置 PT 站点保号规则
```

其他目录：

- Relay Gateway 独立部署仓库：https://github.com/chendouzi111/moviepilot-relay-gateway （Docker Compose 推荐 / 本地安装脚本）。
- `scripts/`：宿主机 IPv6 上报脚本等运维辅助脚本。
- `docs/`：安装、使用、接口、架构、版本文档。

## 2. 连接架构

### 2.1 内嵌网关模式（默认）

```text
┌──────────────────┐  HTTPS(端到端密文)   ┌────────────────────────────────────────────┐
│  MP小程序公共版   │ ──────────────────▶ │ MoviePilot v3 容器                          │
│  （用户手机）     │ ◀────────────────── │ /api/v1/plugin/AgentTrustRelay/api/relay/*  │
└──────────────────┘                     │            │ 反向代理（127.0.0.1）          │
                                         │            ▼                              │
                                         │  内嵌 Relay Gateway (127.0.0.1:18778)      │
                                         │            ▲ WSS 出站(端到端密文)            │
                                         │            │                              │
                                         │      本插件连接器 ── 调用本机 MP 3000       │
                                         └────────────────────────────────────────────┘
```

- 小程序不直接连接 18778；请求经 MoviePilot 插件前缀 `/api/v1/plugin/AgentTrustRelay/api/relay/*` 中转。
- 内嵌网关子进程由插件用容器内 Python 启动，使用 `/config/relay-allinone/relay.db` 保存站点/设备等元数据。
- 插件连接器以 `wss/ws://127.0.0.1:18778/api/relay/connector/ws` 连接本机网关，`plugin_id=AgentTrustRelay`。
- 关闭内嵌网关（`gateway_enabled=false`）时不启动 18778 子进程，也不开放 `/api/relay/*`、`/api/admin/*` 代理；插件按标准版方式使用 `gateway_url` 外部网关。

### 2.2 关闭内嵌网关（外部网关模式）

```text
MP小程序公共版 ──HTTPS(密文)──▶ 外部 Relay Gateway ◀──WSS 出站(密文)── 本插件连接器 ──▶ MP 3000
```

此时插件行为与「微信互联标准版」一致；Hub 原本在外部网关上配置，插件内 Hub 配置不显示且不生效。

### 2.3 ESA 自动配置（可选，`esa_enabled=true`）

```text
容器内测速站（最多每 10 分钟一次，主通道）──┐
宿主机 cron/脚本 ──写入──▶ /config/relay-allinone-host-ipv6.txt ──▶ 回退通道
                                      │
                                      ▼
                          本插件 EsaSync 服务（60s）
                          ├─ ESA: AAAA 记录（DDNS / 回源域名）
                          ├─ Aliyun DNS: CNAME 到 <fqdn>.<CnameZone>
                          ├─ ESA: 回源规则（到 DDNS:origin_port）
                          └─ ESA: 免费证书申请/续签 → 本地 cert.pem + meta.json
```

- 仅用于 CNAME 接入的 ESA 站点会额外维护阿里云 DNS 的 CNAME；否则仅维护 ESA 记录。
- 证书私钥不导出：本地 `cert.pem` 是证书公钥，`meta.json` 记录证书元数据；卸载时删除证书目录与 `ssl_cert` 数据。
- ESA 关闭时不注册同步服务、不读取阿里云配置、页面不显示任何 ESA 内容。

## 3. 安全模型

- 端到端加密：设备 X25519 密钥对在小程序本地生成，私钥不上传；请求/响应/SSE 通过 X25519 + XSalsa20-Poly1305 加密；Gateway 仅转发 `{site_id, device_id, box}`。
- 管理接口 `/api/v1/plugin/AgentTrustRelay/...` 使用 MoviePilot `X-API-KEY` 或用户 JWT；绑定二维码/解绑/续签按钮按权限限制；续签按钮使用页面一次性 nonce 校验且不暴露长期凭据。
- 远程模型/第三方插件：站点签到/保号规则内置，不依赖其他第三方插件运行。
- 仓库与 Release 包不含真实 AccessKey、AppSecret、域名、AppID、模板 ID 或用户数据。

## 4. 数据与文件

| 数据/文件 | 位置 | 说明 |
| --- | --- | --- |
| 插件配置 | MoviePilot 插件实例 | `gateway_enabled`、`esa_enabled` 等全部配置 |
| 插件业务数据 | MoviePilot `plugindata` 表 | 站点身份、设备、绑定、`ssl_cert` 等 |
| 内嵌网关数据库 | `/config/relay-allinone/relay.db` | 站点/成员/设备/设置/管理审计 |
| 内嵌网关主密钥 | `/config/relay-allinone/master.key` | 加密 AppSecret 等敏感配置 |
| 宿主 IPv6 文件 | `/config/relay-allinone-host-ipv6.txt` | 回退通道：宿主机脚本写入的当前全局 IPv6；主通道为容器内每 10 分钟测速站获取并做 ≥10 分钟稳定确认 |
| 证书目录 | `/config/relay-allinone/certs/` | 仅证书公钥 `cert.pem` 与 `meta.json`；卸载清理 |
