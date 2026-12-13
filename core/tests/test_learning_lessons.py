import json
import stat

import pytest

from k3code.learning import lessons
from k3code.learning.lessons import FinishedSession, LessonsError, LessonsLibrary
from learn_helpers import FakeCaller, FakeClock

SECRET = "sk-ant-api03-" + "A1b2C3d4" * 6  # vibe-guardian: ignore (fake token to test scrubbing)


def session(sid: str, at: float, *texts: str, **extra) -> FinishedSession:
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": t, **extra} for i, t in enumerate(texts)]
    return FinishedSession(sid, at, msgs)


def reflector(*answers):
    """Scripted reflector: each call pops the next answer (an Exception is raised); records the texts it saw."""
    seen: list[str] = []
    queue = list(answers)

    async def reflect(trajectory: str) -> list[str]:
        seen.append(trajectory)
        a = queue.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    reflect.seen = seen  # type: ignore[attr-defined]
    return reflect


def lib(tmp_path) -> LessonsLibrary:
    return LessonsLibrary(tmp_path, clock=FakeClock())


async def test_stream_is_reflected_in_finish_order(tmp_path):
    L = lib(tmp_path)
    # given out of order: the stream order is the finish time, not the arrival order
    L.ingest([session("b", 20.0, "second"), session("a", 10.0, "first")])
    r = reflector(["lesson a"], ["lesson b"])
    counts = await L.reflect_pending(r)
    assert counts == {"reflected": 2, "failed": 0}
    assert [t.split(": ")[1] for t in r.seen] == ["first", "second"]


async def test_ingest_twice_does_not_reset_a_reflected_session(tmp_path):
    L = lib(tmp_path)
    s = session("a", 1.0, "hello")
    assert L.ingest([s]) == 1
    await L.reflect_pending(reflector(["one"]))
    assert L.ingest([s]) == 0
    assert L.status("a") == "reflected"
    assert await L.reflect_pending(reflector()) == {"reflected": 0, "failed": 0}


async def test_reflector_sees_only_role_and_text_never_scores(tmp_path):
    L = lib(tmp_path)
    L.ingest(
        [
            session(
                "a",
                1.0,
                "fix the parser",
                "done, parser fixed",
                score=0.93,
                reward=1,
                expected_result="PASSWORD_EXPECTED_OUT",
            )
        ]
    )
    r = reflector(["x"])
    await L.reflect_pending(r)
    seen = r.seen[0]
    assert "fix the parser" in seen and "parser fixed" in seen
    for leak in ("0.93", "reward", "expected", "PASSWORD_EXPECTED_OUT"):
        assert leak not in seen
    # nor is it kept on disk
    stored = json.dumps([p.read_text() for p in (tmp_path / "learning" / "lessons").rglob("*.json")])
    assert "PASSWORD_EXPECTED_OUT" not in stored


async def test_failed_reflection_is_retried_without_the_session(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "do the thing", "did it"), session("b", 2.0, "other")])
    counts = await L.reflect_pending(reflector(RuntimeError("model down"), ["lesson b"]))
    assert counts == {"reflected": 1, "failed": 1}  # a failure does not stop the stream
    assert L.status("a") == "failed" and L.status("b") == "reflected"
    # a plain pass leaves the failed one alone
    assert await L.reflect_pending(reflector()) == {"reflected": 0, "failed": 0}
    r = reflector(["lesson a"])
    assert await L.reflect_pending(r, retry_failed=True) == {"reflected": 1, "failed": 0}
    assert "do the thing" in r.seen[0]  # the stored trajectory, the session source was not asked again
    rec = next(x for x in L.records() if x["session_id"] == "a")
    assert rec["attempts"] == 2 and rec["error"] == "" and rec["lessons"] == ["lesson a"]


async def test_failed_record_keeps_trajectory_and_scrubbed_error(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "work")])
    await L.reflect_pending(reflector(RuntimeError(f"bad key {SECRET}")))
    rec = L.records()[0]
    assert rec["status"] == "failed" and "work" in rec["trajectory"]
    assert SECRET not in rec["error"] and "RuntimeError" in rec["error"]


async def test_non_list_answer_fails_the_session(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "work")])
    assert (await L.reflect_pending(reflector("not a list")))["failed"] == 1  # type: ignore[arg-type]


async def test_secrets_are_scrubbed_on_disk_and_in_lessons(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, f"use key {SECRET} for the api")])
    assert SECRET not in L.records()[0]["trajectory"]
    await L.reflect_pending(reflector([f"the key {SECRET} works", "second\nline"]))
    v = L.publish()
    blob = "".join(p.read_text() for p in (tmp_path / "learning" / "lessons").rglob("*.json"))
    assert SECRET not in blob
    assert all("\n" not in e["text"] for e in L.load_version(v)["lessons"])


async def test_reflected_session_drops_its_trajectory(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "private chatter")])
    await L.reflect_pending(reflector(["kept"]))
    assert L.records()[0]["trajectory"] == ""


async def test_files_are_private(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "x")])
    await L.reflect_pending(reflector(["l"]))
    L.promote(L.publish())
    root = tmp_path / "learning" / "lessons"
    files = [p for p in root.rglob("*") if p.is_file()]
    assert len(files) >= 3
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in [root, *(d for d in root.rglob("*") if d.is_dir())])
    assert not list(root.rglob("*.tmp"))  # atomic writes leave no temp file


async def test_publish_does_not_promote_and_versions_are_immutable(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "x"), session("b", 2.0, "y")])
    await L.reflect_pending(reflector(["Use pnpm"], ["use PNPM."]))
    v1 = L.publish()
    assert v1 == 1 and L.active_version() is None and L.active_lessons() == []
    assert L.load_version(1)["lessons"] == [{"text": "Use pnpm", "evidence": 2}]  # agreement counted once
    before = (tmp_path / "learning" / "lessons" / "versions" / "v0001.json").read_text()
    L.ingest([session("c", 3.0, "z")])
    await L.reflect_pending(reflector(["Run tests first"]))
    assert L.publish() == 2
    assert (tmp_path / "learning" / "lessons" / "versions" / "v0001.json").read_text() == before
    assert L.active_lessons() == []  # still nothing promoted


def test_publish_with_nothing_reflected_is_refused(tmp_path):
    with pytest.raises(LessonsError):
        lib(tmp_path).publish()


async def test_promote_then_rollback_walks_back_one_version(tmp_path):
    L = lib(tmp_path)
    for i, text in enumerate(["one", "two", "three"], 1):
        L.ingest([session(f"s{i}", float(i), "t")])
        await L.reflect_pending(reflector([text]))
        L.publish()
    L.promote(1)
    L.promote(2)
    assert L.active_version() == 2
    assert "two" in L.active_lessons()
    L.promote(2)  # promoting the active version again must not make it its own predecessor
    assert L.rollback() == 1 and L.active_lessons() == ["one"]
    with pytest.raises(LessonsError):
        L.rollback()
    L.promote(3)
    assert L.active_version() == 3 and L.rollback() == 1


async def test_promote_unknown_version_changes_nothing(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "t")])
    await L.reflect_pending(reflector(["x"]))
    L.promote(L.publish())
    with pytest.raises(LessonsError):
        L.promote(9)
    assert L.active_version() == 1


async def test_active_survives_a_new_instance_and_a_corrupt_active_file(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "t")])
    await L.reflect_pending(reflector(["keep me"]))
    L.promote(L.publish())
    assert LessonsLibrary(tmp_path).active_lessons() == ["keep me"]
    (tmp_path / "learning" / "lessons" / "active.json").write_text("{not json")
    assert LessonsLibrary(tmp_path).active_lessons() == []


async def test_caller_reflector_parses_and_fails_on_garbage(tmp_path):
    L = lib(tmp_path)
    L.ingest([session("a", 1.0, "t1"), session("b", 2.0, "t2")])
    caller = FakeCaller('noise ["Prefer small diffs", "Run ruff"] tail', "no json here")
    assert await L.reflect_pending(lessons.caller_reflector(caller)) == {"reflected": 1, "failed": 1}
    assert L.status("a") == "reflected" and L.status("b") == "failed"
    # the model saw the trajectory and the system prompt only
    assert len(caller.calls) == 2 and caller.calls[0][1].content.endswith("t1")


async def test_distill_stream_takes_a_generator_and_keeps_what_arrived(tmp_path):
    L = lib(tmp_path)

    def stream():
        yield session("a", 1.0, "ok")
        raise OSError("source broke")

    with pytest.raises(OSError):
        await L.distill_stream(stream(), reflector())
    assert L.status("a") == "pending"
    assert await L.distill_stream([], reflector(["got it"])) == {"reflected": 1, "failed": 0}
