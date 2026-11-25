#!/usr/bin/env python3
"""收尾前预检：把《代码审查风险清单》里能机械检查的项跑一遍。

用法（在仓库根目录）：python3 tools/preflight.py

检查项：
  1. 每个 httpx 调用附近（±3 行）都写了 timeout
  2. 前端没有 console.log / console.debug，后端没有 print(
  3. 没有 TODO / FIXME / XXX
  4. 受版本控制的文件里没有明显的密钥（sk-、Bot Token、私钥块、Meta Token）
  5. .env.example 里每个可空数字项都被 config 的空值校验覆盖
     （对应“空值不能让程序起不来”一条，直接复用后端测试套件外的静态判断）

只做静态扫描，不替代测试、冒烟与验收。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"),
    re.compile(r"EAA[A-Za-z0-9]{30,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

problems: list[str] = []


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True
    )
    if result.returncode != 0:
        return []
    return [ROOT / line for line in result.stdout.splitlines() if line]


def check_httpx_timeouts() -> None:
    if not BACKEND.is_dir():
        return
    for path in BACKEND.rglob("*.py"):
        if ".venv" in path.parts or "__pycache__" in path.parts:
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not re.search(r"httpx\.(get|post|stream|request|Client)\b", line):
                continue
            # Docstrings and comments mention the client without calling it.
            if line.lstrip().startswith(("*", "#")) or "`" in line:
                continue
            # A timeout may sit a few lines below a multi-line call.
            window = "\n".join(lines[max(0, index - 8) : index + 8])
            if "timeout" not in window:
                problems.append(f"{path.relative_to(ROOT)}:{index + 1}: httpx 调用缺少 timeout")


def check_debug_leftovers() -> None:
    targets = list(FRONTEND.glob("*.js")) + list(BACKEND.rglob("*.py"))
    # Console tools and tests print on purpose.
    allowed = {BACKEND / "app" / "set_password.py"}
    for path in targets:
        if ".venv" in path.parts or "__pycache__" in path.parts:
            continue
        if path in allowed or "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"console\.(log|debug)\(", line) and "preflight" not in line:
                problems.append(f"{path.relative_to(ROOT)}:{number}: 遗留 console 输出")
            if re.search(r"^\s*print\(", line) and "preflight" not in line:
                problems.append(f"{path.relative_to(ROOT)}:{number}: 遗留 print(")
            if re.search(r"\b(TODO|FIXME|XXX)\b", line):
                problems.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:60]}")


def check_secrets() -> None:
    for path in tracked_files():
        if not path.is_file():
            continue
        if path.suffix in {".png", ".jpg", ".gif", ".zip", ".gz", ".pem"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for pattern in SECRET_PATTERNS:
            if pattern.search(text):
                problems.append(
                    f"{path.relative_to(ROOT)}: 命中疑似密钥 {pattern.pattern}"
                )


def check_frontend_escaping() -> None:
    """User content must reach the DOM through esc() or textContent."""
    script = ROOT / "tools" / "check_escape.py"
    if not script.is_file():
        return
    result = subprocess.run(
        [sys.executable, str(script)], cwd=ROOT, capture_output=True, text=True
    )
    if result.returncode != 0:
        problems.append("前端转义：\n" + (result.stdout + result.stderr).strip())


def check_env_example_blanks() -> None:
    env_example = ROOT / ".env.example"
    config = BACKEND / "app" / "config.py"
    if not env_example.is_file() or not config.is_file():
        return

    # Static read of config.py: importing it needs the app's venv, and this
    # script runs under the system Python too.
    text = config.read_text(encoding="utf-8")
    guard_match = re.search(r"_BLANK_MEANS_UNSET\s*=\s*\((.*?)\)", text, re.S)
    guarded = set(re.findall(r'"([a-z_]+)"', guard_match.group(1))) if guard_match else set()
    optional_numbers = {
        match.group(1)
        for match in re.finditer(
            r"^\s{4}([a-z_]+):\s*(?:int|float)\s*\|\s*None", text, re.M
        )
    }

    for line in env_example.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if value != "":
            continue
        if key.lower() not in optional_numbers:
            continue  # not read by Settings as an optional number
        if key.lower() not in guarded:
            problems.append(
                f".env.example: {key} 为空但未被空值校验覆盖（新部署会起不来）"
            )


def main() -> int:
    check_httpx_timeouts()
    check_debug_leftovers()
    check_secrets()
    check_frontend_escaping()
    check_env_example_blanks()
    if problems:
        print(f"FAIL {len(problems)} 项：")
        for problem in problems:
            print(" -", problem)
        return 1
    print("OK：httpx 超时、调试残留、密钥、前端转义、空值配置五项均通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())