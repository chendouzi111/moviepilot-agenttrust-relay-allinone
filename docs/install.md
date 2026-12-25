# 安装教程（微信互联网关版 / AgentTrustRelay）

## 1. 前置条件

- MoviePilot v3（`>=3.0.0`），Docker 部署在 NAS（如 fnOS）。
- 若启用内嵌网关：无需公网服务器；若关闭内嵌网关使用外部网关，则需要一台可公网访问的 Relay Gateway（见配套仓库 `moviepilot-agenttrust-relay` 的 Gateway 部署说明）。
- 若启用 ESA 自动配置：一个已完成 ICP 备案、已接入阿里云 ESA 的域名，及有 ESA/AliDNS 权限的阿里云 AccessKey；宿主机需有脚本把全局 IPv6 写入 `/config/relay-allinone-host-ipv6.txt`。

## 2. 通过 MoviePilot 插件市场安装（推荐）

1. MoviePilot → 插件管理 → 插件市场源，添加或确认已有：
   `https://github.com/chendouzi111/MoviePilot-Plugins`
2. 在插件市场搜索「微信互联网关版」或插件 ID `AgentTrustRelay`。
3. 选择版本 `2.6.0` 安装；启用插件。
4. 插件内嵌依赖（nacl、qrcode、PT 保号规则、独立签到核心 `deps/ptsignin_core`）已打包在插件目录，不需要额外安装 `PTDepilerMp`/`PTSiteSignIn` 等插件。

## 3. 从本仓库安装

### 3.1 加入插件市场源

MoviePilot 插件市场源添加：
`https://github.com/chendouzi111/moviepilot-agenttrust-relay-allinone`
然后搜索 `AgentTrustRelay` 安装（本仓库 `package.v3.json` 不声明 release，走文件列表安装）。

### 3.2 本地插件目录安装

```bash
# 宿主机上的 MoviePilot 配置目录示例：/vol1/1000/docker/moviepilot-v2/config
cp -r plugins.v3/agenttrustrelay /你的配置目录/local-plugins/plugins.v3/
# 将本仓库 package.v3.json 中的 AgentTrustRelay 条目合并进
# /你的配置目录/local-plugins/package.v3.json（不要覆盖其它插件条目）
```

然后在 MoviePilot 中重载插件，或通过“安装本地插件/重载”入口加载；首次本地安装通常已自动同步。

## 4. 启用与基础配置

在 MoviePilot 插件页打开「微信互联网关版」配置：

| 字段 | 建议值 | 说明 |
| --- | --- | --- |
| 启用插件 | 开 | 启用后才能运行服务 |
| 启用内嵌网关服务 | 开（默认） | 开启时自动使用本插件内置 Relay Gateway，`gateway_url` 自动填为本插件服务地址 |
| 站点显示名称 | 我家的 NAS | 非空且全局唯一 |
| 定时自动站点签到 | 按需 | 可选，日期留空=每天 |
| 启用 ESA 自动配置 | 默认关 | 需要时再打开；打开后才显示阿里云/域名/证书配置 |

保存后重新打开插件页，确认显示「内嵌网关连接：已连接」，并出现绑定二维码。

## 5. 内嵌网关 vs 外部网关

- **内嵌网关开启**（默认）：自动启动 `gateway_server.py`（`127.0.0.1:18778`），插件连接器连本地网关；无需公网服务器，只需要小程序能访问到本插件公开地址（例如经 ESA/反向代理的 `https://<域名>/api/v1/plugin/AgentTrustRelay`）。
- **内嵌网关关闭**：表单显示「网关域名/地址」输入框，可自由填写外部 Relay Gateway（只需域名，插件自动识别独立网关/插件版网关），此时行为与「微信互联标准版」一致；Hub 与内置小程序配置区域隐藏且不生效。

## 6. 启用 ESA 自动配置（可选）

1. 打开「启用 ESA 自动配置」开关并保存，重新打开配置表单。
2. 填写：
   - 阿里云 AccessKey ID / Secret（建议使用最小权限 RAM 用户：ESA 与 Aliyun DNS 所需权限）；
   - DDNS 域名（如 `nas.example.com`）、回源/小程序访问域名（如 `mp.example.com`）、回源端口（MoviePilot 端口，默认 3000）；
   - 宿主 IPv6 文件（默认 `/config/relay-allinone-host-ipv6.txt`）；
   - 自动申请/续签证书（默认开）与提前续签天数（默认 30 天）。
3. 保存后插件每 60 秒检查宿主 IPv6；首次同步会：
   - 在 ESA 创建/更新 DDNS 域名与回源域名的 AAAA 记录；
   - 若 ESA 站点为 CNAME 接入（`AccessType=CNAME`），在阿里云 DNS（云解析）自动创建/更新 `CNAME <fqdn>.<CnameZone>`；
   - 创建/更新回源规则（回源到 DDNS 域名:端口）；
   - 调用 ESA `ApplyCertificate` 申请 Let's Encrypt 免费证书，并保存证书公钥到本地 `/config/relay-allinone/certs/cert.pem` 与 `meta.json`。
4. 宿主机 IPv6 辅助脚本（若尚未运行）示例：

```cron
# /etc/cron.d/relay-allinone-ipv6（示例：按实际网卡与路径调整）
* * * * * root /usr/local/bin/relay-allinone-ipv6.sh
```

脚本只需把当前全局 IPv6 写入 `/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt`（容器内路径 `/config/relay-allinone-host-ipv6.txt`）。

## 7. 安装后验证

- 插件列表：`GET /api/v1/plugin/?state=installed&query=AgentTrustRelay` 显示版本 `2.6.0`。
- 状态：`GET /api/v1/plugin/AgentTrustRelay/relay/status` 返回 `enabled=true`、`connected=true`。
- 插件页二维码可生成；小程序扫码绑定成功。
- 打开 ESA 开关时，插件页显示证书卡片；可点击「立即续签证书」手动触发。

## 8. 卸载与清理

- MoviePilot 卸载普通插件会保留配置/插件数据；本插件在 `stop_service` 后延迟检查已安装列表，若确认卸载则删除本地 `/config/relay-allinone/certs` 证书目录及 `ssl_cert` 数据。
- 如需彻底清理，可同时删除插件配置/数据并确认 MoviePilot 已移除 `AgentTrustRelay` 安装目录。
