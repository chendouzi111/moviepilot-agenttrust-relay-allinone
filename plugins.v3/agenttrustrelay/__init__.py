"""AgentTrustRelay：把本机 MoviePilot 通过出站 WSS 长连接接到 Relay Gateway。

- NAS 不需要公网 IP
- 端到端加密：Gateway 只转发 {site_id, device_id, 密文}；解密只在本插件与小程序之间
- 配对：插件生成一次性二维码（微信扫码），绑定 openid ↔ 站点设备
"""
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.sdk.logging import logger
from app.sdk.security import verify_token

_PKG_DIR = os.path.dirname(os.path.abspath(__file__))
_VENDOR_DIR = os.path.join(_PKG_DIR, "vendor")
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

try:
    from .relay_core import RelayConnectorCore, b64e, fingerprint_of
except Exception:  # pragma: no cover
    from relay_core import RelayConnectorCore, b64e, fingerprint_of

try:
    from .trust_api import TrustApiMixin
except Exception:  # pragma: no cover
    from trust_api import TrustApiMixin


def cron_from_schedule(date_text: str, time_text: str) -> Tuple[str, str]:
    """把用户选择的日期/时间转换为 cron 表达式。返回 (cron, 错误信息)。"""
    time_text = str(time_text or "").strip() or "08:00"
    m = re.match(r"^(\d{1,2}):(\d{2})$", time_text)
    if not m:
        return "", "执行时间格式应为 HH:MM"
    hour = int(m.group(1))
    minute = int(m.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return "", "执行时间超出范围"
    date_text = str(date_text or "").strip()
    if date_text:
        try:
            dt = datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            return "", "执行日期格式应为 YYYY-MM-DD"
        return f"{minute} {hour} {dt.day} {dt.month} *", ""
    return f"{minute} {hour} * * *", ""


class AgentTrustRelay(TrustApiMixin, _PluginBase):
    """MoviePilot 微信小程序连接器（端到端加密）+ 小程序整套管理能力（授信/通知/推送/站点/插件/系统）。"""

    plugin_name = "微信互联中转（全能版）"
    plugin_desc = "全能版：插件内置 Relay Gateway（无需公网服务器）、自动配置阿里云 ESA/DDNS 回源并监测 IPv6 变化，同时内置授信/通知/微信推送/站点签到保号等小程序能力。"
    plugin_icon = "agenttrustrelay.png"
    plugin_version = "2.2.1"
    plugin_label = "工具,微信,中转"
    plugin_author = "chendouzi"
    author_url = "https://github.com/chendouzi111"
    plugin_config_prefix = "agenttrustrelay_"
    plugin_order = 101
    auth_level = 1

    _enabled = False
    _gateway_url = ""
    _site_name = ""
    _core: Optional[RelayConnectorCore] = None
    _identity: Dict[str, str] = {}
    _devices: Dict[str, str] = {}
    _lock = threading.RLock()
    _auto_signin_enabled = False
    _auto_signin_date = ""
    _auto_signin_time = "08:00"
    _auto_signin_cron = ""
    _hub_enabled = False
    _hub_url = ""
    _hub_gateway_id = ""
    _hub_gateway_secret = ""
    _hub_legacy_openid = False
    _gw_proc: Optional[subprocess.Popen] = None
    _gw_port = 18778
    _aliyun_ak = ""
    _aliyun_sk = ""
    _ddns_domain = ""
    _origin_domain = ""
    _origin_port = 3000
    _ipv6_file = "/config/relay-allinone-host-ipv6.txt"
    _wx_appid = ""
    _wx_secret = ""
    _wx_template_id = ""
    _public_base_url = ""
    _wx_default_appid = ""
    _wx_default_secret = ""
    _wx_default_template_id = ""
    _plugin_dir = _PKG_DIR

    def init_plugin(self, config: Optional[dict] = None):
        self.stop_service()
        self._enabled = False
        self._gateway_url = ""
        self._site_name = ""
        self._auto_signin_enabled = False
        self._auto_signin_date = ""
        self._auto_signin_time = "08:00"
        self._auto_signin_cron = ""
        self._hub_enabled = False
        self._hub_url = ""
        self._hub_gateway_id = ""
        self._hub_gateway_secret = ""
        self._hub_legacy_openid = False
        if not config:
            self.init_trust_config({})
            return
        legacy_wx_keys = [
            key for key in ("wechat_appid", "wechat_appsecret", "wechat_template_id", "wechat_state")
            if key in config
        ]
        if legacy_wx_keys:
            clean_config = {key: value for key, value in config.items() if key not in legacy_wx_keys}
            try:
                self.update_config(clean_config)
                logger.info(f"微信互联中转：已从插件配置移除旧版微信密钥项 {legacy_wx_keys}")
            except Exception as error:  # noqa: BLE001
                logger.warning(f"微信互联中转：清理旧版微信配置失败：{error}")
            config = clean_config
        enabled = bool(config.get("enabled"))
        self._site_name = str(config.get("site_name") or "").strip()[:64]
        self._auto_signin_enabled = bool(config.get("auto_signin_enabled"))
        self._auto_signin_date = str(config.get("auto_signin_date") or "").strip()
        self._auto_signin_time = str(config.get("auto_signin_time") or "08:00").strip() or "08:00"
        self._auto_signin_cron = ""
        if self._auto_signin_enabled:
            cron, err = cron_from_schedule(self._auto_signin_date, self._auto_signin_time)
            if err:
                logger.warning(f"微信互联中转：自动签到时间配置无效：{err}")
            else:
                self._auto_signin_cron = cron
        self._hub_enabled = bool(config.get("hub_enabled"))
        self._hub_url = str(config.get("hub_url") or "https://relay.example.com/hub").strip().rstrip("/")
        self._hub_gateway_id = str(config.get("hub_gateway_id") or "").strip()
        self._hub_gateway_secret = str(config.get("hub_gateway_secret") or "").strip()
        self._hub_legacy_openid = bool(config.get("hub_legacy_openid"))
        self._aliyun_ak = str(config.get("aliyun_access_key_id") or "").strip()
        self._aliyun_sk = str(config.get("aliyun_access_key_secret") or "").strip()
        self._ddns_domain = str(config.get("ddns_domain") or "").strip().lower()
        self._origin_domain = str(config.get("origin_domain") or "").strip().lower()
        try:
            self._origin_port = int(config.get("origin_port") or 3000)
        except (TypeError, ValueError):
            self._origin_port = 3000
        self._ipv6_file = str(config.get("ipv6_file") or "/config/relay-allinone-host-ipv6.txt").strip()
        self._load_wx_defaults()
        # 插件设置里的 wx_* 字段只表示覆盖值；为空时使用隐藏的部署默认小程序配置
        self._wx_appid = str(config.get("wx_appid") or "").strip() or self._wx_default_appid
        self._wx_secret = str(config.get("wx_appsecret") or "").strip() or self._wx_default_secret
        self._wx_template_id = str(config.get("wx_template_id") or "").strip() or self._wx_default_template_id
        self._public_base_url = str(config.get("public_base_url") or "").strip().rstrip("/")
        self.init_trust_config(config)
        self._prepare_identity()
        # 全部配置与身份就绪后再置为启用，避免配置保存/热重载期间旧守护线程用空地址启动连接器
        self._gateway_url = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
        self._enabled = enabled
        if self._enabled:
            self._start_embedded_gateway()
            self._start_core()

    def get_state(self) -> bool:
        return self._enabled

    def _prepare_identity(self) -> None:
        """加载或生成站点身份（X25519 密钥对 + site_id + secret），持久化到插件数据。"""
        try:
            data = self.get_data("identity") or {}
        except Exception:
            data = {}
        if isinstance(data, dict) and data.get("site_id") and data.get("priv") and data.get("secret"):
            self._identity = dict(data)
            if self._site_name and self._identity.get("name") != self._site_name:
                self._identity["name"] = self._site_name
                try:
                    self.save_data("identity", self._identity)
                except Exception:
                    pass
        else:
            from nacl.public import PrivateKey

            priv = PrivateKey.generate()
            pub = base64.b64encode(bytes(priv.public_key)).decode("ascii")
            self._identity = {
                "site_id": "site_" + secrets.token_hex(8),
                "secret": secrets.token_urlsafe(24),
                "priv": base64.b64encode(bytes(priv)).decode("ascii"),
                "pub": pub,
                "name": self._site_name or "MoviePilot NAS",
            }
            try:
                self.save_data("identity", self._identity)
            except Exception as error:  # noqa: BLE001
                logger.error(f"微信互联中转：保存站点身份失败：{error}")
        if not self._identity.get("name"):
            self._identity["name"] = "MoviePilot NAS"
        try:
            devs = self.get_data("devices") or {}
            self._devices = {str(k): str(v) for k, v in devs.items()} if isinstance(devs, dict) else {}
        except Exception:
            self._devices = {}

    def _save_devices(self, devices: Dict[str, str]) -> None:
        self._devices = dict(devices)
        try:
            self.save_data("devices", self._devices)
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联中转：保存设备列表失败：{error}")

    def _start_core(self) -> None:
        with self._lock:
            if not self._gateway_url.startswith(("ws://", "wss://")):
                self._gateway_url = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
            if self._core is not None and self._core.is_alive():
                if getattr(self._core, "gateway_url", "") == self._gateway_url:
                    return
                try:
                    self._core.stop()
                except Exception:
                    pass
            self._core = RelayConnectorCore(
                gateway_url=self._gateway_url,
                identity=self._identity,
                devices=self._devices,
                save_devices=self._save_devices,
                plugin_id=self.__class__.__name__,
            )
            self._core.start()
            logger.info(f"微信互联中转：连接器已启动 site_id={self._core.site_id} 指纹={self._core.share_code}")

    def _ensure_core(self) -> None:
        if not self._enabled:
            return
        if not self._gateway_url.startswith(("ws://", "wss://")):
            self._gateway_url = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
        # 先确保内嵌网关存活，再检查连接器，避免连接器先于网关启动后进入异常重连
        self._start_embedded_gateway()
        core = self._core
        if core is None or not core.is_alive() or getattr(core, "gateway_url", "") != self._gateway_url:
            self._start_core()

    def auto_signin_tick(self) -> None:
        """每分钟检查一次自动签到计划，命中 cron 且当天未执行时触发签到。"""
        if not (self._enabled and self._auto_signin_enabled and self._auto_signin_cron):
            return
        parts = self._auto_signin_cron.split()
        if len(parts) != 5:
            return
        try:
            minute, hour, dom, month = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            return
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if self._auto_signin_date and today != self._auto_signin_date:
            return
        if now.minute != minute or now.hour != hour:
            return
        if dom != "*" and dom != now.day:
            return
        if month != "*" and month != now.month:
            return
        key = today + " " + now.strftime("%H:%M")
        if self.get_data("auto_signin_last") == key:
            return
        try:
            try:
                from . import selfservice as _ss
            except Exception:  # pragma: no cover
                import selfservice as _ss  # type: ignore
            started, message = _ss.signin_start(False)
            self.save_data("auto_signin_last", key)
            self.save_data("auto_signin_result", {"time": key, "started": bool(started), "message": str(message)})
            logger.info(f"微信互联中转：定时自动签到已触发 {key} ({message})")
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联中转：定时自动签到失败：{error}")

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        services: List[Dict[str, Any]] = []
        try:
            from apscheduler.triggers.interval import IntervalTrigger

            if self._enabled:
                services.append(
                    {
                        "id": "AgentTrustRelay.GatewayWatchdog",
                        "name": "微信互联中转全能版 - 内嵌网关守护",
                        "trigger": IntervalTrigger(seconds=15),
                        "func": self._ensure_embedded_gateway,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._auto_signin_enabled and self._auto_signin_cron:
                services.append(
                    {
                        "id": "AgentTrustRelay.AutoSignIn",
                        "name": "微信互联中转 - 定时自动站点签到",
                        "trigger": IntervalTrigger(seconds=30),
                        "func": self.auto_signin_tick,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._aliyun_ak and self._aliyun_sk and self._ddns_domain:
                services.append(
                    {
                        "id": "AgentTrustRelay.EsaSync",
                        "name": "微信互联中转全能版 - ESA/DDNS 自动同步",
                        "trigger": IntervalTrigger(seconds=60),
                        "func": self.esa_sync_tick,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._gateway_url:
                services.append(
                    {
                        "id": "AgentTrustRelay.Watchdog",
                        "name": "微信互联中转 - 连接守护",
                        "trigger": IntervalTrigger(seconds=30),
                        "func": self._ensure_core,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._gateway_url:
                services.append(
                    {
                        "id": "AgentTrustRelay.WxSubscribePush",
                        "name": "微信互联中转 - 微信订阅消息推送",
                        "trigger": IntervalTrigger(seconds=15),
                        "func": self.wx_push_pending,
                        "kwargs": {},
                    }
                )
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联中转：注册后台服务失败：{error}")
        return services

    def _load_wx_defaults(self) -> None:
        """读取部署默认小程序配置（不出现在插件设置表单中，仅用于被设置覆盖前的默认值）。"""
        self._wx_default_appid = ""
        self._wx_default_secret = ""
        self._wx_default_template_id = ""
        try:
            with open("/config/relay-allinone/wx-default.json", "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._wx_default_appid = str(data.get("appid") or "").strip()
                self._wx_default_secret = str(data.get("appsecret") or "").strip()
                self._wx_default_template_id = str(data.get("template_id") or "").strip()
        except Exception:
            pass

    # ------------------------------------------------------------------ all-in-one embedded gateway
    def _gateway_env(self) -> Dict[str, str]:
        base_dir = "/config/relay-allinone"
        try:
            os.makedirs(base_dir, exist_ok=True)
        except Exception:
            pass
        public = self._public_base_url or (
            f"https://{self._origin_domain}/api/v1/plugin/AgentTrustRelay" if self._origin_domain else ""
        )
        env = dict(os.environ)
        env.update(
            {
                "RELAY_DB": os.path.join(base_dir, "relay.db"),
                "RELAY_MASTER_KEY_FILE": os.path.join(base_dir, "master.key"),
                "RELAY_PUBLIC_BASE_URL": public,
                "RELAY_NEW_SITE_AUTH_DEFAULT": "approved",
                "RELAY_WX_APPID": self._wx_appid,
                "RELAY_WX_SECRET": self._wx_secret,
                "RELAY_WX_TEMPLATE_ID": self._wx_template_id,
                "RELAY_WX_STATE": "formal",
                "RELAY_EMBEDDED_HOST": "127.0.0.1",
                "RELAY_EMBEDDED_PORT": str(self._gw_port),
                "RELAY_HUB_ENABLED": "1" if self._hub_enabled else "0",
                "RELAY_HUB_URL": self._hub_url,
                "RELAY_HUB_GATEWAY_ID": self._hub_gateway_id,
                "RELAY_HUB_GATEWAY_SECRET": self._hub_gateway_secret,
                "RELAY_HUB_LEGACY_OPENID": "1" if self._hub_legacy_openid else "0",
            }
        )
        return env

    def _start_embedded_gateway(self) -> None:
        with self._lock:
            proc = self._gw_proc
            if proc is not None and proc.poll() is None:
                return
            self._stop_embedded_gateway_locked()
            log_path = "/config/relay-allinone/gateway.log"
            try:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                stderr = open(log_path, "a", buffering=1)
            except Exception:
                stderr = subprocess.DEVNULL
            try:
                self._gw_proc = subprocess.Popen(
                    [sys.executable, os.path.join(_PKG_DIR, "gateway_server.py")],
                    cwd=_PKG_DIR,
                    env=self._gateway_env(),
                    stdout=stderr,
                    stderr=stderr,
                )
                logger.info(f"微信互联中转全能版：内嵌 Gateway 已启动 pid={self._gw_proc.pid} port={self._gw_port}")
            except Exception as error:  # noqa: BLE001
                self._gw_proc = None
                logger.error(f"微信互联中转全能版：启动内嵌 Gateway 失败：{error}")

    def _stop_embedded_gateway_locked(self) -> None:
        proc = self._gw_proc
        self._gw_proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _stop_embedded_gateway(self) -> None:
        with self._lock:
            self._stop_embedded_gateway_locked()

    def _ensure_embedded_gateway(self) -> None:
        if not self._enabled:
            return
        with self._lock:
            proc = self._gw_proc
            if proc is not None and proc.poll() is None:
                return
        self._start_embedded_gateway()
        self._ensure_core()

    def _read_ipv6(self) -> str:
        try:
            with open(self._ipv6_file, "r") as f:
                value = f.read().strip().splitlines()[0].strip()
        except Exception:
            return ""
        try:
            import ipaddress

            ipaddress.IPv6Address(value)
        except Exception:
            return ""
        return value

    def esa_sync_tick(self) -> None:
        """定时读取宿主 IPv6 文件，自动更新阿里云 ESA 记录和回源规则。"""
        if not (self._enabled and self._aliyun_ak and self._aliyun_sk and self._ddns_domain):
            return
        state = self.get_data("esa_state") or {}
        now = time.time()
        if now - float(state.get("last_attempt") or 0) < 20:
            return
        ipv6 = self._read_ipv6()
        if not ipv6:
            if state.get("error") != "等待宿主 IPv6 文件":
                self.save_data("esa_state", {"error": "等待宿主 IPv6 文件", "last_attempt": now})
            return
        if state.get("ipv6") == ipv6 and state.get("ok") and now - float(state.get("last_ok") or 0) < 3600:
            return
        try:
            from .esa_sync import AliyunESA

            esa = AliyunESA(self._aliyun_ak, self._aliyun_sk)
            result = esa.sync(ipv6, self._ddns_domain, self._origin_domain or self._ddns_domain, self._origin_port)
            result.update({"ok": True, "last_ok": now, "last_attempt": now, "error": ""})
            self.save_data("esa_state", result)
            logger.info(f"微信互联中转全能版：ESA 同步完成 {result}")
        except Exception as error:  # noqa: BLE001
            self.save_data("esa_state", {"ok": False, "ipv6": ipv6, "last_attempt": now, "error": str(error)})
            logger.warning(f"微信互联中转全能版：ESA 同步失败：{error}")

    async def api_gateway_proxy(self, request: Request, rest: str = "") -> Response:
        """匿名代理到内嵌 Gateway（/api/relay/* 与 /api/admin/*，支持流式响应）。"""
        full = request.url.path or ""
        prefix = "/api/admin/" if "/api/admin/" in full else "/api/relay/"
        target = f"http://127.0.0.1:{self._gw_port}{prefix}{rest}"
        query = request.url.query
        if query:
            target += "?" + query
        body = await request.body()
        headers = {}
        for key in ("authorization", "content-type", "x-site-id", "x-site-secret", "x-csrf-token", "accept"):
            value = request.headers.get(key)
            if value:
                headers[key] = value
        client = httpx.AsyncClient(timeout=None, trust_env=False)
        try:
            req = client.build_request(request.method, target, headers=headers, content=body)
            upstream = await client.send(req, stream=True)
        except Exception as error:  # noqa: BLE001
            await client.aclose()
            return JSONResponse(status_code=502, content={"success": False, "detail": f"内嵌网关未就绪：{error}"})
        resp_headers = {}
        for key, value in upstream.headers.items():
            if key.lower() in ("content-length", "transfer-encoding", "connection", "keep-alive", "proxy-authenticate"):
                continue
            resp_headers[key] = value

        async def streamer():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(streamer(), status_code=upstream.status_code, headers=resp_headers)

    def stop_service(self) -> None:
        with self._lock:
            core = self._core
            self._core = None
        if core is not None:
            try:
                core.stop()
            except Exception:
                pass
        self._stop_embedded_gateway()

    # ------------------------------------------------------------------ gateway HTTP helpers
    def _http_base(self) -> str:
        url = self._gateway_url
        if url.startswith("wss://"):
            url = "https://" + url[6:]
        elif url.startswith("ws://"):
            url = "http://" + url[5:]
        parsed = urllib.parse.urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _create_pair_qr(self) -> Dict[str, Any]:
        if not self._identity.get("site_id"):
            self._prepare_identity()
        # 配置了 site_name 时同步更新
        if self._site_name and self._core is not None:
            self._core.identity["name"] = self._site_name
        url = self._http_base() + "/api/relay/site/pair/create"
        req = urllib.request.Request(
            url,
            method="POST",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-Site-Id": self._identity["site_id"],
                "X-Site-Secret": self._identity["secret"],
            },
        )
        # 不走系统代理，直连 Gateway（NAS 可直连公网）
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read().decode("utf-8"))
                detail = body.get("detail") or body.get("message") or str(error.code)
            except Exception:
                detail = str(error.code)
            raise RuntimeError(str(detail))
        if not data.get("success"):
            raise RuntimeError(str(data.get("message") or "生成绑定码失败"))
        return data.get("data") or {}

    # ------------------------------------------------------------------ API
    @staticmethod
    def _is_admin(payload: TokenPayload) -> bool:
        return bool(payload and payload.super_user)

    def _status_dict(self) -> Dict[str, Any]:
        core = self._core
        self._prepare_identity()
        connected = bool(core and core.connected)
        return {
            "enabled": self._enabled,
            "gateway_url": self._gateway_url,
            "site_id": self._identity.get("site_id"),
            "share_code": fingerprint_of(self._identity.get("pub", "")),
            "site_name": self._identity.get("name"),
            "connected": connected,
            "devices": len(self._devices),
            "last_error": (core.last_error if core else ""),
        }

    def api_relay_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        return {"success": True, "data": self._status_dict()}

    def api_relay_pair_qr(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        if not (self._enabled and self._gateway_url):
            return {"success": False, "message": "插件未启用或未配置 Gateway 地址"}
        if not str(self._site_name or "").strip():
            return {"success": False, "message": "站点名称不能为空，请在插件配置中填写站点显示名称"}
        if not self._devices and self._core is not None and not self._core.connected:
            # 首次配对需要 Connector 在线注册站点
            return {"success": False, "message": "连接器尚未连上 Gateway，请稍后重试"}
        try:
            data = self._create_pair_qr()
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"生成绑定二维码失败：{error}"}
        data["share_code"] = fingerprint_of(self._identity.get("pub", ""))
        # 本次绑定二维码专属的随机安全码（每次生成都不同，120 秒过期）
        data["confirm_code"] = data.get("confirm_code") or ""
        data["site_id"] = self._identity.get("site_id")
        data["connected"] = bool(self._core and self._core.connected)
        return {"success": True, "data": data}

    def api_relay_unpair(self, device_id: str = "", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        device_id = str(device_id or "").strip()
        if not device_id or device_id not in self._devices:
            return {"success": False, "message": "设备不存在"}
        devs = dict(self._devices)
        devs.pop(device_id, None)
        self._save_devices(devs)
        if self._core is not None:
            self._core.devices = dict(devs)
        return {"success": True, "message": "已解绑设备"}

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/relay/status",
                "endpoint": self.api_relay_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "中转连接状态（仅管理员）",
            },
            {
                "path": "/relay/pair/qr",
                "endpoint": self.api_relay_pair_qr,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "生成微信绑定二维码（仅管理员）",
            },
            {
                "path": "/relay/unpair",
                "endpoint": self.api_relay_unpair,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "解绑设备（仅管理员）",
            },
            {
                "path": "/trusted",
                "endpoint": self.api_trusted,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询授信用户名单",
            },
            {
                "path": "/check",
                "endpoint": self.api_check,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "校验当前登录用户是否可使用智能体",
            },
            {
                "path": "/notifications",
                "endpoint": self.api_notifications,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询当前登录用户的最近通知",
            },
            {
                "path": "/wx/bind",
                "endpoint": self.api_wx_bind,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "绑定当前用户的微信 openid（wx.login code 换取）",
            },
            {
                "path": "/wx/quota",
                "endpoint": self.api_wx_quota,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "上报微信订阅消息授权次数",
            },
            {
                "path": "/wx/status",
                "endpoint": self.api_wx_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询微信绑定与剩余推送次数",
            },
            {
                "path": "/site/status",
                "endpoint": self.api_site_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "站点状态与用户数据（仅管理员）",
            },
            {
                "path": "/site/signin/start",
                "endpoint": self.api_site_signin_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始站点签到（仅管理员）",
            },
            {
                "path": "/site/signin/result",
                "endpoint": self.api_site_signin_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询站点签到结果（仅管理员）",
            },
            {
                "path": "/site/refresh/start",
                "endpoint": self.api_site_refresh_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始站点刷新（连接测试 + 用户数据，仅管理员）",
            },
            {
                "path": "/site/refresh/result",
                "endpoint": self.api_site_refresh_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询站点刷新结果（仅管理员）",
            },
            {
                "path": "/site/keep/start",
                "endpoint": self.api_site_keep_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始保号现场查询：刷新站点用户数据并计算缺口（仅管理员）",
            },
            {
                "path": "/site/keep/result",
                "endpoint": self.api_site_keep_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询保号现场查询结果（仅管理员）",
            },
            {
                "path": "/admin/plugins",
                "endpoint": self.api_admin_plugins,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "已安装插件列表（仅管理员）",
            },
            {
                "path": "/admin/plugin/toggle",
                "endpoint": self.api_admin_plugin_toggle,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "启用/停用插件（仅管理员）",
            },
            {
                "path": "/admin/plugin/reload",
                "endpoint": self.api_admin_plugin_reload,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重载插件（仅管理员）",
            },
            {
                "path": "/admin/system",
                "endpoint": self.api_admin_system,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "系统状态摘要（仅管理员）",
            },
            {
                "path": "/net/check",
                "endpoint": self.api_net_check,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "网络状态检测：GitHub 等（仅管理员）",
            },
            {
                "path": "/api/relay/{rest:path}",
                "endpoint": self.api_gateway_proxy,
                "methods": ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
                "auth": "apikey",
                "allow_anonymous": True,
                "summary": "全能版内嵌 Relay Gateway 接口",
            },
            {
                "path": "/api/admin/{rest:path}",
                "endpoint": self.api_gateway_proxy,
                "methods": ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
                "auth": "apikey",
                "allow_anonymous": True,
                "summary": "全能版内嵌 Gateway 管理接口",
            },
        ]

    # ------------------------------------------------------------------ UI
    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回全能版插件配置表单。"""
        def field(model, label, placeholder="", field_type="text", hint=None):
            props = {"model": model, "label": label, "placeholder": placeholder, "type": field_type}
            if hint:
                props["hint"] = hint
                props["persistent-hint"] = True
            return {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{"component": "VTextField", "props": props}]}

        form = [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                            "hint": "启用后自动启动内嵌 Gateway 与连接器",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            field("site_name", "站点显示名称", "我家的 NAS"),
                            field("aliyun_access_key_id", "阿里云 AccessKey ID", "LTAI..."),
                            field("aliyun_access_key_secret", "阿里云 AccessKey Secret", "填写后自动配置 ESA/DDNS", "password"),
                            field("ddns_domain", "DDNS 域名", "nas.example.com"),
                            field("origin_domain", "回源/小程序访问域名", "mp.example.com"),
                            field("origin_port", "回源端口", "3000", hint="MoviePilot 对外端口，默认 3000"),
                            field("ipv6_file", "宿主 IPv6 文件", "/config/relay-allinone-host-ipv6.txt"),
                            field("wx_appid", "小程序 AppID", "默认小程序 AppID"),
                            field("wx_appsecret", "小程序 AppSecret", "默认小程序 AppSecret", "password"),
                            field("wx_template_id", "订阅消息模板 ID", "订阅消息模板 ID"),
                            field("public_base_url", "小程序访问基础地址", "https://mp.example.com/api/v1/plugin/AgentTrustRelay"),
                            field("auto_signin_date", "自动签到日期（留空=每天）", "", "date", "留空表示每天执行；选择日期后仅在当天执行一次"),
                            field("auto_signin_time", "自动签到时间", "08:00", "time", "保存后自动转换为 cron 表达式执行"),
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "auto_signin_enabled",
                                        "label": "定时自动站点签到",
                                        "hint": "开启后按上面日期时间自动执行站点签到",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "hub_enabled",
                                        "label": "启用中心服务 Hub（多网关共享小程序）",
                                        "hint": "开启后登录与订阅消息经 Hub；AppSecret 只保存在 Hub",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            field("hub_url", "Hub 地址", "https://relay.example.com/hub", "text", "中心服务 API 地址（不是网关公开地址）"),
                            field("hub_gateway_id", "Gateway ID", "在 Hub 管理页创建网关后获得"),
                            field("hub_gateway_secret", "Gateway Secret", "创建网关时只显示一次的密钥", "password"),
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "hub_legacy_openid",
                                        "label": "迁移网关旧 openid 数据",
                                        "hint": "仅切换 Hub 时迁移旧绑定使用，完成后关闭",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    }
                ],
            }
        ] + self.get_trust_form_fields()
        defaults = {
            "enabled": False,
            "site_name": "我家的 NAS",
            "aliyun_access_key_id": "",
            "aliyun_access_key_secret": "",
            "ddns_domain": "",
            "origin_domain": "",
            "origin_port": 3000,
            "ipv6_file": "/config/relay-allinone-host-ipv6.txt",
            "wx_appid": "",
            "wx_appsecret": "",
            "wx_template_id": "",
            "public_base_url": "",
            "auto_signin_enabled": False,
            "auto_signin_date": "",
            "auto_signin_time": "08:00",
            "hub_enabled": False,
            "hub_url": "https://relay.example.com/hub",
            "hub_gateway_id": "",
            "hub_gateway_secret": "",
            "hub_legacy_openid": False,
            "trusted_users": [],
        }
        return form, defaults

    def get_page(self) -> Optional[List[dict]]:
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": "插件未启用。"},
                }
            ]
        status = self._status_dict()
        comps: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "success" if status["connected"] else "warning",
                    "variant": "tonal",
                    "text": f"Gateway 连接：{'已连接' if status['connected'] else '未连接'} · 站点 {status['site_id']} · 已绑定设备 {status['devices']} 台",
                },
            }
        ]
        if not status["connected"]:
            comps.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "正在连接 Gateway（检查 Gateway 地址与网络）。连接成功后刷新本页即可生成绑定二维码。",
                    },
                }
            )
            return comps
        try:
            data = self._create_pair_qr()
            comps.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": f"请用微信打开「MoviePilot 助手」小程序，点「绑定 NAS」扫描下方二维码。站点指纹：{data.get('share_code') or '-'}；本次安全码：{data.get('confirm_code') or '-'}（每次刷新随机生成，有效期 {data.get('expires_in', 120)} 秒），请与小程序里显示的站点指纹和本次安全码核对一致后确认绑定。",
                    },
                }
            )
            comps.append(
                {
                    "component": "VImg",
                    "props": {
                        "src": data.get("qr_data_uri") or "",
                        "width": 240,
                        "height": 240,
                        "alt": "微信绑定二维码",
                    },
                }
            )
        except Exception as error:  # noqa: BLE001
            comps.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "text": f"生成绑定二维码失败：{error}",
                    },
                }
            )
        if self._auto_signin_enabled and self._auto_signin_cron:
            date_text = self._auto_signin_date or "每天"
            schedule_text = f"定时自动签到：{date_text} {self._auto_signin_time} 执行（cron: {self._auto_signin_cron}）"
            last = self.get_data("auto_signin_result")
            if isinstance(last, dict) and last.get("time"):
                schedule_text += f"；最近触发：{last.get('time')}（{last.get('message')}）"
        elif self._auto_signin_enabled:
            schedule_text = "定时自动签到配置无效：请检查执行日期与时间格式。"
        else:
            schedule_text = "定时自动签到：未开启"
        comps.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": schedule_text}})
        try:
            members_resp = self._gateway_request("/api/relay/site/members", timeout=5)
            mdata = members_resp.get("data") or {}
            members = mdata.get("members") or []
            comps.append({
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": f"站点已绑定用户：{len(members)} / 上限 {mdata.get('max_openids', 1)} 人",
                },
            })
            if members:
                rows = []
                for member in members:
                    rows.append({
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(member.get("openid") or "")},
                            {"component": "td", "text": "管理员" if member.get("role") == "owner" else "普通用户"},
                            {"component": "td", "text": str(member.get("auth_status") or "inherit")},
                            {"component": "td", "text": str(member.get("devices") or 0)},
                        ],
                    })
                comps.append({
                    "component": "VTable",
                    "props": {"hover": True},
                    "content": [
                        {"component": "thead", "content": [{"component": "tr", "content": [
                            {"component": "th", "text": "已绑定用户标识"},
                            {"component": "th", "text": "角色"},
                            {"component": "th", "text": "用户授权"},
                            {"component": "th", "text": "设备数"},
                        ]}]},
                        {"component": "tbody", "content": rows},
                    ],
                })
        except Exception as error:  # noqa: BLE001
            comps.append({
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal", "text": f"读取已绑定用户列表失败：{error}"},
            })
        comps.extend(self.get_trust_page_components())
        return comps
