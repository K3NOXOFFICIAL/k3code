import { describe, expect, it } from "vitest";

import { pauseRowRequest, stopRowRequest } from "../app/useMainApp.js";

describe("stopRowRequest (x in the agent view)", () => {
  it("holds a session, so a k3task keeper or a job does not send it on", () => {
    expect(stopRowRequest({ id: "bg-1", kind: "session" }, "sid-1")).toEqual([
      "session.interrupt",
      { hold: true, session_id: "bg-1" },
    ]);
  });

  it("interrupts a sub-agent through its parent session", () => {
    expect(stopRowRequest({ id: "a1", kind: "agent" }, "sid-1")).toEqual([
      "subagent.interrupt",
      { session_id: "sid-1", subagent_id: "a1" },
    ]);
  });
});

describe("pauseRowRequest (p in the agent view)", () => {
  it("pauses a k3task and resumes a paused one", () => {
    expect(pauseRowRequest({ id: "bg-1" })).toEqual([
      "session.pause",
      { paused: true, session_id: "bg-1" },
    ]);
    expect(pauseRowRequest({ id: "bg-1", taskPaused: true })).toEqual([
      "session.pause",
      { paused: false, session_id: "bg-1" },
    ]);
  });
});
