"""/permissions add/remove: the shared set_rule/remove_rule helpers and the slash path that uses them."""

from __future__ import annotations

from k3code import trust
from m1cmd_helpers import cmd, make_server, new_session


async def test_slash_rm_keeps_a_trusted_project_trusted(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch)
    sid = await new_session(server, tmp_path)
    await cmd(server, "/permissions allow bash ls * --project", sid)
    await cmd(server, "/permissions allow bash pwd --project", sid)
    assert trust.decision(tmp_path) == trust.TRUSTED  # k3code created the file: trusted at once

    res = await cmd(server, "/permissions rm p1", sid)
    assert res["output"].startswith("Removed p1 from ")
    assert trust.decision(tmp_path) == trust.TRUSTED  # k3code's own edit must not drop the trust
    await server.close()
