"""
本地仿真注册服务
================

用途：在不消耗真实号码、不碰真实 Google 的前提下，**端到端验证整条流程**——
真实浏览器、真实指纹、真实鼠标键盘、真实状态机、真实数据库。

它复刻的是注册页的 **DOM 契约**，不是视觉：
  每一步的 input `name` / `id` 与 Google 一致，按钮文案是 "Next"，
  /welcome 页含 "Welcome" + "manage your Google Account" + `<user>@gmail.com`。

所以 `Registrar._signature()` 不需要任何 mock 特判，它认不出来这是假的。

刻意保留的三个坑（用来验证失败分支）：
  * 号码以 999 开头 → 返回 "used too many times" → 验证 PHONE_REJECTED 换号
  * 用户名 `taken` → 返回 "already taken" → 验证用户名冲突重试
  * 验证码只认 123456 → 验证 CODE_WRONG 判定

    python tools/mock_signup.py            # 单跑服务，浏览器手动打开
    python tools/e2e_mock.py               # 全自动端到端
"""

from __future__ import annotations

import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

STEPS = ["name", "birthday", "username", "password", "phone", "code"]
VALID_CODE = "123456"

_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()

# 注册成功写进这里，/login 用它判断"账号是否存在 / 密码对不对"。
# 进程内存储，重启即清空 —— 仿真服务本来就不该持久化任何东西。
ACCOUNTS: dict[str, str] = {}

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]


def _shell(title: str, body: str) -> bytes:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title>"
        "<style>body{font-family:system-ui;max-width:520px;margin:60px auto}"
        "input,select{display:block;width:100%;margin:10px 0;padding:10px}"
        "button{padding:10px 24px;margin-top:12px}"
        ".err{color:#b3261e;margin:8px 0}</style></head>"
        f"<body>{body}</body></html>"
    ).encode("utf-8")


def _render_name(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Create your Google Account", f"""
      <h1>Create your Google Account</h1>{err}
      <form method="post" action="/next">
        <input name="firstName" placeholder="First name" autocomplete="off">
        <input name="lastName" placeholder="Last name" autocomplete="off">
        <button type="submit">Next</button>
      </form>""")


def _render_birthday(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    opts = "".join(f'<option value="{i+1}">{m}</option>' for i, m in enumerate(MONTHS))
    return _shell("Basic information", f"""
      <h1>Basic information</h1>{err}
      <form method="post" action="/next">
        <select id="month" name="month">{opts}</select>
        <input id="day" name="day" placeholder="Day" inputmode="numeric">
        <input id="year" name="year" placeholder="Year" inputmode="numeric">
        <select id="gender" name="gender">
          <option value="2">Male</option>
          <option value="1">Female</option>
          <option value="3">Rather not say</option>
        </select>
        <button type="submit">Next</button>
      </form>""")


def _render_username(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Choose your username", f"""
      <h1>Choose your username</h1>{err}
      <form method="post" action="/next">
        <input name="username" placeholder="Username" autocomplete="off">
        <button type="submit">Next</button>
      </form>""")


def _render_password(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Create a password", f"""
      <h1>Create a password</h1>{err}
      <form method="post" action="/next">
        <input type="password" name="Passwd" placeholder="Password">
        <input type="password" name="ConfirmPasswd" placeholder="Confirm">
        <button type="submit">Next</button>
      </form>""")


def _render_phone(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Verify your phone number", f"""
      <h1>Verify your phone number</h1>{err}
      <form method="post" action="/next">
        <input name="phoneNumber" placeholder="Phone number" inputmode="tel">
        <button type="submit">Next</button>
      </form>""")


def _render_code(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Enter the code", f"""
      <h1>Enter the code</h1>{err}
      <p>We sent a code to {s.get('phone', '')}</p>
      <form method="post" action="/next">
        <input name="code" placeholder="Enter code" inputmode="numeric">
        <button type="submit">Next</button>
      </form>""")


def _render_login_identifier(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Sign in", f"""
      <h1>Sign in</h1>{err}
      <form method="post" action="/login">
        <input name="identifier" placeholder="Email or phone" autocomplete="off">
        <button type="submit">Next</button>
      </form>""")


def _render_login_password(s: dict) -> bytes:
    err = f"<div class='err'>{s['error']}</div>" if s.get("error") else ""
    return _shell("Welcome", f"""
      <h1>Welcome</h1>{err}
      <p>{s.get('email', '')}</p>
      <form method="post" action="/login">
        <input type="password" name="Passwd" placeholder="Enter your password">
        <button type="submit">Next</button>
      </form>""")


RENDERERS = {
    "name": _render_name, "birthday": _render_birthday, "username": _render_username,
    "password": _render_password, "phone": _render_phone, "code": _render_code,
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 静音访问日志
        pass

    # ------------------------------------------------------------------
    def _sid(self) -> str:
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sid" and v in _SESSIONS:
                return v
        return ""

    def _send(self, body: bytes, status: int = 200, cookie: str = "") -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", f"sid={cookie}; Path=/")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/health":
            self._send(b'{"ok":true}', 200)
            return

        if path in ("/welcome", "/myaccount"):
            sid = self._sid()
            s = _SESSIONS.get(sid, {})
            user = s.get("username", "user")
            body = _shell("Welcome", f"""
              <h1>Welcome, {s.get('firstName', 'there')}</h1>
              <p>Your new account is ready: <b>{user}@gmail.com</b></p>
              <p>You can now manage your Google Account.</p>
              <a href="https://mail.google.com">Gmail</a>
              <a href="https://myaccount.google.com">manage your Google Account</a>
            """)
            self._send(body)
            return

        if path == "/login":
            sid = self._sid()
            new = False
            if not sid:
                sid = uuid.uuid4().hex
                with _LOCK:
                    _SESSIONS[sid] = {"flow": "login", "stage": "identifier", "error": ""}
                new = True
            s = _SESSIONS[sid]
            if s.get("stage") == "done":
                self.send_response(303)
                self.send_header("Location", "/welcome")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = (_render_login_identifier(s) if s.get("stage", "identifier") == "identifier"
                    else _render_login_password(s))
            self._send(body, 200, sid if new else "")
            return

        if path in ("/signup", "/", "/next"):
            sid = self._sid()
            new = False
            if not sid:
                sid = uuid.uuid4().hex
                with _LOCK:
                    _SESSIONS[sid] = {"step": 0, "data": {}, "error": ""}
                new = True
            s = _SESSIONS[sid]
            step = STEPS[min(s["step"], len(STEPS) - 1)] if s["step"] < len(STEPS) else "done"
            if step == "done":
                self.send_response(303)
                self.send_header("Location", "/welcome")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = RENDERERS[step](s)
            self._send(body, 200, sid if new else "")
            return

        self._send(_shell("Not found", "<h1>404</h1>"), 404)

    # ------------------------------------------------------------------
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        path = self.path.split("?")[0]

        sid = self._sid()
        if not sid:
            self._send(_shell("No session", "<h1>no session</h1>"), 400)
            return

        with _LOCK:
            s = _SESSIONS[sid]
            location = self._handle_login(s, form) if path == "/login" \
                else self._handle_signup(s, form)

        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ------------------------------------------------------------------
    def _handle_signup(self, s: dict, form: dict) -> str:
        step = STEPS[s["step"]] if s["step"] < len(STEPS) else "done"
        s["error"] = ""
        advance = True

        if step == "name":
            if not form.get("firstName") or not form.get("lastName"):
                s["error"], advance = "Enter a first and last name.", False
            else:
                s["data"]["firstName"] = form["firstName"]
                s["data"]["lastName"] = form["lastName"]

        elif step == "birthday":
            if not all(form.get(k) for k in ("month", "day", "year", "gender")):
                s["error"], advance = "Enter a complete date of birth.", False
            else:
                s["data"].update({k: form[k] for k in ("month", "day", "year", "gender")})

        elif step == "username":
            u = (form.get("username") or "").strip()
            if not u:
                s["error"], advance = "Enter a username.", False
            elif u.lower() == "taken":
                s["error"], advance = "That username is already taken. Try another.", False
            else:
                s["username"] = u

        elif step == "password":
            if not form.get("Passwd") or form.get("Passwd") != form.get("ConfirmPasswd"):
                s["error"], advance = "Passwords do not match.", False
            else:
                s["data"]["password"] = form["Passwd"]

        elif step == "phone":
            num = (form.get("phoneNumber") or "").replace(" ", "")
            if not num.isdigit():
                s["error"], advance = "Enter a valid phone number.", False
            elif num.endswith("9999"):
                # 脏号：MockSms 第一个号码就是 +15550009999。
                # 注意用后缀判定 —— 号码串以 1555 开头，startswith("999") 永远不命中。
                s["error"] = "This phone number has been used too many times."
                advance = False
            else:
                s["phone"] = num

        elif step == "code":
            if form.get("code") != VALID_CODE:
                s["error"], advance = "That code didn't work. Try again.", False

        if advance:
            s["step"] += 1

        # 用户名步骤读回值：注册器在提交前读 input_value，所以这里补一份
        if "username" in form:
            s.setdefault("username", form["username"])

        # 密码落库 = 这个账号已存在，/login 用它校验
        if s.get("username") and s["data"].get("password"):
            ACCOUNTS[f"{s['username']}@gmail.com"] = s["data"]["password"]

        return "/signup"

    def _handle_login(self, s: dict, form: dict) -> str:
        s["error"] = ""
        stage = s.get("stage", "identifier")

        if stage == "identifier":
            email = (form.get("identifier") or "").strip().lower()
            if not email:
                s["error"] = "Enter an email or phone number"
                return "/login"
            s["email"] = email
            s["stage"] = "password"
            return "/login"

        email = s.get("email", "")
        password = form.get("Passwd") or ""

        if email not in ACCOUNTS:
            s["error"] = "Couldn't find your Google Account"
            s["stage"] = "identifier"
            return "/login"

        if ACCOUNTS[email] != password:
            s["error"] = "Wrong password. Try again"
            return "/login"

        s["username"] = email.split("@")[0]
        s["firstName"] = s.get("firstName") or "User"
        s["stage"] = "done"
        return "/myaccount"      # 真机登录成功落在 myaccount.google.com


def serve(port: int = 8765) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return srv


if __name__ == "__main__":
    s = serve()
    print("mock signup on http://127.0.0.1:8765/signup")
    s.serve_forever()
