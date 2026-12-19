import asyncio
import base64
import copy
import hashlib
import heapq
import hmac
import json
import ipaddress
import os
import re
import secrets
import sqlite3
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import traceback
import unicodedata
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import psutil
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from scapy.all import IP, TCP, UDP, IPv6, AsyncSniffer, conf
from server.controllers.navigation import navigation_router

from server.services.notifications import (
    DEFAULT_NOTIFY_BODY_TEMPLATE,
    DEFAULT_NOTIFY_TITLE_TEMPLATE,
    LEGACY_NOTIFY_BODY_TEMPLATE,
    sanitize_http_url,
    send_notification_alert as dispatch_notification_alert,
)
from server.services.ai import (
    AIServiceError,
    chat_completion,
    chat_completion_stream,
    clean_base_url,
    default_ai_settings,
    list_models,
    normalize_ai_settings,
    public_ai_settings,
)
from server.services import ops_agent
from server.services.system_status import system_status
from server.services.protection_state import durable_states, release_legacy_restart_limits, restore_states
from server.services.container_targets import new_state, prepare_group_states, row_protection_state, rule_matches_row, state_for_target, target_state_key
from server.services.docker_icons import get_docker_icon, list_docker_icons, match_docker_icon
from server.services.config_assistant import (
    ProposalStore,
    configuration_schema,
    parse_configuration_response,
    validate_configuration_changes,
    merge_configuration_collection,
)
from server.services.go_collector_client import (
    wait_for_probe as go_wait_for_probe,
    snapshot as go_snapshot,
    processes as go_processes,
    process_totals as go_process_totals,
    connections as go_connections,
    diagnostics as go_diagnostics,
    stage_start as go_stage_start,
    stage_stop as go_stage_stop,
    stage_resume as go_stage_resume,
    stage_reset as go_stage_reset,
)


APP_NAME = "NAS Traffic Lens"
AI_CONFIGURATION_PROPOSALS = ProposalStore()
MAX_AI_CONTEXT_CHARS = 120000
MAX_AI_HISTORY_MESSAGES = 100
MAX_AI_HISTORY_CONTENT_CHARS = 200000
MAX_ALERT_EVIDENCE_JSON_CHARS = 65536
MAX_ALERT_QUERY_LIMIT = 200
MAX_CONFIGURATION_AUDIT_JSON_CHARS = 16000
TRANSFER_UNITS = {
    "B": 1,
    "MB": 1024 * 1024,
    "GB": 1024 * 1024 * 1024,
    "MB/s": 1024 * 1024,
    "GB/s": 1024 * 1024 * 1024,
}


def configuration_audit_value(value):
    """Return a bounded audit summary without persisting arbitrary values."""
    if isinstance(value, str):
        return {"type": "string", "length": len(value)}
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return {"type": "array", "items": len(value)}
    if isinstance(value, dict):
        return {"type": "object", "keys": sorted(str(key)[:40] for key in value.keys())[:40]}
    return {"type": type(value).__name__}


def sanitize_configuration_audit(changes) -> list:
    if not isinstance(changes, list):
        return []
    sanitized = []
    for change in changes[:50]:
        if not isinstance(change, dict):
            continue
        sanitized.append(
            {
                "path": str(change.get("path") or "")[:160],
                "old": configuration_audit_value(change.get("old", change.get("oldValue"))),
                "new": configuration_audit_value(change.get("new", change.get("newValue"))),
            }
        )
    return sanitized


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def threshold_to_bytes(value: float, unit: str) -> int:
    factor = TRANSFER_UNITS.get(str(unit or "B"), 1)
    return max(0, int(float(value or 0) * factor))


def format_threshold(value: int, metric: str) -> dict:
    amount = max(0, int(value or 0))
    metric_name = str(metric or "")
    if not (metric_name.endswith("_bps") or metric_name.endswith("_bytes")):
        return {"value": amount, "unit": "", "bytes": amount, "label": str(amount)}
    suffix = "/s" if metric_name.endswith("_bps") else ""
    unit = f"GB{suffix}" if amount >= 1024**3 else f"MB{suffix}"
    factor = TRANSFER_UNITS[unit]
    number = amount / factor if factor else 0
    display = int(number) if number.is_integer() else round(number, 2)
    return {"value": display, "unit": unit, "bytes": amount, "label": f"{display:g} {unit}"}


def env_transfer_bytes(byte_name: str, readable_name: str, readable_unit: str) -> int:
    raw_bytes = os.getenv(byte_name)
    if raw_bytes is not None:
        try:
            return max(0, int(raw_bytes))
        except ValueError:
            return 0
    raw_readable = os.getenv(readable_name)
    if raw_readable is None:
        return 0
    try:
        return threshold_to_bytes(float(raw_readable), readable_unit)
    except ValueError:
        return 0


def load_app_version() -> str:
    version_file = Path(os.getenv("APP_VERSION_FILE", Path(__file__).resolve().parents[1] / "VERSION"))
    try:
        value = version_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    return "dev"


APP_VERSION = load_app_version()
APP_PORT = int(os.getenv("APP_PORT", "8088"))
DEFAULT_SAMPLE_SECONDS = float(os.getenv("SAMPLE_SECONDS", "1"))
DEFAULT_RETENTION_SECONDS = int(os.getenv("RETENTION_SECONDS", "3600"))
DEFAULT_CONNECTION_ACTIVE_SECONDS = int(os.getenv("CONNECTION_ACTIVE_SECONDS", "120"))
DEFAULT_CONNECTION_RETENTION_SECONDS = int(os.getenv("CONNECTION_RETENTION_SECONDS", "900"))
CONNECTION_COUNT_SOURCE = os.getenv("CONNECTION_COUNT_SOURCE", "conntrack").strip().lower()
DEFAULT_AUTO_START_STAGE = env_bool("AUTO_START_STAGE", True)
DEFAULT_ENABLE_DOCKER_DISCOVERY = env_bool("ENABLE_DOCKER_DISCOVERY", True)
MIN_CONNTRACK_REFRESH_SECONDS = int(os.getenv("MIN_CONNTRACK_REFRESH_SECONDS", "15"))
DEFAULT_CONNTRACK_REFRESH_SECONDS = max(MIN_CONNTRACK_REFRESH_SECONDS, int(os.getenv("CONNTRACK_REFRESH_SECONDS", "30")))
DOCKER_WEB_PROBE_TTL_SECONDS = int(os.getenv("DOCKER_WEB_PROBE_TTL_SECONDS", "86400"))
DOCKER_WEB_PROBE_TIMEOUT = float(os.getenv("DOCKER_WEB_PROBE_TIMEOUT", "1.0"))
DOCKER_LIST_CACHE_SECONDS = float(os.getenv("DOCKER_LIST_CACHE_SECONDS", "20"))
DOCKER_STATS_CACHE_SECONDS = float(os.getenv("DOCKER_STATS_CACHE_SECONDS", "5"))
DOCKER_API_MAX_BYTES = int(os.getenv("DOCKER_API_MAX_BYTES", str(2 * 1024 * 1024)))
ENABLE_PACKET_CAPTURE = os.getenv("ENABLE_PACKET_CAPTURE", "true").strip().lower() in {"1", "true", "yes", "on"}
COLLECTOR_MODE = os.getenv("COLLECTOR_MODE", "auto").strip().lower()
COLLECTOR_PROFILE = os.getenv("COLLECTOR_PROFILE", "balanced").strip().lower()
GO_COLLECTOR_ENABLED = os.getenv("GO_COLLECTOR_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
CAPTURE_MAX_EVENTS_PER_SECOND = int(os.getenv("CAPTURE_MAX_EVENTS_PER_SECOND", "2000"))
CAPTURE_SAMPLE_RATE = int(os.getenv("CAPTURE_SAMPLE_RATE", "1"))
CAPTURE_DYNAMIC_SAMPLE = os.getenv("CAPTURE_DYNAMIC_SAMPLE", "true").strip().lower() in {"1", "true", "yes", "on"}
CAPTURE_MAX_SAMPLE_RATE = int(os.getenv("CAPTURE_MAX_SAMPLE_RATE", "50"))
CAPTURE_HOT_TRIM_SECONDS = float(os.getenv("CAPTURE_HOT_TRIM_SECONDS", "1.0"))
CAPTURE_TRIM_INTERVAL_PACKETS = int(os.getenv("CAPTURE_TRIM_INTERVAL_PACKETS", "500"))
ENABLE_SYSTEM_TRAFFIC_CALIBRATION = os.getenv("ENABLE_SYSTEM_TRAFFIC_CALIBRATION", "true").strip().lower() in {"1", "true", "yes", "on"}
SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD = float(os.getenv("SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD", "1.25"))
SYSTEM_TRAFFIC_CALIBRATION_MIN_BYTES = int(os.getenv("SYSTEM_TRAFFIC_CALIBRATION_MIN_BYTES", "262144"))
SYSTEM_TRAFFIC_CALIBRATION_MAX_FACTOR = float(os.getenv("SYSTEM_TRAFFIC_CALIBRATION_MAX_FACTOR", "20"))
SYSTEM_TRAFFIC_CALIBRATION_ASSUME_WAN = os.getenv("SYSTEM_TRAFFIC_CALIBRATION_ASSUME_WAN", "false").strip().lower() in {"1", "true", "yes", "on"}
CONNTRACK_COUNT_MODE = os.getenv("CONNTRACK_COUNT_MODE", "active").strip().lower()
CONNTRACK_TCP_STATES = {
    item.strip().upper()
    for item in os.getenv("CONNTRACK_TCP_STATES", "ESTABLISHED").split(",")
    if item.strip()
}
CONNTRACK_UDP_REQUIRE_ASSURED = os.getenv("CONNTRACK_UDP_REQUIRE_ASSURED", "true").strip().lower() in {"1", "true", "yes", "on"}
CONNTRACK_INCLUDE_UNREPLIED = os.getenv("CONNTRACK_INCLUDE_UNREPLIED", "false").strip().lower() in {"1", "true", "yes", "on"}
CONNTRACK_MIN_TIMEOUT_SECONDS = int(os.getenv("CONNTRACK_MIN_TIMEOUT_SECONDS", "3"))
CONNTRACK_MAX_LINES = int(os.getenv("CONNTRACK_MAX_LINES", "30000"))
CONNTRACK_SCAN_SECONDS = float(os.getenv("CONNTRACK_SCAN_SECONDS", "1.0"))
CONNTRACK_CONNECTION_MAX_LINES = int(os.getenv("CONNTRACK_CONNECTION_MAX_LINES", str(CONNTRACK_MAX_LINES)))
CONNTRACK_CONNECTION_SCAN_SECONDS = float(os.getenv("CONNTRACK_CONNECTION_SCAN_SECONDS", "1.5"))
SOCKET_TCP_STATES = {
    item.strip().upper()
    for item in os.getenv("SOCKET_TCP_STATES", "ESTABLISHED").split(",")
    if item.strip()
}
SOCKET_REFRESH_SECONDS = int(os.getenv("SOCKET_REFRESH_SECONDS", "60"))
PROC_SCAN_TIMEOUT_SECONDS = float(os.getenv("PROC_SCAN_TIMEOUT_SECONDS", "1.0"))
MAX_PROC_FD_LINKS = int(os.getenv("MAX_PROC_FD_LINKS", "60000"))
MAX_PROC_NET_LINES = int(os.getenv("MAX_PROC_NET_LINES", "60000"))
INTERFACE_REFRESH_SECONDS = int(os.getenv("INTERFACE_REFRESH_SECONDS", "30"))
DEFAULT_PERSIST_INTERVAL_SECONDS = int(os.getenv("PERSIST_INTERVAL_SECONDS", "60"))
DEFAULT_HISTORY_RETENTION_DAYS = int(os.getenv("HISTORY_RETENTION_DAYS", "400"))
PROCESS_RECENT_SECONDS = int(os.getenv("PROCESS_RECENT_SECONDS", "180"))
MAX_RATE_HISTORY_POINTS = int(os.getenv("MAX_RATE_HISTORY_POINTS", "180"))
MAX_CONNECTION_TRACKED = int(os.getenv("MAX_CONNECTION_TRACKED", "10000"))
MAX_PROCESS_TRACKED = int(os.getenv("MAX_PROCESS_TRACKED", "2048"))
MAX_PORT_TRACKED = int(os.getenv("MAX_PORT_TRACKED", "4096"))
MAX_DOCKER_CACHE_ENTRIES = int(os.getenv("MAX_DOCKER_CACHE_ENTRIES", "512"))
MAX_DOCKER_ICON_DATA_CHARS = int(os.getenv("MAX_DOCKER_ICON_DATA_CHARS", str(2 * 1024 * 1024)))
SAMPLE_SECONDS = DEFAULT_SAMPLE_SECONDS
RETENTION_SECONDS = DEFAULT_RETENTION_SECONDS
CONNECTION_ACTIVE_SECONDS = DEFAULT_CONNECTION_ACTIVE_SECONDS
CONNECTION_RETENTION_SECONDS = DEFAULT_CONNECTION_RETENTION_SECONDS
AUTO_START_STAGE = DEFAULT_AUTO_START_STAGE
CONNTRACK_REFRESH_SECONDS = DEFAULT_CONNTRACK_REFRESH_SECONDS
PERSIST_INTERVAL_SECONDS = DEFAULT_PERSIST_INTERVAL_SECONDS
HISTORY_RETENTION_DAYS = DEFAULT_HISTORY_RETENTION_DAYS
FRONTEND_DIR = Path(os.getenv("FRONTEND_DIR", Path(__file__).resolve().parents[1] / "front-end"))
DB_PATH = Path(os.getenv("DB_PATH", "/data/traffic.db"))
DB_BACKUP_ENABLED = env_bool("DB_BACKUP_ENABLED", True)
DB_BACKUP_RETENTION = max(1, min(30, int(os.getenv("DB_BACKUP_RETENTION", "7"))))
DB_BACKUP_DIR = os.getenv("DB_BACKUP_DIR", "").strip()
ENABLE_DOCKER_DISCOVERY = DEFAULT_ENABLE_DOCKER_DISCOVERY
DOCKER_SOCKET = os.getenv("DOCKER_SOCKET", "/var/run/docker.sock")

DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
APP_SECRET = os.getenv("APP_SECRET", "").strip()
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "604800"))
AUTH_COOKIE_NAME = os.getenv("AUTH_COOKIE_NAME", "ntl_session")
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "10"))
LOGIN_LOCK_SECONDS = int(os.getenv("LOGIN_LOCK_SECONDS", "300"))
LOGIN_FAILURE_CLIENT_LIMIT = int(os.getenv("LOGIN_FAILURE_CLIENT_LIMIT", "256"))

ALERT_WAN_TX_BPS = env_transfer_bytes("ALERT_WAN_TX_BPS", "ALERT_WAN_TX_MBPS", "MB/s")
ALERT_WAN_TX_SECONDS = int(os.getenv("ALERT_WAN_TX_SECONDS", "0"))
ALERT_STAGE_TX_BYTES = env_transfer_bytes("ALERT_STAGE_TX_BYTES", "ALERT_STAGE_TX_GB", "GB")
ALERT_DAILY_TX_BYTES = env_transfer_bytes("ALERT_DAILY_TX_BYTES", "ALERT_DAILY_TX_GB", "GB")
ALERT_NOTIFY_CHANNEL = os.getenv("ALERT_NOTIFY_CHANNEL", "webhook").strip().lower()
ALERT_WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "").strip()
ALERT_WEBHOOK_TIMEOUT = float(os.getenv("ALERT_WEBHOOK_TIMEOUT", "5"))

PRIVATE_NETWORKS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
]

VIRTUAL_PREFIXES = ("veth", "docker", "br-", "virbr", "ifb", "tap", "tun", "zt", "tailscale")
PHYSICAL_PREFIXES = ("eth", "enp", "eno", "ens", "em", "p", "bond", "wlan")
INTERFACE_VIEW_MODES = {"physical", "captured", "virtual", "all"}


def now() -> float:
    return time.time()


def is_lan_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return True
    return any(ip in network for network in PRIVATE_NETWORKS)


def is_private_ip(value: str) -> bool:
    return is_lan_ip(value)


def traffic_scope(src: str, dst: str) -> str:
    return "lan" if is_lan_ip(src) and is_lan_ip(dst) else "wan"


def connection_endpoint_ip(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("[") and "]" in text:
        return text[1 : text.index("]")]
    if ":" in text:
        return text.rsplit(":", 1)[0]
    return text


def classify_connection_scope(source: str, dest: str) -> str:
    src_ip = connection_endpoint_ip(source)
    dst_ip = connection_endpoint_ip(dest)
    if not src_ip or not dst_ip:
        return "wan"
    return "lan" if is_lan_ip(src_ip) and is_lan_ip(dst_ip) else "wan"


def format_endpoint_text(ip: str, port: int) -> str:
    text = str(ip or "").strip()
    if not text:
        return ""
    if ":" in text and not text.startswith("["):
        text = f"[{text}]"
    if port:
        return f"{text}:{int(port)}"
    return text


def parse_proc_net(path: str, proto: str) -> Dict[Tuple[str, str, str, int, int], int]:
    sockets: Dict[Tuple[str, str, str, int, int], int] = {}
    file_path = Path(path)
    if not file_path.exists():
        return sockets

    try:
        file = file_path.open("r", errors="ignore")
    except OSError:
        return sockets

    start = now()
    max_lines = max(1000, MAX_PROC_NET_LINES)
    try:
        with file:
            next(file, None)
            for index, line in enumerate(file, start=1):
                if index > max_lines or now() - start > max(0.1, PROC_SCAN_TIMEOUT_SECONDS):
                    break
                parts = line.split()
                if len(parts) < 10:
                    continue
                local, remote, inode = parts[1], parts[2], parts[9]
                try:
                    local_ip, local_port = decode_proc_address(local)
                    remote_ip, remote_port = decode_proc_address(remote)
                    sockets[(proto, local_ip, remote_ip, local_port, remote_port)] = int(inode)
                except (ValueError, OSError):
                    continue
    except OSError:
        return sockets
    return sockets


def decode_proc_address(value: str) -> Tuple[str, int]:
    raw_ip, raw_port = value.split(":")
    port = int(raw_port, 16)

    if len(raw_ip) == 8:
        packed = struct.pack("<L", int(raw_ip, 16))
        return socket.inet_ntop(socket.AF_INET, packed), port

    groups = [raw_ip[index : index + 8] for index in range(0, len(raw_ip), 8)]
    packed = b"".join(struct.pack("<L", int(group, 16)) for group in groups)
    return socket.inet_ntop(socket.AF_INET6, packed), port


def proc_inode_process_map() -> Dict[int, dict]:
    inode_map: Dict[int, dict] = {}
    proc_root = Path("/host/proc") if Path("/host/proc").exists() else Path("/proc")
    if not proc_root.exists():
        return inode_map

    try:
        pid_dirs = list(proc_root.iterdir())
    except OSError:
        return inode_map

    start = now()
    scanned_links = 0
    for pid_dir in pid_dirs:
        if now() - start > max(0.1, PROC_SCAN_TIMEOUT_SECONDS):
            break
        if not pid_dir.name.isdigit():
            continue
        fd_dir = pid_dir / "fd"
        if not fd_dir.exists():
            continue

        proc_info = None
        try:
            for fd in fd_dir.iterdir():
                scanned_links += 1
                if scanned_links > max(1000, MAX_PROC_FD_LINKS) or now() - start > max(0.1, PROC_SCAN_TIMEOUT_SECONDS):
                    break
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    if proc_info is None:
                        proc_info = {
                            "pid": int(pid_dir.name),
                            "name": read_first_line(pid_dir / "comm") or "unknown",
                            "cmdline": read_cmdline(pid_dir / "cmdline"),
                        }
                    inode_map[int(target[8:-1])] = proc_info
        except OSError:
            continue
        if scanned_links > max(1000, MAX_PROC_FD_LINKS):
            break
    return inode_map


def read_first_line(path: Path) -> Optional[str]:
    try:
        return path.read_text(errors="ignore").splitlines()[0].strip()
    except (OSError, IndexError):
        return None


_PRIVATE_COMMAND = re.compile(
    r"(?:pass(?:word|wd)?|token|secret|api[-_]?key|authorization|credential|access[-_]?key|bearer)(?:[\s=:]|$)"
    r"|://[^\s/]*@|(?:^|\s)-(?:u|p)\s*\S+:\S+",
    re.IGNORECASE,
)


def public_cmdline(command: str) -> str:
    return "[redacted]" if _PRIVATE_COMMAND.search(command) else command[:240]


def read_cmdline(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    return public_cmdline(raw.replace(b"\x00", b" ").decode(errors="ignore").strip())


def read_sys_text(iface: str, name: str) -> str:
    try:
        return (Path("/sys/class/net") / iface / name).read_text(errors="ignore").strip()
    except OSError:
        return ""


def get_default_route_interfaces() -> set:
    interfaces = set()
    try:
        for line in Path("/proc/net/route").read_text(errors="ignore").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "00000000":
                interfaces.add(parts[0])
    except OSError:
        pass
    return interfaces


def classify_interface(name: str, isup: bool, default_routes: set) -> dict:
    lowered = name.lower()
    sys_path = Path("/sys/class/net") / name
    is_bridge = (sys_path / "bridge").exists()
    has_device = (sys_path / "device").exists()
    is_default = name in default_routes

    role = "其他接口"
    note = "系统网络接口"
    virtual = not has_device
    priority = 80

    if lowered == "lo":
        role, note, virtual, priority = "回环接口", "本机内部通信", True, 100
    elif lowered.startswith("veth"):
        role, note, virtual, priority = "容器 veth", "容器虚拟链路，常与 docker 网桥成对出现", True, 70
    elif lowered == "docker0":
        role, note, virtual, priority = "Docker 默认网桥", "Docker 容器默认桥接网络", True, 55
    elif lowered.startswith("br-"):
        role, note, virtual, priority = "Docker 自定义网桥", "Docker Compose 或自定义容器网络", True, 58
    elif lowered.startswith("virbr"):
        role, note, virtual, priority = "虚拟化网桥", "虚拟机或系统虚拟网络", True, 60
    elif lowered.startswith("ifb"):
        role, note, virtual, priority = "流控镜像接口", "Linux IFB 流量整形接口，可能重复映射物理口流量", True, 65
    elif is_bridge:
        role, note, virtual, priority = "系统网桥", "Linux bridge，可能承载 NAS 或容器桥接流量", True, 40
    elif lowered.startswith("bond"):
        role, note, virtual, priority = "链路聚合", "多网口聚合接口", False, 15
    elif has_device or lowered.startswith(PHYSICAL_PREFIXES):
        role, note, virtual, priority = "物理网卡", "NAS 对外物理网络接口", False, 10

    if is_default:
        role = f"{role} / 默认路由"
        priority = min(priority, 5)

    capture_recommended = isup and lowered != "lo" and (not virtual or is_default)
    if lowered.startswith(VIRTUAL_PREFIXES) and not is_default:
        capture_recommended = False

    return {
        "role": role,
        "note": note,
        "virtual": virtual,
        "defaultRoute": is_default,
        "captureRecommended": capture_recommended,
        "priority": priority,
    }


def get_interface_details(captured: Optional[set] = None) -> Dict[str, dict]:
    captured = captured or set()
    addrs = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    default_routes = get_default_route_interfaces()
    details = {}

    for name in sorted(set(addrs.keys()) | set(stats.keys())):
        stat = stats.get(name)
        classified = classify_interface(name, bool(stat and stat.isup), default_routes)
        ips = []
        mac = ""
        for addr in addrs.get(name, []):
            if addr.family in (socket.AF_INET, socket.AF_INET6):
                ips.append(addr.address.split("%")[0])
            elif getattr(psutil, "AF_LINK", object()) == addr.family:
                mac = addr.address

        details[name] = {
            "name": name,
            "isUp": bool(stat and stat.isup),
            "duplex": str(stat.duplex) if stat else "",
            "speedMbps": stat.speed if stat else 0,
            "mtu": stat.mtu if stat else 0,
            "mac": mac or read_sys_text(name, "address"),
            "ips": ips,
            "operstate": read_sys_text(name, "operstate"),
            "ifindex": read_sys_text(name, "ifindex"),
            "iflink": read_sys_text(name, "iflink"),
            "captured": name in captured,
            **classified,
        }
    return details


def get_capture_interfaces_from_details(details: Dict[str, dict]) -> List[str]:
    if not ENABLE_PACKET_CAPTURE:
        return []
    requested = os.getenv("CAPTURE_INTERFACES", "").strip()
    if requested.lower() == "all":
        return [name for name, item in details.items() if item["isUp"] and name != "lo"]
    if requested:
        return [item.strip() for item in requested.split(",") if item.strip()]

    selected = [
        name
        for name, item in details.items()
        if item["isUp"] and item["captureRecommended"] and not str(name).lower().startswith(VIRTUAL_PREFIXES)
    ]
    if selected:
        return sorted(selected, key=lambda name: details[name]["priority"])

    return [
        name
        for name, item in sorted(details.items(), key=lambda row: row[1]["priority"])
        if item["isUp"] and name != "lo"
    ][:1]


@dataclass
class Counter:
    rx_bytes: int = 0
    tx_bytes: int = 0
    rx_packets: int = 0
    tx_packets: int = 0
    first_seen: float = field(default_factory=now)
    last_seen: float = field(default_factory=now)

    def add(self, direction: str, size: int, packets: int = 1) -> None:
        if direction == "rx":
            self.rx_bytes += size
            self.rx_packets += max(0, packets)
        else:
            self.tx_bytes += size
            self.tx_packets += max(0, packets)
        self.last_seen = now()

    def snapshot(self) -> dict:
        return {
            "rxBytes": self.rx_bytes,
            "txBytes": self.tx_bytes,
            "rxPackets": self.rx_packets,
            "txPackets": self.tx_packets,
            "totalBytes": self.rx_bytes + self.tx_bytes,
            "firstSeen": self.first_seen,
            "lastSeen": self.last_seen,
            "durationSeconds": max(0, now() - self.first_seen),
        }


@dataclass
class PacketEvent:
    timestamp: float
    iface: str
    scope: str
    direction: str
    proto: str
    src: str
    dst: str
    sport: int
    dport: int
    size: int
    process: dict
    weight: int = 1


class LoginRequest(BaseModel):
    password: str = Field(max_length=4096)


class AlertSettings(BaseModel):
    highWanTxBps: int = 0
    highWanTxSeconds: int = 0
    stageWanTxBytes: int = 0
    dailyWanTxBytes: int = 0


class NotifySettings(BaseModel):
    channel: str = "webhook"
    webhookEnabled: Optional[bool] = None
    webhookUrl: str = ""
    webhookTimeout: float = 5


class MonitorRule(BaseModel):
    id: str
    name: str
    metric: str
    operator: str = "gte"
    threshold: int = 0
    durationSeconds: int = 0
    scope: str = "wan"
    direction: str = "tx"
    window: str = "realtime"
    enabled: bool = True
    channelIds: List[str] = Field(default_factory=list)
    channelMode: Literal["auto", "all", "selected", "none"] = "auto"


class MonitorRulesPayload(BaseModel):
    rules: List[MonitorRule]
    expectedRevision: Optional[str] = None


class AgentRuleMutation(BaseModel):
    model_config = {"extra": "forbid"}
    expectedRevision: str
    operation: Literal["put", "delete"]
    rule: Optional[dict] = None
    ruleId: Optional[str] = None


class ContainerProtectionCondition(BaseModel):
    metric: str = "cpuPercent"
    operator: str = "gte"
    threshold: int = 0
    durationSeconds: int = 0


class ContainerProtectionTarget(BaseModel):
    containerId: str = ""
    containerName: str = ""
    composeProject: str = ""
    composeService: str = ""
    composeContainerNumber: str = ""


class ContainerProtectionRule(ContainerProtectionTarget):
    id: str
    name: str
    targetMode: Literal["single", "selected", "all"] = "single"
    containers: List[ContainerProtectionTarget] = Field(default_factory=list)
    enabled: bool = True
    channelIds: List[str] = Field(default_factory=list)
    channelMode: Literal["auto", "all", "selected", "none"] = "auto"
    logic: str = "and"
    action: str = "restart"
    maxActions: int = 3
    cooldownSeconds: int = 60
    conditions: List[ContainerProtectionCondition] = Field(default_factory=list)


class ContainerProtectionRulesPayload(BaseModel):
    rules: List[ContainerProtectionRule]
    expectedRevision: Optional[str] = None


class NotificationChannel(BaseModel):
    id: str
    name: str
    type: str = "webhook"
    enabled: bool = False
    url: str = ""
    token: str = ""
    timeout: float = 5
    titleTemplate: str = ""
    bodyTemplate: str = ""
    urlTemplate: str = ""
    msgType: str = "text"
    htmlHeight: int = 200


class NotificationChannelsPayload(BaseModel):
    channels: List[NotificationChannel]
    expectedRevision: Optional[str] = None
    clearUrls: List[str] = Field(default_factory=list)
    clearTokens: List[str] = Field(default_factory=list)


class RuntimeSettingsPayload(BaseModel):
    sampleSeconds: float = Field(default=DEFAULT_SAMPLE_SECONDS, ge=0.5, le=30)
    retentionSeconds: int = Field(default=DEFAULT_RETENTION_SECONDS, ge=60, le=86400)
    persistIntervalSeconds: int = Field(default=DEFAULT_PERSIST_INTERVAL_SECONDS, ge=10, le=3600)
    historyRetentionDays: int = Field(default=DEFAULT_HISTORY_RETENTION_DAYS, ge=1, le=3650)
    connectionActiveSeconds: int = Field(default=DEFAULT_CONNECTION_ACTIVE_SECONDS, ge=10, le=3600)
    connectionRetentionSeconds: int = Field(default=DEFAULT_CONNECTION_RETENTION_SECONDS, ge=60, le=86400)
    conntrackRefreshSeconds: int = Field(default=DEFAULT_CONNTRACK_REFRESH_SECONDS, ge=2, le=300)
    autoStartStage: bool = DEFAULT_AUTO_START_STAGE
    dockerDiscovery: bool = DEFAULT_ENABLE_DOCKER_DISCOVERY


class AISettingsPayload(BaseModel):
    enabled: bool = False
    provider: Literal["openai", "claude", "deepseek", "kimi", "qwen", "minimax", "custom"] = "openai"
    baseUrl: str = Field(default="https://api.openai.com/v1", max_length=300)
    apiKey: str = Field(default="", max_length=512)
    clearApiKey: bool = False
    model: str = Field(default="gpt-4o-mini", max_length=160)
    # Normalize numeric ranges in normalize_ai_settings so older clients do not get a bare 422.
    timeoutSeconds: Optional[float] = Field(default=60)
    maxTokens: Optional[float] = Field(default=None)
    systemPrompt: str = Field(default="", max_length=4000)


class AIAnalyzePayload(BaseModel):
    scope: str = "overview"
    question: str = Field(default="", max_length=2000)


class AIChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=6000)


class AgentQueryPayload(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class AIChatPayload(BaseModel):
    messages: List[AIChatMessage] = Field(default_factory=list, max_length=20)


class AIConfigurePayload(BaseModel):
    request: str = Field(min_length=1, max_length=2000)
    messages: List[AIChatMessage] = Field(default_factory=list, max_length=12)


class AIConfigureApplyPayload(BaseModel):
    proposalId: str = Field(min_length=20, max_length=128)


def apply_runtime_settings(settings: RuntimeSettingsPayload) -> RuntimeSettingsPayload:
    global SAMPLE_SECONDS, RETENTION_SECONDS, CONNECTION_ACTIVE_SECONDS, CONNECTION_RETENTION_SECONDS
    global AUTO_START_STAGE, CONNTRACK_REFRESH_SECONDS, PERSIST_INTERVAL_SECONDS, HISTORY_RETENTION_DAYS
    global ENABLE_DOCKER_DISCOVERY

    SAMPLE_SECONDS = float(settings.sampleSeconds)
    RETENTION_SECONDS = int(settings.retentionSeconds)
    PERSIST_INTERVAL_SECONDS = int(settings.persistIntervalSeconds)
    HISTORY_RETENTION_DAYS = int(settings.historyRetentionDays)
    CONNECTION_ACTIVE_SECONDS = int(settings.connectionActiveSeconds)
    CONNECTION_RETENTION_SECONDS = int(settings.connectionRetentionSeconds)
    CONNTRACK_REFRESH_SECONDS = max(MIN_CONNTRACK_REFRESH_SECONDS, int(settings.conntrackRefreshSeconds))
    settings.conntrackRefreshSeconds = CONNTRACK_REFRESH_SECONDS
    AUTO_START_STAGE = bool(settings.autoStartStage)
    ENABLE_DOCKER_DISCOVERY = bool(settings.dockerDiscovery)
    return settings


class NotificationTestPayload(BaseModel):
    channelId: str


class LabelPayload(BaseModel):
    key: str
    label: str


class DockerPortPayload(BaseModel):
    proto: str = "tcp"
    hostPort: int = Field(default=0, ge=0, le=65535)
    containerPort: int = Field(default=0, ge=0, le=65535)
    label: str = ""
    service: str = ""
    accessMode: str = "auto"
    scheme: str = "http"
    path: str = ""
    enabled: bool = True
    manual: bool = True


class DockerContainerPortsPayload(BaseModel):
    containerId: str = ""
    containerName: str = ""
    icon: str = ""
    iconKey: str = ""
    ports: List[DockerPortPayload] = Field(default_factory=list)


class DockerActionPayload(BaseModel):
    containerId: str = ""
    action: str = ""


class DockerImagePullPayload(BaseModel):
    image: str = ""


class DockerPortProbePayload(BaseModel):
    host: str = ""
    port: int = Field(default=0, ge=1, le=65535)
    path: str = "/"
    refresh: bool = False


class TrafficDB:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.conn: Optional[sqlite3.Connection] = None
        self._history_windows: Dict[str, dict] = {}

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.backup_before_schema()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS minute_stats (
                bucket INTEGER NOT NULL,
                iface TEXT NOT NULL,
                scope TEXT NOT NULL,
                rx_bytes INTEGER NOT NULL DEFAULT 0,
                tx_bytes INTEGER NOT NULL DEFAULT 0,
                rx_packets INTEGER NOT NULL DEFAULT 0,
                tx_packets INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (bucket, iface, scope)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY,
                ts INTEGER NOT NULL,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                value INTEGER NOT NULL,
                threshold INTEGER NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS labels (
                key TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS process_minute_stats (
                bucket INTEGER NOT NULL,
                process_key TEXT NOT NULL,
                rx_bytes INTEGER NOT NULL DEFAULT 0,
                tx_bytes INTEGER NOT NULL DEFAULT 0,
                rx_packets INTEGER NOT NULL DEFAULT 0,
                tx_packets INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (bucket, process_key)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'chat',
                truncated INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_evidence (
                alert_id TEXT PRIMARY KEY,
                evidence TEXT NOT NULL DEFAULT '{}',
                notifications TEXT NOT NULL DEFAULT '[]',
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ops_agent_audits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                question TEXT NOT NULL,
                tool TEXT NOT NULL DEFAULT '',
                args TEXT NOT NULL DEFAULT '{}',
                ok INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                answer_chars INTEGER NOT NULL DEFAULT 0,
                calls INTEGER NOT NULL DEFAULT 0,
                tokens_estimate INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_ops_agent_audits_created ON ops_agent_audits(created_at DESC)
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS configuration_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                changes TEXT NOT NULL DEFAULT '[]',
                created_at INTEGER NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_minute_stats_bucket_scope ON minute_stats(bucket, scope)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_process_minute_bucket ON process_minute_stats(bucket)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_messages_created ON ai_messages(created_at, id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_configuration_audit_created ON configuration_audit(created_at, id)")
        self.conn.commit()

    def backup_before_schema(self) -> None:
        if not DB_BACKUP_ENABLED or not self.path.exists() or self.path.stat().st_size <= 0:
            return
        backup_dir = Path(DB_BACKUP_DIR) if DB_BACKUP_DIR else self.path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{self.path.name}.{int(now())}.bak"
        temp_path = backup_path.with_suffix(".tmp")
        backup_conn = None
        try:
            backup_conn = sqlite3.connect(temp_path)
            self.conn.backup(backup_conn)
            backup_conn.commit()
            backup_conn.close()
            backup_conn = None
            temp_path.replace(backup_path)
            backups = sorted(
                backup_dir.glob(f"{self.path.name}.*.bak"),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for old_backup in backups[DB_BACKUP_RETENTION:]:
                old_backup.unlink(missing_ok=True)
        except (OSError, sqlite3.DatabaseError) as exc:
            print(f"database backup skipped: {exc}", flush=True)
            if backup_conn is not None:
                backup_conn.close()
            temp_path.unlink(missing_ok=True)

    def add_minute(self, bucket: int, rows: List[dict]) -> None:
        if not self.conn or not rows:
            return
        with self.lock:
            self.conn.executemany(
                """
                INSERT INTO minute_stats (bucket, iface, scope, rx_bytes, tx_bytes, rx_packets, tx_packets)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket, iface, scope) DO UPDATE SET
                    rx_bytes = rx_bytes + excluded.rx_bytes,
                    tx_bytes = tx_bytes + excluded.tx_bytes,
                    rx_packets = rx_packets + excluded.rx_packets,
                    tx_packets = tx_packets + excluded.tx_packets
                """,
                [
                    (
                        bucket,
                        row["iface"],
                        row["scope"],
                        row["rxBytes"],
                        row["txBytes"],
                        row["rxPackets"],
                        row["txPackets"],
                    )
                    for row in rows
                ],
            )
            self.conn.commit()
            for windows in self._history_windows.values():
                for bounds in list(windows):
                    if bounds[0] <= bucket < bounds[1]:
                        del windows[bounds]

    @staticmethod
    def _bounded_json(value, fallback) -> str:
        try:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            encoded = json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= MAX_ALERT_EVIDENCE_JSON_CHARS:
            return encoded
        return json.dumps(
            {"truncated": True, "detail": "alert evidence exceeded storage limit"}
            if isinstance(fallback, dict)
            else [],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _parse_json(value: str, fallback):
        try:
            parsed = json.loads(value or "")
        except (TypeError, json.JSONDecodeError):
            return fallback
        return parsed if isinstance(parsed, type(fallback)) else fallback

    def add_alert_evidence(self, alert_id: str, evidence: dict) -> None:
        if not self.conn or not alert_id:
            return
        encoded = self._bounded_json(evidence if isinstance(evidence, dict) else {}, {})
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO alert_evidence (alert_id, evidence, notifications, updated_at)
                VALUES (?, ?, '[]', ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    evidence = excluded.evidence,
                    updated_at = excluded.updated_at
                """,
                (str(alert_id)[:160], encoded, int(now())),
            )
            self.conn.commit()

    def add_alert_notification_result(self, alert_id: str, result: dict) -> None:
        if not self.conn or not alert_id:
            return
        with self.lock:
            row = self.conn.execute(
                "SELECT evidence, notifications FROM alert_evidence WHERE alert_id = ?",
                (str(alert_id)[:160],),
            ).fetchone()
            evidence = row[0] if row else "{}"
            notifications = self._parse_json(row[1] if row else "[]", [])
            cleaned = {
                "channelId": str(result.get("channelId") or "")[:64],
                "channelName": str(result.get("channelName") or "")[:80],
                "channelType": str(result.get("channelType") or "")[:32],
                "ok": bool(result.get("ok")),
                "skipped": bool(result.get("skipped")),
                "status": int(result.get("status") or 0),
                "detail": str(result.get("detail") or "")[:500],
                "timestamp": int(result.get("timestamp") or now()),
            }
            notifications = [*notifications, cleaned]
            self.conn.execute(
                """
                INSERT INTO alert_evidence (alert_id, evidence, notifications, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    notifications = excluded.notifications,
                    updated_at = excluded.updated_at
                """,
                (
                    str(alert_id)[:160],
                    evidence,
                    self._bounded_json(notifications, []),
                    int(now()),
                ),
            )
            self.conn.commit()

    def query_alerts(self, start: int, end: int, limit: int = 100) -> List[dict]:
        if not self.conn:
            return []
        safe_start = max(0, int(start or 0))
        safe_end = max(safe_start, int(end or now()))
        safe_limit = max(1, min(MAX_ALERT_QUERY_LIMIT, int(limit or 100)))
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT a.id, a.ts, a.type, a.severity, a.message, a.value, a.threshold,
                       COALESCE(e.evidence, '{}'), COALESCE(e.notifications, '[]')
                FROM alerts a
                LEFT JOIN alert_evidence e ON e.alert_id = a.id
                WHERE a.ts >= ? AND a.ts < ?
                ORDER BY a.ts DESC
                LIMIT ?
                """,
                (safe_start, safe_end, safe_limit),
            ).fetchall()
        return [
            {
                "id": row[0],
                "timestamp": int(row[1]),
                "type": row[2],
                "severity": row[3],
                "message": row[4],
                "value": int(row[5] or 0),
                "threshold": int(row[6] or 0),
                "evidence": self._parse_json(row[7], {}),
                "notifications": self._parse_json(row[8], []),
            }
            for row in rows
        ]

    def add_process_minute(self, bucket: int, rows: List[dict]) -> None:
        if not self.conn or not rows:
            return
        with self.lock:
            self.conn.executemany(
                """
                INSERT INTO process_minute_stats (bucket, process_key, rx_bytes, tx_bytes, rx_packets, tx_packets)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket, process_key) DO UPDATE SET
                    rx_bytes = rx_bytes + excluded.rx_bytes,
                    tx_bytes = tx_bytes + excluded.tx_bytes,
                    rx_packets = rx_packets + excluded.rx_packets,
                    tx_packets = tx_packets + excluded.tx_packets
                """,
                [
                    (
                        bucket,
                        row["processKey"],
                        row["rxBytes"],
                        row["txBytes"],
                        row["rxPackets"],
                        row["txPackets"],
                    )
                    for row in rows
                ],
            )
            self.conn.commit()

    def add_alert(self, alert: dict) -> None:
        if not self.conn:
            return
        with self.lock:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO alerts (id, ts, type, severity, message, value, threshold)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert["id"],
                    int(alert["timestamp"]),
                    alert["type"],
                    alert["severity"],
                    alert["message"],
                    int(alert["value"]),
                    int(alert["threshold"]),
                ),
            )
            self.conn.commit()

    def query_history(self, period: str) -> dict:
        if not self.conn:
            return {"period": period, "buckets": [], "totals": empty_totals()}

        if period not in {"day", "week", "month", "year"}:
            period = "day"
        start, mode = history_range(period)

        # Use local calendar boundaries for DST and the existing bucket index
        # for range sums. Keep only the current four views (at most 74 bins).
        current = datetime.fromtimestamp(start)
        today = datetime.fromtimestamp(now())
        buckets = []
        totals = empty_totals()
        with self.lock:
            previous = self._history_windows.get(period, {})
            windows = {}
            while current <= today:
                if mode == "month":
                    following = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
                else:
                    following = current + (timedelta(days=1) if mode == "day" else timedelta(hours=1))
                bounds = (int(current.timestamp()), int(following.timestamp()))
                if bounds not in previous:
                    rows = self.conn.execute(
                        """
                        SELECT MIN(bucket), scope, SUM(rx_bytes), SUM(tx_bytes)
                        FROM minute_stats
                        WHERE bucket >= ? AND bucket < ?
                        GROUP BY scope
                        """,
                        bounds,
                    ).fetchall()
                    item = None
                    if rows:
                        first = min(row[0] for row in rows)
                        item = {"label": bucket_label(first, mode), "timestamp": first, **empty_totals()}
                        for _, scope, rx, tx in rows:
                            item[scope] = {"rxBytes": rx, "txBytes": tx}
                else:
                    item = previous[bounds]
                windows[bounds] = item
                if item:
                    buckets.append(copy.deepcopy(item))
                    for scope in totals:
                        for direction in ("rxBytes", "txBytes"):
                            totals[scope][direction] += item[scope][direction]
                current = following
            self._history_windows[period] = windows
        return {"period": period, "buckets": buckets, "totals": totals}

    def total_since(self, start: int, scope: str) -> dict:
        if not self.conn:
            return empty_pair()
        with self.lock:
            row = self.conn.execute(
                """
                SELECT SUM(rx_bytes), SUM(tx_bytes)
                FROM minute_stats
                WHERE bucket >= ? AND scope = ?
                """,
                (start, scope),
            ).fetchone()
        return {"rxBytes": int(row[0] or 0), "txBytes": int(row[1] or 0)}

    def total_between(self, start: int, end: int, scope: str) -> dict:
        if not self.conn:
            return empty_pair()
        with self.lock:
            row = self.conn.execute(
                """
                SELECT SUM(rx_bytes), SUM(tx_bytes)
                FROM minute_stats
                WHERE bucket >= ? AND bucket < ? AND scope = ?
                """,
                (int(start), int(end), str(scope)),
            ).fetchone()
        return {"rxBytes": int(row[0] or 0), "txBytes": int(row[1] or 0)}

    def query_upload_diagnostic(self, date_value: str, limit: int = 20) -> dict:
        start, end = diagnostic_date_range(date_value)
        safe_limit = max(1, min(50, int(limit or 20)))
        with self.lock:
            interface_rows = self.conn.execute(
                """
                SELECT iface, SUM(rx_bytes), SUM(tx_bytes)
                FROM minute_stats
                WHERE bucket >= ? AND bucket < ? AND scope = 'wan'
                GROUP BY iface
                ORDER BY SUM(tx_bytes) DESC
                LIMIT ?
                """,
                (start, end, safe_limit),
            ).fetchall() if self.conn else []
        return {
            "date": datetime.fromtimestamp(start).strftime("%Y-%m-%d"),
            "start": start,
            "end": end,
            "totals": self.total_between(start, end, "wan"),
            "topProcesses": self.query_processes(start, end - 1, safe_limit),
            "processScope": "all-observed",
            "topInterfaces": [
                {"iface": row[0], "rxBytes": int(row[1] or 0), "txBytes": int(row[2] or 0)}
                for row in interface_rows
            ],
            "alerts": self.query_alerts(start, end, safe_limit),
        }

    def query_processes(self, start: int, end: int, limit: int) -> List[dict]:
        if not self.conn:
            return []
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT process_key,
                       SUM(rx_bytes), SUM(tx_bytes),
                       SUM(rx_packets), SUM(tx_packets),
                       MIN(bucket), MAX(bucket)
                FROM process_minute_stats
                WHERE bucket >= ? AND bucket <= ?
                GROUP BY process_key
                ORDER BY SUM(rx_bytes + tx_bytes) DESC
                LIMIT ?
                """,
                (start, end, limit),
            ).fetchall()

        result = []
        for process_key, rx_bytes, tx_bytes, rx_packets, tx_packets, first_bucket, last_bucket in rows:
            item = parse_process_key(process_key)
            item.update(
                {
                    "rxBytes": int(rx_bytes or 0),
                    "txBytes": int(tx_bytes or 0),
                    "rxPackets": int(rx_packets or 0),
                    "txPackets": int(tx_packets or 0),
                    "totalBytes": int(rx_bytes or 0) + int(tx_bytes or 0),
                    "firstSeen": int(first_bucket or start),
                    "lastSeen": int(last_bucket or end),
                    "durationSeconds": max(0, int(last_bucket or end) - int(first_bucket or start) + 60),
                }
            )
            result.append(item)
        return result

    def prune_old(self, before: int) -> None:
        if not self.conn:
            return
        with self.lock:
            if self.conn.execute("DELETE FROM minute_stats WHERE bucket < ?", (before,)).rowcount:
                self._history_windows.clear()
            self.conn.execute("DELETE FROM process_minute_stats WHERE bucket < ?", (before,))
            self.conn.execute("DELETE FROM alerts WHERE ts < ?", (before,))
            self.conn.execute("DELETE FROM alert_evidence WHERE alert_id NOT IN (SELECT id FROM alerts)")
            self.conn.commit()

    def clear_alerts(self) -> None:
        if not self.conn:
            return
        with self.lock:
            self.conn.execute("DELETE FROM alerts")
            self.conn.execute("DELETE FROM alert_evidence")
            self.conn.commit()

    def clear_traffic_history(self) -> None:
        if not self.conn:
            raise RuntimeError("database unavailable")
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM minute_stats")
            self.conn.execute("DELETE FROM process_minute_stats")
            self._history_windows.clear()

    def get_labels(self) -> Dict[str, str]:
        if not self.conn:
            return {}
        with self.lock:
            rows = self.conn.execute("SELECT key, label FROM labels").fetchall()
        return {row[0]: row[1] for row in rows}

    def set_label(self, key: str, label: str) -> dict:
        if not self.conn:
            return {"ok": False}
        cleaned = label.strip()
        with self.lock:
            if cleaned:
                self.conn.execute(
                    """
                    INSERT INTO labels (key, label, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET label = excluded.label, updated_at = excluded.updated_at
                    """,
                    (key, cleaned, int(now())),
                )
            else:
                self.conn.execute("DELETE FROM labels WHERE key = ?", (key,))
            self.conn.commit()
        return {"ok": True}

    def record_agent_audit(self, entry: dict) -> None:
        """Append one read-only agent call to the audit trail."""
        if not self.conn:
            return
        try:
            with self.lock:
                self.conn.execute(
                    """
                    INSERT INTO ops_agent_audits
                        (created_at, question, tool, args, ok, error, answer_chars, calls, tokens_estimate, duration_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(entry.get("createdAt") or now()),
                        str(entry.get("question") or "")[:500],
                        str(entry.get("tool") or "")[:64],
                        json.dumps(entry.get("args") or {}, ensure_ascii=False)[:1000],
                        1 if entry.get("ok") else 0,
                        str(entry.get("error") or "")[:300],
                        int(entry.get("answerChars") or 0),
                        int(entry.get("calls") or 0),
                        int(entry.get("tokensEstimate") or 0),
                        int(entry.get("durationMs") or 0),
                    ),
                )
                self.conn.commit()
        except sqlite3.Error as error:  # pragma: no cover - audit must never break a query
            print(f"record_agent_audit failed: {error}")

    def query_agent_audits(self, limit: int = 50) -> List[dict]:
        if not self.conn:
            return []
        safe_limit = max(1, min(200, int(limit or 50)))
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT created_at, question, tool, args, ok, error, answer_chars, calls, tokens_estimate, duration_ms
                FROM ops_agent_audits ORDER BY id DESC LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        audits = []
        for row in rows:
            try:
                args = json.loads(row[3] or "{}")
            except json.JSONDecodeError:
                args = {}
            audits.append({
                "createdAt": row[0],
                "question": row[1],
                "tool": row[2],
                "args": args,
                "ok": bool(row[4]),
                "error": row[5],
                "answerChars": row[6],
                "calls": row[7],
                "tokensEstimate": row[8],
                "durationMs": row[9],
            })
        return audits

    def agent_usage_summary(self) -> dict:
        """Today's call count and token estimate, for the panel footer."""
        if not self.conn:
            return {"calls": 0, "tokensEstimate": 0, "questions": 0}
        start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        with self.lock:
            row = self.conn.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(calls), 0), COALESCE(SUM(tokens_estimate), 0)
                FROM ops_agent_audits WHERE created_at >= ?
                """,
                (start,),
            ).fetchone()
        return {"questions": int(row[0] or 0), "calls": int(row[1] or 0), "tokensEstimate": int(row[2] or 0)}

    def get_setting(self, key: str) -> Optional[dict]:
        if not self.conn:
            return None
        with self.lock:
            row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return None

    def set_setting(self, key: str, value: dict) -> dict:
        if not self.conn:
            return {"ok": False}
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False, separators=(",", ":")), int(now())),
            )
            self.conn.commit()
        return {"ok": True}

    def set_settings_atomic(self, values: Dict[str, dict], audit_changes: Optional[list] = None, source: str = "ai") -> dict:
        if not self.conn:
            return {"ok": False}
        rows = []
        for key, value in (values or {}).items():
            rows.append(
                (
                    str(key),
                    json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                    int(now()),
                )
            )
        audit = sanitize_configuration_audit(audit_changes)
        try:
            encoded_audit = json.dumps(audit, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            encoded_audit = "[]"
        if len(encoded_audit) > MAX_CONFIGURATION_AUDIT_JSON_CHARS:
            bounded = []
            for change in audit:
                candidate = bounded + [change]
                encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
                if len(encoded) > MAX_CONFIGURATION_AUDIT_JSON_CHARS:
                    break
                bounded = candidate
            encoded_audit = json.dumps(bounded, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            try:
                self.conn.execute("BEGIN")
                self.conn.executemany(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    rows,
                )
                if audit:
                    self.conn.execute(
                        "INSERT INTO configuration_audit (source, changes, created_at) VALUES (?, ?, ?)",
                        (str(source or "ai")[:32], encoded_audit, int(now())),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return {"ok": True}

    def query_configuration_audit(self, limit: int = 50) -> list:
        if not self.conn:
            return []
        safe_limit = max(1, min(200, int(limit or 50)))
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, source, changes, created_at FROM configuration_audit ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        results = []
        for row in rows:
            try:
                changes = json.loads(row[2] or "[]")
            except json.JSONDecodeError:
                changes = []
            results.append({"id": int(row[0]), "source": str(row[1]), "changes": changes, "createdAt": int(row[3])})
        return results

    def get_ai_messages(self, limit: int = MAX_AI_HISTORY_MESSAGES) -> list:
        if not self.conn:
            return []
        safe_limit = max(1, min(MAX_AI_HISTORY_MESSAGES, int(limit)))
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT id, role, content, source, truncated
                FROM ai_messages
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            {
                "id": int(row[0]),
                "role": str(row[1]),
                "content": str(row[2]),
                "source": str(row[3]),
                "truncated": bool(row[4]),
            }
            for row in reversed(rows)
        ]

    def append_ai_messages(self, messages: list) -> None:
        if not self.conn or not messages:
            return
        rows = []
        timestamp = int(now())
        for item in messages:
            if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"}:
                continue
            content = str(item.get("content") or "")
            if not content:
                continue
            stored_content = content[:MAX_AI_HISTORY_CONTENT_CHARS]
            rows.append(
                (
                    item["role"],
                    stored_content,
                    str(item.get("source") or "chat")[:32],
                    int(bool(item.get("truncated"))) or int(len(content) > len(stored_content)),
                    timestamp,
                )
            )
        if not rows:
            return
        with self.lock:
            self.conn.executemany(
                "INSERT INTO ai_messages (role, content, source, truncated, created_at) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            self.conn.execute(
                "DELETE FROM ai_messages WHERE id NOT IN (SELECT id FROM ai_messages ORDER BY id DESC LIMIT ?)",
                (MAX_AI_HISTORY_MESSAGES,),
            )
            self.conn.commit()

    def clear_ai_messages(self) -> None:
        if not self.conn:
            return
        with self.lock:
            self.conn.execute("DELETE FROM ai_messages")
            self.conn.commit()


def empty_pair() -> dict:
    return {"rxBytes": 0, "txBytes": 0}


def empty_counter_snapshot() -> dict:
    current = now()
    return {
        "rxBytes": 0,
        "txBytes": 0,
        "rxPackets": 0,
        "txPackets": 0,
        "totalBytes": 0,
        "firstSeen": current,
        "lastSeen": current,
        "durationSeconds": 0,
    }


def empty_totals() -> dict:
    return {"wan": empty_pair(), "lan": empty_pair()}


def bucket_label(timestamp: int, mode: str) -> str:
    dt = datetime.fromtimestamp(timestamp)
    if mode == "month":
        return dt.strftime("%Y-%m")
    if mode == "day":
        return dt.strftime("%m-%d")
    return dt.strftime("%H:00")


def history_range(period: str) -> Tuple[int, str]:
    current = datetime.fromtimestamp(now())
    if period == "week":
        start_dt = datetime.combine((current - timedelta(days=current.weekday())).date(), datetime.min.time())
        return int(start_dt.timestamp()), "day"
    if period == "month":
        start_dt = datetime(current.year, current.month, 1)
        return int(start_dt.timestamp()), "day"
    if period == "year":
        start_dt = datetime(current.year, 1, 1)
        return int(start_dt.timestamp()), "month"
    start_dt = datetime.combine(current.date(), datetime.min.time())
    return int(start_dt.timestamp()), "hour"


def diagnostic_date_range(date_value: str) -> Tuple[int, int]:
    cleaned = str(date_value or "").strip()
    try:
        start_dt = datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("date must use YYYY-MM-DD") from exc
    start = int(start_dt.timestamp())
    return start, int((start_dt + timedelta(days=1)).timestamp())


def extract_date_from_text(value: str) -> Optional[str]:
    match = re.search(r"(?<!\d)(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?!\d)", str(value or ""))
    if not match:
        return None
    candidate = f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    try:
        diagnostic_date_range(candidate)
    except ValueError:
        return None
    return candidate


def default_monitor_rules() -> List[dict]:
    return [
        {
            "id": "high_wan_upload",
            "name": "公网持续高上传",
            "metric": "wan_tx_bps",
            "operator": "gte",
            "threshold": ALERT_WAN_TX_BPS,
            "durationSeconds": ALERT_WAN_TX_SECONDS,
            "scope": "wan",
            "direction": "tx",
            "window": "realtime",
            "enabled": ALERT_WAN_TX_BPS > 0,
            "channelIds": ["webhook"],
        },
        {
            "id": "high_wan_connections",
            "name": "公网连接数过高",
            "metric": "wan_connections",
            "operator": "gte",
            "threshold": 0,
            "durationSeconds": 60,
            "scope": "wan",
            "direction": "both",
            "window": "realtime",
            "enabled": False,
            "channelIds": ["webhook"],
        },
        {
            "id": "daily_wan_upload",
            "name": "今日公网上传超限",
            "metric": "daily_wan_tx_bytes",
            "operator": "gte",
            "threshold": ALERT_DAILY_TX_BYTES,
            "durationSeconds": 0,
            "scope": "wan",
            "direction": "tx",
            "window": "day",
            "enabled": ALERT_DAILY_TX_BYTES > 0,
            "channelIds": ["webhook"],
        },
    ]


def default_notification_channels() -> List[dict]:
    webhook_url = sanitize_http_url(ALERT_WEBHOOK_URL)
    return [
        {
            "id": "webhook",
            "name": "Webhook",
            "type": ALERT_NOTIFY_CHANNEL if ALERT_NOTIFY_CHANNEL in {"webhook", "iyuu", "meow"} else "webhook",
            "enabled": bool(webhook_url),
            "url": webhook_url,
            "token": "",
            "timeout": ALERT_WEBHOOK_TIMEOUT,
            "titleTemplate": DEFAULT_NOTIFY_TITLE_TEMPLATE,
            "bodyTemplate": DEFAULT_NOTIFY_BODY_TEMPLATE,
            "urlTemplate": "",
            "msgType": "text",
            "htmlHeight": 200,
        },
        {
            "id": "iyuu",
            "name": "IYUU",
            "type": "iyuu",
            "enabled": False,
            "url": "",
            "token": "",
            "timeout": 5,
            "titleTemplate": DEFAULT_NOTIFY_TITLE_TEMPLATE,
            "bodyTemplate": DEFAULT_NOTIFY_BODY_TEMPLATE,
            "urlTemplate": "",
            "msgType": "text",
            "htmlHeight": 200,
        },
        {
            "id": "meow",
            "name": "Meow",
            "type": "meow",
            "enabled": False,
            "url": "",
            "token": "",
            "timeout": 5,
            "titleTemplate": DEFAULT_NOTIFY_TITLE_TEMPLATE,
            "bodyTemplate": DEFAULT_NOTIFY_BODY_TEMPLATE,
            "urlTemplate": "",
            "msgType": "text",
            "htmlHeight": 200,
        },
    ]


def default_container_protection_rules() -> List[dict]:
    return []


def notification_rule_mode(mode: str, channel_ids: list) -> str:
    return mode if mode in {"all", "selected", "none"} else ("selected" if channel_ids else "all")


def sanitize_monitor_rule(rule: MonitorRule) -> dict:
    cleaned = MonitorRule(
        id=(rule.id or f"rule-{int(now())}").strip()[:64],
        name=(rule.name or "未命名规则").strip()[:80],
        metric=(rule.metric or "wan_tx_bps").strip(),
        operator=(rule.operator or "gte").strip(),
        threshold=max(0, int(rule.threshold or 0)),
        durationSeconds=max(0, int(rule.durationSeconds or 0)),
        scope=(rule.scope or "wan").strip(),
        direction=(rule.direction or "tx").strip(),
        window=(rule.window or "realtime").strip(),
        enabled=bool(rule.enabled),
        channelIds=[str(item).strip()[:64] for item in (rule.channelIds or []) if str(item).strip()],
        channelMode=notification_rule_mode(rule.channelMode, rule.channelIds),
    )
    if cleaned.operator not in {"gte", "lte"}:
        cleaned.operator = "gte"
    if cleaned.scope not in {"wan", "lan", "all"}:
        cleaned.scope = "wan"
    if cleaned.direction not in {"rx", "tx", "both"}:
        cleaned.direction = "tx"
    cleaned.window = "day" if cleaned.metric == "daily_wan_tx_bytes" else "stage" if cleaned.metric == "stage_wan_tx_bytes" else "realtime"
    return cleaned.model_dump()


def sanitize_notification_channel(channel: NotificationChannel) -> dict:
    body_template = (channel.bodyTemplate or DEFAULT_NOTIFY_BODY_TEMPLATE).strip()[:4000]
    if body_template == LEGACY_NOTIFY_BODY_TEMPLATE:
        body_template = DEFAULT_NOTIFY_BODY_TEMPLATE
    cleaned = NotificationChannel(
        id=(channel.id or f"channel-{int(now())}").strip()[:64],
        name=(channel.name or "通知渠道").strip()[:80],
        type=(channel.type or "webhook").strip().lower(),
        enabled=bool(channel.enabled),
        url=sanitize_http_url(channel.url or ""),
        token=(channel.token or "").strip(),
        timeout=max(1, min(30, float(channel.timeout or 5))),
        titleTemplate=(channel.titleTemplate or DEFAULT_NOTIFY_TITLE_TEMPLATE).strip()[:500],
        bodyTemplate=body_template,
        urlTemplate=(channel.urlTemplate or "").strip()[:1000],
        msgType=(channel.msgType or "text").strip().lower(),
        htmlHeight=max(100, min(1200, int(channel.htmlHeight or 200))),
    )
    if cleaned.type not in {"webhook", "iyuu", "meow"}:
        cleaned.type = "webhook"
    if cleaned.msgType not in {"text", "html"}:
        cleaned.msgType = "text"
    return cleaned.model_dump()


def public_notification_channel(channel: dict) -> dict:
    url = sanitize_http_url(channel.get("url") or "")
    return {
        **channel, "url": "", "token": "",
        "urlConfigured": bool(url), "tokenConfigured": bool(channel.get("token")),
        "urlHost": urllib.parse.urlsplit(url).hostname if url else "",
    }


def sanitize_container_protection_condition(condition: ContainerProtectionCondition) -> dict:
    cleaned = ContainerProtectionCondition(
        metric=(condition.metric or "cpuPercent").strip(),
        operator=(condition.operator or "gte").strip(),
        threshold=max(0, int(condition.threshold or 0)),
        durationSeconds=max(0, int(condition.durationSeconds or 0)),
    )
    if cleaned.operator not in {"gte", "lte"}:
        cleaned.operator = "gte"
    if cleaned.metric not in {"cpuPercent", "memoryPercent", "memoryUsedBytes", "blkReadBps", "blkWriteBps", "blkIoBps"}:
        cleaned.metric = "cpuPercent"
    return cleaned.model_dump()


def sanitize_container_protection_rule(rule: ContainerProtectionRule) -> dict:
    targets = []
    for target in rule.containers:
        row = {"containerId": target.containerId.strip().lstrip("/")[:64],
               "containerName": target.containerName.strip().lstrip("/")[:120],
               "composeProject": target.composeProject.strip()[:120],
               "composeService": target.composeService.strip()[:120]}
        row["composeContainerNumber"] = target.composeContainerNumber.strip()[:32]
        if (row["containerId"] or row["containerName"] or (row["composeProject"] and row["composeService"])) and row not in targets:
            targets.append(row)
    cleaned = ContainerProtectionRule(
        id=(rule.id or f"protection-{int(now())}").strip()[:64],
        name=(rule.name or "容器保护").strip()[:80],
        containerId=(rule.containerId or "").strip()[:64],
        containerName=(rule.containerName or "").strip()[:120],
        composeProject=(rule.composeProject or "").strip()[:120],
        composeService=(rule.composeService or "").strip()[:120],
        composeContainerNumber=rule.composeContainerNumber.strip()[:32],
        targetMode=rule.targetMode,
        containers=targets,
        enabled=bool(rule.enabled),
        channelIds=[str(item).strip()[:64] for item in (rule.channelIds or []) if str(item).strip()],
        channelMode=notification_rule_mode(rule.channelMode, rule.channelIds),
        logic=(rule.logic or "and").strip().lower(),
        action=(rule.action or "restart").strip().lower(),
        maxActions=max(1, int(rule.maxActions or 1)),
        cooldownSeconds=max(0, int(rule.cooldownSeconds or 0)),
        conditions=[sanitize_container_protection_condition(item) for item in (rule.conditions or [])],
    )
    if cleaned.logic not in {"and", "or"}:
        cleaned.logic = "and"
    if cleaned.action not in {"restart", "stop"}:
        cleaned.action = "restart"
    if not cleaned.conditions:
        cleaned.conditions = [sanitize_container_protection_condition(ContainerProtectionCondition())]
    return cleaned.model_dump()


def _saved_text(value, fallback: str = "", limit: int = 120) -> str:
    text = str(value).strip() if value is not None else ""
    return text[:limit] if text else fallback[:limit]


def _saved_int(value, fallback: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return fallback


def _saved_bool(value, fallback: bool = False) -> bool:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"false", "0", "no", "off", ""}:
            return False
        if normalized in {"true", "1", "yes", "on"}:
            return True
    return bool(value) if value is not None else fallback


def _saved_string_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip()[:64] for item in value if str(item).strip()]


def load_saved_monitor_rules(value) -> tuple[Optional[list], int]:
    if not isinstance(value, dict) or not isinstance(value.get("rules"), list):
        return None, 0
    loaded = []
    skipped = 0
    defaults = default_monitor_rules()
    for index, raw in enumerate(value["rules"]):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        base = dict(defaults[index % len(defaults)])
        base.update(raw)
        candidate = {
            "id": _saved_text(raw.get("id"), f"migrated-rule-{index + 1}", 64),
            "name": _saved_text(raw.get("name"), f"未命名规则 {index + 1}", 80),
            "metric": _saved_text(base.get("metric"), "wan_tx_bps", 64),
            "operator": _saved_text(base.get("operator"), "gte", 8),
            "threshold": max(0, _saved_int(base.get("threshold"), 0)),
            "durationSeconds": max(0, _saved_int(base.get("durationSeconds"), 0)),
            "scope": _saved_text(base.get("scope"), "wan", 16),
            "direction": _saved_text(base.get("direction"), "tx", 16),
            "window": _saved_text(base.get("window"), "realtime", 16),
            "enabled": _saved_bool(base.get("enabled"), True),
            "channelIds": _saved_string_list(base.get("channelIds")),
            "channelMode": base.get("channelMode") if base.get("channelMode") in {"all", "selected", "none"} else "auto",
        }
        try:
            loaded.append(sanitize_monitor_rule(MonitorRule(**candidate)))
        except Exception:
            skipped += 1
    return loaded, skipped


def load_saved_notification_channels(value) -> tuple[Optional[list], int]:
    if not isinstance(value, dict) or not isinstance(value.get("channels"), list):
        return None, 0
    loaded = []
    skipped = 0
    defaults = {item["id"]: item for item in default_notification_channels()}
    for index, raw in enumerate(value["channels"]):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        channel_id = _saved_text(raw.get("id"), f"migrated-channel-{index + 1}", 64)
        base = dict(defaults.get(channel_id) or defaults["webhook"])
        base.update(raw)
        candidate = {
            "id": channel_id,
            "name": _saved_text(raw.get("name"), channel_id, 80),
            "type": _saved_text(base.get("type"), "webhook", 16).lower(),
            "enabled": _saved_bool(base.get("enabled"), False),
            "url": _saved_text(base.get("url"), "", 1000),
            "token": _saved_text(base.get("token"), "", 512),
            "timeout": max(1, min(30, _saved_int(base.get("timeout"), 5))),
            "titleTemplate": _saved_text(base.get("titleTemplate"), DEFAULT_NOTIFY_TITLE_TEMPLATE, 500),
            "bodyTemplate": _saved_text(base.get("bodyTemplate"), DEFAULT_NOTIFY_BODY_TEMPLATE, 4000),
            "urlTemplate": _saved_text(base.get("urlTemplate"), "", 1000),
            "msgType": _saved_text(base.get("msgType"), "text", 16).lower(),
            "htmlHeight": max(100, min(1200, _saved_int(base.get("htmlHeight"), 200))),
        }
        try:
            loaded.append(sanitize_notification_channel(NotificationChannel(**candidate)))
        except Exception:
            skipped += 1
    return loaded, skipped


def load_saved_container_protection_rules(value) -> tuple[Optional[list], int]:
    if not isinstance(value, dict) or not isinstance(value.get("rules"), list):
        return None, 0
    loaded = []
    skipped = 0
    for index, raw in enumerate(value["rules"]):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        conditions = raw.get("conditions")
        normalized_conditions = []
        if isinstance(conditions, list):
            for condition in conditions[:20]:
                if not isinstance(condition, dict):
                    continue
                normalized_conditions.append(
                    {
                        "metric": _saved_text(condition.get("metric"), "cpuPercent", 32),
                        "operator": _saved_text(condition.get("operator"), "gte", 8),
                        "threshold": max(0, _saved_int(condition.get("threshold"), 0)),
                        "durationSeconds": max(0, _saved_int(condition.get("durationSeconds"), 0)),
                    }
                )
        candidate = {
            "id": _saved_text(raw.get("id"), f"migrated-protection-{index + 1}", 64),
            "name": _saved_text(raw.get("name"), f"容器保护 {index + 1}", 80),
            "containerId": _saved_text(raw.get("containerId"), "", 64),
            "containerName": _saved_text(raw.get("containerName"), "", 120),
            "composeProject": _saved_text(raw.get("composeProject"), "", 120),
            "composeService": _saved_text(raw.get("composeService"), "", 120),
            "composeContainerNumber": _saved_text(raw.get("composeContainerNumber"), "", 32),
            "targetMode": raw.get("targetMode") if raw.get("targetMode") in {"single", "selected", "all"} else "single",
            "containers": [{key: _saved_text(target.get(key), "", 64 if key == "containerId" else 120)
                            for key in ("containerId", "containerName", "composeProject", "composeService", "composeContainerNumber")}
                           for target in raw.get("containers", []) if isinstance(target, dict)] if isinstance(raw.get("containers"), list) else [],
            "enabled": _saved_bool(raw.get("enabled"), True),
            "channelIds": _saved_string_list(raw.get("channelIds")),
            "channelMode": raw.get("channelMode") if raw.get("channelMode") in {"all", "selected", "none"} else "auto",
            "logic": _saved_text(raw.get("logic"), "and", 8).lower(),
            "action": _saved_text(raw.get("action"), "restart", 8).lower(),
            "maxActions": max(1, _saved_int(raw.get("maxActions"), 3)),
            "cooldownSeconds": max(0, _saved_int(raw.get("cooldownSeconds"), 60)),
            "conditions": normalized_conditions,
        }
        try:
            loaded.append(sanitize_container_protection_rule(ContainerProtectionRule(**candidate)))
        except Exception:
            skipped += 1
    return loaded, skipped


def docker_container_key(container_id: str = "", container_name: str = "") -> str:
    cid = str(container_id or "").strip().lstrip("/")[:12]
    name = str(container_name or "").strip().lstrip("/")
    return cid or name


def docker_compose_identity(labels: dict) -> Tuple[str, str]:
    if not isinstance(labels, dict):
        return "", ""
    project = str(labels.get("com.docker.compose.project") or "").strip()
    service = str(labels.get("com.docker.compose.service") or "").strip()
    return project, service


def container_rule_matches_row(rule: dict, row: dict) -> bool:
    if not isinstance(rule, dict) or not isinstance(row, dict):
        return False
    return rule_matches_row(rule, row)


def normalize_docker_scheme(value: str) -> str:
    cleaned = str(value or "http").strip().lower()
    return cleaned if cleaned in {"http", "https"} else "http"


SERVICE_PORT_HINTS = {
    20: ("ftp-data", "tcp"),
    21: ("ftp", "tcp"),
    22: ("ssh", "tcp"),
    25: ("smtp", "tcp"),
    53: ("dns", "udp"),
    80: ("web", "http"),
    110: ("pop3", "tcp"),
    143: ("imap", "tcp"),
    443: ("web", "https"),
    445: ("smb", "tcp"),
    465: ("smtps", "tcp"),
    587: ("smtp", "tcp"),
    631: ("ipp", "tcp"),
    873: ("rsync", "tcp"),
    993: ("imaps", "tcp"),
    995: ("pop3s", "tcp"),
    1433: ("sqlserver", "tcp"),
    1883: ("mqtt", "tcp"),
    2049: ("nfs", "tcp"),
    2375: ("docker", "tcp"),
    2376: ("docker-tls", "tcp"),
    3306: ("mysql", "tcp"),
    3389: ("rdp", "tcp"),
    5432: ("postgresql", "tcp"),
    5672: ("amqp", "tcp"),
    5900: ("vnc", "tcp"),
    6379: ("redis", "tcp"),
    6881: ("bt", "tcp"),
    8000: ("web", "http"),
    8008: ("web", "http"),
    8080: ("web", "http"),
    8081: ("web", "http"),
    8088: ("web", "http"),
    8443: ("web", "https"),
    8888: ("web", "http"),
    9000: ("web", "http"),
    9090: ("web", "http"),
    9200: ("elasticsearch", "http"),
    9418: ("git", "tcp"),
    10000: ("web", "http"),
    11211: ("memcached", "tcp"),
    15672: ("web", "http"),
    27017: ("mongodb", "tcp"),
}
WEB_IMAGE_HINTS = (
    "nginx",
    "apache",
    "httpd",
    "caddy",
    "traefik",
    "qbittorrent",
    "transmission",
    "jellyfin",
    "emby",
    "plex",
    "sonarr",
    "radarr",
    "prowlarr",
    "jackett",
    "alist",
    "filebrowser",
    "vaultwarden",
    "portainer",
    "homepage",
    "dash",
    "grafana",
    "prometheus",
    "nextcloud",
    "wordpress",
)


def normalize_access_mode(value: str) -> str:
    cleaned = str(value or "auto").strip().lower()
    return cleaned if cleaned in {"auto", "web", "copy", "hidden"} else "auto"


def normalize_service_name(value: str) -> str:
    cleaned = str(value or "").strip().lower()[:40]
    return "".join(ch for ch in cleaned if ch.isalnum() or ch in {"-", "_"})


def docker_container_stats(container_id: str) -> dict:
    selected = str(container_id or "").strip()[:12]
    if not selected:
        return {}
    stats = docker_api_get(f"/containers/{selected}/stats?stream=false")
    if not isinstance(stats, dict) or not any(isinstance(stats.get(key), dict) and stats[key] for key in ("cpu_stats", "memory_stats")):
        return {}

    cpu_stats = stats.get("cpu_stats") if isinstance(stats.get("cpu_stats"), dict) else {}
    precpu_stats = stats.get("precpu_stats") if isinstance(stats.get("precpu_stats"), dict) else {}
    cpu_usage = cpu_stats.get("cpu_usage") if isinstance(cpu_stats.get("cpu_usage"), dict) else {}
    precpu_usage = precpu_stats.get("cpu_usage") if isinstance(precpu_stats.get("cpu_usage"), dict) else {}
    cpu_delta = max(0, int(cpu_usage.get("total_usage") or 0) - int(precpu_usage.get("total_usage") or 0))
    system_delta = max(0, int(cpu_stats.get("system_cpu_usage") or 0) - int(precpu_stats.get("system_cpu_usage") or 0))
    cpu_count = int(cpu_stats.get("online_cpus") or 0) or len(cpu_usage.get("percpu_usage") or []) or 1
    cpu_ratio = (cpu_delta / system_delta) if cpu_delta and system_delta else 0.0
    # Whole-machine CPU %: the ratio of busy CPU time to total wall time, all cores summed.
    # A container saturating every core reports 100 here, exactly like the host CPU meter.
    cpu_percent = round(cpu_ratio * 100.0, 2)
    # Docker's historical convention (100% = one fully busy core), kept for compatibility
    # with clients and dashboards that expect the per-single-core scale.
    cpu_percent_single_core = round(cpu_ratio * cpu_count * 100.0, 2)

    memory_stats = stats.get("memory_stats") if isinstance(stats.get("memory_stats"), dict) else {}
    memory_usage = int(memory_stats.get("usage") or 0)
    memory_limit = int(memory_stats.get("limit") or 0)
    memory_detail = memory_stats.get("stats") if isinstance(memory_stats.get("stats"), dict) else {}
    inactive_file = int(memory_detail.get("inactive_file") or memory_detail.get("total_inactive_file") or 0)
    memory_working_set = max(0, memory_usage - inactive_file) if inactive_file else memory_usage
    memory_percent = round((memory_working_set / memory_limit) * 100.0, 2) if memory_working_set and memory_limit else 0.0

    network_rx = 0
    network_tx = 0
    networks = stats.get("networks") if isinstance(stats.get("networks"), dict) else {}
    for item in networks.values():
        if not isinstance(item, dict):
            continue
        network_rx += int(item.get("rx_bytes") or 0)
        network_tx += int(item.get("tx_bytes") or 0)

    blk_read_bytes = 0
    blk_write_bytes = 0
    blkio_stats = stats.get("blkio_stats") if isinstance(stats.get("blkio_stats"), dict) else {}
    for item in blkio_stats.get("io_service_bytes_recursive") or []:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").strip().lower()
        value = int(item.get("value") or 0)
        if op == "read":
            blk_read_bytes += value
        elif op == "write":
            blk_write_bytes += value

    return {
        "cpuPercent": cpu_percent,
        "cpuPercentSingleCore": cpu_percent_single_core,
        "cpuCount": cpu_count,
        "memoryUsedBytes": memory_working_set,
        "memoryUsageBytes": memory_usage,
        "memoryLimitBytes": memory_limit,
        "memoryPercent": memory_percent,
        "netRxBytes": network_rx,
        "netTxBytes": network_tx,
        "blkReadBytes": blk_read_bytes,
        "blkWriteBytes": blk_write_bytes,
    }


def infer_port_access(host_port: int, container_port: int, proto: str, image: str = "", name: str = "") -> dict:
    ports = [int(host_port or 0), int(container_port or 0)]
    service = ""
    mode = "copy"
    scheme = "http"
    for port in ports:
        hint = SERVICE_PORT_HINTS.get(port)
        if hint:
            service, hint_scheme = hint
            if service == "web":
                mode = "web"
                scheme = hint_scheme
            elif hint_scheme in {"http", "https"}:
                mode = "web"
                scheme = hint_scheme
            else:
                mode = "copy"
            break
    haystack = f"{image} {name}".lower()
    if not service and any(keyword in haystack for keyword in WEB_IMAGE_HINTS):
        service = "web"
        mode = "web"
    if proto == "udp" and service != "web":
        mode = "copy"
    return {"service": service or "unknown", "accessMode": mode, "scheme": scheme}


def sanitize_docker_icon(value: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    max_chars = max(64 * 1024, MAX_DOCKER_ICON_DATA_CHARS)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    if not cleaned.startswith("data:image/"):
        return ""
    header, sep, payload = cleaned.partition(",")
    if not sep:
        return ""
    mime = header[5:].split(";", 1)[0].lower()
    if mime not in {"image/png", "image/jpeg", "image/webp"}:
        return ""
    try:
        base64.b64decode(payload, validate=True)
    except Exception:
        return ""
    if len(payload) > max_chars:
        return ""
    return cleaned


def docker_port_probe_key(port: int, path: str = "/") -> str:
    cleaned_path = normalize_docker_path(path or "/") or "/"
    return f"{int(port)}:{cleaned_path}"


def probe_web_endpoint(host: str, port: int, path: str = "/") -> dict:
    cleaned_host = str(host or "").strip() or "127.0.0.1"
    cleaned_path = normalize_docker_path(path or "/") or "/"
    results = []
    for scheme in ("http", "https"):
        url = f"{scheme}://{cleaned_host}:{int(port)}{cleaned_path}"
        try:
            request = urllib.request.Request(url, method="GET", headers={"user-agent": "nas-traffic-lens-probe/1.0"})
            with urllib.request.urlopen(request, timeout=max(0.2, min(5.0, DOCKER_WEB_PROBE_TIMEOUT))) as response:
                content_type = response.headers.get("content-type", "")
                return {
                    "ok": True,
                    "isWeb": True,
                    "scheme": scheme,
                    "status": response.status,
                    "contentType": content_type,
                    "url": url,
                    "checkedAt": int(now()),
                }
        except Exception as exc:
            results.append(f"{scheme}: {str(exc)[:120]}")
    return {
        "ok": True,
        "isWeb": False,
        "scheme": "http",
        "status": None,
        "contentType": "",
        "detail": "; ".join(results),
        "checkedAt": int(now()),
    }


def normalize_docker_path(value: str) -> str:
    cleaned = str(value or "").strip()[:300]
    if not cleaned:
        return ""
    if cleaned.startswith(("http://", "https://")):
        return ""
    return cleaned if cleaned.startswith("/") else f"/{cleaned}"


def docker_port_label_key(container_name: str, proto: str, host_port: int) -> str:
    return f"container:{container_name}:{proto}:{int(host_port)}"


def sanitize_docker_port(port: DockerPortPayload, container_id: str, container_name: str) -> Optional[dict]:
    proto = str(port.proto or "tcp").strip().lower()
    if proto not in {"tcp", "udp"}:
        proto = "tcp"
    host_port = int(port.hostPort or 0)
    container_port = int(port.containerPort or host_port or 0)
    if not host_port or host_port < 1 or host_port > 65535:
        return None
    if container_port < 0 or container_port > 65535:
        container_port = host_port
    name = str(container_name or container_id or "unknown").strip().lstrip("/")[:120] or "unknown"
    key = docker_port_label_key(name, proto, host_port)
    inferred = infer_port_access(host_port, container_port, proto, name=name)
    service = normalize_service_name(port.service) or inferred["service"]
    access_mode = normalize_access_mode(port.accessMode)
    if access_mode == "auto":
        access_mode = inferred["accessMode"]
    scheme = normalize_docker_scheme(port.scheme or inferred["scheme"])
    return {
        "id": str(container_id or "").strip()[:12],
        "name": name,
        "hostPort": host_port,
        "containerPort": container_port or host_port,
        "proto": proto,
        "labelKey": key,
        "label": str(port.label or "").strip()[:120],
        "service": service,
        "accessMode": access_mode,
        "scheme": scheme,
        "path": normalize_docker_path(port.path),
        "enabled": bool(port.enabled),
        "manual": bool(port.manual),
    }


def sanitize_docker_overrides(payload: DockerContainerPortsPayload) -> dict:
    container_id = str(payload.containerId or "").strip()[:12]
    container_name = str(payload.containerName or "").strip().lstrip("/")[:120]
    key = docker_container_key(container_id, container_name)
    if not key:
        raise ValueError("missing container")
    icon_key = str(payload.iconKey or "").strip().lower()[:64]
    if icon_key and not get_docker_icon(icon_key):
        raise ValueError("unknown builtin docker icon")
    ports = []
    seen = set()
    for raw_port in payload.ports:
        item = sanitize_docker_port(raw_port, container_id, container_name or container_id)
        if not item or not item.get("enabled"):
            continue
        port_key = (item["proto"], item["hostPort"])
        if port_key in seen:
            continue
        seen.add(port_key)
        ports.append(item)
    return {
        "key": key,
        "containerId": container_id,
        "containerName": container_name,
        "icon": sanitize_docker_icon(payload.icon),
        "iconKey": icon_key,
        "ports": sorted(ports, key=lambda row: (row.get("hostPort", 0), row.get("proto", ""))),
    }


def alert_settings_from_rules(rules: List[dict]) -> dict:
    result = {"highWanTxBps": 0, "highWanTxSeconds": 0, "stageWanTxBytes": 0, "dailyWanTxBytes": 0}
    for rule in rules:
        if not rule.get("enabled"):
            continue
        metric = rule.get("metric")
        if metric == "wan_tx_bps":
            result["highWanTxBps"] = int(rule.get("threshold") or 0)
            result["highWanTxSeconds"] = int(rule.get("durationSeconds") or 0)
        elif metric == "stage_wan_tx_bytes":
            result["stageWanTxBytes"] = int(rule.get("threshold") or 0)
        elif metric == "daily_wan_tx_bytes":
            result["dailyWanTxBytes"] = int(rule.get("threshold") or 0)
    return result


def rules_from_alert_settings(settings: AlertSettings) -> List[dict]:
    rules = default_monitor_rules()
    for rule in rules:
        if rule["metric"] == "wan_tx_bps":
            rule["threshold"] = max(0, int(settings.highWanTxBps or 0))
            rule["durationSeconds"] = max(0, int(settings.highWanTxSeconds or 0))
            rule["enabled"] = rule["threshold"] > 0
        elif rule["metric"] == "stage_wan_tx_bytes":
            rule["threshold"] = max(0, int(settings.stageWanTxBytes or 0))
            rule["enabled"] = rule["threshold"] > 0
        elif rule["metric"] == "daily_wan_tx_bytes":
            rule["threshold"] = max(0, int(settings.dailyWanTxBytes or 0))
            rule["enabled"] = rule["threshold"] > 0
    return rules


def empty_docker_overrides() -> dict:
    return {"containers": {}}


def empty_container_protection_rules() -> dict:
    return {"rules": []}


def docker_override_for(overrides: dict, container_id: str, container_name: str) -> dict:
    containers = overrides.get("containers") if isinstance(overrides, dict) else {}
    if not isinstance(containers, dict):
        return {}
    for key in (docker_container_key(container_id, container_name), str(container_id or "")[:12], str(container_name or "").lstrip("/")):
        if key and isinstance(containers.get(key), dict):
            return containers[key]
    return {}


def normalize_override_port(raw: dict, container_id: str, container_name: str) -> Optional[dict]:
    try:
        return sanitize_docker_port(DockerPortPayload(**raw), container_id, container_name)
    except Exception:
        return None


def merge_container_ports(
    automatic_ports: List[dict],
    override: dict,
    container_id: str,
    container_name: str,
    web_probes: Optional[dict] = None,
) -> List[dict]:
    merged: Dict[Tuple[str, int], dict] = {}
    manual_keys = set()
    icon = sanitize_docker_icon(override.get("icon") or "")
    web_probes = web_probes or {}
    for raw in override.get("ports") or []:
        item = normalize_override_port(raw, container_id, container_name)
        if not item or not item.get("enabled", True):
            continue
        item["manual"] = True
        merged[(item["proto"], int(item["hostPort"]))] = item
        manual_keys.add((item["proto"], int(item["hostPort"])))

    for item in automatic_ports:
        key = (item.get("proto"), int(item.get("hostPort") or 0))
        if key in manual_keys:
            manual = merged[key]
            item = {
                **item,
                "label": manual.get("label", item.get("label", "")),
                "service": manual.get("service", item.get("service", "unknown")),
                "scheme": manual.get("scheme", item.get("scheme", "http")),
                "path": manual.get("path", item.get("path", "")),
                "accessMode": manual.get("accessMode", item.get("accessMode", "copy")),
                "manual": False,
            }
        merged[key] = item
    result = sorted(merged.values(), key=lambda row: (row.get("hostPort", 0), row.get("proto", "")))
    if icon:
        for item in result:
            item["containerIcon"] = icon
    for item in result:
        probe = web_probes.get(docker_port_probe_key(int(item.get("hostPort") or 0), item.get("path") or "/"))
        if isinstance(probe, dict):
            item["webProbe"] = probe
            if item.get("accessMode") != "hidden":
                item["accessMode"] = "web" if probe.get("isWeb") else "copy"
                if probe.get("isWeb") and probe.get("scheme"):
                    item["scheme"] = probe.get("scheme")
    return result


def discover_containers(
    labels: Dict[str, str],
    overrides: Optional[dict] = None,
    stats_cache: Optional[dict] = None,
    protection_rules: Optional[List[dict]] = None,
    protection_states: Optional[dict] = None,
    web_probes: Optional[dict] = None,
) -> Tuple[Dict[Tuple[str, int], dict], List[dict]]:
    ports: Dict[Tuple[str, int], dict] = {}
    rows: List[dict] = []
    overrides = overrides or empty_docker_overrides()
    stats_cache = stats_cache or {}
    protection_rules = protection_rules or []
    protection_states = protection_states or {}
    if not ENABLE_DOCKER_DISCOVERY:
        for override in (overrides.get("containers") or {}).values():
            if not isinstance(override, dict):
                continue
            container_id = str(override.get("containerId") or "")[:12]
            name = str(override.get("containerName") or container_id or "manual").lstrip("/")
            container_ports = merge_container_ports([], override, container_id, name, web_probes)
            state = next(
                (
                    protection_states.get(str(rule.get("id") or ""))
                    for rule in protection_rules
                    if str(rule.get("containerId") or "").strip()[:12] == container_id and bool(rule.get("enabled"))
                ),
                {},
            )
            for item in container_ports:
                ports[(item["proto"], int(item["hostPort"]))] = item
            custom_icon = sanitize_docker_icon(override.get("icon") or "")
            builtin_icon = get_docker_icon(override.get("iconKey") or "") or match_docker_icon(name=name)
            rows.append(
                {
                    "id": container_id or name,
                    "name": name,
                    "image": "",
                    "state": "manual",
                    "status": "手动端口配置",
                    "created": 0,
                    "networkMode": "manual",
                    "iconKey": "custom" if custom_icon else builtin_icon.get("key", ""),
                    "iconSource": "custom" if custom_icon else builtin_icon.get("source", ""),
                    "containerIcon": custom_icon or builtin_icon.get("dataUrl", ""),
                    "ports": container_ports,
                    "protection": {
                        "enabled": any(
                            str(rule.get("containerId") or "").strip()[:12] == container_id and bool(rule.get("enabled"))
                            for rule in protection_rules
                        ),
                        "rules": [
                            rule
                            for rule in protection_rules
                            if str(rule.get("containerId") or "").strip()[:12] == container_id
                        ],
                        "state": state or {},
                    },
                    "manualOnly": True,
                }
            )
        rows.sort(key=lambda row: (row.get("name", ""), row.get("id", "")))
        return ports, rows
    containers = docker_api_get("/containers/json")
    if not isinstance(containers, list):
        return ports, rows

    for container in containers:
        if not isinstance(container, dict):
            continue
        try:
            cid = str(container.get("Id") or "")[:12]
            names = container.get("Names") or []
            raw_name = str(names[0]) if names else cid
            name = raw_name.lstrip("/") or cid or "unknown"
            image = str(container.get("Image") or "")
            container_labels = container.get("Labels") if isinstance(container.get("Labels"), dict) else {}
            compose_project, compose_service = docker_compose_identity(container_labels)
            compose_number = str(container_labels.get("com.docker.compose.container-number") or "").strip()[:32]
            state = str(container.get("State") or "")
            status = str(container.get("Status") or "")
            created = int(container.get("Created") or 0)
            host_config = container.get("HostConfig") if isinstance(container.get("HostConfig"), dict) else {}
            network_mode = str(host_config.get("NetworkMode") or "")
            container_ports = []
            for proto, host_port, container_port in parse_docker_api_ports(container.get("Ports") or []):
                key = docker_port_label_key(name, proto, host_port)
                inferred = infer_port_access(host_port, container_port, proto, image=image, name=name)
                item = {
                    "id": cid,
                    "name": name,
                    "image": image,
                    "hostPort": host_port,
                    "containerPort": container_port,
                    "proto": proto,
                    "labelKey": key,
                    "label": labels.get(key, ""),
                    "service": inferred["service"],
                    "accessMode": inferred["accessMode"],
                    "scheme": inferred["scheme"],
                    "path": "",
                    "manual": False,
                }
                container_ports.append(item)
            override = docker_override_for(overrides, cid, name)
            container_ports = merge_container_ports(container_ports, override, cid, name, web_probes)
            for item in container_ports:
                ports[(item["proto"], int(item["hostPort"]))] = item
            stats = stats_cache.get(cid) or {}
            custom_icon = sanitize_docker_icon((override or {}).get("icon") or "")
            builtin_icon = get_docker_icon((override or {}).get("iconKey") or "") or match_docker_icon(
                name=name,
                image=image,
                compose_service=compose_service,
            )
            row_identity = {
                "id": cid,
                "name": name,
                "composeProject": compose_project,
                "composeService": compose_service,
                "composeContainerNumber": compose_number,
                "state": state,
            }
            protection_rule_rows = [rule for rule in protection_rules if container_rule_matches_row(rule, row_identity)]
            protection_state = next(
                (
                    row_protection_state(rule, protection_states, row_identity)
                    for rule in protection_rule_rows
                    if protection_states.get(str(rule.get("id") or ""))
                ),
                {},
            )
            rows.append(
                {
                    "id": cid,
                    "name": name,
                    "image": image,
                    "composeProject": compose_project,
                    "composeService": compose_service,
                    "composeContainerNumber": compose_number,
                    "state": state,
                    "status": status,
                    "created": created,
                    "networkMode": network_mode,
                    **stats,
                    "uptimeSeconds": max(0, int(now()) - created) if created else None,
                    "iconKey": "custom" if custom_icon else builtin_icon.get("key", ""),
                    "iconSource": "custom" if custom_icon else builtin_icon.get("source", ""),
                    "containerIcon": custom_icon or builtin_icon.get("dataUrl", ""),
                    "ports": container_ports,
                    "protection": {
                        "enabled": any(bool(rule.get("enabled")) for rule in protection_rule_rows),
                        "rules": protection_rule_rows,
                        "state": protection_state or {},
                    },
                }
            )
        except Exception as exc:
            print(f"skip docker container metadata: {exc}", flush=True)
    rows.sort(key=lambda row: (row.get("name", ""), row.get("id", "")))
    return ports, rows


def discover_container_ports(labels: Dict[str, str], overrides: Optional[dict] = None) -> Dict[Tuple[str, int], dict]:
    ports, _rows = discover_containers(labels, overrides)
    return ports


def docker_api_request(method: str, path: str, body: bytes = b"", timeout: float = 2.0, max_bytes: int = DOCKER_API_MAX_BYTES) -> dict:
    headers = [
        f"{method.upper()} {path} HTTP/1.1",
        "Host: docker",
        "Connection: close",
    ]
    if body:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(body)}")
    request = ("\r\n".join(headers) + "\r\n\r\n").encode() + body
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(DOCKER_SOCKET)
            sock.sendall(request)
            chunks = []
            total_bytes = 0
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                total_bytes += len(data)
                if total_bytes > max(65536, max_bytes):
                    return {"ok": False, "status": 0, "json": None, "body": "", "detail": "docker api response too large"}
    except OSError as exc:
        return {"ok": False, "status": 0, "json": None, "body": "", "detail": str(exc)}
    raw = b"".join(chunks)
    header, _, body = raw.partition(b"\r\n\r\n")
    status_line = header.splitlines()[0] if header else b""
    status = 0
    try:
        status = int(status_line.split()[1])
    except (IndexError, ValueError):
        status = 0
    decoded = dechunk_http_body(body).decode(errors="ignore")
    parsed = None
    try:
        parsed = json.loads(decoded) if decoded.strip() else None
    except json.JSONDecodeError:
        parsed = None
    return {"ok": 200 <= status < 300, "status": status, "json": parsed, "body": decoded[:4000], "detail": ""}


def docker_api_get(path: str):
    result = docker_api_request("GET", path, timeout=5.0 if "/stats?" in path else 2.0)
    if not result.get("ok"):
        return []
    return result.get("json") if result.get("json") is not None else []


def dechunk_http_body(body: bytes) -> bytes:
    if b"\r\n" not in body:
        return body
    output = bytearray()
    rest = body
    while rest:
        line, sep, tail = rest.partition(b"\r\n")
        if not sep:
            return body
        try:
            size = int(line.split(b";", 1)[0], 16)
        except ValueError:
            return body
        if size == 0:
            return bytes(output)
        output.extend(tail[:size])
        rest = tail[size + 2 :]
    return bytes(output)


def parse_docker_api_ports(items: List[dict]) -> List[Tuple[str, int, int]]:
    found: List[Tuple[str, int, int]] = []
    for item in items:
        try:
            public_port = item.get("PublicPort")
            private_port = item.get("PrivatePort")
            proto = str(item.get("Type") or "tcp").lower()
            if public_port and private_port:
                found.append((proto, int(public_port), int(private_port)))
        except (AttributeError, TypeError, ValueError):
            continue
    return found


def parse_docker_ports(text: str) -> List[Tuple[str, int, int]]:
    found: List[Tuple[str, int, int]] = []
    if not text:
        return found
    for chunk in text.split(","):
        item = chunk.strip()
        if not item or "/" not in item:
            continue
        proto = item.rsplit("/", 1)[1].strip().lower()
        left = item.rsplit("/", 1)[0]
        try:
            if "->" in left:
                host, container = left.split("->", 1)
                host_port = int(host.rsplit(":", 1)[-1])
                container_port = int(container.rsplit(":", 1)[-1])
            else:
                host_port = int(left.rsplit(":", 1)[-1])
                container_port = host_port
        except ValueError:
            continue
        found.append((proto, host_port, container_port))
    return found


def unique_containers(items: List[dict]) -> List[dict]:
    seen = {}
    for item in items:
        key = item.get("labelKey") or f"{item.get('name')}:{item.get('proto')}:{item.get('hostPort')}"
        seen[key] = item
    return sorted(seen.values(), key=lambda row: (row.get("name", ""), row.get("hostPort", 0)))


DOCKER_STATS_FIELDS = {
    "cpuPercent",
    "cpuPercentSingleCore",
    "cpuCount",
    "memoryUsedBytes",
    "memoryUsageBytes",
    "memoryLimitBytes",
    "netRxBytes",
    "netTxBytes",
}


def docker_container_lookup_keys(row: dict) -> List[str]:
    values = [
        row.get("id"),
        str(row.get("id") or "")[:12],
        row.get("name"),
        docker_container_key(row.get("id") or "", row.get("name") or ""),
    ]
    seen = []
    for value in values:
        cleaned = str(value or "").strip().lstrip("/")
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def docker_container_summary(row: dict) -> dict:
    ports = row.get("ports") or []
    return {
        key: value
        for key, value in row.items()
        if key not in {"ports", *DOCKER_STATS_FIELDS}
    } | {
        "portCount": len(ports),
        "hasIcon": bool(row.get("containerIcon")),
        "protection": row.get("protection") or {},
    }


def serialize_docker_container_detail(row: dict) -> dict:
    return {
        key: value
        for key, value in row.items()
        if key not in DOCKER_STATS_FIELDS
    }


def normalize_interface_view(value: str) -> str:
    cleaned = str(value or "physical").strip().lower()
    return cleaned if cleaned in INTERFACE_VIEW_MODES else "physical"


def interface_in_view(item: dict, view: str) -> bool:
    if view == "all":
        return True
    detail = item.get("detail") or {}
    if view == "captured":
        return bool(detail.get("captured"))
    if view == "virtual":
        return bool(detail.get("virtual"))
    return bool(detail.get("captured") or detail.get("defaultRoute") or not detail.get("virtual"))


def filter_interfaces(interfaces: dict, view: str) -> dict:
    if view == "all":
        return interfaces
    filtered = {name: item for name, item in interfaces.items() if interface_in_view(item, view)}
    return filtered or interfaces


def filter_rates(rates: dict, interface_names: set) -> dict:
    if not interface_names:
        return rates
    return {name: value for name, value in rates.items() if name in interface_names}


def summarize_interfaces(interfaces: dict, rates: dict) -> dict:
    summary = {
        "wan": {"rxBps": 0, "txBps": 0, "rxBytes": 0, "txBytes": 0},
        "lan": {"rxBps": 0, "txBps": 0, "rxBytes": 0, "txBytes": 0},
        "system": {"rxBps": 0, "txBps": 0, "rxBytes": 0, "txBytes": 0},
        "interfaces": {
            "total": len(interfaces),
            "up": 0,
            "captured": 0,
            "virtual": 0,
        },
    }
    for name, item in interfaces.items():
        detail = item.get("detail") or {}
        if detail.get("isUp"):
            summary["interfaces"]["up"] += 1
        if detail.get("captured"):
            summary["interfaces"]["captured"] += 1
        if detail.get("virtual"):
            summary["interfaces"]["virtual"] += 1

        rate = rates.get(name) or {}
        summary["system"]["rxBps"] += rate.get("systemRxBps", 0)
        summary["system"]["txBps"] += rate.get("systemTxBps", 0)
        summary["system"]["rxBytes"] += (item.get("system") or {}).get("rxBytes", 0)
        summary["system"]["txBytes"] += (item.get("system") or {}).get("txBytes", 0)

        for scope in ("wan", "lan"):
            scope_rate = (rate.get("scopes") or {}).get(scope) or {}
            scope_total = (item.get("scopes") or {}).get(scope) or {}
            summary[scope]["rxBps"] += scope_rate.get("rxBps", 0)
            summary[scope]["txBps"] += scope_rate.get("txBps", 0)
            summary[scope]["rxBytes"] += scope_total.get("rxBytes", 0)
            summary[scope]["txBytes"] += scope_total.get("txBytes", 0)
    return summary


def summarize_stage(
    stage_totals: Dict[str, Dict[str, Counter]],
    started_at: Optional[float],
    calibrated_stage_totals: Optional[Dict[str, Dict[str, Counter]]] = None,
) -> dict:
    summary = {
        "active": bool(started_at),
        "startedAt": started_at,
        "durationSeconds": max(0, int(now() - started_at)) if started_at else 0,
        "wan": empty_pair(),
        "lan": empty_pair(),
    }
    for scopes in list(stage_totals.values()) + list((calibrated_stage_totals or {}).values()):
        for scope in ("wan", "lan"):
            counter = scopes.get(scope)
            if not counter:
                continue
            snapshot = counter.snapshot()
            summary[scope]["rxBytes"] += snapshot.get("rxBytes", 0)
            summary[scope]["txBytes"] += snapshot.get("txBytes", 0)
    return summary


def go_connection_summary(go_data: dict, socket_summary: Optional[dict] = None) -> dict:
    conntrack = go_data.get("conntrackSummary") or {}
    if conntrack.get("available") and conntrack.get("total") is not None:
        return {
            "source": "conntrack",
            "available": True,
            "total": int(conntrack.get("total") or 0),
            "wan": int(conntrack.get("wan") or 0),
            "lan": int(conntrack.get("lan") or 0),
            "rawTotal": conntrack.get("rawTotal"),
            "countMode": conntrack.get("mode"),
            "mode": conntrack.get("mode"),
            "truncated": bool(conntrack.get("truncated")),
            "scannedLines": conntrack.get("scannedLines"),
        }
    if socket_summary and socket_summary.get("available"):
        return {
            "source": "socket",
            "available": True,
            "total": int(socket_summary.get("total") or 0),
            "wan": int(socket_summary.get("wan") or 0),
            "lan": int(socket_summary.get("lan") or 0),
        }
    capture = go_data.get("connectionSummary") or {}
    return {
        "source": "capture",
        "available": False,
        "total": int(capture.get("total") or 0),
        "wan": int(capture.get("wan") or 0),
        "lan": int(capture.get("lan") or 0),
    }


def calibration_scope_proportions(scope_deltas: dict) -> dict:
    wan = max(0, int(scope_deltas.get("wan") or 0))
    lan = max(0, int(scope_deltas.get("lan") or 0))
    total = wan + lan
    if total > 0:
        return {"wan": wan / total, "lan": lan / total}
    if SYSTEM_TRAFFIC_CALIBRATION_ASSUME_WAN:
        return {"wan": 1.0, "lan": 0.0}
    return {"wan": 0.0, "lan": 1.0}


def normalize_process_period(value: str) -> str:
    cleaned = str(value or "30s").strip().lower()
    return cleaned if cleaned in {"30s", "today", "1d", "3d", "7d", "30d", "custom"} else "30s"


def process_period_seconds(period: str) -> int:
    if period == "today":
        current = datetime.fromtimestamp(now())
        return max(60, int((current - current.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()))
    if period == "3d":
        return 3 * 86400
    if period == "7d":
        return 7 * 86400
    if period == "30d":
        return 30 * 86400
    return 86400


class TrafficCollector:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.protection_lock = threading.RLock()
        self.settings_lock = threading.RLock()
        self.history_lock = threading.RLock()
        self.docker_stats_locks = tuple(threading.Lock() for _ in range(32))
        self.db = TrafficDB(DB_PATH)
        self.iface_totals: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.calibrated_iface_totals: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.process_totals: Dict[str, Counter] = defaultdict(Counter)
        self.port_totals: Dict[str, Counter] = defaultdict(Counter)
        self.conn_totals: Dict[str, Counter] = defaultdict(Counter)
        self.history = deque(maxlen=max(10, min(MAX_RATE_HISTORY_POINTS, RETENTION_SECONDS)))
        self.process_recent: Dict[int, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.alerts = deque(maxlen=200)
        self.monitor_rules = default_monitor_rules()
        self.notification_channels = default_notification_channels()
        self.container_protection_rules = default_container_protection_rules()
        self.ai_settings = default_ai_settings()
        self.alert_settings = AlertSettings(**alert_settings_from_rules(self.monitor_rules))
        self.notify_settings = NotifySettings(
            channel=self.notification_channels[0]["type"],
            webhookUrl=self.notification_channels[0]["url"],
            webhookTimeout=self.notification_channels[0]["timeout"],
        )
        self.last_rates: Dict[str, dict] = {}
        self.stage_started_at: Optional[float] = None
        self.stage_totals: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.calibrated_stage_totals: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.sniffers: List[AsyncSniffer] = []
        self.packet_seen = 0
        self.capture_window_second = 0
        self.capture_window_events = 0
        self.capture_dropped_events = 0
        self.capture_sampled_events = 0
        self.capture_weighted_bytes = 0
        self.recorded_packet_events = 0
        self.last_hot_trim = 0.0
        self.socket_map: Dict[Tuple[str, str, str, int, int], dict] = {}
        self.last_socket_refresh = 0.0
        self.local_addresses = set()
        self.interface_details: Dict[str, dict] = {}
        self.capture_interfaces: List[str] = []
        self.container_ports: Dict[Tuple[str, int], dict] = {}
        self.container_rows: List[dict] = []
        self.container_rows_by_id: Dict[str, dict] = {}
        self.docker_stats_cache: Dict[str, dict] = {}
        self.docker_web_probe_cache: Dict[str, dict] = {}
        self.docker_overrides = empty_docker_overrides()
        self.container_status = {"enabled": ENABLE_DOCKER_DISCOVERY, "count": 0, "lastRefresh": None}
        self.last_container_refresh = 0.0
        self.container_refresh_lock = threading.Lock()
        self.conntrack_summary = {"available": False, "source": "capture", "total": None, "wan": None, "lan": None}
        self.last_conntrack_refresh = 0.0
        self.last_persist_totals: Optional[dict] = None
        self.last_persist_instance = None
        self.last_process_persist_totals: Optional[dict] = None
        self.go_collector_available = False
        self.last_go_sample = None
        self.last_process_instance = None
        self.high_tx_started_at: Optional[float] = None
        self.high_tx_alert_active = False
        self.stage_alert_active = False
        self.stage_paused_at: Optional[float] = None
        self.stage_accumulated_seconds = 0.0
        self.daily_alert_dates: Dict[str, str] = {}
        self.rule_states: Dict[str, dict] = {}
        self.container_protection_states: Dict[str, dict] = {}
        self.settings_recovery: List[dict] = []

    def start(self) -> None:
        if getattr(self, "started", False):
            return
        self.started = True
        conf.use_pcap = False
        self.db.start()
        self.load_saved_settings()
        self.local_addresses = get_local_addresses()
        self.refresh_interface_details()
        if not ENABLE_DOCKER_DISCOVERY and (self.docker_overrides.get("containers") or {}):
            self.refresh_container_ports()
        self.refresh_socket_map()
        self.refresh_conntrack_summary()
        if AUTO_START_STAGE and not self.stage_started_at:
            self.stage_started_at = now()
            self.stage_totals = defaultdict(lambda: defaultdict(Counter))
            self.stage_accumulated_seconds = 0.0

        # Probe Go collector; if available, delegate packet capture to it.
        go_available = self._probe_go_collector()
        self.go_collector_available = go_available
        if go_available:
            print("Go collector detected — delegating packet capture to Go backend", flush=True)
            if self.stage_started_at:
                go_stage_start()

        python_capture_enabled = ENABLE_PACKET_CAPTURE and COLLECTOR_PROFILE != "low" and COLLECTOR_MODE not in {"off", "golibpcap"}
        if python_capture_enabled and not go_available:
            for iface in self.capture_interfaces:
                sniffer = AsyncSniffer(iface=iface, prn=lambda packet, name=iface: self.handle_packet(name, packet), store=False)
                try:
                    sniffer.start()
                    self.sniffers.append(sniffer)
                except Exception as exc:
                    print(f"failed to start sniffer on {iface}: {exc}", flush=True)

        threading.Thread(target=self.rate_loop, daemon=True).start()
        threading.Thread(target=self.socket_loop, daemon=True).start()
        threading.Thread(target=self.interface_loop, daemon=True).start()
        threading.Thread(target=self.conntrack_loop, daemon=True).start()
        threading.Thread(target=self.protection_loop, daemon=True).start()

    def _probe_go_collector(self) -> bool:
        if not GO_COLLECTOR_ENABLED or not ENABLE_PACKET_CAPTURE or COLLECTOR_PROFILE == "low" or COLLECTOR_MODE in {"off", "python"}:
            return False
        try:
            return go_wait_for_probe()
        except Exception:
            return False

    def _merge_go_snapshot(self, go_data: dict, interface_view: str) -> dict:
        go_ifaces = filter_interfaces(go_data.get("interfaces") or {}, interface_view)
        go_rates = go_data.get("rates") or {}
        go_rates = filter_rates(go_rates, set(go_ifaces.keys()))
        go_stage = go_data.get("stage") or {}
        if not go_ifaces:
            return self._local_snapshot(interface_view)
        with self.lock:
            go_conn_summary = go_connection_summary(go_data, self.socket_counts())
            stage = go_stage or {
                "active": bool(self.stage_started_at),
                "startedAt": self.stage_started_at,
                "interfaces": self.stage_interface_snapshots(),
            }
            alerts = list(self.alerts)[-20:]
            capture_ifaces = list(self.capture_interfaces)
            container_status = dict(self.container_status)
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "timestamp": now(),
            "authEnabled": bool(DASHBOARD_PASSWORD),
            "interfaceView": interface_view,
            "captureInterfaces": capture_ifaces,
            "containerStatus": container_status,
            "rates": go_rates,
            "interfaces": go_ifaces,
            "connectionSummary": go_conn_summary,
            "stage": stage,
            "alerts": alerts,
            "alertSettings": self.alert_settings.model_dump(),
        }

    def _local_snapshot(self, interface_view: str) -> dict:
        totals = self.snapshot_totals(interface_view)
        with self.lock:
            stage = {
                "active": bool(self.stage_started_at),
                "startedAt": self.stage_started_at,
                "interfaces": self.stage_interface_snapshots(),
            }
            rates = filter_rates(self.last_rates, set(totals["interfaces"].keys()))
            alerts = list(self.alerts)[-20:]
            settings = self.alert_settings.model_dump()
            capture_interfaces = list(self.capture_interfaces)
            container_status = dict(self.container_status)

        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "timestamp": now(),
            "authEnabled": bool(DASHBOARD_PASSWORD),
            "interfaceView": interface_view,
            "captureInterfaces": capture_interfaces,
            "containerStatus": container_status,
            "rates": rates,
            "stage": stage,
            "alerts": alerts,
            "alertSettings": settings,
            **totals,
        }

    def load_saved_settings(self) -> None:
        self.settings_recovery = []
        alerts = self.db.get_setting("alerts")
        notify = self.db.get_setting("notify")
        rules = self.db.get_setting("monitor_rules")
        protection = self.db.get_setting("container_protection_rules")
        channels = self.db.get_setting("notification_channels")
        runtime = self.db.get_setting("runtime_settings")
        docker_overrides = self.db.get_setting("docker_overrides")
        saved_ai = self.db.get_setting("ai_settings")
        self.ai_settings = normalize_ai_settings(saved_ai, getattr(self, "ai_settings", default_ai_settings()))
        saved_monitor_rules, skipped_monitor_rules = load_saved_monitor_rules(rules)
        if saved_monitor_rules is not None:
            if saved_monitor_rules or not rules.get("rules"):
                self.monitor_rules = saved_monitor_rules
            if skipped_monitor_rules:
                self.settings_recovery.append({"key": "monitor_rules", "skipped": skipped_monitor_rules, "fallback": not bool(saved_monitor_rules)})
        elif alerts:
            try:
                self.monitor_rules = rules_from_alert_settings(AlertSettings(**alerts))
            except Exception as exc:
                print(f"ignore invalid saved alert settings: {exc}", flush=True)

        saved_protection_rules, skipped_protection_rules = load_saved_container_protection_rules(protection)
        if saved_protection_rules is not None:
            if saved_protection_rules or not protection.get("rules"):
                self.container_protection_rules = saved_protection_rules
            if skipped_protection_rules:
                self.settings_recovery.append({"key": "container_protection_rules", "skipped": skipped_protection_rules, "fallback": not bool(saved_protection_rules)})

        saved_channels, skipped_channels = load_saved_notification_channels(channels)
        if saved_channels is not None:
            if saved_channels or not channels.get("channels"):
                self.notification_channels = saved_channels
            if skipped_channels:
                self.settings_recovery.append({"key": "notification_channels", "skipped": skipped_channels, "fallback": not bool(saved_channels)})
        elif notify:
            try:
                legacy = NotifySettings(**notify)
                self.notification_channels[0].update(
                    {
                        "type": legacy.channel if legacy.channel in {"webhook", "iyuu", "meow"} else "webhook",
                        "enabled": bool(legacy.webhookUrl),
                        "url": legacy.webhookUrl,
                        "timeout": legacy.webhookTimeout,
                    }
                )
            except Exception as exc:
                print(f"ignore invalid saved notify settings: {exc}", flush=True)

        runtime_valid = True
        try:
            runtime_settings = RuntimeSettingsPayload(**(runtime or {}))
        except Exception as exc:
            print(f"ignore invalid saved runtime settings: {exc}", flush=True)
            runtime_settings = RuntimeSettingsPayload()
            runtime_valid = False
        apply_runtime_settings(runtime_settings)
        if hasattr(self, "container_status"):
            self.container_status["enabled"] = ENABLE_DOCKER_DISCOVERY

        if docker_overrides and isinstance(docker_overrides.get("containers"), dict):
            self.docker_overrides = docker_overrides

        if runtime is None:
            self.db.set_setting("runtime_settings", runtime_settings.model_dump())
        elif runtime_valid and isinstance(runtime, dict):
            migrated_runtime = {**runtime, **runtime_settings.model_dump()}
            if migrated_runtime != runtime:
                self.db.set_setting("runtime_settings", migrated_runtime)
        if rules is None:
            self.db.set_setting("monitor_rules", {"rules": self.monitor_rules})
        if channels is None:
            self.db.set_setting("notification_channels", {"channels": self.notification_channels})
        if protection is None:
            self.db.set_setting("container_protection_rules", {"rules": self.container_protection_rules})
        if saved_ai is None:
            self.db.set_setting("ai_settings", self.ai_settings)
        if self.settings_recovery:
            print(f"recovered saved settings with skipped records: {self.settings_recovery}", flush=True)
        self.sync_legacy_settings()

        self.container_protection_states = restore_states(
            self.db.get_setting("container_protection_states"),
            {rule["id"] for rule in self.container_protection_rules},
        )
        if release_legacy_restart_limits(self.container_protection_states, self.container_protection_rules):
            self.save_protection_states()
        saved_daily_dates = self.db.get_setting("monitor_daily_alert_dates")
        self.daily_alert_dates = saved_daily_dates if isinstance(saved_daily_dates, dict) else {}

    def sync_legacy_settings(self) -> None:
        self.alert_settings = AlertSettings(**alert_settings_from_rules(self.monitor_rules))
        primary = next((item for item in self.notification_channels if item.get("id") == "webhook"), None)
        primary = primary or (self.notification_channels[0] if self.notification_channels else default_notification_channels()[0])
        self.notify_settings = NotifySettings(
            channel=primary.get("type") or "webhook",
            webhookUrl=primary.get("url") or "",
            webhookTimeout=primary.get("timeout") or 5,
        )

    def normalize_container_stats(self, stats: dict) -> dict:
        memory_limit = max(0, int(stats.get("memoryLimitBytes") or 0))
        memory_used = max(0, int(stats.get("memoryUsedBytes") or 0))
        memory_usage = max(memory_used, int(stats.get("memoryUsageBytes") or 0))
        memory_percent = stats.get("memoryPercent")
        if memory_percent is None:
            memory_percent = round((memory_used / memory_limit) * 100.0, 2) if memory_limit and memory_used else 0.0
        blk_read = max(0, int(stats.get("blkReadBytes") or 0))
        blk_write = max(0, int(stats.get("blkWriteBytes") or 0))
        blk_io = max(0, int(stats.get("blkIoBytes") or 0)) or (blk_read + blk_write)
        normalized = {
            "cpuPercent": float(stats.get("cpuPercent") or 0),
            "memoryUsedBytes": memory_used,
            "memoryUsageBytes": memory_usage,
            "memoryLimitBytes": memory_limit,
            "memoryPercent": float(memory_percent or 0),
            "netRxBytes": max(0, int(stats.get("netRxBytes") or 0)),
            "netTxBytes": max(0, int(stats.get("netTxBytes") or 0)),
            "blkReadBytes": blk_read,
            "blkWriteBytes": blk_write,
            "blkIoBytes": blk_io,
            **{key: float(stats[key]) for key in ("blkReadBps", "blkWriteBps", "blkIoBps") if stats.get(key) is not None},
        }
        # cpuPercent is whole-machine CPU %; these two keep the previous Docker-style
        # per-single-core scale and the core count available for display when sampled.
        if stats.get("cpuPercentSingleCore") is not None:
            normalized["cpuPercentSingleCore"] = float(stats["cpuPercentSingleCore"])
        if stats.get("cpuCount") is not None:
            normalized["cpuCount"] = int(stats["cpuCount"])
        return normalized

    def container_protection_metric_value(self, state: dict, stats: dict, metric: str, timestamp: float) -> float:
        if metric == "cpuPercent":
            # Protection thresholds are whole-machine CPU % (all cores summed), matching
            # the host CPU meter rather than Docker's per-single-core convention.
            return float(stats.get("cpuPercent") or 0)
        if metric == "memoryPercent":
            return float(stats.get("memoryPercent") or 0)
        if metric == "memoryUsedBytes":
            return float(stats.get("memoryUsedBytes") or 0)
        if metric in {"blkReadBps", "blkReadBytes"}:
            if stats.get("blkReadBps") is not None:
                return float(stats.get("blkReadBps") or 0)
            metric_state = state.setdefault("metrics", {}).setdefault(metric, {})
            current = float(stats.get("blkReadBytes") or 0)
            previous = metric_state.get("sampleValue")
            previous_at = metric_state.get("sampleAt")
            metric_state["sampleValue"] = current
            metric_state["sampleAt"] = timestamp
            if previous is None or previous_at is None or timestamp <= float(previous_at or 0):
                return 0.0
            return max(0.0, (current - float(previous)) / max(0.001, timestamp - float(previous_at)))
        if metric in {"blkWriteBps", "blkWriteBytes"}:
            if stats.get("blkWriteBps") is not None:
                return float(stats.get("blkWriteBps") or 0)
            metric_state = state.setdefault("metrics", {}).setdefault(metric, {})
            current = float(stats.get("blkWriteBytes") or 0)
            previous = metric_state.get("sampleValue")
            previous_at = metric_state.get("sampleAt")
            metric_state["sampleValue"] = current
            metric_state["sampleAt"] = timestamp
            if previous is None or previous_at is None or timestamp <= float(previous_at or 0):
                return 0.0
            return max(0.0, (current - float(previous)) / max(0.001, timestamp - float(previous_at)))
        if metric in {"blkIoBps", "blkIoBytes"}:
            if stats.get("blkIoBps") is not None:
                return float(stats.get("blkIoBps") or 0)
            metric_state = state.setdefault("metrics", {}).setdefault(metric, {})
            current = float(stats.get("blkIoBytes") or 0)
            previous = metric_state.get("sampleValue")
            previous_at = metric_state.get("sampleAt")
            metric_state["sampleValue"] = current
            metric_state["sampleAt"] = timestamp
            if previous is None or previous_at is None or timestamp <= float(previous_at or 0):
                return 0.0
            return max(0.0, (current - float(previous)) / max(0.001, timestamp - float(previous_at)))
        return 0.0

    def docker_container_action(self, container_id: str, action: str) -> dict:
        selected = str(container_id or "").strip().lstrip("/")[:12]
        selected_action = str(action or "").strip().lower()
        if not selected:
            return {"ok": False, "detail": "missing container id"}
        if selected_action not in {"restart", "stop"}:
            return {"ok": False, "detail": "unsupported action"}
        result = docker_api_request("POST", f"/containers/{selected}/{selected_action}?t=10", timeout=30.0)
        if not result.get("ok"):
            detail = result.get("detail") or result.get("body") or f"docker {selected_action} failed"
            return {"ok": False, "detail": detail, "status": result.get("status")}
        with self.lock:
            self.docker_stats_cache.pop(selected, None)
            self.last_container_refresh = 0.0
        return {"ok": True, "action": selected_action, "status": result.get("status")}

    def resolve_container_protection_target(self, rule: dict) -> Optional[dict]:
        self.refresh_container_ports()
        with self.lock:
            rows = list(self.container_rows)
            by_id = dict(self.container_rows_by_id)
        for row in rows:
            if container_rule_matches_row(rule, row):
                return {
                    "id": str(row.get("id") or "").strip()[:12],
                    "name": str(row.get("name") or "").strip().lstrip("/"),
                    "composeProject": str(row.get("composeProject") or "").strip(),
                    "composeService": str(row.get("composeService") or "").strip(),
                }
        selected = str(rule.get("containerId") or "").strip().lstrip("/")[:12]
        row = by_id.get(selected)
        if row:
            return {
                "id": str(row.get("id") or "").strip()[:12],
                "name": str(row.get("name") or "").strip().lstrip("/"),
                "composeProject": str(row.get("composeProject") or "").strip(),
                "composeService": str(row.get("composeService") or "").strip(),
            }
        return {"id": selected, "name": str(rule.get("containerName") or selected), "composeProject": "", "composeService": ""} if selected else None

    def resolve_container_protection_targets(self, rule: dict) -> List[dict]:
        if rule.get("targetMode", "single") == "single":
            target = self.resolve_container_protection_target(rule)
            return [target] if target else []
        self.refresh_container_ports()
        with self.lock:
            rows = list(self.container_rows)
        rows = [row for row in rows if row.get("state", "running") == "running"]
        targets = []
        if rule.get("targetMode") == "selected":
            changed = False
            for target in rule.get("containers") or []:
                cid = str(target.get("containerId") or "")[:12]
                row = next((row for row in rows if cid and cid == str(row.get("id") or "")[:12]), None)
                row = row or next((row for row in rows if target.get("containerName") and target["containerName"] == row.get("name")), None)
                if row is None:
                    compose_rows = [row for row in rows if target.get("composeProject") and target.get("composeService")
                                    and target["composeProject"] == row.get("composeProject") and target["composeService"] == row.get("composeService")]
                    if target.get("composeContainerNumber"):
                        compose_rows = [row for row in compose_rows if target["composeContainerNumber"] == row.get("composeContainerNumber")]
                    elif target.get("containerId") or target.get("containerName"):
                        compose_rows = []
                    row = compose_rows[0] if len(compose_rows) == 1 else None
                state_key = target_state_key({"id": target.get("containerId"), "name": target.get("containerName"),
                                               "composeProject": target.get("composeProject"), "composeService": target.get("composeService"),
                                               "composeContainerNumber": target.get("composeContainerNumber")})
                if row:
                    if not any(item.get("id") == row.get("id") for item in targets):
                        targets.append({**{key: row.get(key) or "" for key in ("id", "name", "composeProject", "composeService", "composeContainerNumber")}, "stateKey": state_key})
                    if cid != str(row.get("id") or "")[:12]:
                        target["containerId"] = str(row.get("id") or "")[:12]
                        changed = True
                else:
                    targets.append({"id": target.get("containerId") or "", "name": target.get("containerName") or "",
                                    "composeProject": target.get("composeProject") or "",
                                    "composeService": target.get("composeService") or "", "stateKey": state_key, "missing": True})
            if changed:
                self.db.set_setting("container_protection_rules", {"rules": self.container_protection_rules})
        else:
            targets = [{key: row.get(key) or "" for key in ("id", "name", "composeProject", "composeService", "composeContainerNumber")} for row in rows]
        return targets

    def match_container_protection(self, rule: dict, stats: dict, timestamp: float, state: Optional[dict] = None) -> Tuple[bool, float, List[dict], List[dict], bool]:
        rule_id = str(rule.get("id") or "").strip()
        if state is None:
            state = self.container_protection_states.setdefault(rule_id, new_state())
        conditions = [condition for condition in (rule.get("conditions") or []) if isinstance(condition, dict)]
        logic = str(rule.get("logic") or "and").lower()
        ready = []
        hot = []
        details = []
        for index, condition in enumerate(conditions):
            metric = str(condition.get("metric") or "cpuPercent").strip()
            threshold = int(condition.get("threshold") or 0)
            duration = max(0, int(condition.get("durationSeconds") or 0))
            if threshold <= 0:
                continue
            metric_state = state["metrics"].setdefault(f"{index}:{metric}", {"startedAt": None, "active": False})
            value = self.container_protection_metric_value(metric_state, stats, metric, timestamp)
            operator = str(condition.get("operator") or "gte").strip().lower()
            is_hot = value >= threshold if operator != "lte" else value <= threshold
            if is_hot:
                hot.append(metric)
                if metric_state.get("startedAt") is None:
                    metric_state["startedAt"] = timestamp
                sustained = max(0.0, timestamp - float(metric_state.get("startedAt") or timestamp))
                metric_state["active"] = sustained >= duration
                if metric_state["active"]:
                    ready.append(metric)
            else:
                metric_state["startedAt"] = None
                metric_state["active"] = False
            details.append(
                {
                    "metric": metric,
                    "value": value,
                    "threshold": threshold,
                    "durationSeconds": duration,
                    "hot": is_hot,
                    "ready": bool(metric_state.get("active")),
                }
            )
        if not details:
            return False, 0.0, [], [], False
        if logic == "or":
            matched = bool(ready)
        else:
            matched = len(ready) == len(details) and len(details) > 0
        value = max((item["value"] for item in details), default=0.0)
        return matched, value, ready, details, bool(hot)

    def evaluate_container_protection(self, timestamp: float) -> List[dict]:
        with self.protection_lock:
            return self._evaluate_container_protection(timestamp)

    def save_protection_states(self) -> None:
        result = self.db.set_setting("container_protection_states", durable_states(
            self.container_protection_states, {rule["id"] for rule in self.container_protection_rules},
        ))
        if not result.get("ok"):
            raise RuntimeError("could not persist protection state")

    def reset_container_protection(self, rule_id: str) -> dict:
        with self.protection_lock:
            if not any(rule.get("id") == rule_id for rule in self.container_protection_rules):
                raise HTTPException(status_code=404, detail="rule not found")
            previous = self.container_protection_states.pop(rule_id, None)
            try:
                self.save_protection_states()
            except Exception:
                if previous is not None:
                    self.container_protection_states[rule_id] = previous
                raise
        self.record_alert("protection_reset", "info", "容器保护计数已手动重置", 0, 0, {"id": rule_id})
        return self.get_settings()

    def _evaluate_container_protection(self, timestamp: float) -> List[dict]:
        work = []
        groups = []
        single_groups = []
        for rule in list(self.container_protection_rules):
            if not rule.get("enabled"):
                continue
            targets = self.resolve_container_protection_targets(rule)
            group = self.container_protection_states.setdefault(rule["id"], new_state())
            multiple = rule.get("targetMode", "single") != "single"
            if multiple:
                prepare_group_states(group)
                groups.append((group, targets))
            if not targets:
                group.update(metrics={}, active=False, monitorStatus="missing", monitorReason="未找到运行中的目标容器")
            for target in targets:
                state = state_for_target(group, target, multiple)
                if not multiple and state is not group:
                    single_groups.append((group, state))
                cid = str(target.get("id") or "")[:12]
                if not multiple and cid and rule.get("containerId") != cid:
                    rule["containerId"] = cid
                    self.db.set_setting("container_protection_rules", {"rules": self.container_protection_rules})
                if state.get("containerId") != cid:
                    state.update(metrics={}, active=False)
                    state.pop("lastStatsAt", None)
                state.update(containerId=cid, containerName=target.get("name") or cid,
                             composeProject=target.get("composeProject") or "", composeService=target.get("composeService") or "")
                if target.get("missing") or not cid:
                    state.update(metrics={}, active=False, monitorStatus="missing", monitorReason="目标容器未运行或暂时不可见")
                    continue
                if state.get("locked"):
                    state.update(monitorStatus="locked", monitorReason=state.get("reason") or "等待手动重置")
                    continue
                work.append((rule, target, state))
        ids = list(dict.fromkeys(target["id"] for _, target, _ in work))
        # The monitoring cycle includes stats requests and graceful Docker actions.
        self.protection_sample_gap = max(15.0, DOCKER_STATS_CACHE_SECONDS * 3,
                                         (len(ids) + 3) // 4 * 5.0 + 5.0,
                                         getattr(self, "last_protection_cycle_seconds", 0) + 10.0)
        started = time.monotonic()
        def read_stats(cid, refresh=False):
            try:
                result = self.docker_container_stats(cid, refresh=True) if refresh else self.docker_container_stats(cid)
                if isinstance(result, dict) and result.get("ok") and not result.get("cachedAt"):
                    result = {**result, "sampledAt": timestamp + (max(0.0, time.monotonic() - started) if refresh else 0)}
                return result
            except Exception as exc:
                return {"ok": False, "detail": type(exc).__name__}
        samples = {}
        if ids:
            with ThreadPoolExecutor(max_workers=min(4, len(ids)), thread_name_prefix="docker-protection") as pool:
                samples = dict(zip(ids, pool.map(read_stats, ids)))
        actions = []
        acted = set()
        for rule, target, state in work:
            cid = target["id"]
            if cid in acted:
                state.update(metrics={}, active=False, monitorStatus="waiting", monitorReason="本轮已由其他规则执行动作")
                continue
            try:
                evaluation_at = timestamp + max(0.0, time.monotonic() - started)
                sample = samples[cid]
                if isinstance(sample, dict) and sample.get("ok") and sample.get("cachedAt") and evaluation_at - sample["cachedAt"] > max(10.0, DOCKER_STATS_CACHE_SECONDS * 2):
                    sample = read_stats(cid, refresh=True)
                    samples[cid] = sample
                    evaluation_at = timestamp + max(0.0, time.monotonic() - started)
                action = self._evaluate_container_protection_target(rule, target, state, sample, evaluation_at)
                if action:
                    actions.append(action)
                    acted.add(cid)
            except Exception as exc:
                state.update(metrics={}, active=False, monitorStatus="unavailable", monitorReason=type(exc).__name__)
                traceback.print_exc(file=sys.stderr)
        for group, targets in groups:
            current = [(group.get("containers") or {}).get(target_state_key(target), {}) for target in targets]
            for key, state in (group.get("containers") or {}).items():
                if key not in {target_state_key(target) for target in targets}:
                    state.update(metrics={}, active=False, monitorStatus="missing", monitorReason="目标容器未运行或暂时不可见")
            group.update(count=sum(int(state.get("count") or 0) for state in (group.get("containers") or {}).values()),
                         locked=bool(current) and all(state.get("locked") for state in current),
                         monitorStatus="monitoring" if current else "missing",
                         monitorReason=f"{len(current)} 个目标 · {sum(s.get('monitorStatus') in {'missing', 'unavailable', 'stale'} for s in current)} 个采样异常")
        for group, state in single_groups:
            group.update(state)
        self.last_protection_cycle_seconds = time.monotonic() - started
        return actions

    def _evaluate_container_protection_target(self, rule: dict, target: dict, state: dict,
                                              stats_result: dict, timestamp: float) -> Optional[dict]:
        container_id = str(target.get("id") or "")[:12]
        if not isinstance(stats_result, dict) or not stats_result.get("ok"):
            state.update(metrics={}, active=False, monitorStatus="unavailable", monitorReason=str((stats_result or {}).get("detail") or "Docker stats unavailable")[:240])
            return None
        sample_at = float(stats_result.get("cachedAt") or stats_result.get("sampledAt") or timestamp)
        if timestamp - sample_at > max(10.0, DOCKER_STATS_CACHE_SECONDS * 2):
            state.update(metrics={}, active=False, monitorStatus="stale", monitorReason="Docker stats sample expired")
            return None
        if stats_result.get("cachedAt"):
            previous_sample = state.get("lastStatsAt")
            if previous_sample is not None and sample_at <= previous_sample:
                return None
            if previous_sample is not None and sample_at - previous_sample > self.protection_sample_gap:
                state["metrics"] = {}
            state["lastStatsAt"] = sample_at
        stats = self.normalize_container_stats(stats_result.get("stats") or {})
        matched, value, ready_metrics, details, hot = self.match_container_protection(rule, stats, sample_at, state)
        state.update(monitorStatus="exceeded" if hot else "healthy", monitorReason="", lastCheckedAt=sample_at, metricDetails=details)
        if not hot:
            state["active"] = False
            return None
        state["active"] = bool(matched)
        cooldown = max(0, int(rule.get("cooldownSeconds") or 0))
        if state.get("actionFailed"):
            cooldown = max(60, cooldown)
        last_action_at = float(state.get("lastActionAt") or 0)
        if cooldown and last_action_at and timestamp - last_action_at < cooldown:
            return None
        if not matched:
            return None
        desired_action = str(rule.get("action") or "restart").strip().lower()
        previous_state = copy.deepcopy(state)
        if desired_action == "restart":
            state["count"] = int(state.get("count") or 0) + 1
        else:
            state["stopAttempts"] = int(state.get("stopAttempts") or 0) + 1
        state["lastActionAt"] = timestamp
        state["lastAction"] = desired_action
        state["pending"] = True
        try:
            self.save_protection_states()
        except Exception:
            state.clear()
            state.update(previous_state, reason="action skipped: could not persist protection state")
            return None
        try:
            action_result = self.docker_container_action(container_id, desired_action)
        except Exception as exc:
            action_result = {"ok": False, "detail": type(exc).__name__}
        state["pending"] = False
        state["metrics"] = {}
        state["actionFailed"] = not action_result.get("ok")
        state["reason"] = f"{desired_action} {'failed' if state['actionFailed'] else 'completed'}: " + ", ".join(
            f"{item['metric']}={item['value']} threshold={item['threshold']} duration={item['durationSeconds']}s" for item in details
        )
        state["locked"] = desired_action == "stop" and (not state["actionFailed"] or state["stopAttempts"] >= 3)
        try:
            self.save_protection_states()
        except Exception:
            state.update(locked=True, pending=True, reason="action result could not be saved; manual reset required")
        alert_rule = {
            **rule,
            "containerId": container_id,
            "containerName": state.get("containerName") or container_id,
            "composeProject": state.get("composeProject") or rule.get("composeProject") or "",
            "composeService": state.get("composeService") or rule.get("composeService") or "",
            "logic": rule.get("logic") or "and",
            "action": desired_action,
            "matchedMetrics": ready_metrics,
            "actionResult": action_result,
            "metrics": details,
            "state": dict(state),
        }
        try:
            self.record_alert(
                "container_protection",
                "critical" if desired_action == "stop" else "warning",
                f"{rule.get('name') or '容器保护'}: {desired_action} {state.get('containerName') or container_id}",
                int(value or 0), int(max((item["threshold"] for item in details), default=0)), alert_rule,
            )
        except Exception as exc:
            state["monitorReason"] = f"动作已记录，告警记录失败：{type(exc).__name__}"
        return alert_rule

    def refresh_interface_details(self) -> None:
        details = get_interface_details(set(self.capture_interfaces))
        if not self.capture_interfaces:
            self.capture_interfaces = get_capture_interfaces_from_details(details)
            details = get_interface_details(set(self.capture_interfaces))
        with self.lock:
            self.interface_details = details

    def socket_loop(self) -> None:
        while True:
            self.refresh_socket_map()
            self.local_addresses = get_local_addresses()
            time.sleep(max(3, SOCKET_REFRESH_SECONDS))

    def interface_loop(self) -> None:
        while True:
            self.refresh_interface_details()
            time.sleep(max(10, INTERFACE_REFRESH_SECONDS))

    def conntrack_loop(self) -> None:
        while True:
            self.refresh_conntrack_summary()
            time.sleep(max(2, CONNTRACK_REFRESH_SECONDS))

    def refresh_conntrack_summary(self) -> None:
        summary = read_conntrack_summary()
        with self.lock:
            self.conntrack_summary = summary
            self.last_conntrack_refresh = now()

    def refresh_container_ports(self, force: bool = False) -> None:
        current_time = now()
        with self.lock:
            cache_fresh = self.last_container_refresh and current_time - self.last_container_refresh < max(1.0, DOCKER_LIST_CACHE_SECONDS)
        if cache_fresh and not force:
            return
        block_refresh = force or not self.last_container_refresh
        if not self.container_refresh_lock.acquire(blocking=block_refresh):
            return
        try:
            with self.lock:
                cache_fresh = self.last_container_refresh and now() - self.last_container_refresh < max(1.0, DOCKER_LIST_CACHE_SECONDS)
                if cache_fresh and not force:
                    return
                labels = self.db.get_labels()
                overrides = dict(self.docker_overrides)
                web_probes = dict(self.docker_web_probe_cache)
            with self.lock:
                protection_rules = list(self.container_protection_rules)
                protection_states = dict(self.container_protection_states)
            ports, rows = discover_containers(
                labels,
                overrides,
                protection_rules=protection_rules,
                protection_states=protection_states,
                web_probes=web_probes,
            )
            rows_by_id = {}
            for row in rows:
                for key in docker_container_lookup_keys(row):
                    rows_by_id[key] = row
            with self.lock:
                self.container_ports = ports
                self.container_rows = rows
                self.container_rows_by_id = rows_by_id
                self.last_container_refresh = now()
                self.container_status = {
                    "enabled": ENABLE_DOCKER_DISCOVERY,
                    "socket": DOCKER_SOCKET,
                    "count": len(ports),
                    "containerCount": len(rows),
                    "lastRefresh": self.last_container_refresh,
                    "cacheSeconds": DOCKER_LIST_CACHE_SECONDS,
                    "note": "disabled; manual ports only" if not ENABLE_DOCKER_DISCOVERY and rows else ("disabled" if not ENABLE_DOCKER_DISCOVERY else ""),
                }
        finally:
            self.container_refresh_lock.release()

    def refresh_socket_map(self) -> None:
        inode_to_process = proc_inode_process_map()
        socket_tables = {}
        for root in ("/host/proc/net", "/proc/net"):
            socket_tables.update(parse_proc_net(f"{root}/tcp", "tcp"))
            socket_tables.update(parse_proc_net(f"{root}/udp", "udp"))
            socket_tables.update(parse_proc_net(f"{root}/tcp6", "tcp"))
            socket_tables.update(parse_proc_net(f"{root}/udp6", "udp"))
            if socket_tables:
                break

        mapped = {}
        for key, inode in socket_tables.items():
            process = inode_to_process.get(inode)
            if process:
                proto, local_ip, remote_ip, local_port, remote_port = key
                mapped[(proto, local_ip, remote_ip, local_port, remote_port)] = process
                mapped[(proto, local_ip, "0.0.0.0", local_port, 0)] = process
                mapped[(proto, local_ip, "::", local_port, 0)] = process

        counts = socket_connection_summary(mapped)
        with self.lock:
            self.socket_map = mapped
            self._socket_counts = counts
            self.last_socket_refresh = now()

    def handle_packet(self, iface: str, packet) -> None:
        weight = self.packet_weight()
        if weight <= 0:
            return
        parsed = parse_packet(packet)
        if not parsed:
            return

        src, dst, proto, sport, dport, size = parsed
        local_addresses = self.local_addresses
        if src in local_addresses and dst not in local_addresses:
            direction = "tx"
            local_ip, remote_ip, local_port, remote_port = src, dst, sport, dport
        elif dst in local_addresses and src not in local_addresses:
            direction = "rx"
            local_ip, remote_ip, local_port, remote_port = dst, src, dport, sport
        else:
            direction = "tx" if is_private_ip(src) else "rx"
            local_ip, remote_ip = (src, dst) if direction == "tx" else (dst, src)
            local_port, remote_port = (sport, dport) if direction == "tx" else (dport, sport)

        process = self.find_process(proto, local_ip, remote_ip, local_port, remote_port)
        self.record(
            PacketEvent(
                timestamp=now(),
                iface=iface,
                scope=traffic_scope(src, dst),
                direction=direction,
                proto=proto,
                src=src,
                dst=dst,
                sport=sport,
                dport=dport,
                size=size,
                process=process,
                weight=weight,
            )
        )

    def packet_weight(self) -> int:
        self.packet_seen += 1
        base_sample_rate = max(1, CAPTURE_SAMPLE_RATE)
        max_events = max(0, CAPTURE_MAX_EVENTS_PER_SECOND)
        current_second = int(now())
        if current_second != self.capture_window_second:
            self.capture_window_second = current_second
            self.capture_window_events = 0
        self.capture_window_events += 1

        dynamic_rate = 1
        if CAPTURE_DYNAMIC_SAMPLE and max_events and self.capture_window_events > max_events:
            dynamic_rate = min(max(1, CAPTURE_MAX_SAMPLE_RATE), int(self.capture_window_events / max_events) + 1)
        sample_rate = max(base_sample_rate, dynamic_rate)
        if sample_rate > 1 and self.packet_seen % sample_rate:
            self.capture_dropped_events += 1
            return 0
        if sample_rate > 1:
            self.capture_sampled_events += 1
        return sample_rate

    def find_process(self, proto: str, local_ip: str, remote_ip: str, local_port: int, remote_port: int) -> dict:
        candidates = [
            (proto, local_ip, remote_ip, local_port, remote_port),
            (proto, "0.0.0.0", remote_ip, local_port, remote_port),
            (proto, "::", remote_ip, local_port, remote_port),
            (proto, local_ip, "0.0.0.0", local_port, 0),
            (proto, local_ip, "::", local_port, 0),
            (proto, "0.0.0.0", "0.0.0.0", local_port, 0),
            (proto, "::", "::", local_port, 0),
        ]
        with self.lock:
            for key in candidates:
                process = self.socket_map.get(key)
                if process:
                    return process
        return {"pid": None, "name": "unknown", "cmdline": ""}

    def find_container(self, proto: str, ports: List[int]) -> dict:
        with self.lock:
            for port in ports:
                item = self.container_ports.get((proto, int(port)))
                if item:
                    return item
        return {}

    def record(self, event: PacketEvent) -> None:
        container = self.find_container(event.proto, [event.sport, event.dport])
        if container:
            event.process = {**event.process, "container": container}
        process_key = process_key_for(event.process)
        conn_process_key = process_key_for(event.process, include_container_detail=True)
        port_key = f"{event.proto}:{event.sport}->{event.dport}"
        conn_key = (
            f"{event.iface}|{event.scope}|{event.proto}|"
            f"{event.src}:{event.sport}|{event.dst}:{event.dport}|{conn_process_key}"
        )
        weight = max(1, int(event.weight or 1))
        weighted_size = int(event.size) * weight

        with self.lock:
            self.iface_totals[event.iface][event.scope].add(event.direction, weighted_size, weight)
            self.process_totals[process_key].add(event.direction, weighted_size, weight)
            self.port_totals[port_key].add(event.direction, weighted_size, weight)
            self.conn_totals[conn_key].add(event.direction, weighted_size, weight)
            self.process_recent[int(event.timestamp)][process_key].add(event.direction, weighted_size, weight)
            self.recorded_packet_events += 1
            if weight > 1:
                self.capture_weighted_bytes += max(0, weighted_size - int(event.size))
            current_time = now()
            if (
                self.recorded_packet_events % max(100, CAPTURE_TRIM_INTERVAL_PACKETS) == 0
                and current_time - self.last_hot_trim >= max(0.2, CAPTURE_HOT_TRIM_SECONDS)
            ):
                self.trim_hot_caches_locked()
                self.last_hot_trim = current_time
            if self.stage_started_at:
                self.stage_totals[event.iface][event.scope].add(event.direction, weighted_size, weight)

    def trim_hot_caches_locked(self) -> None:
        self.trim_counter_store(self.conn_totals, max(1000, MAX_CONNECTION_TRACKED))
        self.trim_counter_store(self.process_totals, max(256, MAX_PROCESS_TRACKED))
        self.trim_counter_store(self.port_totals, max(512, MAX_PORT_TRACKED))
        cutoff = int(now()) - max(60, min(PROCESS_RECENT_SECONDS, RETENTION_SECONDS))
        for bucket in list(self.process_recent.keys()):
            if bucket < cutoff:
                del self.process_recent[bucket]

    def protection_loop(self) -> None:
        while True:
            try:
                self.evaluate_container_protection(now())
            except Exception:
                traceback.print_exc(file=sys.stderr)
            time.sleep(5)

    def collect_traffic_sample(self, previous, timestamp: float) -> Optional[dict]:
        if self.go_collector_available:
            data = go_snapshot()
            if not data or not data.get("interfaces"):
                self.last_go_sample = None
                with self.settings_lock:
                    for metric in ("wan_tx_bps", "wan_rx_bps", "lan_tx_bps", "lan_rx_bps", "stage_wan_tx_bytes"):
                        for rule in self.monitor_rules:
                            if rule.get("metric") == metric:
                                self.rule_states.pop(rule["id"], None)
                return None
            self.last_go_sample = data
            return {"interfaces": data["interfaces"], "rates": data.get("rates") or {}}
        current = self.snapshot_interfaces()
        rates = {}
        if previous:
            if COLLECTOR_PROFILE == "low":
                self.record_low_profile_deltas(previous["interfaces"], current)
            else:
                self.calibrate_system_traffic(previous["interfaces"], current)
            current = self.snapshot_interfaces()
            rates = diff_rates(previous["interfaces"], current, max(0.001, timestamp - previous["timestamp"]))
        return {"interfaces": current, "rates": rates}

    def rate_loop(self) -> None:
        previous = None
        last_persist = 0.0
        last_prune = 0.0
        while True:
            current_time = now()
            try:
                sample = self.collect_traffic_sample(previous, current_time)
                if sample is not None:
                    current, rates = sample["interfaces"], sample["rates"]
                    if rates:
                        with self.lock:
                            self.last_rates = rates
                            self.history.append({"timestamp": current_time, "rates": rates})
                        self.evaluate_alerts(rates, current_time)
                    if current_time - last_persist >= PERSIST_INTERVAL_SECONDS:
                        with self.history_lock:
                            self.persist_minute(current, current_time)
                            self.persist_process_minute(current_time)
                        self.evaluate_daily_alert(current_time)
                        last_persist = current_time
                    previous = {"timestamp": current_time, "interfaces": current}
                if current_time - last_prune >= 60:
                    self.prune_stale()
                    self.prune_recent_processes(current_time)
                    self.db.prune_old(int(current_time - HISTORY_RETENTION_DAYS * 86400))
                    last_prune = current_time
            except Exception:
                traceback.print_exc(file=sys.stderr)
            time.sleep(max(0.5, SAMPLE_SECONDS))

    def history_persist_interfaces(self, current_interfaces: dict) -> dict:
        if not self.go_collector_available:
            return current_interfaces
        go_data = go_snapshot()
        go_interfaces = (go_data or {}).get("interfaces") or {}
        if go_interfaces:
            return go_interfaces
        return current_interfaces

    def record_low_profile_deltas(self, previous_interfaces: dict, current_interfaces: dict) -> None:
        with self.lock:
            capture_set = set(self.capture_interfaces)
            for iface, current_item in current_interfaces.items():
                detail = current_item.get("detail") or {}
                if capture_set and iface not in capture_set:
                    continue
                if not detail.get("captured"):
                    continue
                previous_item = previous_interfaces.get(iface, {"system": {}})
                current_system = current_item.get("system") or {}
                previous_system = previous_item.get("system") or {}
                for direction, byte_key, packet_key in (
                    ("rx", "rxBytes", "rxPackets"),
                    ("tx", "txBytes", "txPackets"),
                ):
                    byte_delta = max(0, int(current_system.get(byte_key) or 0) - int(previous_system.get(byte_key) or 0))
                    packet_delta = max(0, int(current_system.get(packet_key) or 0) - int(previous_system.get(packet_key) or 0))
                    if byte_delta <= 0 and packet_delta <= 0:
                        continue
                    self.calibrated_iface_totals[iface]["wan"].add(direction, byte_delta, packet_delta)
                    if self.stage_started_at:
                        self.calibrated_stage_totals[iface]["wan"].add(direction, byte_delta, packet_delta)

    def calibrate_system_traffic(self, previous_interfaces: dict, current_interfaces: dict) -> None:
        if not ENABLE_SYSTEM_TRAFFIC_CALIBRATION:
            return
        threshold = max(1.0, SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD)
        min_bytes = max(0, SYSTEM_TRAFFIC_CALIBRATION_MIN_BYTES)
        max_factor = max(1.0, SYSTEM_TRAFFIC_CALIBRATION_MAX_FACTOR)
        with self.lock:
            capture_set = set(self.capture_interfaces)
            for iface, current_item in current_interfaces.items():
                detail = current_item.get("detail") or {}
                if capture_set and iface not in capture_set:
                    continue
                if not detail.get("captured"):
                    continue
                previous_item = previous_interfaces.get(iface, {"scopes": {}, "system": {}})
                current_system = current_item.get("system") or {}
                previous_system = previous_item.get("system") or {}
                for direction, byte_key, packet_key in (
                    ("rx", "rxBytes", "rxPackets"),
                    ("tx", "txBytes", "txPackets"),
                ):
                    system_delta = max(0, int(current_system.get(byte_key) or 0) - int(previous_system.get(byte_key) or 0))
                    if system_delta < min_bytes:
                        continue
                    system_packet_delta = max(0, int(current_system.get(packet_key) or 0) - int(previous_system.get(packet_key) or 0))
                    scope_deltas = {}
                    captured_delta = 0
                    for scope in ("wan", "lan"):
                        current_scope = (current_item.get("scopes") or {}).get(scope) or {}
                        previous_scope = (previous_item.get("scopes") or {}).get(scope) or {}
                        delta = max(0, int(current_scope.get(byte_key) or 0) - int(previous_scope.get(byte_key) or 0))
                        scope_deltas[scope] = delta
                        captured_delta += delta
                    if captured_delta <= 0 or captured_delta * threshold >= system_delta:
                        continue
                    target_total = min(system_delta, int(captured_delta * max_factor))
                    missing = max(0, target_total - captured_delta)
                    if missing <= 0:
                        continue
                    proportions = calibration_scope_proportions(scope_deltas)
                    missing_packets = max(0, int(system_packet_delta * (missing / max(1, system_delta))))
                    for scope, ratio in proportions.items():
                        add_bytes = int(missing * ratio)
                        if add_bytes <= 0:
                            continue
                        add_packets = max(1, int(missing_packets * ratio)) if missing_packets else 0
                        self.calibrated_iface_totals[iface][scope].add(direction, add_bytes, add_packets)
                        if self.stage_started_at:
                            self.calibrated_stage_totals[iface][scope].add(direction, add_bytes, add_packets)

    def snapshot_interfaces(self) -> dict:
        io = psutil.net_io_counters(pernic=True)
        with self.lock:
            details = dict(self.interface_details)
            capture_set = set(self.capture_interfaces)
            interfaces = {}
            for iface, raw in io.items():
                detail = details.get(iface, {"name": iface, "captured": iface in capture_set})
                detail = {**detail, "captured": iface in capture_set}
                scopes = {
                    scope: counter.snapshot()
                    for scope, counter in self.iface_totals.get(iface, {}).items()
                }
                calibrated_scopes = {
                    scope: counter.snapshot()
                    for scope, counter in self.calibrated_iface_totals.get(iface, {}).items()
                }
                for scope, calibrated in calibrated_scopes.items():
                    target = scopes.setdefault(scope, empty_counter_snapshot())
                    for key in ("rxBytes", "txBytes", "rxPackets", "txPackets", "totalBytes"):
                        target[key] = target.get(key, 0) + calibrated.get(key, 0)
                    target["firstSeen"] = min(target.get("firstSeen", now()), calibrated.get("firstSeen", now()))
                    target["lastSeen"] = max(target.get("lastSeen", 0), calibrated.get("lastSeen", 0))
                interfaces[iface] = {
                    "detail": detail,
                    "scopes": scopes,
                    "system": {
                        "rxBytes": raw.bytes_recv,
                        "txBytes": raw.bytes_sent,
                        "rxPackets": raw.packets_recv,
                        "txPackets": raw.packets_sent,
                    },
                }

            for iface, counters in self.iface_totals.items():
                interfaces.setdefault(
                    iface,
                    {
                        "detail": {**details.get(iface, {"name": iface}), "captured": iface in capture_set},
                        "scopes": self.merged_scope_snapshots(iface, counters),
                        "system": {"rxBytes": 0, "txBytes": 0, "rxPackets": 0, "txPackets": 0},
                    },
                )

            return interfaces

    def merged_scope_snapshots(self, iface: str, counters: Dict[str, Counter]) -> dict:
        scopes = {scope: counter.snapshot() for scope, counter in counters.items()}
        for scope, counter in self.calibrated_iface_totals.get(iface, {}).items():
            calibrated = counter.snapshot()
            target = scopes.setdefault(scope, empty_counter_snapshot())
            for key in ("rxBytes", "txBytes", "rxPackets", "txPackets", "totalBytes"):
                target[key] = target.get(key, 0) + calibrated.get(key, 0)
            target["firstSeen"] = min(target.get("firstSeen", now()), calibrated.get("firstSeen", now()))
            target["lastSeen"] = max(target.get("lastSeen", 0), calibrated.get("lastSeen", 0))
        return scopes

    def snapshot_totals(self, interface_view: str = "physical") -> dict:
        with self.lock:
            conn_items = list(self.conn_totals.items())

        interfaces = filter_interfaces(self.snapshot_interfaces(), interface_view)
        interface_names = set(interfaces.keys())
        connection_summary = self.connection_summary(conn_items, interface_names)
        return {
            "interfaces": interfaces,
            "connectionSummary": connection_summary,
        }

    def socket_counts(self) -> dict:
        return getattr(self, "_socket_counts", None) or socket_connection_summary(self.socket_map)

    def connection_counts(self) -> dict:
        with self.lock:
            conntrack = dict(self.conntrack_summary)
            socket_summary = self.socket_counts()
        if self.go_collector_available and getattr(self, "last_go_sample", None):
            return go_connection_summary(self.last_go_sample, socket_summary)
        prefer_socket = CONNECTION_COUNT_SOURCE == "socket" and socket_summary.get("available")
        prefer_conntrack = CONNECTION_COUNT_SOURCE == "conntrack" and conntrack.get("available")
        source = "capture"
        total = wan = lan = None
        if prefer_socket:
            source = "socket"
            total = socket_summary.get("total")
            wan = socket_summary.get("wan")
            lan = socket_summary.get("lan")
        elif prefer_conntrack:
            source = "conntrack"
            total = conntrack.get("total")
            wan = conntrack.get("wan")
            lan = conntrack.get("lan")
        elif socket_summary.get("available"):
            source = "socket"
            total = socket_summary.get("total")
            wan = socket_summary.get("wan")
            lan = socket_summary.get("lan")
        else:
            with self.lock:
                fallback = self.connection_summary(list(self.conn_totals.items()), set())
            total = fallback.get("total", 0)
            wan = fallback.get("wan", 0)
            lan = fallback.get("lan", 0)
        return {
            "source": source,
            "available": source != "capture",
            "total": int(total or 0),
            "wan": int(wan or 0),
            "lan": int(lan or 0),
            "rawTotal": conntrack.get("rawTotal"),
            "countMode": conntrack.get("mode"),
            "mode": conntrack.get("mode") if source == "conntrack" else CONNECTION_COUNT_SOURCE,
        }

    def rank_items(self, values: List[Tuple[str, Counter]], formatter, limit: int) -> List[dict]:
        rows = []
        for key, counter in values:
            try:
                item = formatter(key)
                item.update(counter.snapshot())
                rows.append(item)
            except Exception:
                print(f"skip malformed traffic key: {key}", flush=True)
        rows.sort(key=lambda row: row["totalBytes"], reverse=True)
        return rows[:limit]

    def connection_rows(
        self,
        values: List[Tuple[str, Counter]],
        interface_names: set,
        limit: Optional[int] = None,
        offset: int = 0,
        filters: Optional[dict] = None,
    ) -> Tuple[List[dict], dict, int]:
        rows = []
        summary = {"total": 0, "wan": 0, "lan": 0}
        active_cutoff = now() - max(10, CONNECTION_ACTIVE_SECONDS)
        filters = filters or {}
        owner_lower = str(filters.get("owner") or "").lower().strip()
        source_lower = str(filters.get("source") or "").lower().strip()
        dest_lower = str(filters.get("dest") or "").lower().strip()
        iface_filter = str(filters.get("iface") or "all")
        scope_filter = str(filters.get("scope") or "all")
        proto_filter = str(filters.get("proto") or "all")
        direction_filter = str(filters.get("direction") or "all")
        min_bytes_filter = int(filters.get("min_bytes") or 0)
        min_duration_filter = int(filters.get("min_duration") or 0)
        page_limit = max(1, int(limit or 120)) if limit else None
        page_offset = max(0, int(offset or 0))
        heap_size = (page_offset + page_limit) if page_limit else 0
        filtered_total = 0
        for key, counter in values:
            try:
                if counter.last_seen < active_cutoff:
                    continue
                item = parse_connection_key(key)
                if interface_names and item.get("iface") not in interface_names:
                    continue
                if iface_filter != "all" and item.get("iface") != iface_filter:
                    continue
                if scope_filter != "all" and item.get("scope") != scope_filter:
                    continue
                if proto_filter != "all" and item.get("proto") != proto_filter:
                    continue
                item.update(counter.snapshot())
                scope = item.get("scope")
                summary["total"] += 1
                if scope in ("wan", "lan"):
                    summary[scope] += 1
                if direction_filter == "rx" and int(item.get("rxBytes") or 0) <= 0:
                    continue
                if direction_filter == "tx" and int(item.get("txBytes") or 0) <= 0:
                    continue
                if min_bytes_filter and int(item.get("totalBytes") or 0) < min_bytes_filter:
                    continue
                if min_duration_filter and float(item.get("durationSeconds") or 0) < min_duration_filter:
                    continue
                if source_lower and source_lower not in str(item.get("source", "")).lower():
                    continue
                if dest_lower and dest_lower not in str(item.get("dest", "")).lower():
                    continue
                if owner_lower:
                    container = item.get("process", {}).get("container") or {}
                    owner_text = " ".join(
                        str(value or "")
                        for value in (
                            item.get("process", {}).get("name"),
                            item.get("process", {}).get("pid"),
                            container.get("name"),
                            container.get("image"),
                            container.get("label"),
                        )
                    ).lower()
                    if owner_lower not in owner_text:
                        continue
                filtered_total += 1
                if page_limit:
                    score = int(item.get("totalBytes") or 0)
                    entry = (score, filtered_total, item)
                    if len(rows) < heap_size:
                        heapq.heappush(rows, entry)
                    elif heap_size and entry > rows[0]:
                        heapq.heapreplace(rows, entry)
                else:
                    rows.append(item)
            except Exception:
                print(f"skip malformed connection key: {key}", flush=True)
        if page_limit:
            sorted_rows = [entry[2] for entry in sorted(rows, key=lambda row: (row[0], row[1]), reverse=True)]
            return sorted_rows[page_offset : page_offset + page_limit], summary, filtered_total
        rows.sort(key=lambda row: row["totalBytes"], reverse=True)
        return rows, summary, filtered_total

    def connection_summary(self, values: List[Tuple[str, Counter]], interface_names: set) -> dict:
        summary = {"total": 0, "wan": 0, "lan": 0}
        active_cutoff = now() - max(10, CONNECTION_ACTIVE_SECONDS)
        for key, counter in values:
            if counter.last_seen < active_cutoff:
                continue
            item = parse_connection_key(key)
            if interface_names and item.get("iface") not in interface_names:
                continue
            scope = item.get("scope")
            summary["total"] += 1
            if scope in ("wan", "lan"):
                summary[scope] += 1
        return summary

    def api_snapshot(self, interface_view: str = "physical") -> dict:
        interface_view = normalize_interface_view(interface_view)
        # Use Go collector data when available
        if self.go_collector_available:
            go_data = go_snapshot()
            if go_data is None:
                raise HTTPException(status_code=503, detail="采集器暂时不可用，请稍后重试")
            if go_data and (go_data.get("interfaces") or go_data.get("rates") or (go_data.get("connectionSummary") or {}).get("total")):
                return self._merge_go_snapshot(go_data, interface_view)
        return self._local_snapshot(interface_view)

    def capture_status(self, go_data: Optional[dict] = None) -> dict:
        if self.go_collector_available:
            return {"mode": "go", "ready": bool(go_data and go_data.get("captureReady", True))}
        if not ENABLE_PACKET_CAPTURE or COLLECTOR_MODE == "off":
            return {"mode": "off", "ready": False}
        if COLLECTOR_PROFILE == "low":
            return {"mode": "low", "ready": False}
        return {"mode": "python", "ready": any(sniffer.running for sniffer in self.sniffers)}

    def api_overview(self, interface_view: str = "physical") -> dict:
        interface_view = normalize_interface_view(interface_view)
        go_data = None
        if self.go_collector_available:
            go_data = go_snapshot()
            if go_data is None:
                raise HTTPException(status_code=503, detail="采集器暂时不可用，请稍后重试")
            if go_data and (go_data.get("interfaces") or go_data.get("rates") or (go_data.get("connectionSummary") or {}).get("total")):
                go_ifaces = filter_interfaces(go_data.get("interfaces") or {}, interface_view)
                go_rates = filter_rates(go_data.get("rates") or {}, set(go_ifaces.keys()))
                alerts = list(self.alerts)[-8:]
                capture_interfaces = list(self.capture_interfaces)
                container_status = dict(self.container_status)
                connection_summary = go_connection_summary(go_data, self.socket_counts())
                with self.lock:
                    stage_summary = self.stage_summary(go_data.get("stage"))
                return {
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "timestamp": now(),
                    "authEnabled": bool(DASHBOARD_PASSWORD),
                    "interfaceView": interface_view,
                    "summary": summarize_interfaces(go_ifaces, go_rates),
                    "stageSummary": stage_summary,
                    "capture": self.capture_status(go_data),
                    "connectionSummary": connection_summary,
                    "alerts": alerts,
                    "captureInterfaces": capture_interfaces,
                    "containerStatus": container_status,
                }
        interfaces = filter_interfaces(self.snapshot_interfaces(), interface_view)
        interface_names = set(interfaces.keys())
        with self.lock:
            rates = filter_rates(self.last_rates, interface_names)
            alerts = list(self.alerts)[-8:]
            capture_interfaces = list(self.capture_interfaces)
            container_status = dict(self.container_status)
            stage_summary = self.stage_summary()
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "timestamp": now(),
            "authEnabled": bool(DASHBOARD_PASSWORD),
            "settingsRecovery": copy.deepcopy(getattr(self, "settings_recovery", [])),
            "interfaceView": interface_view,
            "summary": summarize_interfaces(interfaces, rates),
            "stageSummary": stage_summary,
            "capture": self.capture_status(go_data),
            "connectionSummary": self.connection_counts(),
            "alerts": alerts,
            "captureInterfaces": capture_interfaces,
            "containerStatus": container_status,
        }

    def process_rank(self, period: str = "30s", limit: int = 30, start: Optional[int] = None, end: Optional[int] = None) -> dict:
        # Use Go collector when available for memory period
        if self.go_collector_available and period == "30s" and not (start and end):
            go_data = go_processes(period, limit)
            if go_data is None:
                raise HTTPException(status_code=503, detail="采集器暂时不可用，请稍后重试")
            return go_data
        period = normalize_process_period(period)
        limit = max(1, min(100, int(limit or 30)))
        current = int(now())
        if start and end:
            start_ts = int(start)
            end_ts = int(end)
            source = "history"
        elif period == "30s":
            start_ts = current - 30
            end_ts = current
            source = "memory"
        else:
            seconds = process_period_seconds(period)
            start_ts = current - seconds
            end_ts = current
            source = "history"

        if source == "memory":
            rows = self.process_rank_from_events(start_ts, end_ts, limit)
        else:
            rows = self.db.query_processes(int(start_ts // 60) * 60, int(end_ts // 60) * 60, limit)

        return {"period": period, "start": start_ts, "end": end_ts, "source": source, "processes": rows}

    def stage_interface_snapshots(self) -> dict:
        result = {
            iface: {scope: counter.snapshot() for scope, counter in scopes.items()}
            for iface, scopes in self.stage_totals.items()
        }
        for iface, scopes in self.calibrated_stage_totals.items():
            target_scopes = result.setdefault(iface, {})
            for scope, counter in scopes.items():
                calibrated = counter.snapshot()
                target = target_scopes.setdefault(scope, empty_counter_snapshot())
                for key in ("rxBytes", "txBytes", "rxPackets", "txPackets", "totalBytes"):
                    target[key] = target.get(key, 0) + calibrated.get(key, 0)
                target["firstSeen"] = min(target.get("firstSeen", now()), calibrated.get("firstSeen", now()))
                target["lastSeen"] = max(target.get("lastSeen", 0), calibrated.get("lastSeen", 0))
        return result

    def process_rank_from_events(self, start_ts: int, end_ts: int, limit: int) -> List[dict]:
        counters: Dict[str, Counter] = defaultdict(Counter)
        with self.lock:
            buckets = {
                bucket: dict(processes)
                for bucket, processes in self.process_recent.items()
                if start_ts <= bucket <= end_ts
            }
        for bucket, processes in buckets.items():
            for process_key, counter in processes.items():
                target = counters[process_key]
                target.rx_bytes += counter.rx_bytes
                target.tx_bytes += counter.tx_bytes
                target.rx_packets += counter.rx_packets
                target.tx_packets += counter.tx_packets
                target.first_seen = min(target.first_seen, float(bucket))
                target.last_seen = max(target.last_seen, float(bucket))
        return self.rank_items(list(counters.items()), parse_process_key, limit)

    def prune_recent_processes(self, timestamp: float) -> None:
        cutoff = int(timestamp) - max(60, min(PROCESS_RECENT_SECONDS, RETENTION_SECONDS))
        with self.lock:
            for bucket in list(self.process_recent.keys()):
                if bucket < cutoff:
                    del self.process_recent[bucket]

    def connection_detail(
        self,
        mode: str = "capture",
        interface_view: str = "physical",
        iface: str = "all",
        scope: str = "all",
        proto: str = "all",
        direction: str = "all",
        owner: str = "",
        source: str = "",
        dest: str = "",
        min_bytes: int = 0,
        min_duration: int = 0,
        limit: int = 120,
        offset: int = 0,
    ) -> dict:
        mode = "conntrack" if str(mode or "").strip().lower() == "conntrack" else "capture"
        if mode == "conntrack":
            return read_conntrack_connections(scope, proto, direction, owner, source, dest, min_bytes, min_duration, limit, offset)

        # Use Go collector when available
        if self.go_collector_available and mode == "capture":
            go_data = go_connections(
                mode=mode,
                iface=iface,
                scope=scope,
                proto=proto,
                direction=direction,
                owner=owner,
                source=source,
                dest=dest,
                min_bytes=min_bytes,
                min_duration=min_duration,
                limit=limit,
                offset=offset,
            )
            if go_data is None:
                raise HTTPException(status_code=503, detail="采集器暂时不可用，请稍后重试")
            return go_data

        interface_view = normalize_interface_view(interface_view)
        limit = max(1, min(300, int(limit or 120)))
        offset = max(0, int(offset or 0))
        interfaces = filter_interfaces(self.snapshot_interfaces(), interface_view)
        interface_names = set(interfaces.keys())
        with self.lock:
            conn_items = list(self.conn_totals.items())
        page_rows, summary, total_filtered = self.connection_rows(
            conn_items,
            interface_names,
            limit=limit,
            offset=offset,
            filters={
                "iface": iface,
                "scope": scope,
                "proto": proto,
                "direction": direction,
                "owner": owner,
                "source": source,
                "dest": dest,
                "min_bytes": min_bytes,
                "min_duration": min_duration,
            },
        )
        return {
            "source": "capture",
            "interfaceView": interface_view,
            "summary": summary,
            "pagination": {
                "total": total_filtered,
                "limit": limit,
                "offset": offset,
                "page": int(offset // limit) + 1,
                "pages": max(1, int((total_filtered + limit - 1) // limit)),
            },
            "connections": page_rows,
        }

    def persist_minute(self, interfaces: dict, timestamp: float) -> None:
        rows = []
        current_totals = {}
        instance = (getattr(self, "last_go_sample", None) or {}).get("instanceId") if self.go_collector_available else None
        for iface, item in interfaces.items():
            for scope, counter in item.get("scopes", {}).items():
                current_totals.setdefault(iface, {})[scope] = counter

        if not current_totals:
            return

        if self.last_persist_totals is None:
            self.last_persist_totals = current_totals
            self.last_persist_instance = instance
            return

        for iface, scopes in current_totals.items():
            for scope, counter in scopes.items():
                prev = self.last_persist_totals.get(iface, {}).get(scope, {})
                if instance != getattr(self, "last_persist_instance", None) or any(counter.get(key, 0) < prev.get(key, 0) for key in ("rxBytes", "txBytes", "rxPackets", "txPackets")):
                    prev = {}
                rx_delta = max(0, counter.get("rxBytes", 0) - prev.get("rxBytes", 0))
                tx_delta = max(0, counter.get("txBytes", 0) - prev.get("txBytes", 0))
                rxp_delta = max(0, counter.get("rxPackets", 0) - prev.get("rxPackets", 0))
                txp_delta = max(0, counter.get("txPackets", 0) - prev.get("txPackets", 0))
                if rx_delta or tx_delta or rxp_delta or txp_delta:
                    rows.append(
                        {
                            "iface": iface,
                            "scope": scope,
                            "rxBytes": rx_delta,
                            "txBytes": tx_delta,
                            "rxPackets": rxp_delta,
                            "txPackets": txp_delta,
                        }
                    )

        self.db.add_minute(int(timestamp // 60) * 60, rows)
        self.last_persist_totals = current_totals
        self.last_persist_instance = instance

    def persist_process_minute(self, timestamp: float) -> None:
        instance = None
        if self.go_collector_available:
            data = go_process_totals()
            if data is None or not isinstance(data.get("totals"), dict):
                return
            current_totals = data["totals"]
            instance = data.get("instanceId")
        else:
            with self.lock:
                current_totals = {key: counter.snapshot() for key, counter in self.process_totals.items()}

        if not current_totals:
            return

        if self.last_process_persist_totals is None:
            self.last_process_persist_totals = current_totals
            self.last_process_instance = instance
            return

        rows = []
        for key, counter in current_totals.items():
            prev = self.last_process_persist_totals.get(key, {})
            if instance != getattr(self, "last_process_instance", None) or counter.get("firstSeen") != prev.get("firstSeen"):
                prev = {}
            rx_delta = max(0, counter.get("rxBytes", 0) - prev.get("rxBytes", 0))
            tx_delta = max(0, counter.get("txBytes", 0) - prev.get("txBytes", 0))
            rxp_delta = max(0, counter.get("rxPackets", 0) - prev.get("rxPackets", 0))
            txp_delta = max(0, counter.get("txPackets", 0) - prev.get("txPackets", 0))
            if rx_delta or tx_delta or rxp_delta or txp_delta:
                rows.append(
                    {
                        "processKey": key,
                        "rxBytes": rx_delta,
                        "txBytes": tx_delta,
                        "rxPackets": rxp_delta,
                        "txPackets": txp_delta,
                    }
                )

        self.db.add_process_minute(int(timestamp // 60) * 60, rows)
        self.last_process_persist_totals = current_totals
        self.last_process_instance = instance

    def trim_counter_store(self, store: dict, max_items: int) -> None:
        if max_items <= 0 or len(store) <= max_items:
            return
        remove_count = len(store) - max_items
        stale_keys = heapq.nsmallest(remove_count, store.keys(), key=lambda key: store[key].last_seen)
        for key in stale_keys:
            store.pop(key, None)

    def trim_mapping_by_time(self, store: dict, max_items: int, time_field: str) -> None:
        if max_items <= 0 or len(store) <= max_items:
            return
        remove_count = len(store) - max_items
        stale_keys = heapq.nsmallest(
            remove_count,
            store.keys(),
            key=lambda key: float((store.get(key) or {}).get(time_field) or 0),
        )
        for key in stale_keys:
            store.pop(key, None)

    def evaluate_alerts(self, rates: dict, timestamp: float) -> None:
        wan_tx_bps = sum(scope.get("wan", {}).get("txBps", 0) for scope in [item.get("scopes", {}) for item in rates.values()])
        wan_rx_bps = sum(scope.get("wan", {}).get("rxBps", 0) for scope in [item.get("scopes", {}) for item in rates.values()])
        lan_tx_bps = sum(scope.get("lan", {}).get("txBps", 0) for scope in [item.get("scopes", {}) for item in rates.values()])
        lan_rx_bps = sum(scope.get("lan", {}).get("rxBps", 0) for scope in [item.get("scopes", {}) for item in rates.values()])
        counts = self.connection_counts()
        self.evaluate_monitor_rule("wan_tx_bps", wan_tx_bps, timestamp)
        self.evaluate_monitor_rule("wan_rx_bps", wan_rx_bps, timestamp)
        self.evaluate_monitor_rule("lan_tx_bps", lan_tx_bps, timestamp)
        self.evaluate_monitor_rule("lan_rx_bps", lan_rx_bps, timestamp)
        self.evaluate_monitor_rule("wan_connections", counts.get("wan", 0), timestamp)
        self.evaluate_monitor_rule("total_connections", counts.get("total", 0), timestamp)
        stage_rules = [
            rule
            for rule in self.monitor_rules
            if rule.get("enabled") and rule.get("metric") == "stage_wan_tx_bytes" and int(rule.get("threshold") or 0) > 0
        ]
        if stage_rules and self.stage_started_at:
            stage_tx = 0
            if self.go_collector_available:
                stage = (getattr(self, "last_go_sample", None) or {}).get("stage") or {}
                if not stage.get("active"):
                    return
                stage_tx = sum((scopes.get("wan") or {}).get("txBytes", 0) for scopes in (stage.get("interfaces") or {}).values())
            else:
                with self.lock:
                    for scopes in self.stage_totals.values():
                        stage_tx += scopes.get("wan", Counter()).tx_bytes
            self.evaluate_monitor_rule("stage_wan_tx_bytes", stage_tx, timestamp)

    def evaluate_daily_alert(self, timestamp: float) -> None:
        daily_rules = [
            rule
            for rule in self.monitor_rules
            if rule.get("enabled") and rule.get("metric") == "daily_wan_tx_bytes" and int(rule.get("threshold") or 0) > 0
        ]
        if not daily_rules:
            return
        day_start = int(datetime.fromtimestamp(timestamp).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        day_end = int((datetime.fromtimestamp(timestamp).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
        totals = self.db.total_between(day_start, day_end, "wan")
        self.evaluate_monitor_rule("daily_wan_tx_bytes", totals["txBytes"], timestamp)

    def evaluate_monitor_rule(self, metric: str, value: float, timestamp: float) -> bool:
        # Rule edits and sampling share this lock so an old sample cannot re-arm
        # the state after a new threshold has been installed.
        with self.settings_lock:
            return self._evaluate_monitor_rule_locked(metric, value, timestamp)

    def _evaluate_monitor_rule_locked(self, metric: str, value: float, timestamp: float) -> bool:
        triggered = False
        for rule in self.monitor_rules:
            if not rule.get("enabled") or rule.get("metric") != metric:
                continue
            threshold = int(rule.get("threshold") or 0)
            if threshold <= 0:
                continue
            matched = value >= threshold if rule.get("operator", "gte") == "gte" else value <= threshold
            state = self.rule_states.setdefault(rule["id"], {"active": False, "startedAt": None})
            day_key = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d") if metric == "daily_wan_tx_bytes" else None
            if day_key:
                if self.daily_alert_dates.get(rule["id"]) == day_key:
                    continue
                if state.get("date") != day_key:
                    state.update(date=day_key, active=False, startedAt=None)
            if matched:
                if state["startedAt"] is None:
                    state["startedAt"] = timestamp
                sustained = timestamp - state["startedAt"]
                if sustained >= max(0, int(rule.get("durationSeconds") or 0)) and not state["active"]:
                    state["active"] = True
                    triggered = True
                    self.record_alert(rule["id"], "warning", rule.get("name") or "监控规则触发", int(value), threshold, rule)
                    if day_key:
                        self.daily_alert_dates[rule["id"]] = day_key
                        self.db.set_setting("monitor_daily_alert_dates", self.daily_alert_dates)
            else:
                state["active"] = False
                state["startedAt"] = None
        return triggered

    def wan_connection_evidence(self, limit: int = 20) -> dict:
        safe_limit = max(1, min(50, int(limit or 20)))
        if self.go_collector_available:
            data = go_connections(scope="wan", direction="tx", limit=300)
            rows = sorted((data or {}).get("connections") or [], key=lambda row: row.get("txBytes") or 0, reverse=True)
        else:
            with self.lock:
                values = list(self.conn_totals.items())
            rows, _summary, _total = self.connection_rows(
                values, set(), limit=safe_limit, filters={"scope": "wan", "direction": "tx"},
            )
        process_totals: Dict[str, dict] = {}
        connections = []
        for row in rows:
            process = row.get("process") or {}
            container = process.get("container") or {}
            process_id = f"{process.get('pid')}|{process.get('name')}|{container.get('id') or container.get('name')}"
            item = process_totals.setdefault(
                process_id,
                {
                    "pid": process.get("pid"),
                    "name": str(process.get("name") or "unknown")[:120],
                    "cmdline": str(process.get("cmdline") or "")[:240],
                    "container": {
                        "id": str(container.get("id") or "")[:12],
                        "name": str(container.get("name") or "")[:120],
                        "label": str(container.get("label") or "")[:120],
                    },
                    "rxBytes": 0,
                    "txBytes": 0,
                },
            )
            item["rxBytes"] += int(row.get("rxBytes") or 0)
            item["txBytes"] += int(row.get("txBytes") or 0)
            connections.append(
                {
                    "iface": str(row.get("iface") or "")[:32],
                    "proto": str(row.get("proto") or "")[:8],
                    "source": str(row.get("source") or "")[:96],
                    "dest": str(row.get("dest") or "")[:96],
                    "rxBytes": int(row.get("rxBytes") or 0),
                    "txBytes": int(row.get("txBytes") or 0),
                    "durationSeconds": int(row.get("durationSeconds") or 0),
                    "process": {
                        "pid": process.get("pid"),
                        "name": str(process.get("name") or "unknown")[:120],
                        "container": item["container"],
                    },
                }
            )
        processes = sorted(process_totals.values(), key=lambda item: item["txBytes"], reverse=True)[:safe_limit]
        return {"topProcesses": processes, "connections": connections[:safe_limit]}

    def build_alert_evidence(self, alert: dict, rule: Optional[dict]) -> dict:
        timestamp = float(alert.get("timestamp") or now())
        metric = str((rule or {}).get("metric") or alert.get("type") or "")
        date_value = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")
        try:
            diagnostic = self.db.query_upload_diagnostic(date_value, limit=20) if metric in {
                "daily_wan_tx_bytes", "stage_wan_tx_bytes", "wan_tx_bps"
            } else {}
        except (ValueError, sqlite3.Error):
            diagnostic = {}
        current = self.wan_connection_evidence(20) if metric in {
            "daily_wan_tx_bytes", "stage_wan_tx_bytes", "wan_tx_bps"
        } else {"topProcesses": [], "connections": []}
        value_meta = format_threshold(int(alert.get("value") or 0), metric)
        threshold_meta = format_threshold(int(alert.get("threshold") or 0), metric)
        reason = (
            f"{alert.get('message') or 'monitor rule'}: actual {value_meta['label']}, "
            f"threshold {threshold_meta['label']}"
        )
        evidence = {
            "reason": reason,
            "metric": metric,
            "triggeredAt": int(timestamp),
            "date": date_value,
            "actual": value_meta,
            "threshold": threshold_meta,
            "window": {
                "type": str((rule or {}).get("window") or "realtime")[:32],
                "durationSeconds": max(0, int((rule or {}).get("durationSeconds") or 0)),
                "start": (diagnostic or {}).get("start"),
                "end": (diagnostic or {}).get("end"),
            },
            "dailyWan": (diagnostic or {}).get("totals") or {},
            "topInterfaces": ((diagnostic or {}).get("topInterfaces") or [])[:20],
            "topProcesses": current["topProcesses"] or ((diagnostic or {}).get("topProcesses") or [])[:20],
            "topConnections": current["connections"],
            "historicalProcessScope": (diagnostic or {}).get("processScope") or "all-observed",
            "dataNotes": [
                "Current WAN connections are captured at trigger time.",
                "Historical process aggregates may include LAN traffic; interface WAN totals are authoritative.",
            ],
        }
        if rule and alert.get("type") == "container_protection":
            evidence["container"] = {
                "id": str(rule.get("containerId") or "")[:12],
                "name": str(rule.get("containerName") or "")[:120],
                "action": str(rule.get("action") or "")[:32],
                "metrics": (rule.get("metrics") or [])[:20],
                "state": rule.get("state") or {},
            }
        return evidence

    def record_alert(self, alert_type: str, severity: str, message: str, value: int, threshold: int, rule: Optional[dict] = None) -> None:
        timestamp = now()
        alert = {
            "id": f"{alert_type}-{time.time_ns()}",
            "timestamp": timestamp,
            "type": alert_type,
            "severity": severity,
            "message": message,
            "value": value,
            "threshold": threshold,
            "ruleId": rule.get("id") if rule else alert_type,
            "channelIds": rule.get("channelIds", []) if rule else [],
            "channelMode": notification_rule_mode(rule.get("channelMode", "auto"), rule.get("channelIds", [])) if rule else "all",
        }
        evidence = self.build_alert_evidence(alert, rule)
        alert["evidence"] = evidence
        alert["notifications"] = []
        with self.lock:
            self.alerts.append(alert)
        self.db.add_alert(alert)
        self.db.add_alert_evidence(alert["id"], evidence)
        self.notify_alert(alert)

    def notify_alert(self, alert: dict) -> None:
        channel_ids = set(alert.get("channelIds") or [])
        mode = notification_rule_mode(alert.get("channelMode", "auto"), list(channel_ids))
        channels = [
            channel
            for channel in self.notification_channels
            if channel.get("enabled") and mode != "none" and (mode == "all" or channel.get("id") in channel_ids)
        ]
        if not channels:
            self.save_notification_result(
                alert,
                {
                    "channelId": "",
                    "channelName": "",
                    "channelType": "",
                    "ok": mode == "none",
                    "skipped": mode == "none",
                    "detail": "已关闭通知，仅保留告警记录" if mode == "none" else "no enabled notification channel matched this rule",
                    "timestamp": int(now()),
                },
            )
            return
        threading.Thread(target=self.deliver_alert_notifications, args=(alert, channels), daemon=True).start()

    def deliver_alert_notifications(self, alert: dict, channels: List[dict]) -> None:
        for channel in channels:
            result = dispatch_notification_alert(alert, channel, APP_NAME, APP_VERSION)
            detail = str(result.get("detail") or result.get("body") or "")[:500]
            self.save_notification_result(
                alert,
                {
                    "channelId": channel.get("id"),
                    "channelName": channel.get("name"),
                    "channelType": channel.get("type"),
                    "ok": bool(result.get("ok")),
                    "status": int(result.get("status") or 0),
                    "detail": detail,
                    "timestamp": int(now()),
                },
            )

    def save_notification_result(self, alert: dict, result: dict) -> None:
        self.db.add_alert_notification_result(str(alert.get("id") or ""), result)
        with self.lock:
            for item in reversed(self.alerts):
                if item.get("id") == alert.get("id"):
                    item.setdefault("notifications", []).append(result)
                    break

    def prune_stale(self) -> None:
        traffic_cutoff = now() - max(600, RETENTION_SECONDS)
        connection_cutoff = now() - max(60, CONNECTION_RETENTION_SECONDS)
        with self.lock:
            for store in (self.port_totals, self.process_totals):
                for key in list(store.keys()):
                    if store[key].last_seen < traffic_cutoff:
                        del store[key]
            for key in list(self.conn_totals.keys()):
                if self.conn_totals[key].last_seen < connection_cutoff:
                    del self.conn_totals[key]
            self.trim_counter_store(self.conn_totals, max(1000, MAX_CONNECTION_TRACKED))
            self.trim_counter_store(self.process_totals, max(256, MAX_PROCESS_TRACKED))
            self.trim_counter_store(self.port_totals, max(512, MAX_PORT_TRACKED))
            self.trim_mapping_by_time(self.docker_stats_cache, max(32, MAX_DOCKER_CACHE_ENTRIES), "cachedAt")
            self.trim_mapping_by_time(self.docker_web_probe_cache, max(32, MAX_DOCKER_CACHE_ENTRIES), "checkedAt")
            for iface in list(self.iface_totals.keys()):
                for scope in list(self.iface_totals[iface].keys()):
                    if self.iface_totals[iface][scope].last_seen < traffic_cutoff:
                        del self.iface_totals[iface][scope]
                if not self.iface_totals[iface]:
                    del self.iface_totals[iface]
            if self.last_process_persist_totals and len(self.last_process_persist_totals) > max(256, MAX_PROCESS_TRACKED):
                active_processes = set(self.process_totals.keys())
                self.last_process_persist_totals = {
                    key: value
                    for key, value in self.last_process_persist_totals.items()
                    if key in active_processes
                }

    def stage_summary(self, go_stage: Optional[dict] = None) -> dict:
        if go_stage:
            summary = summarize_stage({}, self.stage_started_at)
            summary["active"] = bool(go_stage.get("active"))
            summary["startedAt"] = go_stage.get("startedAt") or None
            for scopes in (go_stage.get("interfaces") or {}).values():
                for scope in ("wan", "lan"):
                    for direction in ("rxBytes", "txBytes"):
                        summary[scope][direction] += (scopes.get(scope) or {}).get(direction, 0)
        else:
            summary = summarize_stage(self.stage_totals, self.stage_started_at, self.calibrated_stage_totals)
        summary["durationSeconds"] += int(self.stage_accumulated_seconds)
        summary["paused"] = not summary["active"] and self.stage_paused_at is not None
        return summary

    def start_stage(self, interface_view: str = "physical") -> dict:
        if self.go_collector_available and not (go_stage_start() or {}).get("ok"):
            raise HTTPException(status_code=503, detail="采集器未确认操作，请刷新阶段状态后再试")
        with self.lock:
            self.stage_started_at = now()
            self.stage_totals = defaultdict(lambda: defaultdict(Counter))
            self.calibrated_stage_totals = defaultdict(lambda: defaultdict(Counter))
            self.stage_paused_at = None
            self.stage_accumulated_seconds = 0.0
            self.stage_alert_active = False
        return self.api_snapshot(interface_view)

    def stop_stage(self, interface_view: str = "physical") -> dict:
        if self.go_collector_available and not (go_stage_stop() or {}).get("ok"):
            raise HTTPException(status_code=503, detail="采集器未确认操作，请刷新阶段状态后再试")
        with self.lock:
            if self.stage_started_at:
                self.stage_accumulated_seconds += max(0, now() - self.stage_started_at)
            self.stage_paused_at = now()
            self.stage_started_at = None
        return self.api_snapshot(interface_view)

    def resume_stage(self, interface_view: str = "physical") -> dict:
        if self.go_collector_available and not (go_stage_resume() or {}).get("ok"):
            raise HTTPException(status_code=503, detail="采集器未确认操作，请刷新阶段状态后再试")
        with self.lock:
            if not self.stage_started_at:
                self.stage_started_at = now()
            self.stage_paused_at = None
        return self.api_snapshot(interface_view)

    def reset_stage(self, interface_view: str = "physical") -> dict:
        if self.go_collector_available and not (go_stage_reset(AUTO_START_STAGE) or {}).get("ok"):
            raise HTTPException(status_code=503, detail="采集器未确认操作，请刷新阶段状态后再试")
        with self.lock:
            self.stage_started_at = now() if AUTO_START_STAGE else None
            self.stage_totals = defaultdict(lambda: defaultdict(Counter))
            self.calibrated_stage_totals = defaultdict(lambda: defaultdict(Counter))
            self.stage_paused_at = None
            self.stage_accumulated_seconds = 0.0
            self.stage_alert_active = False
        return self.api_snapshot(interface_view)

    def history_summary(self, period: str) -> dict:
        return self.db.query_history(period)

    def clear_traffic_history(self) -> dict:
        with self.history_lock:
            self.db.clear_traffic_history()
            self.last_persist_totals = None
            self.last_process_persist_totals = None
        return {"ok": True}

    def mutate_settings(self, method, *args):
        with self.settings_lock, self.protection_lock:
            return method(*args)

    def alert_history(self, start: Optional[int] = None, end: Optional[int] = None, limit: int = 100) -> dict:
        safe_end = int(end or (now() + 1))
        safe_start = int(start or max(0, safe_end - HISTORY_RETENTION_DAYS * 86400))
        rows = self.db.query_alerts(safe_start, safe_end, limit)
        return {"alerts": rows, "count": len(rows), "start": safe_start, "end": safe_end}

    def upload_diagnostic(self, date_value: str) -> dict:
        return self.db.query_upload_diagnostic(date_value, limit=20)

    def ai_context(self, scope: str = "overview", diagnostic_date: Optional[str] = None) -> dict:
        """Build a bounded, aggregated context only when AI analysis is requested."""
        selected_scope = str(scope or "overview").strip().lower()
        if selected_scope not in {"overview", "history", "monitor", "all"}:
            selected_scope = "overview"
        history = {period: self.db.query_history(period) for period in ("day", "week", "month", "year")}
        overview = self.api_overview("physical")
        processes = self.process_rank("30s", 10).get("processes", [])
        docker = self.docker_containers()
        containers = [
            {
                "name": item.get("name"),
                "image": item.get("image"),
                "state": item.get("state"),
                "networkMode": item.get("networkMode"),
                "ports": int(item.get("portCount", len(item.get("ports") or [])) or 0),
                "protected": bool(item.get("protection", {}).get("enabled")),
            }
            for item in (docker.get("containers") or [])[:50]
        ]
        with self.lock:
            alerts = list(self.alerts)[-20:]
            rules = [
                {"id": rule.get("id"), "name": rule.get("name"), "metric": rule.get("metric"), "enabled": rule.get("enabled")}
                for rule in self.monitor_rules
            ]
        recent_evidence = self.db.query_alerts(
            max(0, int(now() - HISTORY_RETENTION_DAYS * 86400)),
            int(now() + 1),
            20,
        )
        context = {
            "scope": selected_scope,
            "generatedAt": now(),
            "overview": overview,
            "history": {
                period: {"period": value.get("period"), "totals": value.get("totals"), "buckets": (value.get("buckets") or [])[-120:]}
                for period, value in history.items()
            },
            "processTop30s": processes,
            "docker": {"enabled": docker.get("enabled"), "containers": containers},
            "system": system_status(),
            "monitorRules": rules,
            "recentAlerts": alerts,
            "recentAlertEvidence": recent_evidence,
        }
        if diagnostic_date:
            context["uploadDiagnostic"] = self.db.query_upload_diagnostic(diagnostic_date, limit=20)
        # Alert evidence and older process rows can contain full startup arguments.
        return ops_agent.redact(context)

    def ai_analyze(self, payload: AIAnalyzePayload) -> dict:
        context, messages = self._ai_analyze_messages(payload)
        try:
            result = chat_completion(self.ai_settings, messages)
        except AIServiceError as exc:
            return {"ok": False, "configured": bool(self.ai_settings.get("apiKey")), "detail": str(exc)}
        self._persist_ai_exchange(
            payload.question or "请分析当前数据，指出异常、公网上传风险和最值得关注的进程。",
            result.get("answer", ""),
            "analysis",
            result,
        )
        return {"ok": True, "scope": context["scope"], **result}

    def _ai_analyze_messages(self, payload: AIAnalyzePayload) -> tuple:
        question = (payload.question or "请分析当前数据，指出异常、公网上传风险和最值得关注的进程。")[:2000]
        context = self.ai_context(payload.scope, extract_date_from_text(question))
        messages = [
            {"role": "system", "content": self.ai_settings.get("systemPrompt") or default_ai_settings()["systemPrompt"]},
            {
                "role": "user",
                "content": f"请分析以下 NAS 流量统计摘要。{question}\n\n{json.dumps(context, ensure_ascii=False)}"[
                    :MAX_AI_CONTEXT_CHARS
                ],
            },
        ]
        return context, messages

    def ai_analyze_stream(self, payload: AIAnalyzePayload):
        context, messages = self._ai_analyze_messages(payload)
        for event in chat_completion_stream(self.ai_settings, messages):
            if event.get("type") == "done":
                self._persist_ai_exchange(
                    payload.question or "请分析当前数据，指出异常、公网上传风险和最值得关注的进程。",
                    event.get("answer", ""),
                    "analysis",
                    event,
                )
                event = {**event, "scope": context["scope"]}
            yield event

    def agent_query(self, question: str) -> dict:
        """Read-only operations agent: plan, run one whitelisted tool, explain, audit."""
        started = time.monotonic()
        context = ops_agent.CollectorContext(self, system_status)
        try:
            result = ops_agent.answer_question(question, dict(self.ai_settings or {}), context)
        except AIServiceError as error:
            result = {"ok": False, "error": str(error)}
        except Exception as error:  # noqa: BLE001 - never let the panel 500
            result = {"ok": False, "error": f"{type(error).__name__}: {error}"[:300]}
        duration_ms = int((time.monotonic() - started) * 1000)
        self.db.record_agent_audit({
            "createdAt": int(now()),
            "question": question,
            "tool": result.get("tool") or "",
            "args": result.get("args") or {},
            "ok": bool(result.get("ok")),
            "error": result.get("error") or "",
            "answerChars": len(str(result.get("answer") or "")),
            "calls": result.get("calls") or 0,
            "tokensEstimate": result.get("tokensEstimate") or 0,
            "durationMs": duration_ms,
        })
        payload = dict(result)
        payload["durationMs"] = duration_ms
        payload["usage"] = self.db.agent_usage_summary()
        return payload

    def ai_chat(self, payload: AIChatPayload) -> dict:
        try:
            messages = self._ai_chat_messages(payload)
            result = chat_completion(self.ai_settings, messages)
        except AIServiceError as exc:
            return {"ok": False, "configured": bool(self.ai_settings.get("apiKey")), "detail": str(exc)}
        self._persist_ai_exchange(self._chat_question(payload), result.get("answer", ""), "chat", result)
        return {"ok": True, **result}

    @staticmethod
    def _chat_question(payload: AIChatPayload) -> str:
        for item in reversed(payload.messages):
            if item.role == "user":
                return item.content[:6000]
        return ""

    def _persist_ai_exchange(self, question: str, answer: str, source: str, result: dict) -> None:
        if not question or not answer:
            return
        self.db.append_ai_messages(
            [
                {"role": "user", "content": question, "source": source},
                {
                    "role": "assistant",
                    "content": answer,
                    "source": source,
                    "truncated": bool(result.get("truncated")),
                },
            ]
        )

    def _ai_chat_messages(self, payload: AIChatPayload) -> list:
        context = self.ai_context("all", extract_date_from_text(self._chat_question(payload)))
        messages = [{"role": "system", "content": self.ai_settings.get("systemPrompt") or default_ai_settings()["systemPrompt"]}]
        for item in payload.messages[-19:]:
            role = item.role if item.role in {"user", "assistant"} else "user"
            messages.append({"role": role, "content": item.content[:6000]})
        if len(messages) == 1:
            raise AIServiceError("请输入问题")
        messages.insert(
            1,
            {
                "role": "system",
                "content": f"以下是当前统计摘要，请结合它回答，不要虚构数据：\n{json.dumps(context, ensure_ascii=False)}"[
                    :MAX_AI_CONTEXT_CHARS
                ],
            },
        )
        return messages

    def ai_chat_stream(self, payload: AIChatPayload):
        question = self._chat_question(payload)
        for event in chat_completion_stream(self.ai_settings, self._ai_chat_messages(payload)):
            if event.get("type") == "done":
                self._persist_ai_exchange(question, event.get("answer", ""), "chat", event)
            yield event

    @staticmethod
    def _configuration_path_value(snapshot: dict, path: str):
        value = snapshot
        for part in str(path or "").split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return copy.deepcopy(value)

    def _configuration_audit_changes(self, changes: list[dict]) -> list[dict]:
        return sanitize_configuration_audit(changes)

    def _ai_configuration_snapshot(self) -> dict:
        settings = self.get_settings()
        runtime_source = settings.get("runtime") if isinstance(settings, dict) else {}
        runtime = {
            key: runtime_source.get(key)
            for key in (
                "sampleSeconds",
                "retentionSeconds",
                "persistIntervalSeconds",
                "historyRetentionDays",
                "connectionActiveSeconds",
                "connectionRetentionSeconds",
                "conntrackRefreshSeconds",
                "autoStartStage",
                "dockerDiscovery",
            )
            if isinstance(runtime_source, dict) and key in runtime_source
        }
        monitor_source = settings.get("monitor") if isinstance(settings, dict) else {}
        monitor_source = monitor_source if isinstance(monitor_source, dict) else {}
        channels_source = monitor_source.get("channels")
        if not isinstance(channels_source, list):
            channels_source = (settings.get("notifications") or {}).get("channels", []) if isinstance(settings, dict) else []
        safe_channels = []
        for channel in channels_source[:50] if isinstance(channels_source, list) else []:
            if not isinstance(channel, dict):
                continue
            safe_channels.append(
                {
                    key: channel.get(key)
                    for key in (
                        "id",
                        "name",
                        "type",
                        "enabled",
                        "timeout",
                        "titleTemplate",
                        "bodyTemplate",
                        "urlTemplate",
                        "msgType",
                        "htmlHeight",
                    )
                    if key in channel
                }
                | {"urlConfigured": bool(channel.get("urlConfigured") or channel.get("url"))}
            )
        protection_source = monitor_source.get("containerRules")
        if not isinstance(protection_source, list):
            protection_source = (settings.get("containerProtection") or {}).get("rules", []) if isinstance(settings, dict) else []
        docker_source = (settings.get("docker") or {}).get("containers") if isinstance(settings, dict) else None
        if not isinstance(docker_source, dict):
            docker_source = (self.docker_overrides or {}).get("containers", {})
        safe_docker = {}
        for key, item in list(docker_source.items())[:100] if isinstance(docker_source, dict) else []:
            if not isinstance(item, dict):
                continue
            safe_docker[str(key)[:160]] = {
                "containerId": str(item.get("containerId") or "")[:12],
                "containerName": str(item.get("containerName") or "")[:120],
                "iconKey": str(item.get("iconKey") or "")[:64],
                "iconConfigured": bool(item.get("icon")),
                "ports": copy.deepcopy(item.get("ports") or [])[:100],
            }
        ai_source = public_ai_settings(self.ai_settings)
        ai = {
            key: ai_source.get(key)
            for key in ("enabled", "provider", "baseUrl", "model", "timeoutSeconds", "maxTokens", "systemPrompt")
        }
        return {
            "runtime": runtime,
            "monitor": {
                "rules": copy.deepcopy(monitor_source.get("rules") or self.monitor_rules)[:100],
            },
            "notifications": {"channels": safe_channels},
            "containerProtection": {"rules": copy.deepcopy(protection_source)[:100] if isinstance(protection_source, list) else []},
            "docker": {"containers": safe_docker},
            "ai": ai,
        }

    def create_ai_configuration_proposal(self, request: str, history_messages: Optional[List[AIChatMessage]] = None) -> dict:
        if not self.ai_settings.get("enabled") or not self.ai_settings.get("apiKey"):
            return {"ok": False, "configured": bool(self.ai_settings.get("apiKey")), "detail": "请先在设置中启用 AI 并填写 API Key"}
        question = str(request or "").strip()[:2000]
        if not question:
            return {"ok": False, "detail": "请输入想要修改的设置"}
        snapshot = self._ai_configuration_snapshot()
        schema = configuration_schema()
        messages = [
            {
                "role": "system",
                "content": (
                    "你是 NAS Traffic Lens 的安全设置助手。根据用户请求生成设置变更，"
                    "只能使用 schema 中的 path。禁止密码、API Key、Token、socket、路径、SQL、命令和环境变量。"
                    "只返回 JSON，不要 Markdown，不要解释。格式："
                    '{"changes":[{"path":"runtime.sampleSeconds","value":2,"summary":"...","risk":"低"}]}\n'
                    f"schema={json.dumps(schema, ensure_ascii=False, separators=(',', ':'))}"
                ),
            }
        ]
        for item in (history_messages or [])[-8:]:
            role = item.role if item.role in {"user", "assistant"} else "user"
            messages.append({"role": role, "content": item.content[:6000]})
        messages.append(
            {
                "role": "user",
                "content": f"当前非敏感设置：\n{json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))[:MAX_AI_CONTEXT_CHARS]}\n用户请求：{question}",
            }
        )
        try:
            result = chat_completion(self.ai_settings, messages)
            changes = parse_configuration_response(result.get("answer", ""))
            validated = validate_configuration_changes(changes, snapshot)
        except (AIServiceError, ValueError, TypeError) as exc:
            return {"ok": False, "configured": True, "detail": str(exc)[:300]}
        proposal_id = AI_CONFIGURATION_PROPOSALS.put({"changes": validated, "baseSnapshot": snapshot})
        proposal = AI_CONFIGURATION_PROPOSALS.get(proposal_id) or {}
        return {
            "ok": True,
            "requiresConfirmation": True,
            "proposal": {
                "id": proposal_id,
                "expiresAt": proposal.get("expiresAt"),
                "changes": validated,
                "message": "已生成配置变更预览，请确认后应用",
            },
        }

    def _sanitize_ai_docker_overrides(self, value: dict) -> dict:
        if not isinstance(value, dict):
            raise ValueError("Docker 配置格式无效")
        existing = (self.docker_overrides or {}).get("containers") or {}
        result = {"containers": {}}
        if len(value) > 500:
            raise ValueError("单次最多修改 500 个 Docker 容器配置")
        for raw_key, raw_item in value.items():
            if not isinstance(raw_item, dict):
                raise ValueError("Docker 容器配置格式无效")
            container_id = str(raw_item.get("containerId") or "")[:12]
            container_name = str(raw_item.get("containerName") or "").strip()[:120]
            base = existing.get(raw_key) if isinstance(existing.get(raw_key), dict) else {}
            if not container_id:
                container_id = str(base.get("containerId") or "")[:12]
            if not container_name:
                container_name = str(base.get("containerName") or "").strip()[:120]
            icon_key = str(raw_item.get("iconKey") or base.get("iconKey") or "").strip()[:64]
            if icon_key and not get_docker_icon(icon_key):
                raise ValueError(f"未知 Docker 图标：{icon_key}")
            if "icon" in raw_item and raw_item.get("icon") not in {None, "", base.get("icon", "")}:
                raise ValueError("AI 不能上传或修改自定义图标，请使用内置 iconKey")
            port_rows = raw_item.get("ports", base.get("ports", []))
            if not isinstance(port_rows, list):
                raise ValueError("Docker 端口配置格式无效")
            if len(port_rows) > 100:
                raise ValueError("单个容器最多修改 100 个端口")
            try:
                payload = DockerContainerPortsPayload(
                    containerId=container_id,
                    containerName=container_name,
                    icon=str(base.get("icon") or ""),
                    ports=[DockerPortPayload(**item) for item in port_rows[:100]],
                )
                cleaned = sanitize_docker_overrides(payload)
                if raw_key in existing and raw_key != cleaned["key"]:
                    raise ValueError("容器标识不能直接更改；请新增配置并明确删除旧项")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Docker 端口配置无效：{exc}") from None
            if icon_key:
                cleaned["iconKey"] = icon_key
            result["containers"][cleaned["key"]] = cleaned
        return result

    def _apply_ai_configuration_changes(self, changes: list[dict], current: dict) -> dict:
        next_snapshot = copy.deepcopy(current)
        collections = {
            "monitor.rules": self.monitor_rules,
            "notifications.channels": self.notification_channels,
            "containerProtection.rules": self.container_protection_rules,
            "docker.containers": (self.docker_overrides or {}).get("containers", {}),
        }
        for change in changes:
            parts = change["path"].split(".")
            target = next_snapshot
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            target[parts[-1]] = (
                merge_configuration_collection(collections[change["path"]], change["newValue"], change.get("removeIds", []))
                if change["path"] in collections else copy.deepcopy(change["newValue"])
            )

        runtime_settings = None
        monitor_rows = None
        channel_rows = None
        protection_rows = None
        ai_settings = None
        docker_overrides = None
        changed_paths = {change["path"] for change in changes}
        if any(path.startswith("runtime.") for path in changed_paths):
            runtime_settings = RuntimeSettingsPayload(**(next_snapshot.get("runtime") or {}))
        if "monitor.rules" in changed_paths:
            monitor_rows = [sanitize_monitor_rule(MonitorRule(**item)) for item in next_snapshot["monitor"]["rules"]]
        if "notifications.channels" in changed_paths:
            current_channels = {str(item.get("id")): item for item in self.notification_channels if isinstance(item, dict)}
            channel_rows = []
            for raw in next_snapshot["notifications"]["channels"]:
                item = dict(raw)
                existing = current_channels.get(str(item.get("id"))) or {}
                item.pop("urlConfigured", None)
                if existing and item.get("type") != existing.get("type"):
                    raise HTTPException(status_code=400, detail="请在通知渠道设置中修改类型并重新填写接收地址")
                item["token"] = existing.get("token", "")
                item["url"] = item.get("url", existing.get("url", ""))
                channel_rows.append(sanitize_notification_channel(NotificationChannel(**item)))
        if "containerProtection.rules" in changed_paths:
            protection_rows = [
                sanitize_container_protection_rule(ContainerProtectionRule(**item))
                for item in next_snapshot["containerProtection"]["rules"]
            ]
        if any(path.startswith("ai.") for path in changed_paths):
            ai_payload = dict(public_ai_settings(self.ai_settings))
            ai_payload.update({"apiKey": ""})
            for change in changes:
                if change["path"].startswith("ai."):
                    ai_payload[change["path"].split(".", 1)[1]] = change["newValue"]
            ai_settings = self.ai_settings_candidate(ai_payload)
        if "docker.containers" in changed_paths:
            change = next(item for item in changes if item["path"] == "docker.containers")
            updates = self._sanitize_ai_docker_overrides(change["newValue"])["containers"]
            docker_overrides = {"containers": merge_configuration_collection(
                collections["docker.containers"], updates, change.get("removeIds", []),
            )}

        settings_to_save = {}
        if runtime_settings is not None:
            settings_to_save["runtime_settings"] = runtime_settings.model_dump()
        if monitor_rows is not None:
            settings_to_save["monitor_rules"] = {"rules": monitor_rows}
        if channel_rows is not None:
            settings_to_save["notification_channels"] = {"channels": channel_rows}
        if protection_rows is not None:
            settings_to_save["container_protection_rules"] = {"rules": protection_rows}
        if ai_settings is not None:
            settings_to_save["ai_settings"] = ai_settings
        if docker_overrides is not None:
            settings_to_save["docker_overrides"] = docker_overrides
        result = self.db.set_settings_atomic(settings_to_save, self._configuration_audit_changes(changes), source="ai")
        if not result.get("ok"):
            raise ValueError("设置保存失败")

        if runtime_settings is not None:
            previous_docker_discovery = ENABLE_DOCKER_DISCOVERY
            apply_runtime_settings(runtime_settings)
            if hasattr(self, "container_status"):
                self.container_status["enabled"] = ENABLE_DOCKER_DISCOVERY
                if previous_docker_discovery != ENABLE_DOCKER_DISCOVERY:
                    self.last_container_refresh = 0.0
        if monitor_rows is not None:
            self.monitor_rules = monitor_rows
        if channel_rows is not None:
            self.notification_channels = channel_rows
        if protection_rows is not None:
            self.container_protection_rules = protection_rows
        if ai_settings is not None:
            self.ai_settings = ai_settings
        if docker_overrides is not None:
            self.docker_overrides = docker_overrides
        self.sync_legacy_settings()
        return self.get_settings()

    def apply_ai_configuration_proposal(self, proposal_id: str) -> dict:
        proposal = AI_CONFIGURATION_PROPOSALS.take(proposal_id)
        if not proposal:
            return {"ok": False, "detail": "配置预览不存在、已过期或已应用"}
        try:
            current = self._ai_configuration_snapshot()
            for change in proposal.get("changes") or []:
                current_value = self._configuration_path_value(current, change.get("path"))
                if current_value != change.get("oldValue"):
                    raise ValueError(f"设置已发生变化，请重新生成预览：{change.get('path')}")
            validated = validate_configuration_changes(proposal.get("changes") or [], current)
            result = self._apply_ai_configuration_changes(validated, current)
            return {"ok": True, "message": "设置已应用", **result}
        except (ValueError, TypeError) as exc:
            return {"ok": False, "detail": str(exc)[:300]}

    def ai_history(self) -> dict:
        return {"ok": True, "messages": self.db.get_ai_messages()}

    def clear_ai_history(self) -> dict:
        self.db.clear_ai_messages()
        return {"ok": True}

    def get_settings(self) -> dict:
        with self.settings_lock, self.protection_lock:
            return self._get_settings()

    def _get_settings(self) -> dict:
        self.sync_legacy_settings()
        ai_settings = normalize_ai_settings(getattr(self, "ai_settings", None))
        return {
            "appPort": APP_PORT,
            "version": APP_VERSION,
            "dbPath": str(DB_PATH),
            "authEnabled": bool(DASHBOARD_PASSWORD),
            "capabilities": {"clearAiKey": True},
            "captureInterfaces": self.capture_interfaces,
            "alerts": self.alert_settings.model_dump(),
            "notify": {
                **self.notify_settings.model_dump(),
                "webhookUrl": "",
                "webhookEnabled": bool(self.notify_settings.webhookUrl),
            },
            "ai": public_ai_settings(ai_settings),
            "monitor": {
                "rules": self.monitor_rules,
                "rulesRevision": agent_rules_revision(self.monitor_rules),
                "channels": [public_notification_channel(row) for row in self.notification_channels],
                "channelsRevision": agent_rules_revision(self.notification_channels),
                "containerRules": self.container_protection_rules,
                "containerRulesRevision": agent_rules_revision(self.container_protection_rules),
                "containerStates": copy.deepcopy(self.container_protection_states),
            },
            "runtime": {
                "appPort": APP_PORT,
                "version": APP_VERSION,
                "sampleSeconds": SAMPLE_SECONDS,
                "retentionSeconds": RETENTION_SECONDS,
                "persistIntervalSeconds": PERSIST_INTERVAL_SECONDS,
                "historyRetentionDays": HISTORY_RETENTION_DAYS,
                "connectionActiveSeconds": CONNECTION_ACTIVE_SECONDS,
                "connectionRetentionSeconds": CONNECTION_RETENTION_SECONDS,
                "autoStartStage": AUTO_START_STAGE,
                "conntrackRefreshSeconds": CONNTRACK_REFRESH_SECONDS,
                "dbPath": str(DB_PATH),
                "logDir": os.getenv("LOG_DIR", "/logs"),
                "dockerDiscovery": ENABLE_DOCKER_DISCOVERY,
                "dockerSocket": DOCKER_SOCKET,
                "captureInterfaces": self.capture_interfaces,
                "conntrackSource": self.conntrack_summary.get("source"),
                "conntrackAvailable": self.conntrack_summary.get("available"),
                "conntrackTruncated": self.conntrack_summary.get("truncated"),
                "conntrackScannedLines": self.conntrack_summary.get("scannedLines"),
                "conntrackMaxLines": CONNTRACK_MAX_LINES,
                "conntrackScanSeconds": CONNTRACK_SCAN_SECONDS,
                "conntrackConnectionMaxLines": CONNTRACK_CONNECTION_MAX_LINES,
                "conntrackConnectionScanSeconds": CONNTRACK_CONNECTION_SCAN_SECONDS,
                "minConntrackRefreshSeconds": MIN_CONNTRACK_REFRESH_SECONDS,
                "packetCapture": ENABLE_PACKET_CAPTURE,
                "collectorMode": COLLECTOR_MODE,
                "collectorProfile": COLLECTOR_PROFILE,
                "goCollectorEnabled": GO_COLLECTOR_ENABLED,
                "goCollectorAvailable": self.go_collector_available,
                "captureMaxEventsPerSecond": CAPTURE_MAX_EVENTS_PER_SECOND,
                "captureSampleRate": CAPTURE_SAMPLE_RATE,
                "captureDynamicSample": CAPTURE_DYNAMIC_SAMPLE,
                "captureMaxSampleRate": CAPTURE_MAX_SAMPLE_RATE,
                "systemTrafficCalibration": ENABLE_SYSTEM_TRAFFIC_CALIBRATION,
                "systemTrafficCalibrationThreshold": SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD,
                "socketRefreshSeconds": SOCKET_REFRESH_SECONDS,
                "processRecentSeconds": PROCESS_RECENT_SECONDS,
                "maxConnectionTracked": MAX_CONNECTION_TRACKED,
                "maxProcessTracked": MAX_PROCESS_TRACKED,
                "maxPortTracked": MAX_PORT_TRACKED,
                "maxDockerCacheEntries": MAX_DOCKER_CACHE_ENTRIES,
                "dockerApiMaxBytes": DOCKER_API_MAX_BYTES,
            },
                "labels": self.db.get_labels(),
                "dockerOverrides": self.docker_overrides,
                "dockerDiscovery": self.container_status,
                "containerProtection": {
                    "rules": self.container_protection_rules,
                    "states": self.container_protection_states,
                },
        }

    def diagnostics(self) -> dict:
        process = psutil.Process()
        memory = process.memory_info()
        with self.lock:
            recent_process_keys = sum(len(processes) for processes in self.process_recent.values())
            return {
                "timestamp": now(),
                "memory": {
                    "rssBytes": memory.rss,
                    "vmsBytes": memory.vms,
                },
                "threads": process.num_threads(),
                "caches": {
                    "interfaces": len(self.iface_totals),
                    "processTotals": len(self.process_totals),
                    "portTotals": len(self.port_totals),
                    "connectionTotals": len(self.conn_totals),
                    "processRecentBuckets": len(self.process_recent),
                    "processRecentKeys": recent_process_keys,
                    "dockerStats": len(self.docker_stats_cache),
                    "dockerWebProbes": len(self.docker_web_probe_cache),
                    "socketMap": len(self.socket_map),
                    "containerPorts": len(self.container_ports),
                    "containerRows": len(self.container_rows),
                    "rateHistory": len(self.history),
                },
                "capture": {
                    "enabled": ENABLE_PACKET_CAPTURE,
                    "collectorMode": COLLECTOR_MODE,
                    "collectorProfile": COLLECTOR_PROFILE,
                    "goCollectorAvailable": self.go_collector_available,
                    "interfaces": list(self.capture_interfaces),
                    "seenEvents": self.packet_seen,
                    "recordedEvents": self.recorded_packet_events,
                    "droppedEvents": self.capture_dropped_events,
                    "sampledEvents": self.capture_sampled_events,
                    "weightedBytes": self.capture_weighted_bytes,
                    "maxEventsPerSecond": CAPTURE_MAX_EVENTS_PER_SECOND,
                    "sampleRate": CAPTURE_SAMPLE_RATE,
                    "dynamicSample": CAPTURE_DYNAMIC_SAMPLE,
                    "maxSampleRate": CAPTURE_MAX_SAMPLE_RATE,
                },
                "calibration": {
                    "enabled": ENABLE_SYSTEM_TRAFFIC_CALIBRATION,
                    "interfaces": len(self.calibrated_iface_totals),
                    "stageInterfaces": len(self.calibrated_stage_totals),
                    "threshold": SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD,
                    "minBytes": SYSTEM_TRAFFIC_CALIBRATION_MIN_BYTES,
                    "maxFactor": SYSTEM_TRAFFIC_CALIBRATION_MAX_FACTOR,
                },
                "conntrack": dict(self.conntrack_summary),
                "limits": {
                    "minConntrackRefreshSeconds": MIN_CONNTRACK_REFRESH_SECONDS,
                    "conntrackMaxLines": CONNTRACK_MAX_LINES,
                    "conntrackScanSeconds": CONNTRACK_SCAN_SECONDS,
                    "conntrackConnectionMaxLines": CONNTRACK_CONNECTION_MAX_LINES,
                    "conntrackConnectionScanSeconds": CONNTRACK_CONNECTION_SCAN_SECONDS,
                    "maxRateHistoryPoints": MAX_RATE_HISTORY_POINTS,
                    "processRecentSeconds": PROCESS_RECENT_SECONDS,
                    "maxConnectionTracked": MAX_CONNECTION_TRACKED,
                    "maxProcessTracked": MAX_PROCESS_TRACKED,
                    "maxPortTracked": MAX_PORT_TRACKED,
                    "maxDockerCacheEntries": MAX_DOCKER_CACHE_ENTRIES,
                },
            }

    def docker_containers(self, refresh: bool = False) -> dict:
        self.refresh_container_ports(force=refresh)
        with self.lock:
            return {
                "enabled": ENABLE_DOCKER_DISCOVERY,
                "status": dict(self.container_status),
                "containers": [docker_container_summary(row) for row in self.container_rows],
                "overrides": self.docker_overrides,
                "protection": {
                    "rules": self.container_protection_rules,
                    "states": self.container_protection_states,
                },
            }

    def docker_container_detail(self, container_id: str) -> dict:
        self.refresh_container_ports()
        selected = str(container_id or "").strip().lstrip("/")
        with self.lock:
            row = self.container_rows_by_id.get(selected) or self.container_rows_by_id.get(selected[:12])
            status = dict(self.container_status)
        if not row:
            return {"ok": False, "detail": "container not found", "status": status}
        return {"ok": True, "enabled": ENABLE_DOCKER_DISCOVERY, "status": status, "container": serialize_docker_container_detail(row)}

    def docker_container_stats(self, container_id: str, refresh: bool = False) -> dict:
        selected = str(container_id or "").strip().lstrip("/")[:12]
        requested_at = now()
        with self.docker_stats_locks[hash(selected) % len(self.docker_stats_locks)]:
            return self._docker_container_stats(selected, refresh, requested_at)

    def _docker_container_stats(self, container_id: str, refresh: bool, requested_at: float) -> dict:
        selected = str(container_id or "").strip().lstrip("/")[:12]
        if not selected:
            return {"ok": False, "detail": "missing container id"}
        self.refresh_container_ports()
        with self.lock:
            row = self.container_rows_by_id.get(selected)
        if not row:
            return {"ok": False, "detail": "container not found", "stats": {}}
        current_time = now()
        with self.lock:
            cached = self.docker_stats_cache.get(selected)
            if cached and (not refresh or cached.get("cachedAt", 0) >= requested_at) and current_time - float(cached.get("cachedAt") or 0) < max(1.0, DOCKER_STATS_CACHE_SECONDS):
                return {"ok": bool(cached.get("stats")), "cached": True, "stats": cached.get("stats") or {}, "cachedAt": cached.get("cachedAt")}
        stats = docker_container_stats(selected)
        cached = {"cachedAt": now(), "stats": stats}
        with self.lock:
            self.docker_stats_cache[selected] = cached
        return {"ok": bool(stats), "cached": False, "stats": stats, "cachedAt": cached["cachedAt"]}

    def docker_port_probe(self, payload: DockerPortProbePayload) -> dict:
        port = int(payload.port)
        path = normalize_docker_path(payload.path or "/") or "/"
        key = docker_port_probe_key(port, path)
        current_time = now()
        with self.lock:
            cached = self.docker_web_probe_cache.get(key)
            if cached and not payload.refresh and current_time - float(cached.get("checkedAt") or 0) < max(60, DOCKER_WEB_PROBE_TTL_SECONDS):
                return {"ok": True, "cached": True, **cached}
        host = payload.host or "127.0.0.1"
        result = probe_web_endpoint(host, port, path)
        with self.lock:
            self.docker_web_probe_cache[key] = result
        self.refresh_container_ports(force=True)
        return {"cached": False, **result}

    def update_alert_settings(self, settings: AlertSettings) -> dict:
        self.monitor_rules = rules_from_alert_settings(settings)
        with self.lock:
            self.high_tx_started_at = None
            self.high_tx_alert_active = False
            self.stage_alert_active = False
        self.db.set_setting("monitor_rules", {"rules": self.monitor_rules})
        self.sync_legacy_settings()
        return self.get_settings()

    def update_notify_settings(self, settings: NotifySettings) -> dict:
        url = sanitize_http_url(settings.webhookUrl or "")
        if settings.webhookUrl.strip() and not url:
            raise HTTPException(status_code=400, detail="通知地址必须使用有效的 HTTP 或 HTTPS 地址")
        if not url and settings.webhookEnabled:
            url = next((item["url"] for item in self.notification_channels
                        if item.get("id") == "webhook" and item.get("type") == settings.channel), "")
        primary = {
            "id": "webhook",
            "name": "Webhook",
            "type": (settings.channel or "webhook").strip().lower(),
            "enabled": bool(url),
            "url": url,
            "token": "",
            "timeout": max(1, min(30, float(settings.webhookTimeout or 5))),
            "titleTemplate": DEFAULT_NOTIFY_TITLE_TEMPLATE,
            "bodyTemplate": DEFAULT_NOTIFY_BODY_TEMPLATE,
            "urlTemplate": "",
            "msgType": "text",
            "htmlHeight": 200,
        }
        self.notification_channels = [primary, *[channel for channel in self.notification_channels if channel.get("id") != "webhook"]]
        self.db.set_setting("notification_channels", {"channels": self.notification_channels})
        self.sync_legacy_settings()
        return self.get_settings()

    def update_monitor_rules(self, payload: MonitorRulesPayload) -> dict:
        with self.settings_lock, self.protection_lock:
            if payload.expectedRevision is not None and payload.expectedRevision != agent_rules_revision(self.monitor_rules):
                raise HTTPException(status_code=409, detail="rules changed; reload before retry")
            self.monitor_rules = [sanitize_monitor_rule(rule) for rule in payload.rules]
            self.db.set_setting("monitor_rules", {"rules": self.monitor_rules})
            self.sync_legacy_settings()
            return self.get_settings()

    def update_notification_channels(self, payload: NotificationChannelsPayload) -> dict:
        if payload.expectedRevision is not None and payload.expectedRevision != agent_rules_revision(self.notification_channels):
            raise HTTPException(status_code=409, detail="channels changed; reload before retry")
        previous = {row["id"]: row for row in self.notification_channels}
        channels = []
        for channel in payload.channels:
            row = sanitize_notification_channel(channel)
            if channel.url.strip() and not row["url"]:
                raise HTTPException(status_code=400, detail="通知地址必须使用有效的 HTTP 或 HTTPS 地址")
            saved = previous.get(row["id"], {})
            if saved.get("type") == row["type"]:
                if not row["url"] and row["id"] not in payload.clearUrls:
                    row["url"] = saved.get("url", "")
                if not row["token"] and row["id"] not in payload.clearTokens:
                    row["token"] = saved.get("token", "")
            channels.append(row)
        if not self.db.set_setting("notification_channels", {"channels": channels}).get("ok"):
            raise HTTPException(status_code=500, detail="通知渠道保存失败")
        self.notification_channels = channels
        self.sync_legacy_settings()
        return self.get_settings()

    def update_container_protection_rules(self, payload: ContainerProtectionRulesPayload) -> dict:
        with self.settings_lock, self.protection_lock:
            if payload.expectedRevision is not None and payload.expectedRevision != agent_rules_revision(self.container_protection_rules):
                raise HTTPException(status_code=409, detail="rules changed; reload before retry")
            rows = [sanitize_container_protection_rule(rule) for rule in payload.rules]
            result = self.db.set_setting("container_protection_rules", {"rules": rows})
            if not result.get("ok"):
                raise HTTPException(status_code=500, detail="容器保护规则保存失败")
            self.container_protection_rules = rows
            self.container_protection_states = restore_states(
                durable_states(self.container_protection_states, {row["id"] for row in rows}),
                {row["id"] for row in rows},
            )
            release_legacy_restart_limits(self.container_protection_states, rows)
            return self.get_settings()

    def update_runtime_settings(self, payload: RuntimeSettingsPayload) -> dict:
        previous_docker_discovery = ENABLE_DOCKER_DISCOVERY
        settings = apply_runtime_settings(RuntimeSettingsPayload(**payload.model_dump()))
        self.db.set_setting("runtime_settings", settings.model_dump())
        if previous_docker_discovery != ENABLE_DOCKER_DISCOVERY:
            with self.lock:
                self.last_container_refresh = 0.0
                self.container_status["enabled"] = ENABLE_DOCKER_DISCOVERY
            self.refresh_container_ports(force=True)
        return self.get_settings()

    def ai_settings_candidate(self, values: dict) -> dict:
        if str(values.get("baseUrl") or "").strip() and not clean_base_url(values["baseUrl"]):
            raise HTTPException(status_code=400, detail="请填写有效的 HTTP 或 HTTPS 服务地址，不要包含凭据、参数或片段")
        candidate = normalize_ai_settings(values, existing=self.ai_settings)
        if self.ai_settings.get("apiKey") and not candidate["apiKey"] and not values.get("clearApiKey"):
            raise HTTPException(status_code=400, detail="更换 AI 服务商或地址时，请填写新密钥或明确清除原密钥")
        return candidate

    def update_ai_settings(self, payload: AISettingsPayload) -> dict:
        candidate = self.ai_settings_candidate(payload.model_dump())
        if not self.db.set_setting("ai_settings", candidate).get("ok"):
            raise HTTPException(status_code=500, detail="AI 配置保存失败")
        self.ai_settings = candidate
        return self.get_settings()

    def test_notification_channel(self, channel_id: str) -> dict:
        channel = next((item for item in self.notification_channels if item.get("id") == channel_id), None)
        if not channel:
            return {"ok": False, "detail": "channel not found"}
        alert = {
            "id": f"test-{int(now())}",
            "timestamp": now(),
            "type": "test",
            "severity": "info",
            "message": "通知渠道测试",
            "value": 1,
            "threshold": 1,
            "ruleId": "notification-test",
            "channelIds": [channel_id],
        }
        result = dispatch_notification_alert(alert, channel, APP_NAME, APP_VERSION, raise_error=False)
        return {"ok": result.get("ok", False), **result}

    def clear_alerts(self) -> dict:
        with self.lock:
            self.alerts.clear()
        self.db.clear_alerts()
        return {"ok": True}

    def set_label(self, key: str, label: str) -> dict:
        result = self.db.set_label(key, label)
        self.refresh_container_ports(force=True)
        return result

    def update_docker_container_ports(self, payload: DockerContainerPortsPayload) -> dict:
        try:
            cleaned = sanitize_docker_overrides(payload)
        except ValueError as exc:
            return {"ok": False, "detail": str(exc)}
        with self.lock:
            containers = dict((self.docker_overrides or {}).get("containers") or {})
            if cleaned["ports"] or cleaned["icon"] or cleaned["iconKey"]:
                containers[cleaned["key"]] = {
                    "containerId": cleaned["containerId"],
                    "containerName": cleaned["containerName"],
                    "icon": cleaned["icon"],
                    "iconKey": cleaned["iconKey"],
                    "ports": cleaned["ports"],
                    "updatedAt": int(now()),
                }
            else:
                containers.pop(cleaned["key"], None)
            self.docker_overrides = {"containers": containers}
        self.db.set_setting("docker_overrides", self.docker_overrides)
        self.refresh_container_ports(force=True)
        return self.docker_containers()


def log_status() -> dict:
    log_dir = Path(os.getenv("LOG_DIR", "/logs"))
    files = []
    if log_dir.exists():
        for path in sorted(log_dir.glob("*.log")):
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append({"name": path.name, "size": stat.st_size, "modified": stat.st_mtime})
    return {"dir": str(log_dir), "files": files}


def parse_packet(packet) -> Optional[Tuple[str, str, str, int, int, int]]:
    try:
        if packet.haslayer(IP):
            ip = packet[IP]
            src, dst = ip.src, ip.dst
        elif packet.haslayer(IPv6):
            ip = packet[IPv6]
            src, dst = ip.src, ip.dst
        else:
            return None

        if packet.haslayer(TCP):
            layer = packet[TCP]
            proto = "tcp"
        elif packet.haslayer(UDP):
            layer = packet[UDP]
            proto = "udp"
        else:
            return None

        return src, dst, proto, int(layer.sport), int(layer.dport), len(packet)
    except Exception:
        return None


def get_local_addresses() -> set:
    addresses = set()
    for addr_list in psutil.net_if_addrs().values():
        for addr in addr_list:
            if addr.family in (socket.AF_INET, socket.AF_INET6):
                addresses.add(addr.address.split("%")[0])
    return addresses


def conntrack_paths() -> List[Path]:
    return [
        Path("/host/proc/net/nf_conntrack"),
        Path("/proc/net/nf_conntrack"),
        Path("/host/proc/net/ip_conntrack"),
        Path("/proc/net/ip_conntrack"),
    ]


def selected_conntrack_path() -> Optional[Path]:
    return next((path for path in conntrack_paths() if path.exists()), None)


def parse_conntrack_line(line: str) -> Optional[dict]:
    parts = line.split()
    proto_index = next((index for index, value in enumerate(parts) if value.lower() in {"tcp", "udp"}), None)
    if proto_index is None:
        return None
    proto = parts[proto_index].lower()

    timeout = 0
    int_values = []
    for value in parts[proto_index + 1 :]:
        if "=" in value or value.startswith("["):
            break
        try:
            int_values.append(int(value))
        except ValueError:
            continue
    if int_values:
        timeout = int_values[-1]

    state = ""
    for value in parts[proto_index + 1 :]:
        if "=" in value:
            break
        cleaned = value.strip("[]").upper()
        if cleaned in {
            "SYN_SENT",
            "SYN_RECV",
            "ESTABLISHED",
            "FIN_WAIT",
            "TIME_WAIT",
            "CLOSE",
            "CLOSE_WAIT",
            "LAST_ACK",
            "LISTEN",
        }:
            state = cleaned
            break

    flags = {value.strip("[]").upper() for value in parts if value.startswith("[") and value.endswith("]")}
    values: Dict[str, List[str]] = defaultdict(list)
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        values[key].append(value)

    src_values = values.get("src", [])
    dst_values = values.get("dst", [])
    sport_values = values.get("sport", [])
    dport_values = values.get("dport", [])
    bytes_values = values.get("bytes", [])
    packet_values = values.get("packets", [])
    if not src_values or not dst_values:
        return None

    def parse_int(items: List[str], index: int = 0) -> int:
        try:
            return int(items[index])
        except (IndexError, TypeError, ValueError):
            return 0

    addresses = []
    for value in [*src_values, *dst_values]:
        try:
            ipaddress.ip_address(value)
            addresses.append(value)
        except ValueError:
            continue

    return {
        "proto": proto,
        "state": state,
        "flags": flags,
        "timeout": timeout,
        "src": src_values[0],
        "dst": dst_values[0],
        "sport": parse_int(sport_values),
        "dport": parse_int(dport_values),
        "replySrc": src_values[1] if len(src_values) > 1 else "",
        "replyDst": dst_values[1] if len(dst_values) > 1 else "",
        "replySport": parse_int(sport_values, 1),
        "replyDport": parse_int(dport_values, 1),
        "txBytes": parse_int(bytes_values),
        "rxBytes": parse_int(bytes_values, 1),
        "txPackets": parse_int(packet_values),
        "rxPackets": parse_int(packet_values, 1),
        "addresses": addresses,
    }


def conntrack_entry_is_active(entry: dict) -> bool:
    if CONNTRACK_COUNT_MODE == "raw":
        return True
    if int(entry.get("timeout") or 0) < max(0, CONNTRACK_MIN_TIMEOUT_SECONDS):
        return False
    flags = entry.get("flags") or set()
    if "UNREPLIED" in flags and not CONNTRACK_INCLUDE_UNREPLIED:
        return False
    proto = entry.get("proto")
    if proto == "tcp":
        state = (entry.get("state") or "").upper()
        return state in CONNTRACK_TCP_STATES
    if proto == "udp":
        return not CONNTRACK_UDP_REQUIRE_ASSURED or "ASSURED" in flags
    return False


def conntrack_scope(entry: dict) -> str:
    addresses = entry.get("addresses") or []
    return "lan" if addresses and all(is_lan_ip(value) for value in addresses) else "wan"


def read_conntrack_summary() -> dict:
    selected = selected_conntrack_path()
    if not selected:
        return {
            "available": False,
            "source": "capture",
            "detail": "",
            "mode": CONNTRACK_COUNT_MODE,
            "rawTotal": 0,
            "total": None,
            "wan": None,
            "lan": None,
            "truncated": False,
            "scannedLines": 0,
        }

    total = 0
    wan = 0
    lan = 0
    raw_total = 0
    truncated = False
    start = now()
    max_lines = max(1000, CONNTRACK_MAX_LINES)
    time_budget = max(0.1, CONNTRACK_SCAN_SECONDS)
    try:
        with selected.open("r", errors="ignore") as file:
            for line in file:
                raw_total += 1
                if raw_total > max_lines or now() - start > time_budget:
                    truncated = True
                    break
                entry = parse_conntrack_line(line)
                if not entry or not conntrack_entry_is_active(entry):
                    continue
                total += 1
                if conntrack_scope(entry) == "lan":
                    lan += 1
                else:
                    wan += 1
    except OSError:
        return {
            "available": False,
            "source": "capture",
            "detail": "",
            "mode": CONNTRACK_COUNT_MODE,
            "rawTotal": 0,
            "total": None,
            "wan": None,
            "lan": None,
            "truncated": False,
            "scannedLines": 0,
        }

    return {
        "available": True,
        "source": "conntrack",
        "detail": str(selected),
        "mode": CONNTRACK_COUNT_MODE,
        "rawTotal": raw_total,
        "total": total,
        "wan": wan,
        "lan": lan,
        "truncated": truncated,
        "scannedLines": raw_total,
        "scanSeconds": round(now() - start, 4),
    }


def read_conntrack_connections(
    scope: str = "all",
    proto: str = "all",
    direction: str = "all",
    owner: str = "",
    source: str = "",
    dest: str = "",
    min_bytes: int = 0,
    min_duration: int = 0,
    limit: int = 120,
    offset: int = 0,
) -> dict:
    selected = selected_conntrack_path()
    limit = max(1, min(300, int(limit or 120)))
    offset = max(0, int(offset or 0))
    if not selected:
        return {
            "source": "conntrack",
            "summary": {"total": 0, "wan": 0, "lan": 0},
            "pagination": {"total": 0, "limit": limit, "offset": offset, "page": 1, "pages": 1},
            "connections": [],
        }

    owner_lower = owner.lower().strip()
    source_lower = source.lower().strip()
    dest_lower = dest.lower().strip()
    rows = []
    summary = {"total": 0, "wan": 0, "lan": 0}
    heap_size = offset + limit
    filtered_total = 0
    raw_total = 0
    truncated = False
    start = now()
    max_lines = max(1000, CONNTRACK_CONNECTION_MAX_LINES)
    time_budget = max(0.1, CONNTRACK_CONNECTION_SCAN_SECONDS)
    try:
        with selected.open("r", errors="ignore") as file:
            for line in file:
                raw_total += 1
                if raw_total > max_lines or now() - start > time_budget:
                    truncated = True
                    break
                entry = parse_conntrack_line(line)
                if not entry or not conntrack_entry_is_active(entry):
                    continue
                row_scope = conntrack_scope(entry)
                if scope != "all" and row_scope != scope:
                    continue
                if proto != "all" and entry.get("proto") != proto:
                    continue
                src_ip = entry.get("replySrc") or entry.get("src") or ""
                dst_ip = entry.get("replyDst") or entry.get("dst") or ""
                src_text = f"{src_ip}:{entry.get('replySport') or entry.get('sport') or 0}"
                dst_text = f"{dst_ip}:{entry.get('replyDport') or entry.get('dport') or 0}"
                endpoint_scope = classify_connection_scope(src_text, dst_text)
                if scope != "all" and endpoint_scope != scope and row_scope != scope:
                    continue
                owner_text = " ".join(
                    str(value or "")
                    for value in (
                        entry.get("state"),
                        entry.get("proto"),
                        src_text,
                        dst_text,
                    )
                ).lower()
                if owner_lower and owner_lower not in owner_text:
                    continue
                if source_lower and source_lower not in src_text.lower():
                    continue
                if dest_lower and dest_lower not in dst_text.lower():
                    continue
                rx_bytes = int(entry.get("rxBytes") or 0)
                tx_bytes = int(entry.get("txBytes") or 0)
                if direction == "rx" and rx_bytes <= 0:
                    continue
                if direction == "tx" and tx_bytes <= 0:
                    continue
                if min_bytes and (rx_bytes + tx_bytes) < int(min_bytes):
                    continue
                duration = max(0, int(entry.get("timeout") or 0))
                if min_duration and duration < int(min_duration):
                    continue
                summary["total"] += 1
                if endpoint_scope in ("wan", "lan"):
                    summary[endpoint_scope] += 1
                filtered_total += 1
                row = {
                    "iface": "conntrack",
                    "scope": endpoint_scope,
                    "proto": entry.get("proto") or "unknown",
                    "direction": direction if direction in {"rx", "tx"} else ("tx" if tx_bytes >= rx_bytes else "rx"),
                    "source": src_text,
                    "dest": dst_text,
                    "rxBytes": rx_bytes,
                    "txBytes": tx_bytes,
                    "durationSeconds": duration,
                    "process": {"pid": None, "name": "conntrack", "cmdline": "", "container": {}},
                    "container": {},
                    "labelKey": "",
                    "label": "",
                }
                score = tx_bytes + rx_bytes
                entry_key = (score, filtered_total, row)
                if len(rows) < heap_size:
                    heapq.heappush(rows, entry_key)
                elif heap_size and entry_key > rows[0]:
                    heapq.heapreplace(rows, entry_key)
    except OSError:
        return {
            "source": "conntrack",
            "summary": {"total": 0, "wan": 0, "lan": 0},
            "pagination": {"total": 0, "limit": limit, "offset": offset, "page": 1, "pages": 1},
            "connections": [],
        }

    sorted_rows = [entry[2] for entry in sorted(rows, key=lambda row: (row[0], row[1]), reverse=True)]
    page_rows = sorted_rows[offset : offset + limit]
    return {
        "source": "conntrack",
        "summary": summary,
        "truncated": truncated,
        "scannedLines": raw_total,
        "scanSeconds": round(now() - start, 4),
        "pagination": {
            "total": filtered_total,
            "limit": limit,
            "offset": offset,
            "page": int(offset // limit) + 1,
            "pages": max(1, int((filtered_total + limit - 1) // limit)),
        },
        "connections": page_rows,
    }


def socket_connection_summary(socket_map: Dict[Tuple[str, str, str, int, int], dict]) -> dict:
    seen = set()
    total = wan = lan = 0
    for (proto, local_ip, remote_ip, local_port, remote_port), _process in socket_map.items():
        if remote_ip in {"0.0.0.0", "::"} and remote_port == 0:
            continue
        key = (proto, local_ip, remote_ip, int(local_port), int(remote_port))
        if key in seen:
            continue
        seen.add(key)
        total += 1
        if is_lan_ip(local_ip) and is_lan_ip(remote_ip):
            lan += 1
        else:
            wan += 1
    return {"available": bool(total), "total": total, "wan": wan, "lan": lan}


def slim_container_for_process(process: dict, include_detail: bool = False) -> dict:
    container = process.get("container") or {}
    if not isinstance(container, dict):
        return {}
    if include_detail:
        return {
            "id": str(container.get("id") or "")[:12],
            "name": str(container.get("name") or "")[:120],
            "image": str(container.get("image") or "")[:160],
            "label": str(container.get("label") or "")[:120],
            "labelKey": str(container.get("labelKey") or "")[:180],
            "hostPort": int(container.get("hostPort") or 0),
            "proto": str(container.get("proto") or "")[:8],
        }
    return {
        "id": str(container.get("id") or "")[:12],
        "name": str(container.get("name") or "")[:120],
        "label": str(container.get("label") or "")[:120],
    }


def process_key_for(process: dict, include_container_detail: bool = False) -> str:
    payload = {
        "pid": process.get("pid"),
        "name": str(process.get("name") or "unknown")[:120],
        "cmdline": str(process.get("cmdline") or "")[:240],
        "container": slim_container_for_process(process, include_container_detail),
    }
    return b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())


def parse_process_key(key: str) -> dict:
    try:
        padded = key + "=" * (-len(key) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return {
            "pid": data.get("pid"),
            "name": data.get("name") or "unknown",
            "cmdline": public_cmdline(data.get("cmdline") or ""),
            "container": data.get("container") or {},
        }
    except Exception:
        try:
            pid, name, cmdline = key.split("|", 2)
            return {"pid": None if pid == "unknown" else int(pid), "name": name, "cmdline": public_cmdline(cmdline), "container": {}}
        except Exception:
            return {"pid": None, "name": key or "unknown", "cmdline": "", "container": {}}


def parse_port_key(key: str) -> dict:
    try:
        proto, rest = key.split(":", 1)
        src, dst = rest.split("->", 1)
        return {"proto": proto, "sourcePort": int(src), "destPort": int(dst)}
    except Exception:
        return {"proto": "unknown", "sourcePort": 0, "destPort": 0}


def parse_connection_key(key: str) -> dict:
    try:
        iface, scope, proto, src, dst, process = key.split("|", 5)
        proc = parse_process_key(process)
        return {"iface": iface, "scope": scope, "proto": proto, "source": src, "dest": dst, "process": proc}
    except Exception:
        return {
            "iface": "unknown",
            "scope": "wan",
            "proto": "unknown",
            "source": "",
            "dest": "",
            "process": {"pid": None, "name": "unknown", "cmdline": "", "container": {}},
        }


def diff_rates(previous: dict, current: dict, elapsed: float) -> dict:
    result = {}
    for iface, current_item in current.items():
        previous_item = previous.get(iface, {"scopes": {}, "system": {}})
        scopes = {}
        for scope, current_counter in current_item.get("scopes", {}).items():
            prev_counter = previous_item.get("scopes", {}).get(scope, {"rxBytes": 0, "txBytes": 0})
            scopes[scope] = {
                "rxBps": max(0, current_counter["rxBytes"] - prev_counter.get("rxBytes", 0)) / elapsed,
                "txBps": max(0, current_counter["txBytes"] - prev_counter.get("txBytes", 0)) / elapsed,
            }
        current_system = current_item.get("system", {})
        previous_system = previous_item.get("system", {})
        result[iface] = {
            "scopes": scopes,
            "systemRxBps": max(0, current_system.get("rxBytes", 0) - previous_system.get("rxBytes", 0)) / elapsed,
            "systemTxBps": max(0, current_system.get("txBytes", 0) - previous_system.get("txBytes", 0)) / elapsed,
        }
    return result


def auth_secret() -> bytes:
    seed = APP_SECRET or f"{APP_NAME}:{DASHBOARD_PASSWORD}"
    return hashlib.sha256(seed.encode()).digest()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def create_session_token() -> str:
    payload = b64url(json.dumps({"exp": int(now()) + SESSION_TTL_SECONDS}, separators=(",", ":")).encode())
    sig = b64url(hmac.new(auth_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def valid_session_token(token: str) -> bool:
    try:
        payload, sig = token.split(".", 1)
        expected = b64url(hmac.new(auth_secret(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return False
        padded = payload + "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return int(data.get("exp", 0)) >= int(now())
    except Exception:
        return False


def is_public_path(path: str) -> bool:
    return path in {"/login", "/api/auth/login", "/api/auth/status", "/favicon.ico"}


LOGIN_HTML = Path(__file__).with_name("login.html").read_text(encoding="utf-8")


def same_origin_write(request: Request) -> bool:
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True  # Desktop and CLI clients have no browser origin.

    def origin_tuple(value):
        port = value.port if value.port is not None else (443 if value.scheme == "https" else 80)
        return value.scheme, value.hostname, port

    try:
        parsed = urllib.parse.urlsplit(origin)
        target = urllib.parse.urlsplit(str(request.base_url))
        return (
            parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
            and origin_tuple(parsed) == origin_tuple(target)
        )
    except ValueError:
        return False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(collector.start)
    yield


collector = TrafficCollector()
api_io_slots = asyncio.Semaphore(8)


async def run_blocking(method, *args):
    async with api_io_slots:
        return await asyncio.to_thread(method, *args)

login_failures: Dict[str, deque] = defaultdict(lambda: deque(maxlen=LOGIN_MAX_ATTEMPTS))
app = FastAPI(title=APP_NAME, lifespan=lifespan)
app.include_router(navigation_router(collector.db, run_blocking))
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    # Validation errors may contain input values, including credentials.
    errors = [{k: error[k] for k in ("loc", "type", "msg")} for error in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    try:
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not same_origin_write(request):
            response = JSONResponse({"detail": "请求来源与面板地址不匹配"}, status_code=403)
        elif DASHBOARD_PASSWORD and not is_public_path(path) and not valid_session_token(request.cookies.get(AUTH_COOKIE_NAME, "")):
            if path.startswith("/api/"):
                response = JSONResponse({"detail": "authentication required"}, status_code=401)
            else:
                response = RedirectResponse("/login", status_code=302)
        else:
            response = await call_next(request)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        if path.startswith("/api/"):
            response = JSONResponse({"detail": "internal server error"}, status_code=500)
        else:
            response = HTMLResponse("Internal Server Error", status_code=500)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    if path.startswith("/assets/") and response.status_code in {200, 304}:
        response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = "no-store"
    if response.headers.get("content-type", "").startswith("text/html") and path not in {"/docs", "/redoc", "/docs/oauth2-redirect"}:
        script = "'self'"
        if hasattr(request.state, "login_nonce"):
            script = f"'nonce-{request.state.login_nonce}'"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src {script}; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; object-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'"
        )
    return response


@app.get("/login")
async def login_page(request: Request):
    if not DASHBOARD_PASSWORD:
        return RedirectResponse("/", status_code=302)
    request.state.login_nonce = secrets.token_urlsafe(24)
    return HTMLResponse(LOGIN_HTML.replace("{{nonce}}", request.state.login_nonce))


@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict:
    return {
        "enabled": bool(DASHBOARD_PASSWORD),
        "authenticated": not DASHBOARD_PASSWORD or valid_session_token(request.cookies.get(AUTH_COOKIE_NAME, "")),
    }


@app.post("/api/auth/login")
async def auth_login(payload: LoginRequest, request: Request) -> JSONResponse:
    client = request.client.host if request.client else "unknown"
    if client not in login_failures and len(login_failures) >= max(16, LOGIN_FAILURE_CLIENT_LIMIT):
        oldest_client = min(
            login_failures,
            key=lambda key: login_failures[key][0] if login_failures[key] else now(),
        )
        login_failures.pop(oldest_client, None)
    attempts = login_failures[client]
    cutoff = now() - LOGIN_LOCK_SECONDS
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    if DASHBOARD_PASSWORD and len(attempts) >= LOGIN_MAX_ATTEMPTS:
        retry = max(1, int(attempts[0] + LOGIN_LOCK_SECONDS - now()) + 1)
        return JSONResponse({"detail": "too many attempts"}, status_code=429, headers={"Retry-After": str(retry)})

    if not DASHBOARD_PASSWORD or hmac.compare_digest(payload.password.encode(), DASHBOARD_PASSWORD.encode()):
        attempts.clear()
        response = JSONResponse({"ok": True})
        response.set_cookie(
            AUTH_COOKIE_NAME,
            create_session_token(),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
        )
        return response
    attempts.append(now())
    return JSONResponse({"detail": "invalid password"}, status_code=401)


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.delete_cookie(AUTH_COOKIE_NAME, secure=request.url.scheme == "https", httponly=True)
    return response


@app.get("/api/snapshot")
async def snapshot(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.api_snapshot, interfaces)


@app.get("/api/overview")
async def overview(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.api_overview, interfaces)


@app.get("/api/processes")
async def processes(period: str = "30s", limit: int = 30, start: Optional[int] = None, end: Optional[int] = None) -> dict:
    return await run_blocking(collector.process_rank, period, limit, start, end)


@app.get("/api/connections")
async def connections(
    mode: str = "capture",
    interfaces: str = "physical",
    iface: str = "all",
    scope: str = "all",
    proto: str = "all",
    direction: str = "all",
    owner: str = "",
    source: str = "",
    dest: str = "",
    min_bytes: int = 0,
    min_duration: int = 0,
    limit: int = 120,
    offset: int = 0,
) -> dict:
    return await run_blocking(collector.connection_detail,
        mode,
        interfaces,
        iface,
        scope,
        proto,
        direction,
        owner,
        source,
        dest,
        min_bytes,
        min_duration,
        limit,
        offset,
    )


@app.get("/api/history")
async def history(period: str = "day") -> dict:
    return await run_blocking(collector.history_summary, period)


@app.post("/api/history/clear")
async def clear_traffic_history() -> dict:
    return await run_blocking(collector.clear_traffic_history)


@app.get("/api/settings")
async def settings() -> dict:
    return await run_blocking(collector.get_settings)


@app.post("/api/settings/alerts")
async def update_alerts(settings_payload: AlertSettings) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_alert_settings, settings_payload)


@app.post("/api/settings/notify")
async def update_notify(settings_payload: NotifySettings) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_notify_settings, settings_payload)


@app.post("/api/settings/monitor")
async def update_monitor(payload: MonitorRulesPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_monitor_rules, payload)


@app.post("/api/settings/channels")
async def update_channels(payload: NotificationChannelsPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_notification_channels, payload)


@app.post("/api/settings/container-protection")
async def update_container_protection(payload: ContainerProtectionRulesPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_container_protection_rules, payload)


@app.post("/api/settings/container-protection/{rule_id}/reset")
async def reset_container_protection(rule_id: str) -> dict:
    return await run_blocking(collector.mutate_settings, collector.reset_container_protection, rule_id)


@app.post("/api/settings/runtime")
async def update_runtime(payload: RuntimeSettingsPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_runtime_settings, payload)


@app.get("/api/settings/ai")
async def ai_settings() -> dict:
    return public_ai_settings(collector.ai_settings)


@app.post("/api/settings/ai")
async def update_ai_settings(payload: AISettingsPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_ai_settings, payload)


@app.get("/api/ai/history")
async def ai_history() -> dict:
    return await asyncio.to_thread(collector.ai_history)


@app.delete("/api/ai/history")
async def clear_ai_history() -> dict:
    return await asyncio.to_thread(collector.clear_ai_history)


def _ai_sse_events(events):
    try:
        for event in events:
            yield f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"
    except AIServiceError as exc:
        error = {
            "type": "error",
            "ok": False,
            "configured": bool(collector.ai_settings.get("apiKey")),
            "detail": str(exc),
        }
        yield f"data: {json.dumps(error, ensure_ascii=False, separators=(',', ':'))}\n\n"
    except Exception:
        traceback.print_exc(file=sys.stderr)
        error = {"type": "error", "ok": False, "detail": "AI 流式响应异常，请查看服务日志"}
        yield f"data: {json.dumps(error, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _ai_streaming_response(events) -> StreamingResponse:
    return StreamingResponse(
        _ai_sse_events(events),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/ai/analyze")
async def ai_analyze(payload: AIAnalyzePayload, stream: bool = False):
    if stream:
        return _ai_streaming_response(collector.ai_analyze_stream(payload))
    return await asyncio.to_thread(collector.ai_analyze, payload)


@app.get("/api/ai/models")
async def ai_models(refresh: bool = False) -> dict:
    try:
        result = await asyncio.to_thread(list_models, collector.ai_settings, refresh)
    except AIServiceError as exc:
        return {
            "ok": False,
            "configured": bool(collector.ai_settings.get("apiKey")),
            "provider": collector.ai_settings.get("provider", "openai"),
            "models": [],
            "cached": False,
            "detail": str(exc),
        }
    return {"ok": True, "configured": True, **result}


@app.post("/api/ai/models")
async def ai_models_from_settings(payload: AISettingsPayload, refresh: bool = False) -> dict:
    candidate = collector.ai_settings_candidate(payload.model_dump())
    try:
        result = await asyncio.to_thread(list_models, candidate, refresh)
    except AIServiceError as exc:
        return {
            "ok": False,
            "configured": bool(candidate.get("apiKey")),
            "provider": candidate.get("provider", "openai"),
            "models": [],
            "cached": False,
            "detail": str(exc),
        }
    return {"ok": True, "configured": True, **result}


@app.post("/api/ai/chat")
async def ai_chat(payload: AIChatPayload, stream: bool = False):
    if stream:
        return _ai_streaming_response(collector.ai_chat_stream(payload))
    return await asyncio.to_thread(collector.ai_chat, payload)


@app.get("/api/agent/tools")
async def agent_tools() -> dict:
    return {
        "tools": ops_agent.tool_catalog(),
        "enabled": bool((collector.ai_settings or {}).get("enabled")),
        "configured": bool((collector.ai_settings or {}).get("model")),
        "usage": await asyncio.to_thread(collector.db.agent_usage_summary),
    }


def require_agent_write_access(request: Request) -> None:
    # The ordinary dashboard can be deployed without a password; remote mutations cannot.
    if not DASHBOARD_PASSWORD:
        raise HTTPException(status_code=403, detail="Agent writes require dashboard authentication")
    if not valid_session_token(request.cookies.get(AUTH_COOKIE_NAME, "")):
        raise HTTPException(status_code=401, detail="authentication required")


def agent_rule_rows(kind: str) -> list:
    if kind == "monitor":
        return collector.monitor_rules
    if kind == "protection":
        return collector.container_protection_rules
    raise HTTPException(status_code=404, detail="unknown rule kind")


def agent_rules_revision(rows: list) -> str:
    canonical = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def agent_rule_snapshot(kind: str) -> dict:
    with collector.settings_lock, collector.protection_lock:
        rows = copy.deepcopy(agent_rule_rows(kind))
        return {"rules": rows, "revision": agent_rules_revision(rows)}


def valid_agent_rule_id(value: str) -> bool:
    if not (isinstance(value, str) and bool(value) and value == value.strip() and len(value) <= 64
            and all(unicodedata.category(character) != "Cc" for character in value)):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def validate_agent_rule(kind: str, raw: dict) -> dict:
    model = MonitorRule if kind == "monitor" else ContainerProtectionRule
    if not isinstance(raw, dict) or set(raw) - set(model.model_fields):
        raise HTTPException(status_code=422, detail="invalid rule fields")
    if kind == "protection":
        for key, nested_model in (("containers", ContainerProtectionTarget), ("conditions", ContainerProtectionCondition)):
            items = raw.get(key, [])
            if not isinstance(items, list) or any(not isinstance(item, dict) or set(item) - set(nested_model.model_fields) for item in items):
                raise HTTPException(status_code=422, detail="invalid nested rule fields")
    try:
        rule = model.model_validate(raw, strict=True)
        if not valid_agent_rule_id(rule.id) or not rule.name.strip() or len(rule.name) > 80:
            raise ValueError
        if any(not item.strip() or len(item.strip()) > 64 or item != item.strip() for item in rule.channelIds):
            raise ValueError
        if kind == "monitor":
            if (rule.metric not in {"wan_tx_bps", "wan_rx_bps", "lan_tx_bps", "lan_rx_bps", "wan_connections", "total_connections", "stage_wan_tx_bytes", "daily_wan_tx_bytes"} or
                rule.operator not in {"gte", "lte"} or rule.scope not in {"wan", "lan", "all"} or
                rule.direction not in {"rx", "tx", "both"} or not 0 <= rule.threshold <= 2**53 - 1 or
                (rule.enabled and rule.threshold == 0) or not 0 <= rule.durationSeconds <= 2**53 - 1):
                raise ValueError
            expected_window = "day" if rule.metric == "daily_wan_tx_bytes" else "stage" if rule.metric == "stage_wan_tx_bytes" else "realtime"
            if "window" in raw and raw["window"] != expected_window:
                raise ValueError
            return sanitize_monitor_rule(rule)
        if (rule.logic not in {"and", "or"} or rule.action not in {"restart", "stop"} or
            not 0 <= rule.cooldownSeconds <= 2**53 - 1 or not 1 <= rule.maxActions <= 2**53 - 1 or
            not rule.conditions or len(rule.conditions) > 20 or
            any(c.metric not in {"cpuPercent", "memoryPercent", "memoryUsedBytes", "blkReadBps", "blkWriteBps", "blkIoBps"} or
                c.operator not in {"gte", "lte"} or not 0 <= c.threshold <= 2**53 - 1 or
                (rule.enabled and c.threshold == 0) or not 0 <= c.durationSeconds <= 2**53 - 1 for c in rule.conditions)):
            raise ValueError
        def valid_target(target):
            return all(value == value.strip() and len(value) <= length for value, length in (
                (target.containerId, 64), (target.containerName, 120),
                (target.composeProject, 120), (target.composeService, 120),
                (target.composeContainerNumber, 32)))
        if not valid_target(rule) or any(not valid_target(target) for target in rule.containers):
            raise ValueError
        if rule.targetMode == "single" and not (rule.containerId or rule.containerName or (rule.composeProject and rule.composeService)):
            raise ValueError
        if rule.targetMode == "selected" and (not rule.containers or any(not (t.containerId or t.containerName or (t.composeProject and t.composeService)) for t in rule.containers)):
            raise ValueError
        return sanitize_container_protection_rule(rule)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="invalid rule") from None


def agent_rule_mutate(kind: str, payload: AgentRuleMutation) -> dict:
    with collector.settings_lock, collector.protection_lock:
        current = agent_rule_rows(kind)
        if not re.fullmatch(r"[a-f0-9]{64}", payload.expectedRevision) or payload.expectedRevision != agent_rules_revision(current):
            raise HTTPException(status_code=409, detail="rules changed; reload before retry")
        ids = [row.get("id") for row in current]
        if len(set(ids)) != len(ids):
            raise HTTPException(status_code=409, detail="duplicate existing rule IDs")
        rows = copy.deepcopy(current)
        if payload.operation == "put":
            if payload.rule is None or payload.ruleId is not None:
                raise HTTPException(status_code=422, detail="put requires rule only")
            candidate_id = payload.rule.get("id")
            if candidate_id in ids:
                existing = rows[ids.index(candidate_id)]
                if set(existing) - set(payload.rule):
                    raise HTTPException(status_code=422, detail="replacement requires every existing field")
                if kind == "protection":
                    for key, nested_model in (("containers", ContainerProtectionTarget), ("conditions", ContainerProtectionCondition)):
                        items = payload.rule.get(key, [])
                        if isinstance(items, list) and any(isinstance(item, dict) and set(nested_model.model_fields) - set(item) for item in items):
                            raise HTTPException(status_code=422, detail="replacement requires complete nested fields")
            rule = validate_agent_rule(kind, payload.rule)
            rule_id = rule["id"]
            if rule_id in ids:
                rows[ids.index(rule_id)] = rule
            else:
                rows.append(rule)
        else:
            if payload.rule is not None or not valid_agent_rule_id(payload.ruleId):
                raise HTTPException(status_code=422, detail="delete requires ruleId only")
            rule_id = payload.ruleId
            if rule_id not in ids:
                raise HTTPException(status_code=404, detail="rule not found")
            rows.pop(ids.index(rule_id))
        changed = rows != current
        if kind == "monitor":
            if not collector.db.set_setting("monitor_rules", {"rules": rows}).get("ok"):
                raise HTTPException(status_code=500, detail="rule persistence failed")
            collector.monitor_rules = rows
            if changed:
                collector.rule_states.pop(rule_id, None)
            collector.sync_legacy_settings()
        else:
            # Keep other rules' live sampling state, and reset only the changed rule's windows.
            states = copy.deepcopy(collector.container_protection_states)
            if payload.operation == "delete":
                states.pop(rule_id, None)
            elif changed and rule_id in states:
                states[rule_id] = restore_states(durable_states({rule_id: states[rule_id]}, {rule_id}), {rule_id})[rule_id]
            if payload.operation == "put":
                release_legacy_restart_limits({rule_id: states.get(rule_id, {})}, [rule])
            # Commit rules and durable state in one transaction. This prevents a
            # deleted rule's old lock/history reviving if its ID is later reused.
            persisted = collector.db.set_settings_atomic({
                "container_protection_rules": {"rules": rows},
                "container_protection_states": durable_states(states, {row["id"] for row in rows}),
            })
            if not persisted.get("ok"):
                raise HTTPException(status_code=500, detail="rule persistence failed")
            collector.container_protection_rules = rows
            collector.container_protection_states = states
        return {"ok": True, "rules": copy.deepcopy(rows), "revision": agent_rules_revision(rows)}


@app.get("/api/agent/rules/{kind}")
async def agent_rules(kind: str) -> dict:
    return await run_blocking(agent_rule_snapshot, kind)


@app.post("/api/agent/rules/{kind}")
async def agent_rules_update(kind: str, payload: AgentRuleMutation, request: Request) -> dict:
    require_agent_write_access(request)
    return await run_blocking(agent_rule_mutate, kind, payload)


def agent_restart_container(container_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{12,64}", container_id):
        raise HTTPException(status_code=422, detail="a Docker container ID of 12 to 64 lowercase hexadecimal characters is required")
    # Serialize against automatic protection and other manual restarts; do not
    # alter protection history or cooldown for an explicitly requested action.
    with collector.protection_lock:
        return agent_restart_container_locked(container_id)


def agent_restart_container_locked(container_id: str) -> dict:
    result = docker_api_request("GET", "/containers/json?all=1", timeout=5.0)
    rows = result.get("json")
    if not result.get("ok") or not isinstance(rows, list):
        raise HTTPException(status_code=502, detail="Docker container discovery failed")
    ids = [row.get("Id") for row in rows if isinstance(row, dict)]
    if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in ids):
        raise HTTPException(status_code=502, detail="Docker container IDs unavailable")
    matches = [value for value in ids if value.startswith(container_id)]
    if not matches:
        raise HTTPException(status_code=404, detail="container not found")
    if len(matches) != 1:
        raise HTTPException(status_code=409, detail="container ID is ambiguous")
    full_id = matches[0]
    action = docker_api_request("POST", f"/containers/{full_id}/restart?t=10", timeout=30.0)
    if not action.get("ok"):
        raise HTTPException(status_code=502, detail="Docker restart failed")
    with collector.lock:
        collector.docker_stats_cache.pop(full_id[:12], None)
        collector.last_container_refresh = 0.0
    return {"ok": True, "action": "restart", "containerId": full_id}


@app.post("/api/agent/containers/{container_id}/restart")
async def agent_container_restart(container_id: str, request: Request) -> dict:
    require_agent_write_access(request)
    return await run_blocking(agent_restart_container, container_id)


@app.post("/api/agent/query")
async def agent_query(payload: AgentQueryPayload) -> dict:
    return await asyncio.to_thread(collector.agent_query, payload.question)


@app.get("/api/agent/audits")
async def agent_audits(limit: int = 50) -> dict:
    return {"audits": await asyncio.to_thread(collector.db.query_agent_audits, limit)}


@app.get("/api/ai/configure/schema")
async def ai_configuration_schema() -> dict:
    return configuration_schema()


@app.post("/api/ai/configure")
async def ai_configure(payload: AIConfigurePayload) -> dict:
    return await asyncio.to_thread(collector.create_ai_configuration_proposal, payload.request, payload.messages)


@app.post("/api/ai/configure/apply")
async def ai_configure_apply(payload: AIConfigureApplyPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.apply_ai_configuration_proposal, payload.proposalId)


@app.post("/api/notifications/test")
async def test_notification(payload: NotificationTestPayload) -> dict:
    return await run_blocking(collector.test_notification_channel, payload.channelId)


@app.post("/api/labels")
async def set_label(payload: LabelPayload) -> dict:
    return await run_blocking(collector.set_label, payload.key, payload.label)


@app.get("/api/alerts")
async def alerts(start: Optional[int] = None, end: Optional[int] = None, limit: int = 100) -> dict:
    return await asyncio.to_thread(collector.alert_history, start, end, limit)


@app.post("/api/alerts/clear")
async def clear_alerts() -> dict:
    return await run_blocking(collector.clear_alerts)


@app.get("/api/logs")
async def logs() -> dict:
    return log_status()


@app.get("/api/docker/icons")
async def docker_icons() -> dict:
    return {"icons": list_docker_icons()}


@app.get("/api/docker/containers")
async def docker_containers(refresh: bool = False) -> dict:
    return await run_blocking(collector.docker_containers, refresh)


@app.get("/api/docker/containers/{container_id}")
async def docker_container_detail_api(container_id: str) -> dict:
    return await run_blocking(collector.docker_container_detail, container_id)


@app.get("/api/docker/containers/{container_id}/stats")
async def docker_container_stats_api(container_id: str, refresh: bool = False) -> dict:
    return await run_blocking(collector.docker_container_stats, container_id, refresh)


@app.post("/api/docker/containers/ports")
async def update_docker_ports(payload: DockerContainerPortsPayload) -> dict:
    return await run_blocking(collector.mutate_settings, collector.update_docker_container_ports, payload)


@app.post("/api/docker/ports/probe")
async def probe_docker_port(payload: DockerPortProbePayload) -> dict:
    return await run_blocking(collector.docker_port_probe, payload)


@app.get("/api/system")
async def system() -> dict:
    return await run_blocking(system_status)


@app.get("/api/health")
async def health() -> dict:
    diagnostics = await run_blocking(collector.diagnostics)
    return {
        "ok": True,
        "version": APP_VERSION,
        "sniffers": len(collector.sniffers),
        "captureInterfaces": collector.capture_interfaces,
        "containerStatus": collector.container_status,
        "memory": diagnostics.get("memory"),
        "caches": diagnostics.get("caches"),
        "timestamp": now(),
    }


@app.get("/api/diagnostics")
async def diagnostics() -> dict:
    return await run_blocking(collector.diagnostics)


@app.get("/api/diagnostics/upload")
async def upload_diagnostics(date: str) -> dict:
    try:
        return await asyncio.to_thread(collector.upload_diagnostic, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/stage/start")
async def stage_start(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.start_stage, interfaces)


@app.post("/api/stage/stop")
async def stage_stop(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.stop_stage, interfaces)


@app.post("/api/stage/resume")
async def stage_resume(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.resume_stage, interfaces)


@app.post("/api/stage/reset")
async def stage_reset(interfaces: str = "physical") -> dict:
    return await run_blocking(collector.reset_stage, interfaces)


if FRONTEND_DIR.exists():
    assets = StaticFiles(directory=FRONTEND_DIR / "assets")
    app.mount("/assets", GZipMiddleware(assets, minimum_size=1024, compresslevel=4), name="assets")


@app.get("/{path:path}")
async def frontend(path: str):
    if path == 'api' or path.startswith('api/'):
        raise HTTPException(404, 'API endpoint not available in this server version')
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(index)
    return {"message": APP_NAME, "version": APP_VERSION, "api": "/api/snapshot"}
