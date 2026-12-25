# 部署指南

## 1. 部署 Relay Gateway（公网服务器）

### 目录准备

把 `gateway/` 上传到服务器 `/opt/relay-gateway`：

```bash
/opt/relay-gateway/
├─ app.py
├─ requirements.txt
├─ Dockerfile
├─ docker-compose.yml
├─ nginx-relay.conf
└─ .env
```

`.env`（权限 600）：

```dotenv
RELAY_WX_APPID=wx你的小程序AppID
RELAY_WX_SECRET=你的小程序AppSecret
RELAY_WX_TEMPLATE_ID=你的订阅消息模板ID
RELAY_WX_STATE=trial
```

`RELAY_WX_STATE`：跳转小程序版本，体验版填 `trial`，正式版发布后改成 `formal`。

### 启动容器

方式 A（本地构建，当前线上使用）：

```bash
cd /opt/relay-gateway
docker compose up -d --build
docker ps --filter name=relay-gateway
```

方式 B（直接拉取 GitHub Actions 发布的预构建镜像）：

```bash
docker pull ghcr.io/chendouzi111/relay-gateway:latest
# 把 docker-compose.yml 中 build: . 替换为：
#   image: ghcr.io/chendouzi111/relay-gateway:latest
docker compose up -d
```

容器监听 `127.0.0.1:18787`，SQLite 数据在 `/opt/relay-gateway/data/relay.db`。

### Nginx + HTTPS

参考 `gateway/nginx-relay.conf`：

- `/api/relay/connector/ws`：WebSocket Upgrade，`proxy_read_timeout 3600s`
- `/api/relay/rpc/`：关闭 `proxy_buffering`、`proxy_request_buffering`、`gzip`，`proxy_read_timeout 3600s`
- `/api/relay/`：普通反代
- `/`：返回 404

配置 HTTPS 证书（Let's Encrypt / acme.sh / 宝塔均可），然后：

```bash
nginx -t && nginx -s reload
curl https://relay.example.com/api/relay/healthz
# {"ok":true,"sites_online":0}  （NAS 插件连上后 sites_online 变为 1）
```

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
- `trusted_users`：可使用智能体的普通用户
- 微信推送相关的小程序 AppID / AppSecret / 模板 ID / Gateway 公开地址不在插件里配置；默认由 Gateway 的 `.env` 提供，可在管理页填写覆盖（不区分跳转版本）

5. 验证：

```bash
curl "http://127.0.0.1:3000/api/v1/plugin/AgentTrustRelay/relay/status" \
  -H "X-API-KEY: <API_TOKEN>"
# connected=true, site_id=site_xxx, devices=0
```


## 2.1 网关管理页

- 打开 `https://<Gateway 域名>/admin`：首次访问创建管理员账号密码（scrypt 哈希存数据库），之后可在页内修改账号/密码。
- 默认小程序配置只有一份，默认使用 Gateway `.env` 且管理页不回显；在管理页填入新值才覆盖，覆盖后除 AppSecret 外均明文显示；清空已覆盖字段并保存恢复默认。
- 站点授权列表列：站点名称（插件上报、只读）、openid、可绑定数、授权状态、用户授权、保存；点击站点名称展开普通用户子行，普通用户不能改可绑定数。
- 站点名称必须非空且全局唯一（Gateway + 插件双重校验）；新站点使用默认配置时默认待授权，可在管理页修改默认授权策略、站点授权、openid 授权和每站点绑定上限。
- 小程序内「网关管理」直接进入原生管理页，不需要 web-view 业务域名；支持按当前选中站点所属网关切换管理地址。

## 3. 绑定小程序

1. 在插件页「微信互联基础版」打开绑定二维码（页面显示本次安全码，120 秒有效）。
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
- **推送失败**：检查 AppID/AppSecret/模板 ID、用户是否授权订阅消息、剩余额度。
- **保号/签到接口报错**：确认插件已更新到最新版本；保号规则与签到核心均已内置，不需要安装 `PTSiteSignIn` / `PTDepilerMp`。若站点返回安全验证页，需站点侧放行或本机 Playwright。
- **插件重载提示「插件变更正忙」**：本地插件同步需要几秒，稍后重试即可。
