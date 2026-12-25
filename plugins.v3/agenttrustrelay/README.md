# 微信互联网关版（AgentTrustRelay）

MoviePilot v3 插件：内置 Relay Gateway（可开关）+ 可选阿里云 ESA 自动配置/免费 SSL（开关默认关闭，关闭时不显示不运行）+ 授信/通知/微信推送/站点/插件/系统等全部小程序能力。

## 配置要点

- `gateway_enabled`（默认开）：开启时自动使用本插件内置网关服务地址；关闭时可自由填写外部网关地址（与微信互联基础版一致），Hub/内置小程序配置区域隐藏且不生效。
- `esa_enabled`（默认关）：关闭时不显示任何 ESA 字段/证书卡片，不注册 ESA 同步服务；开启后显示阿里云 AccessKey、DDNS/回源域名、IPv6 文件、证书续签等配置。
- Hub 配置仅在内嵌网关开启时显示并生效；已移除旧 openid 数据迁移功能。

站点签到使用内置独立签到核心（`deps/ptsignin_core`），无需安装/配置 PTSiteSignIn 等第三方插件；自动签到全部启用站点。

详细安装/使用/接口/架构/版本文档见仓库根目录 `README.md` 与 `docs/`。
