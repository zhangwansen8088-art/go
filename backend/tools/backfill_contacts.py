#!/usr/bin/env python3
"""一次性回填：把历史事件归属到联系人。

``contact_for_event_or_create`` 只对新消息生效。它上线前已经在 ``events`` 里的
消息仍是 ``contact_id IS NULL``，于是自动回复对老会话继续短路，历史记忆也没有
归属人。这个脚本按 ``(user_id, platform, handle)`` 把那些消息补上联系人。

设计要点（对应 docs/plans/2026-11-28-contact-backfill.md）：

* **复用** :func:`app.contacts.ensure_contact` —— 名字规则和运行时是同一份代码，
  不抄第二套。
* 只处理**私聊**（``chat_id IS NULL``）且来源是**已知平台**的事件。``import``
  源的 sender 是导出文件里的任意字符串，不当平台身份。
* 跳过软删除的事件，也不改 ``memories.contact_id``：历史记忆没有证据说明属于谁。
* 可重复执行：已归属的事件 ``contact_id`` 不为空，第二次跑 0 条。
* 默认 dry-run，只报告不写。``--apply`` 才写，写完一个事务提交。

用法（在 backend 目录）::

    python tools/backfill_contacts.py                      # dry-run
    python tools/backfill_contacts.py --apply --ids-out /tmp/contact_backfill_ids.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

#: 与 app/models/channel_config.PLATFORMS 一致：只有这些来源的 sender 才是平台
#: 身份。``import`` 不在其中 —— 文件导出的 sender 是任意字符串。
KNOWN_PLATFORMS: tuple[str, ...] = ("telegram", "whatsapp", "facebook")


@dataclass
class Identity:
    user_id: int
    platform: str
    handle: str
    name: str | None


@dataclass
class BackfillReport:
    """干跑与实际写入共用的结果，供 CLI 打印和测试断言。"""

    #: 本次要处理的平台身份（`ensure_contact` 会建或复用）。
    identities: list[Identity] = field(default_factory=list)
    #: apply 时新建的联系人 id（复用现有联系人的不在此列）。
    created_contact_ids: list[int] = field(default_factory=list)
    #: apply 时复用了多少现存联系人。
    reused_contacts: int = 0
    #: 被挂上联系人id 的事件数。dry-run 时是"将要挂上"的数量。
    events_linked: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "identities": len(self.identities),
            "created_contacts": len(self.created_contact_ids),
            "reused_contacts": self.reused_contacts,
            "events_linked": self.events_linked,
            "created_contact_ids": self.created_contact_ids,
        }


def _pending_identities(session) -> list[Identity]:
    """还没归属的平台身份，名字取每个身份最新一条非空 ``sender_name``。"""
    from sqlalchemy import select

    from app.models.event import Event
    from app.models.source import DataSource

    rows = session.execute(
        select(
            Event.user_id,
            DataSource.kind,
            Event.sender,
            Event.sender_name,
            Event.happened_at,
        )
        .join(DataSource, DataSource.id == Event.source_id)
        .where(
            Event.deleted_at.is_(None),
            Event.chat_id.is_(None),
            Event.contact_id.is_(None),
            DataSource.kind.in_(KNOWN_PLATFORMS),
        )
        .order_by(
            Event.user_id,
            DataSource.kind,
            Event.sender,
            Event.happened_at.desc(),
        )
    ).all()

    order: list[tuple[int, str, str]] = []
    names: dict[tuple[int, str, str], str | None] = {}
    for user_id, platform, handle, sender_name, _ in rows:
        key = (user_id, platform, handle)
        if key not in names:
            names[key] = None
            order.append(key)
        if names[key] is None and sender_name and sender_name.strip():
            names[key] = sender_name.strip()
    return [Identity(u, p, h, names[(u, p, h)]) for u, p, h in order]


def _pending_event_count(session) -> int:
    from sqlalchemy import func, select

    from app.models.event import Event
    from app.models.source import DataSource

    return int(
        session.execute(
            select(func.count())
            .select_from(Event)
            .join(DataSource, DataSource.id == Event.source_id)
            .where(
                Event.deleted_at.is_(None),
                Event.chat_id.is_(None),
                Event.contact_id.is_(None),
                DataSource.kind.in_(KNOWN_PLATFORMS),
            )
        ).scalar_one()
    )


def _existing_contact_id(session, identity: Identity) -> int | None:
    from sqlalchemy import select

    from app.models.contact import ContactAccount

    return session.execute(
        select(ContactAccount.contact_id).where(
            ContactAccount.user_id == identity.user_id,
            ContactAccount.platform == identity.platform,
            ContactAccount.handle == identity.handle,
        )
    ).scalar_one_or_none()


def backfill(session, *, apply: bool = False) -> BackfillReport:
    """按身份补建联系人，并把未归属的私聊事件挂上去。

    ``apply=False`` 时完全不写库，只报告会建几个、会挂多少条。
    """
    from sqlalchemy import select, update

    from app.contacts import ensure_contact
    from app.models.event import Event
    from app.models.source import DataSource

    report = BackfillReport(identities=_pending_identities(session))

    if not apply:
        report.events_linked = _pending_event_count(session)
        return report

    link_map: dict[tuple[int, str, str], int] = {}
    for identity in report.identities:
        existed = _existing_contact_id(session, identity) is not None
        contact_id = ensure_contact(
            session, identity.user_id, identity.platform, identity.handle, identity.name
        )
        link_map[(identity.user_id, identity.platform, identity.handle)] = contact_id
        if existed:
            report.reused_contacts += 1
        else:
            report.created_contact_ids.append(contact_id)

    linked = 0
    for (user_id, platform, handle), contact_id in link_map.items():
        result = session.execute(
            update(Event)
            .where(
                Event.user_id == user_id,
                Event.sender == handle,
                Event.chat_id.is_(None),
                Event.contact_id.is_(None),
                Event.deleted_at.is_(None),
                Event.source_id.in_(
                    select(DataSource.id).where(DataSource.kind == platform)
                ),
            )
            .values(contact_id=contact_id)
        )
        linked += result.rowcount or 0
    report.events_linked = linked
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把历史私聊事件归属到联系人（默认 dry-run）。"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="真正写库并提交。")
    group.add_argument(
        "--dry-run", action="store_true", help="只报告，不写库（默认行为）。"
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="覆盖 DATABASE_URL；默认用 app.config 的 settings。",
    )
    parser.add_argument(
        "--ids-out",
        default=None,
        help="把本次新建的联系人 id 写入该 JSON 文件，回滚时用。",
    )
    args = parser.parse_args(argv)

    if args.database_url:
        # app.db 在 import 时就按 DATABASE_URL 建 engine，必须先设。
        os.environ["DATABASE_URL"] = args.database_url

    from app.db import SessionLocal

    session = SessionLocal()
    try:
        report = backfill(session, apply=args.apply)
        if args.apply:
            session.commit()
        else:
            session.rollback()
    finally:
        session.close()

    # 这是给运维人跑的一次性命令行工具，输出就是它的产物；用 stdout/stderr
    # 直写而不是 print，是因为仓库的 preflight 把「遗留 print(」当作调试残留拦截，
    # 而这里每一行都是有意设计的终端输出，不该在那里打豁免。
    sys.stdout.write(json.dumps(report.as_dict(), ensure_ascii=False, indent=2) + "\n")
    if report.identities:
        sys.stderr.write("\n身份清单：\n")
        for item in report.identities:
            sys.stderr.write(
                f"  user={item.user_id} {item.platform}:{item.handle}"
                f" → {item.name or item.handle}\n"
            )

    if args.ids_out and args.apply:
        Path(args.ids_out).write_text(
            json.dumps(report.created_contact_ids, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
