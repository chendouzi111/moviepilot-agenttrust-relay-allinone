"""智能体授信插件。

维护可使用 MoviePilot 智能体的「授信用户」名单：
管理员（is_superuser）默认具备权限，普通用户只有加入名单后才视为授信用户。

另提供小程序主动推送：通过微信订阅消息（一次性订阅）向已绑定微信的用户推送
「订阅成功 / 开始下载 / 入库完成」三类通知。
"""

import json
import os
import secrets
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Body, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.sdk.logging import logger
from app.sdk.security import verify_token

try:
    from . import selfservice as _selfservice
except Exception:  # noqa: BLE001
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import selfservice as _selfservice  # type: ignore

# 站点刷新后台任务状态
_SITE_JOB_LOCK = threading.Lock()
_SITE_JOB: Dict[str, Any] = {"running": False, "done": False, "items": [], "started": 0.0}
# 保号现场查询任务状态
_KEEP_JOB_LOCK = threading.Lock()
_KEEP_JOB: Dict[str, Any] = {"running": False, "done": False, "items": [], "started": 0.0}


class TrustApiMixin:
    """授信/通知/推送/站点/插件/系统管理 API 的混入实现（供 AgentTrustRelay 继承）。"""

    def init_trust_config(self, config: Optional[dict] = None) -> None:
        """从插件配置里读取授信名单与微信推送配置（由子类 init_plugin 调用）。"""
        cfg = dict(config or {})
        raw = cfg.get("trusted_users") or []
        if isinstance(raw, str):
            raw = [raw]
        self._trusted = [str(item).strip() for item in raw if str(item).strip()]
        self._wx_gateway_ready = None
        self._wx_gateway_checked = 0.0

    def get_trust_form_fields(self) -> List[dict]:
        """授信名单表单字段（供子类 get_form 追加）。小程序 AppID/AppSecret/订阅模板 ID 统一只在 Hub 保存，插件和网关都不保存；插件/网关只配置 Hub 地址、Gateway ID、Gateway Secret。"""
        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                                "text": "智能助手权限统一在 MoviePilot 用户管理 → 用户权限 → 智能助手 中设置；超级管理员始终可用。",
                                            },
                                        }
                        ],
                    }
                ],
            },
        ]

    def get_trust_page_components(self) -> List[dict]:
        """授信/推送状态提示组件（供子类 get_page 追加）。"""
        if not self._enabled:
            return []
        names = "、".join(self._trusted) if self._trusted else "（暂无）"
        bindings = self._wx_bindings()
        quotas = self._wx_quotas()
        bound_text = "、".join(f"{name}（剩余 {quotas.get(name, 0)} 条）" for name in bindings) or "（暂无绑定）"
        push_text = (
            f"微信推送统一由 Hub 提供（小程序 AppID / AppSecret / 订阅消息模板只在 Hub 保存，插件和网关都不保存）；已绑定用户：{bound_text}"
            if self._wx_config_ready()
            else "微信推送未就绪：请确认网关管理页已配置 Hub（地址/Gateway ID/Gateway Secret），并在 Hub 管理页配置小程序 AppID / AppSecret / 订阅消息模板 ID。"
        )
        comps = [
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "智能助手权限统一由 MoviePilot 用户管理 → 用户权限 → 智能助手 控制。"}},
            {"component": "VAlert", "props": {"type": "success", "variant": "tonal", "text": "插件 /check 会实时读取官方 permissions.agent；超级管理员始终可用。"}},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": push_text}},
        ]
        if bindings:
            rows = []
            for uname, openid in bindings.items():
                rows.append({
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": str(uname)},
                        {"component": "td", "text": str(openid)},
                        {"component": "td", "text": str(quotas.get(uname, 0))},
                    ],
                })
            comps.append({
                "component": "VTable",
                "props": {"hover": True},
                "content": [
                    {"component": "thead", "content": [{"component": "tr", "content": [
                        {"component": "th", "text": "微信推送已绑定用户"},
                        {"component": "th", "text": "用户标识"},
                        {"component": "th", "text": "剩余推送次数"},
                    ]}]},
                    {"component": "tbody", "content": rows},
                ],
            })
        return comps


    # 是否启用
    _enabled = False
    # 授信用户名列表
    _trusted: List[str] = []
    # 微信推送配置由 Gateway 管理，这里只缓存 Gateway 准备状态
    _wx_gateway_ready: Optional[bool] = None
    _wx_gateway_checked: float = 0.0
    # 用户相关的通知主题：订阅添加、订阅达成、下载开始
    _NOTIFICATION_TOPICS = (
        "subscribe.added.notification",
        "subscribe.complete.notification",
        "download.added.notification",
    )
    # 微信推送关注的 outbox 主题
    _PUSH_TOPICS = (
        "subscribe.added.notification",
        "subscribe.complete.notification",
        "download.added.notification",
        "transfer.completed",
    )
    # 插件数据键
    _DATA_BINDINGS = "wx_bindings"
    _DATA_QUOTA = "wx_quota"
    _DATA_CURSOR = "wx_cursor"
    _DATA_TRANSFER_BUFFER = "wx_transfer_buffer"
    _WX_TRANSFER_DELAY = 180
    _WX_TRANSFER_MAX_DELAY = 900

    def get_command(self) -> List[Dict[str, Any]]:
        """返回插件远程命令列表（本插件不提供命令）。"""
        return []

    def api_trusted(self) -> Dict[str, Any]:
        """返回智能助手权限来源（已统一到 MoviePilot 用户管理的 permissions.agent）。"""
        return {
            "success": True,
            "data": {
                "enabled": self._enabled,
                "trusted": [],
                "permission_source": "moviepilot",
            },
        }

    def _official_agent_permission(self, username: str, is_admin: bool) -> bool:
        """读取 MoviePilot 用户管理中的官方 permissions.agent 权限。"""
        if is_admin:
            return True
        username = str(username or "").strip()
        if not username:
            return False
        try:
            data = self._mp_api("GET", f"/api/v1/user/{urllib.parse.quote(username, safe='')}", timeout=8).get("data") or {}
        except Exception as error:  # noqa: BLE001
            logger.warning(f"智能助手权限查询失败：{error}")
            return False
        if not isinstance(data, dict) or not data.get("is_active", True):
            return False
        if data.get("is_superuser"):
            return True
        permissions = data.get("permissions") or {}
        return bool(isinstance(permissions, dict) and permissions.get("agent") is True)

    def api_check(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """
        按当前登录用户返回是否具备智能体使用权限（统一读取 MoviePilot 用户管理的 permissions.agent）。

        :param payload: 当前登录用户令牌载荷
        :return: 包含用户名、是否管理员、官方智能助手权限、是否可用等字段的结果
        """
        username = str(payload.username or "")
        is_admin = bool(payload.super_user)
        agent_permission = self._official_agent_permission(username, is_admin)
        trusted = bool(self._enabled and agent_permission)
        return {
            "success": True,
            "data": {
                "username": username,
                "super_user": is_admin,
                "agent_permission": agent_permission,
                "trusted": trusted,
                "allowed": is_admin or trusted,
                "enabled": self._enabled,
                "permission_source": "moviepilot",
            },
        }

    # ------------------------------------------------------------------
    # 微信绑定 / 额度
    # ------------------------------------------------------------------

    def _wx_bindings(self) -> Dict[str, str]:
        data = self.get_data(self._DATA_BINDINGS)
        return dict(data) if isinstance(data, dict) else {}

    def _wx_quotas(self) -> Dict[str, int]:
        data = self.get_data(self._DATA_QUOTA)
        if not isinstance(data, dict):
            return {}
        quotas: Dict[str, int] = {}
        for key, value in data.items():
            try:
                quotas[str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue
        return quotas

    def _gateway_request(self, path: str, method: str = "GET", payload: Optional[dict] = None, timeout: int = 8) -> dict:
        """携带站点凭据调用 Gateway（读取/发送微信相关能力，密钥只保存在 Gateway）。"""
        if not self._gateway_url:
            raise RuntimeError("未配置 Gateway 地址")
        if not self._identity.get("site_id") or not self._identity.get("secret"):
            self._prepare_identity()
        data = None
        headers = {
            "X-Site-Id": str(self._identity.get("site_id") or ""),
            "X-Site-Secret": str(self._identity.get("secret") or ""),
        }
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._http_base() + path, data=data, headers=headers, method=method
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:  # noqa: S310
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read().decode("utf-8"))
                detail = body.get("detail") or body.get("message") or str(error.code)
            except Exception:
                detail = str(error.code)
            raise RuntimeError(str(detail))

    def _wx_sync_quota(self, username: str) -> Optional[int]:
        """向 Gateway 查询 Hub 模式下的权威剩余次数；非 Hub 模式返回 None。"""
        if not (self._enabled and self._gateway_url):
            return None
        bindings = self._wx_bindings()
        uid = str(bindings.get(username) or "").strip()
        if not uid:
            return None
        try:
            path = "/api/relay/wx/quota?uid=" + urllib.parse.quote(uid)
            result = self._gateway_request(path, timeout=6)
            data = result.get("data") or {}
            if data.get("hub") and data.get("available") is not None:
                quota = max(0, int(data.get("available") or 0))
                quotas = self._wx_quotas()
                quotas[username] = quota
                self.save_data(self._DATA_QUOTA, quotas)
                return quota
        except Exception:
            return None
        return None

    def _wx_config_ready(self) -> bool:
        if not (self._enabled and self._gateway_url):
            return False
        now = time.time()
        if self._wx_gateway_ready is not None and now - self._wx_gateway_checked < 60:
            return bool(self._wx_gateway_ready)
        try:
            result = self._gateway_request("/api/relay/wx/config", timeout=5)
            ready = bool((result.get("data") or {}).get("ready"))
        except Exception:
            ready = False
        self._wx_gateway_ready = ready
        self._wx_gateway_checked = now
        return ready

    def api_wx_bind(
        self,
        body: Dict[str, Any] = Body(...),
        payload: TokenPayload = Depends(verify_token),
    ) -> Dict[str, Any]:
        """用小程序 wx.login 的 code 换取用户标识并绑定到当前登录用户。"""
        username = str(payload.username or "")
        code = str((body or {}).get("code") or "").strip()
        if not username:
            return {"success": False, "message": "无效的用户"}
        if not code:
            return {"success": False, "message": "缺少 code"}
        try:
            result = self._gateway_request(
                "/api/relay/wx/bind", method="POST", payload={"code": code}, timeout=12
            )
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：通过 Gateway 绑定微信失败：{error}")
            return {"success": False, "message": f"微信接口请求失败：{error}"}
        if not result.get("success"):
            message = str(result.get("detail") or result.get("message") or "微信校验失败")
            logger.warning(f"智能体授信：Gateway 微信绑定失败：{message}")
            return {"success": False, "message": message}
        data = result.get("data") or {}
        uid = str(data.get("uid") or data.get("openid") or "").strip()
        if not uid:
            return {"success": False, "message": "未获取到用户标识"}
        bindings = self._wx_bindings()
        bindings[username] = uid
        self.save_data(self._DATA_BINDINGS, bindings)
        quotas = self._wx_quotas()
        synced = self._wx_sync_quota(username)
        if synced is not None:
            quotas[username] = synced
            self.save_data(self._DATA_QUOTA, quotas)
        return {
            "success": True,
            "data": {"bound": True, "quota": quotas.get(username, 0), "openid_tail": uid[-4:], "uid_tail": uid[-4:]},
        }

    def api_wx_quota(
        self,
        body: Dict[str, Any] = Body(...),
        payload: TokenPayload = Depends(verify_token),
    ) -> Dict[str, Any]:
        """上报小程序里用户授权订阅消息的次数（每次允许 +1 条）。"""
        username = str(payload.username or "")
        if not username:
            return {"success": False, "message": "无效的用户"}
        try:
            count = int((body or {}).get("count") or 1)
        except (TypeError, ValueError):
            count = 1
        count = max(1, min(count, 10))
        bindings = self._wx_bindings()
        uid = str(bindings.get(username) or "").strip()
        hub_result = None
        if uid and self._enabled and self._gateway_url:
            try:
                hub_result = self._gateway_request(
                    "/api/relay/wx/quota",
                    method="POST",
                    payload={
                        "uid": uid,
                        "count": count,
                        "event_id": str((body or {}).get("event_id") or secrets.token_hex(8)),
                    },
                    timeout=8,
                )
            except Exception as error:  # noqa: BLE001
                logger.warning(f"智能体授信：向中心上报订阅次数失败：{error}")
        quotas = self._wx_quotas()
        hdata = (hub_result or {}).get("data") or {}
        if hub_result and hdata.get("hub") and hdata.get("available") is not None:
            quotas[username] = max(0, int(hdata.get("available") or 0))
            self.save_data(self._DATA_QUOTA, quotas)
            return {"success": True, "data": {"quota": quotas[username], "hub": True}}
        quotas[username] = min(200, quotas.get(username, 0) + count)
        self.save_data(self._DATA_QUOTA, quotas)
        return {"success": True, "data": {"quota": quotas[username]}}

    def api_wx_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询当前用户的微信绑定状态、剩余推送次数与推送是否就绪。"""
        username = str(payload.username or "")
        bindings = self._wx_bindings()
        quotas = self._wx_quotas()
        synced = self._wx_sync_quota(username)
        if synced is not None:
            quotas[username] = synced
        return {
            "success": True,
            "data": {
                "bound": username in bindings,
                "quota": quotas.get(username, 0),
                "push_ready": bool(self._wx_config_ready()),
            },
        }

    # ------------------------------------------------------------------
    # 站点管理（仅管理员）：状态 / 签到 / 刷新 / 网络检测
    # ------------------------------------------------------------------

    def _mp_api(self, method: str, path: str, body: Optional[dict] = None, timeout: int = 30) -> dict:
        """调用本机 MoviePilot API（使用 API_TOKEN）。"""
        from app.sdk.config import settings

        api_token = str(getattr(settings, "API_TOKEN", "") or "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-API-KEY": api_token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request("http://127.0.0.1:3000" + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _is_admin(payload: TokenPayload) -> bool:
        return bool(payload and payload.super_user)

    def api_site_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """返回站点列表 + 最新用户数据（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：查询站点列表失败：{error}")
            return {"success": False, "message": "查询站点列表失败"}
        try:
            userdata = self._mp_api("GET", "/api/v1/site/userdata/latest?page=1&count=100").get("data") or []
        except Exception as error:  # noqa: BLE001
            logger.warning(f"智能体授信：查询站点用户数据失败：{error}")
            userdata = []
        by_domain: Dict[str, dict] = {}
        for item in userdata:
            if isinstance(item, dict) and item.get("domain"):
                by_domain[str(item.get("domain"))] = item
        rows: List[Dict[str, Any]] = []
        for site in sites:
            if not isinstance(site, dict):
                continue
            domain = str(site.get("domain") or "")
            ud = by_domain.get(domain) or {}
            rows.append(
                {
                    "id": site.get("id"),
                    "name": site.get("name") or domain,
                    "domain": domain,
                    "active": site.get("is_active") is not False,
                    "user_level": ud.get("user_level") or "",
                    "username": ud.get("username") or "",
                    "ratio": ud.get("ratio"),
                    "upload": ud.get("upload"),
                    "download": ud.get("download"),
                    "seeding": ud.get("seeding"),
                    "leeching": ud.get("leeching"),
                    "seeding_size": ud.get("seeding_size"),
                    "bonus": ud.get("bonus"),
                    "join_at": ud.get("join_at") or "",
                    "updated_day": ud.get("updated_day") or "",
                    "updated_time": ud.get("updated_time") or "",
                    "err_msg": ud.get("err_msg") or "",
                    "has_userdata": bool(ud),
                }
            )
        return {"success": True, "data": {"sites": rows}}

    def api_site_signin_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """触发一次 PT 站点签到（后台线程执行，内置签到引擎覆盖全部启用站点）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        started, message = _selfservice.signin_start(False, inst=self)
        if message == "running":
            return {"success": True, "data": {"started": False, "running": True}}
        if not started:
            return {"success": False, "message": message or "无法启动站点签到"}
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_signin_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """返回内置签到引擎最近一次结果与运行状态。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        running, items = _selfservice.signin_read_result()
        return {"success": True, "data": {"running": running, "items": items}}

    def api_site_refresh_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """触发站点刷新：逐个连接测试 + 刷新站点用户数据（后台线程执行）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _SITE_JOB_LOCK:
            if _SITE_JOB.get("running"):
                return {"success": True, "data": {"started": False, "running": True}}
            _SITE_JOB.update({"running": True, "done": False, "items": [], "started": time.time()})

        def worker() -> None:
            results: List[Dict[str, Any]] = []
            try:
                sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
            except Exception as error:  # noqa: BLE001
                sites = []
                results.append({"site": "站点列表", "ok": False, "message": f"查询站点失败：{error}"})
            for site in sites:
                if not isinstance(site, dict) or site.get("is_active") is False:
                    continue
                sid = site.get("id")
                name = str(site.get("name") or site.get("domain") or sid)
                entry = {"site": name, "ok": False, "message": ""}
                try:
                    test = self._mp_api("GET", f"/api/v1/site/test/{sid}", timeout=45)
                    if not test.get("success"):
                        entry["message"] = str(test.get("message") or "连接测试失败")
                except Exception as error:  # noqa: BLE001
                    entry["message"] = f"连接测试异常：{error}"
                try:
                    refreshed = self._mp_api("POST", f"/api/v1/site/userdata/{sid}", timeout=60)
                    if refreshed.get("success"):
                        entry["ok"] = True
                        entry["message"] = (entry["message"] + " · " if entry["message"] else "") + "已刷新站点数据"
                    else:
                        extra = "用户数据刷新失败：" + str(refreshed.get("message") or "")
                        entry["message"] = (entry["message"] + " · " if entry["message"] else "") + extra
                except Exception as error:  # noqa: BLE001
                    extra = f"用户数据刷新异常：{error}"
                    entry["message"] = (entry["message"] + " · " if entry["message"] else "") + extra
                results.append(entry)
            with _SITE_JOB_LOCK:
                _SITE_JOB.update({"running": False, "done": True, "items": results})

        threading.Thread(target=worker, name="AgentTrustSiteRefresh", daemon=True).start()
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_refresh_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询站点刷新任务状态与结果。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _SITE_JOB_LOCK:
            data = {
                "running": bool(_SITE_JOB.get("running")),
                "done": bool(_SITE_JOB.get("done")),
                "items": list(_SITE_JOB.get("items") or []),
            }
        return {"success": True, "data": data}

    # ---- 保号查询（复用 PT 站点保号状态插件 PTDepilerMp 的规则与快照）----

    @staticmethod
    def _depiler_plugin() -> Optional[Any]:
        """获取已安装的保号插件实例（PTDepilerMp）。"""
        try:
            from app.application.plugin.runtime import get_plugin_manager

            manager = get_plugin_manager()
            for attr in ("running_plugins", "plugins"):
                try:
                    container = getattr(manager, attr, None) or {}
                    inst = container.get("PTDepilerMp") if isinstance(container, dict) else None
                    if inst is not None and not isinstance(inst, type):
                        return inst
                except Exception:  # noqa: BLE001
                    continue
        except Exception as error:  # noqa: BLE001
            logger.debug(f"智能体授信：获取保号插件失败：{error}")
        return None

    @staticmethod
    def _to_num(value: Any) -> Optional[float]:
        try:
            if value is None or isinstance(value, bool):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _fmt_bytes(cls, value: Any) -> str:
        n = cls._to_num(value)
        if n is None:
            return "未知"
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        i = 0
        while n >= 1000 and i < len(units) - 1:
            n /= 1000
            i += 1
        text = f"{n:.2f}".rstrip("0").rstrip(".")
        return f"{text}{units[i]}"

    @classmethod
    def _fmt_bonus(cls, value: Any) -> str:
        n = cls._to_num(value)
        if n is None:
            return "未知"
        if n >= 10000:
            return f"{n / 10000:.1f}万"
        return f"{n:.0f}"

    @staticmethod
    def _iso_days(value: Any) -> Optional[float]:
        """把 ISO8601 时长（P4W / P30D / PT24H）换成天数；纯数字按秒处理。"""
        text = str(value or "").strip().upper()
        if not text:
            return None
        match = re.match(r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", text)
        if not match:
            try:
                return round(float(text) / 86400, 1)
            except ValueError:
                return None
        years, months, weeks, days, hours, minutes, seconds = [int(x or 0) for x in match.groups()]
        total = years * 365 + months * 30 + weeks * 7 + days + hours / 24 + minutes / 1440 + seconds / 86400
        if total <= 0:
            return None
        return int(total) if float(total).is_integer() else round(total, 1)

    @staticmethod
    def _join_days(join_at: Any, now: datetime) -> Optional[int]:
        try:
            joined = datetime.strptime(str(join_at)[:19], "%Y-%m-%d %H:%M:%S")
            return max(0, (now - joined).days)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _ratio_value(cls, user: Dict[str, Any], key: str) -> Optional[float]:
        if key == "ratio":
            value = cls._to_num(user.get("ratio"))
            if value is None:
                upload = cls._to_num(user.get("upload"))
                download = cls._to_num(user.get("download"))
                if upload is not None and download:
                    value = upload / download
            return value
        value = cls._to_num(user.get("true_ratio"))
        if value is None:
            upload = cls._to_num(user.get("true_upload"))
            download = cls._to_num(user.get("true_download"))
            if upload is not None and download:
                value = upload / download
        return value

    def _keep_row_item(self, inst: Any, row: Dict[str, Any]) -> Dict[str, Any]:
        """把一个站点的用户数据行转成保号查询条目（保号等级 / 要求 / 当前值 / 缺口）。"""
        try:
            from app.plugins.ptdepilermp.rules import SIZE_FIELDS, evaluate_requirement, parse_size
        except Exception:  # noqa: BLE001
            _rules_mod = _selfservice.load_rules_module()
            SIZE_FIELDS = getattr(_rules_mod, "SIZE_FIELDS", {})
            evaluate_requirement = getattr(_rules_mod, "evaluate_requirement", None)
            parse_size = getattr(_rules_mod, "parse_size", lambda v: None)

        now = datetime.now()
        number_labels = {
            "seeding": "做种数",
            "bonus": "魔力值",
            "bonusPerHour": "每小时魔力",
            "uploads": "发布数",
            "leeching": "下载中任务",
            "snatches": "完成数",
            "posts": "发帖数",
            "adoptions": "认领数",
            "perfectFlacs": "完美 Flac",
            "groups": "发布组",
        }
        items: List[Dict[str, Any]] = []
        user = dict(row.get("user") or {})
        result = row.get("result")
        try:
            level = inst._retention_level(row)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            level = None
        requirement = evaluate_requirement(user, level) if level else None
        gaps = dict(requirement.gaps) if requirement else {}
        unknown = set(requirement.unknown) if requirement else set()
        details: List[Dict[str, Any]] = []
        if level:
            if "interval" in level:
                need_days = self._iso_days(level.get("interval"))
                have_days = self._join_days(user.get("join_at"), now)
                gap = gaps.get("interval")
                status = "gap" if "interval" in gaps else ("unknown" if "interval" in unknown else "ok")
                gap_text = ""
                if isinstance(gap, dict):
                    gap_text = f"还差 {max(1, int(gap.get('seconds', 0) / 86400 + 0.999))} 天"
                details.append({
                    "key": "interval",
                    "label": "注册时长",
                    "need": f"满 {need_days} 天" if need_days is not None else str(level.get("interval")),
                    "have": f"{have_days} 天" if have_days is not None else "未知",
                    "status": status,
                    "gap": gap_text,
                })
            for key, label in (("uploaded", "上传量"), ("downloaded", "下载量")):
                if key not in level:
                    continue
                need = parse_size(level.get(key))
                have = self._to_num(user.get(SIZE_FIELDS.get(key) or key))
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                details.append({
                    "key": key,
                    "label": label,
                    "need": ("≥ " + self._fmt_bytes(need)) if need is not None else str(level.get(key)),
                    "have": self._fmt_bytes(have) if have is not None else "未知",
                    "status": status,
                    "gap": ("还差 " + self._fmt_bytes(gaps[key])) if key in gaps else "",
                })
            for key, label in (("ratio", "分享率"), ("trueRatio", "真实分享率")):
                if key not in level:
                    continue
                target = level.get(key)
                have = self._ratio_value(user, key)
                if isinstance(target, list) and len(target) == 2:
                    need_text = f"{target[0]} ~ {target[1]}"
                else:
                    need_text = f"≥ {target}"
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = "未达标（需 " + need_text + "）" if key in gaps else ""
                details.append({
                    "key": key,
                    "label": label,
                    "need": need_text,
                    "have": (f"{have:.2f}" if have is not None else "未知"),
                    "status": status,
                    "gap": gap_text,
                })
            shown_keys = {item["key"] for item in details}
            for gap_key, gap_label in (("uploaded", "上传量（按分享率折算）"), ("trueUploaded", "真实上传量（按分享率折算）")):
                if gap_key in gaps and gap_key not in shown_keys and "uploaded" not in {d["key"] for d in details if d["key"] == gap_key and d.get("status") == "ok"}:
                    if gap_key in shown_keys:
                        continue
                    have = self._to_num(user.get(SIZE_FIELDS.get(gap_key) or gap_key))
                    details.append({
                        "key": gap_key + "_gap",
                        "label": gap_label,
                        "need": "满足分享率所需",
                        "have": self._fmt_bytes(have) if have is not None else "未知",
                        "status": "gap",
                        "gap": "还差 " + self._fmt_bytes(gaps[gap_key]),
                    })
            for key in ("seedingTime", "averageSeedingTime"):
                if key not in level:
                    continue
                need_days = self._iso_days(level.get(key))
                raw_have = self._to_num(user.get("seeding_time" if key == "seedingTime" else "average_seeding_time"))
                have_days = round(raw_have / 86400, 1) if raw_have is not None else None
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = ""
                if key in gaps:
                    gap_text = f"还差 {round(self._to_num(gaps[key]) / 86400, 1)} 天"
                details.append({
                    "key": key,
                    "label": "做种时长要求" if key == "seedingTime" else "平均做种时长",
                    "need": f"≥ {need_days} 天" if need_days is not None else str(level.get(key)),
                    "have": f"{have_days} 天" if have_days is not None else "未知",
                    "status": status,
                    "gap": gap_text,
                })
            for key, label in number_labels.items():
                if key not in level:
                    continue
                need = self._to_num(level.get(key))
                have = self._to_num(user.get(key))
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = ""
                if key in gaps:
                    diff = self._to_num(gaps[key])
                    if key == "bonus":
                        gap_text = "还差 " + self._fmt_bonus(diff)
                    else:
                        gap_text = "还差 " + (f"{diff:.0f}" if diff is not None else "")
                details.append({
                    "key": key,
                    "label": label,
                    "need": ("≥ " + (f"{need:.0f}" if need is not None else str(level.get(key)))),
                    "have": (f"{have:.0f}" if have is not None else "未知"),
                    "status": status,
                    "gap": gap_text,
                })
            if "hnrUnsatisfied" in level:
                status = "gap" if "hnrUnsatisfied" in gaps else ("unknown" if "hnrUnsatisfied" in unknown else "ok")
                details.append({
                    "key": "hnrUnsatisfied",
                    "label": "H&R 未达标",
                    "need": f"≤ {level.get('hnrUnsatisfied')}",
                    "have": str(user.get("hnr_unsatisfied", "未知")),
                    "status": status,
                    "gap": "超出上限" if "hnrUnsatisfied" in gaps else "",
                })
            if "alternative" in level:
                status = "gap" if "alternative" in gaps else ("unknown" if "alternative" in unknown else "ok")
                details.append({
                    "key": "alternative",
                    "label": "备选条件",
                    "need": "满足任一备选条件",
                    "have": "—",
                    "status": status,
                    "gap": "备选条件均未满足" if "alternative" in gaps else "",
                })
        retained_value = None
        if result is not None and result.retained is not None:
            retained_value = bool(result.retained)
        return {
            "site": row.get("site_name") or "",
            "current_level": user.get("user_level") or "",
            "retained_level": (level or {}).get("name") or "",
            "retained": retained_value,
            "reason": (getattr(result, "reason", "") or "") if result is not None else "",
            "retention_type": (getattr(result, "retention_type", "") or "") if result is not None else "",
            "stale": bool(row.get("stale")),
            "updated": " ".join(x for x in [str(user.get("updated_day") or ""), str(user.get("updated_time") or "")] if x),
            "current": {
                "level": user.get("user_level") or "",
                "ratio": user.get("ratio"),
                "seeding": user.get("seeding"),
                "upload": user.get("upload"),
                "download": user.get("download"),
                "bonus": user.get("bonus"),
                "join_at": user.get("join_at") or "",
            },
            "details": details,
            "unknown": sorted(unknown),
    }

    @staticmethod
    def _keep_error_item(site: str, message: str) -> Dict[str, Any]:
        """现场查询失败时的条目。"""
        return {
            "site": site, "error": message, "retained": None, "current_level": "",
            "retained_level": "", "reason": "", "retention_type": "", "stale": False,
            "updated": "", "current": {}, "details": [], "unknown": [],
        }

    def api_site_keep_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """现场查询保号数据：逐个站点刷新用户数据后计算保号缺口（后台线程执行）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _KEEP_JOB_LOCK:
            if _KEEP_JOB.get("running"):
                return {"success": True, "data": {"started": False, "running": True}}
            _KEEP_JOB.update({"running": True, "done": False, "items": [], "started": time.time()})

        def worker() -> None:
            items: List[Dict[str, Any]] = []
            try:
                inst = self._depiler_plugin()
                if inst is None:
                    # 未安装/未加载 PT 站点保号状态插件：使用内置规则自给查询
                    items.extend(_selfservice.live_keep_query())
                else:
                    sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
                    donor_keys = {str(x).strip().casefold() for x in (getattr(inst, "_donor_sites", None) or [])}
                    for site in sites:
                        if not isinstance(site, dict) or site.get("is_active") is False:
                            continue
                        sid = site.get("id")
                        name = str(site.get("name") or site.get("domain") or sid)
                        try:
                            response = self._mp_api("POST", f"/api/v1/site/userdata/{sid}", timeout=60)
                            if not response.get("success"):
                                items.append(self._keep_error_item(name, str(response.get("message") or "现场查询失败")))
                                continue
                            ud = response.get("data") or {}
                            user = dict(ud) if isinstance(ud, dict) else {}
                            user["is_donor"] = name.strip().casefold() in donor_keys
                            rule_id, rule = inst._repository.match(name)  # noqa: SLF001
                            result = inst._repository.evaluate_site(user, rule_id, rule)  # noqa: SLF001
                            row = {"site_name": name, "site_url": site.get("url"), "user": user, "rule": rule, "result": result, "stale": False}
                            item = self._keep_row_item(inst, row)
                            item["live"] = True
                            item["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            items.append(item)
                        except Exception as error:  # noqa: BLE001
                            items.append(self._keep_error_item(name, f"现场查询失败：{error}"))
            except Exception as error:  # noqa: BLE001
                items.append(self._keep_error_item("", f"现场查询异常：{error}"))
            with _KEEP_JOB_LOCK:
                _KEEP_JOB.update({"running": False, "done": True, "items": items})

        threading.Thread(target=worker, name="AgentTrustSiteKeep", daemon=True).start()
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_keep_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询保号现场查询任务状态与结果。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _KEEP_JOB_LOCK:
            data = {
                "running": bool(_KEEP_JOB.get("running")),
                "done": bool(_KEEP_JOB.get("done")),
                "items": list(_KEEP_JOB.get("items") or []),
            }
        if not data["done"] and not data["running"]:
            # 首次没有保存结果时：用已有站点数据快照即时算一遍（不访问站点）
            try:
                data["items"] = _selfservice.snapshot_keep_query()
                data["done"] = True
            except Exception as error:  # noqa: BLE001
                logger.warning(f"智能体授信：保号快照查询失败：{error}")
        return {"success": True, "data": data}

    # ---- 插件管理 / 系统状态（仅管理员）----

    def _installed_plugins(self) -> List[Dict[str, Any]]:
        """汇总所有已安装插件（遍历目录分页，过滤已安装）。"""
        collected: List[Dict[str, Any]] = []
        page = 1
        while page <= 10:
            batch = self._mp_api("GET", f"/api/v1/plugin/?state=installed&page={page}&count=100").get("data") or []
            if not isinstance(batch, list) or not batch:
                break
            collected.extend(item for item in batch if isinstance(item, dict) and item.get("installed"))
            if len(batch) < 100:
                break
            page += 1
        seen = set()
        result: List[Dict[str, Any]] = []
        for item in collected:
            plugin_id = item.get("id")
            if not plugin_id or plugin_id in seen:
                continue
            seen.add(plugin_id)
            result.append(item)
        result.sort(key=lambda x: str(x.get("plugin_name") or x.get("id")).lower())
        return result

    def api_admin_plugins(self, page: int = 1, count: int = 10, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """已安装插件分页列表（含启用状态，仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            installed = self._installed_plugins()
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：查询插件列表失败：{error}")
            return {"success": False, "message": "查询插件列表失败"}
        page = max(1, int(page or 1))
        count = max(1, min(20, int(count or 10)))
        total = len(installed)
        items: List[Dict[str, Any]] = []
        for plugin in installed[(page - 1) * count: page * count]:
            items.append({
                "id": plugin.get("id"),
                "name": plugin.get("plugin_name") or plugin.get("id"),
                "version": plugin.get("plugin_version") or "",
                "author": plugin.get("plugin_author") or "",
                "desc": plugin.get("plugin_desc") or "",
                "enabled": bool(plugin.get("state")),
                "instance_loaded": bool(plugin.get("is_enabled")),
                "is_local": bool(plugin.get("is_local")),
                "has_update": bool(plugin.get("has_update")),
                "auth_level": plugin.get("auth_level"),
            })
        return {
            "success": True,
            "data": {
                "items": items,
                "total": total,
                "page": page,
                "count": count,
                "enabled_count": sum(1 for plugin in installed if plugin.get("state")),
            },
        }

    def api_admin_plugin_toggle(self, id: str = "", enabled: str = "", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """启用 / 停用插件：读取完整配置后只改 enabled 字段再提交（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        plugin_id = str(id or "").strip()
        if not plugin_id:
            return {"success": False, "message": "缺少插件 ID"}
        target = str(enabled).strip().lower() in ("1", "true", "yes", "on")
        if plugin_id == "AgentTrust" and not target:
            return {"success": False, "message": "智能体授信插件不能停用（停用后小程序功能将不可用）"}
        quoted = urllib.parse.quote(plugin_id)
        try:
            # 与 MP 面板「启用插件」开关一致：插件实例保持加载，只改配置里的 enabled 位
            if target:
                # 若实例此前被卸载（is_enabled=false），先重新加载实例，配置表单才可读写
                try:
                    info = None
                    for pg in (1, 2):
                        batch = self._mp_api("GET", f"/api/v1/plugin/?state=installed&page={pg}&count=100").get("data") or []
                        for item in batch:
                            if isinstance(item, dict) and item.get("id") == plugin_id:
                                info = item
                                break
                        if info is not None:
                            break
                    if info is not None and not info.get("is_enabled"):
                        self._mp_api("POST", f"/api/v1/plugin/instance/{quoted}/enabled", body={"enabled": True}, timeout=30)
                        time.sleep(0.6)
                except Exception as error:  # noqa: BLE001
                    logger.warning(f"智能体授信：确保插件实例加载失败（{plugin_id}）：{error}")
            config = self._mp_api("GET", f"/api/v1/plugin/{quoted}").get("data")
            if not isinstance(config, dict):
                return {"success": False, "message": "读取插件配置失败"}
            config = dict(config)
            config["enabled"] = target
            resp = self._mp_api("PUT", f"/api/v1/plugin/{quoted}", body=config, timeout=30)
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：切换插件 {plugin_id} 状态失败：{error}")
            return {"success": False, "message": f"操作失败：{error}"}
        if not resp.get("success"):
            return {"success": False, "message": str(resp.get("message") or "操作失败")}
        # 有些插件会在 init 里校验配置并自行把 enabled 改回去（例如配置无效），回读确认
        time.sleep(0.4)
        try:
            latest = self._mp_api("GET", f"/api/v1/plugin/{quoted}").get("data") or {}
            actual = bool(latest.get("enabled")) if isinstance(latest, dict) else None
        except Exception:  # noqa: BLE001
            actual = None
        if actual is not None and actual != target:
            return {
                "success": False,
                "message": ("插件未启用成功（可能缺少必填配置或配置校验未通过），请检查插件配置" if target
                            else "插件未能停用（插件拒绝了配置修改），请稍后重试"),
            }
        return {"success": True, "message": ("已启用" if target else "已停用") + f"：{plugin_id}"}

    def api_admin_plugin_reload(self, id: str = "", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """重载插件（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        plugin_id = str(id or "").strip()
        if not plugin_id:
            return {"success": False, "message": "缺少插件 ID"}
        try:
            resp = self._mp_api("POST", f"/api/v1/plugin/reload/{urllib.parse.quote(plugin_id)}", timeout=30)
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：重载插件 {plugin_id} 失败：{error}")
            return {"success": False, "message": f"重载失败：{error}"}
        ok = bool(resp.get("success"))
        return {"success": ok, "message": str(resp.get("message") or ("已重载" if ok else "重载失败"))}

    def api_admin_system(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """系统状态摘要：版本/运行时长/CPU/内存/存储/本月入库/插件运行时（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}

        endpoints = {
            "system": "/api/v1/dashboard/system",
            "cpu": "/api/v1/dashboard/cpu",
            "memory": "/api/v1/dashboard/memory",
            "storage": "/api/v1/dashboard/storage",
            "statistic": "/api/v1/dashboard/statistic",
            "plugins": "/api/v1/plugin/runtime",
        }

        def _safe(path: str) -> Any:
            try:
                return self._mp_api("GET", path, timeout=20).get("data")
            except Exception as error:  # noqa: BLE001
                logger.warning(f"智能体授信：读取 {path} 失败：{error}")
                return None

        # 6 个只读接口并发拉取，避免串行等待拖慢卡片
        with ThreadPoolExecutor(max_workers=len(endpoints)) as pool:
            values = list(pool.map(_safe, list(endpoints.values())))
        data = {key: (values[index] if values[index] is not None else ({} if key != "cpu" else None)) for index, key in enumerate(endpoints)}
        return {"success": True, "data": data}


    def api_admin_logs(self, length: int = 200, logfile: str = "moviepilot.log", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """读取系统日志末尾若干行（仅管理员；供小程序「实时日志」使用 Bearer 鉴权访问）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "仅管理员可查看系统日志"}
        raw_name = str(logfile or "moviepilot.log").strip().replace("\\", "/").lstrip("/")
        parts = [p for p in raw_name.split("/") if p and p not in (".", "..")]
        if not parts or not parts[-1].lower().endswith((".log", ".txt")):
            return {"success": False, "message": "非法日志路径"}
        root = os.path.realpath("/config/logs")
        full = os.path.realpath(os.path.join(root, *parts))
        if full != root and not full.startswith(root + os.sep):
            return {"success": False, "message": "非法日志路径"}
        if not os.path.isfile(full):
            return {"success": False, "message": "日志文件不存在"}
        try:
            limit = max(1, min(int(length or 200), 2000))
        except Exception:  # noqa: BLE001
            limit = 200
        try:
            with open(full, "rb") as fp:
                fp.seek(0, os.SEEK_END)
                size = fp.tell()
                start = max(0, size - 512 * 1024)
                fp.seek(start)
                raw = fp.read()
            text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
            lines = text.split("\n")
            if start > 0 and len(lines) > 1:
                lines = lines[1:]
            lines = [line for line in lines if line.strip()][-limit:]
            return {"success": True, "data": {"logfile": "/".join(parts), "lines": lines, "text": "\n".join(lines)}}
        except Exception as error:  # noqa: BLE001
            logger.warning(f"智能体授信：读取日志 {raw_name} 失败：{error}")
            return {"success": False, "message": f"读取日志失败：{error}"}

    def api_net_check(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """检测 NAS（本机）访问 GitHub 各域名的连通性与耗时。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        targets = [
            ("GitHub 主站", "https://github.com/"),
            ("GitHub API", "https://api.github.com/"),
            ("GitHub Raw", "https://raw.githubusercontent.com/robots.txt"),
            ("GitHub Codeload", "https://codeload.github.com/"),
        ]

        # NAS 直连 GitHub 常常不通（DNS/路由被干扰），失败时自动改走本机 Clash 代理再测一次
        proxy_url = "http://172.17.0.1:7890"

        def request_once(url: str, via_proxy: bool, timeout: int) -> int:
            handlers = [urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})] if via_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            request = urllib.request.Request(url, headers={"User-Agent": "MoviePilot-NetCheck/1.0"})
            try:
                with opener.open(request, timeout=timeout) as response:  # noqa: S310
                    return int(getattr(response, "status", 0) or response.getcode() or 0)
            except urllib.error.HTTPError as http_error:
                return int(http_error.code or 0)

        def check(name: str, url: str) -> Dict[str, Any]:
            started = time.time()
            code = 0
            error_text = ""
            via = "直连"
            note = ""
            ok = False
            try:
                code = request_once(url, False, 5)
                ok = 0 < code < 500
            except Exception as error:  # noqa: BLE001
                error_text = str(error)[:80]
            if not ok:
                try:
                    code = request_once(url, True, 8)
                    if 0 < code < 500:
                        ok = True
                        via = "代理"
                        note = "直连不可用，经本机代理可访问"
                        error_text = ""
                except Exception as error:  # noqa: BLE001
                    if not error_text:
                        error_text = str(error)[:80]
            return {
                "name": name,
                "url": url,
                "ok": ok,
                "code": code,
                "ms": int((time.time() - started) * 1000),
                "via": via,
                "note": note,
                "error": error_text,
            }

        with ThreadPoolExecutor(max_workers=4) as executor:
            items = list(executor.map(lambda t: check(t[0], t[1]), targets))
        return {"success": True, "data": {"items": items}}

    # ------------------------------------------------------------------
    # 通知查询（小程序内通知）
    # ------------------------------------------------------------------

    @staticmethod
    def _format_time(value: Optional[str]) -> str:
        """
        把 outbox 的 UTC 时间转成与消息表一致的本地时间文本。

        :param value: ISO 时间字符串
        :return: 本地时间文本，解析失败时原样返回
        """
        try:
            cleaned = str(value or "").replace("Z", "+00:00")
            parsed = datetime.fromisoformat(cleaned)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone(timedelta(hours=8)))
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:  # noqa: BLE001
            return str(value or "")

    def api_notifications(
        self, payload: TokenPayload = Depends(verify_token), limit: int = 30
    ) -> Dict[str, Any]:
        """
        返回当前登录用户可见的最近通知：入库完成（全员）与本人的订阅、下载开始通知。

        :param payload: 当前登录用户令牌载荷
        :param limit: 返回条数上限
        :return: 按时间倒序排列的通知条目
        """
        username = str(payload.username or "")
        try:
            limit = max(1, min(int(limit or 30), 60))
        except (TypeError, ValueError):
            limit = 30
        items: List[Dict[str, Any]] = []
        try:
            from app.db import Engine
            from app.db.models.message import Message
            from app.db.models.outbox import OutboxMessage

            with Session(Engine) as session:
                rows = (
                    session.execute(
                        select(Message)
                        .where(Message.action == 1, Message.mtype == "整理入库")
                        .order_by(Message.reg_time.desc(), Message.id.desc())
                        .limit(limit)
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    items.append(
                        {
                            "key": f"m{row.id}",
                            "mtype": row.mtype or "",
                            "title": row.title or "",
                            "text": row.text or "",
                            "poster": row.poster or "",
                            "time": row.reg_time or "",
                        }
                    )
                outbox_rows = (
                    session.execute(
                        select(OutboxMessage)
                        .where(OutboxMessage.topic.in_(self._NOTIFICATION_TOPICS))
                        .order_by(OutboxMessage.id.desc())
                        .limit(200)
                    )
                    .scalars()
                    .all()
                )
                for row in outbox_rows:
                    message = (row.payload or {}).get("message") or {}
                    if str(message.get("username") or "") != username:
                        continue
                    items.append(
                        {
                            "key": f"o{row.id}",
                            "mtype": message.get("mtype") or "",
                            "title": message.get("title") or "",
                            "text": message.get("text") or "",
                            "poster": message.get("poster") or "",
                            "time": self._format_time(row.created_at),
                        }
                    )
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：查询通知失败：{error}")
            return {"success": False, "message": "查询通知失败"}
        items.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
        return {"success": True, "data": {"items": items[:limit]}}

    # ------------------------------------------------------------------
    # 微信订阅消息推送
    # ------------------------------------------------------------------

    @staticmethod
    def _squeeze(text: Any, limit: int = 20, fallback: str = "暂无") -> str:
        """清洗为微信 thing 字段可用文本：去空白/表情，超长截断。"""
        value = re.sub(r"\s+", " ", str(text or "")).strip()
        value = "".join(ch for ch in value if ord(ch) <= 0xFFFF)
        value = value.replace("｜", " ").replace("|", " ").strip()
        if not value:
            return fallback
        if len(value) > limit:
            value = value[: limit - 1] + "…"
        return value

    @staticmethod
    def _clean_title(title: Any) -> str:
        """从通知标题里提取片名：去掉前缀表情与「｜xxx」和年份括号。"""
        value = str(title or "").strip()
        if "｜" in value:
            value = value.rsplit("｜", 1)[-1].strip()
        value = re.sub(r"\s*[（(]\d{4}[)）]\s*$", "", value).strip()
        value = re.sub(r"\s+S\d+(E\d+)?\s*$", "", value).strip()
        return value

    def _wx_send_subscribe(self, openid: str, data: Dict[str, Any], retry: bool = True) -> Tuple[int, str]:
        """通过 Gateway 调用微信订阅消息接口（AppID / AppSecret / 模板只在 Hub，Gateway 转发）。"""
        try:
            result = self._gateway_request(
                "/api/relay/wx/subscribe/send",
                method="POST",
                payload={"uid": openid, "openid": openid, "data": data},
                timeout=12,
            )
        except Exception as error:  # noqa: BLE001
            return -1, str(error)
        if not result.get("success"):
            return -1, str(result.get("detail") or result.get("message") or "Gateway 推送失败")
        payload = result.get("data") or {}
        try:
            return int(payload.get("errcode") or 0), str(payload.get("errmsg") or "")
        except (TypeError, ValueError):
            return -1, "无效的 Gateway 响应"

    def _fetch_media_detail(self, media_source: str, media_id: str, type_name: str, cache: Dict[str, Any]) -> Tuple[List[str], float]:
        """通过本机 MP API 查询媒体详情，取主演与评分（带缓存）。"""
        key = f"{media_source}:{media_id}"
        if key in cache:
            return cache[key]
        actors: List[str] = []
        vote = 0.0
        try:
            from app.sdk.config import settings

            api_token = str(getattr(settings, "API_TOKEN", "") or "")
            url = (
                f"http://127.0.0.1:3000/api/v1/media/{urllib.parse.quote(str(media_id))}"
                f"?media_source={urllib.parse.quote(media_source)}&type_name={urllib.parse.quote(type_name or '')}"
            )
            request = urllib.request.Request(url, headers={"X-API-KEY": api_token})
            with urllib.request.urlopen(request, timeout=8) as response:  # noqa: S310
                body = json.loads(response.read().decode("utf-8"))
            data = body.get("data") or {}
            for actor in data.get("actors") or []:
                if isinstance(actor, dict) and actor.get("name"):
                    actors.append(str(actor.get("name")))
            vote = float(data.get("vote_average") or 0)
        except Exception as error:  # noqa: BLE001
            logger.debug(f"智能体授信：查询媒体详情失败（{key}）：{error}")
        result = (actors[:3], vote)
        cache[key] = result
        return result

    def _fetch_media_detail_by_title(self, title: str, year: str, cache: Dict[str, Any]) -> Tuple[List[str], float]:
        """按片名（+年份）搜索媒体并取主演与评分（用于下载开始等没有订阅记录的事件）。"""
        key = f"search:{title}:{year}"
        if key in cache:
            return cache[key]
        actors: List[str] = []
        vote = 0.0
        try:
            query = urllib.parse.quote(str(title or ""))
            body = self._mp_api("GET", f"/api/v1/media/search?title={query}&type=media&page=1&count=20", timeout=10)
            results = body.get("data") or []
            chosen = None
            for item in results:
                if not isinstance(item, dict):
                    continue
                item_title = str(item.get("title") or "")
                item_year = str(item.get("year") or "")
                if year and item_year and item_year != str(year):
                    continue
                if item_title == title or (title and (title in item_title or item_title in title)):
                    chosen = item
                    break
            if chosen is None:
                for item in results:
                    if isinstance(item, dict) and str(item.get("year") or "") == str(year) and year:
                        chosen = item
                        break
            if chosen is None and results:
                chosen = results[0] if isinstance(results[0], dict) else None
            if chosen and chosen.get("media_id"):
                fetched_actors, fetched_vote = self._fetch_media_detail(
                    str(chosen.get("media_source") or ""),
                    str(chosen.get("media_id") or ""),
                    str(chosen.get("type") or ""),
                    cache,
                )
                actors, vote = fetched_actors, fetched_vote
        except Exception as error:  # noqa: BLE001
            logger.debug(f"智能体授信：按标题搜索媒体详情失败（{title}/{year}）：{error}")
        result = (actors, vote)
        cache[key] = result
        return result

    @staticmethod
    def _parse_actors(text: str) -> List[str]:
        """从通知正文里解析演员列表/主演。"""
        value = str(text or "")
        match = re.search(r"演员列表｜([^\n]+)", value)
        if match:
            return [item.strip() for item in re.split(r"[、,，/]", match.group(1)) if item.strip()][:3]
        match = re.search(r"主演[:：]\s*([^\n]+)", value)
        if match:
            raw = match.group(1).split("[")[0]
            return [item.strip() for item in re.split(r"[/、,，]", raw) if item.strip()][:3]
        return []

    @staticmethod
    def _parse_vote(text: str) -> float:
        match = re.search(r"媒体评分｜\s*([0-9]+(?:\.[0-9]+)?)", str(text or ""))
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return 0.0
        return 0.0

    @staticmethod
    def _pick_sub(subs: List[Any], username: str, title: str) -> Optional[Any]:
        """按用户名与片名匹配最贴近的订阅记录。"""
        best = None
        best_len = 0
        for sub in subs:
            if str(getattr(sub, "username", "") or "") != username:
                continue
            name = str(getattr(sub, "name", "") or "")
            if not name:
                continue
            if name in title or title in name:
                if len(name) > best_len:
                    best = sub
                    best_len = len(name)
        return best

    def _wx_resolve_targets(self, targets: List[str], bindings: Dict[str, str]) -> List[str]:
        """把未绑定/不存在的订阅归属用户回退到已绑定的管理员，避免插件/助手创建的订阅漏推。"""
        bound: List[str] = []
        for username in targets or []:
            name = str(username or "").strip()
            if name and name in bindings and name not in bound:
                bound.append(name)
        if bound:
            return bound
        fallback: List[str] = []
        try:
            from app.db.oper.user import UserOper
            users = UserOper().list() or []
            for user in users:
                name = str(getattr(user, "name", "") or "").strip()
                if not name or name not in bindings:
                    continue
                if getattr(user, "is_superuser", False) and getattr(user, "is_active", True):
                    fallback.append(name)
        except Exception as error:  # noqa: BLE001
            logger.debug(f"智能体授信：解析管理员回退目标失败：{error}")
        if not fallback:
            # 没有可用管理员绑定（或查询失败）时，回退到任意已绑定用户
            for name in bindings:
                if name and name not in fallback:
                    fallback.append(str(name))
        if fallback and targets:
            logger.info(f"智能体授信：推送目标 {list(targets)} 未绑定微信，回退到 {fallback}")
        return fallback

    @staticmethod
    def _wx_transfer_episode_info(row: Any) -> Tuple[str, Optional[int], List[int]]:
        """返回入库事件的分组媒体键、季号和集号列表。"""
        payload = dict(getattr(row, "payload", None) or {})
        media = dict(payload.get("mediainfo") or {})
        meta = dict(payload.get("meta") or {})
        name = str(media.get("title") or "")
        year = str(media.get("year") or "")
        media_source = str(media.get("media_source") or "")
        media_id = str(media.get("media_id") or "")
        raw_season = meta.get("begin_season")
        if raw_season is None:
            raw_season = media.get("season")
        try:
            season = int(raw_season) if raw_season is not None else None
        except (TypeError, ValueError):
            season = None
        episodes: List[int] = []
        raw_episodes = meta.get("episode_list")
        if isinstance(raw_episodes, list):
            for item in raw_episodes:
                try:
                    episodes.append(int(item))
                except (TypeError, ValueError):
                    continue
        if not episodes:
            for key in ("begin_episode", "end_episode"):
                value = meta.get(key)
                if value is not None:
                    try:
                        episodes.append(int(value))
                    except (TypeError, ValueError):
                        pass
        identity = f"{media_source}:{media_id}" if media_source and media_id else f"{name}:{year}"
        group = f"{identity}|season:{season}"
        return group, season, sorted(set(episodes))

    @staticmethod
    def _wx_format_episode_label(season: Optional[int], episodes: List[int]) -> str:
        """把集号压缩为微信 thing 字段可用的 E01-E04、E06-E12 形式。"""
        nums = sorted({int(item) for item in episodes if str(item).isdigit()})
        if not nums:
            return ""
        ranges: List[Tuple[int, int]] = []
        start = prev = nums[0]
        for number in nums[1:]:
            if number == prev + 1:
                prev = number
                continue
            ranges.append((start, prev))
            start = prev = number
        ranges.append((start, prev))

        def fmt(begin: int, end: int) -> str:
            if begin == end:
                return f"E{begin:02d}"
            return f"E{begin:02d}-E{end:02d}"

        label = "、".join(fmt(begin, end) for begin, end in ranges)
        if season is not None and season > 0:
            label = f"S{season:02d} {label}"
        return label

    def _wx_merge_transfer_entries(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把同一媒体同一季的多个入库事件合并成一条订阅消息数据。"""
        data = json.loads(json.dumps(entries[-1].get("data") or {}, ensure_ascii=False))
        seasons = {entry.get("season") for entry in entries if entry.get("season") is not None}
        season = next(iter(seasons)) if len(seasons) == 1 else None
        episodes: List[int] = []
        for entry in entries:
            for ep in entry.get("episodes") or []:
                try:
                    episodes.append(int(ep))
                except (TypeError, ValueError):
                    continue
        label = self._wx_format_episode_label(season, sorted(set(episodes)))
        text = "入库完成" + (f" {label}" if label else "")
        if len(text) > 20 and label:
            label = self._wx_format_episode_label(None, sorted(set(episodes)))
            text = "入库完成" + (f" {label}" if label else "")
        data.setdefault("thing5", {"value": "入库完成"})
        data["thing5"]["value"] = self._squeeze(text)
        data["time6"] = {
            "value": datetime.now(timezone(timedelta(hours=8))).strftime("%Y年%m月%d日 %H:%M")
        }
        return data

    def _build_push_message(self, row: Any, subs: List[Any], detail_cache: Dict[str, Any]) -> Tuple[str, List[str], Dict[str, Any]]:
        """把一条 outbox 事件转成推送的 remark、目标用户与模板数据。"""
        topic = str(getattr(row, "topic", "") or "")
        payload = dict(getattr(row, "payload", None) or {})
        remark = ""
        targets: List[str] = []
        name = ""
        actors: List[str] = []
        vote = 0.0
        if topic == "transfer.completed":
            remark = "入库完成"
            media = dict(payload.get("mediainfo") or {})
            name = str(media.get("title") or "")
            try:
                vote = float(media.get("vote_average") or 0)
            except (TypeError, ValueError):
                vote = 0.0
            for actor in media.get("actors") or []:
                if isinstance(actor, dict) and actor.get("name"):
                    actors.append(str(actor.get("name")))
                elif isinstance(actor, str) and actor:
                    actors.append(actor)
            actors = actors[:3]
            media_source = str(media.get("media_source") or "")
            media_id = str(media.get("media_id") or "")
            for sub in subs:
                same_media = (
                    media_id
                    and str(getattr(sub, "media_id", "") or "") == media_id
                    and str(getattr(sub, "media_source", "") or "") == media_source
                )
                if same_media or (name and str(getattr(sub, "name", "") or "") == name):
                    owner = str(getattr(sub, "username", "") or "")
                    if owner and owner not in targets:
                        targets.append(owner)
            if not name:
                for item in payload.get("file_list") or []:
                    if isinstance(item, dict) and item.get("name"):
                        name = str(item.get("name"))
                        break
        else:
            message = dict(payload.get("message") or {})
            if topic == "subscribe.added.notification":
                remark = "订阅成功"
            elif topic == "subscribe.complete.notification":
                remark = "订阅达成"
            else:
                remark = "开始下载"
            username = str(message.get("username") or "")
            raw_title = str(message.get("title") or "")
            year_match = re.search(r"[（(](\d{4})[)）]", raw_title)
            title_year = year_match.group(1) if year_match else ""
            title = self._clean_title(raw_title)
            text = str(message.get("text") or "")
            sub = self._pick_sub(subs, username, title) if username else None
            if sub is not None:
                name = str(getattr(sub, "name", "") or title)
                try:
                    vote = float(getattr(sub, "vote", 0) or 0)
                except (TypeError, ValueError):
                    vote = 0.0
                media_source = str(getattr(sub, "media_source", "") or "")
                media_id = str(getattr(sub, "media_id", "") or "")
                type_name = str(getattr(sub, "type", "") or "")
                if media_source and media_id:
                    fetched_actors, fetched_vote = self._fetch_media_detail(media_source, media_id, type_name, detail_cache)
                    if fetched_actors:
                        actors = fetched_actors
                    if not vote and fetched_vote:
                        vote = fetched_vote
            if not name:
                name = title
            if not actors:
                actors = self._parse_actors(text)
            if not vote:
                vote = self._parse_vote(text)
            if (not actors or not vote) and name:
                fetched_actors, fetched_vote = self._fetch_media_detail_by_title(name, title_year, detail_cache)
                if not actors and fetched_actors:
                    actors = fetched_actors
                if not vote and fetched_vote:
                    vote = fetched_vote
            targets = [username] if username else []
        vote_text = f"{vote:.1f}" if vote > 0 else "N/A"
        now_text = datetime.now(timezone(timedelta(hours=8))).strftime("%Y年%m月%d日 %H:%M")
        data = {
            "thing1": {"value": self._squeeze(name)},
            "thing2": {"value": self._squeeze("、".join(actors[:3]), 20)},
            "character_string4": {"value": vote_text},
            "time6": {"value": now_text},
            "thing5": {"value": remark},
        }
        return remark, targets, data

    def wx_push_pending(self) -> None:
        """后台服务：扫描 outbox 新事件，向已绑定微信的用户推送订阅消息。"""
        if not (self._enabled and self._wx_config_ready()):
            return
        bindings = self._wx_bindings()
        if not bindings:
            return
        try:
            from app.db import Engine
            from app.db.models.outbox import OutboxMessage
            from app.db.models.subscribe import Subscribe

            with Session(Engine) as session:
                cursor = int(self.get_data(self._DATA_CURSOR) or 0)
                if not cursor:
                    max_id = session.execute(select(func.max(OutboxMessage.id))).scalar() or 0
                    self.save_data(self._DATA_CURSOR, int(max_id))
                    logger.info(f"智能体授信：微信推送游标初始化为 {max_id}")
                    return
                rows = (
                    session.execute(
                        select(OutboxMessage)
                        .where(
                            OutboxMessage.id > cursor,
                            OutboxMessage.topic.in_(self._PUSH_TOPICS),
                        )
                        .order_by(OutboxMessage.id.asc())
                        .limit(30)
                    )
                    .scalars()
                    .all()
                )
                subs = list(session.execute(select(Subscribe)).scalars().all()) if rows else []
            quotas = self._wx_quotas()
            buffer = self.get_data(self._DATA_TRANSFER_BUFFER) or []
            if not isinstance(buffer, list):
                buffer = []
            detail_cache: Dict[str, Any] = {}
            last_id = cursor

            def deliver(remark: str, targets: List[str], data: Dict[str, Any]) -> bool:
                delivered = True
                for username in targets:
                    openid = bindings.get(username)
                    if not openid:
                        continue
                    if quotas.get(username, 0) <= 0:
                        synced = self._wx_sync_quota(username)
                        if synced is not None:
                            quotas[username] = synced
                    if quotas.get(username, 0) <= 0:
                        logger.debug(f"智能体授信：用户 {username} 无订阅消息额度，保留待补发 {remark}")
                        delivered = False
                        continue
                    code, errmsg = self._wx_send_subscribe(openid, data)
                    if code == 0:
                        quotas[username] = max(0, quotas.get(username, 0) - 1)
                        logger.info(f"智能体授信：已向 {username} 推送微信订阅消息（{remark}），剩余 {quotas[username]} 条")
                    elif code == 43101:
                        quotas[username] = 0
                        logger.warning(f"智能体授信：{username} 的订阅消息额度已用尽（43101）")
                    else:
                        logger.error(f"智能体授信：推送微信订阅消息失败（{username} / {remark}）：{code} {errmsg}")
                        delivered = False
                return delivered

            for row in rows:
                last_id = int(row.id)
                try:
                    remark, targets, data = self._build_push_message(row, subs, detail_cache)
                except Exception as error:  # noqa: BLE001
                    logger.error(f"智能体授信：解析推送事件失败（id={row.id}）：{error}")
                    continue
                targets = self._wx_resolve_targets(targets, bindings)
                if not targets:
                    continue
                if str(getattr(row, "topic", "") or "") == "transfer.completed":
                    group_key, season, episodes = self._wx_transfer_episode_info(row)
                    group_key = f"{group_key}|targets:{','.join(sorted(targets))}"
                    buffer.append(
                        {
                            "id": int(row.id),
                            "ts": time.time(),
                            "group": group_key,
                            "remark": remark,
                            "targets": targets,
                            "data": data,
                            "season": season,
                            "episodes": episodes,
                        }
                    )
                    continue
                deliver(remark, targets, data)

            if buffer:
                now = time.time()
                grouped: Dict[str, List[Dict[str, Any]]] = {}
                for entry in buffer:
                    if not isinstance(entry, dict):
                        continue
                    grouped.setdefault(str(entry.get("group") or ""), []).append(entry)
                remaining: List[Dict[str, Any]] = []
                for entries in grouped.values():
                    timestamps = [float(entry.get("ts") or 0) for entry in entries]
                    last_ts = max(timestamps)
                    first_ts = min(timestamps)
                    # 单条入库在静默 3 分钟后尽快推；连续入库最长 15 分钟汇总一次，
                    # 避免每 3 分钟消耗一条微信订阅消息额度。额度为 0 时保留缓冲，补充后再补发。
                    due = (
                        now - last_ts >= self._WX_TRANSFER_DELAY
                        or now - first_ts >= self._WX_TRANSFER_MAX_DELAY
                        or (len(entries) == 1 and now - first_ts >= self._WX_TRANSFER_DELAY)
                    )
                    if due:
                        targets = entries[-1].get("targets") or []
                        merged = self._wx_merge_transfer_entries(entries)
                        if not deliver("入库完成", list(targets), merged):
                            remaining.extend(entries)
                    else:
                        remaining.extend(entries)
                self.save_data(self._DATA_TRANSFER_BUFFER, remaining)
            self.save_data(self._DATA_QUOTA, quotas)
            self.save_data(self._DATA_CURSOR, last_id)
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：微信推送服务异常：{error}")

    # ------------------------------------------------------------------
    # 表单与详情页
    # ------------------------------------------------------------------

    @staticmethod
    def _user_items() -> List[Dict[str, str]]:
        """读取 MoviePilot 本地用户并构造表单选项。"""
        try:
            from app.db.oper.user import UserOper

            users = UserOper().list() or []
        except Exception as error:  # noqa: BLE001
            logger.error(f"智能体授信：读取用户列表失败：{error}")
            return []
        items: List[Dict[str, str]] = []
        for user in users:
            if getattr(user, "account_type", "local") != "local":
                continue
            tag = "管理员" if getattr(user, "is_superuser", False) else "普通用户"
            items.append({"title": f"{user.name}（{tag}）", "value": str(user.name)})
        return items

