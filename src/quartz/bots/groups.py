"""SQLite-backed group chat storage for multi-bot rooms."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import cast

from quartz.bots.models import BotGroup, BotGroupMessage, BotValidationError, GroupSenderType, validate_bot_id
from quartz.storage import QuartzDB, get_shared_db, resolve_store_db_path


class BotGroupStore:
    """Persistence for multi-bot group chat rooms, membership, and messages."""

    def __init__(self, db_or_dir: QuartzDB | Path | str | None = None) -> None:
        if isinstance(db_or_dir, QuartzDB):
            self._db = db_or_dir
        else:
            db_path = (
                resolve_store_db_path(
                    Path(db_or_dir),
                    env_var="QUARTZ_BOTS_DIR",
                    explicit=True,
                )
                if db_or_dir is not None
                else None
            )
            self._db = get_shared_db(db_path)

    @property
    def db(self) -> QuartzDB:
        return self._db

    def _member_ids(self, conn, group_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT bot_id FROM bot_group_members WHERE group_id = ? ORDER BY position ASC",
            (group_id,),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def _row_to_group(self, conn, row) -> BotGroup:
        group_id = str(row[0])
        return BotGroup(
            group_id=group_id,
            name=str(row[1]),
            bot_ids=self._member_ids(conn, group_id),
            paused=bool(row[2]),
            max_bot_turns=int(row[3]),
            consecutive_bot_turns=int(row[4]),
            created_at=float(row[5]),
            updated_at=float(row[6]),
        )

    def create_group(self, name: str, bot_ids: list[str], *, max_bot_turns: int = 4) -> BotGroup:
        group_id = f"grp-{uuid.uuid4().hex[:10]}"
        now = time.time()
        cleaned_ids = [validate_bot_id(bid) for bid in bot_ids]
        group = BotGroup(
            group_id=group_id,
            name=name.strip(),
            bot_ids=cleaned_ids,
            paused=False,
            max_bot_turns=max_bot_turns,
            consecutive_bot_turns=0,
            created_at=now,
            updated_at=now,
        )
        group.validate()

        with self._db.write_transaction() as conn:
            for bid in cleaned_ids:
                exists = conn.execute("SELECT 1 FROM bot_specs WHERE bot_id = ?", (bid,)).fetchone()
                if exists is None:
                    raise BotValidationError(f"Unknown bot: {bid}")
            conn.execute(
                """
                INSERT INTO bot_groups
                    (group_id, name, paused, max_bot_turns, consecutive_bot_turns, created_at, updated_at)
                VALUES (?, ?, 0, ?, 0, ?, ?)
                """,
                (group.group_id, group.name, group.max_bot_turns, now, now),
            )
            for idx, bid in enumerate(cleaned_ids):
                conn.execute(
                    """
                    INSERT INTO bot_group_members (group_id, bot_id, position, last_seen_message_id)
                    VALUES (?, ?, ?, 0)
                    """,
                    (group.group_id, bid, idx),
                )
        return group

    def get_group(self, group_id: str) -> BotGroup | None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT group_id, name, paused, max_bot_turns, consecutive_bot_turns, created_at, updated_at
                FROM bot_groups WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_group(conn, row)

    def list_groups(self) -> list[BotGroup]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT group_id, name, paused, max_bot_turns, consecutive_bot_turns, created_at, updated_at
                FROM bot_groups ORDER BY updated_at DESC, group_id ASC
                """
            ).fetchall()
            return [self._row_to_group(conn, row) for row in rows]

    def update_group(
        self,
        group_id: str,
        *,
        name: str | None = None,
        bot_ids: list[str] | None = None,
        paused: bool | None = None,
        max_bot_turns: int | None = None,
    ) -> BotGroup:
        existing = self.get_group(group_id)
        if existing is None:
            raise BotValidationError(f"Group {group_id!r} not found")
        new_name = existing.name if name is None else name.strip()
        new_bots = existing.bot_ids if bot_ids is None else [validate_bot_id(b) for b in bot_ids]
        new_paused = existing.paused if paused is None else bool(paused)
        new_max = existing.max_bot_turns if max_bot_turns is None else int(max_bot_turns)
        now = time.time()

        updated = BotGroup(
            group_id=group_id,
            name=new_name,
            bot_ids=new_bots,
            paused=new_paused,
            max_bot_turns=new_max,
            consecutive_bot_turns=existing.consecutive_bot_turns,
            created_at=existing.created_at,
            updated_at=now,
        )
        updated.validate()

        with self._db.write_transaction() as conn:
            if bot_ids is not None:
                for bid in new_bots:
                    exists = conn.execute("SELECT 1 FROM bot_specs WHERE bot_id = ?", (bid,)).fetchone()
                    if exists is None:
                        raise BotValidationError(f"Unknown bot: {bid}")
                seen_rows = conn.execute(
                    "SELECT bot_id, last_seen_message_id FROM bot_group_members WHERE group_id = ?",
                    (group_id,),
                ).fetchall()
                seen_map = {str(r[0]): int(r[1]) for r in seen_rows}
                conn.execute("DELETE FROM bot_group_members WHERE group_id = ?", (group_id,))
                for idx, bid in enumerate(new_bots):
                    conn.execute(
                        """
                        INSERT INTO bot_group_members (group_id, bot_id, position, last_seen_message_id)
                        VALUES (?, ?, ?, ?)
                        """,
                        (group_id, bid, idx, seen_map.get(bid, 0)),
                    )
            conn.execute(
                """
                UPDATE bot_groups
                SET name = ?, paused = ?, max_bot_turns = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (updated.name, int(updated.paused), updated.max_bot_turns, now, group_id),
            )
        return updated

    def delete_group(self, group_id: str) -> bool:
        with self._db.write_transaction() as conn:
            conn.execute("DELETE FROM bot_group_messages WHERE group_id = ?", (group_id,))
            conn.execute("DELETE FROM bot_group_members WHERE group_id = ?", (group_id,))
            cur = conn.execute("DELETE FROM bot_groups WHERE group_id = ?", (group_id,))
            return cur.rowcount > 0

    def add_message(
        self,
        group_id: str,
        sender_type: GroupSenderType,
        sender_id: str,
        content: str,
        *,
        reply_to_id: int | None = None,
        mentions: list[str] | None = None,
    ) -> BotGroupMessage:
        now = time.time()
        mentions_list = list(mentions or [])
        with self._db.write_transaction() as conn:
            exists = conn.execute("SELECT 1 FROM bot_groups WHERE group_id = ?", (group_id,)).fetchone()
            if exists is None:
                raise BotValidationError(f"Group {group_id!r} not found")
            cur = conn.execute(
                """
                INSERT INTO bot_group_messages
                    (group_id, sender_type, sender_id, content, reply_to_id, mentions_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (group_id, sender_type, sender_id, content, reply_to_id, json.dumps(mentions_list), now),
            )
            msg_id = int(cur.lastrowid or 0)
            if sender_type == "user":
                conn.execute(
                    "UPDATE bot_groups SET consecutive_bot_turns = 0, updated_at = ? WHERE group_id = ?",
                    (now, group_id),
                )
            elif sender_type == "bot":
                conn.execute(
                    """
                    UPDATE bot_groups
                    SET consecutive_bot_turns = consecutive_bot_turns + 1, updated_at = ?
                    WHERE group_id = ?
                    """,
                    (now, group_id),
                )
                conn.execute(
                    """
                    UPDATE bot_group_members
                    SET last_seen_message_id = ?
                    WHERE group_id = ? AND bot_id = ?
                    """,
                    (msg_id, group_id, sender_id),
                )
            else:
                conn.execute("UPDATE bot_groups SET updated_at = ? WHERE group_id = ?", (now, group_id))
        return BotGroupMessage(
            id=msg_id,
            group_id=group_id,
            sender_type=sender_type,
            sender_id=sender_id,
            content=content,
            reply_to_id=reply_to_id,
            mentions=mentions_list,
            created_at=now,
        )

    def list_messages(self, group_id: str, *, after_id: int = 0, limit: int = 100) -> list[BotGroupMessage]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, group_id, sender_type, sender_id, content, reply_to_id, mentions_json, created_at
                FROM bot_group_messages
                WHERE group_id = ? AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (group_id, int(after_id), int(limit)),
            ).fetchall()
            out: list[BotGroupMessage] = []
            for r in rows:
                try:
                    mentions = json.loads(str(r[6]))
                except json.JSONDecodeError:
                    mentions = []
                out.append(
                    BotGroupMessage(
                        id=int(r[0]),
                        group_id=str(r[1]),
                        sender_type=cast(GroupSenderType, str(r[2])),
                        sender_id=str(r[3]),
                        content=str(r[4]),
                        reply_to_id=int(r[5]) if r[5] is not None else None,
                        mentions=[str(m) for m in mentions] if isinstance(mentions, list) else [],
                        created_at=float(r[7]),
                    )
                )
            return out

    def get_last_seen_message_id(self, group_id: str, bot_id: str) -> int:
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_seen_message_id FROM bot_group_members WHERE group_id = ? AND bot_id = ?",
                (group_id, bot_id),
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def mark_seen(self, group_id: str, bot_id: str, message_id: int) -> None:
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE bot_group_members
                SET last_seen_message_id = MAX(last_seen_message_id, ?)
                WHERE group_id = ? AND bot_id = ?
                """,
                (int(message_id), group_id, bot_id),
            )
