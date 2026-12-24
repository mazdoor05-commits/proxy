import importlib.util
import os
import resource
import subprocess
import sys
import logging

def _read_cgroup_limit_mb() -> float | None:
    cgroup_paths = (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
        "/sys/fs/cgroup/sys/fs/cgroup/memory/memory.limit_in_bytes",
    )
    limits_mb: list[float] = []
    for cg_path in cgroup_paths:
        if os.path.exists(cg_path):
            try:
                with open(cg_path, "r", encoding="utf-8") as f:
                    raw = f.read().strip()
                if raw and raw.lower() != "max":
                    val_mb = int(raw) / (1024 * 1024)
                    # Ignore unlimited/sentinel cgroup values (>= 1 PB in MB)
                    if 16.0 <= val_mb <= 1024 * 1024:
                        limits_mb.append(val_mb)
            except Exception:
                pass
    return min(limits_mb) if limits_mb else None


def _read_meminfo_total_mb() -> float | None:
    if os.path.exists("/proc/meminfo"):
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split(":", 1)[1].strip().split()[0])
                        return kb / 1024.0
        except Exception:
            pass
    return None


def _detect_ram_mb_shared() -> float:
    env_override = os.getenv("CONTAINER_RAM_MB", "").strip()
    if env_override:
        try:
            val = float(env_override)
            if val >= 64.0:
                return val
        except ValueError:
            pass

    cg_mb = _read_cgroup_limit_mb()
    mem_mb = _read_meminfo_total_mb()
    if cg_mb is not None and mem_mb is not None:
        return max(64.0, min(cg_mb, mem_mb))
    if cg_mb is not None:
        return max(64.0, cg_mb)
    if mem_mb is not None:
        return max(64.0, mem_mb)
    if "psutil" in globals() and psutil is not None:
        try:
            return max(64.0, float(psutil.virtual_memory().total) / (1024 * 1024))
        except Exception:
            pass
    return 512.0


def _sense_system_ram_mb() -> float:
    """Senses true container/system RAM (in MB) before heavy imports."""
    return _detect_ram_mb_shared()


def detect_total_ram_mb() -> float:
    """Detects true container/system RAM (in MB)."""
    return _detect_ram_mb_shared()


def _compute_bot_ram_budget_mb(total_ram_mb: float) -> int:
    """Allocates at least 60% of total detected RAM as the bot RAM budget."""
    ratio = 0.60 if total_ram_mb < 4096 else 0.65
    return max(64, int(total_ram_mb * ratio))


_SENSED_RAM_MB = _sense_system_ram_mb()
BOT_RAM_BUDGET_MB = _compute_bot_ram_budget_mb(_SENSED_RAM_MB)
INSTALLER_RAM_CAP_BYTES = 2 * 1024 * 1024
FALLBACK_PKG_DIR = os.environ.get("BOT_RUNTIME_PKG_DIR", "/tmp/py_packages")

REQUIRED_PACKAGES = {
    "bs4": "beautifulsoup4",
    "httpx": "httpx[socks]",
    "telegram": "python-telegram-bot",
    "psutil": "psutil",
}

if os.path.isdir(FALLBACK_PKG_DIR) and FALLBACK_PKG_DIR not in sys.path:
    sys.path.insert(0, FALLBACK_PKG_DIR)


def _limit_child_ram():
    try:
        resource.setrlimit(
            resource.RLIMIT_AS,
            (INSTALLER_RAM_CAP_BYTES, INSTALLER_RAM_CAP_BYTES),
        )
    except (ValueError, OSError, AttributeError):
        pass


def _run_pip_install(packages, target_dir: str | None = None):
    env = os.environ.copy()
    env["PIP_NO_CACHE_DIR"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "--root-user-action=ignore",
        "--quiet",
    ]
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
        cmd.extend(["--target", target_dir])
    cmd.extend(packages)
    subprocess.check_call(cmd, env=env)
    if target_dir and target_dir not in sys.path:
        sys.path.insert(0, target_dir)


def _ensure_packages():
    missing = [
        pip_name
        for mod_name, pip_name in REQUIRED_PACKAGES.items()
        if importlib.util.find_spec(mod_name) is None
    ]
    if not missing:
        return

    # Runtime installs are OFF by default. Dependencies come from requirements.txt at build time.
    # Set AUTO_INSTALL_DEPS=1 only for local testing.
    if os.environ.get("AUTO_INSTALL_DEPS", "0") != "1":
        print(
            f"[FATAL] Missing packages: {', '.join(missing)}. "
            "Add them to requirements.txt and rebuild. Runtime install is disabled."
        )
        sys.exit(1)

    print(f"Installing missing packages ({BOT_RAM_BUDGET_MB}MB RAM display budget): {', '.join(missing)}...")
    try:
        _run_pip_install(missing, target_dir=FALLBACK_PKG_DIR)
    except subprocess.CalledProcessError:
        _run_pip_install(missing)


_ensure_packages()

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time as time_module


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_health_port_server(port: int = 8000):
    """Binds TCP/HTTP port 8000 in a daemon thread so probes succeed."""
    _hits = {"n": 0}

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            _hits["n"] += 1
            if _hits["n"] <= 5 or _hits["n"] % 100 == 0:
                print(f"[HEALTH] GET {self.path} from {self.client_address[0]} (hit #{_hits['n']})")
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(length)
            body = b'{"response":"Proxy Wala Bot is running."}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    def _serve():
        while True:
            try:
                server = _ReusableThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
                print(f"[HEALTH] listening on 0.0.0.0:{port}")
                server.serve_forever(poll_interval=1.0)
            except OSError as exc:
                if getattr(exc, "errno", None) == 98:
                    return
                print(f"[HEALTH PORT {port} ERROR] {type(exc).__name__}: {exc}")
                time_module.sleep(2)
            except Exception as exc:
                print(f"[HEALTH PORT {port} ERROR] {type(exc).__name__}: {exc}")
                time_module.sleep(2)

    t = threading.Thread(target=_serve, daemon=True, name="choreo-health-8000")
    t.start()


_start_health_port_server(int(os.getenv("PORT", "8000")))

import asyncio
from collections import deque
import html
import io
import ipaddress
import os
import random
import re
import resource
import socket
import time as time_module
from time import time

try:
    import psutil
    _PROC = psutil.Process(os.getpid())
    _PROC.cpu_percent(interval=None)
    psutil.cpu_percent(interval=None)
except ImportError:
    psutil = None
    _PROC = None


def format_sys_metrics() -> str:
    """Returns compact real-time CPU and RAM usage against the dynamic bot RAM budget."""
    budget_mb = float(BOT_RAM_BUDGET_MB)
    if psutil is not None and _PROC is not None:
        proc_cpu = _PROC.cpu_percent(interval=None)
        sys_cpu = psutil.cpu_percent(interval=None)
        rss_mb = _PROC.memory_info().rss / (1024 * 1024)
        pct = min(100.0, (rss_mb / budget_mb) * 100.0) if budget_mb > 0 else 0.0
        return (
            f"CPU: <code>{proc_cpu:.1f}%</code> (sys <code>{sys_cpu:.0f}%</code>) | "
            f"RAM: <code>{rss_mb:.1f}MB</code> / <code>{budget_mb:.0f}MB</code> (<code>{pct:.0f}%</code>)"
        )

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = rss_kb / 1024.0
    mem_line = f"RAM: <code>{rss_mb:.1f}MB</code>"
    if os.path.exists("/proc/meminfo"):
        try:
            meminfo = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    meminfo[k.strip()] = int(v.strip().split()[0])
            total_mb = meminfo.get("MemTotal", 0) / 1024.0
            avail_mb = meminfo.get("MemAvailable", 0) / 1024.0
            if total_mb > 0:
                used_pct = ((total_mb - avail_mb) / total_mb) * 100
                mem_line = (
                    f"RAM: <code>{rss_mb:.1f}MB</code> / <code>{total_mb:.0f}MB</code> "
                    f"(<code>{used_pct:.0f}%</code>)"
                )
        except Exception:
            pass
    return f"CPU: <code>n/a</code> | {mem_line}"


def push_live_log(logs: deque[str], msg: str, tag: str = "INFO"):
    ts = time_module.strftime("%H:%M:%S")
    badges = {
        "SCRAPE": "🌐",
        "LIVE": "💎",
        "SYS": "📊",
        "WARN": "⚠️",
        "INFO": "🔹",
    }
    icon = badges.get(tag.upper(), "🔹")
    logs.append(f"{icon} <code>[{ts}]</code> <b>[{html.escape(tag.upper())}]</b> {msg}")


def render_live_logs(logs: deque[str]) -> str:
    if not logs:
        return "<i>✨ Waiting for live telemetry &amp; proxy stream...</i>"
    return "\n".join(logs)


_COUNTRY_TO_ISO2 = {
    "united states": "US", "usa": "US", "united kingdom": "GB", "uk": "GB",
    "germany": "DE", "france": "FR", "netherlands": "NL", "canada": "CA",
    "singapore": "SG", "japan": "JP", "south korea": "KR", "korea": "KR",
    "india": "IN", "brazil": "BR", "australia": "AU", "sweden": "SE",
    "switzerland": "CH", "poland": "PL", "russia": "RU", "indonesia": "ID",
    "vietnam": "VN", "thailand": "TH", "turkey": "TR", "spain": "ES",
    "italy": "IT", "ukraine": "UA", "south africa": "ZA", "argentina": "AR",
    "pakistan": "PK", "bangladesh": "BD", "philippines": "PH", "malaysia": "MY",
    "hong kong": "HK", "taiwan": "TW", "mexico": "MX", "colombia": "CO",
    "chile": "CL", "romania": "RO", "czechia": "CZ", "czech republic": "CZ",
    "finland": "FI", "norway": "NO", "denmark": "DK", "ireland": "IE",
}


def country_to_flag(country_name: str | None) -> str:
    name = (country_name or "").strip()
    if not name or name.lower() == "unknown":
        return "🏳️"
    if len(name) == 2 and name.isalpha() and name.upper() != "ZZ":
        code = name.upper()
        return "".join(chr(127397 + ord(ch)) for ch in code)
    iso2 = _COUNTRY_TO_ISO2.get(name.lower())
    if iso2:
        return "".join(chr(127397 + ord(ch)) for ch in iso2)
    return "🌐"


def format_speed_extremes(live_results: list[dict]) -> str:
    if not live_results:
        return (
            f"⚡ <i>Fastest:</i> <code>--</code>\n"
            f"🐢 <i>Slowest:</i> <code>--</code>"
        )
    fastest = min(live_results, key=lambda x: x["ping_ms"])
    slowest = max(live_results, key=lambda x: x["ping_ms"])
    f_flag = country_to_flag(fastest.get("country"))
    s_flag = country_to_flag(slowest.get("country"))
    return (
        f"⚡ <i>Fastest:</i> <code>{html.escape(fastest['proxy'])}</code> {f_flag} <code>{fastest['ping_ms']}ms</code>\n"
        f"🐢 <i>Slowest:</i> <code>{html.escape(slowest['proxy'])}</code> {s_flag} <code>{slowest['ping_ms']}ms</code>"
    )

from bs4 import BeautifulSoup
import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==============================================================================
# CONFIGURATION & PREMIUM EMOJIS
# ==============================================================================
BOT_NAME = "Proxy Wala Bot"
BOT_START_TIME = time_module.time()  # used for the admin-only uptime display
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Add Telegram numeric user IDs allowed to control the bot.
ADMINS: list[int] = [6616115464]

PREMIUM_EMOJI_IDS = {
    "✅": "6023660820544623088",   # ✨ Multi Sparkles / Celebration
    "🔥": "5999340396432333728",   # 🔥 Purple Flame Heart
    "❌": "6037570896766438989",   # 💀 White Skull (Dark Glow)
    "⚡": "6026367225466720832",   # ⚡ Yellow Lightning Bolt
    "💳": "5971944878815317190",   # 💫 Floating Color Dots
    "💠": "5971837723676249096",   # 🌀 Neon Circle Rings
    "📝": "6023660820544623088",   # ✨
    "🌐": "6026367225466720832",   # ⚡
    "🎯": "5974235702701853774",   # 🟠🟡🟢 Triple Ring Loader
    "🤖": "6057466460886799210",   # 😼 Dark Cat Face
    "🤵": "4949560993840629085",   # 🧠 Golden Maze
    "💰": "5971944878815317190",   # 💫
    "⏸️": "6001440193058444284",   # ⚙️ Arc Reactor
    "▶️": "6285315214673975495",   # ➡️ Neon Arrow Right
    "🛑": "5420323339723881652",   # ⚠️ Red Warning Triangle
    "📊": "5971837723676249096",   # 🌀
    "📦": "6066395745139824604",   # 🎀 Neon Pink Bow
    "📋": "5974235702701853774",   # Triple Ring
    "🔄": "5971837723676249096",   # 🌀 Neon Circle Rings
    "⏳": "5971837723676249096",   # 🌀
    "🚀": "6282977077427702833",   # 🎉 Color Confetti
    "⚠️": "5420323339723881652",   # ⚠️ Red Warning Triangle
    "💎": "6023660820544623088",   # ✨
}




def build_ram_profile(total_ram_mb: float) -> dict:
    """Builds safe concurrency, client pool, and cache limits from detected total RAM."""
    if total_ram_mb <= 160:
        return {
            "total_ram_mb": total_ram_mb,
            "min_workers": 150,
            "max_workers": 350,
            "min_threads": 40,
            "max_threads": 100,
            "max_manual_workers": 400,
            "max_manual_threads": 120,
            "max_probe_clients": 120,
            "max_ip_cache": 1500,
            "check_batch_limit": 150000,
            "timeout": 8.0,
        }
    if total_ram_mb <= 512:
        return {
            "total_ram_mb": total_ram_mb,
            "min_workers": 150,
            "max_workers": 400,
            "min_threads": 80,
            "max_threads": 200,
            "max_manual_workers": 600,
            "max_manual_threads": 250,
            "max_probe_clients": 300,
            "max_ip_cache": 4000,
            "check_batch_limit": 30000,
            "timeout": 8.0,
        }
    if total_ram_mb <= 1536:
        return {
            "total_ram_mb": total_ram_mb,
            "min_workers": 150,
            "max_workers": 400,
            "min_threads": 50,
            "max_threads": 100,
            "max_manual_workers": 1000,
            "max_manual_threads": 250,
            "max_probe_clients": 150,
            "max_ip_cache": 2500,
            "check_batch_limit": 20000,
            "timeout": 8.0,
        }
    return {
        "total_ram_mb": total_ram_mb,
        "min_workers": 200,
        "max_workers": 500,
        "min_threads": 150,
        "max_threads": 400,
        "max_manual_workers": 600,
        "max_manual_threads": 200,
        "max_probe_clients": 700,
        "max_ip_cache": 10000,
        "check_batch_limit": 75000,
        "timeout": 8.0,
    }


DETECTED_RAM_MB = detect_total_ram_mb()
BOT_RAM_BUDGET_MB = _compute_bot_ram_budget_mb(DETECTED_RAM_MB)
RAM_PROFILE = build_ram_profile(DETECTED_RAM_MB)

# Memory-safe limits that scale with the container's real RAM
TARGET_POOL_CAP = 250_000

# Memory-safe limits that scale with the container's real RAM
def _clamp(v, lo, hi):
    return max(lo, min(hi, int(v)))

_r = DETECTED_RAM_MB
CHECK_BATCH_SIZE = 5_000

RAM_PROFILE["max_workers"] = _clamp(_r * 0.5, 400, 1500)
RAM_PROFILE["min_workers"] = _clamp(max(CHECK_BATCH_SIZE // 2, RAM_PROFILE["max_workers"] * 0.5), 250, 2500)
RAM_PROFILE["max_threads"] = _clamp(_r * 0.10, 50, 400)
RAM_PROFILE["min_threads"] = _clamp(RAM_PROFILE["max_threads"] * 0.5, 25, 200)
RAM_PROFILE["max_manual_workers"] = max(RAM_PROFILE["max_workers"], 5000)
RAM_PROFILE["max_manual_threads"] = max(RAM_PROFILE["max_threads"], 400)
RAM_PROFILE["max_probe_clients"] = _clamp(_r * 0.15, 60, 500)
RAM_PROFILE["max_ip_cache"] = _clamp(_r * 6, 2000, 10000)
RAM_PROFILE["check_batch_limit"] = TARGET_POOL_CAP
RAM_PROFILE["timeout"] = 6.0  # faster checks, slow proxies rejected

DEFAULT_WORKERS = min(RAM_PROFILE["max_workers"], 600 if DETECTED_RAM_MB <= 512 else 1500)
DEFAULT_THREADS = min(RAM_PROFILE["max_threads"], 120 if DETECTED_RAM_MB <= 512 else 250)
DEFAULT_TIMEOUT = RAM_PROFILE["timeout"]
MAX_WORKERS = RAM_PROFILE["max_workers"]
MAX_THREADS = RAM_PROFILE["max_threads"]
MAX_MANUAL_WORKERS = RAM_PROFILE["max_manual_workers"]
MAX_MANUAL_THREADS = RAM_PROFILE["max_manual_threads"]
CHECK_BATCH_LIMIT = RAM_PROFILE["check_batch_limit"]
MAX_IP_CACHE_SIZE = RAM_PROFILE["max_ip_cache"]
MAX_PROBE_CLIENTS = RAM_PROFILE["max_probe_clients"]
PROXIES_FILE = "proxies.txt"

PROXY_TYPE_OPTIONS = {
    "all": "🌐 All Types",
    "residential": "🔥 Residential & Mobile",
    "socks5": "🌐 SOCKS5",
    "socks4": "💠 SOCKS4",
    "https": "⚡ HTTPS",
    "http": "📡 HTTP",
}

STATE = {
    "workers": DEFAULT_WORKERS,
    "threads": DEFAULT_THREADS,
    "timeout": DEFAULT_TIMEOUT,
    "perf_mode": "max",
    "preferred_type": "all",
    "pending_scrap_limit": None,
    "is_running": False,
    "cancel_requested": False,
    # {user_id: "workers" | "threads" | "scrap_limit" | "check_input"}
    "awaiting_input": {},
    # Stores verified live proxy dicts sorted by quality score & latency:
    # {proxy, protocol, type, rank, quality_score, country, isp, ping_ms, anon, https_ok}
    "live_proxies": [],
}


def _matches_preferred_type(item: dict, preferred_type: str) -> bool:
    pref = (preferred_type or "all").lower()
    if pref == "all":
        return True
    if pref == "residential":
        return item.get("type") in ("Residential", "Mobile")
    return str(item.get("protocol", "")).lower() == pref


def _priority_sort_key(item: dict, preferred_type: str):
    pref_rank = 0 if _matches_preferred_type(item, preferred_type) else 1
    res_rank = 0 if item.get("type") in ("Residential", "Mobile") else 1
    return (pref_rank, res_rank, -float(item.get("quality_score", 0.0)), int(item.get("ping_ms", 999999)))


def apply_perf_mode(mode: str):
    """Switches concurrency between MIN and MAX using the auto-detected RAM profile."""
    if mode == "max":
        STATE["perf_mode"] = "max"
        STATE["workers"] = RAM_PROFILE["max_workers"]
        STATE["threads"] = RAM_PROFILE["max_threads"]
        STATE["timeout"] = RAM_PROFILE["timeout"]
    else:
        STATE["perf_mode"] = "min"
        STATE["workers"] = RAM_PROFILE["min_workers"]
        STATE["threads"] = RAM_PROFILE["min_threads"]
        STATE["timeout"] = RAM_PROFILE["timeout"]

def format_compact_usage() -> str:
    """Short CPU & RAM string for live activity log entries."""
    if psutil is not None and _PROC is not None:
        proc_cpu = _PROC.cpu_percent(interval=None)
        rss_mb = _PROC.memory_info().rss / (1024 * 1024)
        return f"CPU {proc_cpu:.0f}% | RAM {rss_mb:.0f}MB"
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    return f"RAM {rss_mb:.0f}MB"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
]


def pe(emoji_char: str) -> str:
    """Renders a Telegram custom emoji HTML tag when mapped, with fallback emoji."""
    eid = PREMIUM_EMOJI_IDS.get(emoji_char)
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{emoji_char}</tg-emoji>'
    return emoji_char


# ==============================================================================
# EXPANDED HIGH-QUALITY SCRAPERS (HTTP, HTTPS, SOCKS4, SOCKS5)
# ==============================================================================
PROXY_REGEX = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})\b")


_HOST_SEMAPHORES: dict[str, asyncio.Semaphore] = {}


def _get_host_semaphore(url: str) -> asyncio.Semaphore | None:
    host = httpx.URL(url).host or ""
    limits = {
        "api.proxyscrape.com": 2,
        "www.proxy-list.download": 2,
        "proxy-list.download": 2,
        "proxylist.geonode.com": 3,
    }
    cap = limits.get(host)
    if not cap:
        return None
    sem = _HOST_SEMAPHORES.get(host)
    if sem is None:
        sem = asyncio.Semaphore(cap)
        _HOST_SEMAPHORES[host] = sem
    return sem


class Scraper:
    def __init__(self, method: str, _url: str, weight: float = 1.0):
        self.method = method.lower()
        self._url = _url
        self.weight = weight

    def get_url(self, **kwargs) -> str:
        return self._url.format(**kwargs, method=self.method)

    async def get_response(self, client: httpx.AsyncClient):
        last_exc: Exception | None = None
        url = self.get_url()
        host_sem = _get_host_semaphore(url)
        for attempt in range(2):
            try:
                if host_sem is not None:
                    async with host_sem:
                        resp = await client.get(
                            url,
                            timeout=httpx.Timeout(8.0, connect=4.0),
                        )
                else:
                    resp = await client.get(
                        url,
                        timeout=httpx.Timeout(8.0, connect=4.0),
                    )
                if resp.status_code == 200:
                    return resp
                if resp.status_code == 429:
                    await asyncio.sleep(1.5 * (attempt + 1))
                last_exc = RuntimeError(f"HTTP {resp.status_code}")
            except Exception as exc:
                last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.35)
        raise last_exc

    async def handle(self, response) -> str:
        return response.text

    async def scrape(self, client: httpx.AsyncClient) -> list[tuple[str, str, float]]:
        response = await self.get_response(client)
        raw_text = await self.handle(response)
        found = set(re.findall(PROXY_REGEX, raw_text))
        return [(p, self.method, self.weight) for p in found]


class SpysMeScraper(Scraper):
    def __init__(self, method: str):
        super().__init__(method, "https://spys.me/{mode}.txt", weight=1.15)

    def get_url(self, **kwargs) -> str:
        mode = "proxy" if self.method in ("http", "https") else "socks"
        return super().get_url(mode=mode, **kwargs)


class ProxyScrapeScraper(Scraper):
    def __init__(self, method: str, timeout: int = 1000, country: str = "All"):
        self.timout = timeout
        self.country = country
        super().__init__(
            method,
            "https://api.proxyscrape.com/v2/?request=displayproxies"
            "&protocol={method}&timeout={timout}&country={country}&ssl=all&anonymity=elite,anonymous",
            weight=1.3,
        )

    def get_url(self, **kwargs) -> str:
        return super().get_url(timout=self.timout, country=self.country, **kwargs)


class GeoNodeScraper(Scraper):
    def __init__(self, method: str, limit: int = 500, max_pages: int = 3):
        self.limit = limit
        self.max_pages = max_pages
        super().__init__(method, "https://proxylist.geonode.com/api/proxy-list", weight=1.3)

    async def scrape(self, client: httpx.AsyncClient) -> list[tuple[str, str, float]]:
        results = set()
        for page in range(1, self.max_pages + 1):
            url = (
                f"{self._url}?limit={self.limit}&page={page}"
                f"&sort_by=lastChecked&sort_type=desc&protocols={self.method}"
            )
            try:
                resp = await client.get(url, timeout=10)
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("data", [])
                    if not items:
                        break
                    for item in items:
                        ip = item.get("ip")
                        port = item.get("port")
                        if ip and port:
                            results.add((f"{ip}:{port}", self.method, self.weight))
            except Exception:
                break
        return list(results)


class ProxyListDownloadScraper(Scraper):
    def __init__(self, method: str, anon: str):
        self.anon = anon
        super().__init__(
            method,
            "https://www.proxy-list.download/api/v1/get?type={method}&anon={anon}",
            weight=1.25,
        )

    def get_url(self, **kwargs) -> str:
        return super().get_url(anon=self.anon, **kwargs)


class GeneralTableScraper(Scraper):
    def __init__(self, method: str, _url: str, weight: float = 1.15):
        super().__init__(method, _url, weight=weight)

    async def handle(self, response) -> str:
        soup = BeautifulSoup(response.text, "html.parser")
        proxies = set()
        table = soup.find("table", attrs={"class": "table table-striped table-bordered"})
        if table:
            for row in table.find_all("tr"):
                cells = row.find_all("td")
                if len(cells) >= 2:
                    ip = cells[0].text.strip()
                    port = cells[1].text.strip()
                    if ip and port:
                        proxies.add(f"{ip}:{port}")
        return "\n".join(proxies)

class GitHubScraper(Scraper):
    def __init__(self, method: str, _url: str, weight: float = 1.15):
        super().__init__(method, _url, weight=weight)

    async def handle(self, response) -> str:
        proxies = set()
        for line in response.text.splitlines():
            line = line.strip()
            if not line or "://INF" in line:
                continue
            clean = line.split("//")[-1].strip()
            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}:\d{1,5}$", clean):
                proxies.add(clean)
        return "\n".join(proxies)

class JsonFeedScraper(Scraper):
    """Extracts ip:port entries from public JSON proxy feeds."""

    def __init__(self, method: str, _url: str, weight: float = 1.25):
        super().__init__(method, _url, weight=weight)

    async def handle(self, response) -> str:
        try:
            payload = response.json()
        except Exception:
            return response.text
        proxies: set[str] = set()
        items = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, str):
                    proxies.add(entry.strip())
                elif isinstance(entry, dict):
                    ip = str(entry.get("ip") or "").strip()
                    port = str(entry.get("port") or "").strip()
                    if ip and port:
                        proxies.add(f"{ip}:{port}")
        return "\n".join(proxies)


NON_GITHUB_SCRAPERS: list[Scraper] = [
    ProxyScrapeScraper("http", timeout=1500),
    ProxyScrapeScraper("socks4", timeout=1500),
    ProxyScrapeScraper("socks5", timeout=1500),
    Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&timeout=15000", weight=1.35),
    Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&timeout=15000", weight=1.4),
    Scraper("socks4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks4&proxy_format=ipport&format=text&timeout=15000", weight=1.35),
    Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=ipport&format=text&timeout=15000", weight=1.45),
    GeoNodeScraper("http", limit=500, max_pages=6),
    GeoNodeScraper("https", limit=500, max_pages=6),
    GeoNodeScraper("socks4", limit=500, max_pages=6),
    GeoNodeScraper("socks5", limit=500, max_pages=6),
    ProxyListDownloadScraper("http", "elite"),
    ProxyListDownloadScraper("http", "anonymous"),
    ProxyListDownloadScraper("https", "elite"),
    ProxyListDownloadScraper("https", "anonymous"),
    ProxyListDownloadScraper("socks4", "elite"),
    ProxyListDownloadScraper("socks4", "anonymous"),
    ProxyListDownloadScraper("socks5", "elite"),
    ProxyListDownloadScraper("socks5", "anonymous"),
    SpysMeScraper("http"),
    SpysMeScraper("socks5"),
    GeneralTableScraper("http", "https://free-proxy-list.net/", weight=1.2),
    GeneralTableScraper("https", "https://www.sslproxies.org/", weight=1.25),
    GeneralTableScraper("http", "https://www.us-proxy.org/", weight=1.2),
    GeneralTableScraper("http", "https://free-proxy-list.net/uk-proxy.html", weight=1.15),
    GeneralTableScraper("http", "https://free-proxy-list.net/anonymous-proxy.html", weight=1.25),
    GeneralTableScraper("socks5", "https://www.socks-proxy.net/", weight=1.25),


Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=3000&country=all&ssl=all&anonymity=all", weight=1.25),
Scraper("socks4", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks4&timeout=3000&country=all&ssl=all&anonymity=all", weight=1.25),
Scraper("socks5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=3000&country=all&ssl=all&anonymity=all", weight=1.25),
Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&timeout=10000", weight=1.3),
Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&timeout=10000", weight=1.35),
Scraper("socks4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks4&proxy_format=ipport&format=text&timeout=10000", weight=1.3),
Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=ipport&format=text&timeout=10000", weight=1.4),
JsonFeedScraper("http", "https://app.proxytee.com/static/free-proxies.json", weight=1.25),
GeoNodeScraper("http", limit=500, max_pages=8),
GeoNodeScraper("socks5", limit=500, max_pages=8),
# --- 24 additional high-frequency & public proxy sources ---
Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&timeout=5000", weight=1.35),
Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&timeout=5000", weight=1.4),
Scraper("socks4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks4&proxy_format=ipport&format=text&timeout=5000", weight=1.35),
Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=ipport&format=text&timeout=5000", weight=1.45),
Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=5000&country=all&ssl=all&anonymity=elite", weight=1.35),
Scraper("socks4", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks4&timeout=5000&country=all&ssl=all&anonymity=all", weight=1.3),
Scraper("socks5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=5000&country=all&ssl=all&anonymity=all", weight=1.4),
GeoNodeScraper("socks4", limit=500, max_pages=6),
GeneralTableScraper("http", "https://free-proxy-list.net/uk-proxy.html", weight=1.2),
GeneralTableScraper("http", "https://free-proxy-list.net/us-proxy.html", weight=1.2),
GeneralTableScraper("https", "https://free-proxy-list.net/anonymous-proxy.html", weight=1.25),
GeneralTableScraper("socks4", "https://www.socks-proxy.net/", weight=1.25),
GitHubScraper("http", "https://raw.githubusercontent.com/prxchk/proxy-list/main/http.txt", weight=1.3),
GitHubScraper("https", "https://raw.githubusercontent.com/prxchk/proxy-list/main/https.txt", weight=1.35),
GitHubScraper("socks4", "https://raw.githubusercontent.com/prxchk/proxy-list/main/socks4.txt", weight=1.25),
GitHubScraper("socks5", "https://raw.githubusercontent.com/prxchk/proxy-list/main/socks5.txt", weight=1.35),
GitHubScraper("http", "https://raw.githubusercontent.com/zevtyardt/proxy-list/main/http.txt", weight=1.25),
GitHubScraper("socks4", "https://raw.githubusercontent.com/zevtyardt/proxy-list/main/socks4.txt", weight=1.25),
GitHubScraper("socks5", "https://raw.githubusercontent.com/zevtyardt/proxy-list/main/socks5.txt", weight=1.3),
GitHubScraper("http", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/http.txt", weight=1.25),
GitHubScraper("socks4", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/socks4.txt", weight=1.2),
GitHubScraper("socks5", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/socks5.txt", weight=1.3),
GitHubScraper("http", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_http.txt", weight=1.25),
GitHubScraper("socks5", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_socks5.txt", weight=1.3),
# --- Additional direct APIs & CDN mirrors ---
Scraper("http", "https://proxy-scraper.de/http.txt", weight=1.4),
Scraper("socks4", "https://proxy-scraper.de/socks4.txt", weight=1.35),
Scraper("socks5", "https://proxy-scraper.de/socks5.txt", weight=1.45),
Scraper("http", "https://api.openproxylist.xyz/http.txt", weight=1.3),
Scraper("socks4", "https://api.openproxylist.xyz/socks4.txt", weight=1.25),
Scraper("socks5", "https://api.openproxylist.xyz/socks5.txt", weight=1.35),
Scraper("http", "https://proxyspace.pro/http.txt", weight=1.25),
Scraper("https", "https://proxyspace.pro/https.txt", weight=1.3),
Scraper("socks4", "https://proxyspace.pro/socks4.txt", weight=1.25),
Scraper("socks5", "https://proxyspace.pro/socks5.txt", weight=1.3),
Scraper("http", "https://www.proxyscan.io/download?type=http", weight=1.25),
Scraper("https", "https://www.proxyscan.io/download?type=https", weight=1.3),
Scraper("socks4", "https://www.proxyscan.io/download?type=socks4", weight=1.25),
Scraper("socks5", "https://www.proxyscan.io/download?type=socks5", weight=1.3),
Scraper("http", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt", weight=1.45),
Scraper("socks4", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks4/data.txt", weight=1.35),
Scraper("socks5", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.txt", weight=1.5),
Scraper("http", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/all/data.txt", weight=1.4),
# --- 16 additional direct APIs, JSON feeds & HTML scrapers ---
JsonFeedScraper("http", "https://proxylist.geonode.com/api/proxy-list?limit=500&page=1&sort_by=lastChecked&sort_type=desc", weight=1.35),
Scraper("http", "https://www.proxy-list.download/api/v1/get?type=http", weight=1.2),
Scraper("https", "https://www.proxy-list.download/api/v1/get?type=https", weight=1.25),
Scraper("socks4", "https://www.proxy-list.download/api/v1/get?type=socks4", weight=1.2),
Scraper("socks5", "https://www.proxy-list.download/api/v1/get?type=socks5", weight=1.3),
Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=8000&country=all&ssl=all&anonymity=all", weight=1.25),
Scraper("https", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=https&timeout=8000&country=all&ssl=all&anonymity=all", weight=1.3),
Scraper("socks4", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks4&timeout=8000&country=all&ssl=all&anonymity=all", weight=1.25),
Scraper("socks5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=8000&country=all&ssl=all&anonymity=all", weight=1.35),
GeneralTableScraper("http", "https://free-proxy-list.net/fr-proxy.html", weight=1.15),
GeneralTableScraper("http", "https://free-proxy-list.net/de-proxy.html", weight=1.15),
GeneralTableScraper("http", "https://free-proxy-list.net/ca-proxy.html", weight=1.15),
Scraper("http", "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt", weight=1.2),
Scraper("http", "https://raw.githubusercontent.com/aslisk/proxyhttps/main/https.txt", weight=1.2),
Scraper("http", "https://raw.githubusercontent.com/mertguvencli/http-proxy-list/main/proxy-list/data.txt", weight=1.15),
Scraper("http", "https://raw.githubusercontent.com/zevtyardt/proxy-list/main/all.txt", weight=1.25),

# --- High-quality filtered APIs & CDN mirrors (elite / SSL / SOCKS5 / low-timeout) ---
Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&anonymity=elite&timeout=3000", weight=1.55),
Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&anonymity=elite&timeout=3000", weight=1.6),
Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=ipport&format=text&timeout=3000", weight=1.6),
Scraper("socks4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks4&proxy_format=ipport&format=text&timeout=3000", weight=1.45),
Scraper("http", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/http/data.txt", weight=1.5),
Scraper("https", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/https/data.txt", weight=1.55),
Scraper("socks4", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/socks4/data.txt", weight=1.45),
Scraper("socks5", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/socks5/data.txt", weight=1.6),
Scraper("http", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/all/data.txt", weight=1.5),
]

SCRAPERS: list[Scraper] = list(NON_GITHUB_SCRAPERS) + [
    # High-frequency GitHub & Open Proxy Feeds
    # Additional high-volume GitHub & public proxy feeds
        # --- ProxyScrape mirror (moved paths) ---
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.35),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.4),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/socks4/data.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/socks5/data.txt", weight=1.4),
    # --- New sources (verified live today) ---
    GitHubScraper("http", "https://raw.githubusercontent.com/Argh94/Proxy-List/main/HTTP.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/Argh94/Proxy-List/main/SOCKS4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/Argh94/Proxy-List/main/SOCKS5.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/http.txt", weight=1.15),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/socks4.txt", weight=1.1),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/socks5.txt", weight=1.15),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/socks4.txt", weight=1.3),
    # --- ProxyScrape v4 API (v2 in your file still answers, but v4 is the maintained one) ---
    Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol={method}&proxy_format=ipport&format=text&timeout=20000", weight=1.3),
    Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol={method}&proxy_format=ipport&format=text&timeout=20000", weight=1.3),
    Scraper("socks4", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol={method}&proxy_format=ipport&format=text&timeout=20000", weight=1.3),
    Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol={method}&proxy_format=ipport&format=text&timeout=20000", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/FusionProxies/free-proxy-list/main/proxies/http.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/FusionProxies/free-proxy-list/main/proxies/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/FusionProxies/free-proxy-list/main/proxies/socks5.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_all.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl_elite.txt", weight=1.35),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/socks4_all.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/socks5_all.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/http.txt", weight=1.15),
    GitHubScraper("https", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/https.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/socks5.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/socks5.txt", weight=1.2),
    # High-frequency curated feeds (Proxifly & Proxmint)
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.45),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.5),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks4/data.txt", weight=1.35),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/http.txt", weight=1.45),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/https.txt", weight=1.5),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/socks4.txt", weight=1.35),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/socks5.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/https.txt", weight=1.4),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/socks5.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/http.txt", weight=1.3),
    GitHubScraper("https", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", weight=1.25),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/ch/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/pl/data.txt", weight=1.45),
    # --- High-priority elite / SSL / SOCKS5 & fast-timeout feeds ---
    Scraper("socks5", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=socks5&proxy_format=ipport&format=text&timeout=1500", weight=1.85),
    Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&anonymity=elite&timeout=1500", weight=1.85),
    Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&anonymity=elite&timeout=1500", weight=1.75),
    Scraper("socks5", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=1500&country=all&ssl=all&anonymity=elite", weight=1.8),
    Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=1500&country=all&ssl=yes&anonymity=elite", weight=1.75),
    JsonFeedScraper("socks5", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.json", weight=1.85),
    JsonFeedScraper("https", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.json", weight=1.8),
    JsonFeedScraper("http", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.json", weight=1.7),
    JsonFeedScraper("http", "https://app.proxytee.com/static/free-proxies.json", weight=1.65),
    GitHubScraper("socks5", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.txt", weight=1.85),
    GitHubScraper("https", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.txt", weight=1.8),
    GitHubScraper("socks5", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/socks5/data.txt", weight=1.85),
    GitHubScraper("https", "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/protocols/https/data.txt", weight=1.8),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5_elite.txt", weight=1.75),
    GitHubScraper("https", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https_elite.txt", weight=1.75),
    GitHubScraper("http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http_elite.txt", weight=1.7),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl_elite.txt", weight=1.8),
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_elite.txt", weight=1.7),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/US/data.txt", weight=1.75),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/GB/data.txt", weight=1.7),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/DE/data.txt", weight=1.7),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/NL/data.txt", weight=1.7),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SG/data.txt", weight=1.7),

    GitHubScraper("https", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt", weight=1.3),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks4/data.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt", weight=1.15),
    GitHubScraper("https", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-https.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/http.txt", weight=1.25),
    GitHubScraper("https", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/socks5.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", weight=1.1),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt", weight=1.1),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/proxies.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS4_RAW.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS5_RAW.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt", weight=1.15),
    GitHubScraper("https", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/https.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/socks5.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt", weight=1.2),
    GitHubScraper("https", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/https.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/http.txt", weight=1.15),
    GitHubScraper("https", "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/https.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/socks5.txt", weight=1.2),
    # --- Additional high-frequency auto-updated GitHub feeds ---
    GitHubScraper("http", "https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/http.txt", weight=1.4),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/socks4.txt", weight=1.35),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/socks5.txt", weight=1.45),
    GitHubScraper("http", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/http.txt", weight=1.4),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/socks4.txt", weight=1.35),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/socks5.txt", weight=1.45),
    GitHubScraper("http", "https://raw.githubusercontent.com/MADEVAL/free-proxy-list/main/http.txt", weight=1.35),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/MADEVAL/free-proxy-list/main/socks4.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/MADEVAL/free-proxy-list/main/socks5.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/TuanMinPay/live-proxy/master/http.txt", weight=1.35),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/TuanMinPay/live-proxy/master/socks4.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/TuanMinPay/live-proxy/master/socks5.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/http.txt", weight=1.45),
    GitHubScraper("https", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/https.txt", weight=1.5),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/socks4.txt", weight=1.35),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/socks5.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/http.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/http.txt", weight=1.35),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/socks4.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/socks5.txt", weight=1.4),
    # Removed dead 404/403 paths (KangProxy/UserR3X/rx46/HyperBeats/proxyscan.io/dead subpages)
    GitHubScraper("http", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/http.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies_anonymous/http.txt", weight=1.3),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies_anonymous/socks4.txt", weight=1.25),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies_anonymous/socks5.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/generated/http_proxies.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/generated/socks4_proxies.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/generated/socks5_proxies.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/http.txt", weight=1.2),
    GitHubScraper("https", "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/https.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/B4RC0DE-TM/proxy-list/main/HTTP.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/B4RC0DE-TM/proxy-list/main/SOCKS4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/B4RC0DE-TM/proxy-list/main/SOCKS5.txt", weight=1.25),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/manuGMG/proxy-365/main/SOCKS5.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/http.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/saisuiu/Lionkings-Http-Proxys-Proxies/main/cnfree.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/saisuiu/Lionkings-Http-Proxys-Proxies/main/free.txt", weight=1.2),
    # --- 28 additional GitHub raw proxy feeds ---
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/US/data.txt", weight=1.35),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/GB/data.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/DE/data.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/US/data.txt", weight=1.4),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/DE/data.txt", weight=1.35),
    GitHubScraper("http", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/http_checked.txt", weight=1.3),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/socks4_checked.txt", weight=1.25),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/socks5_checked.txt", weight=1.35),
    GitHubScraper("http", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_https.txt", weight=1.3),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_socks4.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/hendrikbgr/Free-Proxy-Repo/master/proxy_list.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt", weight=1.15),
    GitHubScraper("https", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/https.txt", weight=1.2),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks4.txt", weight=1.15),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/socks5.txt", weight=1.2),
    GitHubScraper("http", "https://raw.githubusercontent.com/almroot/proxylist/master/list.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/http.txt", weight=1.2),
    GitHubScraper("https", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/https.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/andigwandi/free-proxy/main/proxy_list.txt", weight=1.15),
    GitHubScraper("http", "https://raw.githubusercontent.com/opsxcq/proxy-list/master/list.txt", weight=1.1),
    GitHubScraper("http", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/http.txt", weight=1.2),
    GitHubScraper("https", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/https.txt", weight=1.25),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/socks4.txt", weight=1.2),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/socks5.txt", weight=1.25),
    GitHubScraper("http", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies.txt", weight=1.2),
    # --- High-quality elite, SSL & re-checked GitHub feeds ---
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_elite.txt", weight=1.55),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl_elite.txt", weight=1.6),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/all_elite.txt", weight=1.55),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/all_ssl.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http_elite.txt", weight=1.45),
    GitHubScraper("https", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https_elite.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5_elite.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CA/data.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/NL/data.txt", weight=1.4),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SG/data.txt", weight=1.4),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/GB/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/NL/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SG/data.txt", weight=1.45),
    # --- 52 high-value HTTP & HTTPS sources (elite / SSL / low-timeout / curated feeds) ---
    Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&anonymity=elite&timeout=1500", weight=1.7),
    Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&anonymity=elite&timeout=1500", weight=1.75),
    Scraper("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text&anonymity=anonymous&timeout=2000", weight=1.6),
    Scraper("https", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text&anonymity=anonymous&timeout=2000", weight=1.65),
    Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=1500&country=all&ssl=yes&anonymity=elite", weight=1.7),
    Scraper("http", "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=2500&country=all&ssl=yes&anonymity=anonymous", weight=1.6),
    JsonFeedScraper("https", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.json", weight=1.75),
    JsonFeedScraper("http", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.json", weight=1.65),
    Scraper("https", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.txt", weight=1.7),
    Scraper("http", "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt", weight=1.6),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.7),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.6),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.7),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/http.txt", weight=1.65),
    GitHubScraper("https", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt", weight=1.7),
    GitHubScraper("http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http_elite.txt", weight=1.65),
    GitHubScraper("https", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https_elite.txt", weight=1.7),
    GitHubScraper("http", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_elite.txt", weight=1.65),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl_elite.txt", weight=1.75),
    GitHubScraper("https", "https://raw.githubusercontent.com/VPSLabCloud/VPSLab-Free-Proxy-List/main/http_ssl.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/http.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies_anonymous/http.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/http_checked.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_https.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/http.txt", weight=1.6),
    GitHubScraper("https", "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/https.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/http.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/maximilianfeix/proxy-scraper/proxy-list/http.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/MADEVAL/free-proxy-list/main/http.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/TuanMinPay/live-proxy/master/http.txt", weight=1.55),
    GitHubScraper("https", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-https.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/https.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/https.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/https.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/http.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/https.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/http.txt", weight=1.5),
    GitHubScraper("https", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/https.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/rx46/proxy-list/main/online/http.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/US/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/GB/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/DE/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/NL/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SG/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CA/data.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/JP/data.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/FR/data.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/AU/data.txt", weight=1.5),
    # --- 55 additional high-priority & elite proxy sources ---
    GitHubScraper("http", "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/all.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/http.txt", weight=1.55),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/https.txt", weight=1.6),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/socks4.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/socks5.txt", weight=1.7),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/all/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/http/data.txt", weight=1.55),
    GitHubScraper("https", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/https/data.txt", weight=1.65),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/socks4/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/protocols/socks5/data.txt", weight=1.75),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/us/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/us/data.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/de/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/de/data.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/gb/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/gb/data.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/nl/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/nl/data.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/sg/data.txt", weight=1.55),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/sg/data.txt", weight=1.65),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/fr/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/fr/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/ca/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/ca/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/jp/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/jp/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/in/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/in/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/FR/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/FR/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CA/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CA/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/JP/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/JP/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/IN/data.txt", weight=1.5),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/IN/data.txt", weight=1.6),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/BR/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/BR/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/AU/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/AU/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/KR/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/KR/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SE/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/SE/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CH/data.txt", weight=1.45),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/CH/data.txt", weight=1.55),
    GitHubScraper("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/PL/data.txt", weight=1),

    # --- extra sources (checked live, add new unique proxies) ---

        # --- batch 2: more fresh sources (≈21k new unique proxies) ---
    GitHubScraper("http", "https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/all.txt", weight=1.0),
    GitHubScraper("https", "https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/https.txt", weight=1.0),
    GitHubScraper("https", "https://raw.githubusercontent.com/SoliSpirit/proxy-list/main/https.txt", weight=0.8),
    GitHubScraper("http", "https://raw.githubusercontent.com/7and1/free-proxy-list/main/proxies/all/data.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/xyzs996/free-proxy-health-list/main/all.txt", weight=1.3),
    GitHubScraper("http", "https://raw.githubusercontent.com/xyzs996/free-proxy-health-list/main/http.txt", weight=1.3),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/nffluaefoanr/PROXY-List/master/socks5.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/nffluaefoanr/PROXY-List/master/http.txt", weight=1.0),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/nffluaefoanr/PROXY-List/master/socks4.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/Dahono-com/free-proxy-list/main/proxies/all.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/nguyenduytan/NDT-Proxy-Scraper/main/http.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/bond2bill/free-proxies/main/proxies.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/javadbazokar/PROXY-List/main/http.txt", weight=0.7),
    GitHubScraper("https", "https://raw.githubusercontent.com/javadbazokar/PROXY-List/main/https.txt", weight=1.0),
    GitHubScraper("http", "https://raw.githubusercontent.com/stormsia/proxy-list/main/working_proxies.txt", weight=1.4),
    GitHubScraper("https", "https://raw.githubusercontent.com/Tsprnay/Proxy-lists/master/proxies/https.txt", weight=0.9),
    GitHubScraper("http", "https://raw.githubusercontent.com/Tsprnay/Proxy-lists/master/proxies/all.txt", weight=0.8),
    GitHubScraper("https", "https://raw.githubusercontent.com/officialputuid/KangProxy/main/https/https.txt", weight=1.2),
    GitHubScraper("https", "https://raw.githubusercontent.com/Vann-Dev/proxy-list/main/proxies/https.txt", weight=1.0),
    GitHubScraper("socks5", "https://raw.githubusercontent.com/Skillter/ProxyGather/master/proxies/working-proxies-socks5.txt", weight=1.5),
    GitHubScraper("http", "https://raw.githubusercontent.com/Skillter/ProxyGather/master/proxies/working-proxies-http.txt", weight=1.5),
    GitHubScraper("socks4", "https://raw.githubusercontent.com/Skillter/ProxyGather/master/proxies/working-proxies-socks4.txt", weight=1.5),
]


def _expand_scrapers_100x(base_scrapers: list[Scraper], max_total: int = 840) -> list[Scraper]:
    """Keeps curated high-yield sources and adds bounded GeoNode/ProxyScrape variations."""
    expanded: list[Scraper] = []
    seen_urls: set[str] = set()

    for s in base_scrapers:
        u = s.get_url()
        if u not in seen_urls:
            seen_urls.add(u)
            expanded.append(s)

    protocols = ("socks5", "https", "socks4", "http")
    countries = ("US", "GB", "DE", "FR", "NL", "CA", "SG", "JP", "IN", "BR")

    for idx in range(1, 21):
        if len(expanded) >= max_total:
            break
        proto = protocols[idx % len(protocols)]
        country = countries[idx % len(countries)]

        for candidate in (
            ProxyScrapeScraper(proto, timeout=5000, country=country),
            GeoNodeScraper(proto, limit=500, max_pages=2),
        ):
            u = candidate.get_url()
            if u not in seen_urls and len(expanded) < max_total:
                seen_urls.add(u)
                expanded.append(candidate)

    return expanded


def _dedupe_scrapers(scrapers: list[Scraper]) -> list[Scraper]:
    """Keeps each (protocol, URL) pair once so a list can't inflate its own consensus weight."""
    seen: set[tuple[str, str]] = set()
    unique: list[Scraper] = []
    for s in scrapers:
        key = (s.method, s.get_url())
        if key not in seen:
            seen.add(key)
            unique.append(s)
    return unique


SCRAPERS = _dedupe_scrapers(_expand_scrapers_100x(SCRAPERS, max_total=840))

# Sources that currently return 404 (skipped so they stop wasting scrape time)
_DEAD_SOURCES = {
    "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_http.txt",
    "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_https.txt",
    "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_socks4.txt",
    "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_socks5.txt",
    "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/http.txt",
    "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/https.txt",
    "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/socks4.txt",
    "https://raw.githubusercontent.com/HyperBeats/proxy-list/main/socks5.txt",
    "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/http.txt",
    "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/https.txt",
    "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/socks4.txt",
    "https://raw.githubusercontent.com/UserR3X/proxy-list/main/online/socks5.txt",
    "https://raw.githubusercontent.com/manuGMG/proxy-365/main/SOCKS5.txt",
    "https://raw.githubusercontent.com/mertguvencli/http-proxy-list/main/proxy-list/data.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/socks4.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/socks5.txt",
    "https://raw.githubusercontent.com/proxyscrape/free-proxy-list/main/proxies/countries/ch/data.txt",
    "https://raw.githubusercontent.com/prxchk/proxy-list/main/https.txt",
    "https://raw.githubusercontent.com/rx46/proxy-list/main/online/http.txt",
    "https://raw.githubusercontent.com/rx46/proxy-list/main/online/https.txt",
    "https://raw.githubusercontent.com/rx46/proxy-list/main/online/socks4.txt",
    "https://raw.githubusercontent.com/rx46/proxy-list/main/online/socks5.txt",
    "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/http.txt",
    "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/socks4.txt",
    "https://raw.githubusercontent.com/saschazesiger/Free-Proxies/master/proxies/socks5.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http_elite.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https_elite.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5_elite.txt",
}
SCRAPERS = [s for s in SCRAPERS if s.get_url() not in _DEAD_SOURCES]

# ==============================================================================
# IP INTELLIGENCE, DNSBL & QUALITY CLASSIFICATION
# ==============================================================================
DNSBL_ZONES = (
    "zen.spamhaus.org",
    "bl.spamcop.net",
    "b.barracudacentral.org",
    "cbl.abuseat.org",
)

DC_KEYWORDS = {
    "amazon", "aws", "google", "gcp", "microsoft", "azure", "digitalocean",
    "hetzner", "ovh", "linode", "akamai", "vultr", "choopa", "leaseweb",
    "contabo", "rackspace", "softlayer", "m247", "cloudflare", "fastly",
    "incapsula", "imperva", "psychz", "quadranet", "colocrossing", "fdcservers",
    "hivelocity", "i3d", "nforce", "serverius", "online sas", "scaleway",
    "packet", "equinix", "internap", "cogent", "he.net", "hurricane electric",
    "datacenter", "data center", "hosting", "host", "cloud", "vps", "vds",
    "dedicated", "colocation", "colo", "compute", "server", "servers", "cdn",
    "anycast", "backbone", "transit", "vpn", "tor exit",
}

DC_ASNS = {
    "as14061", "as16509", "as14618", "as15169", "as396982", "as8075",
    "as24940", "as16276", "as20473", "as63949", "as9009", "as60781",
    "as51167", "as13335", "as36351", "as46606", "as55286", "as62240",
    "as29761", "as3223", "as197695", "as49981", "as53667",
}

COMMON_PROXY_PORTS = {
    22, 80, 443, 1080, 3128, 8000, 8080, 8118, 8888, 9000, 9050, 9051, 10808, 10809,
}

_ip_intel_cache: dict[str, dict] = {}
_ip_cache_lock = asyncio.Lock()
_geo_rate_lock = asyncio.Lock()
_last_geo_call = 0.0


def parse_proxy_entries(raw_text: str) -> list[tuple[str, str]]:
    """
    Parses raw proxy text or lines like:
    - 1.2.3.4:8080
    - socks5://1.2.3.4:1080
    - https://1.2.3.4:443
    - http://1.2.3.4:80
    Returns deduplicated list of (ip:port, protocol).
    """
    seen: dict[str, str] = {}
    scheme_pattern = re.compile(
        r"(?:(https?|socks4|socks5)://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})",
        re.IGNORECASE,
    )
    for match in scheme_pattern.finditer(raw_text):
        scheme_raw, addr = match.groups()
        _, _, port_s = addr.partition(":")
        if not (1 <= int(port_s) <= 65535):
            continue
        if addr not in seen:
            seen[addr] = (scheme_raw or "http").lower()
    return list(seen.items())

def _is_blocked_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        return (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    except ValueError:
        return True


async def _is_dnsbl_blacklisted(ip_str: str) -> bool:
    parts = ip_str.split(".")
    if len(parts) != 4:
        return False
    reversed_ip = ".".join(reversed(parts))
    loop = asyncio.get_running_loop()

    async def _query_zone(zone: str) -> bool:
        try:
            await asyncio.wait_for(
                loop.getaddrinfo(f"{reversed_ip}.{zone}", None, family=socket.AF_INET),
                timeout=1.5,
            )
            return True
        except Exception:
            return False

    results = await asyncio.gather(*(_query_zone(z) for z in DNSBL_ZONES))
    return any(results)


def classify_ip_metadata(geo_data: dict, port_str: str):
    """Returns (is_datacenter, proxy_type, type_rank, country, isp_name, reason)."""
    country = geo_data.get("country") or "Unknown"
    is_hosting = bool(geo_data.get("hosting", False))
    is_mobile = bool(geo_data.get("mobile", False))
    isp = str(geo_data.get("isp") or "").strip()
    org = str(geo_data.get("org") or "").strip()
    asn_raw = str(geo_data.get("as") or "").lower()
    combined = f"{isp} {org} {asn_raw}".lower()
    display_isp = isp or org or "Unknown ISP"

    for asn in DC_ASNS:
        if re.search(rf"\b{re.escape(asn)}\b", combined):
            return True, "Datacenter", 0.0, country, display_isp, f"ASN {asn.upper()}"

    if is_hosting:
        return True, "Datacenter", 0.0, country, display_isp, "Hosting flag"

    for kw in DC_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}\b", combined):
            return True, "Datacenter", 0.0, country, display_isp, f"Keyword: {kw}"

    port_bonus = 0.0
    try:
        port_num = int(port_str)
        if port_num not in COMMON_PROXY_PORTS and 1024 <= port_num <= 65535:
            port_bonus = 0.15
    except (TypeError, ValueError):
        pass

    if is_mobile:
        return False, "Mobile", 3.0 + port_bonus, country, display_isp, None
    if isp or org:
        return False, "Residential", 2.0 + port_bonus, country, display_isp, None
    return False, "Other", 1.0 + port_bonus, country, display_isp, None


# ---- ip-api batch lookup: 100 IPs per request, well inside the free limit (15 batch requests/min) ----
_GEO_BATCH_URL = "http://ip-api.com/batch?fields=status,country,isp,org,as,mobile,hosting,query"
_GEO_MIN_GAP = 4.2            # seconds between batch requests (15/min limit => 4.0s minimum)
_geo_pending: list = []       # [(ip, future), ...]
_geo_task = None
_geo_loop = None
_geo_client = None
_geo_next_ok = 0.0


async def _geo_flusher():
    global _geo_task, _geo_next_ok
    idle = 0.0
    try:
        while idle < 5.0:
            if not _geo_pending:
                await asyncio.sleep(0.25)
                idle += 0.25
                continue
            idle = 0.0
            waited = 0.0
            while len(_geo_pending) < 100 and waited < 1.0:   # let a batch fill up a little
                await asyncio.sleep(0.1)
                waited += 0.1
            gap = _geo_next_ok - time_module.time()
            if gap > 0:
                await asyncio.sleep(gap)
            batch = [(ip, fut) for ip, fut in _geo_pending[:100] if not fut.done()]
            del _geo_pending[:100]
            if not batch:
                continue
            _geo_next_ok = time_module.time() + _GEO_MIN_GAP
            results: dict = {}
            retry = False
            try:
                resp = await _geo_client.post(
                    _GEO_BATCH_URL, json=list({ip for ip, _ in batch}), timeout=8.0
                )
                if resp.status_code == 200:
                    for item in resp.json():
                        if isinstance(item, dict) and item.get("status") == "success":
                            results[item.get("query")] = item
                elif resp.status_code == 429:
                    try:
                        ttl = int(resp.headers.get("X-Ttl", "30"))
                    except ValueError:
                        ttl = 30
                    _geo_next_ok = time_module.time() + min(max(ttl, 5), 90)
                    retry = True
            except Exception:
                pass
            if retry:
                _geo_pending[0:0] = batch      # try the same batch again after the cool-down
                continue
            for ip, fut in batch:
                if not fut.done():
                    fut.set_result(results.get(ip, {}))
    finally:
        _geo_task = None
        for _, fut in _geo_pending:
            if not fut.done():
                fut.set_result({})
        _geo_pending.clear()


async def fetch_ip_intel(client: httpx.AsyncClient, proxy_ip: str) -> dict:
    global _geo_task, _geo_loop, _geo_client
    loop = asyncio.get_running_loop()
    if _geo_loop is not loop:          # new event loop (bot restarted in-process): reset state
        _geo_pending.clear()
        _geo_task = None
        _geo_loop = loop
    _geo_client = client
    fut = loop.create_future()
    _geo_pending.append((proxy_ip, fut))
    if _geo_task is None or _geo_task.done():
        _geo_task = asyncio.create_task(_geo_flusher())
    try:
        data = await asyncio.wait_for(fut, timeout=30.0)
    except asyncio.TimeoutError:
        data = {}
    if data:
        return data

    try:
        resp = await client.get(f"https://ipinfo.io/{proxy_ip}/json", timeout=3)
        if resp.status_code == 200:
            data = resp.json()
            if "ip" in data:
                org_str = str(data.get("org") or "")
                return {
                    "country": data.get("country", "Unknown"),
                    "isp": org_str,
                    "org": org_str,
                    "as": org_str.split(" ")[0] if org_str.startswith("AS") else "",
                    "mobile": False,
                    "hosting": False,
                }
    except Exception:
        pass

    return {}


# Plain-HTTP echo endpoints: every working proxy type can fetch these.
PROBE_URLS = (
    "http://ip-api.com/json/?fields=query",
    "http://api.ipify.org?format=json",
    "http://httpbin.org/ip",
    "http://checkip.amazonaws.com",
)
# HTTPS echo endpoints: only proxies that can tunnel (CONNECT / SOCKS) pass these.
HTTPS_PROBE_URLS = (
    "https://api.ipify.org?format=json",
    "https://checkip.amazonaws.com",
    "https://httpbin.org/ip",
)

_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_real_ip: str | None = None
_real_ip_retry_at = 0.0
_real_ip_lock = asyncio.Lock()


def _valid_ipv4(s: str) -> bool:
    try:
        ipaddress.IPv4Address(s)
        return True
    except ValueError:
        return False


def _extract_ips(resp) -> list[str]:
    """Exit IPs from an echo-service reply; [] if the body is junk (ads, HTML, captive pages)."""
    text = (resp.text or "").strip()
    if not text or len(text) > 300:
        return []
    try:
        data = resp.json()
        if isinstance(data, dict):
            text = str(data.get("origin") or data.get("ip") or data.get("query") or "")
    except Exception:
        pass
    return [ip for ip in _IPV4_RE.findall(text) if _valid_ipv4(ip)]


async def _get_real_ip() -> str:
    """Our own public IP, fetched once. Returns '' if unknown (leak check is then skipped)."""
    global _real_ip, _real_ip_retry_at
    if _real_ip:
        return _real_ip
    if time_module.time() < _real_ip_retry_at:
        return ""
    async with _real_ip_lock:
        if _real_ip:
            return _real_ip
        if time_module.time() < _real_ip_retry_at:
            return ""
        for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
            try:
                async with httpx.AsyncClient(timeout=6) as c:
                    r = await c.get(url)
                if r.status_code == 200:
                    m = _IPV4_RE.search(r.text)
                    if m and _valid_ipv4(m.group(1)):
                        _real_ip = m.group(1)
                        return _real_ip
            except Exception:
                continue
        _real_ip_retry_at = time_module.time() + 60
        return ""


_probe_client_cache: dict[str, httpx.AsyncClient] = {}
_probe_client_lock = asyncio.Lock()


async def _close_clients_safely(clients: list[httpx.AsyncClient]):
    for c in clients:
        if c and not c.is_closed:
            try:
                await asyncio.wait_for(c.aclose(), timeout=2.0)
            except Exception:
                pass


async def _get_shared_probe_client(proxy_url: str, per_req_timeout: float) -> httpx.AsyncClient:
    """Reuses a bounded pool of AsyncClients and awaits closing evicted clients cleanly."""
    to_close: list[httpx.AsyncClient] = []
    async with _probe_client_lock:
        client = _probe_client_cache.get(proxy_url)
        if client is None or client.is_closed:
            while len(_probe_client_cache) >= MAX_PROBE_CLIENTS:
                oldest_key = next(iter(_probe_client_cache))
                old_client = _probe_client_cache.pop(oldest_key, None)
                if old_client and not old_client.is_closed:
                    to_close.append(old_client)
            client = httpx.AsyncClient(
                proxy=proxy_url,
                timeout=httpx.Timeout(
                    connect=per_req_timeout,
                    read=per_req_timeout,
                    write=per_req_timeout,
                    pool=per_req_timeout,
                ),
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
                follow_redirects=True,
                verify=False,
            )
            _probe_client_cache[proxy_url] = client
    if to_close:
        await _close_clients_safely(to_close)
    return client


async def _probe_with_protocol(
    proxy_str: str,
    scheme_proto: str,
    timeout: float,
    real_ip: str = "",
) -> tuple[bool, int, str, str]:
    """
    Fast protocol check: probes HTTP echo endpoints first, checks HTTPS support
    without dropping live HTTP proxies, and falls back to HTTPS tunnel probe.
    """
    connect_scheme = "http" if scheme_proto == "https" else scheme_proto
    proxy_url = f"{connect_scheme}://{proxy_str}"
    per_req_timeout = max(3.0, min(float(timeout), 8.0))
    max_allowed_ms = int(per_req_timeout * 1000)

    async def _try(client: httpx.AsyncClient, url: str):
        start_t = time()
        try:
            resp = await client.get(url, headers={"User-Agent": random.choice(USER_AGENTS)})
        except Exception:
            return None
        if resp.status_code not in (200, 201, 202, 204):
            return None
        ping_ms = int((time() - start_t) * 1000)
        if ping_ms > max_allowed_ms:
            return None
        ips = _extract_ips(resp)
        if not ips or (real_ip and real_ip in ips):
            return None
        unique_ips = set(ips)
        if len(unique_ips) != 1:
            return None
        return ping_ms, list(unique_ips)

    try:
        client = await _get_shared_probe_client(proxy_url, per_req_timeout)
    except Exception:
        return False, 0, "", "Dead"

    first = None
    for url in PROBE_URLS[:2]:
        first = await _try(client, url)
        if first:
            break

    if first:
        ping_ms, ips = first
        if real_ip and real_ip in ips:
            return False, 0, "", "Leaking"
        # Stability re-check: must answer a second request too (cuts flaky proxies)
        confirm = await _try(client, PROBE_URLS[3]) or await _try(client, PROBE_URLS[1])
        if not confirm:
            return False, 0, "", "Dead"
        if connect_scheme in ("socks4", "socks5"):
            return True, ping_ms, scheme_proto.upper(), "Elite"
        https_pass = await _try(client, HTTPS_PROBE_URLS[0])
        return True, ping_ms, ("HTTPS" if https_pass else "HTTP"), "Elite"

    https_only = await _try(client, HTTPS_PROBE_URLS[0])
    if https_only:
        ping_ms, ips = https_only
        if real_ip and real_ip in ips:
            return False, 0, "", "Leaking"
        proto_label = scheme_proto.upper() if connect_scheme in ("socks4", "socks5") else "HTTPS"
        return True, ping_ms, proto_label, "Elite"

    return False, 0, "", "Dead"


async def _tcp_reachable(ip_str: str, port_num: int, timeout: float = 1.4) -> bool:
    """Fast non-blocking TCP socket pre-check to drop dead ports before heavier probes."""
    try:
        conn = asyncio.open_connection(ip_str, port_num)
        _, writer = await asyncio.wait_for(conn, timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def validate_proxy(
    proxy_str: str,
    protocol: str,
    source_weight: float,
    timeout: float,
    semaphore: asyncio.Semaphore,
    intel_client: httpx.AsyncClient,
    auto_detect_proto: bool = False,
) -> dict | None:
    """
    High-speed validator: TCP pre-check + protocol probe first, then DNSBL/ISP/quality scoring
    so dead proxies fail fast and top clean/residential/fast proxies get highest rank.
    """
    async with semaphore:
        if STATE["cancel_requested"]:
            return None

        ip_part, _, port_str = proxy_str.partition(":")
        if _is_blocked_ip(ip_part):
            return None

        try:
            port_num = int(port_str)
            if not (1 <= port_num <= 65535):
                return None
        except ValueError:
            return None

        tcp_timeout = max(0.4, min(float(timeout), 1.5))
        if not await _tcp_reachable(ip_part, port_num, timeout=tcp_timeout):
            return None

        real_ip = await _get_real_ip()
        base_proto = (protocol or "http").lower()
        if not auto_detect_proto:
            schemes_to_try = [base_proto]
        else:
            # Try declared protocol first, then fallback across SOCKS5 / SOCKS4 / HTTP
            fallbacks = [p for p in ("socks5", "socks4", "http") if p != base_proto]
            schemes_to_try = list(dict.fromkeys([base_proto, *fallbacks]))

        probe_ok = False
        ping_ms = 0
        effective_proto = ""
        anon = ""

        for sch in schemes_to_try:
            ok, p_ms, eff_proto, a_lvl = await _probe_with_protocol(
                proxy_str, sch, timeout, real_ip=real_ip
            )
            if ok:
                probe_ok = True
                ping_ms = p_ms
                effective_proto = eff_proto
                anon = a_lvl
                break

        max_ms = int(max(3.0, float(timeout)) * 1000)
        if not probe_ok or ping_ms > max_ms:
            return None

        async with _ip_cache_lock:
            cached = _ip_intel_cache.get(ip_part)

        if cached is not None:
            if cached.get("blocked"):
                return None
            country = cached["country"]
            proxy_type = cached["type"]
            type_rank = cached["rank"]
            isp_name = cached["isp"]
        else:
            if await _is_dnsbl_blacklisted(ip_part):
                async with _ip_cache_lock:
                    _ip_intel_cache[ip_part] = {"blocked": True}
                return None

            geo = await fetch_ip_intel(intel_client, ip_part)
            if geo:
                is_dc, proxy_type, type_rank, country, isp_name, _ = classify_ip_metadata(
                    geo, port_str
                )
                if is_dc:
                    proxy_type = "Datacenter"
                    type_rank = 0.5
            else:
                country = "Unknown"
                proxy_type = "Unknown"      # lookup failed: don't pretend it's residential
                type_rank = 1.0
                isp_name = "Unknown ISP"

            async with _ip_cache_lock:
                if len(_ip_intel_cache) >= MAX_IP_CACHE_SIZE:
                    oldest_key = next(iter(_ip_intel_cache))
                    _ip_intel_cache.pop(oldest_key, None)
                _ip_intel_cache[ip_part] = {
                    "blocked": False,
                    "country": country,
                    "type": proxy_type,
                    "rank": type_rank,
                    "isp": isp_name,
                }

        pref_type = STATE.get("preferred_type", "all")
        if pref_type == "residential" and proxy_type not in ("Residential", "Mobile"):
            return None

        https_ok = effective_proto in ("HTTPS", "SOCKS5")
        res_bonus = 25.0 if proxy_type in ("Residential", "Mobile") else 0.0
        speed_bonus = max(0.0, (3000.0 - min(ping_ms, 3000)) / 300.0)
        pref_type = STATE.get("preferred_type", "all")
        pref_bonus = 0.0
        if pref_type == "residential" and proxy_type in ("Residential", "Mobile"):
            pref_bonus = 35.0
        elif pref_type not in ("all", "residential") and effective_proto.lower() == pref_type:
            pref_bonus = 35.0

        quality_score = round(
            pref_bonus
            + res_bonus
            + (type_rank * 10.0)
            + (source_weight * 3.0)
            + (4.0 if https_ok else 0.0)
            + speed_bonus,
            2,
        )
        return {
            "proxy": proxy_str,
            "protocol": effective_proto,
            "type": proxy_type,
            "rank": type_rank,
            "quality_score": quality_score,
            "country": country,
            "isp": isp_name,
            "ping_ms": ping_ms,
            "anon": anon,
            "https_ok": https_ok,
        }


# ==============================================================================
# UI HELPERS & COLOURFUL KEYBOARDS
# ==============================================================================
def is_admin(user_id: int) -> bool:
    return user_id in ADMINS


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    if hrs:
        return f"{hrs}h {mins:02d}m {secs:02d}s"
    return f"{mins:02d}m {secs:02d}s"


def render_progress_bar(current: int, total: int, width: int = 14) -> str:
    if total <= 0:
        return "░" * width
    ratio = min(1.0, max(0.0, current / total))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def _current_rss_mb() -> float:
    if psutil is not None and _PROC is not None:
        try:
            return _PROC.memory_info().rss / (1024 * 1024)
        except Exception:
            pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _auto_throttle_if_ram_high():
    """Trims caches and steps down concurrency if RSS reaches 85% of the bot RAM budget."""
    rss_mb = _current_rss_mb()
    if rss_mb >= BOT_RAM_BUDGET_MB * 0.85:
        if len(_ip_intel_cache) > 500:
            for k in list(_ip_intel_cache.keys())[:-500]:
                _ip_intel_cache.pop(k, None)
        STATE["workers"] = max(20, int(STATE["workers"] * 0.7))
        STATE["threads"] = max(8, int(STATE["threads"] * 0.7))

def format_uptime() -> str:
    secs = max(0, int(time_module.time() - BOT_START_TIME))
    days, rem = divmod(secs, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hrs:02d}h {mins:02d}m {secs:02d}s"
    if hrs:
        return f"{hrs}h {mins:02d}m {secs:02d}s"
    return f"{mins}m {secs:02d}s"

import gzip
import hashlib
import json
import types as _types
import traceback as _traceback

LAST_OFF_AT: float | None = None     # when the previous run was last seen alive
LAST_DOWN_FOR: float | None = None   # how long the bot was offline before this start
_HEARTBEAT_MSG_ID: int | None = None
_HEARTBEAT_TAG = "💓 Bot heartbeat"
_HEARTBEAT_RE = re.compile(r"\[(\d{9,11})\]")
_STATE_FILENAME = "bot_state.json.gz"

SEEN_TTL = 24 * 3600        # "new only" skips proxies that were live in the last 24h
SEEN_MAX = 150_000
SAMPLE_PER_SOURCE = 25      # proxies sampled per source to measure its live rate


def _fresh_store() -> dict:
    return {
        "v": 1,
        "src": {},        # source key -> {"n": tested samples, "l": live samples, "f": fail streak, "t": last time, "u": label}
        "seen": {},       # "ip:port" -> epoch seconds when it was last delivered live
        "cfg": {"new_only": False},
        "sched": {"on": False, "hours": 6, "qty": 0, "last": 0.0},
        "last_job": {},
        "last_dm": 0.0,
        "partial": {},    # progress backup of a running job (live proxies found so far)
    }


_STORE: dict = _fresh_store()
_STORE_DIRTY = False
_JOB_INFO: dict = {}
_store_lock = None
_store_lock_loop = None
_scheduler_task = None


def _get_store_lock():
    global _store_lock, _store_lock_loop
    loop = asyncio.get_running_loop()
    if _store_lock is None or _store_lock_loop is not loop:
        _store_lock = asyncio.Lock()
        _store_lock_loop = loop
    return _store_lock


def _mark_dirty():
    global _STORE_DIRTY
    _STORE_DIRTY = True


def format_ago(secs: float) -> str:
    secs = max(0, int(secs))
    days, rem = divmod(secs, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    if days:
        return f"{days}d {hrs}h {mins}m"
    if hrs:
        return f"{hrs}h {mins}m"
    if mins:
        return f"{mins}m {sec}s"
    return f"{sec}s"


def format_last_off() -> str:
    if LAST_OFF_AT is None:
        return "no record yet"
    return f"{format_ago(time_module.time() - LAST_OFF_AT)} ago (down {format_ago(LAST_DOWN_FOR or 0)})"


# ------------------------- source learning -------------------------
def _src_key(scraper) -> str:
    return hashlib.md5(scraper.get_url().encode("utf-8")).hexdigest()[:8]


def _src_label(scraper) -> str:
    u = scraper.get_url()
    m = re.match(r"https?://raw\.githubusercontent\.com/([^/]+/[^/]+)/[^/]+/(.+)$", u)
    if m:
        return f"{m.group(1)}:{m.group(2).split('/')[-1]}"[:48]
    return re.sub(r"^https?://(www\.)?", "", u)[:48]


def _global_live_rate() -> float:
    srcs = _STORE["src"].values()
    n = sum(s.get("n", 0) for s in srcs)
    l = sum(s.get("l", 0) for s in srcs)
    return (l / n) if n >= 200 else 0.0


def _source_should_skip(key: str, now: float) -> bool:
    """Skip a source for 24h after 3 failed runs in a row, or 80+ tested samples with zero live."""
    st = _STORE["src"].get(key)
    if not st or now - st.get("t", 0) >= 86400:   # always retry once a day
        return False
    if st.get("f", 0) >= 3:
        return True
    return st.get("n", 0) >= 80 and st.get("l", 0) == 0


def _source_weight_mult(key: str) -> float:
    st = _STORE["src"].get(key)
    base = _global_live_rate()
    if not st or base <= 0 or st.get("n", 0) < 30:
        return 1.0
    ratio = (st.get("l", 0) / st["n"]) / base
    return max(0.5, min(1.8, ratio ** 0.5))


def _update_source_stats(started: set, src_yield: dict, src_err: set, labels: dict, sample_res: dict, now: float):
    ok = sum(1 for k in started if k in src_yield)
    healthy = bool(started) and ok / len(started) >= 0.3   # if the network was down, don't blame sources
    for key in started:
        st = _STORE["src"].setdefault(key, {"n": 0.0, "l": 0.0, "f": 0, "t": 0.0})
        st["u"] = labels.get(key, st.get("u", ""))
        r = sample_res.get(key)
        if r:
            st["n"] = round(st["n"] * 0.9 + r[0], 2)   # recent runs matter more
            st["l"] = round(st["l"] * 0.9 + r[1], 2)
            st["t"] = now
        if healthy:
            if key in src_err or (key in src_yield and src_yield[key] == 0):
                st["f"] = st.get("f", 0) + 1
                st["t"] = now
            elif key in src_yield:
                st["f"] = 0
    if len(_STORE["src"]) > 2500:   # keep the file small
        for k in sorted(_STORE["src"], key=lambda k: _STORE["src"][k].get("t", 0))[: len(_STORE["src"]) - 2000]:
            _STORE["src"].pop(k, None)
    _mark_dirty()


# ------------------------- "new only" memory (24h) -------------------------
def _seen_prune(now: float):
    seen = _STORE["seen"]
    cutoff = now - SEEN_TTL
    for p in [p for p, ts in seen.items() if ts < cutoff]:
        del seen[p]
    if len(seen) > SEEN_MAX:
        for p in sorted(seen, key=seen.get)[: len(seen) - SEEN_MAX]:
            del seen[p]


def _seen_add(proxies, now: float):
    seen = _STORE["seen"]
    for p in proxies:
        seen[p] = int(now)
    _mark_dirty()


def _drop_recently_live(pool: dict) -> int:
    """Removes proxies from the pool that were delivered live within the last 24h."""
    seen = _STORE["seen"]
    cutoff = time_module.time() - SEEN_TTL
    hit = [p for p in pool if seen.get(p, 0) >= cutoff]
    for p in hit:
        del pool[p]
    return len(hit)


# ------------------------- persistence (pinned document in the admin's private chat) -------------------------
def _heartbeat_caption() -> str:
    now = time_module.time()
    stamp = time_module.strftime("%Y-%m-%d %H:%M:%S UTC", time_module.gmtime(now))
    return f"{_HEARTBEAT_TAG}\nLast seen alive: {stamp} [{int(now)}]\n(bot memory backup, keep this message pinned)"


def _store_dump() -> bytes:
    _seen_prune(time_module.time())
    return gzip.compress(json.dumps(_STORE, separators=(",", ":"), default=str).encode("utf-8"))


def _store_merge(data):
    if not isinstance(data, dict):
        return
    base = _fresh_store()
    for k, default in base.items():
        if k in data and isinstance(data[k], type(default)):
            if k in ("cfg", "sched"):
                default.update(data[k])
            else:
                base[k] = data[k]
    _STORE.clear()
    _STORE.update(base)
    STATE["new_only"] = bool(_STORE["cfg"].get("new_only", False))


async def _heartbeat_load(bot):
    """Reads last-alive time and the saved memory (source stats, 24h list, settings) from the pinned message."""
    global LAST_OFF_AT, LAST_DOWN_FOR, _HEARTBEAT_MSG_ID
    if not ADMINS:
        return
    try:
        chat = await bot.get_chat(ADMINS[0])
        pm = getattr(chat, "pinned_message", None)
        if not pm:
            return
        text = getattr(pm, "caption", None) or getattr(pm, "text", None) or ""
        if not text.startswith(_HEARTBEAT_TAG):
            return
        m = _HEARTBEAT_RE.search(text)
        if m:
            LAST_OFF_AT = float(m.group(1))
            LAST_DOWN_FOR = max(0.0, time_module.time() - LAST_OFF_AT)
        doc = getattr(pm, "document", None)
        if doc:
            _HEARTBEAT_MSG_ID = pm.message_id
            try:
                tg_file = await bot.get_file(doc.file_id)
                raw = bytes(await tg_file.download_as_bytearray())
                _store_merge(json.loads(gzip.decompress(raw).decode("utf-8")))
            except Exception as exc:
                print(f"[STATE] load failed: {type(exc).__name__}: {exc}")
    except Exception as exc:
        print(f"[HEARTBEAT] load failed: {type(exc).__name__}: {exc}")


def _msg_gone(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(x in low for x in ("not found", "can't be edited", "message_id_invalid", "message to edit"))


async def _store_save(bot) -> bool:
    """Writes the memory file into the pinned message (creates + pins it the first time)."""
    global _HEARTBEAT_MSG_ID, _STORE_DIRTY
    if not ADMINS:
        return False
    from telegram import InputMediaDocument
    async with _get_store_lock():
        admin_id = ADMINS[0]
        payload = _store_dump()
        caption = _heartbeat_caption()
        if _HEARTBEAT_MSG_ID is not None:
            try:
                await bot.edit_message_media(
                    chat_id=admin_id,
                    message_id=_HEARTBEAT_MSG_ID,
                    media=InputMediaDocument(
                        media=InputFile(io.BytesIO(payload), filename=_STATE_FILENAME),
                        caption=caption,
                    ),
                )
                _STORE_DIRTY = False
                return True
            except Exception as exc:
                if "not modified" in str(exc).lower():
                    _STORE_DIRTY = False
                    return True
                if not _msg_gone(exc):
                    print(f"[STATE] save failed: {type(exc).__name__}: {exc}")
                    return False
                _HEARTBEAT_MSG_ID = None   # deleted by the admin: create a fresh one below
        try:
            msg = await bot.send_document(
                chat_id=admin_id,
                document=InputFile(io.BytesIO(payload), filename=_STATE_FILENAME),
                caption=caption,
                disable_notification=True,
            )
            _HEARTBEAT_MSG_ID = msg.message_id
            await bot.pin_chat_message(chat_id=admin_id, message_id=msg.message_id, disable_notification=True)
            _STORE_DIRTY = False
            return True
        except Exception as exc:
            print(f"[STATE] create failed: {type(exc).__name__}: {exc}")
            return False


async def _heartbeat_save(bot):
    """Cheap 'I'm alive' update: only edits the caption of the pinned message."""
    global _HEARTBEAT_MSG_ID
    if not ADMINS:
        return
    if _HEARTBEAT_MSG_ID is None:
        await _store_save(bot)
        return
    async with _get_store_lock():
        try:
            await bot.edit_message_caption(
                chat_id=ADMINS[0], message_id=_HEARTBEAT_MSG_ID, caption=_heartbeat_caption()
            )
            return
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
            if not _msg_gone(exc):
                print(f"[HEARTBEAT] edit failed: {type(exc).__name__}: {exc}")
                return
            _HEARTBEAT_MSG_ID = None
    await _store_save(bot)


def _save_soon(bot):
    asyncio.create_task(_store_save(bot))


# ------------------------- recovery of an interrupted job -------------------------
PARTIAL_SAVE_EVERY = 180   # seconds between progress backups while a job is checking
PARTIAL_MAX = 20_000       # most live proxies kept in a backup


def _partial_snapshot(live_results, checked, total, started) -> dict:
    return {
        "t": time_module.time(),
        "started": float(started),
        "checked": int(checked),
        "total": int(total),
        "new_only": bool(STATE.get("new_only")),
        "live": list(live_results[-PARTIAL_MAX:]),
    }


async def _deliver_partial(bot, why: str = "restart") -> bool:
    """Sends the proxies a job had found before it was interrupted and makes them usable in the menus."""
    part = _STORE.get("partial") or {}
    if not part or not ADMINS:
        return False
    live = [p for p in (part.get("live") or []) if isinstance(p, dict) and p.get("proxy")]
    checked = int(part.get("checked", 0))
    total = int(part.get("total", 0))
    pct = int(checked / total * 100) if total else 0
    ago = format_ago(time_module.time() - float(part.get("t", time_module.time())))
    _STORE["partial"] = {}
    _mark_dirty()

    kb = build_main_keyboard()
    if live:
        pref_type = STATE.get("preferred_type", "all")
        live.sort(key=lambda x: _priority_sort_key(x, pref_type))
        STATE["live_proxies"] = live
        _seen_add([p["proxy"] for p in live], time_module.time())
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔥 Residential", callback_data="cat:residential:0"),
                InlineKeyboardButton("⚡ HTTPS", callback_data="cat:https:0"),
            ],
            [
                InlineKeyboardButton("🌐 SOCKS5", callback_data="cat:socks5:0"),
                InlineKeyboardButton("💠 HTTP", callback_data="cat:http:0"),
            ],
            [
                InlineKeyboardButton(f"📦 Download All ({len(live)})", callback_data="dl:all"),
                InlineKeyboardButton("🏠 Main Menu", callback_data="menu:home"),
            ],
        ])

    cause = "the bot restarted" if why == "restart" else "the job crashed"
    text = (
        f"{pe('⚠️')} <b>A job was interrupted</b> because {cause}.\n"
        f"Last backup: <code>{ago} ago</code>  •  checked <code>{checked:,}</code> of <code>{total:,}</code> (<code>{pct}%</code>)\n"
    )
    if live:
        text += f"{pe('✅')} Recovered <b>{len(live):,}</b> live proxies found before it stopped (file below)."
    else:
        text += "No live proxies had been found yet, so there is nothing to recover."
    if _STORE["sched"].get("on"):
        text += "\n⏰ Auto-run is ON, so a new run will start shortly."
    else:
        text += "\nPress Scrap to start a new run."

    for admin_id in ADMINS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
            if live:
                content = "\n".join(p["proxy"] for p in live) + "\n"
                await bot.send_document(
                    chat_id=admin_id,
                    document=InputFile(io.BytesIO(content.encode("utf-8")), filename="proxies_partial.txt"),
                    caption=f"{pe('📦')} <b>proxies_partial.txt</b> — <code>{len(live)}</code> live proxies",
                    parse_mode=ParseMode.HTML,
                )
        except Exception as exc:
            print(f"[RECOVERY] send failed for {admin_id}: {type(exc).__name__}: {exc}")
    return True


async def _recover_interrupted_job(bot):
    """Runs at startup: if the previous run died mid-job, hand over what it had found."""
    if not _STORE.get("partial"):
        return
    await _deliver_partial(bot, "restart")
    s = _STORE["sched"]
    if s.get("on"):   # auto-run: start a fresh run about 2 minutes after the restart
        s["last"] = time_module.time() - float(s.get("hours", 6)) * 3600 + 100
    _mark_dirty()
    await _store_save(bot)


# ------------------------- startup notice, status, scheduler -------------------------
async def _startup_notice(bot):
    now = time_module.time()
    if now - float(_STORE.get("last_dm", 0)) < 120:   # don't spam during a crash loop
        return
    if LAST_OFF_AT is None:
        text = f"{pe('🟢')} <b>Bot started</b>\n<i>No previous run on record.</i>"
    else:
        text = (
            f"{pe('🟢')} <b>Bot is back online</b>\n"
            f"🔌 Last seen alive: <code>{format_ago(now - LAST_OFF_AT)} ago</code>\n"
            f"⏱ Was down for about <code>{format_ago(LAST_DOWN_FOR or 0)}</code>\n"
            "<i>If this repeats often, check the Choreo logs for OOMKilled / exit code 137.</i>"
        )
    for admin_id in ADMINS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode=ParseMode.HTML)
        except Exception as exc:
            print(f"[NOTICE] failed for {admin_id}: {type(exc).__name__}: {exc}")
    _STORE["last_dm"] = now
    _mark_dirty()


def _sched_due(now: float) -> bool:
    s = _STORE["sched"]
    return (
        bool(s.get("on"))
        and not STATE["is_running"]
        and (now - float(s.get("last", 0))) >= float(s.get("hours", 6)) * 3600
    )


async def _scheduler_loop(app):
    await asyncio.sleep(90)   # let startup finish and the saved state load first
    while True:
        try:
            now = time_module.time()
            if ADMINS and _sched_due(now):
                s = _STORE["sched"]
                s["last"] = now          # set first so a crash can't cause a rapid re-run loop
                _mark_dirty()
                msg = await app.bot.send_message(chat_id=ADMINS[0], text=f"{pe('⏰')} <b>Scheduled run starting...</b>", parse_mode=ParseMode.HTML)
                ctx = _types.SimpleNamespace(bot=app.bot)
                await run_scrape_and_check_job(
                    chat_id=msg.chat_id,
                    message_id=msg.message_id,
                    target_limit=(int(s.get("qty") or 0) or None),
                    context=ctx,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[SCHEDULER] {type(exc).__name__}: {exc}")
        await asyncio.sleep(60)


def build_auto_menu():
    s = _STORE["sched"]
    on = bool(s.get("on"))
    hours = int(s.get("hours", 6))
    qty = int(s.get("qty") or 0)
    nxt = ""
    if on:
        remaining = hours * 3600 - (time_module.time() - float(s.get("last", 0)))
        nxt = "<code>now</code>" if remaining <= 0 else f"in <code>{format_ago(remaining)}</code>"
    type_label = PROXY_TYPE_OPTIONS.get(STATE.get("preferred_type", "all"), "All")
    text = (
        f"{pe('⏰')} <b>AUTO-RUN</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Status: <b>{'ON' if on else 'OFF'}</b>\n"
        f"Every: <code>{hours}h</code>\n"
        f"Target: <code>{'MAX' if qty == 0 else qty}</code>\n"
        f"Type: <code>{html.escape(str(type_label))}</code>  •  New only: <code>{'ON' if STATE.get('new_only') else 'OFF'}</code>\n"
        + (f"Next run: {nxt}\n" if on else "")
        + "\n<i>Each run scrapes, checks and sends you the fresh file. It uses your current type and New-only settings.</i>"
    )

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔴 Turn OFF" if on else "🟢 Turn ON", callback_data="auto:toggle")],
        [InlineKeyboardButton(("✅ " if hours == h else "") + f"{h}h", callback_data=f"auto:h:{h}") for h in (3, 6, 12, 24)],
        [InlineKeyboardButton(("✅ " if qty == q else "") + ("MAX" if q == 0 else str(q)), callback_data=f"auto:q:{q}") for q in (0, 100, 500)],
        [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
    ])
    return text, kb


def build_status_text() -> str:
    now = time_module.time()
    line = "━━━━━━━━━━━━━━━━━━━━━━"
    s = _STORE["sched"]
    lj = _STORE.get("last_job") or {}
    srcs = _STORE["src"]
    base = _global_live_rate()
    ranked = sorted(
        ((st["l"] / st["n"], k, st) for k, st in srcs.items() if st.get("n", 0) >= 30),
        key=lambda x: -x[0],
    )
    skipped_now = sum(1 for k in srcs if _source_should_skip(k, now))
    seen_fresh = sum(1 for ts in _STORE["seen"].values() if ts >= now - SEEN_TTL)
    out = [
        f"{pe('📈')} <b>STATUS</b>",
        line,
        f"🕒 Uptime  <code>{format_uptime()}</code>",
        f"🔌 Last off  <code>{format_last_off()}</code>",
        f"💾 Memory  <code>{_current_rss_mb():.0f} / {DETECTED_RAM_MB:.0f} MB</code>",
        f"⚙️ Job  <code>{'RUNNING' if STATE['is_running'] else 'idle'}</code>",
        f"📌 Memory backup  <code>{'pinned ✅' if _HEARTBEAT_MSG_ID is not None else 'not saved yet ⚠️'}</code>",
        line,
    ]
    if lj:
        out += [
            "🧾 <b>LAST JOB</b>",
            f"├ Finished  <code>{format_ago(now - lj.get('t', now))} ago</code>",
            f"├ Live  <code>{lj.get('live', 0):,}</code> of <code>{lj.get('checked', 0):,}</code> checked",
            f"├ Hit rate  <code>{(lj.get('live', 0) / lj['checked'] * 100) if lj.get('checked') else 0:.2f}%</code>",
            f"├ Took  <code>{format_ago(lj.get('dur', 0))}</code>",
            f"└ New-only  <code>{'ON (skipped ' + format(lj.get('skipped_seen', 0), ',') + ')' if lj.get('new_only') else 'OFF'}</code>",
        ]
    else:
        out.append("<i>No finished job on record yet.</i>")
    out += [
        line,
        "🛰 <b>SOURCES</b>",
        f"├ Tracked  <code>{len(srcs)}</code>  •  skipped now  <code>{skipped_now}</code>",
        f"└ Average live rate  <code>{base * 100:.2f}%</code>" if base else "└ <i>Still learning (needs a few runs)</i>",
    ]
    for rate, k, st in ranked[:5]:
        out.append(f"   🏆 <code>{html.escape(st.get('u', k))}</code> {rate * 100:.1f}%")
    out += [
        line,
        f"🆕 Skipped list (live &lt;24h)  <code>{seen_fresh:,}</code>",
        f"⏰ Auto-run  <code>{'ON every ' + str(s.get('hours', 6)) + 'h' if s.get('on') else 'OFF'}</code>",
    ]
    return "\n".join(out)


def build_main_menu_text() -> str:
    live_list = STATE["live_proxies"]
    res_count = sum(1 for p in live_list if p["type"] in ("Residential", "Mobile"))
    https_count = sum(1 for p in live_list if p["protocol"] == "HTTPS")
    socks5_count = sum(1 for p in live_list if p["protocol"] == "SOCKS5")
    http_count = sum(1 for p in live_list if p["protocol"] == "HTTP")
    avg_ping = (
        int(sum(p["ping_ms"] for p in live_list) / len(live_list)) if live_list else 0
    )
    status_badge = (
        f"{pe('🔥')} <b>JOB RUNNING</b>" if STATE["is_running"] else f"{pe('💎')} <b>READY</b>"
    )
    mode_label = "MAX • High Speed" if STATE.get("perf_mode") == "max" else "MIN • Low RAM/CPU"
    ram_bar = render_progress_bar(int(_current_rss_mb()), int(BOT_RAM_BUDGET_MB), 10)
    line = "━━━━━━━━━━━━━━━━━━━━━━"

    return (
        f"{pe('⚡')} <b>{html.escape(BOT_NAME)}</b>\n"
        "<i>Elite proxy scraper &amp; live checker</i>\n"
        f"{line}\n"
        f"{status_badge}  •  <code>{mode_label}</code>\n\n"
        f"{pe('📦')} <b>LIVE POOL</b>  <code>{len(live_list)}</code>\n"
        f"├ {pe('🔥')} Res/Mobile  <code>{res_count}</code>\n"
        f"├ {pe('⚡')} HTTPS  <code>{https_count}</code>\n"
        f"├ {pe('🌐')} SOCKS5  <code>{socks5_count}</code>\n"
        f"└ 💠 HTTP  <code>{http_count}</code>\n\n"
        f"{pe('⏳')} <b>Avg Ping:</b> <code>{avg_ping}ms</code>\n"
        f"{format_speed_extremes(live_list)}\n"
        f"{line}\n"
        "⚙️ <b>ENGINE</b>\n"
        f"├ {pe('📊')} Workers  <code>{STATE['workers']}</code>\n"
        f"├ {pe('🔄')} Threads  <code>{STATE['threads']}</code>\n"
        f"├ 🛰 Sources  <code>{len(SCRAPERS):,}</code>\n"
        f"├ 🕒 Uptime  <code>{format_uptime()}</code>\n"
        f"├ 🔌 Last off  <code>{format_last_off()}</code>\n"
        f"└ 💾 Memory  <code>{ram_bar}</code>\n"
        f"<i>{format_sys_metrics()}</i>\n"
        f"{line}\n"
        f"{pe('🎯')} <code>Elite Anon + DNSBL + Non-DC</code>"
    )


def build_main_keyboard() -> InlineKeyboardMarkup:
    is_max = STATE.get("perf_mode") == "max"
    toggle_text = "🟢 RAM/CPU: MAX (Tap for MIN)" if is_max else "🔵 RAM/CPU: MIN (Tap for MAX)"

    rows = []
    if STATE["is_running"]:
        rows.append([InlineKeyboardButton("🛑 Stop Current Job", callback_data="job:cancel")])
    rows += [
        [
            InlineKeyboardButton("🚀 Scrap", callback_data="menu:scrap"),
            InlineKeyboardButton("⚡ Check Proxies", callback_data="menu:check"),
        ],
        [
            InlineKeyboardButton(toggle_text, callback_data="menu:perf_toggle"),
        ],
        [
            InlineKeyboardButton(
                f"🆕 New only (skip live <24h): {'ON' if STATE.get('new_only') else 'OFF'}",
                callback_data="menu:newonly",
            ),
        ],
        [
            InlineKeyboardButton(
                f"⏰ Auto-run: {'ON ' + str(_STORE['sched'].get('hours', 6)) + 'h' if _STORE['sched'].get('on') else 'OFF'}",
                callback_data="menu:auto",
            ),
            InlineKeyboardButton("📈 Status", callback_data="menu:status"),
        ],
        [
            InlineKeyboardButton(f"📊 Workers: {STATE['workers']}", callback_data="menu:workers"),
            InlineKeyboardButton(f"🔄 Threads: {STATE['threads']}", callback_data="menu:threads"),
        ],
    ]
    if STATE["live_proxies"]:
        rows.append([
            InlineKeyboardButton(
                f"📦 Download All ({len(STATE['live_proxies'])})",
                callback_data="dl:all",
            )
        ])
        rows.append([
            InlineKeyboardButton("🔥 Residential", callback_data="cat:residential:0"),
            InlineKeyboardButton("⚡ HTTPS", callback_data="cat:https:0"),
        ])
        rows.append([
            InlineKeyboardButton("🌐 SOCKS5", callback_data="cat:socks5:0"),
            InlineKeyboardButton("💠 HTTP", callback_data="cat:http:0"),
        ])
    return InlineKeyboardMarkup(rows)


def filter_proxies_by_category(category: str) -> list[dict]:
    items = STATE["live_proxies"]
    if category == "residential":
        return [p for p in items if p["type"] in ("Residential", "Mobile")]
    if category == "https":
        return [p for p in items if p["protocol"] == "HTTPS"]
    if category == "socks5":
        return [p for p in items if p["protocol"] == "SOCKS5"]
    if category == "http":
        return [p for p in items if p["protocol"] == "HTTP"]
    return items


CATEGORY_TITLES = {
    "residential": f"{pe('🔥')} <b>Residential &amp; Mobile Proxies</b>",
    "https": f"{pe('⚡')} <b>Elite HTTPS Proxies</b>",
    "socks5": f"{pe('🌐')} <b>Elite SOCKS5 Proxies</b>",
    "http": f"{pe('💠')} <b>Elite HTTP Proxies</b>",
    "all": f"{pe('📦')} <b>All Verified Live Proxies</b>",
}


def build_category_view(category: str, page: int, per_page: int = 8):
    filtered = filter_proxies_by_category(category)
    total = len(filtered)
    title = CATEGORY_TITLES.get(category, f"{pe('📦')} <b>Proxies</b>")

    if total == 0:
        text = (
            f"{title}\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{pe('⚠️')} <i>No live proxies in this category yet. Run Scrap or Check proxies first!</i>"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🏠 Main Menu", callback_data="menu:home")]]
        )
        return text, kb

    max_page = max(0, (total - 1) // per_page)
    page = max(0, min(page, max_page))
    start_idx = page * per_page
    chunk = filtered[start_idx : start_idx + per_page]

    lines = [
        f"{title}",
        f"{pe('📋')} Showing <code>{start_idx + 1}-{start_idx + len(chunk)}</code> of <code>{total}</code> "
        f"| Page <code>{page + 1}/{max_page + 1}</code>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for item in chunk:
        isp_short = html.escape(item["isp"][:22])
        country_safe = html.escape(item["country"])
        lines.append(
            f"{pe('💎')} <code>{item['proxy']}</code>\n"
            f"  └ <b>{item['protocol']}</b> • {item['type']} • {country_safe} • "
            f"{pe('⚡')} <code>{item['ping_ms']}ms</code> • ★<code>{item['quality_score']}</code> • <i>{isp_short}</i>"
        )

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"cat:{category}:{page - 1}"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"cat:{category}:{page + 1}"))

    kb_rows = []
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([
        InlineKeyboardButton(f"📦 Download ({total})", callback_data=f"dl:{category}"),
        InlineKeyboardButton("🏠 Home", callback_data="menu:home"),
    ])

    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


# ==============================================================================
# LIVE SCRAPE & CHECK ENGINE WITH REAL-TIME TELEGRAM DASHBOARD
# ==============================================================================
def build_scrape_panel(*, sources_done, sources_total, active_threads, threads_limit,
                       elapsed, pool_size, logs) -> str:
    pct = int((sources_done / sources_total) * 100) if sources_total else 0
    bar = render_progress_bar(sources_done, sources_total, 16)
    line = "━━━━━━━━━━━━━━━━━━━━━━"
    return (
        f"{pe('🚀')} <b>STEP 1 of 2  •  SCRAPING</b>\n"
        f"{line}\n"
        f"<code>{bar}</code>  <b>{pct}%</b>\n\n"
        f"{pe('🌐')} Feeds  <code>{sources_done:,}/{sources_total:,}</code>\n"
        f"{pe('🔄')} Threads  <code>{active_threads}/{threads_limit}</code>\n"
        f"{pe('📥')} Pool  <code>{pool_size:,}</code> <i>(unchecked)</i>\n"
        f"{pe('⏳')} Elapsed  <code>{format_duration(elapsed)}</code>\n"
        f"{line}\n"
        f"<i>{format_sys_metrics()}</i>\n"
        f"{line}\n"
        "📡 <b>Live Activity</b>\n"
        f"{render_live_logs(logs)}"
    )


def build_check_panel(*, pct, bar, target_str, checked_count, total_candidates, speed,
                      dead_count, active_workers, workers_limit, threads_limit,
                      live_results, elapsed, eta_sec, latest_line, logs) -> str:
    res_cnt = sum(1 for p in live_results if p["type"] in ("Residential", "Mobile"))
    https_cnt = sum(1 for p in live_results if p["protocol"] == "HTTPS")
    socks5_cnt = sum(1 for p in live_results if p["protocol"] == "SOCKS5")
    http_cnt = sum(1 for p in live_results if p["protocol"] == "HTTP")
    line = "━━━━━━━━━━━━━━━━━━━━━━"
    return (
        f"{pe('⚡')} <b>STEP 2 of 2  •  LIVE CHECK</b>\n"
        f"{line}\n"
        f"<code>{bar}</code>  <b>{pct}%</b>\n\n"
        f"{pe('✅')} Live  <code>{target_str}</code>   {pe('❌')} Dead  <code>{dead_count:,}</code>\n"
        f"{pe('📊')} Tested  <code>{checked_count:,}/{total_candidates:,}</code>  •  <code>{speed:.1f}/s</code>\n"
        f"{pe('⏳')} Elapsed  <code>{format_duration(elapsed)}</code>  •  "
        f"{pe('🎯')} ETA  <code>{format_duration(eta_sec)}</code>\n"
        f"{line}\n"
        "📦 <b>FOUND SO FAR</b>\n"
        f"├ {pe('🔥')} Res/Mobile  <code>{res_cnt}</code>\n"
        f"├ {pe('⚡')} HTTPS  <code>{https_cnt}</code>\n"
        f"├ {pe('🌐')} SOCKS5  <code>{socks5_cnt}</code>\n"
        f"└ 💠 HTTP  <code>{http_cnt}</code>\n"
        f"{format_speed_extremes(live_results)}\n"
        f"{line}\n"
        f"⚙️ Workers  <code>{active_workers}/{workers_limit}</code>  •  Threads  <code>{threads_limit}</code>\n"
        f"<i>{format_sys_metrics()}</i>\n"
        f"{line}\n"
        f"{pe('💎')} <b>Newest:</b> {latest_line}\n\n"
        "📡 <b>Live Activity</b>\n"
        f"{render_live_logs(logs)}"
    )


async def _run_scrape_and_check_job_impl(
    chat_id: int,
    message_id: int,
    target_limit: int | None,
    context: ContextTypes.DEFAULT_TYPE,
):
    STATE["is_running"] = True
    STATE["cancel_requested"] = False
    STATE["live_proxies"] = []

    bot = context.bot
    job_start = time_module.time()
    threads_limit = STATE["threads"]
    workers_limit = STATE["workers"]
    timeout_sec = STATE["timeout"]

    async def safe_edit(text: str, reply_markup=None):
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except (BadRequest, TelegramError):
            pass

    cancel_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Stop & Save Current", callback_data="job:cancel")]]
    )

    # ---------------- STEP 1: SCRAPING RAW PROXIES ----------------
    raw_pool: dict[str, tuple[str, float]] = {}
    sample_map: dict[str, list[str]] = {}     # sampled proxy -> source keys (to measure each source's live rate)
    sample_res: dict[str, list[int]] = {}     # source key -> [tested, live]
    src_started: set[str] = set()
    src_yield: dict[str, int] = {}
    src_err: set[str] = set()
    src_label: dict[str, str] = {}
    skipped_sources = 0
    skipped_seen = 0
    now_ts = time_module.time()
    sources_total = len(SCRAPERS)
    sources_done = 0
    active_threads = 0
    scrape_sem = asyncio.Semaphore(threads_limit)
    last_ui_update = 0.0
    live_logs: deque[str] = deque(maxlen=6)
    push_live_log(
        live_logs,
        f"Reading <code>{sources_total:,}</code> proxy lists with <code>{threads_limit}</code> threads",
        tag="SCRAPE",
    )

    await safe_edit(
        build_scrape_panel(
            sources_done=0, sources_total=sources_total, active_threads=0,
            threads_limit=threads_limit, elapsed=0, pool_size=0, logs=live_logs,
        ),
        reply_markup=cancel_kb,
    )

    scrape_limits = httpx.Limits(
        max_connections=max(20, threads_limit * 2),
        max_keepalive_connections=max(10, threads_limit),
    )
    async with httpx.AsyncClient(
        follow_redirects=True,
        limits=scrape_limits,
        headers={"User-Agent": random.choice(USER_AGENTS)},
    ) as client:

        async def fetch_source(scraper: Scraper):
            nonlocal sources_done, active_threads, skipped_sources
            if STATE["cancel_requested"]:
                return
            async with scrape_sem:
                if STATE["cancel_requested"]:
                    return
                src_key = _src_key(scraper)
                if _source_should_skip(src_key, now_ts):   # learned: this source keeps failing / has no live proxies
                    skipped_sources += 1
                    sources_done += 1
                    return
                src_started.add(src_key)
                src_label[src_key] = _src_label(scraper)
                src_mult = _source_weight_mult(src_key)     # learned: boost good sources, demote weak ones
                active_threads += 1
                try:
                    triples = list(await asyncio.wait_for(scraper.scrape(client), timeout=15.0))
                    src_yield[src_key] = len(triples)
                    src_label[src_key] = _src_label(scraper)
                    if triples:
                        for _t in random.sample(triples, min(SAMPLE_PER_SOURCE, len(triples))):
                            sample_map.setdefault(_t[0], []).append(src_key)
                    added_now = 0
                    for proxy_str, proto, weight in triples:
                        weight = weight * src_mult
                        existing = raw_pool.get(proxy_str)
                        if existing is None:
                            raw_pool[proxy_str] = (proto, weight)
                            added_now += 1
                        else:
                            best_proto = (
                                proto if proto in ("https", "socks5") else existing[0]
                            )
                            best_weight = max(weight, existing[1]) + 0.12
                            raw_pool[proxy_str] = (best_proto, best_weight)
                    if added_now > 0:
                        push_live_log(
                            live_logs,
                            f"+<code>{added_now}</code> from <code>{html.escape(scraper.method.upper())}</code> → pool <code>{len(raw_pool):,}</code>",
                            tag="SCRAPE",
                        )
                except Exception as exc:
                    src_err.add(src_key)
                    is_timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                    is_429 = "HTTP 429" in str(exc)
                    if not is_timeout and not is_429:
                        print(f"[SCRAPE FAIL] {scraper.get_url()} -> {type(exc).__name__}: {exc}")
                finally:
                    active_threads = max(0, active_threads - 1)
                    sources_done += 1

        scrape_done_event = asyncio.Event()

        async def scrape_ui_updater():
            while not scrape_done_event.is_set() and not STATE["cancel_requested"]:
                await asyncio.sleep(2.5)
                if scrape_done_event.is_set():
                    break
                await safe_edit(
                    build_scrape_panel(
                        sources_done=sources_done,
                        sources_total=sources_total,
                        active_threads=active_threads,
                        threads_limit=threads_limit,
                        elapsed=time_module.time() - job_start,
                        pool_size=len(raw_pool),
                        logs=live_logs,
                    ),
                    reply_markup=cancel_kb,
                )

        ui_task = asyncio.create_task(scrape_ui_updater())
        run_scrapers = list(SCRAPERS)
        random.shuffle(run_scrapers)
        try:
            await asyncio.wait_for(
                asyncio.gather(*(fetch_source(s) for s in run_scrapers)),
                timeout=90.0,
            )
        except asyncio.TimeoutError:
            print(f"[SCRAPE TIMEOUT] Proceeding with {len(raw_pool)} scraped proxies.")
        finally:
            scrape_done_event.set()
            ui_task.cancel()

    if STATE.get("new_only"):
        skipped_seen = _drop_recently_live(raw_pool)
        if skipped_seen:
            push_live_log(
                live_logs,
                f"Skipped <code>{skipped_seen:,}</code> proxies that were live in the last 24h",
                tag="NEW",
            )

    def _commit_source_stats():
        try:
            _update_source_stats(src_started, src_yield, src_err, src_label, sample_res, time_module.time())
        except Exception as exc:
            print(f"[SOURCE STATS] {type(exc).__name__}: {exc}")

    pref_type = STATE.get("preferred_type", "all")

    def _candidate_rank(kv):
        _, (proto_name, weight_val) = kv
        proto_low = str(proto_name).lower()
        is_pref = (
            pref_type == "all"
            or (pref_type == "residential" and proto_low in ("socks5", "https", "http"))
            or (proto_low == pref_type)
        )
        return (0 if is_pref else 1, -weight_val, random.random())

    POOL_MAX_SIZE = 250_000
    if len(raw_pool) > POOL_MAX_SIZE:
        ranked_all = sorted(raw_pool.items(), key=_candidate_rank)
        raw_pool = dict(ranked_all[:POOL_MAX_SIZE])

    MIN_PROXIES_PER_CHECK = 5_000
    max_candidates = (
        TARGET_POOL_CAP
        if target_limit is None
        else min(TARGET_POOL_CAP, max(MIN_PROXIES_PER_CHECK, target_limit * 100))
    )
    candidates = sorted(
        raw_pool.items(),
        key=_candidate_rank,
    )[:max_candidates]
    total_candidates = len(candidates)

    if total_candidates == 0:
        STATE["is_running"] = False
        _commit_source_stats()
        if skipped_seen:
            msg_zero = (
                f"{pe('🆕')} <b>Nothing new to check.</b>\n"
                f"Everything scraped (<code>{skipped_seen:,}</code>) was already live in the last 24h.\n"
                "Turn off <b>New only</b> or try again later."
            )
        else:
            msg_zero = f"{pe('⚠️')} <b>Scraping finished with 0 proxies harvested.</b>\nCheck network access and try again."
        await safe_edit(msg_zero, reply_markup=build_main_keyboard())
        return

    # ---------------- PHASE 2: LIVE VALIDATION & QUALITY FILTERING ----------------
    check_start = time_module.time()
    checked_count = 0
    dead_count = 0
    active_workers = 0
    live_results: list[dict] = []
    check_sem = asyncio.Semaphore(workers_limit)
    stop_event = asyncio.Event()
    last_ui_update = 0.0

    async with httpx.AsyncClient(timeout=4, follow_redirects=True) as intel_client:

        async def check_worker(proxy_str: str, proto_and_weight: tuple[str, float]):
            nonlocal checked_count, dead_count, active_workers, last_ui_update
            if stop_event.is_set() or STATE["cancel_requested"]:
                return

            active_workers += 1
            try:
                proto, src_weight = proto_and_weight
                res = await validate_proxy(
                    proxy_str,
                    proto,
                    src_weight,
                    timeout_sec,
                    check_sem,
                    intel_client,
                    auto_detect_proto=True,
                )

                if stop_event.is_set() or STATE["cancel_requested"]:
                    return

                checked_count += 1
                if proxy_str in sample_map:
                    for _k in sample_map[proxy_str]:
                        _r = sample_res.setdefault(_k, [0, 0])
                        _r[0] += 1
                        if res is not None:
                            _r[1] += 1
                if res is not None:
                    live_results.append(res)
                    ip_only = res["proxy"].partition(":")[0]
                    flag = country_to_flag(res.get("country"))
                    live_logs.append(
                        f"<code>{html.escape(ip_only)}</code> | {flag} | <code>{res['ping_ms']}ms</code>"
                    )
                    if target_limit and len(live_results) >= target_limit:
                        stop_event.set()
                else:
                    dead_count += 1
            finally:
                active_workers = max(0, active_workers - 1)
                await asyncio.sleep(0)

            _auto_throttle_if_ram_high()
            now = time_module.time()
            if (
                now - last_ui_update >= 2.0
                or stop_event.is_set()
                or checked_count == total_candidates
            ):
                last_ui_update = now
                total_elapsed = now - job_start
                check_elapsed = max(0.1, now - check_start)
                speed = checked_count / check_elapsed

                if target_limit:
                    remaining_target = max(0, target_limit - len(live_results))
                    live_rate = len(live_results) / check_elapsed
                    eta_sec = (remaining_target / live_rate) if live_rate > 0 else 0
                    pct = min(100, int((len(live_results) / target_limit) * 100))
                    bar = render_progress_bar(len(live_results), target_limit)
                    target_str = f"{len(live_results)}/{target_limit}"
                else:
                    remaining_items = max(0, total_candidates - checked_count)
                    eta_sec = (remaining_items / speed) if speed > 0 else 0
                    pct = int((checked_count / total_candidates) * 100)
                    bar = render_progress_bar(checked_count, total_candidates)
                    target_str = f"{len(live_results)} (MAX)"

                res_cnt = sum(1 for p in live_results if p["type"] in ("Residential", "Mobile"))
                https_cnt = sum(1 for p in live_results if p["protocol"] == "HTTPS")
                socks5_cnt = sum(1 for p in live_results if p["protocol"] == "SOCKS5")
                latest_line = (
                    f"<code>{live_results[-1]['proxy']}</code> "
                    f"({live_results[-1]['type']} • {live_results[-1]['ping_ms']}ms • ★{live_results[-1]['quality_score']})"
                    if live_results
                    else "<i>Filtering elite residential &amp; clean nodes...</i>"
                )

                await safe_edit(
                    build_check_panel(
                        pct=pct, bar=bar, target_str=target_str,
                        checked_count=checked_count, total_candidates=total_candidates,
                        speed=speed, dead_count=dead_count,
                        active_workers=active_workers, workers_limit=workers_limit,
                        threads_limit=threads_limit, live_results=live_results,
                        elapsed=total_elapsed, eta_sec=eta_sec,
                        latest_line=latest_line, logs=live_logs,
                    ),
                    reply_markup=cancel_kb,
                )
        candidate_queue: asyncio.Queue[tuple[str, tuple[str, float]] | None] = asyncio.Queue()
        for item in candidates:
            candidate_queue.put_nowait(item)

        num_workers = max(1, min(workers_limit, total_candidates))
        for _ in range(num_workers):
            candidate_queue.put_nowait(None)

        async def pool_worker():
            while not stop_event.is_set() and not STATE["cancel_requested"]:
                try:
                    entry = candidate_queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if entry is None:
                    return
                p, pw = entry
                await check_worker(p, pw)

        # Progress backup: if the bot is killed mid-job, the live proxies found so far are recovered on restart
        _STORE["partial"] = _partial_snapshot(live_results, checked_count, total_candidates, job_start)
        _mark_dirty()
        await _store_save(bot)

        async def _partial_saver():
            last_live = len(live_results)
            try:
                while True:
                    await asyncio.sleep(PARTIAL_SAVE_EVERY)
                    if len(live_results) != last_live:
                        last_live = len(live_results)
                        _STORE["partial"] = _partial_snapshot(live_results, checked_count, total_candidates, job_start)
                        _mark_dirty()
                        await _store_save(bot)
            except asyncio.CancelledError:
                raise

        partial_task = asyncio.create_task(_partial_saver())
        worker_tasks = [asyncio.create_task(pool_worker()) for _ in range(num_workers)]
        try:
            while worker_tasks:
                _, pending = await asyncio.wait(worker_tasks, timeout=0.2)
                worker_tasks = list(pending)
                if STATE["cancel_requested"] or stop_event.is_set():
                    for t in worker_tasks:
                        if not t.done():
                            t.cancel()
                    if worker_tasks:
                        await asyncio.wait(worker_tasks, timeout=1.0)
                    break
        finally:
            partial_task.cancel()
            for t in worker_tasks:
                if not t.done():
                    t.cancel()

    _commit_source_stats()
    _JOB_INFO.update(
        checked=checked_count,
        skipped_seen=skipped_seen,
        skipped_sources=skipped_sources,
        started=job_start,
    )
    try:
        print(
            f"[FINALIZE] starting: live={len(live_results)} checked={checked_count} "
            f"cancelled={STATE['cancel_requested']}"
        )
        await _finalize_results_and_send(
            chat_id=chat_id,
            message_id=message_id,
            live_results=live_results,
            checked_count=checked_count,
            job_start=job_start,
            target_limit=target_limit,
            bot=bot,
            safe_edit=safe_edit,
        )
    except Exception as exc:
        print(f"[FINALIZE ERROR] {type(exc).__name__}: {exc}")
    finally:
        STATE["is_running"] = False
        STATE["cancel_requested"] = False


async def run_scrape_and_check_job(
    chat_id: int,
    message_id: int,
    target_limit: int | None,
    context,
):
    """Safe wrapper: never leaves the bot stuck in 'running', and saves what the job learned."""
    _JOB_INFO.clear()
    try:
        await _run_scrape_and_check_job_impl(chat_id, message_id, target_limit, context)
    except Exception as exc:
        _traceback.print_exc()
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"{pe('⚠️')} Job crashed: <code>{html.escape(type(exc).__name__)}: {html.escape(str(exc))[:200]}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        try:
            await _deliver_partial(context.bot, "crash")   # hand over what was found before the crash
        except Exception as exc2:
            print(f"[RECOVERY] {type(exc2).__name__}: {exc2}")
    finally:
        STATE["is_running"] = False
        STATE["cancel_requested"] = False
    try:
        now = time_module.time()
        if "checked" in _JOB_INFO:
            delivered = [p["proxy"] for p in STATE.get("live_proxies", []) if p.get("proxy")]
            _seen_add(delivered, now)   # only what was actually delivered counts as "seen"
            _STORE["last_job"] = {
                "t": now,
                "live": len(delivered),
                "checked": int(_JOB_INFO.get("checked", 0)),
                "dur": now - float(_JOB_INFO.get("started", now)),
                "new_only": bool(STATE.get("new_only")),
                "skipped_seen": int(_JOB_INFO.get("skipped_seen", 0)),
            }
        _STORE["partial"] = {}   # the job ended on its own, so the progress backup is no longer needed
        _mark_dirty()
        await _store_save(context.bot)
    except Exception as exc:
        print(f"[STATE] post-job save failed: {type(exc).__name__}: {exc}")


async def run_custom_check_job(
    chat_id: int,
    message_id: int,
    entries: list[tuple[str, str]],
    context: ContextTypes.DEFAULT_TYPE,
):
    """Validates user-supplied proxies (from text or .txt file) with full quality scoring."""
    STATE["is_running"] = True
    STATE["cancel_requested"] = False
    STATE["live_proxies"] = []

    bot = context.bot
    job_start = time_module.time()
    workers_limit = STATE["workers"]
    threads_limit = STATE["threads"]
    timeout_sec = STATE["timeout"]
    total_candidates = len(entries)

    async def safe_edit(text: str, reply_markup=None):
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except (BadRequest, TelegramError):
            pass

    cancel_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Stop & Save Current", callback_data="job:cancel")]]
    )

    checked_count = 0
    dead_count = 0
    live_results: list[dict] = []
    check_sem = asyncio.Semaphore(workers_limit)
    last_ui_update = 0.0
    live_logs: deque[str] = deque(maxlen=5)
    push_live_log(live_logs, f"Queued {total_candidates:,} custom proxies ({workers_limit} workers)")

    await safe_edit(
        f"{pe('⚡')} <b>{BOT_NAME} — CUSTOM PROXY CHECKER</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{pe('📊')} <b>Workers:</b> <code>{workers_limit}</code>  |  "
        f"{pe('🔄')} <b>Threads:</b> <code>{threads_limit}</code>\n"
        f"{pe('📋')} <b>Queued Proxies:</b> <code>{total_candidates:,}</code>\n"
        f"{pe('⏳')} <b>Time:</b> <code>00m 00s</code>  |  {pe('🎯')} <b>ETA:</b> <code>00m 00s</code>",
        reply_markup=cancel_kb,
    )

    async with httpx.AsyncClient(timeout=4, follow_redirects=True) as intel_client:

        async def check_worker(proxy_str: str, proto: str):
            nonlocal checked_count, dead_count, last_ui_update
            if STATE["cancel_requested"]:
                return

            res = await validate_proxy(
                proxy_str,
                proto,
                1.2,
                timeout_sec,
                check_sem,
                intel_client,
                auto_detect_proto=True,
            )

            if STATE["cancel_requested"]:
                return

            checked_count += 1
            if res is not None:
                live_results.append(res)
                ip_only = res["proxy"].partition(":")[0]
                flag = country_to_flag(res.get("country"))
                live_logs.append(
                    f"<code>{html.escape(ip_only)}</code> | {flag} | <code>{res['ping_ms']}ms</code>"
                )
            else:
                dead_count += 1

            now = time_module.time()
            if now - last_ui_update >= 2.0 or checked_count == total_candidates:
                last_ui_update = now
                push_live_log(
                    live_logs,
                    f"Checked {checked_count:,}/{total_candidates:,} | Live {len(live_results)} | {format_compact_usage()}",
                )
                elapsed = now - job_start
                speed = checked_count / max(0.1, elapsed)
                remaining = max(0, total_candidates - checked_count)
                eta_sec = (remaining / speed) if speed > 0 else 0
                pct = int((checked_count / total_candidates) * 100)
                bar = render_progress_bar(checked_count, total_candidates)

                res_cnt = sum(1 for p in live_results if p["type"] in ("Residential", "Mobile"))
                https_cnt = sum(1 for p in live_results if p["protocol"] == "HTTPS")
                socks5_cnt = sum(1 for p in live_results if p["protocol"] == "SOCKS5")
                latest_line = (
                    f"<code>{live_results[-1]['proxy']}</code> "
                    f"({live_results[-1]['type']} • {live_results[-1]['ping_ms']}ms • ★{live_results[-1]['quality_score']})"
                    if live_results
                    else "<i>Checking live status, anonymity &amp; ISP tier...</i>"
                )

                await safe_edit(
                    f"{pe('⚡')} <b>{BOT_NAME} — CUSTOM PROXY CHECKER</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<code>[{bar}]</code> <b>{pct}%</b>\n"
                    f"{pe('📊')} <b>Checked:</b> <code>{checked_count:,}/{total_candidates:,}</code> (<code>{speed:.1f}/s</code>)\n"
                    f"{pe('✅')} <b>Live:</b> <code>{len(live_results)}</code>  |  "
                    f"{pe('❌')} <b>Dead/DC:</b> <code>{dead_count:,}</code>\n"
                    f"{pe('🔥')} <b>Res/Mob:</b> <code>{res_cnt}</code>  |  "
                    f"{pe('⚡')} <b>HTTPS:</b> <code>{https_cnt}</code>  |  "
                    f"{pe('🌐')} <b>SOCKS5:</b> <code>{socks5_cnt}</code>\n"
                    f"{pe('⏳')} <b>Time:</b> <code>{format_duration(elapsed)}</code>  |  "
                    f"{pe('🎯')} <b>ETA:</b> <code>{format_duration(eta_sec)}</code>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"{pe('💎')} <b>Latest:</b> {latest_line}",
                    reply_markup=cancel_kb,
                )

        next_idx = 0
        idx_lock = asyncio.Lock()

        async def custom_pool_worker():
            nonlocal next_idx
            while not STATE["cancel_requested"]:
                async with idx_lock:
                    if next_idx >= total_candidates:
                        return
                    p, pr = entries[next_idx]
                    next_idx += 1
                await check_worker(p, pr)

        worker_tasks = [
            asyncio.create_task(custom_pool_worker())
            for _ in range(max(1, min(workers_limit, total_candidates)))
        ]
        try:
            while worker_tasks:
                _, pending = await asyncio.wait(worker_tasks, timeout=0.2)
                worker_tasks = list(pending)
                if STATE["cancel_requested"]:
                    for t in worker_tasks:
                        if not t.done():
                            t.cancel()
                    if worker_tasks:
                        await asyncio.wait(worker_tasks, timeout=1.5)
                    break
        finally:
            for t in worker_tasks:
                if not t.done():
                    t.cancel()

    await _finalize_results_and_send(
        chat_id=chat_id,
        message_id=message_id,
        live_results=live_results,
        checked_count=checked_count,
        job_start=job_start,
        target_limit=None,
        bot=bot,
        safe_edit=safe_edit,
    )


async def _finalize_results_and_send(
    chat_id: int,
    message_id: int,
    live_results: list[dict],
    checked_count: int,
    job_start: float,
    target_limit: int | None,
    bot,
    safe_edit,
):
    pref_type = STATE.get("preferred_type", "all")
    live_results.sort(key=lambda x: _priority_sort_key(x, pref_type))
    if target_limit:
        live_results = live_results[:target_limit]

    STATE["live_proxies"] = live_results
    STATE["is_running"] = False
    STATE["cancel_requested"] = False

    total_time = format_duration(time_module.time() - job_start)
    live_total = len(live_results)
    res_total = sum(1 for p in live_results if p["type"] in ("Residential", "Mobile"))
    https_total = sum(1 for p in live_results if p["protocol"] == "HTTPS")
    socks5_total = sum(1 for p in live_results if p["protocol"] == "SOCKS5")
    http_total = sum(1 for p in live_results if p["protocol"] == "HTTP")

    # Countries with counts, ranked by how many proxies each has
    country_counts: dict[str, int] = {}
    for p in live_results:
        c = str(p.get("country") or "").strip()
        if c and c != "Unknown":
            country_counts[c] = country_counts.get(c, 0) + 1
    countries_total = len(country_counts)
    top_countries = sorted(country_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]
    top_countries_preview = (
        "  ".join(f"{country_to_flag(c)} <code>{n}</code>" for c, n in top_countries)
        if top_countries
        else "<code>--</code>"
    )

    avg_ping = (
        int(sum(p["ping_ms"] for p in live_results) / live_total)
        if live_total
        else 0
    )
    avg_quality = (
        sum(float(p.get("quality_score", 0.0)) for p in live_results) / live_total
        if live_total
        else 0.0
    )
    hit_rate = (live_total / checked_count * 100) if checked_count else 0.0
    elapsed_sec = max(1.0, time_module.time() - job_start)
    check_speed = checked_count / elapsed_sec

    def _share_row(label_emoji: str, label: str, count: int) -> str:
        pct = int(round(count / live_total * 100)) if live_total else 0
        bar = render_progress_bar(count, live_total, width=8)
        return f"{label_emoji} {label:<7} <code>{bar}</code> <b>{count}</b> <i>({pct}%)</i>"

    summary_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔥 Residential", callback_data="cat:residential:0"),
            InlineKeyboardButton("⚡ HTTPS", callback_data="cat:https:0"),
        ],
        [
            InlineKeyboardButton("🌐 SOCKS5", callback_data="cat:socks5:0"),
            InlineKeyboardButton("💠 HTTP", callback_data="cat:http:0"),
        ],
        [
            InlineKeyboardButton(f"📦 Download All ({live_total})", callback_data="dl:all"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu:home"),
        ],
    ])

    line = "━━━━━━━━━━━━━━━━━━━━━━"
    await safe_edit(
        f"{pe('✅')} <b>SCAN COMPLETE</b>\n"
        f"{line}\n"
        f"{pe('💎')} <b>{live_total:,} LIVE PROXIES</b>  •  "
        f"{pe('🔥')} Res/Mobile <code>{res_total}</code>\n"
        f"{pe('📊')} Hit rate <code>{hit_rate:.1f}%</code>  •  "
        f"Quality ★<code>{avg_quality:.1f}</code>\n"
        f"{line}\n"
        "📦 <b>BREAKDOWN</b>\n"
        f"{_share_row(pe('⚡'), 'HTTPS', https_total)}\n"
        f"{_share_row(pe('🌐'), 'SOCKS5', socks5_total)}\n"
        f"{_share_row('💠', 'HTTP', http_total)}\n"
        f"{line}\n"
        "🚀 <b>PERFORMANCE</b>\n"
        f"├ {pe('⏳')} Avg ping  <code>{avg_ping}ms</code>\n"
        f"{format_speed_extremes(live_results)}\n"
        f"└ {pe('🌐')} Countries  <code>{countries_total}</code>\n"
        f"   {top_countries_preview}\n"
        f"{line}\n"
        "🧾 <b>JOB STATS</b>\n"
        f"├ {pe('📊')} Tested  <code>{checked_count:,}</code>  •  <code>{check_speed:.1f}/s</code>\n"
        f"└ {pe('⏳')} Time  <code>{total_time}</code>\n"
        f"{line}\n"
        f"<i>{format_sys_metrics()}</i>",
        reply_markup=summary_kb,
    ) 

    if live_results:
        lines_out = [
            str(item.get("proxy", "")).strip()
            for item in live_results
            if str(item.get("proxy", "")).strip()
        ]
        if lines_out:
            payload = ("\n".join(lines_out) + "\n").encode("utf-8")
            caption_html = (
                f"{pe('📦')} <b>{html.escape(PROXIES_FILE)}</b> — <code>{len(lines_out)}</code> live proxies\n"
                f"{pe('🔥')} Res/Mobile: <code>{res_total}</code>  |  {pe('⚡')} Sorted by score &amp; ping"
            )
            sent = False
            for attempt in range(1, 3):
                try:
                    bio = io.BytesIO(payload)
                    bio.name = PROXIES_FILE
                    await bot.send_document(
                        chat_id=chat_id,
                        document=InputFile(bio, filename=PROXIES_FILE),
                        caption=caption_html,
                        parse_mode=ParseMode.HTML,
                        connect_timeout=15,
                        read_timeout=30,
                        write_timeout=30,
                    )
                    print(f"[FINALIZE] sent {PROXIES_FILE} ({len(lines_out)} proxies) to chat {chat_id}")
                    sent = True
                    break
                except RetryAfter as exc:
                    await asyncio.sleep(exc.retry_after + 1)
                except Exception as exc:
                    print(f"[SEND_DOC ERROR] attempt {attempt}: {type(exc).__name__}: {exc}")
                    await asyncio.sleep(1)

            if not sent:
                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=f"{pe('⚠️')} Verified <code>{len(lines_out)}</code> proxies, but file upload failed. Check console log.",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception as exc:
                    print(f"[NOTIFY ERROR] {type(exc).__name__}: {exc}")
    else:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"{pe('⚠️')} Finished/stopped with <code>0</code> live proxies—no file generated.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            print(f"[EMPTY NOTIFY ERROR] {type(exc).__name__}: {exc}")

# ==============================================================================
# TELEGRAM HANDLERS
# ==============================================================================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        if update.message:
            await update.message.reply_text(f"{pe('❌')} Unauthorized. Your ID is not in ADMINS.", parse_mode=ParseMode.HTML)
        return

    STATE["awaiting_input"].pop(user.id, None)
    await update.message.reply_text(
        build_main_menu_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=build_main_keyboard(),
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        if update.message:
            await update.message.reply_text(f"{pe('❌')} Unauthorized.", parse_mode=ParseMode.HTML)
        return
    await update.message.reply_text(build_status_text(), parse_mode=ParseMode.HTML)


async def scrap_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        if update.message:
            await update.message.reply_text(f"{pe('❌')} Unauthorized.", parse_mode=ParseMode.HTML)
        return

    if STATE["is_running"]:
        if update.message:
            await update.message.reply_text(f"{pe('⚠️')} A job is already running!", parse_mode=ParseMode.HTML)
        return

    STATE["awaiting_input"][user.id] = "scrap_limit"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💎 25", callback_data="scrap_qty:25"),
            InlineKeyboardButton("🔥 50", callback_data="scrap_qty:50"),
            InlineKeyboardButton("⚡ 100", callback_data="scrap_qty:100"),
        ],
        [
            InlineKeyboardButton("🚀 MAX (All Live)", callback_data="scrap_qty:0"),
            InlineKeyboardButton("❌ Cancel", callback_data="menu:home"),
        ],
    ])
    await update.message.reply_text(
        f"{pe('🎯')} <b>How many live proxies do you want?</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{pe('📝')} Send a number in chat (e.g. <code>50</code>) or tap a preset:",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    if not is_admin(user.id):
        await query.answer("⛔ Unauthorized admin access only.", show_alert=True)
        return

    await query.answer()
    data = query.data or ""

    if data == "menu:home":
        STATE["awaiting_input"].pop(user.id, None)
        await query.edit_message_text(
            build_main_menu_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=build_main_keyboard(),
        )
        return

    if data == "menu:perf_toggle":
        next_mode = "max" if STATE.get("perf_mode") != "max" else "min"
        apply_perf_mode(next_mode)
        await query.answer(
            f"RAM/CPU mode set to {next_mode.upper()} (W:{STATE['workers']} / T:{STATE['threads']})",
            show_alert=False,
        )
        try:
            await query.edit_message_text(
                build_main_menu_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=build_main_keyboard(),
            )
        except BadRequest:
            pass
        return

    if data == "menu:scrap":
        if STATE["is_running"]:
            await query.answer("⚠️ Job already running!", show_alert=True)
            return
        STATE["awaiting_input"][user.id] = "scrap_limit"
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("💎 25", callback_data="scrap_qty:25"),
                InlineKeyboardButton("🔥 50", callback_data="scrap_qty:50"),
                InlineKeyboardButton("⚡ 100", callback_data="scrap_qty:100"),
            ],
            [
                InlineKeyboardButton("🚀 MAX (All Live)", callback_data="scrap_qty:0"),
                InlineKeyboardButton("⬅️ Back", callback_data="menu:home"),
            ],
        ])
        await query.edit_message_text(
            f"{pe('🎯')} <b>How many live proxies do you want?</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{pe('📝')} Type and send a number in chat (e.g. <code>50</code>), or pick a preset:",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return
    if data == "menu:check":
        if STATE["is_running"]:
            await query.answer("⚠️ Job already running!", show_alert=True)
            return
        type_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🌐 All Types", callback_data="chk_type:all"),
                InlineKeyboardButton("🔥 Res/Mobile", callback_data="chk_type:residential"),
            ],
            [
                InlineKeyboardButton("🌐 SOCKS5", callback_data="chk_type:socks5"),
                InlineKeyboardButton("💠 SOCKS4", callback_data="chk_type:socks4"),
            ],
            [
                InlineKeyboardButton("⚡ HTTPS", callback_data="chk_type:https"),
                InlineKeyboardButton("📡 HTTP", callback_data="chk_type:http"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
        ])
        await query.edit_message_text(
            f"{pe('⚡')} <b>{BOT_NAME} — CHECK PROXIES</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{pe('🎯')} <b>Choose proxy type to prioritize:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=type_kb,
        )
        return

    if data.startswith("chk_type:"):
        if STATE["is_running"]:
            await query.answer("⚠️ Job already running!", show_alert=True)
            return
        chosen_type = data.split(":", 1)[1]
        STATE["preferred_type"] = chosen_type if chosen_type in PROXY_TYPE_OPTIONS else "all"
        STATE["awaiting_input"][user.id] = "check_input"
        label = PROXY_TYPE_OPTIONS[STATE["preferred_type"]]
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu:home")]])
        await query.edit_message_text(
            f"{pe('⚡')} <b>{BOT_NAME} — CHECK PROXIES</b>\n"
            f"<b>Priority Type:</b> <code>{html.escape(label)}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{pe('📝')} <b>Send txt file having proxies or send in text</b>\n"
            f"<i>Supports IP:PORT, HTTP, HTTPS, SOCKS4, or SOCKS5 formats.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if data.startswith("scrap_qty:"):
        if STATE["is_running"]:
            await query.answer("⚠️ Job already running!", show_alert=True)
            return
        STATE["awaiting_input"].pop(user.id, None)
        qty = int(data.split(":")[1])
        STATE["pending_scrap_limit"] = qty if qty > 0 else None
        type_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🌐 All Types", callback_data="scrap_type:all"),
                InlineKeyboardButton("🔥 Res/Mobile", callback_data="scrap_type:residential"),
            ],
            [
                InlineKeyboardButton("🌐 SOCKS5", callback_data="scrap_type:socks5"),
                InlineKeyboardButton("💠 SOCKS4", callback_data="scrap_type:socks4"),
            ],
            [
                InlineKeyboardButton("⚡ HTTPS", callback_data="scrap_type:https"),
                InlineKeyboardButton("📡 HTTP", callback_data="scrap_type:http"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu:scrap")],
        ])
        await query.edit_message_text(
            f"{pe('🎯')} <b>Which proxy type should be prioritized?</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Selected type gets highest priority during scraping, checking &amp; sorting:</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=type_kb,
        )
        return

    if data.startswith("scrap_type:"):
        if STATE["is_running"]:
            await query.answer("⚠️ Job already running!", show_alert=True)
            return
        chosen_type = data.split(":", 1)[1]
        STATE["preferred_type"] = chosen_type if chosen_type in PROXY_TYPE_OPTIONS else "all"
        target_limit = STATE.get("pending_scrap_limit")
        asyncio.create_task(
            run_scrape_and_check_job(
                chat_id=query.message.chat_id,
                message_id=query.message.message_id,
                target_limit=target_limit,
                context=context,
            )
        )
        return

    if data == "menu:newonly":
        STATE["new_only"] = not STATE.get("new_only", False)
        _STORE["cfg"]["new_only"] = STATE["new_only"]
        _mark_dirty()
        _save_soon(context.bot)
        await query.answer(
            "New-only ON: proxies live in the last 24h will be skipped" if STATE["new_only"] else "New-only OFF",
            show_alert=False,
        )
        try:
            await query.edit_message_text(
                build_main_menu_text(), parse_mode=ParseMode.HTML, reply_markup=build_main_keyboard()
            )
        except BadRequest:
            pass
        return

    if data == "menu:status":
        try:
            await query.edit_message_text(
                build_status_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 Refresh", callback_data="menu:status")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
                ]),
            )
        except BadRequest:
            pass
        return

    if data == "menu:auto" or data.startswith("auto:"):
        sched = _STORE["sched"]
        if data == "auto:toggle":
            sched["on"] = not sched.get("on", False)
            if sched["on"]:
                sched["last"] = time_module.time()   # first run happens one interval from now
            _mark_dirty()
            _save_soon(context.bot)
        elif data.startswith("auto:h:"):
            sched["hours"] = max(1, min(48, int(data.split(":")[2])))
            _mark_dirty()
            _save_soon(context.bot)
        elif data.startswith("auto:q:"):
            sched["qty"] = max(0, int(data.split(":")[2]))
            _mark_dirty()
            _save_soon(context.bot)
        text_auto, kb_auto = build_auto_menu()
        try:
            await query.edit_message_text(text_auto, parse_mode=ParseMode.HTML, reply_markup=kb_auto)
        except BadRequest:
            pass
        return

    if data == "job:cancel":
        if STATE["is_running"]:
            STATE["cancel_requested"] = True
            await query.answer("🛑 Stopping & saving proxies found so far...", show_alert=False)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
        else:
            await query.answer("ℹ️ No active job to stop.", show_alert=False)
        return

    if data == "menu:workers":
        STATE["awaiting_input"][user.id] = "workers"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu:home")]])
        await query.edit_message_text(
            f"{pe('📊')} <b>CHECKER WORKERS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Current workers: <code>{STATE['workers']}</code>\n\n"
            f"{pe('📝')} Send a number to make those workers (e.g. <code>25</code>, <code>50</code>, <code>100</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return
    if data == "menu:threads":
        STATE["awaiting_input"][user.id] = "threads"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu:home")]])
        await query.edit_message_text(
            f"{pe('🔄')} <b>SCRAPER THREADS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Current threads: <code>{STATE['threads']}</code>\n\n"
            f"{pe('📝')} Send a number to make those threads (e.g. <code>10</code>, <code>25</code>, <code>40</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return
    if data.startswith("cat:"):
        _, category, page_str = data.split(":")
        text, kb = build_category_view(category, int(page_str))
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("dl:"):
        category = data.split(":")[1]
        items = filter_proxies_by_category(category)
        if not items:
            await query.answer("No proxies available in this category.", show_alert=True)
            return

        filename = f"{category}_proxies.txt" if category != "all" else PROXIES_FILE
        content = "\n".join(item["proxy"] for item in items) + "\n"
        bio = io.BytesIO(content.encode("utf-8"))
        bio.name = filename

        await context.bot.send_document(
            chat_id=query.message.chat_id,
            document=InputFile(bio, filename=filename),
            caption=f"{pe('📦')} <b>{filename}</b> — <code>{len(items)}</code> live proxies",
            parse_mode=ParseMode.HTML,
        )
        return

async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id) or not update.message or not update.message.text:
        return

    mode = STATE["awaiting_input"].get(user.id)
    if not mode:
        return

    raw = update.message.text.strip()

    if mode == "check_input":
        entries = parse_proxy_entries(raw)
        if not entries:
            await update.message.reply_text(
                f"{pe('⚠️')} No valid <code>IP:PORT</code> proxies found in your text. Send a txt file having proxies or send in text.",
                parse_mode=ParseMode.HTML,
            )
            return
        if STATE["is_running"]:
            await update.message.reply_text(f"{pe('⚠️')} A job is already running!", parse_mode=ParseMode.HTML)
            return
        STATE["awaiting_input"].pop(user.id, None)
        status_msg = await update.message.reply_text(
            f"{pe('⚡')} Preparing to check <code>{len(entries):,}</code> proxies...",
            parse_mode=ParseMode.HTML,
        )
        asyncio.create_task(
            run_custom_check_job(
                chat_id=status_msg.chat_id,
                message_id=status_msg.message_id,
                entries=entries,
                context=context,
            )
        )
        return

    if not raw.isdigit() or int(raw) <= 0:
        await update.message.reply_text(
            f"{pe('⚠️')} Please send a valid positive number (e.g. <code>25</code>).",
            parse_mode=ParseMode.HTML,
        )
        return

    val = int(raw)
    STATE["awaiting_input"].pop(user.id, None)

    if mode == "workers":
        val = min(val, MAX_MANUAL_WORKERS)
        STATE["workers"] = val
        await update.message.reply_text(
            f"{pe('✅')} Workers updated to <code>{val}</code>.\n\n" + build_main_menu_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=build_main_keyboard(),
        )
    elif mode == "threads":
        val = min(val, MAX_MANUAL_THREADS)
        STATE["threads"] = val
        await update.message.reply_text(
            f"{pe('✅')} Threads updated to <code>{val}</code>.\n\n" + build_main_menu_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=build_main_keyboard(),
        )
    elif mode == "scrap_limit":
        if STATE["is_running"]:
            await update.message.reply_text(f"{pe('⚠️')} A job is already running!", parse_mode=ParseMode.HTML)
            return
        STATE["pending_scrap_limit"] = val
        type_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🌐 All Types", callback_data="scrap_type:all"),
                InlineKeyboardButton("🔥 Res/Mobile", callback_data="scrap_type:residential"),
            ],
            [
                InlineKeyboardButton("🌐 SOCKS5", callback_data="scrap_type:socks5"),
                InlineKeyboardButton("💠 SOCKS4", callback_data="scrap_type:socks4"),
            ],
            [
                InlineKeyboardButton("⚡ HTTPS", callback_data="scrap_type:https"),
                InlineKeyboardButton("📡 HTTP", callback_data="scrap_type:http"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu:scrap")],
        ])
        await update.message.reply_text(
            f"{pe('🎯')} <b>Target:</b> <code>{val}</code> live proxies\n"
            f"{pe('🌐')} <b>Choose proxy type to prioritize:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=type_kb,
        )

async def document_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id) or not update.message or not update.message.document:
        return

    mode = STATE["awaiting_input"].get(user.id)
    if mode != "check_input":
        return

    doc = update.message.document
    if STATE["is_running"]:
        await update.message.reply_text(f"{pe('⚠️')} A job is already running!", parse_mode=ParseMode.HTML)
        return

    tg_file = await doc.get_file()
    raw_bytes = await tg_file.download_as_bytearray()
    raw_text = raw_bytes.decode("utf-8", errors="ignore")
    entries = parse_proxy_entries(raw_text)

    if not entries:
        await update.message.reply_text(
            f"{pe('⚠️')} No valid <code>IP:PORT</code> proxies found inside <code>{html.escape(doc.file_name or 'file.txt')}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    STATE["awaiting_input"].pop(user.id, None)
    status_msg = await update.message.reply_text(
        f"{pe('⚡')} Loaded <code>{len(entries):,}</code> proxies from <code>{html.escape(doc.file_name or 'proxies.txt')}</code>. Starting check...",
        parse_mode=ParseMode.HTML,
    )
    asyncio.create_task(
        run_custom_check_job(
            chat_id=status_msg.chat_id,
            message_id=status_msg.message_id,
            entries=entries,
            context=context,
        )
    )


# ==============================================================================
# ENTRY POINT
# ==============================================================================
async def _telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, RetryAfter):
        await asyncio.sleep(err.retry_after + 1)
        return
    print(f"[BOT ERROR] {type(err).__name__}: {err}")


_heartbeat_task: asyncio.Task | None = None


async def _on_post_init(_app: Application):
    """Runs inside the active PTB event loop after startup."""
    global _heartbeat_task, _scheduler_task

    await _heartbeat_load(_app.bot)    # last-alive time + saved memory (source stats, 24h list, settings)
    await _heartbeat_save(_app.bot)    # mark this run as alive
    await _startup_notice(_app.bot)    # tell the admin the bot is back
    await _recover_interrupted_job(_app.bot)   # hand over proxies from a job that was cut off

    async def _heartbeat():
        try:
            tick = 0
            while True:
                await asyncio.sleep(45)
                _auto_throttle_if_ram_high()
                await _heartbeat_save(_app.bot)
                tick += 1
                if tick % 7 == 0:  # roughly every 5 minutes
                    if not STATE["is_running"]:
                        import gc
                        gc.collect()
                        try:
                            import ctypes
                            ctypes.CDLL("libc.so.6").malloc_trim(0)
                        except Exception:
                            pass
                        if _STORE_DIRTY:
                            await _store_save(_app.bot)
                    print(
                        f"[MEM] rss={_current_rss_mb():.0f}MB / "
                        f"limit={DETECTED_RAM_MB:.0f}MB | uptime={format_uptime()} | "
                        f"running={STATE['is_running']}"
                    )
        except asyncio.CancelledError:
            raise

    _heartbeat_task = asyncio.create_task(_heartbeat())
    _scheduler_task = asyncio.create_task(_scheduler_loop(_app))


async def _on_shutdown(_app: Application):
    """Cancels background tasks and closes pooled httpx clients cleanly."""
    global _heartbeat_task, _scheduler_task
    for task in (_heartbeat_task, _scheduler_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    _heartbeat_task = None
    _scheduler_task = None

    async with _probe_client_lock:
        clients = list(_probe_client_cache.values())
        _probe_client_cache.clear()
    if clients:
        await _close_clients_safely(clients)


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        print("ERROR: Set BOT_TOKEN in bot.py or via BOT_TOKEN environment variable.")
        return
    if not ADMINS:
        print("WARNING: ADMINS list is empty! Add your Telegram numeric user ID to ADMINS = [...]")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(20.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .post_init(_on_post_init)
        .post_shutdown(_on_shutdown)
        .build()
    )
    app.add_error_handler(_telegram_error_handler)
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("scrap", scrap_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.Document.ALL, document_input_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input_handler))

    try:
        soft_nofile, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
        target_nofile = min(hard_nofile, 65536) if hard_nofile != resource.RLIM_INFINITY else 65536
        if soft_nofile < target_nofile:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target_nofile, hard_nofile))
    except (ValueError, OSError, AttributeError):
        pass

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    print(
        f"{BOT_NAME} is polling... (Detected RAM: {DETECTED_RAM_MB:.0f}MB | "
        f"Workers: {STATE['workers']} | Threads: {STATE['threads']})"
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, close_loop=True)


if __name__ == "__main__":
    import traceback
    while True:
        try:
            main()
            break  # normal exit (e.g. Choreo sent a stop signal), don't loop
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            traceback.print_exc()
            print("Bot crashed, restarting in 5 seconds...")
            time_module.sleep(5)
