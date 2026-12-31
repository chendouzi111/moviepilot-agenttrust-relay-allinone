"""AgentTrustRelay：把本机 MoviePilot 通过出站 WSS 长连接接到 Relay Gateway。

- NAS 不需要公网 IP
- 端到端加密：Gateway 只转发 {site_id, device_id, 密文}；解密只在本插件与小程序之间
- 配对：插件生成一次性二维码（微信扫码），绑定 openid ↔ 站点设备
"""
import base64
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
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

try:
    from .gateway_detect import detect_gateway_settings
except Exception:  # pragma: no cover
    from gateway_detect import detect_gateway_settings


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

    plugin_name = "微信互联网关版"
    plugin_desc = "网关版：插件内置 Relay Gateway（无需公网服务器）、自动配置阿里云 ESA/DDNS 回源并监测 IPv6 变化，同时内置授信/通知/微信推送/站点签到保号等 MP小程序公共版能力。"
    plugin_icon = "agenttrustrelay.png"
    plugin_version = "2.14.4"
    plugin_label = "工具,微信,中转"
    plugin_author = "chendouzi"
    author_url = "https://github.com/chendouzi111"
    plugin_config_prefix = "agenttrustrelay_"
    plugin_order = 101
    auth_level = 1

    _enabled = False
    _gateway_enabled = True
    _gateway_input = ""
    _gateway_url = ""
    _gateway_api_base = ""
    _gateway_ws_url = ""
    _gateway_mode = ""
    _gateway_detected = False
    _esa_enabled = False
    _site_name = ""
    _core: Optional[RelayConnectorCore] = None
    _identity: Dict[str, str] = {}
    _devices: Dict[str, str] = {}
    _lock = threading.RLock()
    _auto_signin_enabled = False
    _auto_signin_date = ""
    _auto_signin_time = "08:00"
    _auto_signin_cron = ""
    _gw_proc: Optional[subprocess.Popen] = None
    _gw_port = 18778
    _aliyun_ak = ""
    _aliyun_sk = ""
    _ddns_domain = ""
    _origin_domain = ""
    _origin_port = 3000
    _ipv6_file = "/config/relay-allinone-host-ipv6.txt"
    _ssl_auto_enabled = True
    _ssl_renew_days = 30
    _cert_dir = "/config/relay-allinone/certs"
    _cert_lock = threading.RLock()
    _page_nonce = ""
    _public_base_url = ""
    _plugin_dir = _PKG_DIR

    def init_plugin(self, config: Optional[dict] = None):
        self.stop_service()
        self._enabled = False
        self._gateway_enabled = True
        self._gateway_input = ""
        self._gateway_url = ""
        self._gateway_api_base = ""
        self._gateway_ws_url = ""
        self._gateway_mode = ""
        self._gateway_detected = False
        self._esa_enabled = False
        self._site_name = ""
        self._auto_signin_enabled = False
        self._auto_signin_date = ""
        self._auto_signin_time = "08:00"
        self._auto_signin_cron = ""
        self._ssl_auto_enabled = True
        self._ssl_renew_days = 30
        self._cert_dir = "/config/relay-allinone/certs"
        self._page_nonce = ""
        if not config:
            self.init_trust_config({})
            return
        legacy_wx_keys = [
            key for key in (
                "wechat_appid", "wechat_appsecret", "wechat_template_id", "wechat_state", "hub_legacy_openid",
                "wx_appid", "wx_appsecret", "wx_template_id", "hub_enabled",
                "hub_url", "hub_gateway_id", "hub_gateway_secret",
            )
            if key in config
        ]
        if legacy_wx_keys:
            clean_config = {key: value for key, value in config.items() if key not in legacy_wx_keys}
            try:
                self.update_config(clean_config)
                logger.info(f"微信互联网关版：已从插件配置移除旧版小程序配置项 {legacy_wx_keys}（AppID/密钥/模板统一在 Hub）")
            except Exception as error:  # noqa: BLE001
                logger.warning(f"微信互联网关版：清理旧版微信配置失败：{error}")
            config = clean_config
        enabled = bool(config.get("enabled"))
        gateway_enabled = config.get("gateway_enabled", True)
        if isinstance(gateway_enabled, str):
            gateway_enabled = gateway_enabled.strip().lower() not in ("0", "false", "off", "no", "")
        self._gateway_enabled = bool(gateway_enabled)
        esa_enabled = config.get("esa_enabled", False)
        if isinstance(esa_enabled, str):
            esa_enabled = esa_enabled.strip().lower() not in ("0", "false", "off", "no", "")
        self._esa_enabled = bool(esa_enabled)
        self._gateway_input = str(config.get("gateway_url") or "").strip()
        self._site_name = str(config.get("site_name") or "").strip()[:64]
        self._auto_signin_enabled = bool(config.get("auto_signin_enabled"))
        self._auto_signin_date = str(config.get("auto_signin_date") or "").strip()
        self._auto_signin_time = str(config.get("auto_signin_time") or "08:00").strip() or "08:00"
        self._auto_signin_cron = ""
        if self._auto_signin_enabled:
            cron, err = cron_from_schedule(self._auto_signin_date, self._auto_signin_time)
            if err:
                logger.warning(f"微信互联网关版：自动签到时间配置无效：{err}")
            else:
                self._auto_signin_cron = cron
        self._aliyun_ak = str(config.get("aliyun_access_key_id") or "").strip()
        self._aliyun_sk = str(config.get("aliyun_access_key_secret") or "").strip()
        # 表单只填一个「网关访问域名」；实际 AAAA 回源子域名自动派生，不再让用户填两个域名
        gateway_domain = str(config.get("gateway_domain") or config.get("origin_domain") or config.get("ddns_domain") or "").strip().lower().strip(".")
        self._origin_domain = gateway_domain
        self._ddns_domain = self._derive_ddns_domain(gateway_domain)
        try:
            self._origin_port = int(config.get("origin_port") or 3000)
        except (TypeError, ValueError):
            self._origin_port = 3000
        self._ipv6_file = str(config.get("ipv6_file") or "/config/relay-allinone-host-ipv6.txt").strip()
        ssl_auto = config.get("ssl_auto_enabled", True)
        if isinstance(ssl_auto, str):
            ssl_auto = ssl_auto.strip().lower() not in ("0", "false", "off", "no", "")
        self._ssl_auto_enabled = bool(ssl_auto)
        try:
            self._ssl_renew_days = max(1, min(90, int(config.get("ssl_renew_days") or 30)))
        except (TypeError, ValueError):
            self._ssl_renew_days = 30
        self._cert_dir = str(config.get("cert_dir") or "/config/relay-allinone/certs").strip() or "/config/relay-allinone/certs"
        self._public_base_url = (
            f"https://{gateway_domain}/api/v1/plugin/{self.__class__.__name__}"
            if gateway_domain
            else str(config.get("public_base_url") or "").strip().rstrip("/")
        )
        self.init_trust_config(config)
        self._prepare_identity()
        # 内嵌网关开启时自动使用本插件服务地址；关闭时与标准版一致，自由填写并自动识别网关
        if self._gateway_enabled:
            builtin_ws = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
            if str(config.get("gateway_url") or "") != builtin_ws or "gateway_enabled" not in config:
                normalized = dict(config)
                normalized["gateway_enabled"] = True
                normalized["gateway_url"] = builtin_ws
                try:
                    self.update_config(normalized)
                except Exception as error:  # noqa: BLE001
                    logger.warning(f"微信互联网关版：回写内嵌网关服务地址失败：{error}")
            self._gateway_url = builtin_ws
            self._gateway_api_base = ""
            self._gateway_ws_url = self._gateway_url
            self._gateway_mode = "embedded"
            self._gateway_detected = True
        else:
            self._gateway_url = self._gateway_input
            self._resolve_gateway()
        self._enabled = enabled
        if self._enabled:
            if self._gateway_enabled:
                self._start_embedded_gateway()
            if self._gateway_ready():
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
                logger.error(f"微信互联网关版：保存站点身份失败：{error}")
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
            logger.error(f"微信互联网关版：保存设备列表失败：{error}")

    def _resolve_gateway(self) -> None:
        """网关服务关闭时：与标准版一致，支持只填域名并自动识别独立网关或插件版网关。"""
        self._gateway_api_base = ""
        self._gateway_ws_url = ""
        self._gateway_mode = ""
        self._gateway_detected = False
        if not self._gateway_url:
            return
        try:
            info = detect_gateway_settings(self._gateway_url)
            self._gateway_mode = str(info.get("mode") or "standalone")
            self._gateway_detected = bool(info.get("detected"))
            self._gateway_api_base = str(info.get("api_base") or "")
            self._gateway_ws_url = str(info.get("ws_url") or "")
            if self._gateway_detected:
                logger.info(f"微信互联网关版：已识别网关类型 {self._gateway_mode}，接口 {self._gateway_api_base}")
            else:
                logger.warning(f"微信互联网关版：自动识别网关类型失败（{self._gateway_url}），暂按独立网关连接")
        except Exception as error:  # noqa: BLE001
            logger.warning(f"微信互联网关版：网关地址解析失败：{error}")

    def _effective_ws_url(self) -> str:
        """返回连接器实际使用的 WebSocket 地址。"""
        if self._gateway_enabled:
            return f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
        return self._gateway_ws_url or ""

    def _gateway_ready(self) -> bool:
        """当前是否具备可用网关服务（内嵌或外部）。"""
        return bool(self._gateway_enabled or self._effective_ws_url() or self._gateway_url)

    def _start_core(self) -> None:
        ws_url = self._effective_ws_url()
        if not ws_url:
            if self._gateway_enabled:
                ws_url = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
            else:
                logger.warning("微信互联网关版：网关地址无效，跳过连接器启动")
                return
        if not ws_url.startswith(("ws://", "wss://")):
            logger.warning("微信互联网关版：网关地址无效，跳过连接器启动")
            return
        with self._lock:
            if self._core is not None and self._core.is_alive():
                if getattr(self._core, "gateway_url", "") == ws_url:
                    return
                try:
                    self._core.stop()
                except Exception:
                    pass
            self._core = RelayConnectorCore(
                gateway_url=ws_url,
                identity=self._identity,
                devices=self._devices,
                save_devices=self._save_devices,
                plugin_id=self.__class__.__name__,
            )
            self._core.start()
            logger.info(f"微信互联网关版：连接器已启动 site_id={self._core.site_id} 指纹={self._core.share_code}")

    def _ensure_core(self) -> None:
        if not self._enabled:
            return
        if self._gateway_enabled:
            # 先确保内嵌网关存活，再检查连接器，避免连接器先于网关启动后进入异常重连
            self._start_embedded_gateway()
            ws_url = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
        else:
            if not self._gateway_ws_url:
                self._resolve_gateway()
            elif not self._gateway_detected and not (self._core and self._core.connected):
                old_ws = self._gateway_ws_url
                self._resolve_gateway()
                if self._gateway_ws_url and old_ws and self._gateway_ws_url != old_ws:
                    core = self._core
                    self._core = None
                    if core is not None:
                        try:
                            core.stop()
                        except Exception:
                            pass
            ws_url = self._gateway_ws_url or ""
        if not ws_url:
            return
        core = self._core
        if core is None or not core.is_alive() or getattr(core, "gateway_url", "") != ws_url:
            self._start_core()

    def auto_signin_tick(self) -> None:
        """每分钟检查一次自动签到计划，命中 cron 且当天未执行时触发签到。"""
        if not (self._enabled and self._auto_signin_enabled and self._auto_signin_cron):
            return
        parts = self._auto_signin_cron.split()
        if len(parts) != 5:
            return
        try:
            minute, hour = int(parts[0]), int(parts[1])
        except ValueError:
            return
        dom, month = parts[2], parts[3]
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if self._auto_signin_date and today != self._auto_signin_date:
            return
        if now.minute != minute or now.hour != hour:
            return
        if dom != "*" and dom != str(now.day):
            return
        if month != "*" and month != str(now.month):
            return
        key = today + " " + now.strftime("%H:%M")
        if self.get_data("auto_signin_last") == key:
            return
        try:
            try:
                from . import selfservice as _ss
            except Exception:  # pragma: no cover
                import selfservice as _ss  # type: ignore
            started, message = _ss.signin_start(False, inst=self)
            self.save_data("auto_signin_last", key)
            self.save_data("auto_signin_result", {"time": key, "started": bool(started), "message": str(message)})
            logger.info(f"微信互联网关版：定时自动签到已触发 {key} ({message})")
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联网关版：定时自动签到失败：{error}")

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        services: List[Dict[str, Any]] = []
        try:
            from apscheduler.triggers.interval import IntervalTrigger

            if self._enabled and self._gateway_enabled:
                services.append(
                    {
                        "id": "AgentTrustRelay.GatewayWatchdog",
                        "name": "微信互联网关版 - 内嵌网关守护",
                        "trigger": IntervalTrigger(seconds=15),
                        "func": self._ensure_embedded_gateway,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._auto_signin_enabled and self._auto_signin_cron:
                services.append(
                    {
                        "id": "AgentTrustRelay.AutoSignIn",
                        "name": "微信互联网关版 - 定时自动站点签到",
                        "trigger": IntervalTrigger(seconds=30),
                        "func": self.auto_signin_tick,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._esa_enabled:
                services.append(
                    {
                        "id": "AgentTrustRelay.EsaSync",
                        "name": "微信互联网关版 - ESA/DDNS 自动同步",
                        "trigger": IntervalTrigger(seconds=60),
                        "func": self.esa_sync_tick,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._gateway_ready():
                services.append(
                    {
                        "id": "AgentTrustRelay.Watchdog",
                        "name": "微信互联网关版 - 连接守护",
                        "trigger": IntervalTrigger(seconds=30),
                        "func": self._ensure_core,
                        "kwargs": {},
                    }
                )
            if self._enabled and self._gateway_ready():
                services.append(
                    {
                        "id": "AgentTrustRelay.WxSubscribePush",
                        "name": "微信互联网关版 - 微信订阅消息推送",
                        "trigger": IntervalTrigger(seconds=15),
                        "func": self.wx_push_pending,
                        "kwargs": {},
                    }
                )
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联网关版：注册后台服务失败：{error}")
        return services

    # ------------------------------------------------------------------ all-in-one embedded gateway
    @staticmethod
    def _derive_ddns_domain(domain: str) -> str:
        """由「网关访问域名」自动派生 ESA 回源用的隐藏子域名（如 gw.example.com -> gw-origin.example.com）。"""
        value = str(domain or "").strip().lower().strip(".")
        if not value:
            return ""
        labels = value.split(".")
        if len(labels) >= 3:
            first = f"{labels[0][:55]}-origin"
            return first + "." + ".".join(labels[1:])
        return "origin." + value

    def _gateway_hub_ready(self) -> bool:
        """查询网关：Hub 是否已配置且 Hub 侧小程序信息就绪（网关管理页配置 Hub，Hub 管理页配置小程序）。"""
        try:
            self._prepare_identity()
            url = self._http_base() + "/api/relay/wx/config"
            req = urllib.request.Request(
                url,
                headers={
                    "X-Site-Id": self._identity["site_id"],
                    "X-Site-Secret": self._identity["secret"],
                },
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as resp:
                data = (json.loads(resp.read().decode("utf-8", errors="replace")) or {}).get("data") or {}
            return bool(data.get("hub") and data.get("ready"))
        except Exception:
            return False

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
                "RELAY_EMBEDDED_HOST": "127.0.0.1",
                "RELAY_EMBEDDED_PORT": str(self._gw_port),
            }
        )
        return env

    def _embedded_gateway_healthy(self) -> bool:
        """检查 127.0.0.1 上是否已有健康的内嵌网关（兼容插件重载后旧进程仍占用端口）。"""
        try:
            url = f"http://127.0.0.1:{self._gw_port}/api/relay/healthz"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _start_embedded_gateway(self) -> None:
        if not self._gateway_enabled:
            return
        with self._lock:
            proc = self._gw_proc
            if proc is not None and proc.poll() is None:
                return
            if self._embedded_gateway_healthy():
                # 端口上已有从上一轮插件进程遗留的健康网关，直接复用，避免反复 spawn 失败刷日志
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
                logger.info(f"微信互联网关版：内嵌 Gateway 已启动 pid={self._gw_proc.pid} port={self._gw_port}")
            except Exception as error:  # noqa: BLE001
                self._gw_proc = None
                logger.error(f"微信互联网关版：启动内嵌 Gateway 失败：{error}")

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
        if not (self._enabled and self._gateway_enabled):
            return
        with self._lock:
            proc = self._gw_proc
            if proc is not None and proc.poll() is None:
                return
        self._start_embedded_gateway()
        self._ensure_core()

    _IPV6_PROBE_URL = "http://test6.ustc.edu.cn/results/result.php"
    _IPV6_PROBE_INTERVAL = 600
    _IPV6_STABLE_SECONDS = 180

    @staticmethod
    def _valid_global_ipv6(value: str) -> str:
        """只接受公网可路由的单播 IPv6，拒绝 ULA/link-local/loopback 等地址。"""
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            addr = ipaddress.IPv6Address(text)
        except Exception:
            return ""
        if not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast:
            return ""
        return str(addr)

    def _read_ipv6(self) -> str:
        try:
            with open(self._ipv6_file, "r") as f:
                value = f.read().strip().splitlines()[0].strip()
        except Exception:
            return ""
        return self._valid_global_ipv6(value)

    def _probe_public_ipv6(self) -> Tuple[str, str]:
        """从测速站获取当前出口 IPv6（容器经 Docker IPv6 NAT 看到的宿主 IPv6）。"""
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(probe, dict):
            probe = {}
        now = time.time()
        last = float(probe.get("last_probe") or 0)
        if last and now - last < self._IPV6_PROBE_INTERVAL:
            return self._valid_global_ipv6(probe.get("last_ip") or ""), str(probe.get("last_error") or "")
        probe["last_probe"] = now
        try:
            request = urllib.request.Request(
                self._IPV6_PROBE_URL,
                headers={"User-Agent": "Mozilla/5.0 (compatible; MoviePilot-AgentTrust/1.0)"},
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=10) as response:  # noqa: S310
                body = response.read(65536).decode("utf-8", "replace")
            match = re.search(r"您的IP地址是\s*[:：]\s*([0-9a-fA-F:.]+)", body)
            ipv6 = self._valid_global_ipv6(match.group(1).strip(".") if match else "")
            if not ipv6:
                raise RuntimeError("测速站未返回有效 IPv6")
            probe["last_ip"] = ipv6
            probe["last_error"] = ""
            self.save_data("ipv6_probe_state", probe)
            return ipv6, ""
        except Exception as error:  # noqa: BLE001
            probe["last_ip"] = ""
            probe["last_error"] = str(error)[:200]
            self.save_data("ipv6_probe_state", probe)
            return "", str(error)

    def _detect_ipv6(self, state: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> Tuple[str, str, str]:
        """双通道获取 IPv6（测速站优先、宿主机文件回退），并做稳定性确认。"""
        now = float(now or time.time())
        state = state if isinstance(state, dict) else (self.get_data("esa_state") or {})
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(probe, dict):
            probe = {}
        confirmed = self._valid_global_ipv6(probe.get("confirmed") or state.get("ipv6") or "")
        # 宿主看门狗按当前 RA 前缀/路由源地址维护的本地 IPv6 文件优先；
        # 它直接来自本机网络栈，不依赖外部测速站，旧前缀地址未到期也能拿到新地址。
        candidate, source, note, err = "", "", "", ""
        file_ip = self._read_ipv6()
        if file_ip:
            candidate, source = file_ip, "file"
        else:
            ip, err = self._probe_public_ipv6()
            # _probe_public_ipv6 会单独保存 last_ip/last_error；重新读取避免旧字典覆盖探测结果
            probe = self.get_data("ipv6_probe_state") or {}
            if not isinstance(probe, dict):
                probe = {}
            if ip:
                candidate, source = ip, "speedtest"
            else:
                note = ("测速站失败且宿主 IPv6 文件不可用：" + err) if err else "未获取到 IPv6"
        if not candidate:
            probe.update({"confirmed": confirmed, "last_source": "none"})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, "none", note
        if not confirmed:
            probe.update({"confirmed": candidate, "pending_ipv6": "", "pending_since": 0, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return candidate, source, note
        if candidate == confirmed:
            probe.update({"confirmed": confirmed, "pending_ipv6": "", "pending_since": 0, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, source, note
        pending = self._valid_global_ipv6(probe.get("pending_ipv6") or "")
        since = float(probe.get("pending_since") or 0)
        if pending == candidate and since > 0:
            if now - since >= self._IPV6_STABLE_SECONDS:
                probe.update({"confirmed": candidate, "pending_ipv6": "", "pending_since": 0, "last_source": source})
                self.save_data("ipv6_probe_state", probe)
                return candidate, source, ((note + "；") if note else "") + "新 IPv6 已稳定确认"
            probe.update({"confirmed": confirmed, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, source, ((note + "；") if note else "") + f"新 IPv6 {candidate} 待稳定确认（已观察 {int(now - since)} 秒）"
        probe.update({"confirmed": confirmed, "pending_ipv6": candidate, "pending_since": now, "last_source": source})
        self.save_data("ipv6_probe_state", probe)
        return confirmed, source, ((note + "；") if note else "") + f"发现新 IPv6 {candidate}，等待下一次低频确认"

    def _cert_domains(self) -> List[str]:
        """返回需要申请免费证书的域名：只申请对外访问的网关访问域名；隐藏回源子域名仅 ESA 边缘 HTTP 回源，不对外提供 HTTPS。"""
        domain = str(self._origin_domain or self._ddns_domain or "").strip().lower().rstrip(".")
        return [domain] if domain else []

    def _save_certificate(self, result: Dict[str, Any], domains: List[str]) -> Dict[str, Any]:
        """把证书 PEM 和元数据保存到本地磁盘与插件数据中；不保存私钥（ESA 不导出）。"""
        pem = str(result.get("pem") or "").strip()
        info = result.get("certificate") if isinstance(result.get("certificate"), dict) else {}
        if not pem:
            raise RuntimeError("阿里云 ESA 未返回证书内容")
        cert_dir = str(self._cert_dir or "/config/relay-allinone/certs")
        os.makedirs(cert_dir, mode=0o700, exist_ok=True)
        cert_path = os.path.join(cert_dir, "cert.pem")
        meta_path = os.path.join(cert_dir, "meta.json")
        tmp_path = cert_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(pem)
            if not pem.endswith("\n"):
                f.write("\n")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, cert_path)
        now = time.time()
        record = {
            "ok": True,
            "domains": list(domains),
            "cert_id": str(info.get("Id") or ""),
            "name": str(info.get("Name") or ""),
            "status": str(info.get("Status") or "OK"),
            "common_name": str(info.get("CommonName") or ""),
            "san": str(info.get("SAN") or ""),
            "issuer": str(info.get("Issuer") or ""),
            "issuer_cn": str(info.get("IssuerCN") or ""),
            "type": str(info.get("Type") or "free"),
            "not_before": str(info.get("NotBefore") or ""),
            "not_after": str(info.get("NotAfter") or ""),
            "fingerprint": str(info.get("FingerprintSha256") or ""),
            "days_left": result.get("days_left"),
            "renew_days": int(result.get("renew_days") or self._ssl_renew_days or 30),
            "action": str(result.get("action") or ""),
            "saved_path": cert_path,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_check": now,
            "last_error": "",
            "auto_renew": bool(self._ssl_auto_enabled),
            "note": "ESA 免费证书私钥由阿里云托管，接口仅返回证书公钥内容，无法导出私钥",
        }
        if result.get("message"):
            record["message"] = str(result.get("message"))
        try:
            with open(meta_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
            os.chmod(meta_path + ".tmp", 0o600)
            os.replace(meta_path + ".tmp", meta_path)
        except Exception:
            pass
        self.save_data("ssl_cert", record)
        return record

    def _auto_certificate_tick(self, esa, site_id: str, now: float) -> None:
        """自动申请/续签免费 SSL 证书。"""
        if not self._ssl_auto_enabled or not site_id:
            return
        domains = self._cert_domains()
        if not domains:
            return
        with self._cert_lock:
            record = self.get_data("ssl_cert") or {}
            last_check = float(record.get("last_check") or 0)
            days = record.get("days_left")
            try:
                days_num = int(days) if days is not None else None
            except (TypeError, ValueError):
                days_num = None
            saved_path = str(record.get("saved_path") or "")
            missing_file = not saved_path or not os.path.exists(saved_path)
            if record.get("last_error") and now - last_check < 600:
                return
            due = (
                not record.get("cert_id")
                or missing_file
                or days_num is None
                or days_num <= int(self._ssl_renew_days)
                or now - last_check >= 6 * 3600
            )
            if not due:
                return
            try:
                result = esa.ensure_certificate(
                    site_id,
                    domains,
                    renew_days=self._ssl_renew_days,
                    force=False,
                    auto_renew=True,
                )
                saved = self._save_certificate(result, domains)
                logger.info(
                    "微信互联网关版：免费 SSL 证书同步完成 action=%s days_left=%s not_after=%s domains=%s"
                    % (saved.get("action"), saved.get("days_left"), saved.get("not_after"), ",".join(domains))
                )
            except Exception as error:  # noqa: BLE001
                failed = dict(record)
                failed.update({
                    "last_check": now,
                    "last_error": str(error)[:300],
                    "auto_renew": True,
                })
                try:
                    self.save_data("ssl_cert", failed)
                except Exception:
                    pass
                logger.warning(f"微信互联网关版：免费 SSL 证书自动申请/续签失败：{error}")

    def renew_certificate(self, force: bool = False) -> Dict[str, Any]:
        """手动续签证书；返回统一结果字典。"""
        if not self._esa_enabled:
            return {"success": False, "message": "ESA 自动配置未开启"}
        if not (self._aliyun_ak and self._aliyun_sk):
            return {"success": False, "message": "未配置阿里云 AccessKey ID / Secret"}
        domains = self._cert_domains()
        if not domains:
            return {"success": False, "message": "请先填写 DDNS 域名或回源域名"}
        try:
            from .esa_sync import AliyunESA

            esa = AliyunESA(self._aliyun_ak, self._aliyun_sk)
            site = esa.find_site(self._ddns_domain or self._origin_domain)
            site_id = str(site.get("SiteId") or "")
            if not site_id:
                raise RuntimeError("未找到对应的阿里云 ESA 站点")
            with self._cert_lock:
                result = esa.ensure_certificate(
                    site_id,
                    domains,
                    renew_days=self._ssl_renew_days,
                    force=force,
                    auto_renew=True,
                )
                record = self._save_certificate(result, domains)
            action = str(result.get("action") or "")
            if action == "renewed":
                message = "证书已续签并保存到本地"
            elif action == "applied":
                message = "免费证书申请成功并保存到本地"
            elif action == "existing":
                message = result.get("message") or "当前证书仍有效，已同步到本地"
            elif action == "unchanged":
                message = "证书仍有效，无需续签"
            else:
                message = "证书状态已刷新"
            return {"success": True, "message": message, "data": record}
        except Exception as error:  # noqa: BLE001
            logger.warning(f"微信互联网关版：手动续签证书失败：{error}")
            old = self.get_data("ssl_cert") or {}
            if isinstance(old, dict):
                old.update({"last_check": time.time(), "last_error": str(error)[:300]})
                try:
                    self.save_data("ssl_cert", old)
                except Exception:
                    pass
            return {"success": False, "message": str(error)}

    def _cleanup_if_uninstalled(self) -> None:
        """MP 卸载普通插件时会保留插件数据；延迟确认已从已安装列表移除后清除证书。"""
        time.sleep(4.0)
        try:
            from app.application.configuration import get_configured_system_config
            from app.schemas.types import SystemConfigKey

            installed = get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
            if self.__class__.__name__ in installed:
                return
            cert_dir = str(self._cert_dir or "/config/relay-allinone/certs")
            if os.path.isdir(cert_dir):
                shutil.rmtree(cert_dir, ignore_errors=True)
            try:
                self.del_data("ssl_cert")
            except Exception:
                try:
                    self.save_data("ssl_cert", {})
                except Exception:
                    pass
            logger.info("微信互联网关版：检测到插件已卸载，已清除本地 SSL 证书与证书数据")
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信互联网关版：卸载清理证书检查失败：{error}")

    def esa_sync_tick(self) -> None:
        """定时双线路获取 IPv6（测速站优先、IPv6 文件回退）；启用 ESA 后即使未填阿里云密钥也先自动检测并展示地址，配置完整后再同步 ESA。"""
        if not (self._enabled and self._esa_enabled):
            return
        state = self.get_data("esa_state") or {}
        if not isinstance(state, dict):
            state = {}
        now = time.time()
        if now - float(state.get("last_attempt") or 0) < 20:
            return
        ipv6, source, note = self._detect_ipv6(state, now)
        if not ipv6:
            error_text = note or "未获取到 IPv6"
            if state.get("error") != error_text or state.get("ipv6_source") != source:
                new_state = dict(state)
                new_state.update({"error": error_text, "last_attempt": now, "ipv6_source": source})
                self.save_data("esa_state", new_state)
            return
        if not (self._aliyun_ak and self._aliyun_sk and (self._ddns_domain or self._origin_domain)):
            # 未填阿里云密钥/网关访问域名时只更新 IPv6 检测结果，供插件页 IPv6 卡片显示
            new_state = dict(state)
            new_state.update({
                "ipv6": ipv6,
                "ipv6_source": source,
                "detect_note": note,
                "last_attempt": now,
                "error": "",
            })
            if state.get("ipv6") != ipv6 or state.get("ipv6_source") != source or state.get("last_attempt") != now:
                self.save_data("esa_state", new_state)
            return
        try:
            from .esa_sync import AliyunESA

            esa = AliyunESA(self._aliyun_ak, self._aliyun_sk)
            site_id = str(state.get("site_id") or "")
            need_sync = not (
                state.get("ipv6") == ipv6
                and state.get("ok")
                and now - float(state.get("last_ok") or 0) < 3600
            )
            if need_sync:
                result = esa.sync(ipv6, self._ddns_domain, self._origin_domain or self._ddns_domain, self._origin_port)
                result.update({"ok": True, "last_ok": now, "last_attempt": now, "error": "", "ipv6_source": source, "detect_note": note})
                self.save_data("esa_state", result)
                site_id = str(result.get("site_id") or site_id)
                logger.info(f"微信互联网关版：ESA 同步完成（来源 {source}）{result}")
            if self._ssl_auto_enabled and site_id:
                self._auto_certificate_tick(esa, site_id, now)
        except Exception as error:  # noqa: BLE001
            err_state = dict(state)
            err_state.update({"ok": False, "ipv6": ipv6, "last_attempt": now, "error": str(error), "ipv6_source": source})
            self.save_data("esa_state", err_state)
            logger.warning(f"微信互联网关版：ESA 同步失败：{error}")

    async def api_gateway_admin_page(self, request: Request) -> Response:
        """代理内嵌 Gateway 的 /admin HTML 页，并把管理 API 路径改到插件代理前缀。"""
        if not self._gateway_enabled:
            return Response(content="内嵌网关服务未开启", status_code=404, media_type="text/plain")
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{self._gw_port}/admin")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=8) as resp:
                html_text = resp.read().decode("utf-8", errors="replace")
            html_text = html_text.replace("'/api/admin/", "'/api/v1/plugin/AgentTrustRelay/api/admin/")
            html_text = html_text.replace('"/api/admin/', '"/api/v1/plugin/AgentTrustRelay/api/admin/')
            return Response(content=html_text, media_type="text/html; charset=utf-8")
        except Exception as error:  # noqa: BLE001
            return Response(content=f"内嵌网关管理页打开失败：{error}", status_code=502, media_type="text/plain")

    async def api_gateway_proxy(self, request: Request, rest: str = "") -> Response:
        """匿名代理到内嵌 Gateway（/api/relay/* 与 /api/admin/*，支持流式响应）。"""
        if not self._gateway_enabled:
            return JSONResponse(status_code=404, content={"success": False, "detail": "内嵌网关服务未开启"})
        full = request.url.path or ""
        prefix = "/api/admin/" if "/api/admin/" in full else "/api/relay/"
        target = f"http://127.0.0.1:{self._gw_port}{prefix}{rest}"
        query = request.url.query
        if query:
            target += "?" + query
        body = await request.body()
        headers = {}
        for key in ("authorization", "content-type", "x-site-id", "x-site-secret", "x-csrf-token", "accept", "cookie"):
            value = request.headers.get(key)
            if value:
                headers[key] = value
        client_ip = (request.headers.get("x-real-ip") or "").strip()
        if not client_ip:
            forwarded = (request.headers.get("x-forwarded-for") or "").strip()
            client_ip = forwarded.split(",")[-1].strip() if forwarded else ""
        if not client_ip and request.client:
            client_ip = request.client.host
        if client_ip:
            headers["x-real-ip"] = client_ip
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
        try:
            threading.Thread(target=self._cleanup_if_uninstalled, daemon=True).start()
        except Exception:
            pass

    # ------------------------------------------------------------------ gateway HTTP helpers
    def _http_base(self) -> str:
        if not self._gateway_enabled:
            if self._gateway_api_base:
                return self._gateway_api_base
            url = self._gateway_url
            if not url:
                return ""
            if "://" not in url:
                url = "https://" + url
        else:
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

    async def api_cert_renew(self, request: Request) -> Dict[str, Any]:
        """手动续签免费 SSL 证书（插件页按钮携带页面 nonce 调用）。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        nonce = str((payload or {}).get("nonce") or "")
        if not self._page_nonce or not nonce or not secrets.compare_digest(nonce, self._page_nonce):
            return {"success": False, "message": "页面已刷新或授权已失效，请重新打开插件页后再试"}
        return self.renew_certificate(force=False)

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
                "path": "/cert/renew",
                "endpoint": self.api_cert_renew,
                "methods": ["POST"],
                "allow_anonymous": True,
                "summary": "手动续签免费 SSL 证书（插件页按钮）",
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
                "path": "/admin/logs",
                "endpoint": self.api_admin_logs,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取系统日志（仅管理员）",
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
                "path": "/gateway-admin",
                "endpoint": self.api_gateway_admin_page,
                "methods": ["GET"],
                "auth": "apikey",
                "allow_anonymous": True,
                "summary": "全能版内嵌 Gateway 管理页",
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
        """返回全能版插件配置表单：开关切换后即时显示/隐藏对应配置，无需保存后重开。"""
        def field(model, label, placeholder="", field_type="text", hint=None, show=None):
            props = {"model": model, "label": label, "placeholder": placeholder, "type": field_type}
            if hint:
                props["hint"] = hint
                props["persistent-hint"] = True
            if show:
                props["show"] = show
            return {"component": "VCol", "props": {"cols": 12, "md": 6, **({"show": show} if show else {})}, "content": [{"component": "VTextField", "props": props}]}

        def switch(model, label, hint, show=None):
            props = {"model": model, "label": label, "hint": hint, "persistent-hint": True}
            if show:
                props["show"] = show
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": 6, **({"show": show} if show else {})},
                "content": [{
                    "component": "VSwitch",
                    "props": props,
                }],
            }

        builtin_ws = f"ws://127.0.0.1:{self._gw_port}/api/relay/connector/ws"
        main_fields = [
            switch("enabled", "启用插件", "启用后按下方开关运行内嵌网关/外部网关与微信能力"),
            switch("gateway_enabled", "启用内嵌网关服务", "打开后立即显示内置网关与 Hub 配置；关闭后立即显示外部网关地址，无需保存后重开"),
            field("site_name", "站点显示名称", "我家的 NAS"),
        ]
        main_fields.append({
            "component": "VCol",
            "props": {"cols": 12, "md": 6, "show": "gateway_enabled"},
            "content": [{
                "component": "VTextField",
                "props": {
                    "model": "gateway_url",
                    "label": "网关服务地址（自动）",
                    "placeholder": builtin_ws,
                    "disabled": True,
                    "hint": "内嵌网关已开启，自动填写为本插件内置网关服务地址",
                    "persistent-hint": True,
                    "show": "gateway_enabled",
                },
            }],
        })
        main_fields.append(field("gateway_url", "网关域名/地址", "relay.example.com", "text", "只填域名即可，自动识别独立网关或插件版网关（与标准版一致）", show="!gateway_enabled"))
        main_fields.extend([
            switch("auto_signin_enabled", "定时自动站点签到", "开启后按下面日期时间自动执行站点签到"),
            field("auto_signin_date", "自动签到日期（留空=每天）", "", "date", "留空表示每天执行；选择日期后仅在当天执行一次"),
            field("auto_signin_time", "自动签到时间", "08:00", "time", "保存后自动转换为 cron 表达式执行"),
        ])

        content: List[dict] = [{"component": "VRow", "content": main_fields}]

        admin_url = (self._public_base_url + "/gateway-admin") if self._public_base_url else "/api/v1/plugin/AgentTrustRelay/gateway-admin"
        content.append({
            "component": "VAlert",
            "props": {
                "type": "info",
                "variant": "tonal",
                "show": "gateway_enabled",
                "text": f"内嵌网关只负责小程序到 MoviePilot 的加密中转、站点配对与连接器服务；插件不再配置 Hub 或小程序信息。网关管理页：{admin_url}（第一次进入需先设置管理员账号和密码），在网关管理页填写 Hub 地址、Gateway ID、Gateway Secret；小程序 AppID、AppSecret、订阅消息模板 ID 统一在 Hub 管理页配置。",
            },
        })
        content.append({
            "component": "VAlert",
            "props": {
                "type": "info",
                "variant": "tonal",
                "show": "!gateway_enabled",
                "text": "内嵌网关服务已关闭：插件按标准版方式连接外部网关，在上方填写外部网关域名即可；Hub 与 ESA 配置不生效。",
            },
        })

        # ESA 开关紧挨 ESA 配置：打开后立即显示下方全部 ESA 字段，无需保存后重开
        content.append({
            "component": "VRow",
            "content": [
                switch("esa_enabled", "启用 ESA 自动配置（默认关闭）", "打开后立即显示阿里云 AccessKey、网关访问域名、回源端口、自动 SSL 证书等配置；关闭后隐藏且不运行任何 ESA 功能"),
            ],
        })
        content.append({
            "component": "VRow",
            "content": [
                field("gateway_domain", "网关访问域名", "relay.example.com", "text", "ESA 回源/证书与绑定二维码统一使用这个域名（只需填一个）；回源子域名自动派生", show="gateway_enabled || esa_enabled"),
                {"component": "VCol", "props": {"cols": 12, "md": 6, "show": "esa_enabled"}, "content": [{"component": "VTextField", "props": {"model": "aliyun_access_key_id", "label": "阿里云 AccessKey ID", "placeholder": "LTAI...", "type": "text", "show": "esa_enabled"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 6, "show": "esa_enabled"}, "content": [{"component": "VTextField", "props": {"model": "aliyun_access_key_secret", "label": "阿里云 AccessKey Secret", "placeholder": "填写后自动配置 ESA/DDNS", "type": "password", "show": "esa_enabled"}}]},
                field("origin_port", "回源端口", "3000", "text", "MoviePilot 对外端口，默认 3000；访问域名统一使用「网关访问域名」", show="esa_enabled"),
                field("ipv6_file", "线路二 IPv6 文件", "/config/relay-allinone-host-ipv6.txt", "text", "线路一（容器内测速站）失败时才读取此文件作为回退；默认路径一般不用改", show="esa_enabled"),
                field("ssl_renew_days", "证书提前续签天数", "30", "number", "证书到期前多少天自动申请续签（1-90，建议 30）", show="esa_enabled"),
                switch("ssl_auto_enabled", "自动申请 / 自动续签免费 SSL 证书", "使用上方「网关访问域名」自动创建 ESA 解析/回源并申请免费证书", show="esa_enabled"),
            ],
        })
        content.append({
            "component": "VAlert",
            "props": {
                "type": "info",
                "variant": "tonal",
                "show": "esa_enabled",
                "text": "ESA 自动配置：只需填写阿里云 AccessKey ID/Secret 和上方「网关访问域名」。插件会自动派生隐藏回源子域名并维护 AAAA/CNAME 解析、回源规则，同时为该访问域名申请免费 SSL 证书。IPv6 采用双线路：线路一优先容器内每 10 分钟从测速站获取当前出口 IPv6，失败时回退线路二（IPv6 文件）；当前地址与实际使用的线路会显示在插件页 IPv6 卡片中。新地址需连续两次观察一致（≥10 分钟）才切换，过滤临时地址轮换。证书公钥保存到本地 /config/relay-allinone/certs，私钥由阿里云 ESA 托管；插件卸载时会自动删除本地证书。",
            },
        })

        form = [{"component": "VForm", "content": content}] + self.get_trust_form_fields()
        defaults = {
            "enabled": False,
            "gateway_enabled": True,
            "gateway_url": builtin_ws if self._gateway_enabled else (self._gateway_input or self._gateway_url),
            "gateway_domain": self._origin_domain,
            "site_name": "我家的 NAS",
            "esa_enabled": False,
            "aliyun_access_key_id": "",
            "aliyun_access_key_secret": "",
            "origin_port": 3000,
            "ipv6_file": "/config/relay-allinone-host-ipv6.txt",
            "ssl_auto_enabled": True,
            "ssl_renew_days": 30,
            "auto_signin_enabled": False,
            "auto_signin_date": "",
            "auto_signin_time": "08:00",
            "trusted_users": [],
        }
        return form, defaults

    def _cert_page_component(self) -> Dict[str, Any]:
        """生成插件页的免费 SSL 证书状态卡片与手动续签按钮。"""
        record = self.get_data("ssl_cert") or {}
        if not isinstance(record, dict):
            record = {}
        configured = bool(self._aliyun_ak and self._aliyun_sk and (self._origin_domain or self._ddns_domain))
        self._page_nonce = secrets.token_urlsafe(16)
        nonce_json = json.dumps(self._page_nonce)
        days = record.get("days_left")
        try:
            days_num = int(days) if days is not None else None
        except (TypeError, ValueError):
            days_num = None
        last_error = str(record.get("last_error") or "")
        if not configured:
            badge, badge_color = "未配置", "#6b7280"
            summary = "填写阿里云 AccessKey 和网关访问域名后，将自动申请免费 SSL 证书。"
        elif record.get("cert_id"):
            if days_num is not None and days_num <= 0:
                badge, badge_color = "已过期", "#dc2626"
                summary = "证书已过期，请点击右侧按钮手动续签。"
            elif days_num is not None and days_num <= int(self._ssl_renew_days):
                badge, badge_color = "即将到期", "#d97706"
                summary = f"证书将在 {days_num} 天后到期，建议现在续签。"
            else:
                badge, badge_color = "证书有效", "#059669"
                summary = "免费证书已签发并保存到本地，到期前会自动续签。"
        elif last_error:
            badge, badge_color = "申请失败", "#dc2626"
            summary = "自动申请证书失败：" + last_error
        else:
            badge, badge_color = "等待申请", "#d97706"
            summary = "已配置域名，等待后台自动申请免费证书。"
        domains = ", ".join(record.get("domains") or self._cert_domains()) or "-"
        rows = [
            ("证书域名", domains),
            ("有效期至", record.get("not_after") or "-"),
            ("剩余天数", (f"{days_num} 天" if days_num is not None else "-")),
            ("签发机构", record.get("issuer_cn") or record.get("issuer") or "-"),
            ("本地证书", record.get("saved_path") or "尚未保存"),
            ("自动续签", f"开启（提前 {self._ssl_renew_days} 天）" if self._ssl_auto_enabled else "关闭"),
        ]
        rows_html = "".join(
            f'<div style="display:flex;gap:10px;padding:5px 0;border-bottom:1px dashed rgba(120,100,180,.16);font-size:12px;">'
            f'<div style="width:72px;color:#6b7280;flex-shrink:0;">{html.escape(k)}</div>'
            f'<div style="color:#1f2937;word-break:break-all;">{html.escape(str(v))}</div></div>'
            for k, v in rows
        )
        error_html = ""
        if last_error and record.get("cert_id"):
            error_html = f'<div style="margin-top:8px;padding:8px 10px;border-radius:8px;background:#fef2f2;color:#b91c1c;font-size:12px;">最近一次续签/申请错误：{html.escape(last_error)}</div>'
        button_html = ""
        if configured:
            js = (
                "(function(btn){var out=document.getElementById('agenttrust-cert-msg');"
                "if(btn.disabled)return false;btn.disabled=true;var old=btn.innerText;btn.innerText='正在申请/续签，请稍候…';"
                "if(out){out.innerText='正在请求阿里云 ESA，最长可能需要约 1 分钟，请不要关闭页面…';out.style.color='#6b7280';}"
                "fetch('/api/v1/plugin/AgentTrustRelay/cert/renew',{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json'},body:JSON.stringify({nonce:" + nonce_json + "})})"
                ".then(function(r){return r.json();}).then(function(d){"
                "btn.disabled=false;btn.innerText=old;"
                "if(out){out.innerText=(d&&d.success?'✅ ':'❌ ')+((d&&d.message)||'操作完成');out.style.color=(d&&d.success)?'#059669':'#dc2626';}"
                "}).catch(function(e){btn.disabled=false;btn.innerText=old;if(out){out.innerText='请求失败：'+e;out.style.color='#dc2626';}});"
                "return false;})(this)"
            )
            button_html = (
                f'<button type="button" onclick="{html.escape(js, quote=True)}" '
                'style="margin-top:12px;width:100%;padding:10px 14px;border:0;border-radius:10px;background:linear-gradient(135deg,#7c3aed,#4f46e5);color:#fff;font-size:13px;font-weight:700;cursor:pointer;box-shadow:0 4px 12px rgba(79,70,229,.25);">'
                '🔄 立即续签证书</button>'
                '<div id="agenttrust-cert-msg" style="margin-top:8px;font-size:12px;color:#6b7280;min-height:18px;"></div>'
            )
        else:
            button_html = '<div style="margin-top:10px;font-size:12px;color:#6b7280;">配置完成后，此按钮可用于手动续签。</div>'
        note = "说明：ESA 免费证书私钥由阿里云托管，接口只返回证书公钥内容，因此本地保存的是 cert.pem（公钥）和 meta.json，不包含私钥。"
        card = (
            '<div style="margin:10px 0 6px;border:1px solid #e3d9ff;border-radius:16px;overflow:hidden;background:#fff;box-shadow:0 4px 16px rgba(90,70,170,.08);">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:13px 16px;background:linear-gradient(135deg,#f5f0ff,#eef6ff);">'
            '<div><div style="font-size:15px;font-weight:800;color:#312e81;">🔐 免费 SSL 证书</div>'
            f'<div style="margin-top:2px;font-size:11px;color:#6b7280;">{html.escape(summary)}</div></div>'
            f'<div style="flex-shrink:0;padding:5px 11px;border-radius:999px;background:{badge_color}18;color:{badge_color};font-size:12px;font-weight:700;">{html.escape(badge)}</div>'
            '</div>'
            f'<div style="padding:10px 16px 12px;">{rows_html}{error_html}{button_html}'
            f'<div style="margin-top:10px;padding:8px 10px;border-radius:8px;background:#f8fafc;color:#64748b;font-size:11px;line-height:1.6;">{html.escape(note)}</div>'
            '</div></div>'
        )
        return {"component": "div", "html": card}

    def _ipv6_page_component(self) -> Dict[str, Any]:
        """插件页显示当前使用的 IPv6、来源线路，以及两条线路各自获取到的地址。"""
        state = self.get_data("esa_state") or {}
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(state, dict):
            state = {}
        if not isinstance(probe, dict):
            probe = {}
        current = self._valid_global_ipv6(state.get("ipv6") or probe.get("confirmed") or "")
        source = str(state.get("ipv6_source") or probe.get("last_source") or "none").strip().lower()
        source_labels = {
            "speedtest": "线路一（容器内测速站）",
            "file": "线路二（IPv6 文件）",
            "none": "未获取",
        }
        source_label = source_labels.get(source, "未知")
        badge_color = {"speedtest": "#2563eb", "file": "#d97706", "none": "#6b7280"}.get(source, "#6b7280")
        badge = {"speedtest": "线路一", "file": "线路二", "none": "未获取"}.get(source, "未知")
        line1_ip = self._valid_global_ipv6(probe.get("last_ip") or "")
        line1_error = str(probe.get("last_error") or "").strip()
        line1_text = line1_ip or ("失败：" + line1_error if line1_error else "尚未探测")
        line2_ip = self._read_ipv6()
        line2_text = line2_ip or f"未读取到（{self._ipv6_file}）"
        pending = self._valid_global_ipv6(probe.get("pending_ipv6") or "")
        pending_since = float(probe.get("pending_since") or 0)
        pending_text = ""
        if pending and pending != current:
            pending_text = f"待稳定确认：{pending}" + (f"（已观察 {max(0, int(time.time() - pending_since))} 秒）" if pending_since else "")
        ts = state.get("last_ok") or state.get("last_attempt") or probe.get("last_probe")
        try:
            last_text = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"
        except Exception:
            last_text = "-"
        rows = [
            ("当前使用地址", current or "尚未获取到 IPv6"),
            ("获取线路", source_label),
            ("线路一（测速站）", line1_text),
            ("线路二（IPv6 文件）", line2_text),
            ("最近检测时间", last_text),
        ]
        if pending_text:
            rows.append(("新地址状态", pending_text))
        last_error = str(state.get("error") or "").strip()
        if last_error:
            rows.append(("最近同步错误", last_error))
        rows_html = "".join(
            f'<div style="display:flex;gap:10px;padding:5px 0;border-bottom:1px dashed rgba(120,100,180,.16);font-size:12px;">'
            f'<div style="width:112px;color:#6b7280;flex-shrink:0;">{html.escape(k)}</div>'
            f'<div style="color:#1f2937;word-break:break-all;">{html.escape(str(v))}</div></div>'
            for k, v in rows
        )
        card = (
            '<div style="margin:10px 0 6px;border:1px solid #dbeafe;border-radius:16px;overflow:hidden;background:#fff;box-shadow:0 4px 16px rgba(37,99,235,.08);">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:13px 16px;background:linear-gradient(135deg,#eff6ff,#f5f0ff);">'
            '<div><div style="font-size:15px;font-weight:800;color:#1e3a8a;">🌐 IPv6 地址（双线路）</div>'
            '<div style="margin-top:2px;font-size:11px;color:#6b7280;">当前地址及获取线路（线路一优先，失败自动走线路二）</div></div>'
            f'<div style="flex-shrink:0;padding:5px 11px;border-radius:999px;background:{badge_color}18;color:{badge_color};font-size:12px;font-weight:700;">{html.escape(badge)}</div></div>'
            f'<div style="padding:10px 16px 12px;">{rows_html}</div></div>'
        )
        return {"component": "div", "html": card}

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
                    "text": f"{'内嵌网关' if self._gateway_enabled else '外部网关'}连接：{'已连接' if status['connected'] else '未连接'} · 已绑定设备 {status['devices']} 台",
                },
            }
        ]
        if self._gateway_enabled:
            admin_url = (self._public_base_url + "/gateway-admin") if self._public_base_url else "/api/v1/plugin/AgentTrustRelay/gateway-admin"
            comps.append({
                "component": "div",
                "html": (
                    '<div style="margin:8px 0;padding:10px 12px;border:1px solid #c7d2fe;border-radius:12px;background:#eef2ff;">'
                    f'<div style="font-size:12px;color:#3730a3;word-break:break-all;">网关管理页：{html.escape(admin_url)}</div>'
                    f'<div style="margin-top:6px;"><a href="{html.escape(admin_url)}" target="_blank" rel="noopener" style="display:inline-block;padding:8px 14px;border-radius:10px;background:#4f46e5;color:#fff;font-size:13px;font-weight:700;text-decoration:none;">打开网关管理页</a></div>'
                    '<div style="margin-top:6px;font-size:12px;color:#6b7280;">第一次进入需先设置管理员账号和密码；登录后填写 Hub 地址、Gateway ID、Gateway Secret，并检查站点授权。</div>'
                    '</div>'
                ),
            })
        if self._esa_enabled:
            comps.append(self._ipv6_page_component())
            comps.append(self._cert_page_component())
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
        if self._gateway_enabled and not self._gateway_hub_ready():
            comps.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "Hub 是必须配置的：请打开上方「网关管理页」填写 Hub 地址、Gateway ID、Gateway Secret，并在 Hub 管理页配置小程序 AppID/AppSecret/订阅模板 ID；完成后刷新本页再生成绑定二维码。",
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
                        "text": f"请用微信打开「MP小程序公共版」小程序，点「绑定 NAS」扫描下方二维码。本次安全码：{data.get('confirm_code') or '-'}（每次刷新随机生成，有效期 {data.get('expires_in', 120)} 秒），请与小程序里显示的安全码核对一致后确认绑定。",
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
                auth_text = {"inherit": "跟随站点", "pending": "待授权", "approved": "允许", "denied": "禁止"}
                for member in members:
                    rows.append({
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(member.get("openid") or "")},
                            {"component": "td", "text": auth_text.get(str(member.get("auth_status") or "inherit"), "跟随站点")},
                            {"component": "td", "text": str(member.get("devices") or 0)},
                        ],
                    })
                comps.append({
                    "component": "VTable",
                    "props": {"hover": True},
                    "content": [
                        {"component": "thead", "content": [{"component": "tr", "content": [
                            {"component": "th", "text": "已绑定用户标识"},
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
