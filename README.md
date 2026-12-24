> **已合并：全能版与标准版现在统一发布在一个仓库 [moviepilot-agenttrust-relay](https://github.com/chendouzi111/moviepilot-agenttrust-relay)。请在 MoviePilot 插件市场添加该仓库地址，即可同时看到 `AgentTrustRelay`（全能版）与 `AgentTrustRelayStd`（标准版）。本仓库仅作历史归档。**

# AgentTrustRelay · 微信互联中转全能版

在标准版 `moviepilot-agenttrust-relay` 基础上新增：

- **插件内置完整 Relay Gateway**：插件在 MoviePilot 容器内以子进程启动 `gateway_server.py`（本机回环端口 18778），通过插件动态路由 `/api/v1/plugin/AgentTrustRelay/api/relay/*` 和 `/api/admin/*` 对外提供全部中转与管理接口；连接器不需要再连接外部网关。
- **自动配置阿里云 ESA/DDNS**：配置阿里云 AccessKey、DDNS 域名、回源域名后，后台每 60 秒检查宿主 IPv6 文件；地址变化时自动创建/更新 AAAA 记录、回源规则（回源到 DDNS 域名 + MoviePilot 端口 3000）。
- **IPv6 监测辅助脚本**：`scripts/report_ipv6.sh` 在宿主机运行，把当前全局 IPv6 写入 `/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt`（容器内路径 `/config/relay-allinone-host-ipv6.txt`）。
- **完整小程序能力**：沿用标准版的授信、通知、微信推送、站点状态/签到/保号、插件/系统管理及微信互联中转配对接口。

## 安装

### 从插件市场安装

本仓库符合 MoviePilot 插件仓库规范（`package.v3.json` + `plugins.v3/agenttrustrelay/` + `release: true`）。在 MoviePilot「插件市场」添加仓库地址：

```
https://github.com/chendouzi111/moviepilot-agenttrust-relay-allinone
```

搜索 `微信互联中转（全能版）` 安装 `AgentTrustRelay`。注意：全能版插件 ID 与官方/其它市场的 `AgentTrustRelay` 重名，请勿同时配置多个包含该 ID 的市场；如已安装旧版，需先卸载再切换来源。

### 手动安装

1. 安装插件、部署共享小程序；在插件配置页填写站点名称、阿里云 AccessKey、DDNS 域名、回源域名、小程序 AppID/Secret/模板 ID、回源端口（默认 3000）。
2. 在宿主机部署 IPv6 上报脚本（cron 每分钟）：

   ```bash
   install -m 755 scripts/report_ipv6.sh /usr/local/bin/relay-allinone-ipv6.sh
   echo '* * * * * root /usr/local/bin/relay-allinone-ipv6.sh' > /etc/cron.d/relay-allinone-ipv6
   ```

3. 阿里云 ESA 中需先有对应根域名的站点（Entrance 免费版即可）；插件会自动维护记录和回源规则。
4. 小程序扫码地址由插件 QR 里的 `u` 决定：`https://<回源域名>/api/v1/plugin/AgentTrustRelay`；请确保该域名已在小程序 request 合法域名列表中。

## 结构

- `plugins.v3/agenttrustrelay/__init__.py`：全能版插件（内嵌网关守护、代理路由、ESA 同步、原连接器能力）
- `plugins.v3/agenttrustrelay/gateway_server.py`：内嵌 Gateway 启动器
- `plugins.v3/agenttrustrelay/gateway_app.py`：内嵌 Relay Gateway 应用
- `plugins.v3/agenttrustrelay/esa_sync.py`：阿里云 ESA/DDNS 自动配置
- `scripts/report_ipv6.sh`：宿主机 IPv6 上报脚本

## 隐私

本仓库为公开仓库，不包含真实域名、AppID、AccessKey、密码等个人信息。


## 中心服务 Hub（可选）

多个网关共享同一个小程序时，可启用 Hub 模式：AppID/AppSecret 只保存在 Hub，网关通过 `gateway_id + gateway_secret` 调 Hub 换取网关专属用户标识 `uid`，订阅消息配额和发送也由 Hub 统一管理。未开启时保持原有单机模式。

- Hub 仓库：https://github.com/chendouzi111/moviepilot-agenttrust-hub
- 标准版在网关管理页填写 Hub 地址、Gateway ID、Gateway Secret；全能版在插件配置中填写。
