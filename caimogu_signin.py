#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
采蘑菇论坛（caimogu.cc）自动签到脚本
功能：每天自动在指定圈子板块回复若干帖子，获取活跃度

用法：
  python caimogu_signin.py            执行自动签到（源码版默认）
  python caimogu_signin.py --gui      打开图形界面（源码版）
  python caimogu_signin.py --auto     执行自动签到（开机自启后台模式）
  python caimogu_signin.py --login    配置登录（浏览器手动登录，兜底）
  python caimogu_signin.py --set-ai   设置 Key、接口地址与模型（控制台流程）
  python caimogu_signin.py --set-creds 设置自动登录的账号密码（DPAPI 加密）
  python caimogu_signin.py --clear-creds 删除保存的登录凭证
  python caimogu_signin.py --test     测试评论生成效果
  python caimogu_signin.py --help     显示帮助
  exe 双击                           直接打开图形界面（打包版）
"""

import json
import os
import re
import random
import time
import sys
import logging
import queue
import threading
import ctypes
from ctypes import wintypes
from urllib.parse import urlsplit
from datetime import datetime, date, timedelta
from pathlib import Path

try:
    import msvcrt
except ImportError:
    msvcrt = None

# ============================================================
#  1. 路径与常量
# ============================================================

VERSION = "3.7.1"

if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(sys.executable).parent.absolute()
else:
    SCRIPT_DIR = Path(__file__).parent.absolute()

PATHS = {
    "config":  SCRIPT_DIR / "config.json",
    "auth":    SCRIPT_DIR / "auth_state.json",
    "auth_enc": SCRIPT_DIR / "auth_state.enc",
    "api_key_enc": SCRIPT_DIR / "api_key.enc",
    "creds_enc": SCRIPT_DIR / "creds.enc",
    "replied": SCRIPT_DIR / "replied_posts.json",
    "log":     SCRIPT_DIR / "signin_log.txt",
    "lock":    SCRIPT_DIR / "signin.lock",
}

# 令牌剩余天数 ≤ 该值时提前自动续登（站点令牌固定 7 天，不会因使用而滚动续期）
AUTO_LOGIN_THRESHOLD_DAYS = 3

SECURE_MAGIC = b"CMGSEC1"
SECURE_DESCRIPTION = "caimogu-auto-signin"

if os.name == "nt":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_byte)),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
else:
    _DATA_BLOB = None
    _crypt32 = None
    _kernel32 = None


def _blob_from_bytes(data):
    raw = bytes(data)
    buf = ctypes.create_string_buffer(raw, len(raw) + 1)
    return _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))


def _blob_to_bytes(blob):
    if not blob or not blob.pbData:
        return b""
    return ctypes.string_at(blob.pbData, blob.cbData)


def _free_blob(blob):
    if blob and blob.pbData and _kernel32 is not None:
        _kernel32.LocalFree(blob.pbData)


def _protect_bytes(data):
    if _crypt32 is None:
        raise RuntimeError("DPAPI 加密仅在 Windows 上可用")
    in_blob = _blob_from_bytes(data)
    out_blob = _DATA_BLOB()
    try:
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            SECURE_DESCRIPTION,
            None,
            None,
            None,
            0,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return _blob_to_bytes(out_blob)
    finally:
        _free_blob(out_blob)


def _unprotect_bytes(data):
    if _crypt32 is None:
        raise RuntimeError("DPAPI 解密仅在 Windows 上可用")
    in_blob = _blob_from_bytes(data)
    out_blob = _DATA_BLOB()
    try:
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return _blob_to_bytes(out_blob)
    finally:
        _free_blob(out_blob)


def _current_user_sid():
    """获取当前用户 SID（whoami /user 解析，失败返回 None）"""
    import subprocess
    try:
        result = subprocess.run(
            ["whoami", "/user", "/fo", "csv"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            lines = result.stdout.strip().splitlines()
            if len(lines) >= 2:
                sid = lines[1].rsplit(",", 1)[-1].strip().strip('"')
                if sid.startswith("S-1-"):
                    return sid
    except Exception:
        pass
    return None


def _tighten_file_acl(path):
    """移除继承 ACL，仅保留当前用户/SYSTEM/管理员完全控制。

    加密文件每次都通过 tmp+replace 重新创建，会重新继承目录的宽权限，
    所以每次写入后都要收紧。失败只记告警：DPAPI 已绑定当前用户，不影响安全。
    """
    if os.name != "nt":
        return
    import subprocess
    sid = _current_user_sid()
    if sid:
        user_ref = "*" + sid
    else:
        user = (os.environ.get("USERDOMAIN", "") + "\\" +
                os.environ.get("USERNAME", "")).strip("\\")
        if not user:
            return
        user_ref = user
    cmd = [
        "icacls", str(path), "/inheritance:r",
        "/grant:r", user_ref + ":F",
        "/grant:r", "*S-1-5-18:F",
        "/grant:r", "*S-1-5-32-544:F",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            logging.getLogger("caimogu").warning(
                "收紧加密文件权限失败(可忽略，DPAPI 仍绑定当前用户): %s",
                (result.stderr or result.stdout).strip())
    except Exception as e:
        logging.getLogger("caimogu").warning("收紧加密文件权限失败(可忽略): %s", e)


def _secure_write_bytes(path, data):
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        with tmp_path.open("wb") as f:
            f.write(SECURE_MAGIC + _protect_bytes(data))
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    _tighten_file_acl(path)


def _secure_read_bytes(path):
    blob = path.read_bytes()
    if not blob.startswith(SECURE_MAGIC):
        raise ValueError("不支持的加密文件格式")
    return _unprotect_bytes(blob[len(SECURE_MAGIC):])


def _secure_write_text(path, text):
    _secure_write_bytes(path, (text or "").encode("utf-8"))


def _secure_read_text(path):
    return _secure_read_bytes(path).decode("utf-8")


def _is_caimogu_host(host):
    host = (host or "").lower().rstrip(".").lstrip(".")
    return host == "caimogu.cc" or host.endswith(".caimogu.cc")


# 站点功能 Cookie 白名单：登录令牌 + 站点标识。
# .caimogu.cc 域下其余 Cookie 基本都是第三方统计/广告（百度统计、Clarity、AdSense 等）
AUTH_COOKIE_WHITELIST = {"cmg_token", "CAIMOGU"}


def sanitize_storage_state(state):
    """只保留采蘑菇域名的 Cookie 和 Origin；Cookie 进一步收敛到站点功能白名单。

    白名单一条都匹配不到时回退为仅域过滤，避免站点更换 Cookie 名后丢登录。
    """
    if not isinstance(state, dict):
        return {}

    cookies = [
        c for c in state.get("cookies", [])
        if isinstance(c, dict) and _is_caimogu_host(c.get("domain", ""))
    ]
    whitelisted = [c for c in cookies if c.get("name") in AUTH_COOKIE_WHITELIST]
    if whitelisted:
        cookies = whitelisted

    origins = []
    for entry in state.get("origins", []):
        if not isinstance(entry, dict):
            continue
        origin = entry.get("origin", "") or ""
        host = urlsplit(origin).hostname if "://" in origin else origin
        if _is_caimogu_host(host):
            origins.append(entry)

    result = dict(state)
    result["cookies"] = cookies
    result["origins"] = origins
    return result


def save_api_key(api_key):
    _secure_write_text(PATHS["api_key_enc"], api_key)


def get_api_key(config=None):
    env_key = (os.environ.get("CAIMOGU_AI_API_KEY", "")
               or os.environ.get("CAIMOGU_DEEPSEEK_API_KEY", "")).strip()
    if env_key:
        return env_key

    if PATHS["api_key_enc"].exists():
        try:
            return _secure_read_text(PATHS["api_key_enc"]).strip()
        except Exception as e:
            logging.getLogger("caimogu").warning("读取加密 API Key 失败: %s", e)
            return ""

    legacy = ((config or {}).get("ai_api_key")
              or (config or {}).get("deepseek_api_key") or "").strip()
    if legacy:
        try:
            save_api_key(legacy)
            config["ai_api_key"] = ""
            config.pop("deepseek_api_key", None)
            save_json(PATHS["config"], config)
        except Exception as e:
            logging.getLogger("caimogu").warning("迁移明文 API Key 失败: %s", e)
        return legacy
    return ""


def save_auth_state(state):
    sanitized = sanitize_storage_state(state)
    new_names = {c.get("name") for c in sanitized.get("cookies", [])
                 if isinstance(c, dict)}
    if "cmg_token" not in new_names and PATHS["auth_enc"].exists():
        # 防御：会话失效被服务端清空 Cookie 时，避免用空登录态洗白本地仍有令牌的文件
        old = load_auth_state() or {}
        old_names = {c.get("name") for c in old.get("cookies", [])
                     if isinstance(c, dict)}
        if "cmg_token" in old_names:
            logging.getLogger("caimogu").warning(
                "新登录状态缺少 cmg_token，已拒绝覆盖现有 auth_state.enc")
            return False
    _secure_write_bytes(
        PATHS["auth_enc"],
        json.dumps(sanitized, ensure_ascii=False).encode("utf-8"),
    )
    try:
        if PATHS["auth"].exists():
            PATHS["auth"].unlink()
    except Exception:
        pass
    return True


def load_auth_state():
    """读取加密登录状态；旧明文文件会迁移后删除。"""
    if PATHS["auth_enc"].exists():
        try:
            raw = _secure_read_bytes(PATHS["auth_enc"])
            return json.loads(raw.decode("utf-8"))
        except Exception as e:
            logging.getLogger("caimogu").warning("读取加密登录状态失败: %s", e)
            return None

    if PATHS["auth"].exists():
        try:
            state = json.loads(PATHS["auth"].read_text(encoding="utf-8"))
        except Exception as e:
            logging.getLogger("caimogu").warning("读取旧登录状态失败: %s", e)
            return None
        sanitized = sanitize_storage_state(state)
        save_auth_state(sanitized)
        return sanitized

    return None


def has_auth_state():
    return PATHS["auth_enc"].exists() or PATHS["auth"].exists()


# ============================================================
#  1.5 登录凭证（账号密码）加密存储
# ============================================================

def save_creds(account, password):
    """加密保存登录凭证（账号+密码）

    与 api_key.enc 完全同机制：DPAPI 绑定当前 Windows 用户 + ACL 收紧。
    绝不写入 config.json。
    """
    payload = json.dumps(
        {"account": (account or "").strip(), "password": password or ""},
        ensure_ascii=False,
    )
    _secure_write_bytes(PATHS["creds_enc"], payload.encode("utf-8"))


def load_creds():
    """读取加密凭证，返回 (account, password)；未配置或解密失败返回 ("", "")"""
    if not PATHS["creds_enc"].exists():
        return "", ""
    try:
        data = json.loads(_secure_read_bytes(PATHS["creds_enc"]).decode("utf-8"))
        return data.get("account", ""), data.get("password", "")
    except Exception as e:
        logging.getLogger("caimogu").warning("读取加密登录凭证失败: %s", e)
        return "", ""


def has_creds():
    return PATHS["creds_enc"].exists()


def clear_creds():
    try:
        PATHS["creds_enc"].unlink(missing_ok=True)
    except Exception as e:
        logging.getLogger("caimogu").warning("删除登录凭证失败: %s", e)


def _migrate_config_secret(config):
    legacy = ((config.get("ai_api_key") or "").strip()
              or (config.get("deepseek_api_key") or "").strip())
    if not legacy:
        return
    if PATHS["api_key_enc"].exists():
        logging.getLogger("caimogu").warning("检测到旧明文 API Key，但已有加密 Key，已忽略旧值")
    else:
        try:
            save_api_key(legacy)
        except Exception as e:
            logging.getLogger("caimogu").warning("加密 API Key 失败: %s", e)
            return
    config["ai_api_key"] = ""
    config.pop("deepseek_api_key", None)
    save_json(PATHS["config"], config)


def _rename_legacy_ai_keys(config):
    """V3.5.1: deepseek_* 旧键名迁移为 ai_*（接口本身是通用 OpenAI 兼容，不止 DeepSeek）"""
    changed = False
    for old_key, new_key in (("deepseek_api_key", "ai_api_key"),
                             ("deepseek_base_url", "ai_base_url"),
                             ("deepseek_model", "ai_model")):
        if old_key in config:
            if not (config.get(new_key) or "").strip():
                config[new_key] = config.get(old_key)
            config.pop(old_key, None)
            changed = True
    if changed:
        try:
            save_json(PATHS["config"], config)
        except Exception as e:
            logging.getLogger("caimogu").warning("旧键名迁移保存失败: %s", e)

# 免安装版优先使用程序目录旁边的 Playwright 浏览器；
# 否则显式指向系统 ms-playwright 缓存目录——Playwright>=1.62 在 PyInstaller
# frozen 模式下会 setdefault("PLAYWRIGHT_BROWSERS_PATH", "0")，导致去 _MEI
# 临时目录的 package/.local-browsers 找 chrome.exe 而启动失败。
def _resolve_playwright_browsers_dir():
    local_appdata = os.environ.get(
        "LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    for cand in (SCRIPT_DIR / "playwright-browsers",
                 Path(local_appdata) / "ms-playwright"):
        try:
            if cand.is_dir() and any(cand.glob("chromium-*")):
                return cand
        except OSError:
            continue
    return None

_playwright_browsers_dir = _resolve_playwright_browsers_dir()
if _playwright_browsers_dir is not None:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_playwright_browsers_dir)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36",
]

VIEWPORT_SIZES = [
    {"width": 1280, "height": 720},
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 800},
    {"width": 1536, "height": 864},
]

DEFAULT_CONFIG = {
    "circle_url": "https://www.caimogu.cc/circle/492.html",
    "reply_count": 3,
    "min_delay": 8,
    "max_delay": 20,
    "headless": True,
    "page_timeout_ms": 90000,
    "ai_base_url": "https://api.deepseek.com/v1",
    "ai_model": "deepseek-chat",
}

# 页面选择器集中定义（顺序敏感，勿随意调整）
SELECTORS = {
    "post_item":  ".list-container .list .item",
    "post_title": ".title",
    "content": (
        ".post-content", ".content", ".detail-content",
        ".post-body", ".text", ".post-detail-content",
    ),
    "editor": (
        ".ql-editor",
        "#editor .ql-editor",
        ".editor .ql-editor",
        ".comment-editor .ql-editor",
        "[contenteditable='true']",
    ),
    "reply_btn": (
        ".btn-reply-root", ".btn-reply", ".reply-btn",
        'a:has-text("回复")', 'button:has-text("回复")',
    ),
    "submit": (
        ".btn-reply-root",
        'button:has-text("回复")',
        'button:has-text("发表")',
        'button:has-text("提交")',
        ".submit-btn",
        ".btn-publish",
        ".btn-send",
        'input[type="submit"]',
    ),
    "error": ".error, .alert, .toast-error, .msg-error",
    "login_link": 'a[href*="login"]',
}

SKIP_PIN_KEYWORDS = ["圈规", "答题系统反馈", "新圈规", "不允许乱转"]

# ============================================================
#  2. 关键词提取与过滤常量
# ============================================================

_MEANINGLESS_PREFIXES = [
    '大家来展示一下', '有没有人遇到', '求推荐几款', '请问一下大家',
    '大家来', '有没有人', '求推荐', '请问', '求教', '求助',
    '各位大佬', '大佬们', '各位', '有没有', '谁知道', '今天',
]

_MEANINGLESS_SUFFIXES = [
    '分享一下好运', '分享一下', '的效果吧', '效果吧', '的问题求助',
    '求助', '分享', '效果', '吧', '呢', '啊', '吗', '哦', '哈', '了',
]

_BAD_PARTS = ['一下', '目前', '有没有', '谁知道', '大家来', '展示', '这个游戏', '好玩的单']

# 强禁词：全局过滤，出现即判废
_HARD_BANNED_PARTS = [
    "感谢分享", "支持一下", "学到了", "坐等后续", "确实如此",
    "期待更新", "前排围观", "有道理", "这波可以",
    "说得好", "支持楼主", "码住", "马克", "蹲一个靠谱",
    "666", "顶一下", "水帖", "占楼", "路过", "沙发",
    "学习了", "感谢楼", "谢谢分享", "辛苦了",
]

# 弱检测词：仅在评论开头出现时才过滤，避免误杀正文正常提及
_WEAK_BANNED_PREFIXES = [
    "值得讨论", "内容质量", "参考价值", "信息量", "不错",
    "挺有意思", "有道理",
]

# 兼容旧引用
_BANNED_COMMENT_PARTS = _HARD_BANNED_PARTS

_SKIP_TITLE_PATTERNS = [
    r'^\s*签到\s*$', r'每日签到', r'打卡', r'水帖', r'路过',
    r'顶一下', r'冒个泡', r'有人吗', r'随便聊聊', r'无内容',
]

_DETAIL_STOP_WORDS = [
    "这个", "那个", "什么", "一下", "一个", "不是", "就是", "可以", "感觉",
    "真的", "然后", "还是", "已经", "自己", "大家", "楼主", "帖子", "内容",
    "回复", "签到", "每日", "今天", "有人", "有没有", "为什么", "怎么",
    "分享", "看看", "求助", "推荐", "问题"
]

_DEFAULT_DETAIL_PATTERNS = [
    r'多次.{0,3}换导演', r'换导演', r'剧本调整',
    r'特效.{0,8}看不清怪', r'特效.{0,8}看不清',
    r'节奏慢', r'开放世界', r'草元素', r'新地图',
    r'雨天场景', r'反光', r'窗口.{0,4}消失', r'错误提示',
    r'最后一发', r'蓝光',
    r'登录.{0,3}闪退', r'刷图.{0,3}效果', r'抽卡.{0,3}出货',
    r'版本.{0,3}更新', r'画面.{0,3}(绝|糊|卡|舒服|清楚)',
    r'真人.{0,3}电影', r'单机.{0,3}游戏', r'取消', r'延期',
    r'报错', r'卡住', r'掉帧', r'联机', r'存档', r'补丁'
]


_REPLY_TEMPLATES = {
    "help": [
        "{d}这步最怕没提示，官方给个说明能省不少事",
        "{d}看着像兼容性问题，等个补丁估计就好了，先别折腾",
        "{d}这类问题八成得等补丁，清缓存重装可以试但别抱太大希望",
        "{d}要是能稳定复现就好办了，就怕随机触发排查到崩溃",
        "{d}这种问题最恶心，没报错没日志，只能盲猜",
        "我猜{d}是源头，楼主试试把这步跳过看会不会好",
        "{d}这情况先别急着重装，试试自带的修复功能",
        "{d}能每次都触发吗？如果随机出现的话大概率是内存泄漏",
    ],
    "regret": [
        "{d}可惜了，等了这么久就这结局，感觉之前的期待全白费了",
        "看到{d}被砍说实话挺难受的，毕竟关注了那么长时间",
        "{d}这种结局最搞心态，投入的精力直接打水漂",
        "又是{d}这一刀，怎么感觉最近好项目都活不下来",
        "{d}到这步戛然而止，就问之前预热的意义在哪",
        "说实话{d}这消息一点缓冲都没有，太突然了",
        "{d}这种收场方式真的让人不想再关注新项目了",
        "卡在{d}收尾，怎么说呢，期待越大失望越大吧",
    ],
    "update": [
        "{d}方向没问题，就是别最后又缩水，不然期待全落空",
        "{d}这块如果能影响玩法就好了，别只换皮不换骨",
        "说实话{d}这改动我挺期待的，就怕实装之后又是另一回事",
        "{d}看着有诚意，但执行力度才是关键，别光说不练",
        "{d}这个改动要是真能落地就舒服了，就怕砍一半",
        "我比较担心{d}会不会影响平衡，到时候又是一波调整",
        "{d}方向是对的，就怕优化跟不上，先观望吧",
        "光看{d}描述还行，等实机出来再判断，现在说啥都早",
    ],
    "recommend": [
        "{d}这个偏好挺明确，对口的作品其实不少，挑口碑稳的入",
        "按{d}这个方向找准没错，能少踩不少坑",
        "{d}要是再耐玩一点就好了，不然选择面确实窄",
        "说到{d}，我第一个想到的就是那几个老牌作品，稳",
        "{d}这个需求其实挺好满足的，就是看你想不想接受老画面",
        "{d}按这个标准筛的话选择面会窄不少，但质量有保障",
        "{d}这个方向的作品肝度普遍不低，主要看你时间够不够",
        "单看{d}这个要求，能排掉一大批了，剩下的都还行",
    ],
    "luck": [
        "{d}这运气没谁了，人比人气死人，非酋看了直接自闭",
        "看到{d}这种结果只能说差距太大，没法比",
        "{d}这波属实离谱，非酋看了只有酸的份",
        "这种{d}截图最容易劝人手痒，看着就想去抽一发",
        "{d}比玄学还刺激，差一点就反转了，运气这东西真没道理",
        "看到{d}瞬间理解什么叫非酋不配拥有快乐",
        "{d}这波操作妥妥的欧皇附体，建议去买彩票",
        "单看{d}就知道这运气逆天，保底玩家的心在滴血",
    ],
    "media": [
        "{d}这块改编好了是神作，改砸了就是灾难，风险太大",
        "说到{d}，我觉得选角比剧情更决定成败，别只靠阵容",
        "{d}这种设定搬到银幕上观众接不接受是个大问题",
        "{d}改编的难点就在这，原著粉肯定会盯着不放",
        "我比较担心{d}会不会为了大众化把核心改没了",
        "{d}这个点处理不好整部就散了，不能只靠噱头",
        "说实话{d}看着就压力大，改编这种东西吃力不讨好",
        "{d}方向比噱头重要，别到时候光有阵容没有内容",
    ],
    "rumor": [
        "{d}如果消息属实后续影响应该不小，但先等官方回应吧",
        "{d}这种爆料看看就好，别太早下结论，之前翻车的还少吗",
        "说实话{d}现在信息还有限，等正式消息比较稳",
        "{d}如果是真的那确实炸裂，就怕最后又辟谣",
        "{d}这种传闻我持观望态度，毕竟消息来源太模糊了",
        "看到{d}先别激动，等实锤再说，假爆料太多了",
        "{d}要是真延了那影响可太大了，但我赌大概率是误传",
        "单看{d}这爆料可信度一般，等个官方公告比较靠谱",
    ],
    "sales": [
        "{d}这成绩放在同类里已经不错了，说明玩家反馈还可以",
        "{d}销量能起来说明确实有竞争力，后续能不能保持才是关键",
        "说实话{d}这数据比预期好，看来口碑发酵起作用了",
        "{d}这成绩不算意外，毕竟前期宣发到位了",
        "{d}后续热度能不能稳住才重要，别又是一波流",
        "看到{d}我觉得这个类型还是有市场的，别家可以跟进了",
        "{d}这数据说明玩家用脚投票了，质量说话比营销管用",
        "单看{d}确实亮眼，但长线运营才是考验，别高兴太早",
    ],
    "normal": [
        "{d}这块我比较在意，处理好了体验会好不少",
        "说实话{d}这方向挺有意思的，之前没往这方面想过",
        "{d}如果能落地的话影响会很明显，先观望吧",
        "我比较担心{d}会不会有隐藏问题，等实测再说",
        "{d}这个切入点挺新颖的，细想确实值得琢磨",
        "看到{d}我觉得可以期待一下，就怕最后虎头蛇尾",
        "{d}细想的话影响挺深远的，不只是表面上那么简单",
        "说到{d}，这确实是个容易被忽略的点，平时很少人提",
    ],
}

# 无细节通用模板：提取不到可靠细节时兜底，避免"专有名词+生硬拼接"（V3.3-gamma）
_REPLY_TEMPLATES_GENERIC = {
    "help": [
        "这问题八成出在兼容性上，等官方补丁比瞎折腾强",
        "没报错没日志最难排查，只能一步步排除硬件软件了",
        "先试试验证文件完整性，还不行就只能等补丁了",
        "这种随机触发的bug最烦，复现都难，官方修起来也慢",
    ],
    "regret": [
        "等了这么久就这结局，前面的期待基本白费了",
        "消息一点缓冲都没有，太突然了，可惜了",
        "又是好项目没了，最近这种事见得太多了",
        "这收场方式真让人不想再关注新企划了",
    ],
    "update": [
        "光看更新描述判断不了啥，等实机表现再说",
        "每次更新都说大改，就怕实装缩水一半",
        "方向听着是对的，执行力度才是关键，先观望",
        "更新内容是好，就怕优化跟不上白搭",
    ],
    "recommend": [
        "这类型口碑稳的作品不少，主要看你能接受什么画风",
        "按这个需求筛，选择面不宽但质量都有保障",
        "老作品先入坑最稳，踩坑概率小很多",
        "别只盯着新作，有些老作品现在看依然能打",
    ],
    "luck": [
        "这运气真没谁了，非酋看了得直接自闭",
        "运气这东西真没道理，羡慕都羡慕不来",
        "差一点就反转了，这波刺激程度堪比买彩票",
        "欧皇附体建议直接去买彩票，非酋只有酸的份",
    ],
    "media": [
        "改编好了是神作改砸是灾难，风险真不小",
        "选角比剧情更决定成败，别只靠阵容堆噱头",
        "原著粉肯定会盯着改编细节不放，压力真大",
        "最怕为了大众化把核心设定改得面目全非",
    ],
    "rumor": [
        "爆料先让子弹飞一会，等实锤再激动也不迟",
        "这种消息来源模糊的，看看就好别太当真",
        "之前翻车的爆料还少吗，先持观望态度稳一点",
        "要是真的影响确实大，但我赌大概率是误传",
    ],
    "sales": [
        "这成绩放同类里算能打的，说明玩家反馈确实好",
        "销量起来了后续能不能保持才是关键",
        "玩家用脚投票最实在，质量说话比营销管用",
        "首周数据亮眼不稀奇，长线运营才是真考验",
    ],
    "normal": [
        "先观望吧，等信息多一点再下判断也不迟",
        "方向看着是不错，就怕最后又虎头蛇尾",
        "细节处理好了体验会好不少，等实测再说",
        "这事的影响比表面看起来大，值得留意后续",
    ],
}

# 同义词库：仅替换描述词，不替换功能词（应该/还是/建议等会导致语义变怪）
_SYNONYMS = {
    "看着": ["感觉", "瞧着"],
    "确实": ["真的", "属实"],
    "挺": ["蛮", "相当"],
    "有点": ["略微", "稍许"],
    "不过": ["但是", "然而"],
    "其实": ["说到底", "老实说"],
    "觉得": ["感觉", "认为"],
    "不错": ["还行", "可以"],
    "关键": ["重要", "核心"],
    "挺可惜": ["蛮遗憾", "挺遗憾"],
    "说实话": ["老实讲", "说真的"],
    "属实离谱": ["太夸张", "太离谱"],
}

# ============================================================
#  3. JSON 工具函数
# ============================================================

def load_json(path, default):
    """读取 JSON 文件，出错时返回 default"""
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, IOError):
        return default


def save_json(path, data):
    """原子写入 JSON 文件，避免程序中断导致 JSON 损坏"""
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


class SingleInstanceLock:
    """Windows 单实例锁，防止多个签到进程同时运行"""

    def __init__(self, lock_path):
        self.lock_path = str(lock_path)
        self._fh = None

    def acquire(self):
        if msvcrt is None:
            return True
        try:
            self._fh = open(self.lock_path, "w")
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except (OSError, IOError):
            if self._fh:
                self._fh.close()
                self._fh = None
            return False

    def release(self):
        if msvcrt is None or self._fh is None:
            return
        try:
            self._fh.seek(0)
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            self._fh.close()
        except Exception:
            pass
        finally:
            self._fh = None
            try:
                os.unlink(self.lock_path)
            except Exception:
                pass


# ============================================================
#  4. 日志
# ============================================================

def setup_logging():
    """配置日志（同时输出到文件和控制台），按大小轮转"""
    from logging.handlers import RotatingFileHandler
    logger = logging.getLogger("caimogu")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = RotatingFileHandler(
        str(PATHS["log"]), maxBytes=1024*1024, backupCount=1, encoding='utf-8'
    )
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    return logger

# ============================================================
#  5. 配置与执行记录
# ============================================================

def validate_config(config):
    """校验配置参数合法性，返回修正后的 config"""
    try:
        rc = int(config.get("reply_count", 3))
        config["reply_count"] = max(1, min(rc, 20))
    except (TypeError, ValueError):
        config["reply_count"] = 3

    try:
        mind = int(config.get("min_delay", 8))
        maxd = int(config.get("max_delay", 20))
        if mind < 1: mind = 1
        if maxd < mind: maxd = mind
        config["min_delay"] = mind
        config["max_delay"] = maxd
    except (TypeError, ValueError):
        config["min_delay"] = 8
        config["max_delay"] = 20

    try:
        pt = int(config.get("page_timeout_ms", 90000))
        config["page_timeout_ms"] = max(10000, pt)
    except (TypeError, ValueError):
        config["page_timeout_ms"] = 90000

    url = config.get("circle_url", "")
    if not url or not url.startswith("http"):
        config["circle_url"] = DEFAULT_CONFIG["circle_url"]

    return config


def load_config():
    """加载配置，不存在则自动创建默认配置"""
    if not PATHS["config"].exists():
        config = DEFAULT_CONFIG.copy()
        save_json(PATHS["config"], config)
        return config
    # 必须在合并默认值之前迁移旧键名，否则 DEFAULT_CONFIG 预填的
    # ai_base_url 会被误认为用户已设置，导致旧配置值被默认值覆盖
    user_cfg = load_json(PATHS["config"], {})
    _rename_legacy_ai_keys(user_cfg)
    config = DEFAULT_CONFIG.copy()
    config.update(user_cfg)
    config = validate_config(config)
    _migrate_config_secret(config)
    return config


def get_today_reply_count():
    """获取今天已成功回复的数量（基于已确认 SUCCESS 的帖子 ID）"""
    return len(get_today_replied_ids())


def get_today_replied_ids():
    """获取今天已回复的帖子ID列表，防止中断后重复回复

    以 today_post_ids_date 为准（V3.2.2 及更早版本无此字段，
    遗留的 today_post_ids 可能堆积历史 ID，此时按空处理）
    """
    data = load_json(PATHS["replied"], {})
    today = date.today().isoformat()
    if data.get("last_run_date") == today and data.get("today_post_ids_date") == today:
        return data.get("today_post_ids", [])
    return []


def get_replied_history():
    """获取最近30天内已回复过的帖子ID集合，防止跨天重复回复"""
    data = load_json(PATHS["replied"], {})
    history = data.get("replied_history", {})
    cutoff = (date.today() - timedelta(days=30)).isoformat()
    return {pid for pid, dt in history.items() if dt >= cutoff}


def normalize_post_id(url):
    """从帖子 URL 中提取稳定数字 ID，提取失败时返回去斜杠 URL"""
    m = re.search(r'/(\d+)\.html', url)
    if m:
        return m.group(1)
    return url.rstrip('/').split('/')[-1]


def page_url_matches_post_id(page_url, post_id):
    """判断当前页面 URL 是否对应当前帖子 ID，避免在旧页面上误操作。"""
    if not page_url or not post_id:
        return False
    try:
        return normalize_post_id(page_url) == normalize_post_id(str(post_id))
    except Exception:
        return False


def page_url_is_user_settings(page_url):
    """判断当前 URL 是否为已登录可访问的用户设置页。"""
    if not page_url:
        return False
    url_lower = page_url.lower()
    return ("/user/my/setting" in url_lower or "/user/setting" in url_lower) \
        and "login" not in url_lower


def editor_text_matches(actual, expected):
    """判断编辑器里的实际文本是否与预期评论一致。"""
    return _normalize_comment(actual or "") == _normalize_comment(expected or "")


def get_unknown_posts():
    """获取3天内状态未知的帖子（超过3天的标记为 EXPIRED 并清理）

    UNKNOWN 生命周期：
    - 0-3天：可验证（由调用方在遍历帖子时自动检查）
    - 超过3天：EXPIRED，自动清理避免长期悬挂
    """
    data = load_json(PATHS["replied"], {})
    unknown = data.get("unknown_posts", {})
    cutoff = (date.today() - timedelta(days=3)).isoformat()

    active = {}
    expired = []
    for pid, info in unknown.items():
        post_date = info.get("date", "")
        if post_date >= cutoff:
            active[pid] = info
        else:
            expired.append(pid)

    if expired:
        for pid in expired:
            unknown.pop(pid, None)
        data["unknown_posts"] = unknown
        save_json(PATHS["replied"], data)

    return active


def mark_today_progress(post_count, reply_count, post_id=None, result=None, comment=None):
    """记录进度，避免中断后重复回复；同时保存帖子ID和历史记录

    result: True=成功(记入history)；其他值不写帖子级数据（挂起记录由 mark_pending_verify 负责）
    comment: 保留参数兼容旧调用，V3.3 起不再在此写 unknown_posts
    """
    data = load_json(PATHS["replied"], {})
    today = date.today().isoformat()
    data["last_run_date"] = today
    data["last_run_posts"] = post_count
    data["last_run_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["status"] = "running" if post_count < reply_count else "done"

    # 进入新的一天时清空历史遗留的 today_post_ids（修复堆积 bug）
    if data.get("today_post_ids_date") != today:
        data["today_post_ids"] = []
        data["today_post_ids_date"] = today

    if post_id:
        # 处理成功状态
        if result is True:
            ids = data.get("today_post_ids", [])
            if post_id not in ids:
                ids.append(post_id)
            data["today_post_ids"] = ids

            # 更新历史记录
            history = data.get("replied_history", {})
            history[post_id] = today
            # 清理超过30天的旧记录
            cutoff = (date.today() - timedelta(days=30)).isoformat()
            history = {pid: dt for pid, dt in history.items() if dt >= cutoff}
            data["replied_history"] = history

            # 成功后清理该帖的挂起记录
            unknown = data.get("unknown_posts", {})
            unknown.pop(post_id, None)
            data["unknown_posts"] = unknown

    save_json(PATHS["replied"], data)


def mark_pending_verify(post_id, post_url, title, comment, reason, attempts=1,
                        previous_status=None):
    """记录待验证帖子：已执行过提交但无法确认结果，下次运行优先验证

    沿用 unknown_posts 字段存储（不迁移数据结构），status=pending_verify
    与旧版 pending_review 记录兼容共存，恢复时都走验证流程。
    reason: "timeout"=验证超时 / "auth_expired"=提交后登录失效
    """
    data = load_json(PATHS["replied"], {})
    pending = data.get("unknown_posts", {})
    entry = {
        "date": date.today().isoformat(),
        "url": post_url,
        "title": (title or "")[:80],
        "comment": comment or "",
        "status": "pending_verify",
        "reason": reason,
        "attempts": attempts,
    }
    if previous_status:
        entry["previous_status"] = previous_status
    pending[post_id] = entry
    data["unknown_posts"] = pending
    save_json(PATHS["replied"], data)
    return entry


def pending_origin_status(entry):
    """从挂起记录推导其来源事件状态，用于恢复记录的 previous_status"""
    if not entry:
        return None
    prev = entry.get("previous_status")
    if prev:
        return prev
    if entry.get("reason") == "auth_expired":
        return "AUTH_EXPIRED"
    return "UNKNOWN"


def mark_done_today(post_count):
    """标记今天签到完成"""
    data = load_json(PATHS["replied"], {})
    data["last_run_date"] = date.today().isoformat()
    data["last_run_posts"] = post_count
    data["last_run_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["status"] = "done"
    save_json(PATHS["replied"], data)

# ============================================================
#  6. 评论生成（纯逻辑，不涉及页面操作）
# ============================================================

def _comment_len(text):
    """计算评论有效字数"""
    return len(re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', text))


def _normalize_comment(text):
    """清理评论，避免过度模板化和超长"""
    text = re.sub(r'\s+', '', text)
    text = text.strip('，。！？!?、；; ')
    return text


def detect_title_type(title):
    """粗略判断帖子类型，用于生成更贴合标题的回复"""
    # V3.5.1：砍/崩/凉收紧为词组——单字会误吞"砍树采集""崩溃求助""凉爽画风"等游戏语境
    if re.search(r'取消|砍掉|砍了|被砍|腰斩|延期|跳票|停服|下架|暴死|失败|崩了|崩盘|凉了|凉透', title):
        return "regret"
    if re.search(r'求助|请问|有没有|怎么|如何|为啥|为什么|闪退|报错|问题|卡住', title):
        return "help"
    if re.search(r'爆料|传闻|泄露|消息人士|据说|内部消息|疑似|可能延期|或将于', title):
        return "rumor"
    if re.search(r'销量|销售额|突破|万套|百万|销量榜|成绩|首周|月销|出货量', title):
        return "sales"
    if re.search(r'更新|版本|补丁|改动|上线|发布|公布|官宣|新增', title):
        return "update"
    if re.search(r'推荐|安利|好玩|入坑|值得买吗|买不买', title):
        return "recommend"
    if re.search(r'抽卡|出货|晒|欧|非|运气|掉落', title):
        return "luck"
    if re.search(r'电影|剧|漫威|动画|漫画|主创|演员', title):
        return "media"
    return "normal"


_DETAIL_PATTERNS = _DEFAULT_DETAIL_PATTERNS


def _strip_html_and_noise(text):
    """清理正文噪音，保留适合判断和回复的文本"""
    text = text or ""
    text = re.sub(r'https?://\S+', ' ', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'&[a-zA-Z]+;', ' ', text)
    text = re.sub(r'\[[^\]]{1,20}\]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _meaningful_text_len(text):
    """统计中文、字母和数字的有效长度"""
    return len(re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', text or ""))


def _is_generic_or_empty(title, content):
    """判断帖子是否太空泛"""
    title = title or ""
    content = _strip_html_and_noise(content)
    compact_title = re.sub(r'\s+', '', title)
    compact_content = re.sub(r'\s+', '', content)

    if any(re.search(pattern, compact_title) for pattern in _SKIP_TITLE_PATTERNS):
        if _meaningful_text_len(compact_content) < 30:
            return True

    if _meaningful_text_len(compact_title + compact_content) < 10:
        return True

    generic_phrases = ["如题", "RT", "rt", "看看", "分享一下", "随便说说", "占个楼"]
    if compact_content in generic_phrases:
        return True

    if not content and not any(re.search(p, compact_title) for p in _DETAIL_PATTERNS):
        if len(re.findall(r'[\u4e00-\u9fa5]', compact_title)) < 2:
            return True

    return False


def judge_replyability(title, content):
    """判断是否有明确可回应点，返回 REPLY 或 SKIP"""
    title = title or ""
    content = _strip_html_and_noise(content)
    combined = title + " " + content

    if _is_generic_or_empty(title, content):
        return "SKIP"

    if any(bad in combined for bad in ["灌水", "纯水", "无意义", "占楼"]):
        return "SKIP"

    signal_patterns = [
        r'取消|延期|下架|停服|砍了|跳票',
        r'求助|请问|闪退|报错|卡住|失败|问题|怎么|为什么',
        r'爆料|传闻|泄露|消息人士|据说|内部消息|疑似',
        r'销量|突破|万套|百万|销量榜|成绩|首周|出货量',
        r'更新|版本|补丁|改动|新增|上线|发布',
        r'推荐|安利|入坑|好玩|单机|联机',
        r'抽卡|出货|掉落|运气|晒',
        r'电影|动画|漫画|真人|演员|主创',
        r'画面|刷图|存档|掉帧|优化|手感|剧情|玩法',
    ]
    if any(re.search(pattern, combined) for pattern in signal_patterns):
        return "REPLY"

    if _meaningful_text_len(content) >= 30:
        return "REPLY"

    return "SKIP"


# ---------- V3.5.1 细节提取词边界处理 ----------
# {d} 尾部情态/推测词：挂在细节末尾会让模板拼接语法破碎（"根据成就推测可能+如果消息属实"）
_DETAIL_MODAL_TAILS = (
    "可能", "应该", "估计", "也许", "大概", "恐怕", "似乎",
    "好像", "真的", "确实", "居然", "竟然", "基本上", "差不多",
)

# 细节片段开头的指示/引用词：剥掉后才是话题本体（"这款脑洞大开的动作游戏"→"脑洞大开…"）
_DETAIL_LEAD_STRIPS = (
    "这款", "那款", "这个", "那个", "这种", "那种",
    "一款", "一部", "一个", "说到", "看到", "作为", "据说", "号称",
)

# 超长片段的切分点：多字情态/连接词 + 单独的"的"。
# 只用这些是因为单字虚词（和/就/都…）会误劈真实词：成就、和平、成都（实测踩坑）。
# 词边界截断只允许发生在这些位置，避免 {2,8} 正则把"动作游戏"拦腰截成"动作游"。
_DETAIL_SPLIT_WORDS = (
    "可能", "如果", "应该", "估计", "也许", "大概", "恐怕", "似乎", "好像",
    "而且", "但是", "不过", "所以", "然后", "或者", "以及", "因为", "虽然",
    "要是", "万一", "居然", "竟然", "真的", "确实",
)
_DETAIL_SPLIT_RE = re.compile("%s|的" % "|".join(_DETAIL_SPLIT_WORDS))

# 切分后残留在段首的单字虚词（如"可能是泄露"切成"是泄露"），剥掉才是话题本体
_DETAIL_PART_LEAD_CHARS = "的了是在和与及跟或把很都太就个"


def _strip_detail_edges(detail):
    """剥掉细节首部的指示词与尾部的情态词，保留至少 2 字（V3.5.1）"""
    detail = detail or ""
    changed = True
    while changed and len(detail) > 2:
        changed = False
        for w in _DETAIL_LEAD_STRIPS:
            if detail.startswith(w) and len(detail) - len(w) >= 2:
                detail = detail[len(w):]
                changed = True
        for w in _DETAIL_MODAL_TAILS:
            if detail.endswith(w) and len(detail) - len(w) >= 2:
                detail = detail[:-len(w)]
                changed = True
    return detail


def _strip_part_lead(part):
    """剥掉切分段首部粘连的单字虚词（V3.5.1）"""
    while len(part) > 2 and part[0] in _DETAIL_PART_LEAD_CHARS:
        part = part[1:]
    return part


def _trim_detail_run(run, max_len=8):
    """词边界感知截断（V3.5.1）

    超过 max_len 的长片段只在情态/连接词或"的"处切分（单字虚词不切，
    防止误劈"成就""和平"等真实词）；段首残留虚词剥掉后，取最长的段，
    同长取末段（更接近名词性中心语）；切不出 2~max_len 的干净段则整段丢弃。
    """
    run = _strip_detail_edges(run or "")
    if len(run) <= max_len:
        return run
    parts = []
    for p in _DETAIL_SPLIT_RE.split(run):
        p = _strip_part_lead(p)
        if 2 <= len(p) <= max_len:
            parts.append(p)
    if not parts:
        return ""
    longest = max(len(p) for p in parts)
    best = ""
    for p in parts:
        if len(p) == longest:
            best = p
    return _strip_detail_edges(best)


def _extract_detail(title, content):
    """提取一个确实出现在标题或正文里的细节"""
    title = title or ""
    content = _strip_html_and_noise(content)

    def clean_detail(raw):
        detail = re.sub(r'[^\u4e00-\u9fa5A-Za-z0-9]', '', raw or "")
        if "特效" in detail and "看不清" in detail:
            return "特效看不清怪" if "怪" in detail else "特效看不清"
        if "窗口" in detail and "消失" in detail:
            return "窗口直接消失"
        if "多次" in detail and "换导演" in detail:
            return "多次换导演"
        return _trim_detail_run(detail, 10)

    compact_content = re.sub(r'\s+', '', content)
    for pattern in _DETAIL_PATTERNS:
        m = re.search(pattern, compact_content)
        if m:
            return clean_detail(m.group(0))

    sentences = re.split(r'[。！？!?；;\n\r]+', content)
    chunks = []
    for sentence in sentences:
        sentence = re.sub(r'\s+', '', sentence)
        if 4 <= _meaningful_text_len(sentence) <= 40:
            # V3.5.1：{2,20} 抓完整片段再词边界截断，取代 {2,8} 的拦腰硬切
            chunks.extend(
                _trim_detail_run(c, 8)
                for c in re.findall(r'[\u4e00-\u9fa5A-Za-z0-9]{2,20}', sentence)
            )

    scored = []
    for chunk in chunks:
        if not chunk:
            continue
        if any(stop in chunk for stop in _DETAIL_STOP_WORDS):
            continue
        if any(bad in chunk for bad in _HARD_BANNED_PARTS):
            continue
        score = len(chunk)
        if content and chunk in content:
            score += 3
        if chunk in title:
            score += 1
        scored.append((score, chunk))

    if scored:
        scored.sort(reverse=True)
        return scored[0][1]

    compact_title = re.sub(r'\s+', '', title)
    for pattern in _DETAIL_PATTERNS:
        m = re.search(pattern, compact_title)
        if m:
            return clean_detail(m.group(0))

    for chunk in re.findall(r'[\u4e00-\u9fa5A-Za-z0-9]{2,20}', title):
        trimmed = _trim_detail_run(chunk, 8)
        if trimmed and not any(stop in trimmed for stop in _DETAIL_STOP_WORDS):
            return trimmed

    segments = re.findall(r'[\u4e00-\u9fa5]{2,6}', title)
    return segments[0][:8] if segments else ""


def _normalize_generated_comment(text):
    """清理模型或模板生成的回复"""
    text = (text or "").strip()
    text = text.strip('"\u2018\u2019\u201c\u201d\'')
    text = re.sub(r'^(REPLY|回复|评论)[:：\s-]*', '', text, flags=re.I)
    text = re.sub(r'\s+', '', text)
    text = text.strip('，。！？!?、；; ')
    return text


# 残句悬空收尾：这些连接词/时间状语出现在句尾时，说明话没说完（V3.3-gamma）
_INCOMPLETE_ENDINGS = (
    "如果", "所以", "但是", "不过", "而且", "并且", "然后", "毕竟",
    "万一", "要是", "的话", "来看", "来说", "至于", "比如", "例如",
    "还有", "以及", "或者", "甚至", "尤其", "反而", "另外", "就是",
    "搞得", "弄得", "变得", "变成", "还得", "只能", "得看", "要看",
    "就算", "哪怕", "虽然", "还是", "到时候", "关键是", "问题是",
    "再加上", "最重要的是",
)


def _has_incomplete_ending(comment):
    """检测以连接词/悬空成分收尾的残句，如"现在画饼也太早了吧，到时候"（V3.3-gamma）"""
    comment = _normalize_generated_comment(comment)
    if not comment:
        return False
    if any(comment.endswith(d) for d in _INCOMPLETE_ENDINGS):
        return True
    # 动词悬空："挺/真/好/还/都/只/很 + 希望"收尾（名词用法如"别抱太大希望"不受影响）
    if re.search(r'[挺真好还都只很]希望$', comment):
        return True
    return False


# 细节首尾不允许出现的虚词/连词字符
_DETAIL_EDGE_PARTICLES_LEAD = "的了和与及跟或把"
_DETAIL_EDGE_PARTICLES_TAIL = "的了和与及跟或是在就还很都"


def is_detail_usable(detail):
    """判断提取到的细节是否可靠可用（V3.3-gamma）

    不可用：为空、过短/过长、纯字母数字（如 XSX/PLAT/2027）、
    无连续中文、首尾是虚词、含指代词。不可用时模板不硬塞该细节。
    """
    if not detail:
        return False
    detail = str(detail).strip()
    if not (2 <= _meaningful_text_len(detail) <= 12):
        return False
    if not re.search(r'[\u4e00-\u9fa5]{2}', detail):
        return False
    if detail[0] in _DETAIL_EDGE_PARTICLES_LEAD or detail[-1] in _DETAIL_EDGE_PARTICLES_TAIL:
        return False
    if any(word in detail for word in ("这个", "那个", "什么")):
        return False
    return True


def _is_reply_valid(comment, title="", content=""):
    """检查回复是否符合规则"""
    comment = _normalize_generated_comment(comment)
    if not comment or comment.upper() == "SKIP":
        return False
    # 强禁词：全局过滤
    if any(part in comment for part in _HARD_BANNED_PARTS):
        return False
    # 弱检测词：仅在开头出现时过滤，避免误杀正文正常提及
    if any(comment.startswith(prefix) for prefix in _WEAK_BANNED_PREFIXES):
        return False
    # 残句：连接词收尾说明话没说完
    if _has_incomplete_ending(comment):
        return False
    # 长度：15~55（V3.3-gamma 从 15~40 放宽，避免误杀 40+ 字的优质评论）
    length = _comment_len(comment)
    if not (15 <= length <= 55):
        return False
    compact_title = re.sub(r'\s+', '', title or "")
    if compact_title and comment == compact_title:
        return False
    if "我也" in comment and not re.search(r'求助|请问|有没有|问题|推荐', title or ""):
        return False
    return True


def _apply_synonyms(text):
    """随机替换同义词，增加回复多样性"""
    for word, subs in _SYNONYMS.items():
        if word in text and random.random() < 0.4:
            text = text.replace(word, random.choice(subs), 1)
    return text


# V3.5.1：细节可信度下限——填充后的评论与帖子全文的 2-gram 重叠率。
# 低于该值说明 {d} 与帖子几乎不搭（截断词/错位细节），改走无细节通用模板。
# 阈值取 0.10：低于 relevance 中档(0.15)，避免误杀 4 字细节+长模板的正常组合。
_DETAIL_TRUST_OVERLAP = 0.10


def _detail_comment_overlap(comment, title, content):
    """评论与帖子全文的字符 2-gram 重叠率（V3.5.1）

    口径与 score_comment_quality 的 relevance 一致，但比对全文而非
    前 200 字：细节常出自正文深处，窄窗口会把好细节误判为不相关。
    """
    comment_clean = _normalize_generated_comment(comment)
    title_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', title or "")
    content_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', content or "")
    post_text = title_chars + content_chars
    comment_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', comment_clean)
    if len(comment_chars) < 2 or len(post_text) < 2:
        return 0.0
    comment_grams = set(comment_chars[i:i + 2] for i in range(len(comment_chars) - 1))
    post_grams = set(post_text[i:i + 2] for i in range(len(post_text) - 1))
    if not comment_grams or not post_grams:
        return 0.0
    return len(comment_grams & post_grams) / len(comment_grams)


def generate_comment_template(title, content="", allow_generic=True):
    """模板模式：先判断 REPLY/SKIP，再生成短回复

    V3.3-gamma：细节不可靠时改用无细节通用模板，不硬塞；
    模板已去除虚构个人经历，改为"具体对象+回应角度+观点"结构。
    V3.5.1：细节模板候选需通过与帖子全文的重叠校验，防语义错位。
    V3.6.0：allow_generic=False 时不用无细节万能模板兜底，直接返回 SKIP
    （AI 降级路径专用：宁可少回一条，不发与帖子无关的水评）。
    """
    decision = judge_replyability(title, content)
    if decision == "SKIP":
        return "SKIP"

    title_type = detect_title_type((title or "") + " " + (content or "")[:120])
    detail = _extract_detail(title, content)

    if is_detail_usable(detail):
        templates = _REPLY_TEMPLATES.get(title_type, _REPLY_TEMPLATES["normal"])

        # 打乱模板顺序，填充插槽并应用同义词随机化
        candidates = []
        for tpl in random.sample(templates, len(templates)):
            filled = tpl.replace("{d}", detail)
            filled = _apply_synonyms(filled)
            candidates.append(filled)

        valid = [c for c in candidates if _is_reply_valid(c, title, content)]
        # V3.5.1：{d} 与帖子全文重叠不足的候选视为细节不可信（截断词、
        # 错位细节会让拼接语义破碎，被站点判为水贴），只用可信候选
        trusted = [c for c in valid
                   if _detail_comment_overlap(c, title, content) >= _DETAIL_TRUST_OVERLAP]
        if trusted:
            return random.choice(trusted)

    # 细节不可用或细节模板全部无效：用无细节通用模板兜底，避免生硬拼接
    if not allow_generic:
        return "SKIP"
    generic = _REPLY_TEMPLATES_GENERIC.get(title_type, _REPLY_TEMPLATES_GENERIC["normal"])
    generic_valid = [c for c in generic if _is_reply_valid(c, title, content)]
    if generic_valid:
        return random.choice(generic_valid)
    return "SKIP"


def _call_ai_api(url, headers, data, logger, max_retries=3):
    """发起 API 请求，对可重试错误（429/5xx/网络超时）使用指数退避

    返回 (content, model, finish_reason)（V3.6.0 起带 finish_reason）。
    429 时优先遵守服务端 Retry-After 头（秒），无则指数退避，封顶 60 秒。
    """
    import requests
    retryable_codes = {429, 500, 502, 503, 504}
    for attempt in range(max_retries + 1):
        try:
            resp = requests.post(url, headers=headers, json=data, timeout=20)
            resp.raise_for_status()
            result = resp.json()
            returned_model = result.get("model", "未知")
            logger.info("AI 返回模型: %s", returned_model)
            choice = result["choices"][0]
            raw_content = choice["message"]["content"]
            finish_reason = choice.get("finish_reason", "")
            return raw_content, returned_model, finish_reason
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if status in retryable_codes and attempt < max_retries:
                wait = 2 ** (attempt + 1)
                if status == 429:
                    ra = (getattr(e.response, "headers", None) or {}).get("Retry-After")
                    try:
                        if ra:
                            wait = min(max(int(float(ra)), 1), 60)
                    except (TypeError, ValueError):
                        pass
                logger.warning("API 返回 %d，%d 秒后重试 (%d/%d)", status, wait, attempt + 1, max_retries)
                time.sleep(wait)
                continue
            raise
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt < max_retries:
                wait = 2 ** (attempt + 1)
                logger.warning("网络错误，%d 秒后重试 (%d/%d): %s", wait, attempt + 1, max_retries, e)
                time.sleep(wait)
                continue
            raise


FALLBACK_REASONS = (
    "empty_response",    # AI 两次返回空/过短
    "429",               # API 限流（重试后仍失败）
    "auth_error",        # 401/403 Key 失效或欠费（V3.6.0 起单列，触发运行级禁用+弹窗）
    "http_error",        # 其他 HTTP 错误（401/5xx 等）
    "network_error",     # 连接失败/超时
    "banned_phrase",     # AI 输出含套话
    "invalid_length",    # 长度不在 15~55
    "incomplete_ending", # 以连接词收尾的残句（V3.3-gamma）
    "invalid_format",    # 开头套话/复述标题等格式问题
    "exception",         # 其他异常
)


def _classify_api_exception(e):
    """将 AI 请求异常归类为 fallback_reason"""
    import requests
    if isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return "network_error"
    if isinstance(e, requests.exceptions.HTTPError):
        status = e.response.status_code if e.response is not None else 0
        if status in (401, 403):
            return "auth_error"
        return "429" if status == 429 else "http_error"
    return "exception"


def _template_fallback_result(title, content, reason, ai_attempts):
    """AI 失败后回退模板，生成结构化结果

    V3.6.0：回退只允许细节模板（allow_generic=False），不再发与帖子
    无关的万能句；提不出可靠细节时 comment 为 "SKIP"，宁可少回一条。
    """
    return {
        "comment": generate_comment_template(title, content, allow_generic=False),
        "source": "template_fallback",
        "ai_attempts": ai_attempts,
        "fallback": True,
        "fallback_reason": reason,
    }


def generate_comment_ai(title, content, api_key, base_url, model):
    """AI 模式：让 AI 直接生成评论或 SKIP，含空返回重试和指数退避

    V3.3-beta 起返回结构化 dict：
      comment: 评论文本（或 "SKIP"）
      source: "ai"=首次直接成功 / "ai_retry"=重试后成功 / "template_fallback"=回退模板
      ai_attempts: AI 生成尝试次数（1=首次，2=缩短输入重试后）
      fallback: 是否最终使用了模板
      fallback_reason: 空串，或 FALLBACK_REASONS 之一
    """
    logger = logging.getLogger("caimogu")
    try:
        base_url = (base_url or "https://api.deepseek.com/v1").rstrip("/")
        model = model or "deepseek-chat"
        url = base_url + "/chat/completions"
        headers = {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json"
        }

        title_clean = (title or "").strip()
        if len(title_clean) > 200:
            title_clean = title_clean[:200]
            logger.info("标题过长(>%d字)，已截断", len(title or ""))

        content_summary = _strip_html_and_noise(content)[:700] if content else ""
        prompt = (
            "你是一个游戏论坛用户，正在浏览帖子。请根据标题和正文，写一条真实的回复。\n\n"
            "规则：\n"
            "- 从玩家立场出发回复，表达个人态度（担忧、期待、吐槽、对比、怀疑），不要像在评价新闻\n"
            "- 抓住帖子里一个具体细节来回复，可以推测影响、表达预期\n"
            "- 语气口语化，像真人在闲聊，可以吐槽、提问、补充\n"
            "- 15到55个字，18到50个字之间最好\n"
            "- 必须是完整的一句话，把观点说完，不要说一半就停，尤其不要以\"到时候\"\"如果\"\"所以\"这类词收尾\n"
            "- 绝对不要用这些套话：感谢分享、支持一下、学到了、坐等后续、确实如此、期待更新、前排围观、有道理、这波可以、说得好、支持楼主、码住、马克\n"
            "- 不要编造个人经历（抽卡记录、游戏时长、踩过的坑），没有依据就不要写\n"
            "- 不要总结帖子内容或复述标题\n"
            "- 不要用\"这个细节\"\"这个改动\"\"这个消息\"开头\n\n"
            "如果帖子内容太少、没法自然接话，只回复两个字母：SKIP\n"
            "能回复就直接输出回复内容，不要加任何前缀、编号、解释\n"
        )
        data = {
            "model": model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": "标题：" + title_clean + "\n正文：" + content_summary}
            ],
            "max_tokens": 200,
            "temperature": 0.9
        }

        logger.info("AI 请求: base_url=%s, model=%s", base_url, model)
        raw_content, _, finish_reason = _call_ai_api(url, headers, data, logger)
        ai_attempts = 1

        logger.info("AI 原始返回: %s", raw_content)
        comment = _normalize_generated_comment(raw_content)
        logger.info("AI 清洗后: %s (字数=%d)", comment, _comment_len(comment))

        if comment.upper() == "SKIP":
            return {"comment": "SKIP", "source": "ai", "ai_attempts": ai_attempts,
                    "fallback": False, "fallback_reason": ""}

        # V3.6.0：finish_reason=length 说明被 max_tokens 截断，放大配额重试
        truncated = finish_reason == "length"
        if truncated:
            logger.warning("AI 输出被截断(finish_reason=length)，放大 max_tokens 重试一次")
        if _comment_len(comment) < 5 or truncated:
            if not truncated:
                logger.warning("AI 返回空或太短，缩短输入后重试一次")
            retry_data = {
                "model": model,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": "标题：" + title_clean[:80] + "\n正文：" + content_summary[:300]}
                ],
                "max_tokens": 400 if truncated else 200,
                "temperature": 0.9
            }
            time.sleep(1)
            raw_content2, _, _finish2 = _call_ai_api(url, headers, retry_data, logger)
            ai_attempts = 2
            logger.info("AI 重试返回: %s", raw_content2)
            comment = _normalize_generated_comment(raw_content2)
            logger.info("AI 重试清洗后: %s (字数=%d)", comment, _comment_len(comment))

            if comment.upper() == "SKIP":
                return {"comment": "SKIP", "source": "ai", "ai_attempts": ai_attempts,
                        "fallback": False, "fallback_reason": ""}
            if _comment_len(comment) < 5:
                logger.warning("AI 重试仍为空，回退模板")
                return _template_fallback_result(title, content, "empty_response", ai_attempts)

        if any(part in comment for part in _HARD_BANNED_PARTS):
            logger.warning("AI 回复含套话，回退模板: %s", comment)
            return _template_fallback_result(title, content, "banned_phrase", ai_attempts)

        # AI 输出必须经过与模板模式相同的本地规则校验。
        if not _is_reply_valid(comment, title, content):
            logger.warning(
                "AI 回复未通过本地规则校验，回退模板: %s", comment
            )
            if _has_incomplete_ending(comment):
                reason = "incomplete_ending"
            elif not (15 <= _comment_len(comment) <= 55):
                reason = "invalid_length"
            else:
                reason = "invalid_format"
            return _template_fallback_result(title, content, reason, ai_attempts)

        return {"comment": comment,
                "source": "ai" if ai_attempts == 1 else "ai_retry",
                "ai_attempts": ai_attempts, "fallback": False, "fallback_reason": ""}
    except Exception as e:
        reason = _classify_api_exception(e)
        logging.getLogger("caimogu").warning("AI生成评论失败(%s)，回退到模板模式: %s", reason, e)
        return _template_fallback_result(title, content, reason, 1)


def generate_comment(title, content, config):
    """根据配置选择 AI 模式或模板模式生成评论；返回结构化 dict（V3.3-beta）

    dict 字段见 generate_comment_ai；未配置 API Key 时 source="template", ai_attempts=0

    V3.6.0 运行级故障处理：
    - 401/403（auth_error）：弹窗提醒一次，本次运行剩余帖子禁用 AI
    - 429 连续 3 次：本次运行剩余帖子禁用 AI（不硬撞限流）
    - 配置了 AI 时，降级/兜底均不发与帖子无关的万能句（allow_generic=False），
      提不出可靠细节就返回 SKIP，宁可少回一条
    """
    logger = logging.getLogger("caimogu")
    api_key = get_api_key(config)
    if api_key:
        if config.get("_ai_disabled"):
            return {
                "comment": generate_comment_template(title, content, allow_generic=False),
                "source": "template",
                "ai_attempts": 0,
                "fallback": True,
                "fallback_reason": config.get("_ai_disabled_reason", ""),
            }
        base_url = config.get("ai_base_url", DEFAULT_CONFIG["ai_base_url"])
        model = config.get("ai_model", DEFAULT_CONFIG["ai_model"])
        result = generate_comment_ai(title, content, api_key, base_url, model)
        reason = result.get("fallback_reason") or ""
        if result.get("fallback"):
            if reason == "auth_error":
                config["_ai_disabled"] = True
                config["_ai_disabled_reason"] = "auth_error"
                if not config.get("_ai_alerted"):
                    config["_ai_alerted"] = True
                    logger.error("AI Key 认证失败(401/403)，本次运行剩余帖子改用模板模式")
                    show_notification(
                        "采蘑菇签到 - AI Key 已失效",
                        "AI 接口返回 401/403，Key 已失效或欠费。\n\n"
                        "本次运行剩余帖子已改用模板模式（只发有细节的回帖）。\n"
                        "请检查或重新设置 AI（--set-ai）。")
            elif reason == "429":
                streak = config.get("_429_streak", 0) + 1
                config["_429_streak"] = streak
                if streak >= 3:
                    config["_ai_disabled"] = True
                    config["_ai_disabled_reason"] = "429"
                    logger.warning("429 限流连续 %d 次，本次运行剩余帖子改用模板模式", streak)
        else:
            config["_429_streak"] = 0
        return result
    return {
        "comment": generate_comment_template(title, content),
        "source": "template",
        "ai_attempts": 0,
        "fallback": False,
        "fallback_reason": "",
    }


# ============================================================
#  6.5 V3.2 评论质量评分、重复检测与状态机
# ============================================================

# 帖子状态机
POST_STATUS = (
    "DISCOVERED",   # 发现候选帖
    "SKIPPED",      # 判断为不可回复，跳过
    "GENERATED",    # 评论已生成
    "SUBMITTED",    # 已点击提交
    "SUCCESS",      # 确认成功
    "FAILED",       # 确认失败
    "PENDING_VERIFY",   # 已提交但无法确认结果（登录失效/页面异常），下次运行优先验证
    "UNKNOWN",      # 验证超时、结果不明确
    "VERIFIED",     # PENDING_VERIFY/UNKNOWN 经验证确认为成功
    "EXPIRED",      # 挂起超过3天过期
    "AUTH_EXPIRED", # 登录失效（提交后发现的，会转入 PENDING_VERIFY）
)

# 质量评分权重（V3.3-final 校准：拆 length_repeat → completeness + length，
# 降权复述型维度，升权自然度并真扣分）
_SCORE_WEIGHTS = {
    "relevance": 20,    # 相关性：评论是否回应了帖子主题（降权：复述帖子词不应主导总分）
    "specificity": 25,  # 具体性：是否引用了帖子中的具体细节
    "type_match": 10,   # 类型匹配：与帖子类型是否吻合（降权：关键词表较粗糙）
    "completeness": 15, # 完整性：完整成句、非残句/截断句（V3.3-final 新增）
    "naturalness": 20,  # 自然度：不含套话、不像模板、无虚构经历（升权并真扣分）
    "length": 10,       # 长度合适（从 length_repeat 拆出；重复检测已独立为提交前拒绝）
}

# 虚构个人经历标记（V3.3-final：AI/模板编造的亲身经历）
_FICTION_MARKERS = [
    "我抽了", "我抽过", "我十连", "我连续保底", "我保底",
    "我玩过", "我遇到过", "我之前也", "我卡在", "我买了", "我肝了",
]


def _matches_own_template(comment):
    """判断评论是否与自家模板高度相似（V3.3-final）

    模板按 {d} 插槽切段，任一 >=5 字的模板片段（去标点）出现在评论中即视为模板腔。
    """
    comment = _normalize_generated_comment(comment)
    if not comment:
        return False
    comment = re.sub(r'[^\u4e00-\u9fa5A-Za-z0-9]', '', comment)
    for group in (_REPLY_TEMPLATES, _REPLY_TEMPLATES_GENERIC):
        for templates in group.values():
            for tpl in templates:
                for segment in tpl.split("{d}"):
                    seg = re.sub(r'[^\u4e00-\u9fa5A-Za-z0-9]', '', segment)
                    if len(seg) >= 5 and seg in comment:
                        return True
    return False


def _naturalness_deductions(comment):
    """自然度扣分明细（V3.3-final：真扣分），返回 [(原因, 扣分)]"""
    comment = _normalize_generated_comment(comment)
    deductions = []
    if any(part in comment for part in _HARD_BANNED_PARTS):
        return [("hard_banned", _SCORE_WEIGHTS["naturalness"])]
    if any(comment.startswith(prefix) for prefix in _WEAK_BANNED_PREFIXES):
        deductions.append(("template_opening", 5))
    if any(marker in comment for marker in _FICTION_MARKERS):
        deductions.append(("fiction", 8))
    if re.match(r'^(这个|那个)(细节|改动|消息|点|设定|方向)', comment):
        deductions.append(("stiff_detail_prefix", 4))
    if _matches_own_template(comment):
        deductions.append(("own_template", 10))
    return deductions


def score_comment_quality(comment, title, content):
    """评估评论质量（V3.3-final 校准版），返回 0-100 分及各维度得分明细

    评分维度：
    - relevance (20): 评论与帖子主题的字符 2-gram 重叠度（降权，避免复述主导）
    - specificity (25): 是否引用了帖子中的具体细节
    - type_match (10): 与帖子类型是否吻合
    - completeness (15): 完整成句；残句/逗号收尾的截断句得 0 分
    - naturalness (20): 基础分扣减——模板开头 -5、虚构经历 -8、生硬前缀 -4、自家模板腔 -10
    - length (10): 长度在 15~55
    """
    scores = {}
    raw = comment or ""
    comment_clean = _normalize_generated_comment(comment)
    if not comment_clean or comment_clean.upper() == "SKIP":
        return 0, {}

    # 1. 相关性（20）：评论与帖子主题的字符 2-gram 重叠度
    title_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', title or "")
    content_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', content or "")[:200]
    post_text = title_chars + content_chars
    comment_chars = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', comment_clean)
    if len(comment_chars) >= 2 and len(post_text) >= 2:
        comment_grams = set(comment_chars[i:i+2] for i in range(len(comment_chars) - 1))
        post_grams = set(post_text[i:i+2] for i in range(len(post_text) - 1))
        if comment_grams and post_grams:
            overlap = len(comment_grams & post_grams) / len(comment_grams)
            if overlap >= 0.3:
                scores["relevance"] = _SCORE_WEIGHTS["relevance"]
            elif overlap >= 0.15:
                scores["relevance"] = _SCORE_WEIGHTS["relevance"] * 2 // 3
            elif overlap >= 0.05:
                scores["relevance"] = _SCORE_WEIGHTS["relevance"] // 3
            else:
                # 基础分：评论已通过可回复性判断且针对该帖生成，不归零
                scores["relevance"] = 3

    # 2. 具体性（25）：是否引用了帖子中的具体细节
    detail = _extract_detail(title, content) or ""
    if detail and detail in comment_clean:
        scores["specificity"] = _SCORE_WEIGHTS["specificity"]
    elif detail and len(detail) >= 2 and detail[:2] in comment_clean:
        scores["specificity"] = _SCORE_WEIGHTS["specificity"] // 2
    else:
        # 检查评论是否包含正文中的任何 3+ 字片段
        content_segments = set(re.findall(r'[\u4e00-\u9fa5]{3,6}', content or ""))
        if any(seg in comment_clean for seg in content_segments):
            scores["specificity"] = _SCORE_WEIGHTS["specificity"]

    # 3. 类型匹配（20）：与帖子类型是否吻合
    title_type = detect_title_type((title or "") + " " + (content or "")[:120])
    type_keywords = {
        "regret": ["可惜", "难受", "期待", "失望", "白费"],
        "help": ["问题", "遇到", "排查", "解决", "兼容"],
        "rumor": ["观望", "爆料", "消息", "等官方", "辟谣"],
        "sales": ["成绩", "销量", "竞争力", "口碑", "反馈"],
        "update": ["改动", "更新", "优化", "方向", "落地"],
        "recommend": ["推荐", "对口", "踩坑", "老牌", "方向"],
        "luck": ["运气", "抽", "保底", "欧", "非"],
        "media": ["改编", "选角", "风险", "阵容", "核心"],
    }
    type_words = type_keywords.get(title_type, [])
    if any(w in comment_clean for w in type_words):
        scores["type_match"] = _SCORE_WEIGHTS["type_match"]

    # 4. 完整性（15，V3.3-final）：残句/截断句得 0 分
    stripped_raw = (raw or "").rstrip()
    truncated_by_punct = stripped_raw.endswith(("，", ",", "、", "：", ":"))
    if _has_incomplete_ending(comment_clean) or truncated_by_punct:
        scores["completeness"] = 0
    else:
        scores["completeness"] = _SCORE_WEIGHTS["completeness"]

    # 5. 自然度（20，V3.3-final 真扣分）
    naturalness = _SCORE_WEIGHTS["naturalness"]
    for _reason, deduction in _naturalness_deductions(comment_clean):
        naturalness -= deduction
    scores["naturalness"] = max(0, naturalness)

    # 6. 长度（10，V3.3-final 从 length_repeat 拆出；重复检测独立为提交前拒绝）
    clen = _comment_len(comment_clean)
    if 15 <= clen <= 55:
        scores["length"] = _SCORE_WEIGHTS["length"]
    elif 10 <= clen <= 60:
        scores["length"] = _SCORE_WEIGHTS["length"] // 2

    total = sum(scores.values())
    return total, scores


def _comment_ngrams(text, n=2):
    """提取评论的字符 n-gram 集合"""
    text = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9]', '', text)
    if len(text) < n:
        return {text} if text else set()
    return {text[i:i+n] for i in range(len(text) - n + 1)}


def comment_similarity(text1, text2, n=2):
    """计算两条评论的 Jaccard 相似度（0-1）"""
    if not text1 or not text2:
        return 0.0
    grams1 = _comment_ngrams(text1, n)
    grams2 = _comment_ngrams(text2, n)
    if not grams1 or not grams2:
        return 0.0
    intersection = grams1 & grams2
    union = grams1 | grams2
    return len(intersection) / len(union) if union else 0.0


def get_recent_comments(days=7):
    """获取最近 N 天内成功发表的评论列表"""
    data = load_json(PATHS["replied"], {})
    records = data.get("post_records", [])
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    return [r.get("comment", "") for r in records
            if r.get("date", "") >= cutoff
            and r.get("status") == "SUCCESS"
            and r.get("comment")]


def is_comment_too_similar(comment, recent_comments, threshold=0.6):
    """检查评论是否与历史评论过于相似，返回 (is_similar, max_similarity, similar_comment)"""
    if not comment or not recent_comments:
        return False, 0.0, ""
    max_sim = 0.0
    most_similar = ""
    for prev in recent_comments:
        sim = comment_similarity(comment, prev)
        if sim > max_sim:
            max_sim = sim
            most_similar = prev
    return max_sim >= threshold, max_sim, most_similar


def record_post_execution(post_id, title, status, comment=None, comment_source=None,
                           attempts=1, duration_ms=0, verification=None, error=None,
                           quality_score=None, previous_status=None,
                           ai_attempts=0, fallback_reason=None):
    """记录单个帖子的完整执行结果到 replied_posts.json

    attempts: 该帖子第几次被处理（恢复记录为 2、3...）
    previous_status: 恢复场景下来源状态（如 AUTH_EXPIRED），用于区分"恢复"与"独立任务"
    ai_attempts: AI 生成尝试次数（V3.3-beta，仅 AI 参与时记录）
    fallback_reason: 模板回退原因（V3.3-beta，仅发生回退时记录）
    verification: 提交结果的验证方式（comment_count_increase/comment_text_found 等）
    """
    data = load_json(PATHS["replied"], {})
    records = data.get("post_records", [])
    entry = {
        "post_id": post_id,
        "date": date.today().isoformat(),
        "time": datetime.now().strftime("%H:%M:%S"),
        "title": (title or "")[:80],
        "status": status,
        "comment": comment or "",
        "comment_source": comment_source or "",
        "attempts": attempts,
        "duration_ms": duration_ms,
        "verification": verification or "",
        "error": error,
    }
    if previous_status:
        entry["previous_status"] = previous_status
    if ai_attempts:
        entry["ai_attempts"] = ai_attempts
    if fallback_reason:
        entry["fallback_reason"] = fallback_reason
    if quality_score is not None:
        entry["quality_score"] = quality_score
    records.append(entry)
    # 只保留最近200条记录
    if len(records) > 200:
        records = records[-200:]
    data["post_records"] = records
    save_json(PATHS["replied"], data)


def generate_daily_report(logger, stats):
    """生成并输出每日签到报告（V3.3-beta：评论来源细分 + fallback 原因分布）"""
    report_lines = [
        "=" * 50,
        "采蘑菇签到报告",
        "=" * 50,
        f"目标：{stats.get('target', 0)}",
        f"成功：{stats.get('success', 0)}   "
        f"失败：{stats.get('failed', 0)}   "
        f"UNKNOWN：{stats.get('unknown', 0)}   "
        f"SKIP：{stats.get('skipped', 0)}",
        f"AI成功：{stats.get('ai_comments', 0)}   "
        f"AI重试后成功：{stats.get('ai_retry_comments', 0)}",
        f"模板直接：{stats.get('template_comments', 0)}   "
        f"模板fallback：{stats.get('template_fallback_comments', 0)}",
    ]
    fallback_reasons = stats.get("fallback_reasons", {})
    if fallback_reasons:
        report_lines.append("fallback原因：" + "  ".join(
            f"{k}：{v}" for k, v in sorted(fallback_reasons.items())))
    quality_scores = stats.get("quality_scores", [])
    if quality_scores:
        avg_q = sum(quality_scores) / len(quality_scores)
        report_lines.append(f"平均评论质量：{avg_q:.1f}")
    else:
        report_lines.append("平均评论质量：N/A")
    duration_s = stats.get("duration_s", 0)
    if duration_s > 0:
        mins, secs = divmod(int(duration_s), 60)
        report_lines.append(f"耗时：{mins}分{secs}秒")
    report_lines.append("=" * 50)

    report_text = "\n".join(report_lines)
    for line in report_lines:
        logger.info(line)

    # 写入 daily_report.json
    report_data = {
        "date": date.today().isoformat(),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **stats,
        "avg_quality": round(sum(quality_scores) / len(quality_scores), 1) if quality_scores else 0,
    }
    report_path = SCRIPT_DIR / "daily_report.json"
    save_json(report_path, report_data)

    return report_text


# ============================================================
#  7. Playwright 工具函数
# ============================================================

def first_element(page, selectors, *, wait=False, timeout=5000):
    """按顺序查找第一个存在的元素，返回 (element, selector) 或 (None, None)"""
    for selector in selectors:
        try:
            if wait:
                element = page.wait_for_selector(selector, timeout=timeout)
            else:
                element = page.query_selector(selector)
            if element:
                return element, selector
        except Exception:
            continue
    return None, None


def get_text(page, selectors, limit=500):
    """从多个选择器中提取第一个匹配元素的文本"""
    element, _ = first_element(page, selectors)
    if not element:
        return ""
    try:
        return element.inner_text()[:limit].strip()
    except Exception:
        return ""


def create_context(playwright, *, headless=True, storage_state=None):
    """创建浏览器上下文，返回 (browser, context)"""
    try:
        browser = playwright.chromium.launch(headless=headless)
    except Exception as e:
        # 兜底：默认 Chromium 缺失（如缓存被清理）时回退系统 Edge，避免彻底打不开浏览器
        if "Executable doesn't exist" in str(e) or "executable" in str(e).lower():
            logging.getLogger("caimogu").warning(
                "默认 Chromium 启动失败，回退使用系统 Edge: %s", e)
            browser = playwright.chromium.launch(
                headless=headless, channel="msedge")
        else:
            raise
    context = browser.new_context(
        viewport=random.choice(VIEWPORT_SIZES),
        user_agent=random.choice(USER_AGENTS),
        storage_state=storage_state,
    )
    return browser, context

# ============================================================
#  8. 页面操作
# ============================================================

def goto_with_retry(page, url, logger, timeout=90000, retries=2):
    """带重试的页面导航，网络抖动时不浪费时间"""
    for attempt in range(retries + 1):
        try:
            page.goto(url, timeout=timeout, wait_until="domcontentloaded")
            return True
        except Exception as e:
            if attempt < retries:
                wait = 5 * (attempt + 1)
                logger.warning("页面加载失败(%s)，%d秒后重试(%d/%d): %s", url, wait, attempt + 1, retries, e)
                time.sleep(wait)
            else:
                logger.warning("页面加载重试%d次仍失败: %s", retries, url)
                return False
    return False


def get_post_list(page, config, count, logger):
    """从板块页面获取帖子列表，自动跳过置顶帖"""
    circle_url = config["circle_url"]
    logger.info("正在获取帖子列表: %s", circle_url)
    timeout = config.get("page_timeout_ms", 90000)
    if not goto_with_retry(page, circle_url, logger, timeout=timeout):
        logger.error("板块页面加载失败")
        return []
    page.wait_for_timeout(3000)

    try:
        page.wait_for_selector(SELECTORS["post_item"], timeout=10000)
    except Exception:
        logger.error("帖子列表未加载，可能页面结构有变化")
        return []

    items = page.query_selector_all(SELECTORS["post_item"])
    posts = []
    skipped_pinned = 0
    # 给“内容不可回复/已回复/失败”的情况留出更大的候选池。
    # 当前版本不假设网站的分页 URL 结构，避免因猜测分页规则导致失效。
    max_candidates = max(count * 15, count + 30)

    for item in items[:max_candidates]:
        try:
            title_el = item.query_selector(SELECTORS["post_title"])
            if not title_el:
                continue
            href = title_el.get_attribute("href")
            title = title_el.inner_text().strip()
            if not (href and title):
                continue

            item_class = item.get_attribute("class") or ""
            try:
                item_html = item.inner_html()[:500]
            except Exception:
                item_html = ""
            is_pinned = (
                "sticky" in item_class.lower()
                or "pin" in item_class.lower()
                or "top" in item_class.lower()
                or "置顶" in item_html
                or "精华" in item_html
            )
            title_matches_skip = any(kw in title for kw in SKIP_PIN_KEYWORDS)

            if is_pinned or title_matches_skip:
                skipped_pinned += 1
                logger.info("跳过置顶帖: %s", title)
                continue

            if not href.startswith("http"):
                href = "https://www.caimogu.cc" + href
            posts.append({"url": href, "title": title})
            if len(posts) >= max_candidates:
                break
        except Exception:
            continue

    logger.info("跳过 %d 个置顶帖，获取到 %d 个普通帖子", skipped_pinned, len(posts))
    return posts


def extract_post_info(page):
    """从当前帖子页面提取标题和内容"""
    page_title = page.title()
    title = re.sub(r'\s*-\s*.*$', '', page_title).strip()
    content = get_text(page, SELECTORS["content"], limit=500)
    return title, content


def find_editor(page, logger):
    """查找回复编辑器，必要时先点击回复按钮"""
    editor, sel = first_element(page, SELECTORS["editor"], wait=True, timeout=5000)
    if editor:
        logger.info("找到回复编辑器: %s", sel)
        return editor

    # 尝试点击回复按钮后再查找
    btn, _ = first_element(page, SELECTORS["reply_btn"])
    if btn:
        try:
            btn.click()
            page.wait_for_timeout(2000)
        except Exception:
            pass

    editor, sel = first_element(page, SELECTORS["editor"], wait=True, timeout=5000)
    if editor:
        logger.info("找到回复编辑器(点击回复后): %s", sel)
    return editor


def input_comment(page, editor, comment, logger):
    """输入评论到编辑器，依次尝试 Quill API → keyboard → fill → execCommand"""

    def get_editor_text(editor_handle=None):
        try:
            if editor_handle:
                return editor_handle.inner_text().strip()
        except Exception:
            pass
        try:
            return page.evaluate('() => { var ed = document.querySelector(".ql-editor"); return ed ? ed.innerText.trim() : ""; }')
        except Exception:
            return ""

    def focus_quill():
        """用 Quill API 聚焦编辑器（比 DOM .focus() 更可靠）"""
        close_safe_popup(page, logger)
        try:
            page.evaluate(
                '() => { var ed = document.querySelector(".ql-editor"); '
                'if(!ed) return; '
                'var container = ed.closest(".ql-container"); '
                'if(container && window.Quill) { '
                '  var quill = Quill.find(container); '
                '  if(quill) { quill.focus(); return; } '
                '} '
                'ed.focus(); }'
            )
            page.wait_for_timeout(200)
        except Exception:
            pass

    # 方式一：Quill API setText（最可靠，直接更新 Quill 内部状态）
    focus_quill()
    try:
        result = page.evaluate(
            '(text) => {'
            '  var ed = document.querySelector(".ql-editor"); '
            '  if(!ed) return false; '
            '  var container = ed.closest(".ql-container"); '
            '  if(container && window.Quill) { '
            '    var quill = Quill.find(container); '
            '    if(quill) { '
            '      quill.setContents([{insert: text}]); '
            '      quill.setSelection(text.length, 0); '
            '      ed.dispatchEvent(new Event("input", {bubbles: true})); '
            '      ed.dispatchEvent(new Event("change", {bubbles: true})); '
            '      return true; '
            '    } '
            '  } '
            '  return false; '
            '}',
            comment
        )
        if result:
            page.wait_for_timeout(300)
            actual = get_editor_text(editor)
            if editor_text_matches(actual, comment):
                logger.info("评论已输入编辑器(Quill API)")
                return True
    except Exception:
        pass

    # 方式二：键盘逐字输入（触发完整DOM事件链）
    focus_quill()
    try:
        page.evaluate(
            '() => { var ed = document.querySelector(".ql-editor"); '
            'if(ed) { ed.focus(); var range = document.createRange(); '
            'range.selectNodeContents(ed); var sel = window.getSelection(); '
            'sel.removeAllRanges(); sel.addRange(range); } }'
        )
        page.wait_for_timeout(100)
        page.keyboard.press("Backspace")
        page.wait_for_timeout(200)
        page.keyboard.type(comment, delay=50)
        page.wait_for_timeout(500)
        actual = get_editor_text(editor)
        if editor_text_matches(actual, comment):
            logger.info("评论已输入编辑器(keyboard)")
            return True
    except Exception:
        pass

    # 方式三：fill
    close_safe_popup(page, logger)
    try:
        editor.fill(comment, timeout=5000)
        page.wait_for_timeout(500)
        actual = get_editor_text(editor)
        if editor_text_matches(actual, comment):
            logger.info("评论已输入编辑器(fill)")
            return True
    except Exception:
        pass

    # 方式四：execCommand 选中并插入文本
    focus_quill()
    try:
        page.evaluate(
            '() => { var ed = document.querySelector(".ql-editor"); '
            'if(ed) { ed.focus(); var range = document.createRange(); '
            'range.selectNodeContents(ed); var sel = window.getSelection(); '
            'sel.removeAllRanges(); sel.addRange(range); } }'
        )
        page.wait_for_timeout(100)
        page.evaluate('(text) => { document.execCommand("insertText", false, text); }', comment)
        page.wait_for_timeout(500)
        actual = get_editor_text(editor)
        if editor_text_matches(actual, comment):
            logger.info("评论已输入编辑器(execCommand)")
            return True
    except Exception:
        pass

    logger.error("所有输入方式均失败")
    return False


def inspect_popup(page, logger):
    """读取 SweetAlert2 等弹窗内容，不关闭任何弹窗。
    业务流程开始时调用，避免误关包含关键错误信息的弹窗。
    """
    try:
        info = page.evaluate(
            '() => { var c = document.querySelector(".swal2-container"); '
            'if(!c) return null; '
            'var t = c.querySelector(".swal2-title"); '
            'var h = c.querySelector(".swal2-html-container"); '
            'return { title: t ? t.innerText.trim() : "", content: h ? h.innerText.trim() : "" }; }'
        )
        if info and (info.get("title") or info.get("content")):
            logger.info("页面弹窗: [%s] %s", info.get("title", ""), info.get("content", ""))
            return info
    except Exception:
        pass
    return None


def close_safe_popup(page, logger):
    """关闭 SweetAlert2 等遮罩弹窗，防止遮挡编辑器与提交按钮。
    输入/提交前调用，先记录弹窗内容再关闭可关闭的弹窗。
    """
    # 先读取弹窗内容（用于诊断提交失败原因）
    inspect_popup(page, logger)

    # 优先用 Escape 与按钮关闭
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    except Exception:
        pass
    for sel in (".swal2-close", ".swal2-confirm", ".swal2-cancel"):
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click(timeout=2000)
                page.wait_for_timeout(300)
        except Exception:
            continue
    # 不再直接删除未知弹窗 DOM。
    # SweetAlert 可能承载登录失效、风控、验证码或提交失败等关键信息，
    # 强行 remove 可能导致后续逻辑误判。


def get_reply_editor_text(page):
    """读取当前回复编辑器文本"""
    try:
        return page.evaluate(
            "() => { const ed = document.querySelector('.ql-editor'); "
            "return ed ? ed.innerText.trim() : ''; }"
        )
    except Exception:
        return ""


def get_visible_success_message(page):
    """读取页面上常见的成功提示；未知提示不做猜测"""
    selectors = (
        ".swal2-container .swal2-title",
        ".swal2-container .swal2-html-container",
        ".toast-success",
        ".alert-success",
        ".msg-success",
    )
    for sel in selectors:
        try:
            elements = page.query_selector_all(sel)
            for el in elements:
                if el.is_visible():
                    txt = el.inner_text().strip()
                    if txt:
                        return txt
        except Exception:
            continue
    return ""


def get_visible_error_message(page):
    """读取页面上常见的错误提示"""
    selectors = (
        ".swal2-container .swal2-title",
        ".swal2-container .swal2-html-container",
        SELECTORS["error"],
    )
    for sel in selectors:
        try:
            elements = page.query_selector_all(sel)
            for el in elements:
                if el.is_visible():
                    txt = el.inner_text().strip()
                    if txt:
                        return txt
        except Exception:
            continue
    return ""


# 水贴审核确认框特征（V3.5.1）：站点风控弹"是否继续发布"，需点击确认评论才进审核队列
_MODERATION_PROMPT_KEYWORDS = ("疑似水贴", "后台审核", "是否继续发布")


def _get_visible_swal_text(page):
    """读取 SweetAlert2 弹窗的可见文本（标题或正文）"""
    for sel in (".swal2-container .swal2-title", ".swal2-container .swal2-html-container"):
        try:
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    txt = el.inner_text().strip()
                    if txt:
                        return txt
        except Exception:
            continue
    return ""


def handle_moderation_confirm(page, logger):
    """处理"疑似水贴需后台审核"确认框（V3.5.1）

    用户实测（2026-09-09）：站点风控弹出该确认框时旧版既不确认也不取消，
    干等 10 秒靠刷新兜底，且每秒重复记两条日志。现检测到即点击"继续发布"，
    让评论进入审核队列后走正常验证流程。点击只发起一次（页面 JS 标志位
    防重，与防双击提交同一原则）。返回 True 表示检测到该弹窗。
    """
    msg = _get_visible_swal_text(page)
    if not msg or not any(k in msg for k in _MODERATION_PROMPT_KEYWORDS):
        return False
    one_line = " ".join(msg.split())
    try:
        already = page.evaluate('() => window.__caimogu_moderation_confirmed === true')
    except Exception:
        already = True  # 页面异常时不再点击，交给刷新验证兜底
    if not already:
        try:
            btn = page.query_selector(".swal2-confirm")
            if btn and btn.is_visible():
                btn.click(timeout=2000)
                logger.info("检测到水贴审核确认框，已点击【继续发布】：%s", one_line)
            else:
                logger.warning("检测到水贴审核确认框但找不到确认按钮，等待刷新验证兜底：%s", one_line)
        except Exception as e:
            # 点击可能已发出：置标志防重试，结果交给后续验证流程判断
            logger.warning("点击水贴审核确认框异常(%s)，不再重试：%s", e, one_line)
        try:
            page.evaluate('() => { window.__caimogu_moderation_confirmed = true }')
            page.wait_for_timeout(500)
        except Exception:
            pass
    return True


def get_comment_count(page, logger):
    """获取当前帖子页面的评论/回复数量，用于检测提交后新评论是否出现

    返回 None 表示无法检测到评论 DOM（与 0 条评论区分开）
    """
    try:
        count = page.evaluate(
            '''() => {
                var selectors = [
                    ".comment-list .comment-item",
                    ".reply-list .reply-item",
                    "#comments .comment",
                    ".post-comments .comment",
                    ".comment-list .item",
                    ".reply-item",
                    "[class*='comment'] [class*='item']",
                    "[class*='reply'] [class*='item']"
                ];
                for (var i = 0; i < selectors.length; i++) {
                    var items = document.querySelectorAll(selectors[i]);
                    if (items.length > 0) return items.length;
                }
                return null;
            }'''
        )
        return count
    except Exception:
        return None


def wait_reply_result(page, logger, previous_editor_text, initial_comments=None, post_id=None):
    """
    提交后判断结果：
      (True, method)   = 明确成功
      (False, "")      = 明确失败
      (None, "")       = 状态未知，不重复提交

    method: 验证方式（comment_count_increase/success_toast/comment_text_found/
            page_text_found/reload_comment_text/reload_page_text）
    initial_comments: 提交前的评论数（由 reply_to_post 在提交前获取并传入）
    """
    success_words = ("成功", "发表成功", "回复成功", "发布成功", "评论成功")
    error_words = ("失败", "错误", "禁止", "频繁", "限制", "验证码", "未登录", "登录")

    if initial_comments is not None:
        logger.info("提交前评论数: %d", initial_comments)

    last_prompt = ""  # 上一秒读到的提示文本，相同则不重复记日志（V3.5.1）
    for _ in range(10):
        page.wait_for_timeout(1000)

        # 0. 水贴审核确认框（V3.5.1）：点击"继续发布"后本秒到此为止
        if handle_moderation_confirm(page, logger):
            continue

        # 1. 检查新评论是否出现（最可靠的成功信号）
        current_comments = get_comment_count(page, logger)
        if initial_comments is not None and current_comments is not None:
            if current_comments > initial_comments:
                logger.info("评论数从 %d 增加到 %d，确认提交成功", initial_comments, current_comments)
                return True, "comment_count_increase"

        # 2/3. 读取提交提示：成功与错误弹窗共用同一 DOM，只读一次；
        #      与上一秒相同的提示不重复记日志（V3.5.1）
        msg = get_visible_success_message(page) or get_visible_error_message(page)
        if msg:
            if msg != last_prompt:
                last_prompt = msg
                if any(word in msg for word in error_words):
                    logger.warning("检测到提交错误提示: %s", msg)
                else:
                    logger.info("检测到提交提示: %s", msg)
            if any(word in msg for word in success_words):
                return True, "success_toast"
            if any(word in msg for word in error_words):
                return False, ""

        # 4. 编辑器清空后，继续等待；同时尝试文本匹配确认成功
        current = get_reply_editor_text(page)
        if not current and previous_editor_text:
            logger.info("回复编辑器已清空，继续等待最终提交状态")
            # 二级验证：在评论区域中查找已提交的评论文本
            if len(previous_editor_text) >= 5:
                verify_result = verify_existing_comment(page, previous_editor_text, logger)
                if verify_result is True:
                    logger.info("在评论区域找到已提交的评论文本，确认提交成功")
                    return True, "comment_text_found"
                # fallback：评论选择器没找到，但全页面可能包含
                try:
                    text_found = page.evaluate(
                        '(expected) => document.body.innerText.includes(expected)',
                        previous_editor_text
                    )
                    if text_found:
                        logger.info("在页面中找到已提交的评论文本，确认提交成功")
                        return True, "page_text_found"
                except Exception:
                    pass

    # 三级验证：刷新页面后检查评论文本是否出现
    if previous_editor_text and len(previous_editor_text) >= 5:
        logger.info("10秒内未能确认提交状态，尝试刷新页面后验证")
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            verify_result = verify_existing_comment(page, previous_editor_text, logger)
            if verify_result is True:
                logger.info("刷新后在评论区域找到评论文本，确认提交成功")
                return True, "reload_comment_text"
            # fallback：全页面搜索
            text_found = page.evaluate(
                '(expected) => document.body.innerText.includes(expected)',
                previous_editor_text
            )
            if text_found:
                logger.info("刷新后在页面中找到评论文本，确认提交成功")
                return True, "reload_page_text"
        except Exception as e:
            logger.warning("刷新页面验证失败: %s", e)

    logger.warning("提交结果无法明确确认，标记为未知状态")
    return None, ""


def submit_reply(page, logger):
    """查找并点击提交按钮；只负责发起一次提交"""
    close_safe_popup(page, logger)

    # 防止双击重复提交：检查JS标志位
    try:
        already_submitted = page.evaluate('() => window.__caimogu_submit_flag === true')
        if already_submitted:
            logger.warning("检测到重复提交标志，跳过本次提交")
            return False
    except Exception:
        pass

    # 检查提交按钮是否被禁用，遍历所有提交选择器
    try:
        disabled = page.evaluate(
            '''() => {
                var selectors = [".btn-reply-root", 'button:has-text("回复")',
                    'button:has-text("发表")', 'button:has-text("提交")',
                    ".submit-btn", ".btn-publish", ".btn-send", 'input[type="submit"]'];
                for (var i = 0; i < selectors.length; i++) {
                    var btn = document.querySelector(selectors[i]);
                    if (btn) {
                        return btn.disabled || btn.classList.contains("disabled") || btn.getAttribute("aria-disabled") === "true";
                    }
                }
                return false;
            }'''
        )
        if disabled:
            logger.info("提交按钮处于禁用状态，尝试触发编辑器更新")
            try:
                page.evaluate(
                    '() => { var ed = document.querySelector(".ql-editor"); '
                    'if(ed) { ed.focus(); ed.dispatchEvent(new Event("input", {bubbles: true})); '
                    'ed.dispatchEvent(new KeyboardEvent("keyup", {bubbles: true, key: "a"})); } }'
                )
                page.wait_for_timeout(500)
            except Exception:
                pass
    except Exception:
        pass

    # 优先在编辑器附近查找提交按钮，避免点到帖子列表中的回复按钮
    btn, sel = None, None
    try:
        handle = page.evaluate_handle(
            '''() => {
                var ed = document.querySelector(".ql-editor");
                if (!ed) return null;
                var container = ed.closest("form") || ed.closest(".comment-form")
                    || ed.closest(".reply-box") || ed.parentElement.parentElement;
                if (!container) return null;
                var candidates = [".btn-reply-root", ".btn-publish", ".btn-send",
                    ".submit-btn", 'button[type="submit"]'];
                for (var i = 0; i < candidates.length; i++) {
                    var b = container.querySelector(candidates[i]);
                    if (b) return b;
                }
                return null;
            }'''
        )
        btn = handle.as_element()
        if btn:
            sel = "editor-container"
    except Exception:
        pass

    # 兜底：全局查找
    if not btn:
        btn, sel = first_element(page, SELECTORS["submit"])

    if btn:
        clicked = False
        # 第一段：只负责把点击发出去。点击本身失败才用 JS 兜底，绝不重复点击。
        try:
            # 设置提交标志位，15秒后自动重置（防止异常导致永久阻塞）
            page.evaluate('() => { window.__caimogu_submit_flag = true; setTimeout(() => { window.__caimogu_submit_flag = false; }, 15000); }')
            btn.click()
            clicked = True
            logger.info("点击提交按钮: %s", sel)
        except Exception as e:
            logger.error("点击提交按钮失败: %s", e)
            # 弹窗残留遮挡时，用 JS 直接派发点击
            try:
                page.evaluate('() => { window.__caimogu_submit_flag = true; setTimeout(() => { window.__caimogu_submit_flag = false; }, 15000); }')
                page.evaluate("(el) => el.click()", btn)
                clicked = True
                logger.info("JS 兜底点击提交按钮: %s", sel)
            except Exception as e2:
                # 提交失败，重置标志位
                try:
                    page.evaluate('() => { window.__caimogu_submit_flag = false; }')
                except Exception:
                    pass
                logger.error("JS 兜底点击仍失败: %s", e2)

        if clicked:
            # 第二段：点击已发出。等待阶段的异常不能再补点，否则会重复回复。
            try:
                page.wait_for_timeout(2000)
            except Exception:
                logger.warning("提交后页面等待异常，按已提交处理")
            return True
        return False

    # 备选：Ctrl+Enter
    try:
        page.evaluate('() => { window.__caimogu_submit_flag = true; setTimeout(() => { window.__caimogu_submit_flag = false; }, 15000); }')
        page.keyboard.press("Control+Enter")
        logger.info("通过 Ctrl+Enter 提交")
        page.wait_for_timeout(2000)
        return True
    except Exception:
        logger.error("未找到提交按钮")
        return False


def reply_to_post(page, post_url, config, logger, post_id=None,
                  prior_attempts=0, previous_status=None):
    """打开帖子并回复（页面交互层，评论生成委托给 generate_comment）
    返回 (status, comment, meta): status="SUCCESS"/"FAILED"/"UNKNOWN"/"AUTH_EXPIRED"
    meta 包含 quality_score, comment_source, duration_ms, title, verification, error, attempts

    prior_attempts/previous_status: 恢复场景下上次处理的次数与来源状态
    """
    start_time = time.time()
    pid = post_id or normalize_post_id(post_url)
    attempts = (prior_attempts or 0) + 1
    logger.info("[POST %s] DISCOVERED (attempts=%d%s)", pid, attempts,
                ", 恢复自 " + previous_status if previous_status else "")

    meta = {"quality_score": 0, "comment_source": "", "duration_ms": 0,
            "title": "", "verification": "", "error": None, "attempts": attempts}

    submitted = False
    comment = ""

    try:
        timeout = config.get("page_timeout_ms", 90000)
        nav_ok = goto_with_retry(page, post_url, logger, timeout=timeout)
        page_url = getattr(page, "url", post_url)
        if not nav_ok or not page_url_matches_post_id(page_url, pid):
            logger.error("[POST %s] 页面加载失败或 URL 不匹配，禁止回复: %s", pid, page_url)
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "navigation_failed"
            record_post_execution(pid, post_url[:80], "FAILED", attempts=attempts,
                                   previous_status=previous_status,
                                   duration_ms=meta["duration_ms"], error="navigation_failed")
            return ("FAILED", None, meta)
        page.wait_for_timeout(3000)
        inspect_popup(page, logger)

        # 提取帖子信息
        title, content = extract_post_info(page)
        meta["title"] = (title or "")[:80]
        logger.info("帖子标题: %s", title)

        # 生成评论（纯逻辑，不涉及页面操作）；V3.3-beta 起返回结构化元数据
        gen = generate_comment(title, content, config)
        comment = gen["comment"]
        comment_source = gen["source"]
        ai_attempts = gen["ai_attempts"]
        fallback_reason = gen["fallback_reason"] if gen["fallback"] else ""
        if comment == "SKIP":
            skip_why = ("判断为不可回复" if not gen.get("fallback")
                        else "AI 失败且无可靠细节模板，跳过此帖")
            logger.info("[POST %s] SKIPPED - %s", pid, skip_why)
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "judged_skip"
            record_post_execution(pid, title, "SKIPPED", comment_source=comment_source,
                                   attempts=attempts, previous_status=previous_status,
                                   ai_attempts=ai_attempts, error="judged_skip")
            return ("FAILED", None, meta)
        logger.info("[POST %s] GENERATED: %s", pid, comment)
        meta["comment_source"] = comment_source
        meta["ai_attempts"] = ai_attempts
        meta["fallback_reason"] = fallback_reason
        if fallback_reason:
            logger.info("[POST %s] 评论来源: %s (AI尝试%d次, 回退原因=%s)",
                        pid, comment_source, ai_attempts, fallback_reason)
        else:
            logger.info("[POST %s] 评论来源: %s", pid, comment_source)

        # 评论质量评分
        quality_score, quality_detail = score_comment_quality(comment, title, content)

        # 评论重复检测（V3.3-final：高重复直接拒绝并重新生成，而非扣分照发）
        recent = get_recent_comments(days=7)
        if recent:
            is_sim, max_sim, sim_comment = is_comment_too_similar(comment, recent)
            if is_sim:
                logger.warning("[POST %s] 评论与历史相似度 %.0f%%，拒绝并重新生成: %s",
                               pid, max_sim * 100, sim_comment[:30])
                gen2 = generate_comment(title, content, config)
                comment2 = gen2["comment"]
                if comment2 != "SKIP" and _is_reply_valid(comment2, title, content):
                    is_sim2, max_sim2, _ = is_comment_too_similar(comment2, recent)
                    if not is_sim2:
                        logger.info("[POST %s] 重新生成通过重复检测，采用新评论", pid)
                        comment = comment2
                        comment_source = gen2["source"]
                        ai_attempts = gen2["ai_attempts"]
                        fallback_reason = gen2["fallback_reason"] if gen2["fallback"] else ""
                        meta["comment_source"] = comment_source
                        meta["ai_attempts"] = ai_attempts
                        meta["fallback_reason"] = fallback_reason
                        quality_score, quality_detail = score_comment_quality(comment, title, content)
                    else:
                        logger.warning("[POST %s] 重新生成仍相似度 %.0f%%，放弃该帖子",
                                       pid, max_sim2 * 100)
                        meta["duration_ms"] = int((time.time() - start_time) * 1000)
                        meta["error"] = "too_similar"
                        record_post_execution(pid, title, "FAILED", comment=comment,
                                               comment_source=comment_source, attempts=attempts,
                                               previous_status=previous_status,
                                               ai_attempts=ai_attempts, fallback_reason=fallback_reason,
                                               duration_ms=meta["duration_ms"], error="too_similar")
                        return ("FAILED", None, meta)
                else:
                    logger.warning("[POST %s] 重新生成失败或无效，放弃该帖子", pid)
                    meta["duration_ms"] = int((time.time() - start_time) * 1000)
                    meta["error"] = "too_similar"
                    record_post_execution(pid, title, "FAILED", comment=comment,
                                           comment_source=comment_source, attempts=attempts,
                                           previous_status=previous_status,
                                           ai_attempts=ai_attempts, fallback_reason=fallback_reason,
                                           duration_ms=meta["duration_ms"], error="too_similar")
                    return ("FAILED", None, meta)

        logger.info("[POST %s] 质量评分: %d/100 (%s)", pid, quality_score, quality_detail)
        meta["quality_score"] = quality_score

        # 滚动到底部
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)

        # 查找编辑器
        editor = find_editor(page, logger)
        if not editor:
            logger.error("未找到回复输入框，跳过此帖子")
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "editor_not_found"
            record_post_execution(pid, title, "FAILED", attempts=attempts,
                                   previous_status=previous_status, error="editor_not_found",
                                   duration_ms=meta["duration_ms"])
            return ("FAILED", None, meta)

        # 输入评论
        if not input_comment(page, editor, comment, logger):
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "input_failed"
            record_post_execution(pid, title, "FAILED", comment=comment,
                                   comment_source=comment_source, attempts=attempts,
                                   previous_status=previous_status,
                                   duration_ms=meta["duration_ms"], error="input_failed")
            return ("FAILED", None, meta)

        # 提交回复前保存编辑器内容。
        previous_editor_text = get_reply_editor_text(page)
        if not previous_editor_text:
            logger.error("提交前读取不到编辑器内容，停止提交")
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "editor_empty"
            record_post_execution(pid, title, "FAILED", comment=comment,
                                   comment_source=comment_source, attempts=attempts,
                                   previous_status=previous_status,
                                   duration_ms=meta["duration_ms"], error="editor_empty")
            return ("FAILED", None, meta)

        # 提交前记录评论数，提交后检测是否增加（核心修复）
        initial_comments = get_comment_count(page, logger)

        logger.info("[POST %s] SUBMITTED", pid)
        # 只发起一次提交。状态未知时绝不自动再次点击，避免重复回复。
        if not submit_reply(page, logger):
            meta["duration_ms"] = int((time.time() - start_time) * 1000)
            meta["error"] = "submit_failed"
            record_post_execution(pid, title, "FAILED", comment=comment,
                                   comment_source=comment_source, attempts=attempts,
                                   previous_status=previous_status,
                                   duration_ms=meta["duration_ms"], error="submit_failed")
            return ("FAILED", None, meta)

        submitted = True
        result, verify_method = wait_reply_result(page, logger, previous_editor_text,
                                                   initial_comments=initial_comments, post_id=post_id)

        meta["duration_ms"] = int((time.time() - start_time) * 1000)

        # 登录失效需要单独处理：提交已发出但无法确认结果，转入 PENDING_VERIFY。
        if result is False:
            err = get_visible_error_message(page)
            if "登录" in err or "登陆" in err:
                logger.error("登录状态已失效！请运行 --set-creds 保存账号密码以自动重登")
                logger.info("[POST %s] AUTH_EXPIRED -> PENDING_VERIFY", pid)
                meta["error"] = "auth_expired"
                record_post_execution(pid, title, "AUTH_EXPIRED", comment=comment,
                                       comment_source=comment_source, attempts=attempts,
                                       previous_status=previous_status,
                                       ai_attempts=ai_attempts, fallback_reason=fallback_reason,
                                       duration_ms=meta["duration_ms"], error="auth_expired")
                mark_pending_verify(pid, post_url, title, comment,
                                    reason="auth_expired", attempts=attempts,
                                    previous_status="AUTH_EXPIRED")
                return ("AUTH_EXPIRED", comment, meta)

        if result is True:
            logger.info("[POST %s] SUCCESS", pid)
            # 成功提示出现后再关闭可关闭的提示，不删除未知弹窗。
            close_safe_popup(page, logger)
            meta["verification"] = verify_method or "unverified"
            record_post_execution(pid, title, "SUCCESS", comment=comment,
                                   comment_source=comment_source,
                                   quality_score=quality_score, attempts=attempts,
                                   previous_status=previous_status,
                                   ai_attempts=ai_attempts, fallback_reason=fallback_reason,
                                   duration_ms=meta["duration_ms"],
                                   verification=verify_method)
            return ("SUCCESS", comment, meta)

        if result is None:
            # 状态未知：不要把它记为成功，也不要再次提交。
            logger.warning("[POST %s] UNKNOWN - 状态未知，转入待验证，不重复提交", pid)
            record_post_execution(pid, title, "UNKNOWN", comment=comment,
                                   comment_source=comment_source,
                                   quality_score=quality_score, attempts=attempts,
                                   previous_status=previous_status,
                                   ai_attempts=ai_attempts, fallback_reason=fallback_reason,
                                   duration_ms=meta["duration_ms"])
            return ("UNKNOWN", comment, meta)

        logger.info("[POST %s] FAILED", pid)
        meta["error"] = "result_false"
        record_post_execution(pid, title, "FAILED", comment=comment,
                               comment_source=comment_source, attempts=attempts,
                               previous_status=previous_status,
                               duration_ms=meta["duration_ms"], error="result_false")
        return ("FAILED", None, meta)

    except Exception as e:
        logger.error("回复帖子时出错: %s", e)
        meta["duration_ms"] = int((time.time() - start_time) * 1000)
        meta["error"] = str(e)
        if submitted:
            logger.warning("[POST %s] 已提交但后续确认异常，转入待验证", pid)
            record_post_execution(
                pid,
                meta.get("title", ""),
                "UNKNOWN",
                comment=comment,
                comment_source=meta.get("comment_source", ""),
                quality_score=meta.get("quality_score", 0),
                attempts=attempts,
                previous_status=previous_status,
                ai_attempts=meta.get("ai_attempts", 0),
                fallback_reason=meta.get("fallback_reason", ""),
                duration_ms=meta["duration_ms"],
                error=str(e),
            )
            return ("UNKNOWN", comment, meta)

        record_post_execution(pid, meta.get("title", ""), "FAILED", attempts=attempts,
                               previous_status=previous_status,
                               error=str(e), duration_ms=meta["duration_ms"])
        return ("FAILED", None, meta)


def verify_existing_comment(page, expected_comment, logger):
    """检查页面上是否已存在之前提交的评论文本（三态，V3.3-alpha 修复）

    保守处理：只能证明相同文本出现在页面上，不能确定是当前账号发表的。
    返回:
      True  = 明确找到评论
      False = 明确扫描到了评论列表，但没有找到（可安全重新提交）
      None  = 评论列表没有成功加载 / 无法判断（绝对不能重新提交）
    """
    if not expected_comment:
        return None
    try:
        result = page.evaluate(
            '''(expected) => {
                var selectors = [
                    ".comment-list .comment-item",
                    ".reply-list .reply-item",
                    "#comments .comment",
                    ".post-comments .comment",
                    "[class*='comment'] [class*='item']",
                    "[class*='reply'] [class*='item']"
                ];
                var scanned = false;
                for (var i = 0; i < selectors.length; i++) {
                    var items = document.querySelectorAll(selectors[i]);
                    if (items.length > 0) {
                        scanned = true;
                        for (var j = 0; j < items.length; j++) {
                            if (items[j].textContent.includes(expected)) {
                                return {found: true, scanned: true};
                            }
                        }
                    }
                }
                return {found: false, scanned: scanned};
            }''',
            expected_comment
        )
        if not isinstance(result, dict):
            return None
        if result.get("found"):
            return True
        if result.get("scanned"):
            return False
        return None
    except Exception:
        return None


# ============================================================
#  9. 登录流程
# ============================================================

def setup_login():
    """兜底登录配置：打开浏览器让用户手动登录，保存登录状态

    主路径是 --set-creds 账号密码自动登录；本函数只服务"账号没设密码 /
    只能用微信扫码"的场景，以及风控时的人工介入。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[错误] 未安装 Playwright，请先运行:")
        print("  pip install -r requirements.txt")
        print("  playwright install chromium")
        input("按回车键退出...")
        return

    print("=" * 50)
    print("  采蘑菇论坛 - 手动登录（兜底）")
    print("=" * 50)
    print()
    print("注意：这是兜底路径。如果账号已设置密码，更推荐运行")
    print("      python caimogu_signin.py --set-creds")
    print("保存账号密码，令牌到期就能自动重登，不用每周手动登一次。")
    print()
    print("即将打开浏览器，请在浏览器中手动登录采蘑菇论坛。")
    print("登录成功后，回到这里按回车键保存登录状态。")
    print()
    input("按回车键打开浏览器...")

    with sync_playwright() as p:
        browser, context = create_context(p, headless=False)
        try:
            page = context.new_page()
            page.goto("https://www.caimogu.cc/login.html")
            print()
            print("浏览器已打开采蘑菇论坛登录页面。")
            print("请在浏览器中完成登录操作。")
            print("(支持手机号登录、微信登录、Apple登录)")
            print()
            input(">>> 登录完成后按回车键保存 <<<")

            state = context.storage_state()
            save_auth_state(state)
            print()
            print("[成功] 登录状态已加密保存到: %s" % PATHS["auth_enc"])
            print()
            print("配置完成！接下来你可以：")
            print("  1. 运行 python caimogu_signin.py 手动测试签到")
            print("  2. 运行 python caimogu_signin.py --set-creds 保存账号密码，"
                  "以后自动重登")
            print("  3. 双击 打开主界面.bat 使用图形界面")
            print()
        finally:
            context.close()
            browser.close()
    input("按回车键退出...")


def _element_is_visible(page, selector):
    """判断元素存在且真实可见（用于识别动态加载的图形验证码）"""
    try:
        el = page.query_selector(selector)
        if not el:
            return False
        return bool(page.evaluate(
            """(s) => {
                const e = document.querySelector(s);
                if (!e) return false;
                const st = getComputedStyle(e);
                const r = e.getBoundingClientRect();
                return st.display !== 'none' && st.visibility !== 'hidden'
                       && r.width > 0 && r.height > 0;
            }""", selector))
    except Exception:
        return False


def _login_error_text(page):
    """读取登录页可见的错误提示（SweetAlert / toast / 内联错误）"""
    try:
        return page.evaluate(
            """() => {
                const sels = [
                    '.swal2-container .swal2-title',
                    '.swal2-container .swal2-html-container',
                    '.toast-error', '.alert-error', '.msg-error',
                    '.error', '.layui-layer-content',
                ];
                for (const s of sels) {
                    for (const e of document.querySelectorAll(s)) {
                        const t = (e.innerText || '').trim();
                        if (!t) continue;
                        const st = getComputedStyle(e);
                        const r = e.getBoundingClientRect();
                        if (st.display !== 'none' && r.width > 0) return t.slice(0, 200);
                    }
                }
                return '';
            }""")
    except Exception:
        return ""


def auto_login(context, account, password, logger):
    """用保存的账号密码自动登录（V3.7.0）

    返回 (ok, msg)：
      ok=True               登录成功，context.storage_state() 已由调用方保存
      ok=False, msg=...     失败原因；msg == "captcha" 表示站点要求图形验证码

    安全约束：
      - 单次调用只尝试一次，绝不循环重试，避免触发站点风控
      - 出现图形验证码立即放弃，转人工
      - 全程复用 create_context 的随机 viewport / UA
    """
    if not account or not password:
        return False, "no_creds"

    page = None
    try:
        page = context.new_page()
        logger.info("令牌即将过期，尝试使用保存的账号自动登录")
        if not goto_with_retry(page, "https://www.caimogu.cc/login.html",
                               logger, timeout=45000, retries=1):
            return False, "login_page_load_failed"

        # 切到「手机号 / 账号 登录」tab（默认展示的是微信快速登录）
        switched = False
        try:
            page.click(".switch-login", timeout=5000)
            switched = True
        except Exception:
            # 兜底：按文本找
            try:
                page.click('text=手机号 / 账号 登录', timeout=5000)
                switched = True
            except Exception:
                pass
        if not switched:
            logger.warning("未找到账号登录入口，放弃自动登录")
            return False, "switch_login_not_found"

        page.wait_for_timeout(1500)

        # 站点风控兜底：动态加载出图形验证码就立即停手
        if _element_is_visible(page, 'input[name=verifycode]') \
                or _element_is_visible(page, '.img-verifycode'):
            logger.warning("登录页出现图形验证码，放弃自动登录（转人工）")
            return False, "captcha"

        acc = page.query_selector('input[name=account]')
        pwd = page.query_selector('input[name=password]')
        if not acc or not pwd:
            logger.warning("账号密码输入框未找到，放弃自动登录")
            return False, "form_not_found"

        acc.fill(account)
        pwd.fill(password)
        page.wait_for_timeout(300)

        # 提交前再查一次验证码（填表过程可能触发风控加载）
        if _element_is_visible(page, 'input[name=verifycode]') \
                or _element_is_visible(page, '.img-verifycode'):
            logger.warning("登录页出现图形验证码，放弃自动登录（转人工）")
            return False, "captcha"

        submit = None
        for sel in ('.btn-login', '.btn-login.btn-primary',
                    'button:has-text("登录")'):
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    submit = el
                    break
            except Exception:
                continue
        if submit is None:
            logger.warning("未找到登录按钮，放弃自动登录")
            return False, "submit_not_found"

        submit.click()
        logger.info("已提交账号密码，等待登录结果...")

        # 等待跳转到 redirect（成功标志）或错误提示出现
        deadline = time.time() + 25
        ok = False
        while time.time() < deadline:
            page.wait_for_timeout(1000)
            url = getattr(page, "url", "")
            if "/login/redirect" in url or "/login.html" not in url:
                ok = True
                break
            err = _login_error_text(page)
            if err:
                logger.warning("自动登录被拒绝: %s", err)
                return False, "login_rejected: %s" % err
        if not ok:
            logger.warning("自动登录等待超时，未观察到跳转")
            return False, "login_timeout"

        # 成功跳转后再确认一次登录态，避免"跳转了但会话没建立"。
        # 注意：必须用当前 context 的实际 cookie 校验，不能读文件里的旧状态
        # （此时新登录态还没落盘，读文件会拿到已过期的令牌而误判失败）。
        page.wait_for_timeout(2000)
        fresh_state = context.storage_state()
        if not check_login_status(page, logger, fresh_state):
            logger.warning("自动登录后登录态校验未通过")
            return False, "verify_failed"

        logger.info("账号密码自动登录成功")
        return True, "ok"

    except Exception as e:
        logger.warning("自动登录异常: %s", e)
        return False, "exception: %s" % e
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass


def try_auto_login(logger, config, reason):
    """统一的自动登录入口：有凭证就试一次，结果统一记日志

    返回 True 表示登录成功（调用方应重新读取 auth_state 继续流程）。
    只在这里做，保证"单次运行最多自动登录一次"的熔断语义。
    """
    if not has_creds():
        logger.info("未保存登录凭证，跳过自动登录（%s）", reason)
        return False
    account, password = load_creds()
    if not account or not password:
        logger.info("登录凭证为空，跳过自动登录（%s）", reason)
        return False

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, context = create_context(p, headless=config.get("headless", True))
        try:
            ok, msg = auto_login(context, account, password, logger)
            if not ok:
                return False
            state = context.storage_state()
            save_auth_state(state)
            logger.info("自动登录态已加密保存到: %s", PATHS["auth_enc"])
            return True
        finally:
            context.close()
            browser.close()


def check_token_expiry_local(state):
    """本地检查 cmg_token 过期状态（不联网、不启动浏览器）（V3.6.0）

    返回 (status, exp_dt)：status ∈ {"ok", "expired", "no_token"}
    """
    try:
        for cookie in (state or {}).get('cookies', []):
            if cookie.get('name') == 'cmg_token':
                expires = cookie.get('expires', -1)
                if expires > 0:
                    exp_time = datetime.fromtimestamp(expires)
                    if exp_time < datetime.now():
                        return ("expired", exp_time)
                    return ("ok", exp_time)
                return ("ok", None)  # 会话 Cookie，无固定过期时间
    except Exception:
        pass
    return ("no_token", None)


def check_login_status(page, logger, auth_state=None):
    """检查登录状态是否有效"""
    state = auth_state if auth_state is not None else load_auth_state()
    # 以浏览器上下文里实际的 Cookie 为准（防止传入的旧 state 与 context 不一致）
    try:
        ctx_cookies = page.context.cookies("https://www.caimogu.cc")
    except Exception:
        ctx_cookies = (state or {}).get("cookies", [])
    tk_status, exp_time = check_token_expiry_local({"cookies": ctx_cookies})
    if tk_status != "ok":
        if tk_status == "expired" and exp_time is not None:
            logger.error("登录令牌(cmg_token)已于 %s 过期", exp_time.strftime('%Y-%m-%d %H:%M'))
        else:
            logger.warning("浏览器上下文中不存在 cmg_token，判定未登录")
        return False
    if tk_status == "ok" and exp_time:
        days_left = (exp_time - datetime.now()).days
        if days_left <= 2:
            logger.warning("登录令牌将在 %d 天后过期，请尽快重新登录", days_left)
        logger.info("登录令牌有效期至: %s", exp_time.strftime('%Y-%m-%d %H:%M'))

    try:
        # 站点真实设置页是 /user/my/setting.html（旧地址 /user/setting.html 恒返回
        # 「访问页面不存在」，且未登录也不会跳转 URL，必须检查页面正文内容）。
        settings_url = "https://www.caimogu.cc/user/my/setting.html"
        if not goto_with_retry(page, settings_url, logger, timeout=30000):
            logger.error("个人中心页面加载失败，无法确认登录状态")
            return False

        current_url = getattr(page, "url", "")
        if not page_url_is_user_settings(current_url):
            logger.warning("个人中心未正常打开，当前 URL: %s", current_url)
            return False

        # 轮询等待前端异步渲染出个人资料或明确的未登录提示（最多 10 秒）
        body_text = ""
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                body_text = page.inner_text("body") or ""
            except Exception:
                body_text = ""
            if any(k in body_text for k in ("个人资料", "用户信息不存在", "访问页面不存在")):
                break
            page.wait_for_timeout(500)

        if "用户信息不存在" in body_text or "访问页面不存在" in body_text:
            logger.warning("个人中心返回未登录/无效页提示，判定登录已失效")
            return False
        if "个人资料" not in body_text and "个人中心" not in body_text:
            logger.warning("个人中心资料未加载出来，判定登录态不可靠: %s", body_text[:80])
            return False

        logger.info("已通过个人中心确认登录状态有效")
        return True
    except Exception as e:
        logger.warning("检查登录状态时出错: %s", e)
        return False

# ============================================================
#  10. 签到流程
# ============================================================

def show_notification(title, message):
    """显示 Windows 弹窗通知（后台签到失败时提醒用户）"""
    try:
        import ctypes
        # MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST = 0x30 | 0x10000 | 0x40000
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x30 | 0x10000 | 0x40000)
    except Exception:
        pass


def _relogin_hint():
    """重新登录指引：有凭证时引导自动重登，否则给出人工入口"""
    if getattr(sys, "frozen", False):
        return "请双击本程序打开主界面，点击【登录设置】重新登录"
    return "请运行：\npython caimogu_signin.py --set-creds"


def maybe_remind_token_expiry(exp_time, logger):
    """令牌临近过期时弹窗提醒，每天最多一次（V3.6.0）

    预警原本只写日志，后台自启模式看不到；改为剩余 ≤2 天时弹窗，
    提醒日期记录在 replied_posts.json，同一天不重复弹。
    """
    days_left = (exp_time - datetime.now()).days
    if days_left > 2:
        return
    data = load_json(PATHS["replied"], {})
    today = date.today().isoformat()
    if data.get("token_reminder_date") == today:
        return
    data["token_reminder_date"] = today
    try:
        save_json(PATHS["replied"], data)
    except Exception:
        pass
    logger.warning("登录令牌将在 %d 天后过期（%s），已弹窗提醒",
                   days_left, exp_time.strftime('%Y-%m-%d %H:%M'))
    if has_creds():
        show_notification(
            "采蘑菇签到 - 登录即将过期",
            "登录令牌将在 %d 天后过期（%s）。\n\n"
            "已保存账号密码，下次运行会自动重新登录，无需处理。" % (
                days_left, exp_time.strftime('%m月%d日 %H:%M')))
    else:
        show_notification(
            "采蘑菇签到 - 登录即将过期",
            "登录令牌将在 %d 天后过期（%s）。\n\n"
            "建议运行 python caimogu_signin.py --set-creds 保存账号密码，"
            "之后到期可自动重登；否则请在【登录设置】里手动登录一次。" % (
                days_left, exp_time.strftime('%m月%d日 %H:%M')))


def run_signin():
    """执行自动签到主流程"""
    logger = setup_logging()
    config = load_config()

    logger.info("=" * 50)
    logger.info("采蘑菇论坛自动签到开始 (V%s)", VERSION)
    logger.info("时间: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    logger.info("=" * 50)

    if not has_auth_state():
        # 有账号密码凭证时直接自动登录生成登录态，不再要求先手动登录过一次
        if has_creds():
            logger.info("未找到登录状态文件，但已保存账号密码，尝试自动登录...")
            try:
                if try_auto_login(logger, config, "未找到本地登录状态文件"):
                    logger.info("自动登录成功，已生成登录状态文件")
            except Exception as e:
                logger.warning("自动登录异常: %s", e)
        if not has_auth_state():
            logger.error("未找到登录状态文件，且自动登录未成功！")
            logger.error("请点【登录设置】确认账号密码，或用浏览器手动登录（%s）", _relogin_hint())
            show_notification("采蘑菇签到失败",
                              "未找到登录状态，自动登录未成功。\n\n" + _relogin_hint())
            return

    # V3.6.0：本地预检令牌，已过期则直接退出，不再白启动浏览器（省约 40 秒）；
    # 临期（≤2 天）则弹窗提醒，每天一次。
    # V3.7.0：过期或临期（≤AUTO_LOGIN_THRESHOLD_DAYS 天）时，若保存了账号密码
    # 则先自动登录一次，成功即继续本次签到；失败再走原有的人工提示。
    auth_state0 = load_auth_state()
    auto_login_needed = False
    auto_login_reason = ""
    if auth_state0:
        tk_status, tk_exp = check_token_expiry_local(auth_state0)
        if tk_status == "expired":
            logger.error("登录令牌(cmg_token)已于 %s 过期", tk_exp.strftime('%Y-%m-%d %H:%M'))
            auto_login_needed = True
            auto_login_reason = "令牌已过期"
        elif tk_status == "no_token" and has_creds():
            logger.warning("本地登录状态缺少 cmg_token，尝试账号密码自动重登")
            auto_login_needed = True
            auto_login_reason = "本地缺少登录令牌"
        elif tk_status == "ok" and tk_exp:
            days_left = (tk_exp - datetime.now()).days
            maybe_remind_token_expiry(tk_exp, logger)
            if days_left <= AUTO_LOGIN_THRESHOLD_DAYS:
                auto_login_needed = True
                auto_login_reason = "令牌剩余 %d 天" % days_left

    if auto_login_needed:
        try:
            relogin_ok = try_auto_login(logger, config, auto_login_reason)
        except Exception as e:
            logger.warning("自动登录流程异常: %s", e)
            relogin_ok = False
        if relogin_ok:
            logger.info("自动登录成功，继续本次签到")
            auth_state0 = load_auth_state()
        else:
            logger.error("自动登录未成功，请重新配置登录。")
            logger.error("请运行: python caimogu_signin.py --set-creds 保存账号密码")
            show_notification("采蘑菇签到失败",
                              "%s，自动登录未成功。\n\n%s" % (
                                  auto_login_reason, _relogin_hint()))
            return

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error("未安装 Playwright，请先运行: pip install -r requirements.txt 和 playwright install chromium")
        show_notification("采蘑菇签到失败", "未安装 Playwright。\n\n请运行：\npip install -r requirements.txt\nplaywright install chromium")
        return

    reply_count = config.get("reply_count", 3)
    headless = config.get("headless", True)
    already_count = get_today_reply_count()
    if already_count >= reply_count:
        logger.info("今天已经成功回复 %d 条，已达到目标，自动跳过。", already_count)
        return
    remaining_count = reply_count - already_count
    logger.info("今天已记录成功回复 %d 条，本次还需要回复 %d 条。", already_count, remaining_count)

    lock = SingleInstanceLock(PATHS["lock"])
    if not lock.acquire():
        logger.warning("另一个签到进程正在运行，本次跳过")
        return

    try:
        _run_signin_locked(logger, config, reply_count, headless, already_count, remaining_count, sync_playwright)
    finally:
        lock.release()


def _run_signin_locked(logger, config, reply_count, headless, already_count, remaining_count, sync_playwright):
    """实际签到逻辑（在获取单实例锁后执行）"""
    run_start_time = time.time()
    stats = {
        "target": reply_count, "success": 0, "failed": 0,
        "unknown": 0, "skipped": 0, "ai_comments": 0,
        "template_comments": 0, "quality_scores": [], "duration_s": 0,
        # V3.3-beta 评论来源细分
        "ai_retry_comments": 0, "template_fallback_comments": 0,
        "fallback_reasons": {},
    }
    auth_state = load_auth_state()
    if not auth_state:
        logger.error("登录状态读取失败或不存在，请重新配置登录。")
        logger.error("请运行: python caimogu_signin.py --set-creds 保存账号密码")
        show_notification("采蘑菇签到失败", "登录状态读取失败或不存在。\n\n" + _relogin_hint())
        return

    with sync_playwright() as p:
        browser, context = create_context(
            p, headless=headless, storage_state=auth_state
        )
        login_ok = False
        try:
            page = context.new_page()

            if not check_login_status(page, logger, auth_state):
                # V3.7.0：服务端判定失效（本地令牌看着没过期但服务端已踢）时，
                # 也尝试一次自动登录。try_auto_login 内部自带"单次运行最多一次"
                # 的熔断标记，这里失败就直接转人工。
                logger.warning("服务端登录校验未通过，尝试一次自动登录")
                account, password = load_creds()
                if account and password:
                    ok, msg = auto_login(context, account, password, logger)
                    if ok:
                        state = context.storage_state()
                        save_auth_state(state)
                        logger.info("自动登录态已加密保存，用新会话继续签到")
                        try:
                            page.close()
                        except Exception:
                            pass
                        page = context.new_page()
                        auth_state = state
                    else:
                        logger.error("自动登录未成功（%s），请重新配置登录。", msg)
                        logger.error("请运行: python caimogu_signin.py --set-creds 保存账号密码")
                        show_notification(
                            "采蘑菇签到失败",
                            "登录状态已失效，自动登录也未成功（%s）。\n\n%s" % (
                                msg, _relogin_hint()))
                        return
                else:
                    logger.error("登录状态已失效！请重新配置登录。")
                    logger.error("请运行: python caimogu_signin.py --set-creds 保存账号密码")
                    show_notification("采蘑菇签到失败", "登录状态已失效！\n\n" + _relogin_hint())
                    return

            logger.info("登录状态有效")
            login_ok = True

            posts = get_post_list(page, config, remaining_count, logger)
            if not posts:
                logger.error("未获取到帖子列表，签到失败")
                show_notification("采蘑菇签到失败", "未获取到帖子列表，可能是网络问题或页面结构变化。")
                return

            success_count = already_count
            replied_ids = set(get_today_replied_ids())
            replied_history = get_replied_history()
            unknown_posts = get_unknown_posts()
            auth_expired = False
            auth_relogin_tried = False
            for i, post in enumerate(posts):
                if success_count >= reply_count:
                    break

                # 帖子 ID 统一规范化
                post_id = normalize_post_id(post["url"])

                # 跳过今天已回复过的帖子（防止中断后重复回复）
                if post_id in replied_ids:
                    logger.info("跳过今天已回复的帖子: %s", post["title"])
                    continue

                # 跳过30天内已回复过的帖子（防止跨天重复回复）
                if post_id in replied_history:
                    logger.info("跳过近期已回复的帖子: %s", post["title"])
                    continue

                logger.info("--- 扫描候选帖 %d，目标进度 %d/%d ---",
                            i + 1, success_count, reply_count)
                logger.info("标题: %s", post["title"])

                # 挂起帖子优先验证（PENDING_VERIFY / 旧版 pending_review 均走此流程）：
                # 已执行过提交但结果未确认，先检查评论是否已存在，确认前绝不再次提交。
                prior_attempts, prior_status = 0, None
                if post_id in unknown_posts:
                    pending_entry = unknown_posts[post_id]
                    expected = pending_entry.get("comment", "")
                    prior_attempts = pending_entry.get("attempts", 1)
                    prior_status = pending_origin_status(pending_entry)
                    if not expected:
                        logger.info("上次挂起记录缺少评论文本，无法验证，继续挂起: %s", post["title"])
                        stats["skipped"] += 1
                        continue
                    logger.info("发现挂起记录(status=%s, reason=%s, attempts=%d)，优先验证评论是否已存在",
                                pending_entry.get("status", "pending_review"),
                                pending_entry.get("reason", "unknown"),
                                prior_attempts)
                    timeout = config.get("page_timeout_ms", 90000)
                    pending_nav_ok = goto_with_retry(page, post["url"], logger, timeout=timeout)
                    pending_page_url = getattr(page, "url", post["url"])
                    if not pending_nav_ok or not page_url_matches_post_id(pending_page_url, post_id):
                        logger.warning("[POST %s] 挂起验证页面加载失败，继续挂起避免误判", post_id)
                        stats["skipped"] += 1
                        continue
                    page.wait_for_timeout(3000)
                    verify_result = verify_existing_comment(page, expected, logger)
                    if verify_result is True:
                        logger.info("[POST %s] VERIFIED - 确认上次评论已存在", post_id)
                        success_count += 1
                        stats["success"] += 1
                        mark_today_progress(success_count, reply_count, post_id, result=True)
                        record_post_execution(post_id, post["title"][:80], "VERIFIED",
                                               comment=expected,
                                               attempts=prior_attempts + 1,
                                               previous_status=prior_status,
                                               verification="existing_comment")
                        replied_ids.add(post_id)
                        replied_history.add(post_id)
                        unknown_posts.pop(post_id, None)
                        if success_count < reply_count:
                            mean = (config["min_delay"] + config["max_delay"]) / 2
                            std = (config["max_delay"] - config["min_delay"]) / 4
                            delay = max(config["min_delay"], min(config["max_delay"], int(random.gauss(mean, std))))
                            logger.info("等待 %d 秒...", delay)
                            time.sleep(delay)
                        continue
                    elif verify_result is False:
                        # 三态语义下 False = 已扫描评论列表且明确不存在，可安全重新提交
                        logger.info("上次评论确认不存在（已扫描评论列表），尝试重新回复: %s", post["title"])
                        unknown_posts.pop(post_id, None)
                    else:
                        # None = 评论列表未加载/无法判断：继续挂起，绝对不能提交
                        logger.info("上次评论无法检测，继续挂起避免重复提交: %s", post["title"])
                        stats["skipped"] += 1
                        continue

                result, reply_comment, meta = reply_to_post(
                    page, post["url"], config, logger, post_id=post_id,
                    prior_attempts=prior_attempts, previous_status=prior_status)

                if result == "AUTH_EXPIRED":
                    # reply_to_post 内已通过 mark_pending_verify 落盘，这里同步本地缓存；
                    # 若已保存账号密码，单次运行允许自动重登一次后继续剩余签到
                    unknown_posts = get_unknown_posts()
                    if not auth_relogin_tried and has_creds():
                        auth_relogin_tried = True
                        logger.warning("服务端在回帖时判定未登录，尝试用已保存的账号密码自动重登...")
                        account, password = load_creds()
                        try:
                            ok, msg = auto_login(context, account, password, logger)
                        except Exception as e:
                            ok, msg = False, "exception: %s" % e
                        if ok:
                            state = context.storage_state()
                            save_auth_state(state)
                            logger.info("自动重登成功，已保存新登录态，继续本次签到")
                            try:
                                page.close()
                            except Exception:
                                pass
                            page = context.new_page()
                            auth_state = state
                            login_ok = True
                            continue
                        logger.error("自动重登未成功（%s）", msg)
                    logger.error("登录已过期，帖子已转入待验证；%s", _relogin_hint())
                    auth_expired = True
                    break
                elif result == "SUCCESS":
                    success_count += 1
                    stats["success"] += 1
                    src = meta.get("comment_source")
                    if src == "ai":
                        stats["ai_comments"] += 1
                    elif src == "ai_retry":
                        stats["ai_retry_comments"] += 1
                    elif src == "template_fallback":
                        stats["template_fallback_comments"] += 1
                        reason = meta.get("fallback_reason") or "unknown"
                        reasons = stats["fallback_reasons"]
                        reasons[reason] = reasons.get(reason, 0) + 1
                    else:
                        stats["template_comments"] += 1
                    if meta.get("quality_score"):
                        stats["quality_scores"].append(meta["quality_score"])
                    logger.info("回复成功 (%d/%d)", success_count, reply_count)
                    mark_today_progress(success_count, reply_count, post_id, result=True)
                    replied_ids.add(post_id)
                    replied_history.add(post_id)
                    unknown_posts.pop(post_id, None)
                    if success_count < reply_count:
                        # 正态分布延迟，比均匀随机更像真人行为
                        mean = (config["min_delay"] + config["max_delay"]) / 2
                        std = (config["max_delay"] - config["min_delay"]) / 4
                        delay = max(config["min_delay"], min(config["max_delay"], int(random.gauss(mean, std))))
                        logger.info("等待 %d 秒...", delay)
                        time.sleep(delay)
                elif result == "UNKNOWN":
                    # 状态未知：记录但不计入成功，不重复提交，下次运行优先验证
                    stats["unknown"] += 1
                    if meta.get("quality_score"):
                        stats["quality_scores"].append(meta["quality_score"])
                    logger.warning("回复状态未知，已转入待验证(pending_verify)")
                    mark_today_progress(success_count, reply_count)
                    pending_entry = mark_pending_verify(
                        post_id, post["url"], meta.get("title") or post["title"],
                        reply_comment, reason="timeout",
                        attempts=meta.get("attempts", 1), previous_status="UNKNOWN")
                    unknown_posts[post_id] = pending_entry
                    if success_count < reply_count:
                        mean = (config["min_delay"] + config["max_delay"]) / 2
                        std = (config["max_delay"] - config["min_delay"]) / 4
                        delay = max(config["min_delay"], min(config["max_delay"], int(random.gauss(mean, std))))
                        logger.info("等待 %d 秒...", delay)
                        time.sleep(delay)
                else:
                    stats["failed"] += 1
                    if meta.get("error") in ("editor_not_found", "judged_skip"):
                        stats["skipped"] += 1
                    logger.warning("回复失败，尝试下一个帖子")
                    # 检查页面是否崩溃，若崩溃则创建新页面
                    try:
                        page.evaluate("1")
                    except Exception:
                        logger.warning("页面已崩溃，创建新页面继续")
                        try:
                            page.close()
                        except Exception:
                            pass
                        page = context.new_page()
                    time.sleep(3)

            logger.info("=" * 50)
            logger.info("签到完成！今天累计成功回复 %d/%d 个帖子", success_count, reply_count)
            logger.info("=" * 50)

            # V3.2 生成每日报告
            stats["duration_s"] = time.time() - run_start_time
            stats["success"] = success_count
            generate_daily_report(logger, stats)

            if success_count >= reply_count:
                mark_done_today(success_count)
            else:
                # 签到未完成，弹窗提醒用户
                if auth_expired:
                    show_notification(
                        "采蘑菇签到失败 - 登录已过期",
                        "登录令牌已过期，签到中止。\n\n" + _relogin_hint()
                    )
                else:
                    show_notification(
                        "采蘑菇签到未完成",
                        f"今天仅成功回复 {success_count}/{reply_count} 个帖子。\n\n请查看签到日志了解详情：\n{PATHS['log']}"
                    )

        except Exception as e:
            logger.error("签到过程出错: %s", e)
            show_notification("采蘑菇签到出错", f"签到过程发生异常：{e}\n\n请查看签到日志了解详情：\n{PATHS['log']}")
        finally:
            # 保存浏览器状态（可能包含服务器刷新的 cookie，延长登录有效期）
            if login_ok:
                try:
                    state = context.storage_state()
                    save_auth_state(state)
                    logger.info("已更新加密登录状态文件")
                except Exception as e:
                    logger.warning("保存登录状态失败: %s", e)
            else:
                logger.info("本次未验证登录状态，未覆盖已有登录状态文件")
            context.close()
            browser.close()

    logger.info("脚本结束")

# ============================================================
#  11. 命令行入口
# ============================================================

def show_help():
    """显示帮助信息"""
    print("采蘑菇论坛自动签到脚本 V" + VERSION)
    print()
    print("用法:")
    print("  python caimogu_signin.py            执行自动签到（源码版默认）")
    print("  python caimogu_signin.py --gui      打开图形界面")
    print("  python caimogu_signin.py --auto     执行自动签到（开机自启后台模式）")
    print("  python caimogu_signin.py --login    配置登录（浏览器手动登录，兜底）")
    print("  python caimogu_signin.py --set-ai   设置 Key、接口地址与模型")
    print("  python caimogu_signin.py --set-creds 设置自动登录的账号密码")
    print("  python caimogu_signin.py --clear-creds 删除保存的登录凭证")
    print("  python caimogu_signin.py --test     测试评论生成效果")
    print("  python caimogu_signin.py --help     显示帮助")
    if getattr(sys, "frozen", False):
        print()
        print("提示：双击本程序可直接打开图形界面")


def set_ai_cli():
    """一次设置 AI Key、OpenAI 兼容接口地址和模型名"""
    config = load_config()
    current_url = config.get("ai_base_url", DEFAULT_CONFIG["ai_base_url"])
    current_model = config.get("ai_model", DEFAULT_CONFIG["ai_model"])

    print("=" * 50)
    print("  设置 AI 接口（OpenAI 兼容，不限于 DeepSeek）")
    print("=" * 50)
    print()
    print("当前接口地址: %s" % current_url)
    print("当前模型名:   %s" % current_model)
    print()
    print("请粘贴 API Key，留空则保持当前 Key。输入会显示在屏幕上。")
    key = input("API Key: ").strip()

    if key:
        try:
            save_api_key(key)
            print("[成功] API Key 已加密保存到: %s" % PATHS["api_key_enc"])
        except Exception as e:
            print("[错误] Key 保存失败: %s" % e)
    print()
    base_url = input("接口地址（OpenAI 兼容，留空保持当前）: ").strip() or current_url
    model = input("模型名（留空保持当前）: ").strip() or current_model

    try:
        config["ai_base_url"] = base_url
        config["ai_model"] = model
        save_json(PATHS["config"], config)
        print("[成功] 已更新接口地址和模型：")
        print("  ai_base_url = %s" % base_url)
        print("  ai_model    = %s" % model)
    except Exception as e:
        print("[错误] 保存失败: %s" % e)
    print()
    input("按回车键退出...")


def set_creds_cli():
    """设置/更新自动登录用的账号密码（DPAPI 加密存 creds.enc）"""
    cur_account, _ = load_creds()
    print("=" * 50)
    print("  设置自动登录凭证（账号密码）")
    print("=" * 50)
    print()
    print("用途：登录令牌到期时，程序自动用这对账号密码重新登录，")
    print("      不用你每次手动扫码。")
    print()
    if cur_account:
        print("当前已保存账号: %s" % cur_account)
    else:
        print("当前尚未保存凭证。")
    print()
    print("请使用采蘑菇的账号密码登录方式（手机号/账号 + 密码）。")
    print("密码输入时会显示在屏幕上（和设置 API Key 一致）。")
    account = input("账号: ").strip()
    if not account:
        print("账号为空，已取消。")
        input("按回车键退出...")
        return
    password = input("密码: ")
    if not password:
        print("密码为空，已取消。")
        input("按回车键退出...")
        return

    try:
        save_creds(account, password)
        print()
        print("[成功] 凭证已加密保存到: %s" % PATHS["creds_enc"])
        print("       仅当前 Windows 用户可以解密，换用户/换机器均无效。")
        print()
        print("提示：站点登录令牌固定 7 天且不会因使用而续期。")
        print("      保存凭证后，令牌过期或剩余 %d 天内时会自动重登。"
              % AUTO_LOGIN_THRESHOLD_DAYS)
    except Exception as e:
        print("[错误] 保存失败: %s" % e)
    print()
    input("按回车键退出...")


def clear_creds_cli():
    """删除保存的登录凭证"""
    if not has_creds():
        print("当前没有保存登录凭证。")
        input("按回车键退出...")
        return
    confirm = input("确定删除已保存的账号密码？(y/N): ").strip().lower()
    if confirm == "y":
        clear_creds()
        print("[成功] 已删除保存的登录凭证")
    else:
        print("已取消")
    input("按回车键退出...")


def show_test_comments():
    """测试模式：预览评论生成效果"""
    config = load_config()
    logger = setup_logging()
    logger.info("=" * 50)
    logger.info("评论生成测试（不会实际回复帖子）")
    logger.info("=" * 50)

    test_posts = [
        ("历经七年制作波折 《刀锋战士》真人电影正式宣告取消", "项目经历多次换导演和剧本调整，最后还是被取消了。"),
        ("大家来展示一下目前刷图的效果吧", "我这边刷图速度还行，就是特效一多会有点看不清怪。"),
        ("求推荐几款好玩的单机游戏", "想找节奏慢一点的，不太想玩特别肝的开放世界。"),
        ("《原神》3.0版本更新内容汇总分享", "这次主要加了新地图和草元素相关机制，任务线也比较长。"),
        ("这个游戏画面真的绝了分享给大家看看", "雨天场景的反光做得很明显，截图看着比白天舒服。"),
        ("有没有人遇到登录闪退的问题求助", "点登录后窗口直接消失，没有弹错误提示。"),
        ("今天抽卡出货了分享一下好运", "十连最后一发才出的，前面全是蓝光。"),
        ("爆料：《GTA6》可能延期至2026年发售", "据业内人士透露，Rockstar内部开发进度不及预期。"),
        ("《黑神话悟空》海外销量突破千万套", "发售首月海外销量已突破1000万套，成绩远超预期。"),
        ("每日签到", "如题"),
    ]

    for i, (title, content) in enumerate(test_posts):
        decision = judge_replyability(title, content)
        logger.info("-" * 40)
        logger.info("标题: %s", title)
        logger.info("正文: %s", content)
        gen = generate_comment(title, content, config)
        comment = gen["comment"]
        char_count = _comment_len(comment)
        logger.info("判断: %s", decision)
        if comment == "SKIP":
            logger.info("结果: SKIP")
        else:
            source = {"ai": "AI", "ai_retry": "AI重试", "template": "模板",
                      "template_fallback": "模板fallback"}.get(gen["source"], gen["source"])
            if gen.get("fallback"):
                source += f"({gen.get('fallback_reason', '')})"
            score, detail = score_comment_quality(comment, title, content)
            logger.info("评论: %s (%d字) [%s]", comment, char_count, source)
            logger.info("质量评分: %d/100 (%s)", score, detail)
        if get_api_key(config) and i < len(test_posts) - 1:
            time.sleep(2)
    logger.info("-" * 40)
    logger.info("测试完成")


# ============================================================
#  12. V3.5.0 GUI（CustomTkinter）
# ============================================================

AUTOSTART_VBS_NAME = "caimogu_signin.vbs"


def autostart_vbs_path():
    base = os.environ.get("APPDATA", "")
    return (Path(base) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "Startup" / AUTOSTART_VBS_NAME)


def _vbs_run_line(cmd):
    """命令行 -> WshShell.Run 语句；字符串字面量内的引号按 VBScript 规则双写

    历史 bug：两个带引号路径之间第二段开头多写了一个引号，VBScript 会
    在此提前闭合字符串（编译错误 800A0401 语句未结束），开机弹错且签到
    不运行。必须先拼好整条命令再做统一转义。
    """
    return 'WshShell.Run "%s", 0, False' % cmd.replace('"', '""')


def set_autostart(enable):
    """设置/取消开机自启（写 VBS 到 Startup 目录，后台 --auto 模式）"""
    vbs = autostart_vbs_path()
    if not enable:
        try:
            vbs.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    if getattr(sys, "frozen", False):
        cmd = '"%s" --auto' % sys.executable
    else:
        cmd = '"%s" "%s" --auto' % (sys.executable, Path(__file__))
    try:
        vbs.parent.mkdir(parents=True, exist_ok=True)
        with open(vbs, "w", encoding="gb18030") as f:
            f.write('Set WshShell = CreateObject("WScript.Shell")\n')
            f.write('WshShell.CurrentDirectory = "%s"\n' % SCRIPT_DIR)
            f.write(_vbs_run_line(cmd) + "\n")
        return vbs.exists()
    except OSError:
        return False


def autostart_enabled():
    return autostart_vbs_path().exists()


def token_expiry_text():
    """从加密登录状态里取最远的 Cookie 过期时间，无则返回 None"""
    state = load_auth_state()
    if not state:
        return None
    exps = [c.get("expires", 0) for c in state.get("cookies", [])
            if isinstance(c, dict) and c.get("expires")]
    if not exps:
        return None
    return datetime.fromtimestamp(max(exps)).strftime("%Y-%m-%d %H:%M")


def launch_gui():
    """启动图形界面；未安装 customtkinter 时用系统弹窗提示"""
    try:
        import customtkinter as ctk
    except ImportError:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "缺少依赖",
            "未安装 customtkinter，请先运行：\n\npip install customtkinter")
        root.destroy()
        return
    CaimoguGUI(ctk).run()


class CaimoguGUI:
    WINDOW_SIZE = (980, 620)
    QR_SIZE = 125
    QR_FILES = ("打赏二维码.png", "打赏二维码.jpg", "打赏二维码.jpeg")

    def __init__(self, ctk):
        self.ctk = ctk
        self.root = ctk.CTk()
        self.worker = None
        self.worker_name = ""
        self.login_event = threading.Event()
        self.log_queue = queue.Queue()
        self.log_handler = None
        self.buttons = {}
        self._closing = False
        self._build_window()
        self._build_header()
        self._build_buttons()
        self._build_log()
        self._attach_log_handler()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(200, self._poll_log)

    # ---------- 界面搭建 ----------

    def _build_window(self):
        ctk = self.ctk
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.root.title("采蘑菇自动签到机 V" + VERSION)
        self.root.geometry("%dx%d" % self.WINDOW_SIZE)
        self.root.minsize(880, 560)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

    def _build_header(self):
        ctk = self.ctk
        header = ctk.CTkFrame(self.root, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 2))
        header.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(header, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(left, text="采蘑菇自动签到机",
                     font=ctk.CTkFont(size=26, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(left, text="V" + VERSION + " ｜ 每天自动回帖完成签到",
                     font=ctk.CTkFont(size=13),
                     text_color="gray60").pack(anchor="w")
        self.status_label = ctk.CTkLabel(
            left, text=self._status_text(), font=ctk.CTkFont(size=13),
            justify="left", anchor="w")
        self.status_label.pack(anchor="w", pady=(10, 0))

        qr = ctk.CTkFrame(header, fg_color="transparent")
        qr.grid(row=0, column=1, sticky="ne")
        img = self._load_qr_image()
        if img is not None:
            ctk.CTkLabel(qr, image=img, text="").pack()
        else:
            ph = ctk.CTkFrame(qr, width=self.QR_SIZE, height=self.QR_SIZE,
                              corner_radius=8, border_width=2,
                              border_color="gray40")
            ph.pack()
            ph.pack_propagate(False)
            ctk.CTkLabel(ph, text="打赏二维码\n\n放置图片文件：\n打赏二维码.png",
                         font=ctk.CTkFont(size=9), text_color="gray60",
                         justify="center").place(relx=0.5, rely=0.5,
                                                  anchor="center")
        ctk.CTkLabel(qr, text="请作者喝一杯奶茶",
                     font=ctk.CTkFont(size=12, weight="bold")
                     ).pack(pady=(5, 0))

    def _build_buttons(self):
        ctk = self.ctk
        bar = ctk.CTkFrame(self.root, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", padx=18, pady=12)
        for i in range(5):
            bar.grid_columnconfigure(i, weight=1, uniform="btn")
        items = [
            ("signin", "立即签到", self._start_signin),
            ("login", "登录设置", self._open_login_dialog),
            ("ai", "设置 AI", self._open_ai_dialog),
            ("test", "测试评论", self._start_test),
            ("auto", "开机自启", self._toggle_autostart),
        ]
        for i, (key, text, cmd) in enumerate(items):
            b = ctk.CTkButton(bar, text=text, height=44,
                              font=ctk.CTkFont(size=15), command=cmd)
            b.grid(row=0, column=i, sticky="ew", padx=4)
            self.buttons[key] = b
        self._refresh_autostart_btn()

    def _build_log(self):
        ctk = self.ctk
        frame = ctk.CTkFrame(self.root)
        frame.grid(row=2, column=0, sticky="nsew", padx=18, pady=(2, 14))
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)
        bar = ctk.CTkFrame(frame, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 0))
        ctk.CTkLabel(bar, text="运行日志",
                     font=ctk.CTkFont(size=13, weight="bold")).pack(side="left")
        ctk.CTkButton(bar, text="打开完整日志", width=100, height=26,
                      font=ctk.CTkFont(size=12),
                      command=self._open_log_file).pack(side="right")
        self.log_box = ctk.CTkTextbox(frame, font=ctk.CTkFont(size=13),
                                      wrap="word")
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=10, pady=(6, 10))
        self.log_box.configure(state="disabled")

    # ---------- 工具 ----------

    def _after(self, ms, fn):
        """线程安全版的 after：窗口销毁后静默失败"""
        try:
            self.root.after(ms, fn)
        except Exception:
            pass

    def _gui_log(self, msg):
        self.log_queue.put("%s  %s" % (time.strftime("%H:%M:%S"), msg))

    def _poll_log(self):
        while True:
            try:
                item = self.log_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, str):
                line = item
            else:  # logging.LogRecord（来自 QueueHandler）
                line = "%s  %s" % (
                    time.strftime("%H:%M:%S", time.localtime(item.created)),
                    item.getMessage())
            self._append_log(line)
        self.root.after(200, self._poll_log)

    def _append_log(self, line):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", line + "\n")
        if int(self.log_box.index("end-1c").split(".")[0]) > 2000:
            self.log_box.delete("1.0", "200.0")
        self.log_box.configure(state="disabled")
        self.log_box.see("end")

    def _attach_log_handler(self):
        import logging.handlers
        setup_logging()  # 先确保文件/控制台 handler 就位，避免重复添加
        h = logging.handlers.QueueHandler(self.log_queue)
        h.setLevel(logging.INFO)
        logging.getLogger("caimogu").addHandler(h)
        self.log_handler = h

    def _load_qr_image(self):
        try:
            from PIL import Image
        except ImportError:
            return None
        for name in self.QR_FILES:
            p = SCRIPT_DIR / name
            if p.exists():
                try:
                    img = Image.open(p)
                    img.load()
                    return self.ctk.CTkImage(
                        light_image=img, dark_image=img,
                        size=(self.QR_SIZE, self.QR_SIZE))
                except Exception:
                    return None
        return None

    def _open_log_file(self):
        log_path = PATHS["log"]
        if log_path.exists():
            os.startfile(str(log_path))

    def _status_text(self):
        try:
            cfg = load_config()
        except Exception:
            cfg = {}
        parts = []
        if has_auth_state():
            exp = token_expiry_text()
            parts.append("登录：已配置" + (("（令牌至 %s）" % exp) if exp else ""))
        else:
            parts.append("登录：未配置，请先点【登录设置】")
        try:
            if has_creds():
                acc, _ = load_creds()
                parts.append("自动重登：已配置账号密码（%s）" % acc)
            else:
                parts.append("自动重登：未配置（令牌到期需手动登录）")
        except Exception:
            pass
        parts.append("每日回复：%s 条" % cfg.get("reply_count", 3))
        try:
            ai = "已启用" if get_api_key(cfg) else "未启用（模板模式）"
        except Exception:
            ai = "未启用（模板模式）"
        parts.append("AI：" + ai)
        return "\n".join(parts)

    def _refresh_status(self):
        self.status_label.configure(text=self._status_text())

    def _refresh_autostart_btn(self):
        text = "开机自启：已开启" if autostart_enabled() else "开机自启：未设置"
        self.buttons["auto"].configure(text=text)

    def _button_default_color(self):
        try:
            return self.ctk.ThemeManager.theme["CTkButton"]["fg_color"]
        except Exception:
            return "#1f6aa5"

    # ---------- 任务调度 ----------

    def _set_busy(self, busy, name=""):
        self.worker_name = name if busy else ""
        for b in self.buttons.values():
            b.configure(state="disabled" if busy else "normal")
        if not busy:
            self._refresh_autostart_btn()
            self._refresh_status()

    def _run_worker(self, name, target):
        if self.worker and self.worker.is_alive():
            self._gui_log("[提示] 已有任务在运行：%s，请稍候" % self.worker_name)
            return
        self._set_busy(True, name)
        self._gui_log("—— 开始：%s ——" % name)

        def wrap():
            try:
                target()
                self._gui_log("—— 完成：%s ——" % name)
            except Exception as e:
                self._gui_log("[错误] %s 失败：%s" % (name, e))
            finally:
                self._after(0, lambda: self._set_busy(False, name))

        self.worker = threading.Thread(target=wrap, daemon=True)
        self.worker.start()

    # ---------- 五个按钮的动作 ----------

    def _start_signin(self):
        self._run_worker("自动签到", run_signin)

    def _start_test(self):
        self._run_worker("评论测试", show_test_comments)

    def _open_login_dialog(self):
        """登录设置：主路径是账号密码自动登录，浏览器手动登录降级为兜底入口"""
        ctk = self.ctk
        win = ctk.CTkToplevel(self.root)
        win.title("登录设置")
        win.geometry("500x430")
        win.transient(self.root)
        win.grab_set()

        ctk.CTkLabel(win, text="登录设置",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(pady=(18, 6))
        cur_account, _ = load_creds()
        state = "已保存账号：%s" % cur_account if cur_account else "尚未保存账号密码"
        ctk.CTkLabel(win, text=state,
                     font=ctk.CTkFont(size=12),
                     text_color="gray60").pack()

        form = ctk.CTkFrame(win, fg_color="transparent")
        form.pack(fill="both", expand=True, padx=28, pady=10)
        ctk.CTkLabel(form, text="账号（采蘑菇账号/手机号）",
                     font=ctk.CTkFont(size=13),
                     anchor="w").pack(fill="x", pady=(10, 2))
        e_acc = ctk.CTkEntry(form, font=ctk.CTkFont(size=13))
        e_acc.insert(0, cur_account)
        e_acc.pack(fill="x")
        ctk.CTkLabel(form, text="密码（留空表示保持不变）",
                     font=ctk.CTkFont(size=13),
                     anchor="w").pack(fill="x", pady=(10, 2))
        e_pwd = ctk.CTkEntry(form, show="*", font=ctk.CTkFont(size=13))
        e_pwd.pack(fill="x")

        ctk.CTkLabel(
            form,
            text="保存后令牌到期（或剩余 %d 天内）会自动重新登录。"
                 "账号密码用 Windows DPAPI 加密存 creds.enc。"
                 % AUTO_LOGIN_THRESHOLD_DAYS,
            font=ctk.CTkFont(size=11), text_color="gray60",
            justify="left", anchor="w", wraplength=440).pack(fill="x", pady=(12, 0))

        def save():
            account = e_acc.get().strip()
            password = e_pwd.get()
            if not account:
                self._gui_log("[错误] 账号为空，未保存")
                return
            try:
                if password:
                    save_creds(account, password)
                elif not has_creds():
                    self._gui_log("[错误] 尚未保存过密码，请填写密码")
                    return
                elif load_creds()[0] != account:
                    self._gui_log("[错误] 修改账号必须同时填密码")
                    return
                else:
                    save_creds(account, load_creds()[1])
                self._gui_log("[成功] 自动登录凭证已加密保存")
                self._refresh_status()
                win.destroy()
            except Exception as ex:
                self._gui_log("[错误] 凭证保存失败：%s" % ex)

        def clear():
            if not has_creds():
                self._gui_log("当前没有保存登录凭证")
                return
            clear_creds()
            self._gui_log("[成功] 已删除保存的登录凭证")
            self._refresh_status()
            win.destroy()

        btns = ctk.CTkFrame(win, fg_color="transparent")
        btns.pack(fill="x", padx=28, pady=(4, 16))
        ctk.CTkButton(btns, text="保存", width=110, height=34,
                      command=save).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="删除凭证", width=110, height=34,
                      fg_color="#8b3a3a", hover_color="#a34545",
                      command=clear).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="取消", width=90, height=34,
                      fg_color="transparent", border_width=1,
                      command=win.destroy).pack(side="left")

        ctk.CTkLabel(
            win,
            text="账号还没设过密码？只能用微信/扫码登录？"
                 "先用下面的浏览器手动登录兜底，再尽快去网站补个密码。",
            font=ctk.CTkFont(size=11), text_color="gray60",
            justify="left", anchor="w", wraplength=440).pack(
                fill="x", padx=28, pady=(0, 6))
        ctk.CTkButton(win, text="改用浏览器手动登录（兜底）", width=220, height=32,
                      fg_color="transparent", border_width=1,
                      text_color="gray70",
                      command=lambda: (win.destroy(),
                                       self._open_browser_login())).pack(pady=(0, 16))

    def _open_browser_login(self):
        """兜底路径：打开浏览器让用户手动登录（账号没设密码时用）"""
        self._run_worker("浏览器手动登录", self._login_worker)

    def _login_worker(self):
        from playwright.sync_api import sync_playwright
        self._gui_log("正在打开浏览器，请稍候...")
        with sync_playwright() as p:
            browser, context = create_context(p, headless=False)
            try:
                page = context.new_page()
                page.goto("https://www.caimogu.cc/login.html")
                self.login_event.clear()
                self._after(0, self._show_login_save_mode)
                self._gui_log("浏览器已打开登录页，请手动登录（手机号/微信/Apple 均可）")
                self._gui_log("登录成功后，点击本窗口中的【已登录，保存状态】按钮")
                self._gui_log("提示：这是兜底路径，之后建议在【登录设置】里补上账号密码，"
                              "令牌到期就能自动重登")
                self.login_event.wait()
                if self._closing:
                    return
                state = context.storage_state()
                save_auth_state(state)
                self._gui_log("[成功] 登录状态已加密保存到 auth_state.enc")
                self._after(0, self._refresh_status)
            finally:
                context.close()
                browser.close()
                self._after(0, self._show_login_normal_mode)

    def _show_login_save_mode(self):
        b = self.buttons["login"]
        b.configure(text="已登录，保存状态", state="normal",
                    fg_color="#2ea043", command=self._save_login)

    def _save_login(self):
        self.login_event.set()

    def _show_login_normal_mode(self):
        b = self.buttons["login"]
        b.configure(text="登录设置", fg_color=self._button_default_color(),
                    command=self._open_login_dialog)

    def _open_ai_dialog(self):
        ctk = self.ctk
        cfg = load_config()
        win = ctk.CTkToplevel(self.root)
        win.title("设置 AI 接口")
        win.geometry("480x400")
        win.transient(self.root)
        win.grab_set()
        ctk.CTkLabel(win, text="AI 评论设置",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(pady=(18, 6))
        ctk.CTkLabel(win, text="留空表示保持不变；不想用 AI 可全部留空",
                     font=ctk.CTkFont(size=12),
                     text_color="gray60").pack()
        form = ctk.CTkFrame(win, fg_color="transparent")
        form.pack(fill="both", expand=True, padx=28, pady=8)
        entries = {}
        fields = (
            ("key", "API Key（粘贴后自动加密保存）", "*", ""),
            ("url", "接口地址（OpenAI 兼容，不限于 DeepSeek）", None,
             cfg.get("ai_base_url", DEFAULT_CONFIG["ai_base_url"])),
            ("model", "模型名", None,
             cfg.get("ai_model", DEFAULT_CONFIG["ai_model"])),
        )
        for key, label, show, prefill in fields:
            ctk.CTkLabel(form, text=label, font=ctk.CTkFont(size=13),
                         anchor="w").pack(fill="x", pady=(10, 2))
            e = ctk.CTkEntry(form, show=show, font=ctk.CTkFont(size=13))
            e.insert(0, prefill)
            e.pack(fill="x")
            entries[key] = e

        def save():
            try:
                key = entries["key"].get().strip()
                if key:
                    save_api_key(key)
                cfg["ai_base_url"] = (
                    entries["url"].get().strip()
                    or cfg.get("ai_base_url",
                               DEFAULT_CONFIG["ai_base_url"]))
                cfg["ai_model"] = (
                    entries["model"].get().strip()
                    or cfg.get("ai_model",
                               DEFAULT_CONFIG["ai_model"]))
                save_json(PATHS["config"], cfg)
                self._gui_log("[成功] AI 设置已保存")
                self._refresh_status()
                win.destroy()
            except Exception as ex:
                self._gui_log("[错误] AI 设置保存失败：%s" % ex)

        ctk.CTkButton(win, text="保存", width=120, height=34,
                      command=save).pack(pady=(6, 16))

    def _toggle_autostart(self):
        enable = not autostart_enabled()
        ok = set_autostart(enable)
        if ok:
            self._gui_log("[成功] 已%s开机自启" % ("设置" if enable else "取消"))
        else:
            self._gui_log("[失败] 开机自启设置失败，请检查权限")
        self._refresh_autostart_btn()

    # ---------- 生命周期 ----------

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            from tkinter import messagebox
            if not messagebox.askyesno("退出确认",
                                       "有任务正在运行，确定要退出吗？"):
                return
        self._closing = True
        self.login_event.set()
        if self.log_handler is not None:
            try:
                logging.getLogger("caimogu").removeHandler(self.log_handler)
            except Exception:
                pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    actions = {
        "--login": setup_login,
        "--setup": setup_login,
        "--set-ai": set_ai_cli,
        "--set-creds": set_creds_cli,
        "--clear-creds": clear_creds_cli,
        "--test":  show_test_comments,
        "--help":  show_help,
        "-h":      show_help,
        "--auto":  run_signin,
        "--gui":   launch_gui,
    }
    argv = sys.argv[1:]
    # 打包版双击直接进 GUI；源码版默认行为保持控制台签到
    if not argv and getattr(sys, "frozen", False):
        launch_gui()
        return
    action = next(
        (actions[arg] for arg in argv if arg in actions),
        run_signin,
    )
    action()


if __name__ == "__main__":
    main()
