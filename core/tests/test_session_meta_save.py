"""``SessionStore.save_meta``: the goal manager's writes touch only the meta column, never the transcript."""

from __future__ import annotations

from k3code.gateway.sessions import SessionStore


def test_save_meta_leaves_the_transcript_alone(tmp_path):
    store = SessionStore(tmp_path / "sessions.db")
    try:
        sess = store.create(model="m", cwd=str(tmp_path))
        sess.messages = [{"role": "user", "content": "hello"}]
        store.save(sess)
        store.save_meta(sess.session_id, {"goal": {"goal": "x"}})
        after = store.get(sess.session_id)
        assert after.messages == [{"role": "user", "content": "hello"}]
        assert after.meta["goal"] == {"goal": "x"}
        assert store.save_generation(sess.session_id) == 2  # save + save_meta: a queued snapshot re-saves
        store.save_meta("no-such-session", {"a": 1})  # a missing row stays missing
    finally:
        store.close()
