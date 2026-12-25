"""``ask_user_question`` for ``k3code acp``: the questions are one ACP form elicitation (``elicitation/create``).

Every question ``qN`` is a property of the form, a string with ``oneOf`` or, for a multi-select one, an array of
``anyOf`` items, followed by ``qN_custom`` for a typed answer. The form has no place for the option descriptions the
client may want to show, so the questions as the TUI gets them (:func:`k3code.ask_user.parse_questions`) travel in
``_meta["k3code/questions"]``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from k3code.ask_user import TOOL_SPEC, decode_answers, not_shown, parse_questions, timed_out

if TYPE_CHECKING:
    from k3code.acp import AcpServer, Session

META_KEY = "k3code/questions"
NO_FORMS = (
    "This client cannot show questions (it declared no form elicitation). Do not call this tool again in this "
    "session: ask in plain text at the end of your reply, or pick the safest, most reversible option yourself, say "
    "which one you chose, and continue."
)


def form_params(session_id: str, questions: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``elicitation/create`` params for ``questions`` (wire form)."""
    properties: dict[str, Any] = {}
    for q in questions:
        options = [{"const": label, "title": label} for label in q["choices"]]
        kind = {"type": "array"} if q["multi_select"] else {"type": "string"}
        choices = {"items": {"anyOf": options}} if q["multi_select"] else {"oneOf": options}
        properties[q["qid"]] = {**kind, "title": q["header"], "description": q["question"], **choices}
        properties[f"{q['qid']}_custom"] = {"type": "string", "title": "Other"}
    return {
        "sessionId": session_id,
        "mode": "form",
        "message": questions[0]["question"] if len(questions) == 1 else f"{len(questions)} questions",
        "requestedSchema": {"type": "object", "properties": properties, "required": []},
        "_meta": {META_KEY: questions},
    }


def form_answers(questions: list[dict[str, Any]], response: Any) -> dict[str, Any]:
    """The client's response as the clarify result :func:`decode_answers` reads; ``{}``, a dismissal, unless the user
    accepted the form. A value of another type than the form asked for counts as no answer."""
    content = response.get("content") if isinstance(response, dict) and response.get("action") == "accept" else None
    if not isinstance(content, dict):
        return {}
    answers: dict[str, str] = {}
    for q in questions:
        picked, typed = content.get(q["qid"]), content.get(f"{q['qid']}_custom")
        typed = typed.strip() if isinstance(typed, str) else ""
        if q["multi_select"]:
            labels = [p for p in picked if isinstance(p, str)] if isinstance(picked, list) else []
            answers[q["qid"]] = json.dumps(labels + ([typed] if typed and typed not in labels else []))
        elif typed or isinstance(picked, str):
            answers[q["qid"]] = typed or picked
    return {"answers": answers}


def register(tools: Any, server: AcpServer, session: Session) -> None:
    """Add ``ask_user_question`` to an ACP turn's registry (``tools``), whatever the client can do: the tools array is
    the same for every client, and one that cannot show a form is an error of the call."""

    async def handler(args: dict[str, Any], **_: Any) -> dict[str, Any]:
        from k3code.acp import RpcError  # acp imports this module

        if not server.form_elicitation:
            return {"error": NO_FORMS}
        questions = parse_questions(args)
        if isinstance(questions, str):
            return {"error": questions}
        try:
            response = await server.elicit(form_params(session.id, questions))
        except TimeoutError:
            return timed_out(server.answer_timeout_s)
        except RpcError as exc:
            return not_shown(exc)
        return decode_answers(questions, form_answers(questions, response))

    tools.register(TOOL_SPEC, handler)
