#!/usr/bin/env python3
"""Long-poll Telegram and forward each update to the local gateway webhook.

Why this exists: Telegram webhooks need a public HTTPS URL. Long polling needs
nothing but outbound internet, so a laptop can run the gateway. Updates are
forwarded to the *same* webhook endpoint the real Telegram would call, so
there is exactly one ingestion path — the poller is transport, not logic.

Usage::

    export TELEGRAM_BOT_TOKEN=123:abc
    export TELEGRAM_SECRET_TOKEN=<same value as in .env>
    ./tools/telegram/poll.py

The backend must be reachable at TELEGRAM_WEBHOOK_URL
(default http://127.0.0.1:8000/api/gateways/telegram/webhook).

Caveat: do not run this and set a webhook at the same time — Telegram keeps
only one delivery method, and they will fight over getUpdates.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
SECRET = os.environ.get("TELEGRAM_SECRET_TOKEN", "").strip()
WEBHOOK = os.environ.get(
    "TELEGRAM_WEBHOOK_URL",
    "http://127.0.0.1:8000/api/gateways/telegram/webhook",
)


def _ssl_context() -> ssl.SSLContext | None:
    """Prefer the OS trust store, then certifi, then Python's default.

    A brand-new root (GoDaddy TLS Root CA - R1, used by api.telegram.org) is
    trusted by the OS but missing from older certifi bundles, which shows up
    as "self-signed certificate in certificate chain". ``truststore`` asks the
    system instead, so this keeps working as roots roll over.
    """
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _post(url: str, payload: dict, headers: dict[str, str], timeout: float) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers
    )
    with urllib.request.urlopen(
        request, timeout=timeout, context=_ssl_context()
    ) as response:
        return json.load(response)


def get_updates(offset: int) -> list[dict]:
    data = _post(
        f"https://api.telegram.org/bot{TOKEN}/getUpdates",
        {"offset": offset, "timeout": 30},
        {"Content-Type": "application/json"},
        60,
    )
    return data.get("result") or []


def forward(update: dict) -> dict:
    return _post(
        WEBHOOK,
        update,
        {
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": SECRET,
        },
        30,
    )


def main() -> None:
    if not TOKEN or not SECRET:
        sys.exit("TELEGRAM_BOT_TOKEN and TELEGRAM_SECRET_TOKEN must be set")
    offset = 0
    print(f"polling -> {WEBHOOK}", file=sys.stderr)
    while True:
        try:
            updates = get_updates(offset)
        except (urllib.error.URLError, ValueError, OSError) as exc:
            print(f"getUpdates failed: {exc}", file=sys.stderr)
            time.sleep(3)
            continue
        for update in updates:
            offset = int(update.get("update_id", offset)) + 1
            try:
                result = forward(update)
                print(f"update {offset - 1}: {result}", file=sys.stderr)
            except (urllib.error.URLError, ValueError, OSError) as exc:
                # Do not advance past a failed forward silently: log loudly,
                # the update is already consumed by Telegram's offset above,
                # so this line is the only trace it existed.
                print(f"forward failed for update {offset - 1}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
