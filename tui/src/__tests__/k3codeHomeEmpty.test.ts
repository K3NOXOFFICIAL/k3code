import { homedir } from "node:os";
import { join } from "node:path";

import { afterEach, describe, expect, it } from "vitest";

import { home } from "../lib/history.js";
import { bootFilePath } from "../lib/themeBoot.js";

const saved = process.env.K3CODE_HOME;

afterEach(() => {
  if (saved === undefined) {
    delete process.env.K3CODE_HOME;
  } else {
    process.env.K3CODE_HOME = saved;
  }
});

describe("an empty K3CODE_HOME means the default home, not the current directory", () => {
  it.each(["", "   "])("history and the theme cache ignore %j", (value) => {
    process.env.K3CODE_HOME = value;
    expect(home()).toBe(join(homedir(), ".k3code"));
    expect(bootFilePath()).toBe(
      join(homedir(), ".k3code", "tui-theme-boot.json"),
    );
  });

  it("a set home is used as given", () => {
    process.env.K3CODE_HOME = "/tmp/k3home-test";
    expect(home()).toBe("/tmp/k3home-test");
    expect(bootFilePath()).toBe("/tmp/k3home-test/tui-theme-boot.json");
  });

  it("an unset home is the default", () => {
    delete process.env.K3CODE_HOME;
    expect(home()).toBe(join(homedir(), ".k3code"));
  });
});
