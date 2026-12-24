# 微信互联中转（全能版）

MoviePilot v3 插件：插件内置 Relay Gateway（回环端口 18778），通过动态路由 `/api/v1/plugin/AgentTrustRelay/api/relay/*` 对外提供中转接口，并支持阿里云 ESA/DDNS 自动回源与 IPv6 监测。

## 配置项

- 启用插件
- 站点名称（全局唯一）
- 阿里云 AccessKey、DDNS 域名、回源域名、回源端口
- 授信用户
- 定时自动签到（可选）
- Hub 模式（可选）

详细的部署说明见仓库根目录 `README.md` 与 `docs/deploy.md`。
