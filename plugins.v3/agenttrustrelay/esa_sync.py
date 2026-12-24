"""阿里云 ESA 自动配置：DDNS 记录、回源规则和安全同步。"""
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
import uuid


class AliyunESAError(Exception):
    pass


class AliyunESA:
    ENDPOINT = "https://esa.cn-hangzhou.aliyuncs.com/"

    def __init__(self, access_key_id: str, access_key_secret: str):
        if not access_key_id or not access_key_secret:
            raise AliyunESAError("阿里云 AccessKey 未配置")
        self.ak = access_key_id
        self.sk = access_key_secret

    @staticmethod
    def _pe(value) -> str:
        return urllib.parse.quote(str(value), safe="~")

    def rpc(self, action: str, params: dict = None, version: str = "2024-09-10", method: str = "POST") -> dict:
        p = {
            "Format": "JSON",
            "Version": version,
            "AccessKeyId": self.ak,
            "SignatureMethod": "HMAC-SHA1",
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "SignatureVersion": "1.0",
            "SignatureNonce": str(uuid.uuid4()),
            "Action": action,
        }
        for k, v in (params or {}).items():
            if v is not None:
                if isinstance(v, bool):
                    v = "true" if v else "false"
                p[k] = v
        canon = "&".join("%s=%s" % (self._pe(k), self._pe(p[k])) for k in sorted(p))
        string_to_sign = "GET" if method == "GET" else "POST"
        sts = string_to_sign + "&%2F&" + self._pe(canon)
        sig = base64.b64encode(hmac.new((self.sk + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()
        p["Signature"] = sig
        data = urllib.parse.urlencode(p).encode()
        req = urllib.request.Request(self.ENDPOINT + "?" + data.decode(), method="GET") if method == "GET" else urllib.request.Request(
            self.ENDPOINT, data=data, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except Exception as error:
            raise AliyunESAError(f"ESA API 请求失败：{error}")
        try:
            result = json.loads(body)
        except Exception:
            raise AliyunESAError("ESA API 返回非 JSON")
        if isinstance(result, dict) and result.get("Code") and not result.get("RequestId"):
            raise AliyunESAError(str(result.get("Message") or result.get("Code")))
        return result

    def find_site(self, domain: str) -> dict:
        sites = self.rpc("ListSites", {"PageNumber": 1, "PageSize": 100}, method="GET").get("Sites", [])
        labels = domain.strip(".").split(".")
        candidates = [".".join(labels[i:]) for i in range(len(labels) - 1)]
        by_name = {str(s.get("SiteName", "")).lower(): s for s in sites}
        for cand in sorted(candidates, key=len, reverse=True):
            if cand.lower() in by_name:
                return by_name[cand.lower()]
        raise AliyunESAError(f"阿里云 ESA 中未找到域名 {domain} 对应的站点，请先在 ESA 接入根域名")

    def ensure_record(self, site_id: str, name: str, ipv6: str) -> str:
        records = self.rpc("ListRecords", {"SiteId": site_id}, method="GET").get("Records", [])
        target = None
        for r in records:
            if str(r.get("RecordName", "")).lower() == name.lower():
                target = r
                break
        if target:
            cur = (target.get("Data") or {}).get("Value")
            if cur == ipv6:
                return "unchanged"
            self.rpc(
                "UpdateRecord",
                {
                    "SiteId": site_id,
                    "RecordId": str(target.get("RecordId")),
                    "RecordName": name,
                    "Type": "A/AAAA",
                    "Proxied": "true",
                    "Ttl": "1",
                    "BizName": "api" if name.startswith("mp.") else "web",
                    "Data": json.dumps({"Value": ipv6}, separators=(",", ":")),
                },
                method="POST",
            )
            return "updated"
        self.rpc(
            "CreateRecord",
            {
                "SiteId": site_id,
                "RecordName": name,
                "Type": "A/AAAA",
                "Proxied": "true",
                "Ttl": "1",
                "BizName": "api" if name.startswith("mp.") else "web",
                "Data": json.dumps({"Value": ipv6}, separators=(",", ":")),
            },
            method="POST",
        )
        return "created"

    def ensure_origin(self, site_id: str, origin_domain: str, ddns_domain: str, port: int) -> str:
        rules = self.rpc("ListOriginRules", {"SiteId": site_id}, method="GET").get("Configs", [])
        target = None
        for r in rules:
            if origin_domain in str(r.get("Rule", "")):
                target = r
                break
        params = {
            "SiteId": site_id,
            "RuleName": "allinone-origin",
            "Rule": f'http.host eq "{origin_domain}"',
            "OriginScheme": "http",
            "OriginHost": ddns_domain,
            "OriginHttpPort": str(port),
            "RuleEnable": "on",
        }
        if target:
            params["ConfigId"] = str(target.get("ConfigId"))
            if str(target.get("OriginHost")) == ddns_domain and str(target.get("OriginHttpPort")) == str(port) and str(target.get("OriginScheme")) == "http":
                return "unchanged"
            self.rpc("UpdateOriginRule", params, method="POST")
            return "updated"
        self.rpc("CreateOriginRule", params, method="POST")
        return "created"

    def sync(self, ipv6: str, ddns_domain: str, origin_domain: str, origin_port: int = 3000) -> dict:
        site = self.find_site(ddns_domain or origin_domain)
        site_id = str(site.get("SiteId"))
        site_name = str(site.get("SiteName"))
        # 确保 ddns 记录与回源域名记录都指向当前 IPv6
        result = {"site_id": site_id, "site_name": site_name, "ipv6": ipv6}
        result["ddns_record"] = self.ensure_record(site_id, ddns_domain, ipv6)
        if origin_domain and origin_domain.lower() != ddns_domain.lower():
            result["origin_record"] = self.ensure_record(site_id, origin_domain, ipv6)
        result["origin_rule"] = self.ensure_origin(site_id, origin_domain, ddns_domain, origin_port)
        return result
