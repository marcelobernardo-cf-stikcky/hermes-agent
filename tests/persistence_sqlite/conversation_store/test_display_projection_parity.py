"""Every display projection of a compacted session must agree.

In-place compaction archives earlier turns as ``active=0, compacted=1`` rows.
They are durable display history — the user's own conversation, still on disk.
#80680 taught the REST transcript read to include them, but three GATEWAY
display projections kept filtering ``active = 1``:

- ``get_resume_conversations()``   — what ``session.resume`` ships
- ``get_ancestor_display_prefix()`` — the ancestor lineage prefix
- ``get_messages_as_conversation()`` — the warm-session payload on tab switch

So the same conversation read four ways gave two different answers: REST showed
everything, the gateway cut the transcript off at the compaction boundary. The
user sees their chat "vanish" down to a summary plus a couple of carried-forward
turns, and a resumed agent that cannot see its own completed work starts it over
(#92080, #93618, #68321).

These tests assert the INVARIANT — all display reads of one session return the
same transcript — rather than any particular row count, and pin the two things
that must NOT grow with it: the model-fed projection stays compressed, and
soft-deleted Undo/Rewind rows stay hidden.
"""

import json

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    append_message,
    archive_and_compact,
    assert_resume_safe,
    get_ancestor_display_prefix,
    get_messages,
    get_messages_as_conversation,
    get_resume_conversations,
    rewind_to_message,
)
from persistence.sqlite.conversation._store.sessions import create_session, end_session


class _MethodHolder(StoreHolder):
    """StoreHolder that also answers the old ``SessionDB`` method spelling (``db.create_session(...)``) by
    binding the store function of that name, so the method-style tests read the same store."""

    def __getattr__(self, name):
        from functools import partial
        from persistence.sqlite.conversation._store import messages, sessions
        for module in (messages, sessions):
            if not name.startswith("__") and callable(fn := getattr(module, name, None)):
                return partial(fn, self)
        raise AttributeError(name)


@pytest.fixture
def db(tmp_path):
    return _MethodHolder(tmp_path / "state.db")


def _resume_count(db, sid, *, tip_only=False):
    """The rows a resume would load: the resume guard's count under a limit no test reaches."""
    return assert_resume_safe(db, sid, max_messages=1_000_000, tip_only=tip_only)


def _compact_in_place(db, sid, *, epochs=3, turns=4, tail_count=2):
    """Drive *sid* through repeated in-place compaction, like a long chat."""
    create_session(db, sid, source="desktop")
    for epoch in range(epochs):
        for i in range(turns):
            append_message(db, sid, "user", f"e{epoch} user {i}")
            append_message(db, sid, "assistant", f"e{epoch} assistant {i}")
        live = get_messages_as_conversation(db, sid)
        archive_and_compact(
            db,
            sid,
            [{"role": "user", "content": f"[summary {epoch}]"}] + live[-tail_count:],
            tail_count=tail_count,
        )
    return sid


def _texts(messages):
    return [(m["role"], m["content"]) for m in messages]


def _rest_display(db, sid):
    """The read that was already correct — the parity reference."""
    return [
        {"role": m["role"], "content": m["content"]}
        for m in get_messages(db, sid, include_compacted=True)
    ]


class TestDisplayProjectionParity:
    def test_resume_display_matches_the_rest_transcript(self, db):
        sid = _compact_in_place(db, "chat")

        _, display = get_resume_conversations(db, sid)

        assert _texts(display) == _texts(_rest_display(db, sid))

    def test_warm_session_display_matches_the_rest_transcript(self, db):
        """The read behind ``_live_visible_history`` (switching back to a tab)."""
        sid = _compact_in_place(db, "chat")

        warm = get_messages_as_conversation(
            db,
            sid, include_ancestors=True, include_row_ids=True, include_compacted=True
        )

        assert _texts(warm) == _texts(_rest_display(db, sid))

    def test_payload_pruning_keeps_carried_rows_at_their_display_origin(self, db):
        sid = "pruned-payload"
        db.create_session(sid, source="desktop")
        db.append_messages_batch(sid, [
            {
                "role": "assistant", "content": "Earlier progress", "timestamp": 101.0,
                "tool_calls": [{"id": "stable-call", "type": "function", "function": {
                    "name": "demo_tool", "arguments": json.dumps({"value": "L" * 4_000})}}],
            },
            {
                "role": "tool", "content": "R" * 5_000, "tool_call_id": "stable-call",
                "tool_name": "demo_tool", "timestamp": 102.0,
            },
            {"role": "assistant", "content": "Later answer", "timestamp": 200.0},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        history[0]["tool_calls"][0]["function"]["arguments"] = json.dumps({"value": "short"})
        history[1]["content"] = "short result"

        db.archive_and_compact(sid, history)

        visible = db.get_messages_as_conversation(sid, include_row_ids=True, include_compacted=True)
        assert [message["content"] for message in visible if message["role"] == "assistant"] == [
            "Earlier progress", "Later answer",
        ]

    def test_display_reads_show_the_original_tool_result_not_the_pruned_copy(self, db):
        """Prune rewrites a carried tool result to a one-line summary for the MODEL. Every display read must
        still render what the tool returned (a clarify card lost its answers, a terminal card its output)."""
        sid = "pruned-display"
        db.create_session(sid, source="desktop")
        db.append_messages_batch(sid, [
            {"role": "assistant", "content": "", "timestamp": 101.0, "tool_calls": [
                {"id": "ask", "type": "function", "function": {"name": "clarify", "arguments": "{}"}}]},
            {"role": "tool", "content": '{"responses": [{"user_response": "yes"}]}', "tool_call_id": "ask",
             "tool_name": "clarify", "timestamp": 102.0},
            {"role": "assistant", "content": "Done", "timestamp": 200.0},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        history[1]["content"] = '[clarify] user responded: ["yes"]'
        db.archive_and_compact(sid, history)

        original = '{"responses": [{"user_response": "yes"}]}'
        tool = lambda rows: [m["content"] for m in rows if m["role"] == "tool"]
        assert tool(db.get_messages(sid, include_compacted=True)) == [original]
        assert tool(db.get_messages(sid, include_compacted=True, latest=True, limit=120)) == [original]
        assert tool(db.get_messages_as_conversation(sid, include_row_ids=True, include_compacted=True)) == [original]
        assert tool(db.get_resume_conversations(sid)[1]) == [original]  # Desktop resume / reconnect
        # The model keeps the pruned view: that is the whole point of the prune.
        assert tool(db.get_messages_as_conversation(sid)) == ['[clarify] user responded: ["yes"]']
        assert tool(db.get_resume_conversations(sid)[0]) == ['[clarify] user responded: ["yes"]']

    def test_unrelated_row_edit_keeps_inherited_identity_of_pruned_copies(self, db):
        """Any identity-invalidating UPDATE (the turn prologue rewrites its user row every turn) triggers
        the lazy backfill; it must not re-hash rows whose identity was inherited across a prune."""
        sid = "pruned-then-edited"
        db.create_session(sid, source="desktop")
        db.append_messages_batch(sid, [
            {"role": "user", "content": "go", "timestamp": 100.0},
            {"role": "assistant", "content": "", "timestamp": 101.0, "tool_calls": [{
                "id": "stable-call", "type": "function",
                "function": {"name": "demo_tool", "arguments": json.dumps({"value": "L" * 4_000})}}]},
            {"role": "tool", "content": "R" * 5_000, "tool_call_id": "stable-call",
             "tool_name": "demo_tool", "timestamp": 102.0},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        history[1]["tool_calls"][0]["function"]["arguments"] = json.dumps({"value": "short"})
        history[2]["content"] = "short result"
        db.archive_and_compact(sid, history)
        user_row = db.append_message(sid, "user", "raw keystrokes", timestamp=200.0)

        db.set_user_message_content(sid, user_row, "expanded prompt")

        # Read-only stores (the REST transcript endpoint) cannot backfill; they project NULL rows in
        # memory and must still honour the inherited identities of the pruned copies.
        reader = _MethodHolder(db.db_path, read_only=True)
        try:
            assert [m["role"] for m in reader.get_messages(sid, include_compacted=True)] == [
                "user", "assistant", "tool", "user"]
        finally:
            reader.close()

        # The writable read runs the lazy backfill.
        visible = db.get_messages(sid, include_compacted=True)
        assert [m["role"] for m in visible] == ["user", "assistant", "tool", "user"]

    def test_payload_pruning_keeps_completed_assistant_at_its_display_origin(self, db):
        sid = "completed-assistant"
        db.create_session(sid, source="desktop")
        tool_calls = [{"id": "stable-call", "type": "function", "function": {
            "name": "demo_tool", "arguments": json.dumps({"value": "L" * 4_000})}}]
        origin_id = db.append_message(
            sid, "assistant", "", tool_calls=tool_calls, timestamp=101.0)
        db.append_message(
            sid, "tool", "R" * 5_000, tool_call_id="stable-call",
            tool_name="demo_tool", timestamp=102.0)
        db.append_message(sid, "assistant", "Later answer", timestamp=200.0)

        db.append_messages_batch(sid, [{
            "role": "assistant", "content": "Earlier progress", "timestamp": 101.0,
            "tool_calls": tool_calls, "_row_id": origin_id,
        }])
        origin_display = db._read_one(
            "SELECT display_identity, display_order FROM messages WHERE id = ?", (origin_id,))
        assert origin_display["display_identity"] is None
        assert origin_display["display_order"] is None

        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        history[0]["tool_calls"][0]["function"]["arguments"] = json.dumps({"value": "short"})
        history[1]["content"] = "short result"

        db.archive_and_compact(sid, history)

        visible = db.get_messages_as_conversation(sid, include_row_ids=True, include_compacted=True)
        assert [message["content"] for message in visible if message["role"] == "assistant"] == [
            "Earlier progress", "Later answer",
        ]

    def test_foreign_row_stamp_cannot_reorder_a_session(self, db):
        db.create_session("foreign", source="desktop")
        foreign_id = db.append_message("foreign", "assistant", "foreign origin", timestamp=1.0)
        db.create_session("target", source="desktop")
        db.append_message("target", "assistant", "target original", timestamp=2.0)

        db.archive_and_compact("target", [
            {"role": "assistant", "content": "new event", "timestamp": 3.0, "_row_id": foreign_id},
        ])

        assert [message["content"] for message in db.get_messages("target", include_compacted=True)] == [
            "target original", "new event",
        ]

    def test_carried_user_row_keeps_its_durable_content(self, db):
        """A carried user row must stay as the user wrote it. The live dict can hold the model-only
        image hint (``[The user attached an image: ...]``) instead of the persisted ``@image:`` form;
        copying that over made the reloaded bubble lose its image and differ from the turn it belongs to."""
        sid = "carried-user-durable"
        db.create_session(sid, source="desktop")
        clean = "olha isso\n@image:C:/a.png"
        hint = "[The user attached an image: a.png]\n[Examine it with the vision_analyze tool using image_url: C:/a.png]\n\nolha isso"
        db.append_messages_batch(sid, [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": clean},
            {"role": "assistant", "content": "vendo"},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        live_user = {**history[2], "content": hint + "\n\nMODE BLOCK injected for the model"}  # the model's view
        db.archive_and_compact(sid, [
            {"role": "user", "content": "[CONTEXT COMPACTION] summary", "_compressed_summary": True},
            live_user, history[3],
        ])
        shown = [m for m in db.get_messages(sid, include_compacted=True) if m["role"] == "user" and "olha" in m["content"]]
        assert [m["content"] for m in shown] == [clean]
        conv = db.get_messages_as_conversation(sid)
        assert [m["content"] for m in conv if m["role"] == "user" and "olha" in str(m["content"])] == [clean]
        # The model keeps what it was sent.
        row = db._conn.execute("SELECT api_content FROM messages WHERE session_id = ? AND active = 1 AND role = 'user' "
                               "AND content = ?", (sid, clean)).fetchone()
        assert row[0] == hint + "\n\nMODE BLOCK injected for the model"

    def test_fresh_row_inside_carried_tail_keeps_its_position(self, db):
        """A row compaction creates BETWEEN carried tail rows (verify nudge, model-switch note,
        merged summary carrier) must render at that position, not after the whole tail.
        Real sessions showed nudges jumping ~200 rows below their turn after each compaction."""
        sid = "fresh-inside-tail"
        db.create_session(sid, source="desktop")
        db.append_messages_batch(sid, [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "follow-up"},
            {"role": "assistant", "content": "later answer"},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        db.archive_and_compact(sid, [
            {"role": "user", "content": "[CONTEXT COMPACTION] summary", "_compressed_summary": True},
            history[0], history[1],
            {"role": "user", "content": "[System: verify nudge]"},
            history[2], history[3],
        ])

        expected = [
            ("user", "[CONTEXT COMPACTION] summary"),
            ("user", "question"),
            ("assistant", "answer"),
            ("user", "[System: verify nudge]"),
            ("user", "follow-up"),
            ("assistant", "later answer"),
        ]
        assert _texts(db.get_messages(sid, include_compacted=True)) == expected
        assert _texts(db.get_messages_as_conversation(sid)) == expected

        # A second compaction carries the nudge forward: it must stay put, not drift again.
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        db.archive_and_compact(sid, [
            {"role": "user", "content": "[CONTEXT COMPACTION] summary 2", "_compressed_summary": True},
            *history[3:],
        ])
        assert _texts(db.get_messages(sid, include_compacted=True)) == [
            ("user", "[CONTEXT COMPACTION] summary"),
            ("user", "question"),
            ("assistant", "answer"),
            ("user", "[CONTEXT COMPACTION] summary 2"),
            ("user", "[System: verify nudge]"),
            ("user", "follow-up"),
            ("assistant", "later answer"),
        ]

    def test_compaction_summary_precedes_carried_tail_on_reload(self, db):
        """A new handoff row must occupy the slot before tail copies that retain old display origins."""
        sid = "summary-before-tail"
        db.create_session(sid, source="desktop")
        db.append_messages_batch(sid, [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "follow-up"},
        ])
        history = db.get_messages_as_conversation(sid, include_row_ids=True)
        compacted = [{"role": "assistant", "content": "[CONTEXT COMPACTION] summary", "_compressed_summary": True}]
        # Compaction's protected tail can arrive out of insertion order after a repair; the minimum
        # inherited origin, not the first copied row, is the boundary that must be shifted.
        compacted.extend([history[2], history[0], history[1]])

        db.archive_and_compact(sid, compacted)

        assert _texts(db.get_messages(sid, include_compacted=True)) == [
            ("assistant", "[CONTEXT COMPACTION] summary"),
            ("user", "question"),
            ("assistant", "answer"),
            ("user", "follow-up"),
        ]

    def test_pre_compaction_turns_survive_in_the_resume_transcript(self, db):
        """The user's own first turn is still there after several compactions."""
        sid = _compact_in_place(db, "chat")

        _, display = get_resume_conversations(db, sid)

        assert ("user", "e0 user 0") in _texts(display)
        assert ("assistant", "e0 assistant 0") in _texts(display)

    def test_display_read_dedupes_carried_forward_tail(self, db):
        """Each logical message appears once, not once per compaction epoch."""
        sid = _compact_in_place(db, "chat", epochs=4, tail_count=2)

        _, display = get_resume_conversations(db, sid)
        seen = _texts(display)

        assert len(seen) == len(set(seen))


class TestModelProjectionStaysCompressed:
    def test_model_history_excludes_archived_rows(self, db):
        """Compaction must still do its job: the model gets the compressed set."""
        sid = _compact_in_place(db, "chat")

        model, display = get_resume_conversations(db, sid)

        assert len(model) < len(display)
        assert ("user", "e0 user 0") not in _texts(model)

    def test_model_history_matches_the_active_only_read(self, db):
        sid = _compact_in_place(db, "chat")

        model, _ = get_resume_conversations(db, sid)
        active_only = get_messages_as_conversation(db, sid, repair_alternation=True)

        assert _texts(model) == _texts(active_only)


class TestSoftDeletedRowsStayHidden:
    def test_rewound_rows_are_excluded_from_the_display_projections(self, db):
        """Undo/Rewind rows (active=0, compacted=0) are NOT display history."""
        sid = "chat"
        create_session(db, sid, source="desktop")
        append_message(db, sid, "user", "kept")
        append_message(db, sid, "assistant", "kept reply")
        append_message(db, sid, "user", "taken back")
        append_message(db, sid, "assistant", "taken back reply")

        rewind_target = next(
            m for m in reversed(get_messages(db, sid)) if m["role"] == "user"
        )
        rewind_to_message(db, sid, rewind_target["id"])

        _, display = get_resume_conversations(db, sid)
        warm = get_messages_as_conversation(
            db,
            sid, include_ancestors=True, include_compacted=True
        )

        for projection in (display, warm):
            contents = [c for _, c in _texts(projection)]
            assert "taken back" not in contents
            assert "kept" in contents


class TestAncestorPrefix:
    def test_prefix_includes_a_compacted_ancestor_s_archived_rows(self, db):
        """A compression ROTATION's parent still shows its pre-compaction turns."""
        parent, child = "parent", "child"
        create_session(db, parent, source="desktop")
        for i in range(3):
            append_message(db, parent, "user", f"P user {i}")
            append_message(db, parent, "assistant", f"P assistant {i}")
        archive_and_compact(db, parent, [{"role": "user", "content": "[parent summary]"}])
        # A real rotation stamps the parent end_reason='compression' (publish_compression_child).
        end_session(db, parent, "compression")

        create_session(db, child, source="desktop", parent_session_id=parent)
        append_message(db, child, "user", "C user 0")
        append_message(db, child, "assistant", "C assistant 0")

        prefix = get_ancestor_display_prefix(db, child)
        _, display = get_resume_conversations(db, child)

        assert ("user", "P user 0") in _texts(prefix)
        assert ("user", "P user 0") in _texts(display)
        # The child's own turns belong to the tip, never the ancestor prefix.
        assert ("user", "C user 0") not in _texts(prefix)

    def test_explicit_branch_has_no_ancestor_prefix(self, db):
        """A /branch copy owns its transcript; the live parent must not leak in."""
        sid = _compact_in_place(db, "chat")
        create_session(
            db,
            "branch",
            source="desktop",
            parent_session_id=sid,
            model_config={"_branched_from": sid},
        )
        append_message(db, "branch", "user", "branch turn")

        assert get_ancestor_display_prefix(db, "branch") == []

        _, display = get_resume_conversations(db, "branch")
        assert _texts(display) == [("user", "branch turn")]


class TestResumeGuardBoundsWhatResumeLoads:
    def test_guard_counts_the_rows_the_display_read_materializes(self, db):
        """The guard must not undercount: it bounds an in-memory materialization."""
        sid = _compact_in_place(db, "chat", epochs=4)

        _, display = get_resume_conversations(db, sid)

        assert _resume_count(db, sid) >= len(display)

    def test_guard_rejects_a_lineage_over_the_limit(self, db):
        from persistence.sqlite.conversation._store.core import SessionResumeTooLargeError

        sid = _compact_in_place(db, "chat", epochs=4)

        with pytest.raises(SessionResumeTooLargeError):
            assert_resume_safe(db, sid, max_messages=2)

    def test_tip_only_guard_still_bounds_only_the_live_tip(self, db):
        """The #4130 carve-out: a healthy compacted chat must stay resumable.

        A well-compressed conversation is exactly the shape compression is
        meant to produce. Counting its archive against a tip-sized budget is
        what stranded Bot Chats on "Waking up…"; ``tip_only`` callers never
        materialize the archive, so they keep the active-only bound.
        """
        sid = _compact_in_place(db, "chat", epochs=4)

        tip_count = _resume_count(db, sid, tip_only=True)

        assert tip_count < _resume_count(db, sid)
        assert assert_resume_safe(db, sid, max_messages=tip_count, tip_only=True)
