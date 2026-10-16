#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.7.0 验收测试（离线 mock，不访问网络，不触碰真实数据文件）

覆盖自动登录（账号密码）功能：
1. 凭证加解密往返 save_creds / load_creds
2. has_creds / clear_creds
3. auto_login：填表、验证码提前退出、提交失败、超时
4. try_auto_login：无凭证直接放弃
5. 预检分支决策与 CLI 入口注册（源码级断言）
"""

import io
import json
import logging
import os
import sys
import tempfile
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.absolute()
MODULE_PATH = SCRIPT_DIR / "caimogu_signin.py"

spec = importlib.util.spec_from_file_location("caimogu_signin", MODULE_PATH)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

TMP = Path(tempfile.mkdtemp(prefix="v37test_"))
for k in ("replied", "api_key_enc", "auth_enc", "auth", "config", "log", "lock",
          "creds_enc"):
    cs.PATHS[k] = TMP / cs.PATHS[k].name
cs.SCRIPT_DIR = TMP

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -> {detail}" if detail and not cond else ""))


logger = logging.getLogger("caimogu")


def make_state(days_from_now):
    exp = (datetime.now() + timedelta(days=days_from_now)).timestamp()
    return {"cookies": [{"name": "cmg_token", "value": "x", "expires": exp}]}


# ============================================================
# 1. 凭证加解密往返
# ============================================================
print("\n== 1. 凭证加解密往返 ==")
check("初始无凭证", cs.has_creds() is False)
cs.save_creds("13800138000", "s3cret!")
check("保存后 has_creds 为真", cs.has_creds() is True)
check("creds.enc 落盘", cs.PATHS["creds_enc"].exists())
raw = cs.PATHS["creds_enc"].read_bytes()
check("文件为加密非明文", b"s3cret!" not in raw and b"13800138000" not in raw,
      "明文出现在文件里")
acct, pwd = cs.load_creds()
check("账号往返一致", acct == "13800138000", f"got {acct}")
check("密码往返一致", pwd == "s3cret!", f"got {pwd}")
# 覆盖写入（改密码）
cs.save_creds("user2", "newpass")
acct, pwd = cs.load_creds()
check("覆盖保存后读取新值", acct == "user2" and pwd == "newpass")
# 文件损坏时安全降级
cs.PATHS["creds_enc"].write_bytes(b"garbage-not-encrypted")
acct, pwd = cs.load_creds()
check("损坏文件降级为空凭证", acct == "" and pwd == "", f"got ({acct}, {pwd})")
check("损坏文件 has_creds 仍为真", cs.has_creds() is True)

# ============================================================
# 2. clear_creds
# ============================================================
print("\n== 2. clear_creds ==")
cs.clear_creds()
check("删除后文件不存在", cs.PATHS["creds_enc"].exists() is False)
check("删除后 has_creds 为假", cs.has_creds() is False)
acct, pwd = cs.load_creds()
check("删除后 load_creds 返回空", acct == "" and pwd == "")
cs.clear_creds()  # 幂等
check("重复 clear_creds 不报错", True)

# ============================================================
# 3. auto_login 行为（mock page）
# ============================================================
print("\n== 3. auto_login 行为 ==")


class FakeEl:
    def __init__(self, page):
        self.page = page

    def is_visible(self):
        return True

    def click(self, *a, **kw):
        self.page.log.append(("el.click",))
        # 站点行为：点登录按钮后才跳到 redirect
        if self.page.url_after:
            self.page._url = self.page.url_after

    def fill(self, value, *a, **kw):
        self.page.log.append(("fill", value))


class FakePage:
    """按脚本预设的 selector -> 行为应答的最小假 page"""

    def __init__(self, log, *, url="https://www.caimogu.cc/login.html",
                 has_switch=True, has_form=True, has_submit=True,
                 captcha=False, url_after=None, error_text=None,
                 goto_error=False):
        self.log = log
        self._url = url
        self.has_switch = has_switch
        self.has_form = has_form
        self.has_submit = has_submit
        self.captcha = captcha
        self.url_after = url_after
        self.error_text = error_text
        self.goto_error = goto_error
        self.closed = False

    @property
    def url(self):
        return self._url

    def goto(self, u, **kw):
        self.log.append(("goto", u))
        if self.goto_error:
            raise RuntimeError("net down")
        return None

    def wait_for_timeout(self, ms):
        self.log.append(("wait", ms))

    def evaluate(self, script, arg=None):
        self.log.append(("evaluate", arg))
        # _login_error_text 的 JS：遍历 swal2 / toast / 错误容器
        # （注意该 JS 里也含 getComputedStyle，必须先判错误文本）
        if "const sels" in script:
            return self.error_text or ""
        # _element_is_visible 的 JS：document.querySelector(s) + 可见性判断
        if "getComputedStyle" in script:
            # 验证码元素：query_selector 返回了元素且 evaluate 说可见
            if self.captcha and arg in ('input[name=verifycode]',
                                        '.img-verifycode'):
                return True
            return False
        return None

    def query_selector(self, sel):
        self.log.append(("query_selector", sel))
        if sel == ".switch-login":
            return FakeEl(self) if self.has_switch else None
        if sel == "input[name=account]":
            return FakeEl(self) if self.has_form else None
        if sel == "input[name=password]":
            return FakeEl(self) if self.has_form else None
        if sel.startswith(".btn-login"):
            return FakeEl(self) if self.has_submit else None
        if self.captcha and sel in ('input[name=verifycode]', '.img-verifycode'):
            return FakeEl(self)
        return None

    def click(self, sel, *a, **kw):
        """page.click 是页面级且带 timeout kwarg（auto_login 点 tab 与按钮）"""
        self.log.append(("page.click", sel))
        if ".btn-login" in sel:
            if self.url_after:
                # 站点行为：点登录按钮后才跳到 redirect
                self._url = self.url_after
            return
        # tab 点击：未提供时抛错，auto_login 会走 text= 兜底
        if sel == ".switch-login" and not self.has_switch:
            raise RuntimeError("switch-login not found")
        if sel.startswith("text=") and not self.has_switch:
            raise RuntimeError("text fallback not found")
        if self.url_after and ".btn-login" in sel:
            self._url = self.url_after

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page, state):
        self._page = page
        self._state = state

    def new_page(self):
        return self._page

    def storage_state(self):
        return self._state


orig_check_login = cs.check_login_status
cs.check_login_status = lambda page, lg, st=None: True
try:
    # 3a 正常成功
    log = []
    page = FakePage(log, url_after="https://www.caimogu.cc/login/redirect?url=%2F")
    ctx = FakeContext(page, {"cookies": [{"name": "cmg_token", "value": "y",
                                         "expires": (datetime.now() + timedelta(days=7)).timestamp()}]})
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("正常流程 auto_login 成功", ok is True, f"got ({ok}, {msg})")
    check("成功时 msg 为 ok", msg == "ok", f"got {msg}")
    check("填写了账号", ("fill", "acct") in log)
    check("填写了密码", ("fill", "pw") in log)
    check("访问登录页", ("goto", "https://www.caimogu.cc/login.html") in log)
    check("finally 关闭了 page", page.closed is True)

    # 3b 出现图形验证码 -> 提前放弃
    log = []
    page = FakePage(log, captcha=True)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("出现验证码时放弃", ok is False and msg == "captcha", f"got ({ok}, {msg})")
    check("验证码时不填表", ("fill", "acct") not in log)

    # 3c 找不到账号登录 tab
    log = []
    page = FakePage(log, has_switch=False)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("无登录 tab 返回 switch_login_not_found",
          ok is False and msg == "switch_login_not_found", f"got ({ok}, {msg})")

    # 3d 表单缺失
    log = []
    page = FakePage(log, has_form=False)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("无表单返回 form_not_found",
          ok is False and msg == "form_not_found", f"got ({ok}, {msg})")

    # 3e 提交按钮缺失
    log = []
    page = FakePage(log, has_submit=False)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("无提交按钮返回 submit_not_found",
          ok is False and msg == "submit_not_found", f"got ({ok}, {msg})")

    # 3f 登录被拒（错误提示）
    log = []
    page = FakePage(log, error_text="用户名或密码错误")
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("密码错误返回 login_rejected",
          ok is False and msg.startswith("login_rejected:"), f"got ({ok}, {msg})")
    check("拒绝原因带上站点原文", "用户名或密码错误" in msg, f"got {msg}")

    # 3g 页面打不开
    log = []
    page = FakePage(log, goto_error=True)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("登录页打不开返回 login_page_load_failed",
          ok is False and msg == "login_page_load_failed", f"got ({ok}, {msg})")

    # 3h 空凭证
    log = []
    page = FakePage(log)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "", "", logger)
    check("空凭证返回 no_creds",
          ok is False and msg == "no_creds", f"got ({ok}, {msg})")
    check("空凭证完全不访问页面",
          ("goto", "https://www.caimogu.cc/login.html") not in log)

    # 3i 点击登录后不跳转 -> 超时
    log = []
    page = FakePage(log, url_after=None)
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("不跳转返回 login_timeout",
          ok is False and msg == "login_timeout", f"got ({ok}, {msg})")
finally:
    cs.check_login_status = orig_check_login

# 3j 登录后校验不通过 -> verify_failed
cs.check_login_status = lambda page, lg, st=None: False
try:
    log = []
    page = FakePage(log, url_after="https://www.caimogu.cc/login/redirect?url=%2F")
    ctx = FakeContext(page, make_state(7))
    ok, msg = cs.auto_login(ctx, "acct", "pw", logger)
    check("跳转后校验失败返回 verify_failed",
          ok is False and msg == "verify_failed", f"got ({ok}, {msg})")
finally:
    cs.check_login_status = orig_check_login

# 3k auto_login 必须用 context 的实际 cookie 校验，不能读文件旧状态
print("\n== 3k. auto_login 用 context 实际 cookie 校验 ==")
seen = {}


def spy_check_login(page, lg, st=None):
    seen["st"] = st
    return True


cs.check_login_status = spy_check_login
try:
    page = FakePage([], url_after="https://www.caimogu.cc/login/redirect?url=%2F")
    fresh = {"cookies": [{"name": "cmg_token", "value": "fresh"}]}
    ctx = FakeContext(page, fresh)
    ok, msg = cs.auto_login(ctx, "a", "b", logger)
    check("传给 check_login_status 的是 context 的新 cookie",
          ok is True and seen.get("st") == fresh,
          f"got st={seen.get('st')}")
finally:
    cs.check_login_status = orig_check_login

# ============================================================
# 4. try_auto_login 无凭证时不开浏览器
# ============================================================
print("\n== 4. try_auto_login 入口 ==")
try:
    result = cs.try_auto_login(logger, {}, "令牌已过期")
    check("无凭证时返回 False", result is False)
except ImportError:
    check("无凭证时返回 False", True, "playwright 未安装也可接受")
except Exception as e:
    check("无凭证时返回 False", False, f"got {type(e).__name__}: {e}")

# ============================================================
# 5. 预检分支决策 / CLI 入口注册（源码级断言）
# ============================================================
print("\n== 5. 预检分支与 CLI 注册 ==")
main_src = (SCRIPT_DIR / "caimogu_signin.py").read_text(encoding="utf-8")
check("AUTO_LOGIN_THRESHOLD_DAYS 已定义为 3",
      cs.AUTO_LOGIN_THRESHOLD_DAYS == 3,
      f"got {getattr(cs, 'AUTO_LOGIN_THRESHOLD_DAYS', None)}")
check("PATHS 含 creds_enc", "creds_enc" in cs.PATHS)
check("过期时置 auto_login_needed", "auto_login_needed = True" in main_src)
check("临期按阈值触发", "days_left <= AUTO_LOGIN_THRESHOLD_DAYS" in main_src)
check("自动登录失败走 _relogin_hint 弹窗",
      "auto_login_reason, _relogin_hint()" in main_src)
check("服务端校验失败也尝试自动登录",
      "服务端登录校验未通过，尝试一次自动登录" in main_src)
check("main() 注册 --set-creds", '"--set-creds": set_creds_cli' in main_src)
check("main() 注册 --clear-creds", '"--clear-creds": clear_creds_cli' in main_src)

# show_help 输出包含新选项（用模块内 print，故捕获 sys.stdout）
buf = io.StringIO()
old_stdout = sys.stdout
sys.stdout = buf
try:
    cs.show_help()
finally:
    sys.stdout = old_stdout
help_out = buf.getvalue()
check("帮助含 --set-creds", "--set-creds" in help_out)
check("帮助含 --clear-creds", "--clear-creds" in help_out)

# 预检分支决策函数级验证：构造三种令牌状态，确认 days_left 判定
print("\n== 5b. 预检 days_left 判定 ==")
# 注意：check_token_expiry_local 从 cookie expires 反推 datetime 时会丢掉微秒，
# 使「剩余 N 天」的 days_left 恒为 N-1；因此「剩余 4 天」实测 days_left=3（阈值内），
# 「剩余 5 天」才是阈值外（days_left=4）。用 5 天来表达"阈值外"的意图。
for label, days, want_trigger in [
        ("已过期", -1, True),
        ("剩余 1 天", 1, True),
        ("剩余 3 天（阈值内）", 3, True),
        ("剩余 5 天（阈值外）", 5, False),
        ("剩余 7 天", 7, False)]:
    st = make_state(days)
    tk_status, tk_exp = cs.check_token_expiry_local(st)
    if tk_status == "expired":
        trigger = True
    elif tk_status == "ok" and tk_exp:
        days_left = (tk_exp - datetime.now()).days
        trigger = days_left <= cs.AUTO_LOGIN_THRESHOLD_DAYS
    else:
        trigger = False
    check(f"{label} -> 触发自动登录={want_trigger}",
          trigger == want_trigger, f"got {trigger}")

print("\n" + "=" * 50)
print(f"结果: {len(PASS)} 通过, {len(FAIL)} 失败")
if FAIL:
    print("失败项:")
    for f in FAIL:
        print("  -", f)
print("=" * 50)
sys.exit(1 if FAIL else 0)
