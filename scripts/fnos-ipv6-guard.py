#!/usr/bin/python3
"""清理 fnOS 上网卡残留的旧前缀 IPv6 地址，并更新 DDNS 插件使用的宿主 IPv6 文件。

背景：运营商更换 IPv6 前缀后，Linux 可能继续保留旧前缀的 dynamic /128 地址，
且策略路由仍把它选为默认源地址，导致 IPv6 出站不可用。本脚本只删除
“带 dynamic 标记且前缀不在当前 RA 路由中”的 global 地址，不会删除静态地址
或当前 RA 前缀内的地址。
"""
import ipaddress
import os
import subprocess
import sys

IFACE = os.environ.get("IPV6_GUARD_IFACE", "enp2s0-ovs")
OUT_FILE = os.environ.get(
    "IPV6_GUARD_FILE",
    "/vol1/1000/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt",
)
DRY_RUN = "--dry-run" in sys.argv


def run(*args):
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return ""


def main():
    # 当前 RA 下发的前缀（排除 default 和 fe80）
    prefixes = []
    for line in run("ip", "-6", "route", "show", "dev", IFACE, "proto", "ra").splitlines():
        parts = line.split()
        if not parts or parts[0] == "default":
            continue
        try:
            net = ipaddress.ip_network(parts[0], strict=False)
        except ValueError:
            continue
        if net.is_global:
            prefixes.append(net)

    addrs = []
    for line in run("ip", "-6", "-o", "addr", "show", "dev", IFACE, "scope", "global").splitlines():
        parts = line.split()
        if "inet6" not in parts:
            continue
        idx = parts.index("inet6")
        cidr = parts[idx + 1]
        flags = " ".join(parts[idx + 2 :])
        try:
            ip = ipaddress.ip_interface(cidr).ip
        except ValueError:
            continue
        addrs.append((ip, cidr, flags))

    removed = []
    if prefixes:
        for ip, cidr, flags in addrs:
            if "dynamic" in flags and not any(ip in p for p in prefixes):
                removed.append(cidr)
                if not DRY_RUN:
                    subprocess.run(["ip", "-6", "addr", "del", cidr, "dev", IFACE], check=False)

    # 优先直接选择“落在当前 RA 前缀内”的地址；这样即使旧前缀地址还没到期，
    # 也能拿到新前缀地址，不必等旧地址过期或先删掉旧地址。
    current_candidates = [
        str(ip)
        for ip, _cidr, _flags in addrs
        if any(ip in p for p in prefixes)
    ]

    # 清理后再获取内核实际选择的源地址，作为没有 RA 匹配时的兜底
    src = ""
    route_line = run("ip", "-6", "route", "get", "2400:3200::1")
    if " src " in route_line:
        src = route_line.split(" src ", 1)[1].split()[0]
    if current_candidates:
        src = current_candidates[0]
    elif not src:
        for ip, _cidr, _flags in addrs:
            if any(ip in p for p in prefixes):
                src = str(ip)
                break

    written = ""
    if src:
        try:
            addr = ipaddress.ip_address(src)
            if addr.is_global and not addr.is_private:
                current = ""
                try:
                    with open(OUT_FILE, "r", encoding="utf-8") as f:
                        current = f.read().strip()
                except OSError:
                    pass
                if current != src and not DRY_RUN:
                    tmp = OUT_FILE + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(src + "\n")
                    os.replace(tmp, OUT_FILE)
                written = src
        except ValueError:
            pass

    print(f"iface={IFACE} ra_prefixes={','.join(str(p) for p in prefixes) or '-'} removed={','.join(removed) or '-'} src={src or '-'} file={written or 'unchanged'}")


if __name__ == "__main__":
    main()
