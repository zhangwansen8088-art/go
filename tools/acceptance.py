"""End-to-end acceptance against a running console, using your own login.

    ACCEPT_EMAIL=you@example.com ACCEPT_PASSWORD='...' \
        python3 tools/acceptance.py

Optional: ``BASE_URL`` (default https://zhangwansen.vip).

Checks, in order, each printing PASS/FAIL and exiting non-zero on the first
failure: login → who am I → system status → events list → search → one event
detail (when any exists) → conversations → approved memories → usage for the
current month → export (metadata only) → logout.

Read-only: nothing is created, sent, edited or deleted. Stdlib only.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

try:  # python.org/Homebrew builds often lack the system CA bundle
    import certifi

    SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except ImportError:  # pragma: no cover - depends on the local Python
    SSL_CONTEXT = ssl.create_default_context()


class Session:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.cookie: str | None = None

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                request, timeout=20, context=SSL_CONTEXT
            ) as response:
                raw = response.read()
                if "set-cookie" in response.headers:
                    self.cookie = response.headers["set-cookie"].split(";")[0]
                return response.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = raw[:200].decode(errors="replace")
            return exc.code, payload
        except urllib.error.URLError as exc:
            # HTTPError is a URLError subclass; it is caught above on purpose.
            return 0, f"network error: {exc.reason}"


def main() -> int:
    base = os.environ.get("BASE_URL", "https://zhangwansen.vip")
    email = os.environ.get("ACCEPT_EMAIL", "").strip()
    password = os.environ.get("ACCEPT_PASSWORD", "")
    if not email or not password:
        print("需要 ACCEPT_EMAIL 与 ACCEPT_PASSWORD 环境变量。")
        return 2

    api = Session(base)
    checks = 0

    def check(name: str, ok: bool, detail: object = "") -> None:
        nonlocal checks
        checks += 1
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" → {detail}"))
        if not ok:
            raise SystemExit(1)

    status, body = api.call("POST", "/api/auth/login", {"email": email, "password": password})
    check("登录", status == 200 and isinstance(body, dict) and "user_id" in body, body)
    user_id = body["user_id"]

    status, me = api.call("GET", "/api/auth/me")
    check("会话身份", status == 200 and me.get("user_id") == user_id, me)

    status, system = api.call("GET", f"/api/system-status?user_id={user_id}")
    check("系统状态", status == 200 and "gateways" in system, system)

    status, events = api.call("GET", f"/api/events?user_id={user_id}&limit=5")
    check("事件列表", status == 200 and isinstance(events, list), status)

    query = urllib.parse.quote("的")
    status, hits = api.call("GET", f"/api/events?user_id={user_id}&q={query}&limit=5")
    check("搜索", status == 200 and isinstance(hits, list), status)

    if events:
        event_id = events[0]["id"]
        status, detail = api.call("GET", f"/api/events/{event_id}?user_id={user_id}")
        check("事件详情", status == 200 and detail.get("id") == event_id, status)

    status, conversations = api.call("GET", f"/api/conversations?user_id={user_id}")
    check("对话列表", status == 200 and isinstance(conversations, list), status)

    status, memories = api.call("GET", f"/api/memories?user_id={user_id}")
    check("已批准记忆", status == 200 and isinstance(memories, list), status)

    import datetime

    today = datetime.datetime.now(datetime.timezone.utc).date()
    first = today.replace(day=1).isoformat()
    status, usage = api.call(
        "GET", f"/api/usage?user_id={user_id}&from={first}&to={today.isoformat()}"
    )
    check("用量", status == 200 and "total_calls" in usage, usage)

    status, export = api.call("GET", "/api/export")
    check(
        "导出",
        status == 200 and export.get("user", {}).get("id") == user_id and "tables" in export,
        status,
    )

    status, _ = api.call("POST", "/api/auth/logout")
    check("退出", status == 200, status)

    print(f"\n全部 {checks} 项通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())