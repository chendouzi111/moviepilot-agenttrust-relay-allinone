# AgentTrustRelay · 微信互联网关版

在基础版 `moviepilot-agenttrust-relay` 基础上新增：

- **插件内置完整 Relay Gateway**：插件在 MoviePilot 容器内以子进程启动 `gateway_server.py`（本机回环端口 18778），通过插件动态路由 `/api/v1/plugin/AgentTrustRelay/api/relay/*` 和 `/api/admin/*` 对外提供全部中转与管理接口；连接器不需要再连接外部网关。
- **自动配置阿里云 ESA/DDNS**：配置阿里云 AccessKey、DDNS 域名、回源域名后，后台每 60 秒检查宿主 IPv6 文件；地址变化时自动创建/更新 AAAA 记录、回源规则（回源到 DDNS 域名 + MoviePilot 端口 3000）。
- **IPv6 监测辅助脚本**：`scripts/report_ipv6.sh` 在宿主机运行，把当前全局 IPv6 写入 `/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt`（容器内路径 `/config/relay-allinone-host-ipv6.txt`）。
- **完整小程序能力**：沿用基础版的授信、通知、微信推送、站点状态/签到/保号、插件/系统管理及微信互联网关版配对接口。

## 安装

本仓库是「微信互联网关版」（`AgentTrustRelay`）的独立插件项目仓库，可以直接 `git clone` 或下载源码；也可以把本仓库地址加入 MoviePilot 插件市场安装：

```
https://github.com/chendouzi111/moviepilot-agenttrust-relay-allinone
```

如果只想一次看到全部插件（基础版 + 网关版），使用索引仓库：

```
https://github.com/chendouzi111/MoviePilot-Plugins
```

## 结构

- `plugins.v3/agenttrustrelay/__init__.py`：网关版插件（内嵌网关守护、代理路由、ESA 同步、原连接器能力）
- `plugins.v3/agenttrustrelay/gateway_server.py`：内嵌 Gateway 启动器
- `plugins.v3/agenttrustrelay/gateway_app.py`：内嵌 Relay Gateway 应用
- `plugins.v3/agenttrustrelay/esa_sync.py`：阿里云 ESA/DDNS 自动配置
- `scripts/report_ipv6.sh`：宿主机 IPv6 上报脚本

## 隐私

本仓库为公开仓库，不包含真实域名、AppID、AccessKey、密码等个人信息。


## 中心服务 Hub（可选）

多个网关共享同一个小程序时，可启用 Hub 模式：AppID/AppSecret 只保存在 Hub，网关通过 `gateway_id + gateway_secret` 调 Hub 换取网关专属用户标识 `uid`，订阅消息配额和发送也由 Hub 统一管理。未开启时保持原有单机模式。

- Hub 仓库：https://github.com/chendouzi111/moviepilot-agenttrust-hub
- 基础版在网关管理页填写 Hub 地址、Gateway ID、Gateway Secret；网关版在插件配置中填写。
