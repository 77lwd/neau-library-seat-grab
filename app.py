"""阿蛋抢座助手 - 本地网页版

设计要点：
- 登录凭证直接从微信本地缓存解密，不需要抓包、证书、代理
- 当日实时捡漏（reserueSeat），已验证不需要验证码
- 全程本地运行，只与本机浏览器通信，不对外暴露端口

接口事实（已实测）：
- 端点      https://wechat.v2.traceint.com/index.php/graphql/
- 必需头    App-Version: 2.2.9
- 预约接口  reserueSeat（服务端把 reserve 拼错成 reserue，正确拼写会被拒）
- 退座接口  reserveCancle(sToken)
- 座位状态  seat_status: 1=空闲 2=已预约 3=已占用 4=暂离
"""

from __future__ import annotations

import asyncio  # noqa: E402
import base64
import ctypes
import hashlib
import http.client
import json
import os
import random
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

# --------------------------------------------------------- 控制台编码（防中文乱码）


def _setup_console() -> None:
    """把控制台和标准输出都压成 UTF-8，避免中文变问号或方块。"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_setup_console()

# ------------------------------------------------------- 依赖自检（首次自动安装）
# 放在第三方 import 之前：缺包时先补装，装完重启自己，避免直接崩在 ImportError。
_THIRD_PARTY = {
    "requests": "requests",
    "win32crypt": "pywin32",
    "cryptography": "cryptography",
    "websockets": "websockets",
}


def _ensure_deps() -> None:
    if getattr(sys, "frozen", False):  # 已打包成 exe，依赖内置，不用管
        return

    missing = []
    for mod, pkg in _THIRD_PARTY.items():
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if not missing:
        return

    print("\n  首次运行，先装一下依赖：" + " ".join(missing))
    print("  只有这一次，装完会自动继续…\n", flush=True)

    ok = False
    for cmd in (
        [sys.executable, "-m", "pip", "install", "--upgrade", *missing],
        [sys.executable, "-m", "pip", "install", "--user", "--upgrade", *missing],
    ):
        try:
            if subprocess.call(cmd) == 0:
                ok = True
                break
        except Exception:
            pass

    if not ok:
        print("\n  [!] 依赖没装上，请手动执行下面这行后重开：")
        print(f"      {sys.executable} -m pip install " + " ".join(missing) + "\n")
        input("  按回车退出…")
        sys.exit(1)

    os.execv(sys.executable, [sys.executable, *sys.argv])


_ensure_deps()

import requests  # noqa: E402
import win32crypt  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402


def _base_dir() -> Path:
    """可写目录：打包后是 exe 所在目录，源码运行时是脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _res_dir() -> Path:
    """只读资源目录：打包后资源被解到 _MEIPASS 临时目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", _base_dir()))
    return Path(__file__).resolve().parent


APP_DIR = _base_dir()
RES_DIR = _res_dir()
CAPTURED = APP_DIR / "captured"
WEB_DIR = RES_DIR / "web"
CONFIG_FILE = APP_DIR / "config.json"
PRESET_FILE = APP_DIR / "preset.json"  # 一键抢座用的目标预设
SCHEDULE_FILE = APP_DIR / "schedule.json"  # 定时任务存盘，断电重启后靠它续命
LOG_FILE = APP_DIR / "run.log"

PORT = int(os.environ.get("SEATGRAB_PORT") or 8765)
# 绑 127.0.0.1 时只有本机能用；绑 0.0.0.0 后同 Wi-Fi 的手机也能开。
# 注意：开着局域网访问就必须有访问码，否则同网段的人能直接调接口读凭证。
HOST = os.environ.get("SEATGRAB_HOST") or "127.0.0.1"
LAN_KEY = ""  # 非空 = 已开启局域网访问，非本机请求必须带这个码
LOCAL_TZ = timezone(timedelta(hours=8))
MAX_BODY_BYTES = 1 << 20  # 请求体上限 1 MB：我们的接口最大也就传几十个座位号

GQL_URL = "https://wechat.v2.traceint.com/index.php/graphql/"
BOOT_URL = "https://wechat.v2.traceint.com/index.php/reserve/index.html"
APP_VERSION = "2.2.9"

WEIXIN_PROFILES = [
    Path.home() / "AppData/Roaming/Tencent/xwechat/radium/web",
    Path.home() / "AppData/Roaming/Tencent/WeChat/radium/web",
]

BASE_HEADERS = {
    "Origin": "https://web.traceint.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/107.0.0.0 Safari/537.36 NetType/WIFI MicroMessenger/7.0.20.1781(0x6700143B) "
        "WindowsWechat(0x630a0d13) XWEB/11581 Flue"
    ),
    "Content-Type": "application/json",
    "Accept": "*/*",
    "Referer": "https://web.traceint.com/web/index.html",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "App-Version": APP_VERSION,
}

BINDING_PREFIX_LEN = 32  # Chromium 127+ 在明文前加的域名绑定哈希长度

# 出现这些字样就认为是登录失效，需要换一份凭证再试
AUTH_HINTS = ("登录", "token", "Token", "TOKEN", "auth", "Auth", "失效", "401")


def looks_like_auth_error(text: str) -> bool:
    return any(h in (text or "") for h in AUTH_HINTS)


# ------------------------------------------------------------ 明日预约
# 平台把「明日预约」放在独立模块 prereserve 下，接口与当日预约完全分开。
# 关键限制：getStep0 / getStep 在 H5 端一律返回「客户端程序版本太旧」，
# 所以这两步走不通；改为用排队 WebSocket 判断开放状态，再用 save 直接提交。
PRERESERVE_WS = "wss://wechat.v2.traceint.com/ws?ns=prereserve/queue"
PRERESERVE_NS = "prereserve/queue"

# 服务端说这些话，就是「还没到开放时间」或「功能被学校关了」
CLOSED_WORDS = ("关闭", "不能预约", "未开放", "暂未开放", "尚未")


def ws_headers(cookie: str) -> dict:
    return {
        "Cookie": cookie,
        "User-Agent": BASE_HEADERS["User-Agent"],
        "Origin": "https://web.traceint.com",
    }


def prereserve_closed(resp: dict) -> bool:
    """服务端这条回复是不是「现在不能约」。

    注意：功能关闭时服务端仍返回 data=0，而前端把 data==0 当成「排队成功」。
    所以必须先看 msg，否则会误以为排到队了。
    """
    if resp.get("_error"):
        return True  # 连不上，当没开放处理
    if resp.get("code"):
        return True
    msg = str(resp.get("msg") or "")
    return any(w in msg for w in CLOSED_WORDS)


def _today_hhmm(text: str) -> float:
    """把 "07:00" 解析成「今天那个时刻」的时间戳；解析不了返回 0。

    开抢时刻只认当天的钟点，跨天由调用方自己判断（比如已过点就算明天）。
    """
    try:
        parts = text.replace("：", ":").strip().split(":")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour < 24 and 0 <= minute < 60):
            return 0.0
    except Exception:
        return 0.0
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))


async def _probe_async(cookie: str, timeout: float) -> dict:
    import websockets

    async with websockets.connect(
        PRERESERVE_WS, additional_headers=ws_headers(cookie), open_timeout=10, close_timeout=3
    ) as ws:
        await ws.send(json.dumps({"ns": PRERESERVE_NS, "msg": ""}))
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        return json.loads(raw)


def prereserve_probe(cookie: str, timeout: float = 8.0) -> dict:
    """短连一次排队通道，问一句「现在能约吗」。"""
    try:
        return asyncio.run(_probe_async(cookie, timeout))
    except Exception as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


async def _queue_async(cookie: str, max_seconds: float, stop_event, on_report) -> dict:
    """保持长连接排队，直到轮到自己（data==0）或超时。"""
    import websockets

    deadline = time.time() + max_seconds
    async with websockets.connect(
        PRERESERVE_WS, additional_headers=ws_headers(cookie), open_timeout=10, close_timeout=3
    ) as ws:
        last_report = 0.0
        while time.time() < deadline and not stop_event.is_set():
            await ws.send(json.dumps({"ns": PRERESERVE_NS, "msg": ""}))
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=3)
            except asyncio.TimeoutError:
                continue
            # 服务端偶尔会推心跳/空帧，不是每一条都是 JSON。
            # 直接 json.loads 抛出去会把整个排队任务带走。
            try:
                d = json.loads(raw)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            if prereserve_closed(d):
                return {"ok": False, "closed": True, "reply": d}
            if d.get("data") == 0:
                return {"ok": True, "reply": d}
            if time.time() - last_report > 8:
                try:
                    on_report(int(d.get("data") or 0))
                except Exception:
                    pass
                last_report = time.time()
            await asyncio.sleep(1)
    return {"ok": False, "timeout": True}


def prereserve_queue(cookie: str, max_seconds: float = 180.0, stop_event=None, on_report=None) -> dict:
    if stop_event is None:
        stop_event = threading.Event()
    if on_report is None:
        on_report = lambda n: None
    try:
        return asyncio.run(_queue_async(cookie, max_seconds, stop_event, on_report))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- 日志


class Log:
    """线程安全的简易日志，同时写到内存（给界面）和文件。"""

    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._lines: list[dict] = []
        self._path = path
        self._seq = 0   # 单调递增，永不回退：内存裁剪时下标会整体左移，不能用下标当游标
        self._writes = 0  # 只用来每 N 条触发一次文件大小检查，见 add()

    def add(self, level: str, msg: str) -> None:
        with self._lock:
            self._seq += 1
            item = {
                "ts": datetime.now(LOCAL_TZ).strftime("%H:%M:%S"),
                "level": level,
                "msg": msg,
                "seq": self._seq,
            }
            self._lines.append(item)
            if len(self._lines) > 400:
                self._lines = self._lines[-300:]
            try:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{item['ts']}] {level} {msg}\n")
            except OSError:
                pass
            # 每 500 条查一次文件大小。以前 rotate_log 定义了却没人调用，
            # 8MB 上限等于不存在：日志按每 10 分钟一条算，挂机一个月也能到几十 MB，
            # 用户只会觉得「这破程序怎么占这么多地方」。
            self._writes += 1
            if self._writes % 500 == 0:
                rotate_log(self._path)
        print(f"[{item['ts']}] {level} {msg}", flush=True)

    def info(self, msg: str) -> None:
        self.add("INFO", msg)

    def warn(self, msg: str) -> None:
        self.add("WARN", msg)

    def error(self, msg: str) -> None:
        self.add("ERROR", msg)

    def snapshot(self, since: int = 0) -> list[dict]:
        """返回 seq 大于 since 的行。

        since 是日志序号，不是列表下标——以前按下标返回，
        内存一裁剪下标就整体前移，前端拿着旧下标再也取不到新行，界面看着像卡死。
        """
        with self._lock:
            if since <= 0:
                return list(self._lines)
            return [x for x in self._lines if x["seq"] > since]

    def count(self) -> int:
        """当前最大序号（给前端当游标用）。"""
        with self._lock:
            return self._seq


def rotate_log(path: Path, limit: int = 8 << 20) -> None:
    """日志超过 8MB 就改名存档。

    不处理的话，每秒一条日志、跑一两个月能涨到几百 MB，
    用户只会觉得「这破程序怎么占了半张硬盘」。
    """
    try:
        if path.exists() and path.stat().st_size > limit:
            os.replace(path, path.with_suffix(".log.old"))
    except OSError:
        pass


LOG = Log(LOG_FILE)


# ---------------------------------------------------------------- 凭证


@dataclass
class Credential:
    """一套登录凭证。"""

    cookie: str
    user_nick: str = ""
    student_no: str = ""
    school: str = ""
    user_id: int = 0
    jwt_expire: str = ""
    jwt_expire_ts: int = 0

    def to_dict(self) -> dict:
        return {
            "user_nick": self.user_nick,
            "student_no": self.student_no,
            "school": self.school,
            "user_id": self.user_id,
            "jwt_expire": self.jwt_expire,
            "jwt_expire_ts": self.jwt_expire_ts,
        }


def _master_key(root: Path) -> bytes | None:
    state = root / "Local State"
    if not state.exists():
        return None
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
        enc = base64.b64decode(data["os_crypt"]["encrypted_key"])
        if enc[:5] != b"DPAPI":
            return None
        return win32crypt.CryptUnprotectData(enc[5:], None, None, None, 0)[1]
    except Exception:
        return None


def _decrypt_value(enc: bytes, key: bytes) -> bytes:
    if enc[:3] in (b"v10", b"v11"):
        return AESGCM(key).decrypt(enc[3:15], enc[15:], None)
    if enc[:3] == b"v20":
        raise ValueError("v20 加密暂不支持")
    return win32crypt.CryptUnprotectData(enc, None, None, None, 0)[1]


# ---- 微信 4.x：读凭证要先释放 Cookies 库的独占锁 -------------------------
# 实测结论（2026-11-30，微信 4.2.0.13，用 Restart Manager 查实际占用）：
#   · Cookies 库的独占锁在 WeChatAppEx.exe（内嵌网页容器）手上，不在主进程
#   · 容器是 Weixin.exe 的子进程：关掉它 = 关掉微信里那个网页窗口，
#     聊天窗口和登录态毫发无损，微信需要时会自己重建容器
#   · 所以「读凭证」根本不需要退微信。2026-11-27 那次判断是错的 ——
#     当时微信没开网页，WeChatAppEx.exe 确实不存在，就误以为 4.x 把浏览器
#     收进了主进程，于是拿 taskkill /T 连坐整个微信。用户看到的就是
#     「点一下读取凭证，微信没了」。
#   · 退微信保留为最后兜底（容器杀不掉、或锁在别处时），不是首选路径。
CREATE_NO_WINDOW = 0x08000000
WEIXIN_NAMES = ("Weixin.exe", "WeChat.exe")  # 4.x / 3.x 主进程
WEBVIEW_NAME = "WeChatAppEx.exe"  # 3.x / 4.x 的内嵌网页容器


def _run_hidden(args: list[str], timeout: float = 15.0):
    """跑一条系统命令，不弹黑窗口。失败返回 None，由调用方判断。"""
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None


def weixin_exe() -> Path | None:
    """微信主程序在哪：先问注册表里的 weixin:// handler，再退回常见安装路径。"""
    try:
        import winreg

        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Software\Classes\weixin\shell\open\command"),
            (winreg.HKEY_CLASSES_ROOT, r"weixin\shell\open\command"),
            (winreg.HKEY_CURRENT_USER, r"Software\Classes\wechat\shell\open\command"),
            (winreg.HKEY_CLASSES_ROOT, r"wechat\shell\open\command"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    cmd = str(winreg.QueryValueEx(k, "")[0] or "").strip()
            except OSError:
                continue
            if not cmd:
                continue
            if cmd.startswith('"'):
                end = cmd.find('"', 1)
                path = cmd[1:end] if end > 0 else ""
            else:
                path = cmd.split(" ")[0]
            if path and Path(path).exists():
                return Path(path)
    except Exception:
        pass
    roots = [
        Path(os.environ.get("ProgramFiles") or r"C:\Program Files"),
        Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"),
    ]
    for root in roots:
        for sub in ("Tencent/Weixin/Weixin.exe", "Tencent/WeChat/WeChat.exe"):
            cand = root / sub
            if cand.exists():
                return cand
    return None


def _pids_of(names: tuple[str, ...]) -> list[tuple[int, str]]:
    """按进程名查 pid。一次 tasklist 拿全表，比逐个名字查省事。"""
    res = _run_hidden(["tasklist", "/FO", "CSV", "/NH"])
    out: list[tuple[int, str]] = []
    if res is None or res.returncode != 0:
        return out
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        cols = line.split('","')
        if len(cols) < 2:
            continue
        name = cols[0].strip('"')
        if name not in names:
            continue
        try:
            out.append((int(cols[1]), name))
        except ValueError:
            continue
    return out


def weixin_pids() -> list[tuple[int, str]]:
    """微信主进程。只认主进程 —— 网页容器活着不代表「微信在跑」。"""
    return _pids_of(WEIXIN_NAMES)


def webview_pids() -> list[tuple[int, str]]:
    """微信内嵌网页容器。Cookies 库的独占锁就在它们手上。"""
    return _pids_of((WEBVIEW_NAME,))


def _wait_weixin_gone(timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if not weixin_pids():
            return True
        time.sleep(0.3)
    return False


def _lock_holders(path: Path) -> list[int]:
    """问 Windows「谁独占着这个文件」，返回 pid 列表。查不到就返回空。

    借的是系统自带的 Restart Manager（rstrtmgr.dll）：不需要管理员权限，
    也不会真的去重启谁，只用它登记资源 + 取占用清单的能力。
    """
    try:
        from ctypes import wintypes

        class _FT(ctypes.Structure):
            _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

        class _Proc(ctypes.Structure):
            _fields_ = [("pid", wintypes.DWORD), ("start", _FT)]

        class _Info(ctypes.Structure):
            _fields_ = [
                ("proc", _Proc),
                ("app", wintypes.WCHAR * 256),
                ("svc", wintypes.WCHAR * 64),
                ("type", ctypes.c_int),
                ("status", wintypes.ULONG),
                ("session", wintypes.ULONG),
                ("restartable", wintypes.BOOL),
            ]

        rm = ctypes.WinDLL("rstrtmgr.dll")
        rm.RmStartSession.argtypes = [
            ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR
        ]
        rm.RmStartSession.restype = wintypes.DWORD
        rm.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
            wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
        ]
        rm.RmRegisterResources.restype = wintypes.DWORD
        rm.RmGetList.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(_Info), ctypes.POINTER(wintypes.DWORD),
        ]
        rm.RmGetList.restype = wintypes.DWORD
        rm.RmEndSession.argtypes = [wintypes.DWORD]
        rm.RmEndSession.restype = wintypes.DWORD

        key = ctypes.create_unicode_buffer(256)
        session = wintypes.DWORD()
        if rm.RmStartSession(ctypes.byref(session), 0, key) != 0:
            return []
        try:
            files = (wintypes.LPCWSTR * 1)(str(path))
            if rm.RmRegisterResources(session.value, 1, files, 0, None, 0, None) != 0:
                return []
            need = wintypes.UINT(0)
            count = wintypes.UINT(0)
            reason = wintypes.DWORD(0)
            rc = rm.RmGetList(
                session.value, ctypes.byref(need), ctypes.byref(count), None, ctypes.byref(reason)
            )
            if rc == 234 and need.value:  # ERROR_MORE_DATA：先问需要几条，再取
                arr = (_Info * need.value)()
                count = wintypes.UINT(need.value)
                rc = rm.RmGetList(
                    session.value, ctypes.byref(need), ctypes.byref(count), arr,
                    ctypes.byref(reason),
                )
                if rc != 0:
                    return []
                return [arr[i].proc.pid for i in range(count.value)]
            return []
        finally:
            rm.RmEndSession(session.value)
    except Exception:
        return []


def _cookie_lock_holders() -> list[int]:
    """把所有占着 Cookies 库的进程号找出来。"""
    pids: set[int] = set()
    for _, db in _collect_cookie_dbs():
        pids.update(_lock_holders(db))
    return sorted(pids)


def _wait_credential_readable(timeout: float) -> bool:
    """等「能真的读出凭证」为止。

    不能拿 cookie_db_locked() 当判据：它只要发现任意一个 profile 的库被锁
    就返回 True，用户同时开着公众号文章时，我们要的那个库早开了、别的库还锁着，
    会被误判成「没解锁」，一路滑到退微信。这里直接问「能不能读出凭证」。
    """
    end = time.time() + timeout
    while time.time() < end:
        cands, _ = _scan_cookie_dbs(_collect_cookie_dbs())
        if cands:
            return True
        time.sleep(0.25)
    return False


def _newest_db_readable() -> bool:
    """最新那个 profile 的库能不能打开。只 open 不复制，毫秒级。

    用它当「要不要关窗口」的前置判断：这时候刚刚完整扫描失败过一次
    （_copy_cookie_db 在锁住时会重试 80 次，一次 4 秒），再完整扫一遍
    等于白让用户多等十几秒。
    """
    dbs = _collect_cookie_dbs()
    if not dbs:
        return False
    dbs.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)
    try:
        with open(dbs[0][1], "rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    """进程还在不在（不重开 tasklist，毫秒级）。"""
    try:
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True


def _webview_window_pids() -> set[int]:
    """哪些进程手里有 Chromium 网页窗口（隐藏的也算）。"""
    out: set[int] = set()
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        def cb(hwnd, _l):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value.startswith("Chrome_WidgetWin"):
                out.add(pid.value)
            return True

        user32.EnumWindows(
            ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0
        )
    except Exception:
        pass
    return out


def _graceful_kill(
    pid: int, wait: float = 1.0, deadline: float | None = None
) -> None:
    """先发 WM_CLOSE 让容器自己退出，退不掉才强制结束。

    为什么不能一上来就 taskkill /F：网页每加载一次，服务端就在响应里
    下发一张新票，票先进 Chromium 的内存 cookie 库，要靠正常退出才刷盘。
    强杀等于把这趟签好的票一起烧掉 —— 用户明明打开过页面，助手却只能
    读到上一张已经过期的，然后一直说「等页面重新加载」。温和关闭是唯一
    能让新票落盘的动作。
    """
    # 这一步要花多久，必须由调用方给的 deadline 说了算。
    # 2026-12-01 的实测：函数体里两轮各等 wait 秒、最后再来一个
    # taskkill timeout=10，最坏能拖到 12 秒 —— 外层写着的「5 秒预算」
    # 完全是句空话，用户就在这十几秒里看着按钮转圈。
    def _budget(default: float) -> float:
        if deadline is None:
            return default
        return max(0.0, deadline - time.time())

    targets: list[tuple[int, int]] = []  # (hwnd, 所属线程)
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        WM_CLOSE = 0x0010

        def cb(hwnd, _l):
            owner = wintypes.DWORD()
            tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid:
                return True
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value.startswith("Chrome_WidgetWin"):
                targets.append((hwnd, tid))
            return True

        user32.EnumWindows(
            ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0
        )
        for hwnd, _tid in targets:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        LOG.info("已请网页容器 pid %d 正常退出（%d 个窗口）" % (pid, len(targets)))
    except Exception as exc:
        LOG.warn("发送关闭请求失败：%s" % exc)

    if not targets:
        # 手上一个网页窗口都没有（GPU / 渲染辅助进程），发关闭消息没人接。
        # 下面是两轮各等 1 秒再强杀 —— 实测这类进程白等 4 秒，一次读取
        # 光耗在这种空壳上就占掉三分之一预算。它不持有需要落盘的 cookie，
        # 直接结束即可。
        LOG.info("pid %d 没有网页窗口，直接结束" % pid)
        _run_hidden(
            ["taskkill", "/F", "/PID", str(pid)],
            timeout=max(1.0, min(8.0, _budget(8.0))),
        )
        return

    end = time.time() + _budget(wait)
    while time.time() < end:
        if not _pid_alive(pid):
            return
        time.sleep(0.2)

    # 只关窗口不退进程的话，cookie 仍然不会落盘 —— 再请它的消息循环收工，
    # 这一下几乎等同于用户点了关闭，Chromium 会走完整退出流程把内存刷到磁盘。
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        WM_QUIT = 0x0012
        for _hwnd, tid in targets:
            if tid:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        LOG.info("已请网页容器 pid %d 的消息循环退出" % pid)
    except Exception:
        pass

    end = time.time() + _budget(wait)
    while time.time() < end:
        if not _pid_alive(pid):
            return
        time.sleep(0.2)
    left = _budget(10.0)
    if left <= 0.4:
        # 预算已经用完，再开一个最多 10 秒的 taskkill 只会让用户继续干等。
        # 宁可如实说「没读到」，也不要拿他的时间换一次注定失败的强杀。
        LOG.warn("预算已尽，放弃强制结束 pid %d" % pid)
        return
    LOG.warn("容器没响应关闭请求，改为强制结束 pid %d" % pid)
    _run_hidden(
        ["taskkill", "/F", "/PID", str(pid)], timeout=max(1.0, min(10.0, left))
    )


def close_wechat_webview(
    wait_seconds: float = 2.0, force: bool = False, budget: float = 5.0
) -> tuple[bool, str]:
    """只关微信的网页容器，不动微信主进程。

    锁在 WeChatAppEx.exe 上，而它是 Weixin.exe 的子进程 —— 关掉它只是关掉
    微信里那个网页窗口，聊天窗口和登录态不受影响，微信会自己重建容器。
    这比退微信快 10 秒，也不会让用户以为工具把微信弄坏了。

    force=True：明知手上这张票服务端不认（过期 / access denied），也要关一次。
    因为新票是「页面加载时写进 Chromium 内存」的，不关容器就永远读不到。
    以前这里只看「库能不能读」，库能读就直接放弃关闭 —— 于是出现了最气人的
    那种情况：用户页面明明打开了、票也签了，助手却一直拿着上一张废票打转。
    """
    webview = {pid for pid, _ in webview_pids()}
    if not webview:
        return False, "微信没有开网页容器"
    if not force and _newest_db_readable():
        # 库本来就能读，问题不在占用（多半是没登录）。这时候去关窗口
        # 纯属误伤用户正在看的页面，直接说不关。
        return False, "凭证库本来就能读，不用关窗口"

    # 整件事必须在 budget 内干完，而且只关「一个」进程。
    # 2026-12-01 的用户日志是铁证：一次点击里它连关了 5 个容器
    # （pid 82124 → 94528 → 96928 → 整棵进程树），耗时 16 秒，
    # 最后仍然「凭证还是读不出来」。关得越多，用户被毁掉的页面越多，
    # 票却一张都没多出来 —— 纯破坏，零收益。
    end = time.time() + max(2.0, budget)

    def _left() -> float:
        return end - time.time()

    # 只挑「手里真有 Chromium 网页窗口」的那一个：只有这种进程退出时
    # 才可能把内存里的 cookie 刷到底盘，辅助进程（GPU / 渲染）关掉毫无用处。
    windowed = sorted(webview & _webview_window_pids())
    if not windowed:
        return False, "微信里没有开着的网页窗口"

    # 优先关正锁着凭证库的那个；定位不到就关第一个有窗口的。
    locked = set(_cookie_lock_holders())
    target = next((p for p in windowed if p in locked), windowed[0])

    _graceful_kill(target, wait=min(1.2, max(0.5, _left())), deadline=end)
    if _wait_credential_readable(max(0.5, min(wait_seconds, _left()))):
        return True, f"已让微信里那个网页窗口正常退出（pid {target}），微信没动"
    return False, "那个网页窗口关了，凭证还是读不出来"


def quit_weixin(wait_seconds: float = 15.0) -> tuple[bool, str]:
    """让微信退出，释放 Cookies 库的独占锁。

    先温和关（发关闭消息，微信自己会把 cookie 落盘），不行再强制结束。
    两条路都失败就如实返回，不要假装成功 —— 否则下一步读库只会报一句
    「文件被占用」，用户根本不知道该干什么。
    """
    if not weixin_pids():
        return True, "微信本来就没在运行"
    for name in WEIXIN_NAMES:
        _run_hidden(["taskkill", "/IM", name, "/T"], timeout=20)
    if _wait_weixin_gone(5.0):
        return True, "微信已退出"
    LOG.warn("微信没响应关闭请求（4.x 的关闭按钮只是收进托盘），改为强制结束")
    for name in WEIXIN_NAMES:
        _run_hidden(["taskkill", "/F", "/IM", name, "/T"], timeout=20)
    if _wait_weixin_gone(wait_seconds):
        return True, "微信已退出（强制）"
    return False, "微信没能退出，可能卡在更新或弹窗上。请右键托盘图标点「退出」，再重试。"


def launch_weixin(wait_seconds: float = 20.0) -> tuple[bool, str]:
    """把微信重新拉起来。读完凭证不拉回来，用户会以为工具把微信弄坏了。"""
    if weixin_pids():
        return True, "微信已经在运行"
    exe = weixin_exe()
    if exe is None:
        return False, "找不到微信主程序，请手动打开微信"

    # 见过两种失败：启动后进程没出现；出现了几十秒又自己退。所以不能"看到进程
    # 就报成功"，要确认它活过一小段。失败重试，最多三次。
    last = ""
    for attempt in range(3):
        try:
            # 必须走 Shell 启动（os.startfile），不要只用 Popen：Popen 的微信是
            # 我们的子进程，工具一关就跟着被回收。走 Shell 由资源管理器拉起，
            # 微信是独立进程，工具退出/被结束后它照样活着。
            os.startfile(str(exe))  # type: ignore[attr-defined]
        except Exception as exc:
            last = str(exc)
            try:
                subprocess.Popen([str(exe)], close_fds=True)
            except Exception as exc2:
                last = f"{exc} / {exc2}"
                continue

        end = time.time() + wait_seconds
        seen = False
        while time.time() < end:
            if weixin_pids():
                seen = True
                break
            time.sleep(0.5)
        if not seen:
            last = "启动后没出现在进程列表"
            continue

        # 存活确认：6 秒内没消失才算起来
        stable = time.time() + 6
        alive = True
        while time.time() < stable:
            if not weixin_pids():
                alive = False
                break
            time.sleep(0.5)
        if alive:
            return True, "微信已重新打开"
        last = "微信启动后又自己退出了"
        LOG.warn(f"启动微信第 {attempt + 1} 次失败：{last}，重试")
        time.sleep(2)

    return False, f"微信没能自动启动（{last}），请手动打开"


def _enum_weixin_windows() -> list[dict]:
    """微信各进程的全部顶层窗口（含隐藏的）。"""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    # weixin_pids() 返回的是 [(pid, name)]，这里必须转成纯 pid 集合再比。
    # 原来是 `if pid.value not in pids`——拿 int 去和 (int, str) 元组比，
    # 永远不相等，于是整个函数恒返回空列表（2026-11-28 修掉）。
    #
    # 2026-11-30 又发现第二层错：网页容器的窗口属于 WeChatAppEx.exe，
    # 而这里只放了 Weixin.exe 的 pid。实测顶层窗口里明明有
    # Chrome_WidgetWin_0 1280x781（hwnd 591194），却因为 pid 不在集合里
    # 被过滤掉，find_weixin_webview() 于是恒返回 None，reload_weixin_page()
    # 一次都没真正跑过。两个进程族都要算进来。
    pid_set = {p for p, _ in weixin_pids()} | {p for p, _ in webview_pids()}
    if not pid_set:
        return []
    out: list[dict] = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def collect(hwnd) -> None:
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        # 最小化（或被隐藏时留下的）窗口 GetWindowRect 会给出 0x0 / -32000，
        # 真正的尺寸在 GetWindowPlacement 的 rcNormalPosition 里。
        # 2026-12-03 实测：用户把座位图最小化去做别的事，所有窗口都变成 0x0，
        # find_weixin_webview 因此判「微信里没有开着的页面」，F5 一次都发不出去。
        if w < 200 or h < 150:
            try:
                class _WP(ctypes.Structure):
                    _fields_ = [
                        ("length", wintypes.UINT),
                        ("flags", wintypes.UINT),
                        ("showCmd", wintypes.UINT),
                        ("ptMinPosition", wintypes.POINT),
                        ("ptMaxPosition", wintypes.POINT),
                        ("rcNormalPosition", wintypes.RECT),
                    ]

                wp = _WP()
                wp.length = ctypes.sizeof(_WP)
                if user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
                    r = wp.rcNormalPosition
                    w, h = r.right - r.left, r.bottom - r.top
            except Exception:
                pass
        out.append(
            {
                "hwnd": hwnd,
                "title": buf.value,
                "cls": cls.value,
                "w": w,
                "h": h,
                "visible": bool(user32.IsWindowVisible(hwnd)),
                "iconic": bool(user32.IsIconic(hwnd)),
            }
        )

    def cb(hwnd, _l):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pid_set:
            return True
        collect(hwnd)
        # 子窗口也要收：微信 4.x 的网页容器挂在主窗口下面，不是顶层窗口。
        # 只枚举顶层的时候，用户明明开着的座位图一个都找不到（2026-12-03）。
        # 注意 GetWindowThreadProcessId 返回的是**线程 id**，pid 走第二个出参，
        # 别拿返回值去比（第一次就写成那样，子窗口一个都没收进来）。
        kid_pid = wintypes.DWORD()

        def child_cb(ch, _x):
            user32.GetWindowThreadProcessId(ch, ctypes.byref(kid_pid))
            # 子窗口的 pid 可能**不等于**外层窗口的 pid：微信的网页容器
            # （WeChatAppEx.exe）挂在 Qt 主窗口（Weixin.exe）下面。
            # 原来比的是 `kid_pid == pid`（外层那个），于是真正的网页容器
            # 一个都收不进来，find_weixin_webview 恒为 None。
            if kid_pid.value in pid_set:
                collect(ch)
            return True

        try:
            user32.EnumChildWindows(hwnd, proc(child_cb), 0)
        except Exception:
            pass
        return True

    user32.EnumWindows(proc(cb), 0)
    return out


def find_weixin_webview() -> dict | None:
    """微信内置浏览器（XWEB）正在显示的那个页面窗口。

    微信 4.x 的内核是 Chromium，窗口类 `Chrome_WidgetWin_0/1`。页面窗口
    经常处于隐藏态（用户切到聊天了），所以不要求 visible，只看尺寸。

    2026-11-30 实测更正：4.2 的网页容器窗口是**能枚举到**的，但它属于
    WeChatAppEx.exe 而不是 Weixin.exe。之前只按主进程 pid 过滤，把这个
    1280x781 的窗口整个漏掉了，才得出「4.2 找不到容器窗口」的错误结论。
    """
    UI_TITLES = {"微信", "Weixin", "WeChat"}
    cands = [
        w
        for w in _enum_weixin_windows()
        if w["cls"].startswith("Chrome_WidgetWin")
        and w["w"] > 400
        and w["h"] > 300
        # 不要再按标题排除「微信」了：微信 4.x 的网页容器**标题就叫「微信」**
        # （页面自己的 tab 名只在窗口里的小标签条上）。2026-12-03 14:02 用户
        # 把选座页摊在屏幕上截图给我看，程序还说「没有开着的页面」，就是因为
        # 这一条把唯一真正的候选排除了。聊天界面是 Qt 主窗口（Qt51514QWindowIcon），
        # 本来就不在 Chrome_WidgetWin 里，不需要靠标题区分。
    ]
    if not cands:
        return None
    # 优先选真的装了页面的那个：加载过内容的窗口一定有标题，空容器标题是空的。
    # 其次看「可见」和「没被最小化」—— 2026-12-03 用户把页面最小化后，
    # 旧逻辑只看尺寸，选中了一堆空容器里最大的那个，F5 发到了空气上。
    cands.sort(
        key=lambda w: (
            1 if (w.get("title") or "").strip() else 0,
            1 if w.get("visible") else 0,
            1 if not w.get("iconic") else 0,
            w["w"] * w["h"],
        ),
        reverse=True,
    )
    return cands[0]


_WEBVIEW_CACHE = {"at": 0.0, "val": False}


def _traceint_last_access() -> float:
    """图书馆域名的 cookie 最后一次被访问的时刻（unix 秒），读不到返回 0。

    这是判断「预约页还活着」唯一靠谱的信号：只要页面在跑，哪怕只是后台
    轮询，Chromium 都会更新 cookie 的 last_access。

    为什么不用「库被锁」：微信会预热一堆空容器，空容器同样会独占 cookie 库。
    2026-11-30 早上就栽在这上面 —— 同时躺着 7 个 title 为空的 1280x781 空壳，
    `cookie_db_locked()` 一直是 True，界面因此一直说「页面正开着」，可
    Authorization 的 last_access 还停在 11-29 21:38，页面其实早死了。

    用 immutable 打开：微信独占文件时普通只读会报 ERROR_SHARING_VIOLATION，
    但 immutable 走的是不带锁的快照读，实测能穿过。
    """
    best = 0.0
    for _, db in _collect_cookie_dbs():
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=2)
            row = con.execute(
                "select max(last_access_utc) from cookies where host_key like '%traceint%'"
            ).fetchone()
        except Exception:
            continue
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        if row and row[0]:
            # Chromium 时间：1601-01-01 起的微秒
            best = max(best, row[0] / 1e6 - 11644473600)
    return best


# 30 分钟内有过请求，就算页面还活着。原来写 3 分钟太紧：用户把页面停在
# 座位图上不动，3 分钟后就判成「页面没了」，界面开始劝他去点按钮。
PAGE_ALIVE_MIN = 30 * 60


def _locked_db_age() -> float:
    """被独占的那个 cookie 库多久没被写过了（秒）。没有库被锁就返回 inf。

    为什么不能只看 traceint cookie 的 last_access：库被微信独占时根本读不进去，
    那个函数只能拿到**别的未锁库**里的旧数据，于是页面明明在活动（库刚被写过），
    判定结果却是「页面没开」。
    而文件的 mtime 用 stat 就能拿到，不受 Windows 共享锁影响，是最可靠的活体信号。
    """
    now = time.time()
    for _, db in _collect_cookie_dbs():
        if not _db_is_locked(db):
            continue
        try:
            return max(0.0, now - db.stat().st_mtime)
        except OSError:
            return 0.0
    return float("inf")


def wechat_page_open() -> bool:
    """微信里那个预约页是不是真的活着（= 自动续期引擎在工作）。

    判据是「图书馆 cookie 最近有没有被访问」，不是「库有没有被锁」。
    微信预热的空容器也会锁库，只看锁会把「页面早死了」判成「页面开着」，
    于是界面一直劝用户「点按钮就行」，而用户点到手软也读不到新票。
    """
    now = time.time()
    if now - _WEBVIEW_CACHE["at"] < 5:
        return bool(_WEBVIEW_CACHE["val"])
    _WEBVIEW_CACHE["at"] = now
    alive = False
    try:
        # 最强的否定证据：页面容器活着时微信一定独占 cookie 库，反过来说
        # 「库没被独占」就等于「容器全没了」。这时候不管 cookie 的访问时间
        # 多新（可能只是几分钟前刚关页面），页面都已经不在。
        if not cookie_db_locked():
            alive = False
        else:
            # 库被独占 = 有容器活着。再看两种证据，判断里面是不是真页面：
            #   · 被锁的那个库最近被写过（stat 拿 mtime，不受共享锁影响，最可靠）
            #   · 或 traceint cookie 最近被访问过
            age = _locked_db_age()
            last = _traceint_last_access()
            if age <= PAGE_ALIVE_MIN or (last and now - last <= PAGE_ALIVE_MIN):
                alive = True
            else:
                # 库锁着但很久没写：多半是微信预热的空壳容器。
                # 只有容器带标题（真的渲染过内容）才认它活着。
                web = find_weixin_webview()
                alive = bool(web and (web.get("title") or "").strip())
    except Exception:
        alive = False
    _WEBVIEW_CACHE["val"] = alive
    return alive


def _force_foreground(hwnd) -> bool:
    """把某个窗口顶到前台，拿不到返回 False。

    2026-12-03 13:51 实测失败原因：后台进程调 SetForegroundWindow 直接返回 0
    （Windows 的前台锁：只有当前前台进程或刚收到用户输入的进程才能抢前台）。
    原来的兜底只挂了「当前前台线程」，不够。这里按从轻到重来一遍：

      1. 还原 + 显示窗口
      2. 轻敲一下 ALT —— 系统收到真实键盘事件后会松开前台锁（经典做法）
      3. 同时挂住「当前前台线程」和「目标窗口线程」，再 SetForegroundWindow
      4. 还不行就用未公开的 SwitchToThisWindow（对最小化窗口最有效）
    """
    user32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32

    # 目标可能是**子窗口**（微信 4.x 的网页容器挂在主窗口下面）。
    # 子窗口不能 SetForegroundWindow，必须先拿它的顶层祖先；
    # 而且 GetForegroundWindow() 永远不会等于子窗口本身，所以判成功
    # 只能拿 root 比 —— 旧代码直接比 hwnd，一遇到子窗口就恒返回 False，
    # 于是「没抢到前台焦点、刷新没发出去」，F5 一次都没发出去过。
    root = user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT

    if user32.IsIconic(root):
        user32.ShowWindow(root, 9)  # SW_RESTORE
    user32.ShowWindow(root, 5)  # SW_SHOW

    # ALT 轻敲：不走真实输入的话，前台锁一直不放行
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    time.sleep(0.08)

    tid_me = k32.GetCurrentThreadId()
    for _ in range(3):
        fg = user32.GetForegroundWindow()
        tid_fg = user32.GetWindowThreadProcessId(fg, None)
        tid_t = user32.GetWindowThreadProcessId(root, None)
        attached = []
        for a, b in ((tid_me, tid_fg), (tid_me, tid_t)):
            if a and b and a != b:
                if user32.AttachThreadInput(a, b, True):
                    attached.append((a, b))
        user32.BringWindowToTop(root)
        user32.SetForegroundWindow(root)
        # 键盘事件只会进「有焦点的那个控件」，所以前台是 root 还不够，
        # 得把焦点压到网页容器这个子窗口上（此时线程已 attach，可以跨进程 SetFocus）。
        if root != hwnd:
            user32.SetFocus(hwnd)
        for a, b in attached:
            user32.AttachThreadInput(a, b, False)
        if user32.GetForegroundWindow() == root:
            return True
        time.sleep(0.25)

    try:
        user32.SwitchToThisWindow(root, True)
        time.sleep(0.25)
        if user32.GetForegroundWindow() == root:
            return True
    except Exception:
        pass
    return False


def reload_weixin_page() -> tuple[bool, str]:
    """给微信里开着的那个页面发一次 F5，让它重新加载。

    为什么需要它：新凭证只在「微信里的图书馆页面被加载一次」时签发。工具
    没法让微信自己去加载（deeplink 微信收下但不渲染），但只要页面开着，它
    就是一个现成的窗口 —— 一次 F5 就够，比模拟「搜索→粘贴→点气泡」稳得多。

    Chromium 不吃 PostMessage 的按键，必须真按键，所以要先抢到前台焦点。
    """
    web = find_weixin_webview()
    if web is None:
        return False, "微信里现在没有开着的页面"

    user32 = ctypes.windll.user32
    hwnd = web["hwnd"]
    if not _force_foreground(hwnd):
        return False, "没抢到页面窗口的前台焦点，刷新没发出去"
    time.sleep(0.6)

    def key(vk: int, up: bool = False) -> None:
        user32.keybd_event(vk, 0, 2 if up else 0, 0)
        time.sleep(0.03)

    key(0x74)  # F5
    key(0x74, up=True)
    time.sleep(0.2)
    key(0x11)  # Ctrl+R 兜底，F5 偶尔被页面脚本拦
    key(0x52)
    key(0x52, up=True)
    key(0x11, up=True)
    LOG.info("已给微信里的页面发送刷新（F5 / Ctrl+R）")
    return True, "已发送刷新"


def weixin_url_schemes(url: str) -> list[str]:
    """把网页塞进微信内置浏览器的几种写法，按最可能生效排序。

    微信自己的 deeplink。Windows 上 weixin:// 的 handler 是 Weixin.exe "%1"，
    由客户端自己解析，所以同一个 scheme 有机会通用。
    """
    encoded = quote(url, safe="")
    return [
        f"weixin://dl/business/webview?url={encoded}",
        f"weixin://dl/businessWebview/link/?url={encoded}",
    ]


def open_url_in_weixin(url: str, scheme: int = 0) -> tuple[bool, str]:
    """让微信内置浏览器打开一个网页。成功返回 (True, 用了哪个 scheme)。

    必须走 Shell 协议处理器（os.startfile），不要 Popen 直接喂参数：
    实测 Popen 传参微信当没看见，走 handler 才会真的拉起网页容器。
    """
    variants = weixin_url_schemes(url)
    if not 0 <= scheme < len(variants):
        return False, "没有这个备选写法"
    uri = variants[scheme]
    label = uri.split("://", 1)[-1].split("?", 1)[0]
    try:
        os.startfile(uri)  # type: ignore[attr-defined]
    except Exception as exc:
        return False, f"{label} 唤起失败：{exc}"
    LOG.info(f"续期：已用 {label} 唤起微信")
    return True, label


def _db_is_locked(path: Path) -> bool:
    """这个库是不是被微信独占了。只 open 一次，几毫秒。"""
    try:
        with open(path, "rb") as fh:
            fh.read(1)
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _copy_cookie_db(src: Path) -> Path | None:
    """把被锁的 cookie 库复制到临时目录。

    每次用唯一的文件名：固定名字会让同时跑的两个实例互相覆盖，
    也可能读到上一次残留的半截库。

    重试次数压到 5：Windows 的共享锁是硬约束，微信不关容器就不会松手，
    重试 80 次（约 4.3 秒）和重试 5 次（约 0.2 秒）结果完全一样，
    但前者会让 probe 每 4 秒一次的轮询彻底堵死。
    """
    for _ in range(5):
        tmp: Path | None = None
        try:
            fd, name = tempfile.mkstemp(prefix="seatgrab_", suffix=".db")
            os.close(fd)
            tmp = Path(name)
            shutil.copy2(src, tmp)
            return tmp
        except OSError:
            # PermissionError 是 OSError 的子类，合并处理即可。
            # 失败时把 mkstemp 建出来的空壳删掉：原来不删，而 probe_login 每 4 秒
            # 就调一次这里，微信锁着库的时候一天能在临时目录堆下几万个 0 字节文件。
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            time.sleep(0.05)
    return None


def parse_jwt_expire(cookie: str) -> str:
    """从 cookie 里的 Authorization 解析 JWT 过期时间，用于提示用户何时需要重新登录。"""
    for pair in cookie.split("; "):
        if pair.startswith("Authorization="):
            token = pair[len("Authorization="):]
            try:
                payload_b64 = token.split(".")[1]
                payload_b64 += "=" * (-len(payload_b64) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                exp = _exp_to_sec(payload.get("expireAt"))
                if exp:
                    try:
                        return datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%m-%d %H:%M")
                    except (OSError, OverflowError, ValueError):
                        return ""
            except Exception:
                return ""
    return ""


def _exp_to_sec(exp) -> int:
    """expireAt 有时是秒、有时是毫秒。统一成秒，顺便挡掉荒谬值。

    2026-12-03 14:41 实测：一张毫秒制的票让 `datetime.fromtimestamp` 抛
    OSError，而异常发生在 HTTP 处理函数最外层 —— 连接被直接掐断，
    界面收到的就是「点了没反应」。所以这里必须先归一化。
    """
    try:
        val = int(exp or 0)
    except Exception:
        return 0
    if val > 10**11:  # 毫秒
        val //= 1000
    # 1970~2100 之外的一律当无效，避免再把时间函数喂崩
    if val < 0 or val > 4102444800:
        return 0
    return val


def jwt_expire_ts(cookie: str) -> int:
    """同上，但返回 Unix 时间戳（秒），方便前端算剩余分钟。失败返回 0。"""
    for pair in cookie.split("; "):
        if pair.startswith("Authorization="):
            token = pair[len("Authorization="):]
            try:
                payload_b64 = token.split(".")[1]
                payload_b64 += "=" * (-len(payload_b64) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                return _exp_to_sec(payload.get("expireAt"))
            except Exception:
                return 0
    return 0


def _collect_cookie_dbs() -> list[tuple[Path, Path]]:
    """所有微信 profile 下的 Cookies 库。微信每开一个网页容器就多一个 profile。"""
    out: list[tuple[Path, Path]] = []
    for root in WEIXIN_PROFILES:
        if not root.exists():
            continue
        for db in root.glob("profiles/*/Network/Cookies"):
            out.append((root, db))
    return out


def cookie_db_locked() -> bool:
    """凭证文件是不是被微信独占了（网页容器活着时就是这样）。

    只做一次 open，不复制不解密，可以高频调用。用来把「页面开着导致读不到」
    和「压根没登录」区分开 —— 前者只要退出微信就能读到，后者只能重新登录，
    两者的提示语完全不同，混在一起用户会被误导。
    """
    for _, db in _collect_cookie_dbs():
        try:
            with open(db, "rb") as fh:
                fh.read(1)
        except PermissionError:
            return True
        except OSError:
            continue
    return False


def _jwt_expire_from_token(token: str) -> int:
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload_b64)).get("expireAt") or 0)
    except Exception:
        return 0


def _join_cookies(kv: dict[str, str]) -> str:
    order = ["wechatSESS_ID", "Authorization", "FROM_CODE", "FROM_TYPE", "v"]
    parts = [f"{n}={kv[n]}" for n in order if n in kv]
    for n, val in kv.items():
        if n not in order and not n.startswith("Hm_"):
            parts.append(f"{n}={val}")
    return "; ".join(parts)


_CK_SQL = (
    "select host_key, name, encrypted_value from cookies "
    "where host_key like '%traceint%'"
)


def _scan_cookie_dbs(dbs: list[tuple[Path, Path]]) -> tuple[list[dict], list[str]]:
    """把每个库里 traceint 的 cookie 解密出来，返回候选列表和被跳过的原因。

    注意：只要求 Authorization。实测 4.2 的库里经常没有 wechatSESS_ID
    （JWT + FROM_CODE + FROM_TYPE 就够登录）。以前把 wechatSESS_ID 当必需项，
    结果把一份完全能用的新凭证当废库跳过、回退到旧 profile 的过期 token，
    用户看到的就是「明明登录了却说过期」。
    """
    cands: list[dict] = []
    notes: list[str] = []
    for root, db in dbs:
        label = db.parent.parent.name
        key = _master_key(root)
        if key is None:
            notes.append(f"{label}: 解不开（Local State 里没有主密钥）")
            continue
        # 被独占 = 读不到，一步到位跳过。
        # 实测（2026-11-30）：copy2 和 immutable 都会被 Windows 共享锁挡住，
        # 只有「关掉微信网页容器」才能解开。所以这里不做任何无谓尝试 ——
        # 原来盲试 80 次 copy2 要 4.3 秒，加上 immutable 的 2 秒超时，
        # 一次读库要 5.8 秒，而 probe 每 4 秒就要读一次，轮询直接被堵死。
        if _db_is_locked(db):
            notes.append(f"{label}: 文件被微信占用")
            continue
        tmp = _copy_cookie_db(db)
        rows: list | None = None
        if tmp is not None:
            conn = None
            try:
                conn = sqlite3.connect(str(tmp))
                rows = conn.execute(_CK_SQL).fetchall()
            except Exception as exc:
                notes.append(f"{label}: 读库失败（{exc}）")
            finally:
                # 先关连接再删文件：Windows 上文件还被 sqlite 持有时 unlink 会抛
                # PermissionError，而它在 finally 里，会把「这个库读不动」这种
                # 单个 profile 的可恢复问题，升级成整个 extract_cookie 直接崩掉。
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

        if rows is None:
            # 最后一条兜底：SQLite 的 immutable 快照读。
            #
            # 2026-11-30 实测（重要，别再想当然）：微信独占库的时候，
            # immutable **也打不开**，报 "unable to open database file"。
            # 因为 SQLite 打开文件这一步仍然要过 Windows 的共享锁，
            # immutable 只免掉了 SQLite 自己的文件锁，免不掉操作系统的。
            # 代码里早就写过这句结论（"共享标志、immutable、备份语义都绕不过"），
            # 后来又误以为 immutable 能穿过去 —— 实际不能。
            #
            # 所以这条路只在「库能打开但复制失败」的罕见情况下有用（比如磁盘满），
            # 真被独占时必然是走到下面的 notes 里。
            conn = None
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=2)
                rows = conn.execute(_CK_SQL).fetchall()
            except Exception:
                notes.append(f"{label}: 文件被微信占用")
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        if not rows:
            notes.append(f"{label}: 没有 traceint 的 cookie")
            continue

        kv: dict[str, str] = {}
        for host, name, enc in rows:
            try:
                raw = _decrypt_value(bytes(enc), key)
            except Exception:
                continue
            if len(raw) > BINDING_PREFIX_LEN:
                expected = hashlib.sha256(host.encode("utf-8")).digest()
                if raw[:BINDING_PREFIX_LEN] == expected:
                    raw = raw[BINDING_PREFIX_LEN:]
            try:
                kv[name] = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue

        if not kv.get("Authorization"):
            notes.append(f"{label}: 有 cookie 但没有 Authorization（没登录）")
            continue

        cands.append(
            {
                "cookie": _join_cookies(kv),
                "kv": kv,
                "exp": _jwt_expire_from_token(kv["Authorization"]),
                "profile": label,
                "mtime": db.stat().st_mtime,
            }
        )
    return cands, notes


def _visible_window_titles(pid: int) -> list[str]:
    """该进程下所有「可见且有标题」的窗口（顶层 + 子窗口）。

    只看顶层窗口是错的，2026-12-03 就栽在这上面：微信 4.x 的网页容器窗口
    是**微信主窗口的子窗口**（Chrome_WidgetWin_0 1199x1030，挂在 Qt 主窗口里）。
    那个进程（109336）顶层只有一个 0x0 的隐藏空壳，于是被判成「没有任何窗口
    的残留进程」被 taskkill —— 用户的座位图就是这么被清掉的，他还一直说
    「我没关过」。子窗口也要算。
    """
    if os.name != "nt":
        return []
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
    except Exception:
        return []
    out: list[str] = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def take(hwnd) -> None:
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value != pid:
            return
        if not user32.IsWindowVisible(hwnd):
            return
        # 「有标题」不能当条件：网页容器的标题由页面自己设，wx 的容器
        # 常常是空标题。旧逻辑把「可见但无标题」也当成「没有窗口」，
        # 于是照样 taskkill —— 2026-12-03 13:54–13:56 连着四次把用户的
        # 座位图连容器一起清掉，他还一直说「我没关过」。可见即算。
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            out.append("(无标题)")
            return
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        out.append(buf.value)

    def cb(hwnd, _l):
        take(hwnd)
        # 递归找子窗口：网页容器就是挂在主窗口下面的
        try:
            user32.EnumChildWindows(
                hwnd, proc(lambda ch, _x: (take(ch), True)[1]), None
            )
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(proc(cb), None)
    except Exception:
        return out
    return out


def _file_lock_holders(path: str) -> list[tuple[int, str]]:
    """谁锁着这个文件 —— Restart Manager 的权威答案（不是猜）。

    为什么必须这么查：微信把网页关掉之后，渲染进程 WeChatAppEx 并不会退出，
    句柄也不放。用户按提示把页面关了，库照样 PermissionError，看上去像
    「工具坏了」，实际是这些残留进程。

    2026-12-01 实测：用户关掉座位图后，10 个 WeChatAppEx 全在、可见窗口全为 0，
    其中一个独占 Cookies。用户自己关页面永远读不到 —— 锁根本不在页面上。
    """
    if os.name != "nt":
        return []

    try:
        from ctypes import wintypes
    except Exception:
        return []

    class _UNIQ(ctypes.Structure):
        _fields_ = [("dwProcessId", wintypes.DWORD),
                    ("ProcessStartTime", wintypes.FILETIME)]

    class _INFO(ctypes.Structure):
        _fields_ = [
            ("Process", _UNIQ),
            ("strAppName", wintypes.WCHAR * 256),
            ("strServiceShortName", wintypes.WCHAR * 64),
            ("ApplicationType", ctypes.c_int),
            ("AppStatus", wintypes.DWORD),
            ("TSSessionId", wintypes.DWORD),
            ("bRestartable", wintypes.BOOL),
        ]

    try:
        rm = ctypes.WinDLL("rstrtmgr")
        rm.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD),
                                      wintypes.DWORD, ctypes.c_wchar_p]
        rm.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT, ctypes.POINTER(ctypes.c_wchar_p),
            wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
        ]
        rm.RmGetList.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT), ctypes.POINTER(_INFO),
            ctypes.POINTER(wintypes.UINT),
        ]
        rm.RmEndSession.argtypes = [wintypes.DWORD]
    except Exception:
        return []

    handle = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(64)
    try:
        if rm.RmStartSession(ctypes.byref(handle), 0, key) != 0:
            return []
        files = (ctypes.c_wchar_p * 1)(path)
        if rm.RmRegisterResources(handle, 1, files, 0, None, 0, None) != 0:
            return []
        needed = wintypes.UINT(0)
        count = wintypes.UINT(0)
        reasons = wintypes.UINT(0)
        rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count), None,
                     ctypes.byref(reasons))
        if needed.value == 0:
            return []
        buf = (_INFO * needed.value)()
        count = wintypes.UINT(needed.value)
        if rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count), buf,
                        ctypes.byref(reasons)) != 0:
            return []
        return [(buf[i].Process.dwProcessId, buf[i].strAppName)
                for i in range(count.value)]
    except Exception:
        return []
    finally:
        try:
            rm.RmEndSession(handle)
        except Exception:
            pass


def release_stale_lock_holders(paths: list[str]) -> list[int]:
    """结束「锁着凭证库、但没有任何可见窗口」的残留进程，返回被结束的 pid。

    红线（不能越过）：只要那个进程还有一个可见窗口，就绝不碰它 ——
    那可能正是用户盯着的座位图。用户明确要求过助手不许关他的页面。

    这里动的是「窗口早关了、进程还在、句柄不放」的僵尸，
    用户屏幕上不会有任何变化，也不影响微信主进程。
    """
    killed: list[int] = []
    seen: set[int] = set()
    # 总闸：微信的网页进程里只要有一个**可见**窗口，这一轮一个进程都不许动。
    # 只看锁持有者自己的窗口不够稳 —— 页面可能挂在另一个 WeChatAppEx 上
    # （微信会把同一页切给不同渲染进程），锁却在第三个进程手里。
    # 不要求标题：容器常常是空标题，旧版因此把「亮在屏幕上的座位图」
    # 判成零窗口僵尸，直接 taskkill（12-03 13:54–13:56 连杀四次）。
    # 预热空壳是不可见的，不会误挡清理。
    try:
        for _pid, _nm in webview_pids():
            _t = _visible_window_titles(_pid)
            if _t:
                LOG.info(f"微信里有可见页面（{_nm} pid {_pid}：{_t[0][:24]}），"
                         "这一轮不做任何清理（宁可读不到）")
                return killed
    except Exception:
        pass
    for path in paths:
        for pid, app in _file_lock_holders(path):
            if pid in seen or pid <= 0:
                continue
            seen.add(pid)
            titles = _visible_window_titles(pid)
            if titles:
                # 有窗口 = 用户正在用这一页。宁可读不到，也不动。
                LOG.info(f"库被 {app}(pid {pid}) 占着，但它有窗口"
                         f"（{titles[0][:24]}），不动它")
                continue
            LOG.info(f"{app}(pid {pid}) 锁着凭证库且没有任何窗口，"
                     "判定为关页面后的残留进程，清理它")
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=6)
                killed.append(pid)
            except Exception as exc:
                LOG.warn(f"清理 pid {pid} 失败：{exc}")
    return killed


# ------------------------------------------------ 内存里的票（今天才找到的真源头）
# 2026-12-03 14:05 实测结论，这是整件事的根：
#   · 用户在微信里把选座页打开了（截图给我看），页面能查空座位；
#   · 磁盘上的 Authorization 却停在 12-02 17:43（昨天），怎么写都没变；
#   · 直接扫 WeChatAppEx 的内存，立刻找到 12-03 15:58 到期的**有效票**。
# 也就是说：微信把新票放在内存里，Chromium 的 cookie 落盘是延迟批量写，
# 页面刚签的票根本还没写进文件。所有「读磁盘 → 说票过期了」的判断都是在
# 读一张昨天的废纸，用户当然怎么点都进不去。
# 读同用户进程的内存不需要管理员，OpenProcess + ReadProcessMemory 就够。
_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_MEM_JWT_CACHE: dict = {"at": 0.0, "val": None}
_RELOAD_STATE: dict = {"at": 0.0}  # 上次让微信页面重载的时间，防止连着重载


def _jwt_exp_of(token: bytes) -> int:
    try:
        payload = token.split(b".")[1]
        payload += b"=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        for key in ("expireAt", "exp"):
            val = data.get(key)
            if val:
                val = int(val)
                return val // 1000 if val > 10**11 else val
    except Exception:
        return 0
    return 0


def _scan_process_jwt(pid: int, stop_after_valid: float = 0.0) -> list[tuple[int, bytes]]:
    """在某个进程的内存里找形如 JWT 的字符串，返回 (到期秒, token)。

    stop_after_valid > 0 时，一找到「到期时间晚于它」的票就立刻收工 ——
    全量扫一个进程要一两秒，而只要有一张能用的票就够了。
    """
    if os.name != "nt":
        return []
    k32 = ctypes.windll.kernel32

    class _MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", ctypes.wintypes.DWORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", ctypes.wintypes.DWORD),
            ("Protect", ctypes.wintypes.DWORD),
            ("Type", ctypes.wintypes.DWORD),
        ]

    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h:
        return []
    found: dict[bytes, int] = {}
    addr = 0
    mbi = _MBI()
    try:
        while k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                 ctypes.sizeof(mbi)):
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize or 0
            if size == 0:
                break
            if (
                mbi.State == 0x1000  # MEM_COMMIT
                and not (mbi.Protect & 0x100)  # PAGE_GUARD
                and (mbi.Protect & 0xFF) != 0x01  # PAGE_NOACCESS
                and size <= 256 * 1024 * 1024
            ):
                buf = ctypes.create_string_buffer(size)
                got = ctypes.c_size_t(0)
                if k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size,
                                         ctypes.byref(got)):
                    for m in _JWT_RE.finditer(buf.raw[: got.value]):
                        tok = m.group(0)
                        exp = _jwt_exp_of(tok)
                        if exp:
                            found[tok] = exp
                            if stop_after_valid and exp > stop_after_valid:
                                return [(exp, tok)]
            addr = base + size
    except Exception:
        pass
    finally:
        try:
            k32.CloseHandle(h)
        except Exception:
            pass
    return [(e, t) for t, e in found.items()]


def mem_jwt_best(min_ttl: float = 90.0) -> tuple[int, str] | None:
    """微信进程内存里最晚到期的那张票（还剩 min_ttl 秒以上才算）。"""
    now = time.time()
    if now - _MEM_JWT_CACHE["at"] < 3.0:
        return _MEM_JWT_CACHE["val"]
    best: tuple[int, bytes] | None = None
    pids = [p for p, _ in webview_pids()] + [p for p, _ in weixin_pids()]
    for pid in dict.fromkeys(pids):
        for exp, tok in _scan_process_jwt(pid, stop_after_valid=now + min_ttl):
            if exp > now + min_ttl and (best is None or exp > best[0]):
                best = (exp, tok)
        if best is not None:
            break
    _MEM_JWT_CACHE.update(at=now, val=best)
    if best:
        LOG.info(
            "微信内存里读到有效票（到期 "
            + datetime.fromtimestamp(best[0], LOCAL_TZ).strftime("%m-%d %H:%M")
            + "），磁盘上那份是旧的"
        )
    return best


# ---------------------------------------------------------------- 静态 cookie
# 服务端认的是「四件套」：Authorization(票) + FROM_CODE + FROM_TYPE + v。
# 2026-12-03 14:36 逐项实测：
#   只给 Authorization          -> {"error": "需要登录"}
#   Authorization + 其余三项     -> 成功（廖威达 / 东北农业大学）
# 所以票能变、这三项基本不变（同一台机器、同一个学校）。把它们缓存下来，
# 就再也不需要为了拿票去读那个被微信独占的库，也就再也不需要关用户的页面。
_STATIC_KEYS = ("FROM_CODE", "FROM_TYPE", "v", "SERVERID")
_STATIC_CACHE: dict = {"at": 0.0, "kv": {}}


def _parse_cookie_str(text: str) -> dict:
    kv: dict[str, str] = {}
    for part in (text or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k and v:
            kv[k] = v
    return kv


def static_cookie_parts() -> dict:
    """取出除 Authorization 之外的固定项（从上次成功读取的 cookie 里缓存）。"""
    now = time.time()
    if now - _STATIC_CACHE["at"] < 600 and _STATIC_CACHE["kv"]:
        return dict(_STATIC_CACHE["kv"])
    kv: dict[str, str] = {}
    try:
        saved = CAPTURED / "cookie_static.json"
        if saved.exists():
            got = json.loads(saved.read_text(encoding="utf-8"))
            if isinstance(got, dict) and got.get("FROM_CODE"):
                kv = {k: str(v) for k, v in got.items()}
    except Exception:
        kv = {}
    if kv:
        _STATIC_CACHE.update(at=now, kv=kv)
        return dict(kv)
    for name in ("cookie.txt", "cookie.keep2", "cookie.keep"):
        path = CAPTURED / name
        try:
            if not path.exists():
                continue
            got = _parse_cookie_str(path.read_text(encoding="utf-8-sig").strip())
        except Exception:
            continue
        if got.get("FROM_CODE"):
            kv = {k: v for k, v in got.items() if k != "Authorization"}
            break
    if kv:
        _STATIC_CACHE.update(at=now, kv=kv)
    return dict(kv)


def remember_static_parts(kv: dict) -> None:
    """读到新 cookie 时刷新缓存，下次换票不用再碰磁盘。"""
    keep = {k: v for k, v in kv.items() if k != "Authorization"}
    if not keep.get("FROM_CODE"):
        return
    _STATIC_CACHE.update(at=time.time(), kv=keep)
    try:
        CAPTURED.mkdir(parents=True, exist_ok=True)
        (CAPTURED / "cookie_static.json").write_text(
            json.dumps(keep, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


def mem_cookie(min_ttl: float = 90.0) -> tuple[str, dict] | None:
    """只用内存里的票 + 缓存的固定项拼出完整 cookie。

    这是「页面开着也要能进」的唯一通路：全程不打开 cookies 库，
    因此不会被微信的文件锁挡住，也不需要用户关掉正在看的页面。
    """
    mem = mem_jwt_best(min_ttl=min_ttl)
    if not mem:
        return None
    static = static_cookie_parts()
    if not static.get("FROM_CODE"):
        return None
    kv = dict(static)
    kv["Authorization"] = mem[1].decode("ascii", "ignore") if isinstance(mem[1], bytes) else str(mem[1])
    cookie = "; ".join(f"{k}={v}" for k, v in kv.items())
    return cookie, {
        "jwt_expire": datetime.fromtimestamp(mem[0], LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
        "jwt_expire_ts": mem[0],
        "items": sorted(kv.keys()),
        "profile": "内存",
    }


def close_wechat_page(wait: float = 9.0) -> bool:
    """把微信里那个网页页签收掉，好让内存里的新票落盘。
      · 页面开着时，cookies 库被 WeChatAppEx 独占，任何用户态读取都是
        ERROR_SHARING_VIOLATION（普通只读、`immutable=1`、复制全都不行）；
      · 新票只存在内存里，磁盘上那份还是昨天的；
      · 页签一关，微信把票刷进磁盘（实测 14:19:49 落盘），库随即松手。
    所以「收掉页签」是拿到票的唯一路径，不是可选动作。

    只给网页容器发 WM_CLOSE：微信主进程、聊天窗口都不动。关完再清一次
    「零窗口」的残留渲染进程（它们会攥着库不放），然后等库解锁。
    """
    w = find_weixin_webview()
    if not w:
        return False
    hwnd = w["hwnd"]
    try:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        LOG.info("已请求关掉微信里那个页签（微信不退出），等它把票写进磁盘…")
    except Exception as exc:
        LOG.warn(f"关页签失败：{exc}")
        return False

    paths = [str(p) for _, p in _collect_cookie_dbs()]
    end = time.time() + wait
    swept = False
    while time.time() < end:
        time.sleep(0.5)
        if not any(_db_is_locked(p) for p in paths):
            return True
        if not swept and time.time() > end - wait / 2:
            # 页签已经没了，但渲染进程还攥着句柄 —— 清一次（只清零窗口的）
            swept = True
            release_stale_lock_holders(paths)
    return not any(_db_is_locked(p) for p in paths)


def extract_cookie(
    force_unlock: bool = True, relaunch: bool = True, budget: float = 14.0
) -> tuple[str, dict]:
    """从微信本地缓存读取并解密登录凭证。

    返回 (cookie 字符串, 明细 dict)。失败抛 RuntimeError。

    force_unlock / relaunch 是历史参数，现在没有任何作用：这个函数只读磁盘，
    绝不关用户的窗口、绝不退微信。改回「关容器刷盘」之前请先看 2026-12-01 的
    记录 —— 那样做一次都没成功过，只会把用户正在看的座位图弄没。
    """
    # 第一条路（优先走这条）：内存里那张票 + 缓存的固定项拼出完整 cookie。
    # 全程不打开 cookies 库 → 不受微信独占锁影响 → 不需要关掉用户眼前的页面。
    # 2026-12-03 14:36 实测：内存票 + FROM_CODE/FROM_TYPE/v 直接登录成功。
    # 这里是「今天卡了十分钟」的根因修复点：以前必须先关页签等落盘，才能读库。
    fast = mem_cookie()
    if fast:
        return fast

    dbs = _collect_cookie_dbs()
    if not dbs:
        # 发给别人用时，这句报错就是唯一的线索，必须能照着排查
        looked = "\n".join(f"  · {p}" for p in WEIXIN_PROFILES)
        found_dir = any(p.exists() for p in WEIXIN_PROFILES)
        if found_dir:
            raise RuntimeError(
                "找到微信目录了，但里面没有浏览器缓存数据。\n"
                f"查过的位置：\n{looked}\n"
                "多半是还没在微信里打开过图书馆页面。\n"
                "请：打开电脑版微信 → 搜「东农小太阳pro」服务号 → 点进图书馆座位预约，\n"
                "看一眼座位图，然后回来点「从微信读取登录凭证」。"
            )
        raise RuntimeError(
            "这台电脑上没找到微信的浏览器数据。\n"
            f"查过的位置：\n{looked}\n"
            "请确认三件事：\n"
            "  1. 装的是「电脑版微信」（不是手机微信、也不是网页版微信）；\n"
            "  2. 这个微信打开过一次图书馆预约页面；\n"
            "  3. 微信装在了 C 盘默认位置。装在 D 盘或改过存储位置的，\n"
            "     把这个提示截图发给你朋友，让他把路径加进去。"
        )

    dbs.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)

    # 从这一刻开始计时：没凭证时这条路上曾经要转 80 秒（关容器三档兜底 + 退微信
    # + 重新拉起微信），用户看到的就是「点了获取凭证，卡在那里不动」。
    t_end = time.time() + max(4.0, budget)

    # 先不打扰微信：微信没在跑时（或 3.x 上）直接复制就能读到
    cands, notes = _scan_cookie_dbs(dbs)
    # 磁盘上没有一张能用的票 → 去内存里找。页面在微信里开着，票就一定在内存里；
    # 磁盘那份“过期”只是因为它压根还没落盘（见本段上面的实测记录）。
    if not cands or max(c["exp"] for c in cands) <= time.time():
        mem = mem_jwt_best()
        # 光有票不够：服务端还要 FROM_CODE/FROM_TYPE/v 才认人（2026-12-03 实测，
        # 只给 Authorization 会返回「需要登录」）。这几项不常变，库里读到就缓存。
        base0 = max(cands, key=lambda c: c["exp"]) if cands else None
        if mem and base0 is not None and (base0["kv"].get("FROM_CODE") or ""):
            kv0 = dict(base0["kv"])
            kv0["Authorization"] = mem[1].decode("ascii", "ignore")
            remember_static_parts(kv0)
            cands = list(cands) + [
                {
                    "cookie": "; ".join(f"{k}={v}" for k, v in kv0.items()),
                    "kv": kv0,
                    "exp": mem[0],
                    "profile": base0["profile"] + "·内存",
                }
            ]
            notes = []
        elif mem:
            LOG.info(
                "微信内存里有一张有效票（到期 "
                + datetime.fromtimestamp(mem[0], LOCAL_TZ).strftime("%m-%d %H:%M")
                + "），但缺固定项，只能等它落盘"
            )
    # 库能读、但里面全是过期票 —— 这才是最常见的那种「我明明打开了页面」。
    stale = bool(cands) and max(c["exp"] for c in cands) <= time.time()

    # 读不到、而且是被占用 —— 先别让用户去关页面。
    # 库里很可能是被「关页面后残留的渲染进程」独占的：这些进程没有任何窗口，
    # 清掉它们用户屏幕上不会有任何变化，票立刻就出来了。
    # 只有清完仍然读不到，才轮到人去动手（那才说明页面真的还开着）。
    if force_unlock and not cands and any("被微信占用" in n for n in notes):
        killed = release_stale_lock_holders([str(p) for _, p in dbs])
        if killed:
            time.sleep(0.15)  # 给系统一点时间真正释放句柄
            cands, notes = _scan_cookie_dbs(dbs)
            if cands:
                LOG.info(f"清掉残留进程 {killed} 后，凭证直接读到了")
    # 2026-12-01 20:53 用户原话：「打开了座位图然后点读取登录凭证，直接强行把我
    # 微信打开的座位图关闭」。这个动作到此彻底删除 —— 它是纯破坏、零收益：
    #
    #   · 页面开着时库被独占锁，连字节都读不出来（实测 PermissionError），
    #     关掉页面只是让用户丢掉正在看的东西，票并不会因此变出来；
    #   · 用户 run.log 里反复出现「网页窗口退了，凭证还是读不出来」，
    #     说明强杀容器会把内存里的票一起带走，越关越少；
    #   · 2026-12-02 17:44 实测反证了「必须用户自己关页面」这一条：
    #     座位图开着、清掉一批零窗口的 WeChatAppEx 之后，凭证立刻就读到了
    #     （19:43 那张）。锁在这些短命渲染进程上，不在用户看得见的那个窗口上。
    #
    # 所以：只读，且只清「没有任何窗口」的僵尸进程；绝不碰用户的可见窗口。
    # 需要人动手时的动作是「让页面重新加载」，从来不是「把页面关掉」。

    if not cands:
        # 「被占用」和「没登录」是两回事：前者关掉网页窗口就能读，后者只能重新登录。
        # 但对用户只该说一句人话 + 一个动作 —— 以前把 profile 的哈希目录名甩出来，
        # 看着像报错堆栈，没人看得懂。
        locked_n = sum(1 for n in notes if "被微信占用" in n)
        other_n = len(notes) - locked_n
        # 只要有任何一个库被占着，就说明微信里那个页面还开着 —— 这时候说
        # 「3 个库里没有记录、请去打开预约页」完全是误导：用户页面就在眼前。
        # 但收掉那一页的活只能用户自己干，助手不碰。
        if locked_n:
            # 2026-12-02 17:43 用户原话：「我截图的就是座位图，我就是按照正常
            # 进入的座位图」。他确实开着页面，而程序让他「点 × 关掉这一页」——
            # 这一步是错的：当时代码根本没走到「真的被可见窗口锁死」，
            # 锁在短命的渲染进程上（next 那次读就靠清僵尸进程成功了）。
            #
            # 所以这里先自己再撑一轮：渲染进程会一批批起落，清完又锁上很常见，
            # 多等半秒、再清一次，多半就通了。仍然不通才把话说给用户，而且
            # 给的动作是「让页面重新加载」，不是「关掉页面」。
            time.sleep(0.6)
            again = release_stale_lock_holders([str(p) for _, p in dbs])
            if again:
                LOG.info(f"再清一轮残留进程 {again}")
                cands, notes = _scan_cookie_dbs(dbs)
                if cands:
                    LOG.info("第二轮清理后读到了凭证")
            if not cands:
                # 这里原来会「自动收掉页签」（理由是票只在关页那一刻落盘）。
                # 2026-12-03 14:38 有了更好的路：重载页面后新票会出现在内存里，
                # 而内存取票不碰文件锁。所以「收页签」彻底删掉 —— 它只会让
                # 用户眼前的页面消失，这正是「我就开着没关过，你怎么给我弄没了」。
                #
                # 但重载不是万能：实测 14:41 重载后服务端没有重签（票还在有效期内
                # 时它不会换新），所以这里只给一次、且 20 秒内不重复，
                # 免得界面为了一个注定失败的尝试连等几十秒。
                if time.time() - _RELOAD_STATE["at"] > 20 and reload_weixin_page():
                    _RELOAD_STATE["at"] = time.time()
                    LOG.info("读不到新票，已让微信里那一页重新加载，等它签票…")
                    end = time.time() + 8
                    while time.time() < end:
                        time.sleep(0.5)
                        fast2 = mem_cookie()
                        if fast2:
                            LOG.info("页面重载后在内存里拿到了新票")
                            return fast2
            if not cands:
                raise RuntimeError(
                    "微信正锁着凭证库，内存里也还没有能用的新票。\n"
                    "你只需要做一个动作：在微信里重新进一次预约页 —— "
                    "东农小太阳 → 图书馆 → 座位预约，一直点到能看见座位图，"
                    "然后再点一次这个按钮（1 秒内就会读进去）。\n"
                    "页面不用关、微信也不用退。"
                )
        parts = []
        if locked_n:
            parts.append(f"{locked_n} 个凭证库被微信占着")
        if other_n:
            parts.append(f"{other_n} 个库里没有图书馆的登录记录")
        raise RuntimeError(
            "没读到凭证：" + ("；".join(parts) if parts else "微信缓存里没有图书馆的登录信息") + "。\n"
            "这张票只能由「预约页在微信里真正加载」那一刻签发，工具替你签不了。\n"
            "请：微信 → 东农小太阳 → 图书馆 → 座位预约 → 看到座位图 → 回来再点一次。"
        )

    # 多个 profile 都有凭证时取到期最晚的那个：微信会把旧 token 留在别的 profile 里
    best = max(cands, key=lambda c: c["exp"])
    # 把固定项记下来：下次票过期时直接用「内存票 + 这几项」登录，不必再碰磁盘、
    # 更不必为了解锁去关掉用户正看着的页面。
    remember_static_parts(best["kv"])
    exp = best["exp"]
    jwt_expire = (
        datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if exp else ""
    )
    # 这里只能说「文件读到了」。能不能登录要看票有没有过期 ——
    # 以前这句一律写「读取成功」，用户看见「成功」就以为登录好了，
    # 实际读到的是一张早就作废的旧票，白折腾一早上。
    if exp and exp > time.time():
        left = int((exp - time.time()) / 60)
        LOG.info(
            f"凭证读取成功（{len(best['kv'])} 项，来自 {best['profile']}，"
            f"还能用 {left} 分钟，到期 {jwt_expire}）"
        )
    else:
        LOG.warn(
            f"读到了凭证文件，但票在 {jwt_expire or '未知时间'} 就过期了 —— "
            "微信里那份登录状态是旧的，得重新打开一次预约页才会签发新票"
        )
    return best["cookie"], {
        "jwt_expire": jwt_expire,
        "jwt_expire_ts": exp,
        "items": sorted(best["kv"].keys()),
        "profile": best["profile"],
    }


def cookie_db_fingerprint() -> str:
    """所有微信 cookie 库的「指纹」（路径+修改时间+大小）。

    只做 stat，不打开文件，因此不受微信的文件锁影响。
    用来回答一个问题：微信到底有没有写新东西。
    """
    items: list[str] = []
    for root in WEIXIN_PROFILES:
        if not root.exists():
            continue
        for db in root.glob("profiles/*/Network/Cookies"):
            try:
                st = db.stat()
                items.append(f"{db.as_posix()}:{int(st.st_mtime)}:{st.st_size}")
            except Exception:
                pass
    return "|".join(sorted(items))


_PROBE_AT = 0.0  # 上次真读的时间，避免 4 秒一次把磁盘读爆
_LOGIN_JOB: "threading.Thread | None" = None
_LOGIN_JOB_AT = 0.0  # 这次读取是什么时候起的，用来识别「卡死的老线程」
_LOGIN_STATE: dict = {"at": 0.0, "ok": None, "msg": ""}


def login_with_retry(budget: float = 26.0, gap: float = 3.0) -> tuple[bool, str, int]:
    """读凭证 + 等新票，返回 (ok, msg, 重读次数)。

    2026-12-02 实测：用户在微信里打开预约页后立刻回来点按钮，服务端那一刻
    还没把新票写进磁盘（新票 11:25:50 才落盘，用户 11:25:13 就点了），
    于是读到前一晚的旧票，程序立刻判「过期」—— 用户看到的就是
    「我完全按步骤做了还是进不去」。真相是**只差十几秒**。

    所以不再一次定生死：预算内反复重读，微信一签发新票就登进去。
    """
    deadline = time.time() + budget
    ok, msg, tries = False, "", 0
    reload_done = False

    # 先看一眼微信里到底有没有页面。没有页面，后面重读多少次都必然失败 ——
    # 票只在「预约页加载那一刻」签发，页面不在就没有票。
    # 以前不判这一步：界面硬转 60 秒才吐一句含混的失败，用户说的
    # 「等了你十分钟还是进不去」就是这么来的。现在 1 秒内给真话。
    try:
        if find_weixin_webview() is None:
            fresh = False
            try:
                _, _meta0 = extract_cookie(force_unlock=False)
                fresh = int(_meta0.get("jwt_expire_ts") or 0) > time.time() + 60
            except Exception:
                fresh = False
            if not fresh:
                return False, (
                    "微信里现在**没有开着的预约页**，所以签不出新票。\n"
                    "这一步只能你来：微信 → 东农小太阳 → 图书馆 → 座位预约，"
                    "一直点到能看见座位图，然后回来点一次按钮。\n"
                    "页面打开后不用关、也不用你手动刷新，助手会自己让它重载续期。"
                ), 0
    except Exception:
        pass
    while True:
        tries += 1
        remain = deadline - time.time()
        if remain <= gap:
            break
        try:
            # 只有「库被独占、压根读不进来」时才允许清理残留渲染进程。
            # 2026-12-02 实测：用户在微信里正常进页面，14:18:51 新票已经写进磁盘，
            # 但那个渲染进程一直独占文件，程序从 14:19 到 14:21 每次读都撞锁，
            # 只能拿出上一次读到的旧票说「过期了」—— 用户看到的页面是好的，
            # 票也是好的，就是读不进来。所以撞锁时必须释放，不能只等。
            #
            # 释放函数只结束「可见窗口 0 个」的进程，用户正看着的页面碰不到，
            # 这条红线在 release_stale_lock_holders 里，不在这里放宽。
            blocked = ("被占用" in msg) or ("读不到" in msg) or ("独占" in msg)
            ok, msg = APP.refresh(
                use_disk_first=True,
                force_read=(tries == 1 or blocked or not msg),
                budget=min(8.0, remain),
            )
        except Exception as exc:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        if ok:
            break
        # 读到旧票 = 页面在，但这个页面不是「刚加载」的，所以没签新票。
        # 2026-12-03 13:47 就是这样：座位图明明摊在屏幕上，库里的票还是
        # 12-02 19:43 那张。原因是票只在页面 boot 那一刻签发 —— 用户在微信里
        # 「点进去看座位图」只是 SPA 内部跳转，不会重跑 boot，看着像进去了，
        # 其实一次都没重新授权。页面开着就等于手上有个现成窗口，按一次 F5
        # 让它重跑 boot 即可，不用退微信、不用关页面。
        if not reload_done and ("过期" in msg or "access denied" in msg):
            reload_done = True
            good, why = reload_weixin_page()
            if good:
                LOG.info("票是旧的，已让微信里那一页重新加载，等它重新签票…")
                # 重新加载要跑完授权 + 写盘，原来的 26 秒预算不够
                deadline = max(deadline, time.time() + 26)
            else:
                LOG.warn(f"想让那一页重新加载，但没成：{why}")
        if time.time() + gap >= deadline:
            break
        LOG.info(f"第 {tries} 次没拿到有效票，{gap:g} 秒后重读（微信可能刚签发，还在写盘）")
        time.sleep(gap)

    if not ok and tries > 1:
        msg = (
            f"{msg}\n"
            f"（已经自动重读了 {tries} 次、等了约 {int(budget)} 秒，还是没拿到有效票。"
            "下一步只有一个动作：在微信里点一下那个预约页让它重新加载一次"
            "（东农小太阳 → 图书馆 → 座位预约），看到座位图就回来再点一次按钮。"
            "页面不用关、微信也不用退 —— 关页面并不会让票变出来。）"
        )
    if not ok and reload_done:
        msg = (
            f"{msg}\n"
            "（助手已经替你让那一页重新加载过一次，服务端没有重签。"
            "2026-12-03 实测：页内刷新不会换新票，票只在从服务号菜单重新进页面"
            "那一刻签发。所以请走一次：东农小太阳 → 图书馆 → 座位预约，"
            "看到座位图后回来点按钮。页面和微信都不用关。）"
        )
    return ok, msg, tries


def probe_login() -> tuple[bool, str, bool]:
    """界面每几秒问一次「凭证来了吗」，用来免掉用户反复点按钮。

    返回 (ok, message, waiting)。waiting=True 表示「还没拿到新凭证，继续等」，
    界面不该报红。

    这里**只做零打扰读取**：微信开着网页时会独占 cookie 库，读不到就如实
    告诉用户「点关掉网页再读」，绝不自动退出用户正在用的微信。
    早期版本以为运行中也能复制，是那次恰好没有网页容器活着，不能当规律。
    """
    global _PROBE_AT
    now = time.time()

    # 后台那次「读取凭证」已经成功的话，这里一秒都不用再读盘 ——
    # 之前缺这一句，用户点了按钮、后台其实已经登录成功，界面还要等下一轮
    # probe 去啃被独占的库，啃不动就继续显示「正在读取」，看着就是卡死。
    cred = APP.credential
    if cred and cred.jwt_expire_ts > time.time() + 60:
        return True, f"已登录：{cred.user_nick}", False

    if now - _PROBE_AT < 4:
        return False, "正在读取微信凭证…", True
    _PROBE_AT = now

    # 后台那次读取如果已经失败，把原因交回去 —— 否则界面只会一直显示
    # 「正在等」，用户完全不知道是票过期、还是微信没开、还是链接没打开。
    st = _LOGIN_STATE
    if st["ok"] is False and now - st["at"] < 180 and st["msg"]:
        return False, st["msg"], False

    try:
        cookie, meta = extract_cookie(force_unlock=False)
    except RuntimeError as exc:
        # 以前这里在「库被独占」时返回 waiting=False，前端收到就把轮询停掉，
        # 于是形成死循环：页面开着 → 库被锁 → 读不到 → 停轮询，
        # 等用户真把页面打开、新票都签发了，界面也永远不再去读一次。
        # 现在读库有 immutable 兜底，真读不到就继续等，别停。
        first = str(exc).splitlines()[0]
        return False, f"还没读到新凭证（{first}），继续等…", True

    exp = int(meta.get("jwt_expire_ts") or 0)
    cur = APP.credential.jwt_expire_ts if APP.credential else 0

    # 过期的票绝不能拿去请求。以前这里不判过期：库里那张 11-29 的废票
    # 因为 exp > cur（cur 是 0）一样会被采纳，然后走完整的 refresh →
    # check_login，4 秒一轮、连打 15 分钟，白白把接口打出风控。
    if exp and exp <= time.time():
        dead = datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%m-%d %H:%M")
        return False, f"微信里那张票 {dead} 就过期了，等页面重新加载签发新的", True

    if exp > cur:
        ok, msg = APP.refresh(use_disk_first=False, force_read=False)
        return ok, msg, not ok
    left = datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%m-%d %H:%M") if exp else ""
    return False, f"微信里还是 {left} 那份旧凭证，得让预约页重新加载一次才会换新的", True


# ------------------------------------------------ 换一份新凭证（不用半夜起床）
# 已实测的事实，别再按旧结论改：
#   · JWT 由服务端签发，有效期 2 小时；改时间戳 = 伪造签名，无效
#   · 新 JWT 只在「微信里重新加载一次图书馆页面」时签发，接口本身不续期
#   · 授权地址 scope=snsapi_userinfo；微信会记住授权，但不是每次都静默
#   · 微信 4.2 只在网页容器活着时才独占 cookie 库（2026-11-28 实测）：
#       没有网页窗口 → 别的进程能直接复制，读库零打扰
#       页面开着 → 文件被独占，任何用户态读取都是 ERROR_SHARING_VIOLATION
#     （共享标志、immutable、备份语义都绕不过，Windows 的共享锁是硬约束）
#   · 而「页面开着」恰恰是凭证最新的时刻。所以续期不需要再让微信加载页面，
#     只要「关掉网页容器 → 读库」就能拿到那份新凭证，约 2 秒，微信不用退。
#   · weixin:// deeplink 让微信加载授权页：微信收下了，但从不渲染，
#     且会让 4.2 掉线（crashinfo 时间戳吻合），默认关闭。
#
# 于是续期是一条三级阶梯，越往后越打扰用户：
#   1. 无副作用重读（页面自己续过就白拿了）
#   2. 关掉微信网页容器读一次（锁在 WeChatAppEx.exe 上，主进程不动，它会自己重建）
#   3. deeplink 触发加载（实验开关，默认 off）

OAUTH_BOOT = "https://wechat.v2.traceint.com/index.php/index/boot"
RENEW_LEAD_MIN = float(os.environ.get("SEATGRAB_RENEW_LEAD_MIN") or 45)
RENEW_TRIGGER = (os.environ.get("SEATGRAB_RENEW_TRIGGER") or "off").strip().lower()
RENEW_AUTO = os.environ.get("SEATGRAB_RENEW_AUTO", "1") != "0"

_RENEW_LOCK = threading.Lock()
RENEW: dict = {"running": False, "ok": None, "msg": "", "at": 0.0, "exp": 0}


def fetch_oauth_url() -> str:
    """问服务端要一条新的微信授权地址（boot 会 303 到 open.weixin.qq.com）。"""
    resp = requests.get(
        OAUTH_BOOT,
        headers={"User-Agent": BASE_HEADERS["User-Agent"]},
        allow_redirects=False,
        timeout=15,
    )
    loc = resp.headers.get("Location") or ""
    if not loc.startswith("https://open.weixin.qq.com/connect/oauth2/authorize"):
        raise RuntimeError(f"服务端没有给出授权地址（HTTP {resp.status_code}）")
    return loc


def renew_via_wechat(before_exp: int = 0, need_until: float = 0) -> tuple[bool, str]:
    """换一份新凭证。成功返回 (True, 说明)，失败返回 (False, 卡在哪一步)。

    need_until：定时开抢时传开抢时刻。这时判断标准不是「比原来晚」，而是
    「能撑到那一刻」—— 页面每两小时自己续一次，06:50 读到的往往就是原来
    那份（只是被页面续过），要求「更晚」会把成功误判成失败、白白叫人起床。

    三级阶梯，越往后越打扰用户。2026-11-28 实测出来的关键点：
    微信只在网页容器活着时才独占 cookie 库，而那时库里的凭证恰恰是最新的，
    所以「退出微信 → 读库 → 重新拉起」本身就是一次可靠的读取，
    不需要先把微信骗去加载一次页面。
    """
    if not _RENEW_LOCK.acquire(blocking=False):
        return False, "已经在续期了，等这次跑完"
    RENEW.update(running=True, ok=None, msg="")
    RENEW["at"] = time.time()
    try:
        old_exp = max(
            int(before_exp or 0),
            int(APP.credential.jwt_expire_ts) if APP.credential else 0,
        )

        def _judge(exp: int) -> bool:
            """这份凭证算不算能用。

            手动续期（用户点按钮）：必须比原来晚，否则等于没续。
            定时开抢（need_until 有值）：只要撑到开抢那一刻就行 —— 页面在
            自己续期，读到「原来那份但已经被续过」是正常结果。
            """
            now = time.time()
            if exp <= now + 5 * 60:
                return False  # 连 5 分钟都撑不住，怎么都不算成
            if need_until:
                return exp > need_until
            return exp > old_exp

        def _adopt(cookie: str, exp: int, why: str) -> tuple[bool, str]:
            APP.save_cookie(cookie)
            ok, msg = APP.refresh(use_disk_first=True, force_read=False)
            exp_s = datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%m-%d %H:%M")
            if not ok:
                return False, f"读到凭证（到期 {exp_s}），但登录校验失败：{msg}"
            LOG.info(f"凭证就绪：{why}，可用到 {exp_s}")
            return True, f"凭证就绪（{why}），可用到 {exp_s}"

        # 第 1 级：零打扰重读。用户睡前把页面留着，微信可能已经自己续过了。
        try:
            cookie, meta = extract_cookie(force_unlock=False)
        except RuntimeError as exc:
            LOG.info(f"续期：直接读库没读到（{str(exc).splitlines()[0]}）")
        else:
            exp = int(meta.get("jwt_expire_ts") or 0)
            if _judge(exp):
                return _adopt(cookie, exp, "微信自己已经续过了")

        # 页面压根不在了就别折腾微信：新票只在「页面加载」那一刻签发，
        # 退微信、重开微信、给空容器发 F5 都签不出来，只会白打扰用户一次。
        if not cookie_db_locked():
            return False, (
                "微信里没有开着的预约页，签不出新凭证。\n"
                "请在电脑微信里打开一次图书馆预约页（能看到座位图那一页），"
                "工具会自动读到新凭证，不用点按钮。"
            )

        # 第 2 级：微信里有开着的页面 → 刷它一下。
        # 这是唯一不需要用户动手的「触发加载」手段：新凭证只在页面被加载时签发，
        # 而页面一旦加载，接口返回 40001，前端就会自己跳回微信授权页。
        # 只在凭证真的撑不住时做，否则 F5 只是白刷一次（页面会直接用旧凭证）。
        if old_exp < time.time() + 10 * 60:
            web = find_weixin_webview()
            if web is not None:
                LOG.info(
                    f"续期：微信里有个 {web['w']}x{web['h']} 的页面，刷新它让页面重走授权"
                )
                ok2, msg2 = reload_weixin_page()
                if ok2:
                    time.sleep(10)  # 页面加载 + OAuth 往返，留够时间
                    LOG.info("续期：页面已刷新，接着读库")
                else:
                    LOG.warn(f"续期：刷新页面没成功（{msg2}）")

        # 第 3 级：什么都不关，再读一次库。
        # 2026-12-01 用户原话「打开了座位图然后点读取登录凭证，直接强行把我微信
        # 打开的座位图关闭」。所以这里不关容器、不退微信：页面开着时库被独占，
        # 读不到就是读不到；关掉页面既签不出新票，还让用户丢掉正在看的东西。
        # extract_cookie 内部已改成纯只读，force_unlock 只是保留的历史参数。
        if not weixin_pids():
            LOG.info("续期：微信没在运行，先打开它")
            ok, msg = launch_weixin()
            if not ok:
                return False, msg
            time.sleep(5)
        LOG.info("续期：再读一次库（不关你的页面、不动微信）")
        try:
            cookie, meta = extract_cookie(force_unlock=True, relaunch=True)
        except RuntimeError as exc:
            return False, str(exc)
        exp = int(meta.get("jwt_expire_ts") or 0)
        if _judge(exp):
            return _adopt(cookie, exp, "关掉网页容器读到了新的")

        got = (
            datetime.fromtimestamp(exp, LOCAL_TZ).strftime("%m-%d %H:%M")
            if exp
            else "读不到"
        )
        if RENEW_TRIGGER != "deeplink":
            return False, (
                f"库里最新那份凭证到期时间是 {got}，没有更新的。\n"
                "说明微信里这份登录状态自己已经过期了，而工具没法替你让微信加载页面。\n"
                "需要你在电脑微信里点开一次图书馆预约页面（看到座位图就行），"
                "然后点「从微信读取登录凭证」。"
            )

        # 第 3 级（实验开关）：让微信自己加载授权页。实测微信收下 deeplink
        # 却不渲染，还会掉线，默认关闭。
        try:
            url = fetch_oauth_url()
        except Exception as exc:
            return False, f"拿不到微信授权地址：{exc}"
        last_note = ""
        for scheme in range(len(weixin_url_schemes(url))):
            ok, how = open_url_in_weixin(url, scheme)
            if not ok:
                last_note = how
                continue
            LOG.info(f"续期：已让微信打开授权页面（{how}），等 OAuth 走完…")
            deadline = time.time() + 20
            while time.time() < deadline:
                time.sleep(3)
                try:
                    cookie, meta = extract_cookie(force_unlock=False)
                except RuntimeError:
                    continue
                exp2 = int(meta.get("jwt_expire_ts") or 0)
                if exp2 > old_exp:
                    return _adopt(cookie, exp2, f"微信加载授权页（{how}）")
            last_note = f"{how} 打开了，但没签发新凭证"
        return False, f"没能让微信自己刷新凭证（{last_note or '唤起失败'}）。"
    except Exception as exc:
        LOG.error(f"续期异常：{exc}")
        return False, f"续期出错：{exc}"
    finally:
        RENEW["running"] = False
        RENEW["at"] = time.time()
        _RENEW_LOCK.release()


class TokenGuard:
    """盯着 JWT 剩余时间：到 30 分钟推送提醒，到 45 分钟先自己续一次。

    只在「有定时任务 / 明日守候在跑」时才自动续期 —— 否则大白天地把用户微信
    关一下再打开，纯属添乱。用户自己坐在电脑前的时候，点一下按钮就行。
    """

    WARN_MIN = 30.0
    URGENT_MIN = 10.0

    def __init__(self, app_ref) -> None:
        self._app = app_ref
        self._warned: set[tuple[int, float]] = set()
        self._renew_tried: set[int] = set()
        self._last_log = 0.0
        self._last_exp = 0
        self._last_recheck = 0.0
        # 第一次发现「票已经过期」的时刻。用它给微信页面留一个自愈窗口：
        # 页面自己重新走完授权需要几秒到几十秒，太早关容器就白杀了。
        self._expired_at: float | None = None

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="token-guard").start()

    def _loop(self) -> None:
        while True:
            time.sleep(30)
            try:
                self._tick()
            except Exception as exc:
                LOG.warn(f"凭证看护异常：{exc}")

    def _need_watch(self) -> bool:
        if not RENEW_AUTO:
            return False
        if self._app.scheduler.state.active:
            return True
        pre = getattr(self._app, "prereserve", None)
        if pre is not None and pre.state.running:
            return True
        # 没有定时任务，但微信里的网页容器正开着 —— 里面很可能就压着一张新票，
        # 帮他读出来，别让票白白过期还得他手动救。
        return cookie_db_locked()

    def _tick(self) -> None:
        cred = self._app.credential
        if cred is None or cred.jwt_expire_ts <= 0:
            return
        now = time.time()
        left = (cred.jwt_expire_ts - now) / 60.0
        key = cred.jwt_expire_ts
        exp_s = datetime.fromtimestamp(key, LOCAL_TZ).strftime("%m-%d %H:%M")

        # 每 10 分钟记一笔账：第二天回看日志就知道页面到底有没有自己续
        if now - self._last_log >= 600:
            self._last_log = now
            LOG.info(f"凭证到期 {exp_s}（还剩 {left:.0f} 分钟）")
        if self._last_exp and key > self._last_exp:
            old_s = datetime.fromtimestamp(self._last_exp, LOCAL_TZ).strftime("%m-%d %H:%M")
            LOG.info(f"凭证自己续上了：{old_s} → {exp_s}")
            # 换到新票就说明页面已经自愈，自愈窗口作废，下一轮从头算。
            self._expired_at = None
        self._last_exp = key

        # 快到期/已过期时每 5 分钟低频重读一次库：用户把页面留在微信里的话，
        # 页面会自己走一次授权，这里就能立刻接住，而不是等到 6:50 才发现。
        if left <= 5 and now - self._last_recheck >= 300:
            self._last_recheck = now
            # 这里绝不许退出微信：用户正开着页面等它自己续，退了就永远续不上
            ok, msg = self._app.refresh(use_disk_first=False, force_read=False)
            if ok:
                fresh = self._app.credential
                if fresh is not None and fresh.jwt_expire_ts > key:
                    new_s = datetime.fromtimestamp(fresh.jwt_expire_ts, LOCAL_TZ).strftime(
                        "%m-%d %H:%M"
                    )
                    LOG.info(f"凭证自己续上了：{exp_s} → {new_s}（页面重新授权起了作用）")
                    return

        for mark in (self.WARN_MIN, self.URGENT_MIN):
            if left <= mark and (key, mark) not in self._warned:
                self._warned.add((key, mark))
                # 凭证类提醒一律不发微信。推送额度一天只有 5 次，必须留给
                # 「抢到了 / 抢失败了」这种真正需要人立刻知道的事；
                # 凭证还剩多久、要不要续，助手界面上一直写着，烧额度纯属浪费。
                if mark == self.WARN_MIN:
                    LOG.warn(f"凭证还有 {left:.0f} 分钟到期（{exp_s}）—— 只在界面提示，不推送")
                else:
                    LOG.error(f"凭证只剩 {left:.0f} 分钟，仍未续上 —— 只在界面提示，不推送")

        if left > RENEW_LEAD_MIN or key in self._renew_tried:
            return
        if not self._need_watch():
            return

        # —— 页面开着的时候到底该干什么 ——
        #
        # 事实（2026-11-30 实测，别再推翻）：
        #   · 票只在「微信里预约页加载」那一刻由服务端签发，工具自己签不出来
        #   · 页面容器活着时微信会独占 Cookies 库，copy2 / SQLite immutable /
        #     备份语义全被 Windows 共享锁挡住，谁读都是 ERROR_SHARING_VIOLATION
        #   · 反过来说，「库被独占」本身就是票在里面、而且往往是最新的证据
        #
        # 于是只剩两个选择：
        #   A. 什么都不做 —— 票就在里面但读不到，2 小时后白白过期，用户还得手动救
        #   B. 关掉那个网页容器（微信主进程不动，它自己会重建），立刻读库
        #
        # 选 B。用户真正在用的是助手界面，微信里那个网页只是「签票引擎」，
        # 引擎被关掉他根本看不见；而票过期是实打实的损失。
        # 唯一例外：库很久没被写过（空壳容器），关了也签不出票，别动它。
        if cookie_db_locked():
            # 票还没过期时**绝对不能**关容器：前端这时直接用手里那张票，
            # 不会重新走 OAuth，库里根本不存在更新的票 ——
            # 2026-11-30 实测：票剩 33 分钟时关掉容器，读回来还是同一张，
            # 而页面被关掉后再也签不出新票，等于把唯一的签票入口毁了。
            # 旧代码写的是 `left > 5`，意味着票剩 5 分钟就会动手 ——
            # 那不是"抢在过期前救一次"，是"亲手把页面拆了再读一张马上作废的票"。
            if left > 0:
                return

            # 票已经过期。页面里的前端一旦发出下一个请求就会撞 40001、
            # 跳授权页、签下新票 —— 这需要几秒到几十秒。先给它一个自愈窗口，
            # 别在它还没反应过来的那一刻就把页面杀掉。
            if self._expired_at is None:
                self._expired_at = now
                LOG.info(
                    f"凭证已于 {exp_s} 过期，先给微信页面 90 秒自己重新授权一次"
                )
                return
            if now - self._expired_at < 90:
                return

            # 自愈窗口到期了。先看库到底有没有被重新写过：
            #   · mtime 变新 → 页面真的走完了 OAuth，新票就在里面，关容器读它，成功
            #   · mtime 还是老的 → 页面没动（静止的页面不会自己发起请求），
            #     这时候关掉容器只会读到同一张过期票，还把签票入口毁了。
            #     宁可留着页面等用户碰一下，也绝不主动杀它。
            fresh_sec = _locked_db_age()
            if fresh_sec == float("inf") or fresh_sec > 180:
                if (key, "stale") not in self._warned:
                    self._warned.add((key, "stale"))
                    LOG.warn(
                        f"凭证已过期，微信页面 {fresh_sec / 60:.0f} 分钟没动静、没自愈，"
                        "不动它（关掉也读不到新票，只会毁掉签票入口）。"
                        "界面会提示「点一下微信里的预约页」，不推送。"
                    )
                return
            if (key, "closed") not in self._warned:
                self._warned.add((key, "closed"))
                LOG.info(
                    f"凭证已过期，页面自己续出了新票（库 {fresh_sec:.0f} 秒前刚写过）"
                    "—— 关掉网页容器读一次，微信不退"
                )
                ok, msg = renew_via_wechat(key)
                RENEW.update(ok=ok, msg=msg)
                if ok:
                    LOG.info(f"自动续期成功：{msg}（不推送，省额度）")
                else:
                    LOG.warn(f"自动续期失败：{msg}（不推送，界面会提示）")
            return

        # 票还早、微信里也没有开着的页面 —— 什么都别做。
        # 这个窗口期里既没有新票可读，推送也只会打扰人。
        if left > 10:
            return

        self._renew_tried.add(key)
        LOG.info(f"凭证还剩 {left:.0f} 分钟，开始自动续期（定时任务在等）")
        ok, msg = renew_via_wechat(key)
        RENEW.update(ok=ok, msg=msg)
        if not ok:
            LOG.warn(f"自动续期失败：{msg}（不推送，界面会提示）")


# ---------------------------------------------------------------- 客户端


@dataclass
class Seat:
    key: str
    name: str
    status: int
    x: int = 0
    y: int = 0


def seat_sort_key(seat: Seat) -> tuple:
    """座位排序用：纯数字按数值排，其它按字典序排在后面。

    直接按字符串排会把 231 排在 9 前面（"2" < "9"），
    抢座本身不看顺序，但「每轮取前几个」会因此老是取到同一批大号座位。
    """
    name = (seat.name or "").strip()
    if name.isdigit():
        return (0, int(name), "")
    return (1, 0, name)


# ---------------------------------------------------------------- 请求参数清洗
# 这些都是给本地 HTTP 接口用的。任何一个坏值（字符串、负数、NaN、超长列表）
# 都不该让请求线程抛异常整条挂掉——崩一次用户就以为程序死了。

SEAT_NO_MAX_LEN = 6       # 座位号最长。全校最大的馆也就几百座，6 位足够；
                          # 收到 6 位能把 21213131 这种一眼假的挡在后端，不只靠前端。
SEATS_MAX_COUNT = 20      # 手动指定座位最多几个，再多也没意义，纯属误操作
IDS_MAX_COUNT = 30        # 一次最多几个自习室


def safe_int_list(raw, limit: int = IDS_MAX_COUNT) -> list[int]:
    """把 ID 列表转成正整数列表，坏值丢掉而不是抛错。"""
    if not isinstance(raw, (list, tuple)):
        raw = [raw] if raw is not None else []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        try:
            val = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        # 去重：同一个自习室重复传会让引擎每轮多查一遍，白白多打接口
        if val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
        if len(out) >= limit:
            break
    return out


def safe_num(raw, default: float, lo: float, hi: float) -> float:
    """数字参数：坏值用默认值，结果压到 [lo, hi]。NaN 也当坏值。"""
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val != val or val in (float("inf"), float("-inf")):  # NaN / 无穷
        return default
    return max(lo, min(hi, val))


def clean_seats(raw) -> tuple[list[str], str]:
    """清洗手动指定的座位号，返回 (座位号列表, 错误信息)。

    规则故意宽松——平台有些馆的座位号带字母或短横线，卡太死会误伤正常号码；
    但「21213131」这种一眼假的（超长、含怪字符）必须挡住，
    否则它会被当成目标座位一路带到抢座引擎里，每轮都去要一个不存在的号。
    """
    if not isinstance(raw, (list, tuple)):
        raw = [raw] if raw is not None else []
    out: list[str] = []
    seen: set[str] = set()
    bad = 0
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        # 注意 str.isalnum() 对中文也返回 True，必须再加 isascii()，
        # 否则「三楼」这种会被当成合法座位号放过去。
        ok = (
            1 <= len(text) <= SEAT_NO_MAX_LEN
            and text[0].isascii()
            and text[0].isalnum()
            and all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in text)
        )
        if not ok:
            bad += 1
            continue
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= SEATS_MAX_COUNT:
            break
    if bad and not out:
        return [], f"座位号看着不对：只能是数字或字母，最多 {SEAT_NO_MAX_LEN} 位"
    return out, ""


# ---------------------------------------------------------------- 选座偏好
# 学校把每个自习室当成一个独立「lib」，自带楼层（lib_floor）、名字和座位数。
# 所以「优先喜欢的楼层」和「小房间/大房间」本质上都是给自习室排序 + 过滤，
# 不需要改座位图那一层。

PREFS_DEFAULT_SMALL = 40  # 小房间默认上限：≤ 40 座


def normalize_prefs(raw: dict | None) -> dict:
    """把前端传来的偏好收拾干净，坏值一律退回默认。"""
    p = raw if isinstance(raw, dict) else {}   # 传数组/字符串进来时别把 .get 打崩
    floors = []
    for item in p.get("floors") or []:
        text = str(item).strip()[:20]
        if text and text not in floors:
            floors.append(text)
        if len(floors) >= 20:
            break
    size = str(p.get("size") or "any").strip()
    if size not in ("any", "small", "big"):
        size = "any"
    try:
        small_max = int(float(p.get("small_max") or PREFS_DEFAULT_SMALL))
    except (TypeError, ValueError):
        small_max = PREFS_DEFAULT_SMALL
    small_max = max(5, min(small_max, 500))
    return {
        "floors": floors,
        "floor_strict": bool(p.get("floor_strict")),
        "size": size,
        # 只对 small/big 有意义；any 时忽略，避免界面上残留的勾选把人坑了
        "size_strict": bool(p.get("size_strict")) and size in ("small", "big"),
        "small_max": small_max,
    }


def prefs_active(p: dict) -> bool:
    return bool(p.get("floors")) or p.get("size") in ("small", "big")


def room_kind(total: int, small_max: int) -> str:
    """small / big / unknown。座位数为 0 说明服务端没给，别猜。"""
    if total <= 0:
        return "unknown"
    return "small" if total <= small_max else "big"


CORRIDOR_WORDS = ("走廊", "过道")


def is_corridor(lib: dict) -> bool:
    """走廊 / 过道自习区：人来人往、没插座，永远排最后。

    只认名字里的关键词，不依赖楼层或编号格式。
    """
    name = str(lib.get("name") or "")
    return any(word in name for word in CORRIDOR_WORDS)


def prefs_label(p: dict) -> str:
    """给日志和界面看的一句话。"""
    bits = []
    if p.get("floors"):
        bits.append(("只去 " if p.get("floor_strict") else "优先 ") + "/".join(p["floors"]))
    if p.get("size") == "small":
        bits.append(("只看 " if p.get("size_strict") else "优先 ") + f"小房间（≤{p['small_max']}座）")
    elif p.get("size") == "big":
        bits.append(("只看 " if p.get("size_strict") else "优先 ") + f"大房间（>{p['small_max']}座）")
    return "；".join(bits) if bits else "不限"


def rank_libs(libs: list[dict], raw_prefs: dict | None) -> tuple[list[dict], list[dict]]:
    """按偏好排序 + 过滤自习室。返回 (保留的, 被严格条件排除的)。

    排序键：是不是走廊自习区 -> 楼层是否符合偏好 -> 房间大小是否符合偏好
    -> 同类里更大/更小的在前。走廊自习区排在所有房间之后，连偏好也压不过它；
    最后用原始下标兜底，保证结果稳定（同样的输入永远同样的顺序）。
    """
    p = normalize_prefs(raw_prefs)
    floors = set(p["floors"])
    size = p["size"]
    strict_size = p["size_strict"]

    kept: list[tuple] = []
    dropped: list[dict] = []
    for idx, lib in enumerate(libs):
        try:
            total = int(lib.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        floor = str(lib.get("floor") or "")
        kind = room_kind(total, p["small_max"])

        if floors and p["floor_strict"] and floor not in floors:
            dropped.append(lib)
            continue
        if strict_size and kind != size:
            # 座位数未知的房间在「只看」模式下也排除：宁可少抢，也不违背用户明确要求
            dropped.append(lib)
            continue

        corridor_rank = 1 if is_corridor(lib) else 0
        floor_rank = 0 if (not floors or floor in floors) else 1
        if size == "any":
            size_rank = 0
        elif kind == size:
            size_rank = 0
        elif kind == "unknown":
            size_rank = 1
        else:
            size_rank = 2

        if size == "big":
            size_tie = -total  # 大房间偏好：越大越靠前
        elif size == "small":
            size_tie = total if total > 0 else 10**6  # 小房间偏好：越小越靠前
        else:
            size_tie = 0

        kept.append((corridor_rank, floor_rank, size_rank, size_tie, idx, lib))

    kept.sort(key=lambda row: row[:5])
    return [row[5] for row in kept], dropped


def lib_brief(lib: dict) -> str:
    total = int(lib.get("total") or 0)
    tail = f"（{total}座）" if total > 0 else ""
    floor = str(lib.get("floor") or "").strip()
    name = str(lib.get("name") or "").strip()
    # 平台有些房间名字本身就带楼层（「五楼走廊自习区」「毓园三楼教工餐厅自习室」），别再拼一遍
    if floor and floor not in name:
        name = floor + name
    return f"{name}{tail}"


def order_note(prefs: dict, ordered: list[dict], dropped: list[dict]) -> str:
    """开抢前写进日志/界面的那句话，三处调用共用，免得说法跑偏。

    没设偏好、也没有走廊自习区要压的时候返回空串——别给用户看「不限 → 顺序」这种废话。
    """
    detail = " → ".join(lib_brief(lib) for lib in ordered[:8])
    if len(ordered) > 8:
        detail += f" 等 {len(ordered)} 个"
    corridor = any(is_corridor(lib) for lib in ordered)
    if prefs_active(prefs):
        note = f"{prefs_label(prefs)} → 顺序：{detail}"
        if dropped:
            note += f"；已排除 {len(dropped)} 个不合条件的"
    elif corridor:
        note = f"顺序：{detail}"
    else:
        return ""
    if corridor:
        note += "；走廊自习区排最后"
    return note


@dataclass
class GrabState:
    running: bool = False
    success: bool = False
    seat_name: str = ""
    lib_name: str = ""
    rounds: int = 0
    found: int = 0
    attempts: int = 0
    message: str = ""
    started_at: float = 0.0
    stop_reason: str = ""
    order: str = ""  # 偏好生效后的尝试顺序（给界面显示，避免用户不知道到底抢哪）


class TraceintClient:
    """GraphQL 客户端。"""

    def __init__(self, cookie: str) -> None:
        self.cookie = cookie
        self.session = requests.Session()
        self.session.headers.update(BASE_HEADERS)
        for pair in cookie.split("; "):
            if "=" in pair:
                name, _, value = pair.partition("=")
                self.session.cookies.set(name, value, domain=".traceint.com")
        self._booted = False

    def _gql(self, op: str, query: str, variables: dict | None = None) -> dict:
        if not self._booted:
            try:
                self.session.get(BOOT_URL, timeout=15, allow_redirects=False)
            except requests.RequestException:
                pass
            self._booted = True
        resp = self.session.post(
            GQL_URL,
            json={"operationName": op, "query": query, "variables": variables or {}},
            timeout=20,
        )
        return resp.json()

    def check_login(self) -> tuple[bool, dict]:
        query = """query index {
 userAuth { currentUser { user_id user_nick user_student_no sch { sch_id sch_name } } }
}"""
        try:
            data = self._gql("index", query)
        except Exception as exc:
            return False, {"error": f"网络异常: {exc}"}
        if not isinstance(data, dict):
            return False, {"error": "服务端返回格式异常"}
        if "errors" in data:
            msgs = [str(e.get("msg")) for e in data["errors"]]
            return False, {"error": " / ".join(msgs)[:120]}
        user = (((data.get("data") or {}).get("userAuth") or {}).get("currentUser")) or {}
        if not user:
            return False, {"error": "返回空用户"}
        return True, {
            "user_nick": user.get("user_nick") or "",
            "student_no": user.get("user_student_no") or "",
            "school": ((user.get("sch") or {}).get("sch_name")) or "",
            "user_id": user.get("user_id") or 0,
        }

    def get_reservation(self) -> dict | None:
        query = """query index {
 userAuth { reserve { reserve { token status lib_id lib_name seat_name date } getSToken } }
}"""
        data = self._gql("index", query)
        if "errors" in data:
            return None
        return (((data.get("data") or {}).get("userAuth") or {}).get("reserve") or {})

    def list_libs(self) -> list[dict]:
        query = """query libLayout($libId: Int, $libType: Int) {
 userAuth { reserve { libs(libType: $libType, libId: $libId) {
   lib_id lib_floor lib_name is_open
   lib_layout { seats_total seats_booking seats_used } } } }
}"""
        data = self._gql("libLayout", query, {"libId": None, "libType": None})
        libs = (((data.get("data") or {}).get("userAuth") or {}).get("reserve") or {}).get("libs") or []
        out = []
        for lib in libs:
            layout = lib.get("lib_layout") or {}
            total = layout.get("seats_total") or 0
            booking = layout.get("seats_booking") or 0
            used = layout.get("seats_used") or 0
            is_open = bool(lib.get("is_open"))
            out.append(
                {
                    "lib_id": lib.get("lib_id"),
                    "floor": lib.get("lib_floor") or "",
                    "name": lib.get("lib_name") or "",
                    "is_open": is_open,
                    # 未开放的场馆不报空位数，避免误导
                    "free": max(total - booking - used, 0) if is_open else 0,
                    "total": total,
                    "booking": booking,
                    "used": used,
                }
            )
        return out

    def get_seats(self, lib_id: int) -> tuple[list[Seat], dict]:
        query = """query libLayout($libId: Int, $libType: Int) {
 userAuth { reserve { libs(libType: $libType, libId: $libId) {
   lib_id lib_floor lib_name
   lib_layout { seats_total seats_booking seats_used max_x max_y
     seats { x y key name seat_status status } } } } }
}"""
        data = self._gql("libLayout", query, {"libId": lib_id})
        if "errors" in data:
            raise RuntimeError(" / ".join(str(e.get("msg")) for e in data["errors"])[:120])
        libs = (((data.get("data") or {}).get("userAuth") or {}).get("reserve") or {}).get("libs") or []
        if not libs:
            return [], {}
        lib = libs[0]
        layout = lib.get("lib_layout") or {}
        seats = []
        for raw in layout.get("seats") or []:
            name = raw.get("name")
            if not name:
                continue
            seats.append(
                Seat(
                    key=str(raw.get("key") or ""),
                    name=str(name),
                    status=int(raw.get("seat_status") or 0),
                    x=int(raw.get("x") or 0),
                    y=int(raw.get("y") or 0),
                )
            )
        meta = {
            "lib_id": lib.get("lib_id"),
            "floor": lib.get("lib_floor") or "",
            "name": lib.get("lib_name") or "",
            "total": layout.get("seats_total") or 0,
            "booking": layout.get("seats_booking") or 0,
            "used": layout.get("seats_used") or 0,
            "max_x": layout.get("max_x") or 0,
            "max_y": layout.get("max_y") or 0,
        }
        return seats, meta

    def reserve(self, lib_id: int, seat_key: str) -> tuple[bool, str]:
        """提交预约。返回 (是否成功, 说明)。"""
        query = """mutation reserueSeat($libId: Int!, $seatKey: String!, $captchaCode: String, $captcha: String!) {
 userAuth { reserve { reserueSeat(libId: $libId, seatKey: $seatKey, captchaCode: $captchaCode, captcha: $captcha) } }
}"""
        data = self._gql(
            "reserueSeat",
            query,
            {"libId": lib_id, "seatKey": seat_key, "captchaCode": "", "captcha": ""},
        )
        if "errors" in data:
            codes = [e.get("code") for e in data["errors"]]
            msgs = " / ".join(str(e.get("msg")) for e in data["errors"])
            if 1000 in codes:
                return False, "需要验证码"
            return False, msgs[:80]
        value = (((data.get("data") or {}).get("userAuth") or {}).get("reserve") or {}).get("reserueSeat")
        if value:
            return True, "预约成功"
        return False, "服务端未返回成功"

    def cancel(self) -> tuple[bool, str]:
        info = self.get_reservation()
        if not info:
            return False, "查询预约失败"
        reserve = info.get("reserve")
        stoken = info.get("getSToken")
        if not reserve:
            return False, "当前没有预约"
        if not stoken:
            return False, "拿不到退座凭证"
        query = """mutation reserveCancle($sToken: String!) {
 userAuth { reserve { reserveCancle(sToken: $sToken) { timerange hours mins per } } }
}"""
        data = self._gql("reserveCancle", query, {"sToken": stoken})
        # 服务端把「退座成功」也放在 errors 里，需要区分
        if "errors" in data:
            msg = " ".join(str(e.get("msg")) for e in data["errors"])
            if "成功" in msg:
                return True, msg[:40]
            return False, msg[:80]
        return True, "已退座"

    # ---------------------------------------------------------- 明日预约

    def prereserve_libs(self) -> list[dict]:
        """明天可以预约的自习室，带剩余数。"""
        query = """query index {
 userAuth { prereserve { libs { is_open lib_floor lib_group_id lib_id lib_name num seats_total } } }
}"""
        data = self._gql("index", query)
        if "errors" in data:
            return []
        libs = (((data.get("data") or {}).get("userAuth") or {}).get("prereserve") or {}).get("libs") or []
        out = []
        for lib in libs:
            opened = int(lib.get("is_open") or 0) > 0
            out.append(
                {
                    "lib_id": lib.get("lib_id"),
                    "name": lib.get("lib_name") or "",
                    "floor": lib.get("lib_floor") or "",
                    "is_open": opened,
                    "free": int(lib.get("num") or 0) if opened else 0,
                    "total": int(lib.get("seats_total") or 0) if opened else 0,
                }
            )
        return out

    def prereserve_layout(self, lib_id: int) -> list[Seat]:
        """明天的座位图。只有座位号，没有占用状态（全空时服务端不返回状态）。"""
        query = """query libLayout($libId: Int!) {
 userAuth { prereserve { libLayout(libId: $libId) {
   seats_total max_x max_y seats { key name seat_status status } } } }
}"""
        data = self._gql("libLayout", query, {"libId": lib_id})
        if "errors" in data:
            raise RuntimeError(" / ".join(str(e.get("msg")) for e in data["errors"])[:120])
        layout = ((((data.get("data") or {}).get("userAuth") or {}).get("prereserve") or {})).get("libLayout") or {}
        seats = []
        for raw in layout.get("seats") or []:
            name = raw.get("name")
            if not name:
                continue
            seats.append(
                Seat(
                    key=str(raw.get("key") or ""),
                    name=str(name),
                    status=int(raw.get("seat_status") or 0),
                )
            )
        return seats

    def prereserve_save(self, lib_id: int, seat_key: str) -> tuple[bool, str]:
        """提交明日预约。seat_key 末尾必须带点号，前端就是这么拼的。"""
        query = """mutation save($key: String!, $libid: Int!, $captchaCode: String, $captcha: String) {
 userAuth { prereserve { save(key: $key, libId: $libid, captcha: $captcha, captchaCode: $captchaCode) } }
}"""
        data = self._gql(
            "save",
            query,
            {"key": seat_key + ".", "libid": lib_id, "captchaCode": "", "captcha": ""},
        )
        if "errors" in data:
            codes = [e.get("code") for e in data["errors"]]
            msgs = " / ".join(str(e.get("msg")) for e in data["errors"])
            if 1000 in codes:
                return False, "需要验证码"
            if 40006 in codes:
                return False, "需要先排队"
            return False, msgs[:80]
        value = ((((data.get("data") or {}).get("userAuth") or {}).get("prereserve") or {})).get("save")
        if value:
            return True, "预约成功"
        return False, "服务端未返回成功"

    def prereserve_mine(self) -> dict | None:
        """我有没有明天的预约。"""
        query = """query prereserve {
 userAuth { prereserve { prereserve { day lib_id seat_key seat_name is_used id lib_name } } }
}"""
        data = self._gql("prereserve", query)
        if "errors" in data:
            return None
        return ((((data.get("data") or {}).get("userAuth") or {}).get("prereserve") or {})).get("prereserve")

    def prereserve_cancel(self) -> tuple[bool, str]:
        query = """mutation cancle {
 userAuth { prereserve { cancle } }
}"""
        data = self._gql("cancle", query)
        if "errors" in data:
            msg = " ".join(str(e.get("msg")) for e in data["errors"])
            if "成功" in msg:
                return True, msg[:40]
            return False, msg[:80]
        return True, "已取消明日预约"


# ---------------------------------------------------------------- 引擎


class GrabEngine:
    """后台抢座线程。"""

    def __init__(self, client: TraceintClient, refresher=None) -> None:
        self._client = client
        self._refresher = refresher  # 无参回调，返回新的 client 或 None
        self._state = GrabState()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_reauth = 0.0  # 上次重登时间，用于节流（重登会重启微信网页进程）
        self.notify_result = True  # 抢到后弹窗响铃（一键模式会关掉，避免弹两次）

    def set_client(self, client: TraceintClient) -> None:
        """外部重登后同步凭证，不影响正在跑的线程。"""
        self._client = client

    def _reauth(self, hint: str) -> bool:
        """疑似凭证过期：重新读一次微信缓存，成功则换上新 client。"""
        if self._refresher is None:
            return False
        # 节流：60 秒内只尝试一次，避免反复关掉微信网页进程
        now = time.time()
        if now - self._last_reauth < 60:
            return False
        self._last_reauth = now

        LOG.warn(f"疑似登录失效（{hint[:50]}），尝试自动重读微信凭证…")
        try:
            client = self._refresher()
        except Exception as exc:
            LOG.error(f"自动重登异常：{exc}")
            return False
        if client is None:
            LOG.error("自动重登失败：微信里的凭证也过期了。请打开微信里的图书馆页面刷新后，再点「刷新凭证」。")
            return False
        self._client = client
        LOG.info("登录已自动续上，继续监控")
        return True

    @property
    def state(self) -> GrabState:
        with self._lock:
            return self._state

    def _plan(self, lib_ids: list[int], raw_prefs: dict | None) -> tuple[list[int], str, str]:
        """按偏好给自习室排序 / 过滤。返回 (排序后的 id, 说明, 错误)。

        场地属性（楼层、座位数）不会变，所以只在开抢前算一次。
        读不到列表时不阻断抢座：宁可退回用户原来选的顺序，也不能因为一个
        辅助请求失败就什么都不抢。
        """
        prefs = normalize_prefs(raw_prefs)
        ids = [int(x) for x in lib_ids]
        # 只选了一个房间就没有「先抢哪个」的问题，不必为排序多请求一次列表；
        # 多选时即使没设偏好也要排：走廊自习区得压到最后一个试。
        if not prefs_active(prefs) and len(ids) <= 1:
            return ids, "", ""
        try:
            libs = self._client.list_libs()
        except Exception as exc:
            LOG.warn(f"读取自习室列表失败，先按你选的顺序抢：{exc}")
            return ids, "", ""
        if not libs:
            # 服务端偶尔返回空列表（维护/接口抽风）。这时候按偏好排序没有依据，
            # 与其报错什么都不做，不如照用户选的顺序去抢。
            LOG.warn("自习室列表是空的，这次先按你选的顺序抢（偏好暂时用不上）")
            return ids, "", ""

        by_id: dict[int, dict] = {}
        for lib in libs:
            try:
                by_id[int(lib.get("lib_id") or 0)] = lib
            except (TypeError, ValueError):
                continue
        picked = [by_id[i] for i in ids if i in by_id]
        missing = [i for i in ids if i not in by_id]

        ordered, dropped = rank_libs(picked, prefs)
        if not ordered:
            return [], "", "按当前偏好筛完没有可抢的自习室，请放宽楼层或房间大小设置"
        if missing:
            # 列表里没有的（多半是已关闭/已下架）放在最后再试一次，不悄悄丢掉
            if prefs["floor_strict"] or prefs["size_strict"]:
                LOG.info(f"{len(missing)} 个自习室不在列表里，已按「只看」条件排除")
            else:
                LOG.info(f"{len(missing)} 个自习室不在当前列表里，排到最后仍会尝试")
                ordered = ordered + [
                    {"lib_id": i, "floor": "", "name": f"自习室 {i}", "total": 0} for i in missing
                ]

        note = order_note(prefs, ordered, dropped)
        if note:
            LOG.info(f"选座偏好生效：{note}")
        return [int(lib.get("lib_id") or 0) for lib in ordered], note, ""

    def start(
        self,
        lib_ids: list[int],
        wanted: list[str],
        interval: float,
        max_minutes: float,
        prefs: dict | None = None,
    ) -> tuple[bool, str]:
        # 先看有没有在跑，避免重复点了还去请求一次自习室列表
        with self._lock:
            if self._state.running:
                return False, "已经在运行"
        order, note, err = self._plan(lib_ids, prefs)
        if err:
            return False, err
        with self._lock:
            # 第二道检查：_plan 要发网络请求，耗时可能几百毫秒。
            # 这期间用户连点两下「开始抢座」，两个请求都会通过上面那道检查，
            # 结果就是两个线程同时抢——会重复下单，属于最不能出的错。
            if self._state.running:
                return False, "已经在运行"
            self._state = GrabState(running=True, started_at=time.time(), order=note)
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            args=(order, wanted, max(2.0, interval), max_minutes, note),
            daemon=True,
        )
        self._thread.start()
        return True, "已开始"

    def stop(self, reason: str = "手动停止") -> None:
        self._stop.set()
        with self._lock:
            if self._state.running:
                self._state.stop_reason = reason

    def _loop(
        self,
        lib_ids: list[int],
        wanted: list[str],
        interval: float,
        max_minutes: float,
        note: str = "",
    ) -> None:
        deadline = time.time() + max_minutes * 60 if max_minutes > 0 else 0
        wanted_set = {w.strip() for w in wanted if w.strip()}
        # 座位冷却表：key = "libId:seatKey"，value = 可再次尝试的时间戳。
        # 服务端规则：退选或自动释放的座位 5 分钟内不可选座。
        cooldown: dict[str, float] = {}
        LOG.info(
            f"开始监控：{len(lib_ids)} 个自习室，"
            f"目标 {'指定座位 ' + ','.join(sorted(wanted_set)) if wanted_set else '任意空位'}，"
            f"间隔 {interval:.0f} 秒"
        )
        if note:
            LOG.info(f"  偏好：{note}")
        # 抢座期间别让电脑睡过去，否则轮询会停在一半。
        # SetThreadExecutionState 是线程级的，各线程自己申请/归还，互不干扰。
        keep_awake(True)
        try:
            while not self._stop.is_set():
                if deadline and time.time() > deadline:
                    with self._lock:
                        self._state.message = "达到设定时长，已停止"
                        self._state.stop_reason = "超时"
                    LOG.warn("达到设定时长，停止监控")
                    push_async(
                        "没抢到",
                        f"盯了 {max_minutes:.0f} 分钟还是没有空位，已经停了。\n"
                        "想继续的话，把「最长运行」调大再点一次开始抢座。",
                    )
                    break

                for lib_id in lib_ids:
                    if self._stop.is_set():
                        break
                    try:
                        seats, meta = self._client.get_seats(lib_id)
                    except Exception as exc:
                        if looks_like_auth_error(str(exc)) and self._reauth(str(exc)):
                            time.sleep(1)
                            continue
                        LOG.warn(f"查询座位失败: {exc}")
                        time.sleep(interval)
                        continue

                    with self._lock:
                        self._state.rounds += 1

                    label = f"{meta.get('floor','')}{meta.get('name','')}"
                    free = [s for s in seats if s.status == 1]

                    # 剔除冷却中的座位
                    now = time.time()
                    ready = [s for s in free if cooldown.get(f"{lib_id}:{s.key}", 0) <= now]
                    cooling = len(free) - len(ready)

                    if not free:
                        LOG.info(f"{label}：无空位（{len(seats)} 座）")
                        continue

                    if cooling:
                        LOG.info(f"{label}：空位 {len(free)} 个，其中 {cooling} 个在 5 分钟冷却中")
                    if not ready:
                        LOG.info(f"  {label}：暂时没有可立即预约的座位，继续等")
                        continue

                    with self._lock:
                        self._state.found += len(ready)
                    LOG.info(f"{label}：可约 {len(ready)} 个 -> {', '.join(s.name for s in ready[:8])}")

                    # 按目标筛选
                    if wanted_set:
                        candidates = [s for s in ready if s.name in wanted_set]
                        if not candidates:
                            LOG.info(f"  可约座位里没有目标 {','.join(sorted(wanted_set))}，继续等")
                            continue
                    else:
                        # 任意空位：一轮最多提交 8 个。原来是把整馆空位全试一遍，
                        # 大馆一次能打出几十上百个预约请求，容易被判成异常流量。
                        candidates = sorted(ready, key=seat_sort_key)[:8]

                    for seat in candidates:
                        if self._stop.is_set():
                            break
                        with self._lock:
                            self._state.attempts += 1
                        LOG.info(f"  尝试预约 {seat.name} 号 …")
                        ok, msg = self._client.reserve(lib_id, seat.key)
                        if ok:
                            with self._lock:
                                self._state.running = False
                                self._state.success = True
                                self._state.seat_name = seat.name
                                self._state.lib_name = label
                                self._state.message = "抢到了"
                                self._state.stop_reason = "成功"
                            LOG.info(f"预约成功：{label} {seat.name} 号")
                            # 推送不看 notify_result：那个开关只是「别弹两次窗」，
                            # 一键模式关掉弹窗后照样要能推到手机上。
                            push_async(
                                "抢到了！",
                                f"{label} {seat.name} 号\n\n别忘了按时签到，不然会被记违规。",
                            )
                            if self.notify_result:
                                notify_async(
                                    "抢到了！",
                                    f"{label} {seat.name} 号\n\n别忘了按时签到，不然会被记违规。",
                                )
                            return
                        # 冷却类错误：记住 5 分钟，立刻换下一个座位，别把时间浪费在等待上
                        if "不可选座" in msg or "5 分钟" in msg:
                            cooldown[f"{lib_id}:{seat.key}"] = time.time() + 300
                            LOG.info(f"  {seat.name} 号被锁定，5 分钟后重试")
                            continue
                        if looks_like_auth_error(msg) and self._reauth(msg):
                            # 换好凭证后立刻重试这个座位，不白等一轮
                            continue
                        LOG.warn(f"  未成功：{msg}")
                        time.sleep(0.4)

                # 本轮结束，等待下一轮（多个自习室共用一次等待）
                remain = interval
                while remain > 0 and not self._stop.is_set():
                    step = min(0.3, remain)
                    time.sleep(step)
                    remain -= step

            with self._lock:
                self._state.running = False
                if not self._state.success and not self._state.message:
                    self._state.message = self._state.stop_reason or "已停止"
        except Exception:
            LOG.error("抢座线程异常:\n" + traceback.format_exc())
            with self._lock:
                self._state.running = False
                self._state.message = "内部错误，详见日志"
        finally:
            keep_awake(False)


@dataclass
class PreReserveState:
    running: bool = False
    success: bool = False
    open_now: bool = False  # 服务端当前说能约吗
    probe_count: int = 0
    queue_pos: int = -1  # -1 未知，0 轮到我，>0 前方人数
    message: str = ""
    last_reply: str = ""  # 服务端原话
    seat_name: str = ""
    lib_name: str = ""
    started_at: float = 0.0
    stop_reason: str = ""
    open_at: str = ""  # 用户填的开抢时刻 HH:MM
    fast_mode: bool = False  # 是否已进入 1 秒级密探
    interval: float = 60.0  # 当前实际探测间隔
    rooms: int = 0  # 同时在守候几个自习室


class PreReserveEngine:
    """明日预约守候线程：等开放 -> 排队 -> 抢座。

    为什么不走 getStep0/getStep：这两个接口在 H5 端一律返回
    「客户端程序版本太旧」，拿不到排队号和验证码。但排队通道（WebSocket）
    和提交接口（save）都不校验版本，所以绕开那两步就能跑通。
    """

    def __init__(self, client: TraceintClient, refresher=None) -> None:
        self._client = client
        self._refresher = refresher
        self._state = PreReserveState()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_reauth = 0.0  # 上次重登时间，60 秒内不重复试
        self._rotate = 0  # 任意座位模式下的轮转游标
        self._room_rotate = 0  # 自习室很多时的轮转游标（保证后面的房间也有机会）
        self._room_labels: dict[int, str] = {}
        self._last_log = 0.0  # 候选日志节流：重试是 1 秒一次，不能每次都写
        self.notify_result = True  # 抢到后弹窗响铃（一键模式会关掉，避免弹两次）

    def set_client(self, client: TraceintClient) -> None:
        self._client = client

    @property
    def state(self) -> PreReserveState:
        with self._lock:
            return self._state

    def _patch(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)

    def _reauth(self, hint: str) -> bool:
        """凭证疑似过期：重读一次微信缓存，成功就换上新 client。

        这里必须做：明日预约要守几个小时，令牌两小时就过期，
        不续期的话后半夜的探测全是「连不上」，看着像没开放，实际是被挡在门外。
        """
        if self._refresher is None:
            return False
        now = time.time()
        if now - self._last_reauth < 60:
            return False
        self._last_reauth = now

        LOG.warn(f"明日预约：疑似登录失效（{hint[:50]}），尝试自动重读微信凭证…")
        try:
            client = self._refresher()
        except Exception as exc:
            LOG.error(f"明日预约：自动重登异常：{exc}")
            return False
        if client is None:
            LOG.error("明日预约：自动重登失败，微信里的凭证也过期了，请在微信里打开图书馆页面。")
            return False
        self._client = client
        LOG.info("明日预约：登录已自动续上，继续守候")
        return True

    def _next_interval(self, probe_interval: float, open_at: str) -> tuple[float, bool]:
        """算这一轮该等多久。返回 (秒数, 是否处于「密探期」)。"""
        if not open_at:
            return probe_interval, False
        target = _today_hhmm(open_at)
        if target <= 0:
            return probe_interval, False
        now = time.time()
        # 放号常在深夜或凌晨：23:00 设 00:30，指的一定是明天凌晨。
        # _today_hhmm 只会给出今天的 00:30（早过去了），这里把它推到下一轮。
        # 阈值取 30 分钟，是为了让「刚过点几分钟」仍按本轮处理，不要突然跳一天。
        if target - now < -1800:
            target += 86400
        left = target - now
        # 开抢前 2 分钟 ~ 开抢后 5 分钟：1 秒探一次，抢的就是这几秒
        if -300 <= left <= 120:
            return 1.0, True
        if left > 120:
            # 平时可以慢慢探，但一定在密探期开始的那一刻醒来
            return max(1.0, min(probe_interval, left - 120)), False
        return probe_interval, False

    def _plan_rooms(
        self, lib_ids: list[int] | int, raw_prefs: dict | None
    ) -> tuple[list[int], str, str]:
        """决定守候哪些自习室、按什么顺序试。返回 (id 列表, 说明, 错误)。

        lib_ids 为空 = 让程序按偏好从「明天开放的馆」里自己挑。
        读不到列表又没指定房间时只能报错——不知道抢哪个就无从守候。
        """
        prefs = normalize_prefs(raw_prefs)
        ids = [lib_ids] if isinstance(lib_ids, int) else [int(x) for x in lib_ids]
        ids = [i for i in ids if i > 0]

        # 只指定了一个房间又没设偏好：不需要问服务端要列表，直接开守。
        # 名字交给线程里补（_describe），避免点按钮时卡一次网络请求。
        if ids and not prefs_active(prefs) and len(ids) <= 1:
            return ids, "", ""

        libs: list[dict] = []
        try:
            libs = self._client.prereserve_libs()
        except Exception as exc:
            if not ids:
                return [], "", f"读不到明天开放的自习室列表（{exc}）"
            LOG.warn(f"读取明日自习室列表失败，先按你选的房间守候：{exc}")
        if not libs and ids:
            LOG.warn("明天的自习室列表是空的，先按你选的房间守候（偏好这次用不上）")
            return ids, "", ""

        by_id = {int(l.get("lib_id") or 0): l for l in libs if l.get("lib_id")}

        if ids:
            picked = [by_id[i] for i in ids if i in by_id]
            unknown = [i for i in ids if i not in by_id]
            if unknown:
                LOG.info(f"{len(unknown)} 个自习室不在明天的列表里，仍按原样尝试")
                picked += [{"lib_id": i, "floor": "", "name": f"自习室 {i}", "total": 0} for i in unknown]
            ordered, dropped = rank_libs(picked, prefs)
            if not ordered:
                return [], "", "按当前偏好筛完没有可守候的自习室，请放宽楼层或房间大小设置"
            note = order_note(prefs, ordered, dropped)
            self._room_labels = {int(l["lib_id"]): lib_brief(l) for l in ordered if l.get("lib_id")}
            return [int(l["lib_id"]) for l in ordered if l.get("lib_id")], note, ""

        # 自动挑：只考虑明天确实开放的，再按偏好排。先按剩余数从多到少，
        # 这样「楼层/大小都一样」时优先去空位多的房间，排到队后更容易一次成功。
        opened = [l for l in libs if l.get("is_open")]
        if not opened:
            return [], "", "明天暂时没有开放的自习室，晚点再试"
        opened.sort(key=lambda l: -(int(l.get("free") or 0)))
        ordered, dropped = rank_libs(opened, prefs)
        if not ordered:
            return [], "", "按当前偏好筛完没有可守候的自习室，请放宽楼层或房间大小设置"
        note = order_note(prefs, ordered, dropped)
        self._room_labels = {int(l["lib_id"]): lib_brief(l) for l in ordered if l.get("lib_id")}
        return [int(l["lib_id"]) for l in ordered if l.get("lib_id")], note, ""

    def start(
        self,
        lib_ids: list[int] | int,
        wanted: list[str],
        probe_interval: float,
        max_minutes: float,
        open_at: str = "",
        prefs: dict | None = None,
    ) -> tuple[bool, str]:
        # 已经在守候就别再去读一次列表
        with self._lock:
            if self._state.running:
                return False, "明日预约守候已经在运行"
        ids, note, err = self._plan_rooms(lib_ids, prefs)
        if err:
            return False, err
        label = ""
        if note:
            # 有偏好时列表已经读过了，直接用现成的名字
            label = "、".join(self._room_labels.get(i, f"自习室 {i}") for i in ids[:3])
            if len(ids) > 3:
                label += f" 等 {len(ids)} 个"
        with self._lock:
            if self._state.running:
                return False, "明日预约守候已经在运行"
            self._state = PreReserveState(
                running=True,
                started_at=time.time(),
                open_at=(open_at or "").strip(),
                lib_name=label,
                rooms=len(ids),
            )
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            args=(ids, label, wanted, max(15.0, probe_interval), max_minutes, (open_at or "").strip(), note),
            daemon=True,
        )
        self._thread.start()
        return True, "开始守候"

    def stop(self, reason: str = "手动停止") -> None:
        self._stop.set()
        self._patch(stop_reason=reason)

    def _sleep(self, seconds: float) -> None:
        remain = seconds
        while remain > 0 and not self._stop.is_set():
            step = min(0.3, remain)
            time.sleep(step)
            remain -= step

    def _describe(self, ids: list[int]) -> str:
        """把房间 id 说成人话。放在线程里做，失败就退化成「自习室 xxx」。"""
        try:
            libs = self._client.prereserve_libs()
            self._room_labels.update(
                {int(l["lib_id"]): lib_brief(l) for l in libs if l.get("lib_id")}
            )
        except Exception:
            pass
        text = "、".join(self._room_labels.get(i, f"自习室 {i}") for i in ids[:3])
        if len(ids) > 3:
            text += f" 等 {len(ids)} 个"
        return text

    def _loop(
        self,
        lib_ids: list[int],
        label: str,
        wanted: list[str],
        probe_interval: float,
        max_minutes: float,
        open_at: str,
        pref_note: str = "",
    ) -> None:
        deadline = time.time() + max_minutes * 60 if max_minutes > 0 else 0
        wanted_set = {w.strip() for w in wanted if w.strip()}
        if not label:
            label = self._describe(lib_ids)
        self._patch(lib_name=label, interval=probe_interval, rooms=len(lib_ids))
        LOG.info(
            f"明日预约守候启动：{label}，"
            f"目标 {'指定 ' + ','.join(sorted(wanted_set)) if wanted_set else '任意座位'}，"
            f"探测间隔 {probe_interval:.0f} 秒"
            + (f"，开抢时刻 {open_at}（临近自动 1 秒/次）" if open_at else "")
        )
        if pref_note:
            LOG.info(f"  偏好：{pref_note}")
        opened = False  # 服务端是否已经确认开放（确认后就不再重新排队）
        retry = 0
        # 守候经常要从下午盯到晚上放号，中间电脑一睡就白等了。
        # 和抢座/定时一样压住系统睡眠，线程结束时归还。
        keep_awake(True)
        try:
            while not self._stop.is_set():
                if deadline and time.time() > deadline:
                    LOG.warn("明日预约守候到达设定时长，停止")
                    self._patch(running=False, stop_reason="超时", message="到达设定时长")
                    push_async(
                        "明日预约没守到",
                        f"守了 {max_minutes:.0f} 分钟，平台一直没放号或没排上，已经停了。",
                    )
                    return

                if not opened:
                    resp = prereserve_probe(self._client.cookie)
                    closed = prereserve_closed(resp)
                    brief = str(resp.get("msg") or resp.get("_error") or "")[:60]
                    with self._lock:
                        self._state.probe_count += 1
                        rounds = self._state.probe_count
                        self._state.open_now = not closed
                        self._state.last_reply = brief

                    if closed:
                        if resp.get("_error") or looks_like_auth_error(brief):
                            # 连不上/被拒，先怀疑令牌过期，别当成「没开放」白等
                            if not self._reauth(brief or "探测失败"):
                                self._sleep(20)
                                continue
                        elif rounds % 10 == 1:
                            # 每 10 次报一次，避免刷屏
                            LOG.info(f"明日预约尚未开放（{brief}），继续等")
                        wait, fast = self._next_interval(probe_interval, open_at)
                        self._patch(fast_mode=fast, interval=wait)
                        self._sleep(wait)
                        continue

                    LOG.info(f"明日预约已开放：{brief}")
                    self._patch(queue_pos=-1, message="检测到开放，正在排队", open_now=True)
                    result = prereserve_queue(
                        self._client.cookie,
                        max_seconds=180,
                        stop_event=self._stop,
                        on_report=lambda n: self._patch(queue_pos=n),
                    )
                    if not result.get("ok"):
                        if result.get("closed"):
                            LOG.warn("排队途中被告知已关闭，回到探测")
                            self._sleep(30)
                            continue
                        LOG.warn(f"排队未成功：{str(result)[:80]}")
                        if looks_like_auth_error(str(result.get("error") or "")):
                            self._reauth(str(result.get("error")))
                        self._sleep(10)
                        continue

                    self._patch(queue_pos=0, message="排到队了，正在抢座")
                    LOG.info("排到队了，开始提交预约")
                    opened = True
                    retry = 0

                status = self._grab_once(lib_ids, wanted_set)
                if status in ("ok", "stop"):
                    return
                if status == "need_queue":
                    opened = False
                    continue

                # retry：座位图空 / 没有目标 / 提交被拒。已经排到队了就别重新排队，
                # 直接重试提交，这一两秒的差别就是抢到和抢不到。
                retry += 1
                if retry % 10 == 1:
                    self._patch(message=f"已开放，正在重试抢座（第 {retry} 次）")
                    LOG.info(f"明日预约：暂时没提交成功，继续重试（第 {retry} 次）")
                if retry > 120:
                    LOG.warn("明日预约：重试 120 次仍未成功，回到探测")
                    opened = False
                    retry = 0
                self._sleep(1.0)

            # 走到这里就是被 stop() 打断了。必须把 running 放掉，
            # 否则界面上会一直显示「守候中」，也没法再点「开始守候」。
            with self._lock:
                if self._state.running:
                    self._state.running = False
                    if not self._state.message:
                        self._state.message = self._state.stop_reason or "已停止"
        except Exception:
            LOG.error("明日预约守候异常:\n" + traceback.format_exc())
            self._patch(running=False, message="内部错误，详见日志")
        finally:
            keep_awake(False)

    def _rooms_this_round(self, lib_ids: list[int]) -> list[int]:
        """这一轮看哪几个自习室。

        一轮全扫一遍的话，十几二十个房间 × 每秒重试会被服务端当成异常流量，
        而且真正想去的房间其实就在最前面。所以：前 4 个固定按偏好顺序试，
        剩下的每轮轮换 2 个，保证后面的房间也有机会。
        """
        if len(lib_ids) <= 6:
            return lib_ids
        head = lib_ids[:4]
        tail = lib_ids[4:]
        start = self._room_rotate % len(tail)
        picked = (tail + tail)[start:start + 2]
        self._room_rotate += 2
        return head + picked

    def _grab_once(self, lib_ids: list[int], wanted_set: set[str]) -> str:
        """抢一次。按偏好顺序挨个自习室试，返回 ok / need_queue / retry / stop。"""
        for lib_id in self._rooms_this_round(lib_ids):
            if self._stop.is_set():
                return "stop"
            status = self._grab_room(lib_id, wanted_set)
            if status == "skip":
                continue
            return status
        return "retry"

    def _grab_room(self, lib_id: int, wanted_set: set[str]) -> str:
        """在一个自习室里试一轮，没戏返回 skip。"""
        room = self._room_labels.get(lib_id) or f"自习室 {lib_id}"
        try:
            seats = self._client.prereserve_layout(lib_id)
        except Exception as exc:
            msg = str(exc)
            LOG.warn(f"{room}：取明日座位图失败：{msg[:80]}")
            if looks_like_auth_error(msg):
                self._reauth(msg)
                return "retry"
            return "skip"
        if not seats:
            return "skip"

        if wanted_set:
            cands = [s for s in seats if s.name in wanted_set]
            if not cands:
                return "skip"
        else:
            # 任意座位。服务端标了空闲的优先；全都没标状态（还没放号）就拿全部试探。
            # 固定取排在前面的 3 个会出事：它们一旦被占，重试到 120 次也换不了座位，
            # 所以这里用游标轮转，每轮换一批。
            free = [s for s in seats if s.status == 1]
            if free:
                pool = free
            elif any(s.status for s in seats):
                return "skip"  # 有明确状态却全不是空闲，说明确实满了
            else:
                pool = seats
            pool = sorted(pool, key=seat_sort_key)
            n = min(3, len(pool))
            start = self._rotate % len(pool)
            cands = (pool + pool)[start:start + n]
            self._rotate += n

        now = time.time()
        if now - self._last_log >= 30:
            self._last_log = now
            LOG.info(f"{room}：座位 {len(seats)} 个，准备提交：{', '.join(s.name for s in cands[:5])}")
        for seat in cands:
            if self._stop.is_set():
                return "stop"
            ok, msg = self._client.prereserve_save(lib_id, seat.key)
            if ok:
                self._patch(
                    running=False,
                    success=True,
                    seat_name=seat.name,
                    lib_name=room,
                    message="抢到了",
                    stop_reason="成功",
                )
                LOG.info(f"明日预约成功：{room} {seat.name} 号")
                push_async(
                    "明日预约成功",
                    f"{room} {seat.name} 号（明天）\n\n别忘了明天按时签到。",
                )
                if self.notify_result:
                    notify_async("明日预约成功", f"{room} {seat.name} 号（明天）\n\n别忘了明天按时签到。")
                return "ok"
            if "需要先排队" in msg:
                LOG.warn("提交时又要求排队，回去排队")
                return "need_queue"
            if "验证码" in msg:
                LOG.error("提交要求验证码，H5 端拿不到验证码，无法自动完成这一步")
                self._patch(running=False, message="需要验证码，无法自动完成")
                self._stop.set()
                return "stop"
            if looks_like_auth_error(msg):
                self._reauth(msg)
                return "retry"
            LOG.warn(f"{room}：提交失败：{msg}")
        return "skip"  # 这个房间这批座位都不行，换下一个房间继续


# ---------------------------------------------------------------- 应用状态


@dataclass
class ScheduleState:
    active: bool = False
    at: str = ""  # 用户设定的 HH:MM
    starts_at: float = 0.0  # 到点时间戳
    lead_minutes: float = 10.0
    ready: bool = False  # 凭证是否已确认可用
    message: str = ""
    payload: dict = field(default_factory=dict)


class Scheduler:
    """定点开抢：到点自动开始，不用早起。

    唯一的坑是登录凭证只有两小时。所以提前 N 分钟先检查一次：
    够用就安静等到点；不够就弹窗把人叫起来点一下微信里的图书馆页面，
    然后每 40 秒自己读一次，读到就直接开抢。
    """

    def __init__(self, app_ref) -> None:
        self._app = app_ref
        self._state = ScheduleState()
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def state(self) -> ScheduleState:
        with self._lock:
            return self._state

    def _patch(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)

    def set(self, at: str, payload: dict, lead_minutes: float = 10.0) -> tuple[bool, str]:
        target = _today_hhmm(at)
        if target <= 0:
            return False, "时间格式要写成 07:00 这样"
        now = time.time()
        # 只有「已经过去 1 分钟以上」才算明天的。原来用 now + 30 秒，
        # 06:59:50 设 07:00 会被推到明天，正好卡在要抢的点上，很坑。
        if target <= now - 60:
            target += 86400

        with self._lock:
            if self._state.active:
                return False, "已经有一个定时任务了，先取消再设"
            self._state = ScheduleState(
                active=True,
                at=time.strftime("%H:%M", time.localtime(target)),
                starts_at=target,
                lead_minutes=max(0.0, lead_minutes),
                message="等待中",
                payload=payload,
            )
        # 每个任务用自己的一条「取消信号」。共用一个 Event 的话，
        # 取消后紧接着设新任务会把它 clear 掉，上一个线程还没退出就被唤醒继续跑，
        # 到点会拿旧 payload 再开一次抢。
        ev = threading.Event()
        self._cancel = ev
        self._thread = threading.Thread(
            target=self._loop, args=(target, max(0.0, lead_minutes), payload, ev), daemon=True
        )
        self._thread.start()
        # 立刻落盘：设完这一秒断电也不会丢
        save_schedule(
            {
                "starts_at": target,
                "at": time.strftime("%H:%M", time.localtime(target)),
                "lead_minutes": max(0.0, lead_minutes),
                "payload": payload,
                "saved_at": time.time(),
            }
        )
        when = time.strftime("%m-%d %H:%M", time.localtime(target))
        LOG.info(f"已设定定时开抢：{when}（提前 {lead_minutes:.0f} 分钟检查凭证）")
        return True, f"已设定 {when} 自动开抢"

    def restore(self, target: float, payload: dict, lead_minutes: float) -> tuple[bool, str]:
        """开机后把上次的定时任务接回来。

        不走 set()：set() 会用「今天的 HH:MM」重算时间，昨天设的 7 点会被算成今天
        或者明天，全乱。这里直接吃存盘里的绝对时间戳。
        """
        now = time.time()
        if target <= now - 1800:
            return False, "这次的时间已经错过了"
        with self._lock:
            if self._state.active:
                return False, "已经有一个定时任务了"
            self._state = ScheduleState(
                active=True,
                at=time.strftime("%H:%M", time.localtime(target)),
                starts_at=target,
                lead_minutes=max(0.0, lead_minutes),
                message="已从上次恢复",
                payload=payload,
            )
        ev = threading.Event()
        self._cancel = ev
        self._thread = threading.Thread(
            target=self._loop, args=(target, max(0.0, lead_minutes), payload, ev), daemon=True
        )
        self._thread.start()
        when = time.strftime("%m-%d %H:%M", time.localtime(target))
        LOG.info(f"已恢复定时开抢：{when}（进程重启前设定的任务）")
        return True, f"已恢复 {when} 自动开抢"

    def cancel(self, reason: str = "已取消") -> None:
        self._cancel.set()
        self._patch(active=False, message=reason)
        clear_schedule()  # 手动取消就不该在下次开机时复活
        LOG.info(f"定时开抢{reason}")

    def _wait(self, seconds: float, ev: threading.Event) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if ev.wait(0.5):
                return False
        return True

    def _wait_until(self, ts: float, ev: threading.Event) -> bool:
        while True:
            remain = ts - time.time()
            if remain <= 0:
                return not ev.is_set()
            if ev.wait(min(remain, 5.0)):
                return False

    def _credential_minutes_left(self) -> float:
        cred = self._app.credential
        if cred is None or cred.jwt_expire_ts <= 0:
            return -1.0
        return (cred.jwt_expire_ts - time.time()) / 60.0

    def _ensure_credential(self, target: float, ev: threading.Event) -> bool:
        left = self._credential_minutes_left()
        need = max(0.0, (target - time.time()) / 60.0) + 5  # 到点后再留 5 分钟余量
        if self._app.client is not None and left > need:
            LOG.info(f"定时开抢：当前凭证还剩 {left:.0f} 分钟，够撑到开抢")
            return True

        when = time.strftime("%H:%M", time.localtime(target))

        # 先零打扰地重读一次：用户睡前如果把图书馆页面开着没关，
        # 微信可能已经自己续过了，这一步不该退他的微信。
        ok, msg = self._app.refresh(use_disk_first=False, force_read=False)
        if ok and self._credential_minutes_left() > 5:
            LOG.info("定时开抢：微信里已经有一份新凭证，直接用它")
            self._patch(ready=True, message=f"凭证就绪，{when} 开抢")
            return True
        LOG.info(f"定时开抢：重读微信没拿到更新的凭证（{msg}）")

        # 再试静默续期。整条链路约 40 秒，成了就谁都不用管。
        # 提前量定 10 分钟就是因为这个：40 秒的自动续期 + 一次失败重试还有富余，
        # 人工兜底另有「到期前 30 分钟」的推送预警。
        if RENEW_AUTO:
            LOG.info("定时开抢：凭证撑不到开抢，去微信里取一份最新的")
            self._patch(message="正在从微信读取凭证")
            old_exp = int(self._app.credential.jwt_expire_ts) if self._app.credential else 0
            # 要的是「能撑到开抢」，不是「比原来晚」：页面自己续期时，
            # 读到的就是原来那份（已被续过），按「更晚」判会误判成失败。
            ok, msg = renew_via_wechat(old_exp, need_until=target + 300)
            RENEW.update(ok=ok, msg=msg)
            if ok:
                # renew_via_wechat 内部已经校验过新凭证能登录、到期更晚，直接采信
                LOG.info(f"定时开抢：{msg}")
                self._patch(ready=True, message=f"凭证已自动续期，{when} 开抢")
                return True
            LOG.warn(f"定时开抢：自动续期没成（{msg}），改为叫人起床")

        if left <= 0:
            LOG.warn(f"定时开抢：现在没有可用凭证，{when} 开抢前得换一份新的")
        else:
            LOG.warn(f"定时开抢：凭证只剩 {left:.0f} 分钟，撑不到 {when}，得换一份新的")
        notify_async(
            "准备抢座",
            f"{when} 就要开抢了。\n\n"
            "现在的登录凭证撑不到那时候，请马上在微信里点开一次图书馆预约页面。\n"
            "我会自己读取，读到就直接开抢，不用回来点按钮。",
        )
        activate_wechat()

        deadline = target + 600  # 开抢后 10 分钟内都还有机会
        attempt = 0
        # 第一次允许退出微信：页面开着时库里可能是新的，不读就永远拿不到。
        # 之后改成零打扰轮询 —— 再退一次会把用户刚打开的页面关掉，反而续不上。
        force = True
        while time.time() < deadline and not ev.is_set():
            attempt += 1
            ok, msg = self._app.refresh(use_disk_first=False, force_read=force)
            force = False
            if ok:
                LOG.info(f"定时开抢：第 {attempt} 次读到新凭证，准备就绪")
                return True
            LOG.warn(f"定时开抢：第 {attempt} 次读取还是旧凭证（{msg}）")
            self._patch(message=f"等待凭证（第 {attempt} 次）")
            if not self._wait(40, ev):
                return False
        return False

    def _loop(self, target: float, lead_minutes: float, payload: dict, ev: threading.Event) -> None:
        when = time.strftime("%H:%M", time.localtime(target))
        # 整段定时期间压住系统睡眠。线程结束时状态自动失效，但显式归还更稳。
        keep_awake(True)
        try:
            # 1. 先睡到「提前检查」那个点
            #    注意 lead_minutes 可能是 0（提前量关掉），这时候要睡到点本身，
            #    不能跳过等待——否则设的是明天 7 点，现在就开始检查凭证并叫人起床。
            if not self._wait_until(target - max(0.0, lead_minutes) * 60, ev):
                self._patch(active=False, message="已取消")
                return
            self._patch(message="正在检查登录凭证")

            # 2. 确认凭证够不够用到开抢
            if not self._ensure_credential(target, ev):
                if ev.is_set():
                    self._patch(active=False, message="已取消")
                    return
                self._patch(active=False, message="没拿到有效凭证，已放弃")
                LOG.error("定时开抢：始终没拿到有效凭证，任务结束")
                notify_async(
                    "定时开抢没跑起来",
                    "到点了，但登录凭证是失效的。\n"
                    "请在微信里走一次：东农小太阳 → 图书馆 → 座位预约，然后手动点「开始抢座」。",
                )
                push_async(
                    "定时开抢没跑起来",
                    "到点了，但登录凭证失效，没能自动抢。\n"
                    "在微信里打开一次东农小太阳的图书馆预约页，就能续上。",
                )
                return

            self._patch(ready=True, message=f"凭证就绪，{when} 自动开抢")

            # 3. 等到点
            if not self._wait_until(target, ev):
                self._patch(active=False, message="已取消")
                return

            # 电脑合盖睡过去后醒来，线程会一口气跳到这儿。要是已经过点很久，
            # 就别突然开抢了——那会儿人可能不在，抢到也没意义，还会占着机器。
            late = time.time() - target
            if late > 1800:
                mins = f"{late / 60:.0f}"
                self._patch(active=False, message=f"电脑中途睡了，开抢时间已过 {mins} 分钟，已跳过")
                LOG.warn(f"定时开抢：比预定时间晚了 {mins} 分钟（电脑睡眠），本次跳过")
                notify_async(
                    "定时开抢已跳过",
                    f"电脑中途睡了一觉，醒来时已经超过预定时间 {mins} 分钟。\n"
                    "这次没有开抢，需要的话请手动点「开始抢座」。",
                )
                push_async(
                    "定时开抢已跳过",
                    f"电脑中途睡了，醒来时已经过了预定时间 {mins} 分钟，这次没抢。",
                )
                return

            # 4. 开抢
            engine = self._app.engine
            if engine is None:
                self._patch(active=False, message="内部状态异常")
                notify_async("定时开抢失败", "内部状态异常，请重开程序。")
                return
            # 已经手动抢到就别再跑一轮：engine.start() 会把状态重置成「运行中」，
            # 页面上那句「抢到了」会消失，而且可能再占一个座位。
            done = engine.state
            if done.success:
                self._patch(
                    active=False,
                    message=f"已经抢到 {done.seat_name} 号了，定时任务跳过",
                )
                LOG.info(f"定时开抢：已经抢到 {done.seat_name} 号，不再重复开抢")
                return
            wanted, _seat_err = clean_seats(payload.get("seats"))
            started, msg = engine.start(
                safe_int_list(payload.get("lib_ids")),
                wanted,
                safe_num(payload.get("interval"), 3, 2, 60),
                safe_num(payload.get("max_minutes"), 60, 1, 600),
                payload.get("prefs"),
            )
            if started:
                self._patch(active=False, message="已到点，正在抢")
                LOG.info("定时开抢：时间到，已启动抢座")
            else:
                self._patch(active=False, message=msg)
                LOG.warn(f"定时开抢：启动失败（{msg}）")
        except Exception:
            LOG.error("定时开抢异常:\n" + traceback.format_exc())
            self._patch(active=False, message="内部错误，详见日志")
        finally:
            keep_awake(False)
            # 任务走到终点（成功/取消/放弃/异常）就把存盘清掉。
            # 留着的话下次开机会把已经做完的任务又接回来。
            clear_schedule()


class App:
    """全局状态容器。"""
    def __init__(self) -> None:
        self.credential: Credential | None = None
        self.client: TraceintClient | None = None
        self.engine: GrabEngine | None = None
        self.prereserve: PreReserveEngine | None = None
        self.scheduler = Scheduler(self)
        self.guard = TokenGuard(self)
        self.cookie_path = CAPTURED / "cookie.txt"
        self._lock = threading.Lock()

    def load_cookie_from_disk(self) -> str | None:
        if self.cookie_path.exists():
            # utf-8-sig：手改过 cookie.txt 时可能带 BOM，BOM 会污染第一个 cookie 名
            text = self.cookie_path.read_text(encoding="utf-8-sig").strip()
            if text:
                return text
        return None

    def save_cookie(self, cookie: str) -> None:
        try:
            CAPTURED.mkdir(parents=True, exist_ok=True)
            self.cookie_path.write_text(cookie, encoding="utf-8")
        except OSError as exc:
            # 程序放在只读盘（U 盘写保护、Program Files）时，写盘失败不该让登录直接崩掉
            LOG.warn(f"凭证没能保存到磁盘（{exc}），这次登录仍然有效，但重启后要重新读")

    def refresh(
        self,
        use_disk_first: bool = True,
        force_read: bool = True,
        budget: float = 20.0,
    ) -> tuple[bool, str]:
        """尝试登录：先用已保存的凭证，失效则从微信重新读。

        force_read=False 表示「只做零打扰读取」：微信占着库就算了，不许退出微信。
        后台轮询、定时任务的第一步都用这个，只有真正需要凭证时才允许打扰。

        budget 是这整件事的时间上限（秒）。没凭证时用户点一下按钮，界面会一直
        转圈等结果 —— 所以链路每一步都按剩余预算收缩，到点就如实说没读到，
        绝不允许「无限期地转」。
        """
        t0 = time.time()
        with self._lock:
            if use_disk_first:
                saved = self.load_cookie_from_disk()
                if saved:
                    LOG.info("尝试使用已保存的登录凭证…")
                    client = TraceintClient(saved)
                    ok, info = client.check_login()
                    if ok:
                        self._set_client(client, info, parse_jwt_expire(saved))
                        LOG.info(f"登录有效：{info.get('user_nick')}")
                        return True, "已登录"
                    LOG.warn(f"已保存的凭证失效：{info.get('error')}")

            try:
                cookie, meta = extract_cookie(
                    force_unlock=force_read,
                    budget=max(4.0, budget - (time.time() - t0)),
                )
            except RuntimeError as exc:
                return False, str(exc)

            client = TraceintClient(cookie)
            ok, info = client.check_login()
            if not ok:
                # 服务端只说「access denied!」，看不出是过期。这里把过期时间摆出来，
                # 否则用户会以为自己点错了，反复重试同一张废票。
                exp = (meta or {}).get("jwt_expire") or ""
                now_s = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                if exp and exp < now_s:
                    return False, (
                        f"读到的是 {exp} 签发的凭证，已经过期了（现在 {now_s}）。\n"
                        "这一页要**重新加载**过才会签新票 —— 停在座位图上看着不算，"
                        "微信里点进点出（SPA 内部跳转）也不算，"
                        "页内刷新（F5 / 下拉）实测也不换新票。\n"
                        "动作：从 东农小太阳 → 图书馆 → 座位预约 重新进一次，"
                        "看到座位图就回来点按钮。"
                    )
                return False, f"读取到凭证但登录失败：{info.get('error')}"

            self.save_cookie(cookie)
            self._set_client(client, info, meta.get("jwt_expire", ""))
            LOG.info(f"登录成功：{info.get('user_nick')}（{info.get('school')}）")
            return True, "已登录"

    def refresh_for_engine(self) -> TraceintClient | None:
        """抢座线程专用：跳过磁盘凭证，直接重读微信缓存。返回新 client 或 None。"""
        with self._lock:
            try:
                cookie, meta = extract_cookie()
            except RuntimeError as exc:
                LOG.error(f"读取微信凭证失败：{exc}")
                return None

            client = TraceintClient(cookie)
            ok, info = client.check_login()
            if not ok:
                LOG.error(f"新读到的凭证仍然登录失败：{info.get('error')}")
                return None

            self.save_cookie(cookie)
            self.client = client
            self.credential = Credential(
                cookie=cookie,
                user_nick=info.get("user_nick", ""),
                student_no=info.get("student_no", ""),
                school=info.get("school", ""),
                user_id=info.get("user_id", 0),
                jwt_expire=meta.get("jwt_expire", ""),
                jwt_expire_ts=jwt_expire_ts(cookie),
            )
            LOG.info(f"重新登录成功：{info.get('user_nick')}，新凭证到期 {meta.get('jwt_expire', '未知')}")
            return client

    def _set_client(self, client: TraceintClient, info: dict, jwt_expire: str) -> None:
        self.client = client
        self.credential = Credential(
            cookie=client.cookie,
            user_nick=info.get("user_nick", ""),
            student_no=info.get("student_no", ""),
            school=info.get("school", ""),
            user_id=info.get("user_id", 0),
            jwt_expire=jwt_expire,
            jwt_expire_ts=jwt_expire_ts(client.cookie),
        )
        # 已经有引擎就只换凭证，别把正在跑的抢座线程顶掉
        if self.engine is None:
            self.engine = GrabEngine(client, refresher=self.refresh_for_engine)
        else:
            self.engine.set_client(client)

        if self.prereserve is None:
            self.prereserve = PreReserveEngine(client, refresher=self.refresh_for_engine)
        else:
            self.prereserve.set_client(client)

    def status(self) -> dict:
        cred = self.credential
        engine_state = self.engine.state if self.engine else GrabState()
        pre_state = self.prereserve.state if self.prereserve else PreReserveState()
        sched = self.scheduler.state
        return {
            "logged_in": cred is not None,
            "user": cred.to_dict() if cred else None,
            "grab": {
                "running": engine_state.running,
                "success": engine_state.success,
                "seat_name": engine_state.seat_name,
                "lib_name": engine_state.lib_name,
                "rounds": engine_state.rounds,
                "found": engine_state.found,
                "attempts": engine_state.attempts,
                "message": engine_state.message,
                "stop_reason": engine_state.stop_reason,
                "order": engine_state.order,
            },
            "prereserve": {
                "running": pre_state.running,
                "success": pre_state.success,
                "open_now": pre_state.open_now,
                "probe_count": pre_state.probe_count,
                "queue_pos": pre_state.queue_pos,
                "message": pre_state.message,
                "last_reply": pre_state.last_reply,
                "seat_name": pre_state.seat_name,
                "lib_name": pre_state.lib_name,
                "stop_reason": pre_state.stop_reason,
                "open_at": pre_state.open_at,
                "fast_mode": pre_state.fast_mode,
                "interval": pre_state.interval,
                "rooms": pre_state.rooms,
            },
            "schedule": {
                "active": sched.active,
                "at": sched.at,
                "starts_at": sched.starts_at,
                "ready": sched.ready,
                "message": sched.message,
                "payload": sched.payload,
            },
            "renew": {
                "auto": RENEW_AUTO,
                "lead_minutes": RENEW_LEAD_MIN,
                "running": RENEW.get("running", False),
                "ok": RENEW.get("ok"),
                "message": RENEW.get("msg", ""),
                "at": RENEW.get("at", 0.0),
            },
            # 页面开着 = 凭证会自己续，这时候「未登录」往往只是读不到（库被锁），
            # 不是真的没凭证。前端靠这个字段把话说清楚，别让用户以为坏了。
            "wechat_page_open": wechat_page_open(),
            "log_count": LOG.count(),
        }


APP = App()

# ---------------------------------------------------------------- HTTP


def lan_allows(host: str, header_key: str, path: str, host_header: str = "") -> bool:
    """局域网访问准入判断。抽成纯函数，方便离线测。

    规则：
      - 没开局域网（LAN_KEY 为空）→ 全放行，等同原来的本机模式
      - 本机回环地址 → 放行，自己电脑上不用输码
      - 其他设备 → 必须带正确访问码（请求头或 ?k= 都行）
    """
    if not LAN_KEY:
        return True
    if (host or "").split("%")[0] in ("127.0.0.1", "::1"):
        # 反向代理或端口映射下，外网请求的源地址也是 127.0.0.1。
        # 这时候要求 Host 头也是本机地址，才给免码待遇。
        hh = (host_header or "").split(":")[0].strip("[]").lower()
        if not hh or hh in ("127.0.0.1", "localhost", "::1"):
            return True
    key = (header_key or "").strip()
    if not key:
        key = (parse_qs(urlparse(path).query).get("k") or [""])[0].strip()
    return key == LAN_KEY


class Handler(BaseHTTPRequestHandler):
    server_version = "SeatGrab/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict | list, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        """读请求体。只返回 dict —— 传入数组或字符串会让后面所有 body.get() 崩掉。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return {}
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _authorized(self) -> bool:
        """开了局域网访问后：本机免验，其他设备必须带访问码。

        页面本身（/）不拦：不带码也得能看到「请输入访问码」那个界面。
        所有 /api/* 都拦，因为 /api/refresh 能读微信凭证、/api/grab/* 能开抢。
        """
        return lan_allows(
            self.client_address[0] if self.client_address else "",
            self.headers.get("X-SeatGrab-Key") or "",
            self.path,
            self.headers.get("Host") or "",
        )

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            html = WEB_DIR / "index.html"
            if not html.exists():
                self._send(500, b"missing web/index.html", "text/plain; charset=utf-8")
                return
            self._send(200, html.read_bytes(), "text/html; charset=utf-8")
            return

        # 开场视频等静态资源。放在鉴权之前：它不含任何凭证，局域网里也得能播。
        # 必须支持 Range，否则浏览器不能边下边播，44MB 得整包下完才出画面。
        if path.startswith("/media/"):
            fp = (WEB_DIR / path.lstrip("/")).resolve()
            try:
                fp.relative_to(WEB_DIR.resolve())
            except ValueError:
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return
            if not fp.is_file():
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            size = fp.stat().st_size
            ctype = {
                ".mp4": "video/mp4",
                ".mp3": "audio/mpeg",
                ".wav": "audio/wav",
                ".m4a": "audio/mp4",
                ".woff2": "font/woff2",
                ".html": "text/html; charset=utf-8",
                ".jpg": "image/jpeg",
                ".png": "image/png",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
                ".ico": "image/x-icon",
                ".json": "application/json; charset=utf-8",
            }.get(fp.suffix.lower(), "application/octet-stream")
            start, end, code = 0, size - 1, 200
            rng = self.headers.get("Range") or ""
            if rng.startswith("bytes="):
                try:
                    a, _, b = rng[6:].partition("-")
                    if a:
                        start = int(a)
                    if b:
                        end = int(b)
                    start = max(0, min(start, size - 1))
                    end = max(start, min(end, size - 1))
                    code = 206
                except ValueError:
                    start, end, code = 0, size - 1, 200
            body_len = end - start + 1
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(body_len))
            self.send_header("Accept-Ranges", "bytes")
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            try:
                with open(fp, "rb") as f:
                    f.seek(start)
                    left = body_len
                    while left > 0:
                        chunk = f.read(min(262144, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if not self._authorized():
            self._json({"ok": False, "error": "需要访问码", "need_key": True}, 401)
            return

        if path == "/api/status":
            self._json(APP.status())
            return

        if path == "/api/preset":
            self._json({"ok": True, "preset": load_preset()})
            return

        if path == "/api/notify":
            cfg = load_notify()
            self._json(
                {
                    "ok": True,
                    "channel": cfg["channel"],
                    "masked": mask_token(cfg["token"]),
                    "has_token": bool(cfg["token"]),
                    "channels": NOTIFY_CHANNELS,
                    "last": _PUSH_LAST,
                    # 微信模板消息一天 5 次，用完就得等第二天。
                    # 把用量摆出来，用户才知道额度是怎么没的。
                    "quota": {
                        "used": _push_quota_used(),
                        "limit": PUSH_DAILY_LIMIT,
                    },
                }
            )
            return

        if path == "/api/logs":
            try:
                since = int((query.get("since") or ["0"])[0])
            except (TypeError, ValueError):
                since = 0
            self._json({"lines": LOG.snapshot(since), "total": LOG.count()})
            return

        if path == "/api/libs":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                self._json({"ok": True, "libs": APP.client.list_libs()})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/seats":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            # 注意先转 int 再进 try：?lib=abc 这种脏参数如果直接 int() 会抛
            # ValueError，而这个位置不在任何 try 里，整个请求线程会静默挂掉，
            # 前端拿到的是一个空响应（看着像程序死了）。
            try:
                lib_id = int((query.get("lib") or ["0"])[0])
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "自习室编号不对"}, 400)
                return
            try:
                seats, meta = APP.client.get_seats(lib_id)
                self._json(
                    {
                        "ok": True,
                        "meta": meta,
                        "seats": [
                            {"key": s.key, "name": s.name, "status": s.status, "x": s.x, "y": s.y}
                            for s in seats
                        ],
                    }
                )
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/reservation":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                self._json({"ok": True, "data": APP.client.get_reservation()})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/prereserve/libs":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                self._json({"ok": True, "libs": APP.client.prereserve_libs()})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/prereserve/mine":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                self._json({"ok": True, "data": APP.client.prereserve_mine()})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/prereserve/probe":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                resp = prereserve_probe(APP.client.cookie)
                self._json(
                    {
                        "ok": True,
                        "closed": prereserve_closed(resp),
                        "reply": resp,
                    }
                )
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        """所有 POST 的兜底：任何异常都要给界面一个回复。

        2026-12-03 14:41 实测：一张毫秒制的票让时间函数抛 OSError，
        异常跑到 http.server 最外层 —— 连接被直接掐断，界面收到的
        就是「点了按钮没有一点反应」。用户为这一条骂过很多次了。
        """
        try:
            return self._do_post()
        except Exception as exc:
            LOG.error(f"处理 {self.path} 出错：{type(exc).__name__}: {exc}")
            try:
                self._json({"ok": False, "message": f"助手里出错了：{exc}"}, 500)
            except Exception:
                pass

    def _do_post(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        # 先验访问码再读 body：没带码的请求不该有权让进程读一大段数据
        if not self._authorized():
            self._json({"ok": False, "error": "需要访问码", "need_key": True}, 401)
            return
        body = self._read_json()
        if path == "/api/login":
            force = bool(body.get("force"))
            # 这个按钮的本意是「我进不去，帮我读张票」。可如果手里那张票还没到期，
            # 去读库只会关掉微信里的页面、读回同一张票 —— 页面一关，就再也没人
            # 签票了（2026-11-30 实测：票剩 33 分钟时关容器，读回来还是同一张）。
            # 所以票还有效就直说，一个字都不动微信。
            saved = APP.load_cookie_from_disk()
            saved_ts = jwt_expire_ts(saved) if saved else 0
            # 必须同时确认「程序里真的建立了登录」。
            # 只看文件到期时间是错的：文件里有票，但进程刚起来还没登录，
            # 这里就回「你已经是登录状态」，界面拿到 ok=True 却不刷新成已登录，
            # 遮罩一直挡着 —— 用户看到的就是「点了获取凭证，卡住进不去」。
            if saved_ts > time.time() + 120 and APP.credential is not None:
                exp_s = datetime.fromtimestamp(saved_ts, LOCAL_TZ).strftime("%m-%d %H:%M")
                left_m = (saved_ts - time.time()) / 60
                self._json(
                    {
                        "ok": True,
                        "already": True,
                        "message": (
                            f"你已经是登录状态，凭证到 {exp_s} 才到期"
                            f"（还剩 {left_m:.0f} 分钟），不用再读。"
                        ),
                        "status": APP.status(),
                    }
                )
                return
            # 这一步要关微信容器、等它把票刷盘、再读库，最坏二十几秒。
            # 同步做完，按钮就一直转圈 —— 用户说的「卡住」就是这么来的。
            # 改成后台跑，接口立刻回话，前端照旧轮询 /api/login/probe 取结果。
            # 上一次还没跑完就别起新的 —— 但「还没跑完」必须有上限。
            # 线程可能卡死在不可中断的 Windows 调用里，永远 is_alive()。
            # 只判 is_alive 的话，那一次卡死会把之后每一次点击都堵成
            # 「上一次还在跑」，用户就彻底没救了。超过 30 秒当作已死。
            global _LOGIN_JOB, _LOGIN_JOB_AT
            if (
                _LOGIN_JOB is not None
                and _LOGIN_JOB.is_alive()
                and time.time() - _LOGIN_JOB_AT < 60
            ):
                self._json(
                    {
                        "ok": False,
                        "working": True,
                        "message": "上一次读取还在跑，等它出结果就行，不用再点。",
                        "status": APP.status(),
                    }
                )
                return

            def _do_login() -> None:
                ok, msg, tries = login_with_retry(budget=26.0)
                _LOGIN_STATE.update(at=time.time(), ok=ok, msg=msg)
                LOG.info(f"读取凭证结束（重读 {tries} 次）：ok={ok}｜{str(msg)[:100]}")

            def _watchdog() -> None:
                """兜底：超过 60 秒还没出结果，也要给界面一个明确的结论。

                线程本身可能卡在某个不可中断的 Windows API 上（关进程、等句柄），
                不能指望它一定按时返回。界面上必须有个「已经失败了」的状态，
                否则就是用户说的那种「转圈转到天荒地老」。

                60 秒而不是 30 秒：读到旧票时会顺手给微信那一页发一次 F5 让它
                重跑 boot，重新授权 + 写盘实测要 20 秒上下，30 秒会在正好快成的
                时候判失败。
                """
                started = time.time()
                while time.time() - started < 60:
                    time.sleep(0.5)
                    if not _LOGIN_JOB or not _LOGIN_JOB.is_alive():
                        return
                    if _LOGIN_STATE.get("at", 0) >= started:
                        return
                if _LOGIN_STATE.get("at", 0) < started:
                    _LOGIN_STATE.update(
                        at=time.time(),
                        ok=False,
                        msg=(
                            "读了 60 秒还没结果，先停在这里，别一直等。\n"
                            "微信里点一下预约页让它重新加载：东农小太阳 → 图书馆 → 座位预约 → "
                            "看见座位图 → 回来点一次。\n"
                            "页面不用关、微信不用退。"
                        ),
                    )
                    LOG.warn("读取凭证超时（60 秒），已给界面返回失败")

            _LOGIN_JOB_AT = time.time()
            _LOGIN_JOB = threading.Thread(target=_do_login, daemon=True, name="login-job")
            _LOGIN_JOB.start()
            threading.Thread(target=_watchdog, daemon=True, name="login-watchdog").start()
            self._json(
                {
                    "ok": False,
                    "working": True,
                    "message": "开始读取…最多 60 秒一定给结论，不用反复点。",
                    "status": APP.status(),
                }
            )
            return

        if path == "/api/login/state":
            # 界面靠这个拿「读取凭证」的最终结论。以前只有 probe 那条路，probe 看到
            # 的是「微信里有没有票」，不是「刚才那次读取成功了没」，两者混在一起，
            # 失败原因就永远显示不出来，只剩一个转圈。
            running = bool(_LOGIN_JOB and _LOGIN_JOB.is_alive())
            st = dict(_LOGIN_STATE)
            st["running"] = running
            st["logged_in"] = bool(APP.credential)
            self._json(st)
            return

        if path == "/api/login/probe":
            # 界面在「需要重新登录」时每几秒问一次，等微信自己写出新凭证。
            # 只在微信真的写了新东西时才去读，避免反复杀掉用户刚打开的页面。
            ok, msg, waiting = probe_login()
            self._json(
                {
                    "ok": ok,
                    "message": msg,
                    "waiting": waiting,
                    "status": APP.status() if ok else None,
                }
            )
            return

        if path == "/api/login/renew":
            # 手动触发一次自动续期：关掉微信网页容器 → 读库（微信不退）。
            # 自动续期是同样的代码路径，这里只是给用户一个「现在试一下」的入口。
            old_exp = int(APP.credential.jwt_expire_ts) if APP.credential else 0

            def _do_renew() -> None:
                ok, msg = renew_via_wechat(old_exp)
                RENEW.update(ok=ok, msg=msg)

            threading.Thread(target=_do_renew, daemon=True).start()
            self._json({"ok": True, "message": "已开始续期，约 40 秒后看日志/状态", "renew": RENEW})
            return

        if path == "/api/preset":
            lib_ids = safe_int_list(body.get("lib_ids"))
            if not lib_ids:
                self._json({"ok": False, "error": "请先选择自习室"}, 400)
                return
            wanted, seat_err = clean_seats(body.get("seats"))
            if seat_err:
                self._json({"ok": False, "error": seat_err}, 400)
                return
            try:
                save_preset(
                    {
                        "lib_ids": lib_ids,
                        "seats": wanted,
                        "interval": safe_num(body.get("interval"), 3, 2, 60),
                        "max_minutes": safe_num(body.get("max_minutes"), 60, 1, 600),
                        "prefs": normalize_prefs(body.get("prefs")),
                    }
                )
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
                return
            LOG.info("已保存一键抢座目标：自习室 " + ",".join(str(x) for x in lib_ids))
            self._json({"ok": True, "message": "已保存，以后双击「一键抢座」就行"})
            return

        if path == "/api/notify":
            ok, msg = save_notify(
                str(body.get("channel") or "off"), str(body.get("token") or "")
            )
            self._json(
                {
                    "ok": ok,
                    "message": msg if ok else "",
                    "error": "" if ok else msg,
                    "masked": mask_token(load_notify()["token"]),
                },
                200 if ok else 400,
            )
            return

        if path == "/api/notify/test":
            # 测试只发不关：这里绝不写 "关闭"。
            # 出过事故——页面上渠道状态飘成 off（前端初始化某步失败，还停在默认值），
            # 点一下测试就把好好配着的通知写成了关闭，用户看到「一点测试就跳到关闭」。
            # 所以渠道缺失或为 off 时一律退回已保存的渠道，测试按钮没有关通知的权力。
            ch, tok, err = resolve_test_target(body)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
            cur = load_notify()
            # 测试消息也是真发一条出去，同样吃 Server酱 的免费额度，
            # 不在这里扣的话，用户点两下「测试」就把抢座通知的额度点没了。
            allowed, used = _push_quota_take()
            if not allowed:
                self._json(
                    {
                        "ok": False,
                        "error": (
                            f"今天的 {PUSH_DAILY_LIMIT} 条推送额度已经用完了"
                            f"（{used}/{PUSH_DAILY_LIMIT}），测试消息发不出去。"
                            "明天恢复，或者先别测 —— 留着额度给「抢到了」那一条。"
                        ),
                    },
                    400,
                )
                return
            sent, info = push_send(
                ch,
                tok,
                "阿蛋抢座助手 · 测试消息",
                "收到这条就说明配置对了。\n抢到座位时，你会收到包含自习室和座位号的一条消息。",
            )
            _PUSH_LAST.update({"ok": sent, "msg": info, "at": time.time()})
            if sent:
                # 真能发出去，才把这次用的渠道和令牌定下来，省得用户再点一次保存
                if ch != cur["channel"] or tok != cur["token"]:
                    save_notify(ch, tok)
                left = PUSH_DAILY_LIMIT - used
                LOG.info(f"微信通知测试成功（今天已用 {used}/{PUSH_DAILY_LIMIT}）")
                self._json(
                    {
                        "ok": True,
                        "message": f"已发到你的微信，看看收到没有（今天还剩 {left} 条额度）",
                        "quota": {"used": used, "limit": PUSH_DAILY_LIMIT},
                    }
                )
            else:
                _push_quota_refund()
                LOG.warn(f"微信通知测试失败（额度已退回）：{info}")
                self._json({"ok": False, "error": f"没发出去：{info}"}, 400)
            return

        if path == "/api/grab/start":
            if not APP.client or not APP.engine:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            lib_ids = safe_int_list(body.get("lib_ids"))
            if not lib_ids:
                self._json({"ok": False, "error": "请先选择自习室"}, 400)
                return
            wanted, seat_err = clean_seats(body.get("seats"))
            if seat_err:
                self._json({"ok": False, "error": seat_err}, 400)
                return
            interval = safe_num(body.get("interval"), 3, 2, 60)
            max_minutes = safe_num(body.get("max_minutes"), 60, 1, 600)
            ok, msg = APP.engine.start(lib_ids, wanted, interval, max_minutes, body.get("prefs"))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/grab/stop":
            if APP.engine:
                APP.engine.stop()
            self._json({"ok": True, "message": "已请求停止"})
            return

        if path == "/api/cancel":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                ok, msg = APP.client.cancel()
                self._json({"ok": ok, "message": msg})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/prereserve/start":
            if not APP.client or not APP.prereserve:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            # lib_ids 为空 = 按偏好自动挑明天开放的馆；老参数 lib_id 仍然认
            raw_ids = body.get("lib_ids")
            if raw_ids is None:
                raw_ids = [body.get("lib_id") or 0]
            lib_ids = safe_int_list(raw_ids)
            wanted, seat_err = clean_seats(body.get("seats"))
            if seat_err:
                self._json({"ok": False, "error": seat_err}, 400)
                return
            ok, msg = APP.prereserve.start(
                lib_ids,
                wanted,
                safe_num(body.get("probe_interval"), 60, 15, 600),
                safe_num(body.get("max_minutes"), 600, 1, 1440),
                str(body.get("open_at") or ""),
                body.get("prefs"),
            )
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/prereserve/stop":
            if APP.prereserve:
                APP.prereserve.stop()
                LOG.info("明日预约守候已停止")
            self._json({"ok": True, "message": "已停止"})
            return

        if path == "/api/schedule/start":
            lib_ids = safe_int_list(body.get("lib_ids"))
            if not lib_ids:
                self._json({"ok": False, "error": "请先选择自习室"}, 400)
                return
            wanted, seat_err = clean_seats(body.get("seats"))
            if seat_err:
                self._json({"ok": False, "error": seat_err}, 400)
                return
            payload = {
                "lib_ids": lib_ids,
                "seats": wanted,
                "interval": safe_num(body.get("interval"), 3, 2, 60),
                "max_minutes": safe_num(body.get("max_minutes"), 60, 1, 600),
                "prefs": normalize_prefs(body.get("prefs")),
            }
            ok, msg = APP.scheduler.set(
                str(body.get("at") or ""),
                payload,
                safe_num(body.get("lead_minutes"), 10, 0, 120),
            )
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/schedule/cancel":
            APP.scheduler.cancel()
            self._json({"ok": True, "message": "已取消定时"})
            return

        if path == "/api/prereserve/cancel":
            if not APP.client:
                self._json({"ok": False, "error": "未登录"}, 400)
                return
            try:
                ok, msg = APP.client.prereserve_cancel()
                self._json({"ok": ok, "message": msg})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        self._send(404, b"not found", "text/plain; charset=utf-8")


# ------------------------------------------------------------ 一键抢座

def load_preset() -> dict:
    # utf-8-sig：记事本/PowerShell 存出来的 json 常带 BOM，用 utf-8 读会解析失败
    try:
        return json.loads(PRESET_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def save_preset(data: dict) -> None:
    try:
        PRESET_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        raise ValueError(f"写不进 preset.json：{exc}") from exc


# ---- 定时任务落盘 -------------------------------------------------------
# 寝室 22:30 断电是硬约束：进程被杀，内存里的定时任务跟着没。
# 所以设好就写盘，开机自启后读回来接着守。全程不用用户管。

SCHEDULE_MAX_AGE = 86400  # 超过一天的任务直接作废，避免翻出上个月的旧任务乱抢


def save_schedule(data: dict) -> None:
    """原子写：先写 .tmp 再替换。断电落在写一半的概率不能忽略。"""
    try:
        tmp = SCHEDULE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SCHEDULE_FILE)
    except Exception as exc:
        LOG.warn(f"定时任务写盘失败（不影响本次运行，但断电后无法恢复）：{exc}")


def load_schedule() -> dict:
    try:
        if not SCHEDULE_FILE.exists():
            return {}
        raw = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except Exception as exc:
        LOG.warn(f"定时任务文件读不动，忽略：{exc}")
        return {}


def clear_schedule() -> None:
    # 先判存在再删：unlink(missing_ok=True) 在某些安全软件/沙箱下仍会记一条报警，
    # 而这里本来就会在任务结束时被调两次（cancel + 线程收尾）。
    try:
        if SCHEDULE_FILE.exists():
            SCHEDULE_FILE.unlink()
    except Exception:
        pass
    try:
        tmp = SCHEDULE_FILE.with_suffix(".json.tmp")
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass


def _wait_until(seconds: float, deadline: float) -> bool:
    """分小段等待，遇到总超时就提前返回 False。"""
    end = min(time.time() + seconds, deadline)
    while time.time() < end:
        time.sleep(0.5)
    return time.time() < deadline


# ---- 阻止系统睡眠 -------------------------------------------------------
# 定时开抢最容易死在一件事上：电脑睡了。定时期间向系统申请保持唤醒，
# 任务结束再归还。合盖睡眠不受这个接口约束，说明书里单独提醒。

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake(on: bool) -> None:
    """on=True 申请保持唤醒，on=False 归还控制权。失败不影响主流程。"""
    try:
        if sys.platform != "win32":
            return
        flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
        LOG.info("已申请保持唤醒，任务跑完前电脑不会自动睡眠" if on else "已归还睡眠控制权")
    except Exception:
        pass


def activate_wechat() -> bool:
    """把微信主窗口切到最前面，省得用户自己去任务栏找。"""
    try:
        user32 = ctypes.windll.user32
        found: list[int] = []

        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n == 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value in ("微信", "WeChat", "Weixin"):
                found.append(hwnd)
            return True

        user32.EnumWindows(
            ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(_cb), 0
        )
        if found:
            user32.ShowWindow(found[0], 9)  # SW_RESTORE
            user32.SetForegroundWindow(found[0])
            return True
    except Exception:
        pass
    return False


# 提示音响度：0.0–1.0，只影响这段提示音本身，不动系统音量。
# 用户反馈原来太吵，默认压到 0.15（约 -16 dB）。
try:
    _CHIME_VOLUME = max(0.0, min(1.0, float(os.environ.get("SEATGRAB_CHIME_VOLUME", "0.15"))))
except Exception:
    _CHIME_VOLUME = 0.15

_CHIME_PATH: str = ""


def _chime_wav() -> str:
    """生成一段很轻的两音提示音，返回 wav 路径（每次启动只生成一次）。

    为什么不用 winsound.Beep：Beep 走主板蜂鸣器，音量不可调、永远满档，
    这就是「提示音太大声」的来源。换成 wav 后响度由波形振幅决定，
    既不动系统音量，也不会像 Beep 那样卡住线程 1.3 秒。
    """
    global _CHIME_PATH
    if _CHIME_PATH and os.path.exists(_CHIME_PATH):
        return _CHIME_PATH

    import io
    import math
    import struct
    import tempfile
    import wave

    rate = 22050
    frames = bytearray()

    def tone(freq: float, sec: float) -> None:
        n = int(rate * sec)
        fade = max(1, int(rate * 0.012))  # 12ms 淡入淡出，否则会有「啪」的爆音
        for i in range(n):
            if i < fade:
                env = i / fade
            elif i > n - fade:
                env = max(0.0, (n - i) / fade)
            else:
                env = 1.0
            v = int(32767 * _CHIME_VOLUME * env * math.sin(2 * math.pi * freq * i / rate))
            frames.extend(struct.pack("<h", v))

    for _ in range(3):  # 三遍，跟原来的节奏一致：抢到了就一定能听出来
        tone(880.0, 0.11)   # A5
        tone(1174.7, 0.15)  # D6
        frames.extend(b"\x00\x00" * int(rate * 0.06))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))

    path = os.path.join(tempfile.gettempdir(), "seatgrab_chime.wav")
    with open(path, "wb") as f:
        f.write(buf.getvalue())
    _CHIME_PATH = path
    return path


def notify(title: str, text: str, beep: bool = True) -> None:
    """结果弹窗 + 提示音。抢座结果只在最后出现一次，阻塞没关系。"""
    if beep and not os.environ.get("SEATGRAB_NO_POPUP"):
        try:
            import winsound

            winsound.PlaySound(
                _chime_wav(),
                winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
        except Exception:
            try:
                import winsound

                winsound.MessageBeep(0)
            except Exception:
                pass
    if os.environ.get("SEATGRAB_NO_POPUP"):  # 测试用：不弹窗
        print(f"\n[{title}] {text}", flush=True)
        return
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40 | 0x1000)
    except Exception:
        print(f"\n[{title}] {text}", flush=True)


def notify_async(title: str, text: str) -> None:
    """弹窗放到独立线程：MessageBoxW 会卡住调用者，别把抢座线程堵死。"""
    threading.Thread(target=notify, args=(title, text), daemon=True).start()


# ------------------------------------------------- 微信推送（抢到后通知到手机）


NOTIFY_CHANNELS = {
    "off": "关闭",
    "pushplus": "PushPlus",
    "serverchan": "Server 酱",
    "wecom": "企业微信群机器人",
}

_PUSH_LOCK = threading.Lock()
_PUSH_LAST: dict = {"ok": None, "msg": "", "at": 0.0}


def mask_token(token: str) -> str:
    """日志和界面只露头尾。令牌等于密码，整串外泄就等于别人能替你收消息。"""
    token = (token or "").strip()
    if not token:
        return ""
    if len(token) <= 8:
        return "*" * len(token)
    return f"{token[:3]}{'*' * 6}{token[-3:]}"


def load_config() -> dict:
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_config(data: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)


def load_notify() -> dict:
    """返回 {channel, token}。配置坏了就当成关闭，绝不能因为读配置失败抢不了座。"""
    cfg = load_config().get("notify") or {}
    channel = str(cfg.get("channel") or "off").strip()
    if channel not in NOTIFY_CHANNELS:
        channel = "off"
    was = str(cfg.get("was") or "").strip()
    if was not in NOTIFY_CHANNELS or was == "off":
        was = ""
    return {
        "channel": channel,
        "token": str(cfg.get("token") or "").strip(),
        "was": was,   # 关掉之前是哪个渠道，用来点回来时认人
    }


def save_notify(channel: str, token: str) -> tuple[bool, str]:
    channel = (channel or "off").strip()
    token = (token or "").strip()
    if channel not in NOTIFY_CHANNELS:
        return False, "未知的推送渠道"
    prev = load_notify()
    # 「上次开着的渠道」：现在还开着就是它自己，已经关了就是关之前那个
    prev_channel = prev["channel"] if prev["channel"] != "off" else prev["was"]
    if not token:
        # 输入框留空有三种情况，都该沿用已存的令牌：
        #   1) 关掉通知——关掉不等于删掉，下次重开不用再粘一遍
        #   2) 刚保存过、输入框已被清空，又点了「发一条测试」
        #   3) 关掉之后又点回原来那个渠道——令牌还是那串，没道理让人再粘
        # 换了别的渠道不能沿用：Server 酱的 Key 和 PushPlus 的 token 格式完全不同。
        if channel == "off" or prev_channel == channel:
            token = prev["token"]
    if channel != "off" and not token:
        if prev["token"] and prev_channel != channel:
            return False, "换了推送渠道，请把新渠道的令牌也贴进来"
        return False, "请先填令牌"
    if channel == "wecom" and not token.lower().startswith(
        ("https://qyapi.weixin.qq.com/", "http://qyapi.weixin.qq.com/")
    ):
        return False, "企业微信 Webhook 应该是 https://qyapi.weixin.qq.com/... 开头"
    cfg = load_config()
    cfg["notify"] = {
        "channel": channel,
        "token": token,
        "was": "" if channel != "off" else prev_channel,
    }
    try:
        save_config(cfg)
    except Exception as exc:
        return False, f"保存失败：{exc}"
    if channel == "off":
        LOG.info("微信通知已关闭")
    else:
        LOG.info(f"微信通知已开启：{NOTIFY_CHANNELS[channel]}，令牌 {mask_token(token)}")
    return True, "已保存"


def resolve_test_target(body: dict) -> tuple[str, str, str]:
    """决定「发一条测试」到底发给谁，返回 (渠道, 令牌, 错误)。

    关键约束：**测试没有关闭通知的权力**。
    前端页面上的渠道状态可能是飘的（初始化没跑完就停在默认的 off），
    把这种 off 原样写回去会把用户配好的通知关掉。
    所以传来的渠道为空或 off 时，一律退回服务端已保存的渠道。
    """
    cur = load_notify()
    body = body or {}
    ch = str(body.get("channel") or "").strip()
    tok = str(body.get("token") or "").strip()
    if ch not in NOTIFY_CHANNELS or ch == "off":
        ch = cur["channel"]
    if not tok:
        # 令牌只能给同一个渠道沿用：SCT 的 key 拿去打 PushPlus 只会得到一个看不懂的报错
        if ch == cur["channel"]:
            tok = cur["token"]
        elif cur["token"]:
            return ch, "", "换了推送渠道，请把新渠道的令牌贴进来"
    if ch == "off":
        return "off", "", "先在上面选一个推送渠道，再点测试"
    if not tok:
        return ch, "", "还没填令牌，把它粘到上面的框里"
    return ch, tok, ""


def push_send(channel: str, token: str, title: str, text: str) -> tuple[bool, str]:
    """真发一条。所有异常都折成 (False, 原因)，绝不往外抛——推送失败不能影响抢座。"""
    channel = (channel or "off").strip()
    token = (token or "").strip()
    if channel == "off":
        return False, "未开启"
    if not token:
        return False, "没填令牌"
    try:
        if channel == "pushplus":
            resp = requests.post(
                "https://www.pushplus.plus/send",
                json={"token": token, "title": title, "content": text, "template": "txt"},
                timeout=8,
            )
            data = resp.json() if resp.content else {}
            code = str(data.get("code") if data.get("code") is not None else "-")
            if code == "200":
                return True, "已发送"
            detail = str(data.get("msg") or "").strip() or f"HTTP {resp.status_code}"
            return False, f"{detail}（code {code}）"

        if channel == "serverchan":
            # 方糖有两套系统，SendKey 不通用，地址拼法也不同：
            #   Turbo（SCT 开头）→ https://sctapi.ftqq.com/{key}.send，推微信服务号
            #   Server 酱³（sctp{uid}t…）→ https://{uid}.push.ft07.com/send/{key}.send，推 App
            # 用户要的是微信通知，所以 Turbo 才是主力；³ 顺带兼容，免得填错还一脸茫然。
            low = token.lower()
            if low.startswith("sctp"):
                uid = ""
                for ch in low[4:]:
                    if not ch.isdigit():
                        break
                    uid += ch
                if not uid:
                    return False, "这串看着像 Server 酱³ 的 Key，但格式不对（应为 sctp{数字}t 开头）"
                url = f"https://{uid}.push.ft07.com/send/{token}.send"
            else:
                url = f"https://sctapi.ftqq.com/{token}.send"
            resp = requests.post(url, data={"title": title, "desp": text}, timeout=8)
            data = resp.json() if resp.content else {}
            code = str(data.get("code") if data.get("code") is not None else "-")
            if code == "0":
                return True, "已发送"
            detail = str(data.get("message") or "").strip() or f"HTTP {resp.status_code}"
            return False, f"{detail}（code {code}）"

        if channel == "wecom":
            # 这个地址是用户手填的，不限域名就等于给程序留了个任意 URL 请求口子
            low = token.lower()
            if not (low.startswith("https://qyapi.weixin.qq.com/") or low.startswith("http://qyapi.weixin.qq.com/")):
                return False, "企业微信 Webhook 应该是 https://qyapi.weixin.qq.com/... 开头"
            resp = requests.post(
                token,
                json={"msgtype": "text", "text": {"content": f"{title}\n{text}"}},
                timeout=8,
            )
            data = resp.json() if resp.content else {}
            errcode = int(data.get("errcode") or 0)
            if errcode == 0:
                return True, "已发送"
            detail = str(data.get("errmsg") or "").strip() or f"HTTP {resp.status_code}"
            return False, f"{detail}（code {errcode}）"
    except Exception as exc:
        return False, f"{type(exc).__name__}：{exc}"
    return False, "未知的推送渠道"


PUSH_DAILY_LIMIT = 5  # 微信模板消息一天只有 5 次免费额度，超了要么发不出、要么扣钱


def _push_quota_path() -> Path:
    return CONFIG_FILE.parent / "push_quota.json"


def _push_quota_used() -> int:
    path = _push_quota_path()
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(raw, dict) or raw.get("date") != today:
        return 0
    try:
        return int(raw.get("used") or 0)
    except (TypeError, ValueError):
        return 0


def _push_quota_take() -> tuple[bool, int]:
    """领一次今天的推送额度。返回 (还能发吗, 领完后的已用条数)。

    额度必须落盘：只记在内存里的话，进程一重启计数就归零，
    一天能发出十几个「5 次」。
    """
    path = _push_quota_path()
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    used = _push_quota_used()
    if used >= PUSH_DAILY_LIMIT:
        return False, used
    data = {"date": today, "used": used + 1}
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return True, used + 1


def _push_quota_refund() -> None:
    """没发出去就把额度退回来，别让网络抖动白扣一次。"""
    path = _push_quota_path()
    used = _push_quota_used()
    if used <= 0:
        return
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    try:
        path.write_text(json.dumps({"date": today, "used": used - 1}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def push(title: str, text: str) -> None:
    cfg = load_notify()
    if cfg["channel"] == "off":
        return
    allowed, used = _push_quota_take()
    if not allowed:
        LOG.warn(
            f"今天的推送额度用完了（{used}/{PUSH_DAILY_LIMIT}），这条不发：{title}"
        )
        return
    with _PUSH_LOCK:
        ok, msg = push_send(cfg["channel"], cfg["token"], title, text)
        _PUSH_LAST.update({"ok": ok, "msg": msg, "at": time.time()})
    if ok:
        LOG.info(f"微信通知已发出（今天第 {used}/{PUSH_DAILY_LIMIT} 条）：{title}")
    else:
        _push_quota_refund()
        LOG.warn(f"微信通知没发出去（额度已退回）：{msg}")


def push_async(title: str, text: str) -> None:
    """推送走独立线程：推送服务慢一点、挂了，都不能拖住抢座主循环。"""
    if load_notify()["channel"] == "off":
        return
    threading.Thread(target=push, args=(title, text), daemon=True).start()


def wait_for_wechat_login(timeout_min: float = 15.0) -> bool:
    """等用户在微信里打开图书馆页面。

    不能用「cookie 库修改时间」当判断依据：Chromium 把 cookie 留在内存里，
    页面拿到新令牌也不一定立刻落盘（实测旧文件 80 分钟没变，里面其实已是新令牌）。
    可靠做法是「隔一会儿真读一次」——读取时本来就要结束网页进程，
    这动作同时会把内存里的 cookie 冲进磁盘，所以杀进程和落盘是同一件事。
    """
    activate_wechat()
    print("\n请在微信里打开一次图书馆预约页面。", flush=True)
    print("我会自动反复读取，拿到新凭证就直接开抢，不用你回来点任何按钮。\n", flush=True)

    deadline = time.time() + timeout_min * 60

    # 先留出时间让页面加载、授权走完，别一上来就把页面关掉
    print("  等待页面加载（45 秒）…", flush=True)
    if not _wait_until(45, deadline):
        return False

    attempt = 0
    while time.time() < deadline:
        attempt += 1
        ok, msg = APP.refresh(use_disk_first=False)
        if ok:
            print(f"\n第 {attempt} 次读取：已拿到新凭证，开始抢座。\n", flush=True)
            return True
        print(f"第 {attempt} 次读取：还是旧的（{msg}）", flush=True)
        print("  页面不用关：在微信里点一下那个预约页，让它重新加载一次就行。", flush=True)
        if not _wait_until(40, deadline):
            break
    return False


def run_oneclick() -> int:
    """一键抢座：读凭证 -> （失效则等微信刷新）-> 用预设目标直接开抢。"""
    print("=" * 60, flush=True)
    print("  阿蛋抢座助手 · 一键抢座", flush=True)
    print("=" * 60, flush=True)
    print(f"日志: {LOG_FILE}\n", flush=True)

    preset = load_preset()
    lib_ids = safe_int_list(preset.get("lib_ids"))
    wanted, _ = clean_seats(preset.get("seats"))
    interval = safe_num(preset.get("interval"), 3, 2, 60)
    max_minutes = safe_num(preset.get("max_minutes"), 60, 1, 600)
    prefs = normalize_prefs(preset.get("prefs"))

    if not lib_ids:
        notify(
            "还没设置目标",
            "请先双击 SeatGrab.exe，在网页里选好自习室（可选目标座位），\n"
            "点「保存为一键抢座」，然后再用这个快捷方式。",
        )
        return 1

    # 1. 先用本地已保存的凭证
    ok = False
    saved = APP.load_cookie_from_disk()
    if saved:
        client = TraceintClient(saved)
        good, info = client.check_login()
        if good:
            APP._set_client(client, info, parse_jwt_expire(saved))
            ok = True
            print(f"凭证有效：{info.get('user_nick')}，直接开抢", flush=True)
        else:
            print(f"凭证已过期（{info.get('error')}）", flush=True)

    # 2. 失效就从微信重读
    if not ok:
        print("正在从微信读取凭证…", flush=True)
        ok, msg = APP.refresh(use_disk_first=True)
        if not ok:
            print(f"自动读取失败：{msg}", flush=True)
            ok = wait_for_wechat_login(
                float(os.environ.get("SEATGRAB_WAIT_MIN", "15"))
            )

    if not ok:
        activate_wechat()
        notify(
            "没拿到登录凭证",
            "在微信里打开一次图书馆预约页面，然后再双击一次这个快捷方式。",
        )
        return 1

    # 3. 开抢
    if APP.engine is None:
        notify("初始化失败", "内部状态异常，请重开一次。")
        return 1

    # 下面拿到结果会自己弹窗，这里关掉引擎内的弹窗，免得弹两次
    APP.engine.notify_result = False

    # --at 07:00：不马上抢，等到点自己开抢
    at = ""
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a in ("--at", "--time") and i + 1 < len(args):
            at = args[i + 1]
        elif a.startswith("--at="):
            at = a.split("=", 1)[1]

    if at:
        ok_sched, sched_msg = APP.scheduler.set(
            at,
            {"lib_ids": lib_ids, "seats": wanted, "interval": interval, "max_minutes": max_minutes, "prefs": prefs},
            10,
        )
        if not ok_sched:
            notify("定时没设上", sched_msg)
            return 1
        notify("已设定定时开抢", sched_msg + "\n\n窗口别关。差 10 分钟时会检查凭证，\n不够会弹窗叫你去微信点一下页面。")
        print(sched_msg, flush=True)
        ran = False
        while APP.scheduler.state.active or APP.engine.state.running:
            time.sleep(1)
            if APP.engine.state.running:
                ran = True
        st = APP.engine.state
        if st.success:
            notify("抢到了！", f"{st.lib_name} {st.seat_name} 号\n\n别忘了按时签到，不然会被记违规。")
            return 0
        if not ran:
            notify("定时任务没跑起来", APP.scheduler.state.message or "详见日志")
            return 1
        notify("没抢到", st.message or st.stop_reason or "已停止")
        return 2

    started, msg = APP.engine.start(lib_ids, wanted, interval, max_minutes, prefs)
    if not started:
        notify("启动失败", msg)
        return 1

    target = "、".join(str(x) for x in lib_ids)
    print(f"开始监控（自习室 {target}，间隔 {interval:.0f} 秒）", flush=True)
    print("抢到会弹窗+响铃，放着别管就行。\n", flush=True)

    # 4. 等结果
    while APP.engine.state.running:
        time.sleep(1)

    st = APP.engine.state
    if st.success:
        notify("抢到了！", f"{st.lib_name} {st.seat_name} 号\n\n别忘了按时签到，不然会被记违规。")
        return 0

    notify("没抢到", st.message or st.stop_reason or "已停止")
    return 2


def _lan_ip() -> str:
    """本机在 Wi-Fi 里的地址。connect 一个公网地址只是让系统挑出口网卡，不发包。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return ""


def _restore_schedule() -> None:
    """开机第一件事：看上次有没有没做完的定时任务，有就接回来。"""
    saved = load_schedule()
    if not saved:
        return
    try:
        target = float(saved.get("starts_at") or 0)
        lead = float(saved.get("lead_minutes") or 10)
    except Exception:
        clear_schedule()
        return
    now = time.time()
    when = time.strftime("%m-%d %H:%M", time.localtime(target)) if target > 0 else "?"
    # 太旧（超过一天）或者已经过点很久，都不该再动，直接作废
    if target <= 0 or now - target > SCHEDULE_MAX_AGE or target - now > SCHEDULE_MAX_AGE:
        LOG.warn(f"上次的定时任务（{when}）已经过期，作废")
        print(f"[跳过] 上次的定时任务（{when}）已经过期", flush=True)
        clear_schedule()
        return
    payload = saved.get("payload") or {}
    if not isinstance(payload, dict) or not payload:
        clear_schedule()
        return
    ok, msg = APP.scheduler.restore(target, payload, lead)
    if ok:
        LOG.info(f"重启恢复：{msg}")
        print(f"[恢复] {msg}（上次设的任务还在，接着守）", flush=True)
    else:
        LOG.warn(f"定时任务没能恢复：{msg}")
        print(f"[跳过] 定时任务没能恢复：{msg}", flush=True)
        clear_schedule()


def _open_server(host: str, preferred: int, tries: int = 12) -> tuple[ThreadingHTTPServer, int]:
    """起服务。首选端口被占就往后顺延。

    发给别人用时很现实：别人机器上 8765 说不定正被什么程序占着，
    原来那样直接抛 OSError 会闪退，黑色窗口连读都没读完就没了。
    """
    last: Exception | None = None
    for port in range(preferred, preferred + tries):
        try:
            return ThreadingHTTPServer((host, port), Handler), port
        except OSError as exc:
            last = exc
            LOG.warn(f"端口 {port} 被占用（{exc}），试下一个")
    raise RuntimeError(f"{preferred}~{preferred + tries - 1} 这些端口都起不来：{last}")


def _find_chromium() -> str | None:
    """找一个 Chromium 系浏览器（Edge / Chrome）。

    只有 Chromium 认 --autoplay-policy，Firefox 没有对应开关。
    """
    roots = []
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if base:
            roots.append(base)
    rel = (
        r"Microsoft\Edge\Application\msedge.exe",
        r"Google\Chrome\Application\chrome.exe",
    )
    for base in roots:
        for sub in rel:
            p = os.path.join(base, sub)
            if os.path.isfile(p):
                return p
    return None


def _open_ui(url: str) -> None:
    """打开界面，并让开场旁白一打开就出声。

    浏览器的自动播放策略默认禁止「有声自动播放」，除非用户在这个站点上
    已经有过交互记录。关掉它的开关是 --autoplay-policy=no-user-gesture-required，
    但这个参数只在浏览器进程启动时读一次：浏览器已经在跑，新参数会被忽略。
    所以这里配一个专用 profile（SeatGrabBrowser），保证每次都是我们自己
    拉起来的进程，参数一定生效。

    找不到 Edge/Chrome 就退回系统默认浏览器——那种情况下旁白可能被拦，
    页面里还有「开启声音」的兜底提示。
    """
    exe = _find_chromium()
    if exe:
        local = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        profile = os.path.join(local, "SeatGrabBrowser")
        args = [
            exe,
            f"--user-data-dir={profile}",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-features=msEdgeSidebarV2,msEdgeIdentityFRE",
            url,
        ]
        try:
            subprocess.Popen(
                args,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            LOG.info(f"用 {os.path.basename(exe)} 专用窗口打开：{url}")
            return
        except Exception as exc:
            LOG.warning(f"专用窗口起不来，改用默认浏览器：{exc}")
    webbrowser.open(url)


def _probe(port: int) -> str:
    """问一句「这个端口上是你吗」。

    返回 ours（是自己）/ other（端口被别人占着，但答的不是我们的页面）/
    closed（没人应答）。这台机器上没人监听的端口不是立刻拒绝而是连接超时，
    所以要区分开：closed 就不必再往后面的端口问了。
    """
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.45)
        try:
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            if resp.status != 200:
                return "other"
            head = resp.read(120000).decode("utf-8", "replace")
        finally:
            conn.close()
    except Exception:
        return "closed"
    # 标题在页面第 266 字节，一句话就能判断；iframe id 是第二道保险
    if "<title>图书馆座位助手</title>" in head or 'id="cxFrame"' in head:
        return "ours"
    return "other"


def _find_running(preferred: int, tries: int = 2) -> int | None:
    """看首选端口（以及顺延一个）上有没有已经在跑的自己。

    只探两个端口：真没人应答就停手，不然每个端口都要等一次超时，启动会变慢。
    """
    for port in range(preferred, preferred + tries):
        state = _probe(port)
        if state == "ours":
            return port
        if state == "closed":
            break
    return None


def main() -> int:
    global HOST, LAN_KEY

    CAPTURED.mkdir(parents=True, exist_ok=True)

    raw_args = sys.argv[1:]

    # 一键抢座模式：不开网页、不弹浏览器，直接读凭证开抢
    if any(a in ("--grab", "--oneclick", "-g") for a in raw_args):
        return run_oneclick()

    if not (WEB_DIR / "index.html").exists():
        print(f"缺少界面文件: {WEB_DIR / 'index.html'}", flush=True)
        return 1

    # 局域网模式：手机能开这个界面。开了就必须有访问码，
    # 否则同 Wi-Fi 的人可以直接调 /api/refresh 把微信凭证读走。
    lan = any(a in ("--lan", "--phone") for a in raw_args)
    if lan:
        HOST = "0.0.0.0"
        LAN_KEY = "".join(secrets.choice("0123456789") for _ in range(6))
    silent = bool(os.environ.get("SEATGRAB_NO_BROWSER")) or any(
        a == "--no-browser" for a in raw_args
    )

    print("=" * 60, flush=True)
    print("  阿蛋抢座助手", flush=True)
    print("=" * 60, flush=True)
    print(f"日志: {LOG_FILE}", flush=True)

    # 已经有一个实例在跑：直接开界面，不再起第二个。
    # Windows 允许多个进程用 SO_REUSEADDR 绑同一个端口，不会报「已被占用」，
    # 重复双击会静默叠出一堆服务，连接落到哪个进程还不一定——改了代码也不生效。
    running = _find_running(PORT)
    if running:
        url = f"http://127.0.0.1:{running}/"
        print("", flush=True)
        print(f"  程序已经在运行：{url}", flush=True)
        print("  这次不重复启动，直接给你打开界面。", flush=True)
        print("  想重启就先关掉原来那个黑色窗口，再双击本文件。", flush=True)
        if lan:
            print("", flush=True)
            print("  注意：手机访问要在「没有实例在跑」的情况下带 --lan 启动，", flush=True)
            print("  现在这个已经在跑的窗口不一定开了局域网。", flush=True)
        print("", flush=True)
        if not silent:
            _open_ui(url)
        return 3  # 约定：3 = 已经有实例在跑（启动.bat 认这个码，不显示「已退出」）

    try:
        server, port = _open_server(HOST, PORT)
    except Exception as exc:
        LOG.error(f"起服务失败：{exc}")
        print(f"\n  启动失败：{exc}", flush=True)
        print("  可能是安全软件拦了。试试右键「以管理员身份运行」。\n", flush=True)
        return 1
    if port != PORT:
        print(f"提示：{PORT} 端口被别的程序占用了，这次改用 {port}。", flush=True)
    url = f"http://127.0.0.1:{port}/"
    print(f"界面地址: {url}", flush=True)
    if lan:
        ip = _lan_ip()
        if ip:
            print("", flush=True)
            print(f"手机访问: http://{ip}:{port}/?k={LAN_KEY}", flush=True)
            print(f"  访问码 {LAN_KEY}：手机第一次打开这个链接就会记住，下次不用再输。", flush=True)
            print("  只在家里/宿舍这个 Wi-Fi 下有效，换了网络地址会变。", flush=True)
            print("", flush=True)
        else:
            print(f"手机访问: 没读到局域网 IP，确认电脑连着 Wi-Fi。访问码 {LAN_KEY}", flush=True)
    print("关闭这个窗口就会停止运行。\n", flush=True)

    # 上次没做完的定时任务先接回来，再开始读凭证
    _restore_schedule()

    # 凭证看护：到期前推送提醒；有定时任务时自己续期（不用半夜起床）
    APP.guard.start()

    # 登录放到后台做，界面先出来，避免等待时一片空白。
    # 这里必须 force_read=False：启动时绝不退微信。用户睡前很可能正把图书馆
    # 页面开着等它自己续期，退一次就把自动续期引擎杀了，第二天必然失效。
    threading.Thread(
        target=lambda: APP.refresh(use_disk_first=True, force_read=False), daemon=True
    ).start()

    if not silent:
        threading.Timer(1.0, lambda: _open_ui(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
