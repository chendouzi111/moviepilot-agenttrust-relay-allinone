# 微信互联网关版

MoviePilot v3 插件：插件内置 Relay Gateway（回环端口 18778），通过动态路由 `/api/v1/plugin/AgentTrustRelay/api/relay/*` 对外提供中转接口，并支持阿里云 ESA/DDNS 自动回源与 IPv6 监测。

## 配置项

- 启用插件
- 站点名称（全局唯一）
- 阿里云 AccessKey、DDNS 域名、回源域名、回源端口
- 免费 SSL 证书：自动申请/续签（Let's Encrypt）、证书提前续签天数、插件页手动续签按钮
- 授信用户
- 定时自动签到（可选）
- Hub 模式（可选）

## 自动 CNAME（CNAME 接入站点）

若 ESA 站点为 CNAME 接入（如 `*.a1.initjj.com`），插件在同步 ESA 记录的同时会自动在阿里云 DNS 中创建/更新 `ddns_domain` 与 `origin_domain` 的 CNAME 记录，无需手动到云解析控制台添加。

## 免费 SSL 证书

配置阿里云 AccessKey、DDNS 域名和回源域名后，插件在同步 ESA 解析/回源规则的同时会自动申请 Let's Encrypt 免费证书，并保存到本地 `/config/relay-allinone/certs/cert.pem`（公钥）与 `meta.json`。证书到期前按「证书提前续签天数」自动续签；插件页可查看状态并手动续签。ESA 免费证书私钥由阿里云托管，接口不返回私钥。插件卸载时会自动清理本地证书文件与证书数据。

详细的部署说明见仓库根目录 `README.md` 与 `docs/deploy.md`。

