"""网关地址自动识别。

用户只需填写域名（例如 ``relay.example.com`` 或 ``https://relay.example.com``），
插件会探测该域名下的健康检查接口，判断它是：

- 独立网关（独立部署的 Relay Gateway）：``/api/relay/healthz``
- 插件版网关（网关版插件内置的 Relay Gateway）：``/api/v1/plugin/AgentTrustRelay/api/relay/healthz``

返回对应的 HTTP API 根地址与 WebSocket 连接地址，供连接器和微信能力请求复用。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Tuple

PLUGIN_IDS = ("AgentTrustRelay", "AgentTrustRelayStd")


def split_gateway_input(raw: str) -> Tuple[str, str, str, str]:
    """把用户输入规范化为 (http origin, ws scheme, path, host)。

    允许只填域名；没有协议时默认使用 https/wss。也会兼容旧配置里的完整
    WebSocket 地址（如 ``wss://relay.example.com/api/relay/connector/ws``）。
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("网关地址不能为空")
    if "://" not in text:
        text = "https://" + text
    parsed = urllib.parse.urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https", "ws", "wss") or not parsed.netloc:
        raise ValueError("网关地址格式不正确，请填写域名，例如 relay.example.com")
    if scheme in ("https", "wss"):
        http_scheme, ws_scheme = "https", "wss"
    else:
        http_scheme, ws_scheme = "http", "ws"
    origin = f"{http_scheme}://{parsed.netloc}"
    path = (parsed.path or "").rstrip("/")
    return origin, ws_scheme, path, parsed.netloc


def _probe_health(url: str, timeout: float) -> bool:
    """请求 healthz 接口，HTTP 200 且 JSON 中 ok 为真（或未显式 false）视为可用。"""
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "AgentTrustRelay/1.0", "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:  # noqa: S310
            if getattr(response, "status", 200) != 200:
                return False
            raw = response.read(4096)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return True
        if isinstance(data, dict):
            return bool(data.get("ok", True))
        return True
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return False


def detect_gateway_settings(raw: str, timeout: float = 3.0) -> Dict[str, Any]:
    """识别网关类型并返回 ``mode/api_base/ws_url/detected/input``。"""
    origin, ws_scheme, path, host = split_gateway_input(raw)
    input_text = str(raw or "").strip()

    # 已包含明确路径时直接按路径判断，避免多一次探测；仍会探测确认（失败则按路径回退）。
    explicit_plugin_id = ""
    if "/api/v1/plugin/" in path:
        rest = path.split("/api/v1/plugin/", 1)[1]
        explicit_plugin_id = rest.split("/", 1)[0]
    if explicit_plugin_id:
        base = f"{origin}/api/v1/plugin/{explicit_plugin_id}"
        return {
            "input": input_text,
            "mode": "plugin",
            "api_base": base,
            "ws_url": f"{ws_scheme}://{host}/api/v1/plugin/{explicit_plugin_id}/api/relay/connector/ws",
            "detected": _probe_health(base + "/api/relay/healthz", timeout),
        }
    if "/api/relay" in path:
        return {
            "input": input_text,
            "mode": "standalone",
            "api_base": origin,
            "ws_url": f"{ws_scheme}://{host}/api/relay/connector/ws",
            "detected": True,
        }

    # 只填了域名：先探测独立网关，再探测插件版网关。
    if _probe_health(origin + "/api/relay/healthz", timeout):
        return {
            "input": input_text,
            "mode": "standalone",
            "api_base": origin,
            "ws_url": f"{ws_scheme}://{host}/api/relay/connector/ws",
            "detected": True,
        }
    for plugin_id in PLUGIN_IDS:
        base = f"{origin}/api/v1/plugin/{plugin_id}"
        if _probe_health(base + "/api/relay/healthz", timeout):
            return {
                "input": input_text,
                "mode": "plugin",
                "api_base": base,
                "ws_url": f"{ws_scheme}://{host}/api/v1/plugin/{plugin_id}/api/relay/connector/ws",
                "detected": True,
            }

    # 都探测不到时先按独立网关处理，连接器会持续重试，页面会显示连接错误。
    return {
        "input": input_text,
        "mode": "standalone",
        "api_base": origin,
        "ws_url": f"{ws_scheme}://{host}/api/relay/connector/ws",
        "detected": False,
    }
