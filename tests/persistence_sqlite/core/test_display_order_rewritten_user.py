"""Compaction that rewrites a user row's text (two queued messages merged into one) must keep the row at
its original display position — not move it after later answers (seen live as \"Confirmo\\n\\nConfirmo\")."""
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    append_messages_batch,
    archive_and_compact,
    get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session


def test_merged_user_row_keeps_display_origin(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    sid = "merged-user"
    create_session(db, sid, source="desktop")
    append_messages_batch(db, sid, [
        {"role": "user", "content": "start", "timestamp": 100.0},
        {"role": "assistant", "content": "first answer", "timestamp": 101.0},
        {"role": "user", "content": "Confirmo", "timestamp": 102.0},
        {"role": "assistant", "content": "later answer", "timestamp": 200.0},
    ])
    history = get_messages_as_conversation(db, sid, include_row_ids=True)
    history[2]["content"] = "Confirmo\n\nConfirmo"
    archive_and_compact(db, sid, history)
    visible = get_messages_as_conversation(db, sid, include_row_ids=True, include_compacted=True)
    assert [m["content"] for m in visible] == ["start", "first answer", "Confirmo\n\nConfirmo", "later answer"]
