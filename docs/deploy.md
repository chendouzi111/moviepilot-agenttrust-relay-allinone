# 部署指南

## 1. 部署 Relay Gateway

Relay Gateway 已独立为仓库：https://github.com/chendouzi111/moviepilot-relay-gateway

提供两套部署方式（Docker Compose 推荐；本地 venv + systemd 脚本），安装、配置、Nginx 反代与卸载说明见该仓库 `README.md` 与 `docs/install.md`。

## 2. 安装 AgentTrustRelay 插件（NAS）

1. 复制插件到 MoviePilot 本地插件目录：

```bash
cp -r plugins.v3/agenttrustrelay /config/local-plugins/plugins.v3/
```

2. 合并 `package.v3.json` 到 `/config/local-plugins/package.v3.json`。
3. 安装/重装：

```bash
curl -X GET "http://127.0.0.1:3000/api/v1/plugin/install/AgentTrustRelay?force=true" \
  -H "X-API-KEY: <API_TOKEN>"
```

4. 在插件页配置并保存：

- `enabled: true`
- `gateway_url: relay.example.com  # 只填域名即可，自动识别独立网关/插件版网关`
- `site_name: 我家的 NAS`
- 智能助手权限：统一由 MoviePilot 用户管理 → 用户权限 → 智能助手控制
- 小程序 AppID / AppSecret / 模板 ID 统一在 Hub 配置，插件与内嵌网关管理页均不保存；内嵌网关管理页配置 Hub（必选）与站点/用户授权（网关公开地址自动识别）

5. 验证：

```bash
curl "http://127.0.0.1:3000/api/v1/plugin/AgentTrustRelay/relay/status" \
  -H "X-API-KEY: <API_TOKEN>"
# connected=true, site_id=site_xxx, devices=0
```


## 2.1 网关管理页

- 打开 `https://<Gateway 域名>/admin`：首次访问创建管理员账号密码（scrypt 哈希存数据库），之后可在页内修改账号/密码。
- 内嵌网关管理页配置 Hub（Hub 地址/Gateway ID/Gateway Secret，必选）与站点/用户授权；小程序 AppID/AppSecret/模板 ID 只在 Hub 管理页配置。
- 站点与用户授权列表：站点名称（插件上报、只读）、已绑定用户、可绑定数、新用户默认授权（手动授权/自动授权/禁止访问）、保存；点击站点名称展开全部已绑定用户，可逐个设置授权（跟随站点/待授权/允许/禁止）。网关管理页只有网关管理员一种管理角色，所有绑定用户都只是用户。
- 站点名称必须非空且全局唯一（Gateway + 插件双重校验）；新用户默认授权=自动授权时新绑定用户立即可用，手动授权时新绑定用户先进入待授权、需网关管理员点允许后才能使用；每个用户的授权可单独覆盖站点默认。
- 小程序内「网关管理」直接进入原生管理页，不需要 web-view 业务域名；支持按当前选中站点所属网关切换管理地址。

## 3. 绑定小程序

1. 在插件页「微信互联标准版」打开绑定二维码（页面显示本次安全码，120 秒有效）。
2. 打开MP小程序公共版 → 点「绑定 NAS（扫码）」→ 扫描二维码。
3. 核对弹窗中的安全码与插件页一致 → 确认绑定。
4. 选择 NAS → 用 MoviePilot 账号登录。

## 4. 内置站点能力（无需第三方插件）

公共版只需要 AgentTrustRelay（互联网关版）或 AgentTrustRelayStd（基础版）中的一个即可。站点签到核心与保号规则已内置在插件 `deps/` 中：

- 签到：`deps/ptsignin_core/`，自动遍历所有启用的 MoviePilot 站点；HTTP 优先，遇到安全验证时尝试本机 Playwright；结果写入 `/config/<插件ID小写>-signin-result.json`。
- 保号：`deps/ptdepiler_rules/`，内置 PT 站点保号规则；若已加载 `PTDepilerMp` 实例则优先复用其规则/快照，否则自给计算。

不需要安装 `PTSiteSignIn` / `PTDepilerMp`；此前安装的 `AgentTrust`（旧直连版）与它们可以停用，不影响本插件签到/保号。

## 5. 常见问题

- **插件页不显示二维码**：确认 `connected=true`；首次配对需要连接器在线。
- **Gateway 返回 502/504**：检查 NAS 连接器是否在线（`/api/relay/healthz` 的 `sites_online`）。
- **推送失败**：检查 Hub 中的 AppID/AppSecret/模板 ID、用户是否授权订阅消息、剩余额度。
- **保号/签到接口报错**：确认插件已更新到最新版本；保号规则与签到核心均已内置，不需要安装 `PTSiteSignIn` / `PTDepilerMp`。若站点返回安全验证页，需站点侧放行或本机 Playwright。
- **插件重载提示「插件变更正忙」**：本地插件同步需要几秒，稍后重试即可。
