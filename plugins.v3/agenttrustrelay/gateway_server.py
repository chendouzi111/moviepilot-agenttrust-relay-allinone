#!/usr/bin/env python3
"""全能版内嵌 Relay Gateway 启动器（由 AgentTrustRelay 插件以子进程方式拉起）。"""
import os
import sys

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(PKG_DIR, "vendor")
if VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)
if PKG_DIR not in sys.path:
    sys.path.insert(0, PKG_DIR)

import uvicorn  # noqa: E402

import gateway_app  # noqa: E402


def main() -> None:
    host = os.environ.get("RELAY_EMBEDDED_HOST", "127.0.0.1")
    port = int(os.environ.get("RELAY_EMBEDDED_PORT", "18778"))
    uvicorn.run(gateway_app.app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
