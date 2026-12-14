import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";

import { renderSync } from "@k3code/ink";
import React from "react";
import stripAnsi from "strip-ansi";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FloatBox } from "../components/appChrome.js";
import { contextWindowError } from "../components/providerEditForm.js";
import { ProviderPicker } from "../components/providerPicker.js";
import type { GatewayClient } from "../gatewayClient.js";
import { DEFAULT_THEME } from "../theme.js";

import { type WaitForOptions, waitFor as waitForWithin } from "./waitFor.js";

function waitFor<T>(check: () => T | Promise<T>, options: WaitForOptions = {}) {
  return waitForWithin(check, { timeout: 20_000, ...options });
}

// The /provider popup's edit form (`e` on a provider row, or `/provider edit <name>`), with a gateway fake.

class FakeInput extends EventEmitter {
  chunks: string[] = [];
  isRaw = false;
  isTTY = true;
  readableLength = 0;

  read() {
    const next = this.chunks.shift() ?? null;
    this.readableLength = this.chunks.length;

    return next;
  }

  ref = vi.fn();

  send(...chunks: string[]) {
    this.chunks.push(...chunks);
    this.readableLength = this.chunks.length;
    this.emit("readable");
  }

  setEncoding = vi.fn();

  setRawMode = vi.fn((enabled: boolean) => {
    this.isRaw = enabled;
  });

  unref = vi.fn();
}

const settle = (ms = 40) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * The screen that just painted attaches its input handler in an effect a moment later; a key sent in between is read
 * by the app and dropped. Let several event-loop turns pass so the effects have run (order, not wall time, is what
 * matters, so this holds on a loaded machine too).
 */
async function inputReady() {
  for (let i = 0; i < 5; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }

  await settle(30);
}

const DOWN = "\u001b[B";
const ENTER = "\r";
const CTRL_U = "\u0015";
const CTRL_D = "\u0004";
const CTRL_O = "\u000f";
const CTRL_R = "\u0012";
const SPACE = " ";

const PROVIDERS = [
  {
    authenticated: true,
    is_current: true,
    kind: "openai",
    name: "main",
    slug: "main",
  },
  {
    auth_type: "none",
    authenticated: true,
    kind: "claude-cli",
    name: "cli",
    slug: "cli",
  },
];

const GET = {
  base_url: "https://api.example.com/v1",
  context_windows: { m1: null, m2: 8192, m3: null },
  kind: "openai",
  models: { cheap: ["m2", "m3"], default: "m1" },
  name: "main",
};

type Params = Record<string, unknown>;

function mount(
  opts: {
    edit?: string;
    get?: Record<string, unknown>;
    /** Answers for the methods the form adds (provider.models, provider.key, model.save_key). */
    handle?: (method: string, params: Params) => Promise<unknown> | undefined;
    onEdit?: (p: Params) => Promise<unknown>;
  } = {},
) {
  const stdin = new FakeInput();
  const stdout = new PassThrough();
  let output = "";

  Object.assign(stdout, { columns: 100, isTTY: false, rows: 30 });
  stdout.on("data", (chunk) => {
    output += String(chunk);
  });

  const request = vi.fn((method: string, params: Params = {}) => {
    switch (method) {
      case "model.options":
        return Promise.resolve({ providers: PROVIDERS });

      case "provider.get":
        return Promise.resolve(opts.get ?? GET);

      case "provider.edit":
        return opts.onEdit
          ? opts.onEdit(params)
          : Promise.resolve({ backup: "/tmp/cfg.bak", provider: {} });

      default:
        return (
          opts.handle?.(method, params) ??
          Promise.reject(new Error(`unexpected ${method}`))
        );
    }
  });
  const onNotice = vi.fn<(text: string) => void>();
  const instance = renderSync(
    <FloatBox color={DEFAULT_THEME.color.border}>
      <ProviderPicker
        edit={opts.edit}
        gw={{ request } as unknown as GatewayClient}
        onCancel={vi.fn()}
        onNotice={onNotice}
        onSelect={vi.fn()}
        sessionId="sid-1"
        t={DEFAULT_THEME}
      />
    </FloatBox>,
    {
      patchConsole: false,
      stderr: new PassThrough() as unknown as NodeJS.WriteStream,
      stdin: stdin as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream,
    },
  );
  const last = () => {
    const text = stripAnsi(output);

    return text.slice(text.lastIndexOf("╔"), text.lastIndexOf("╝") + 1);
  };
  const calls = (method: string) =>
    request.mock.calls.filter(([m]) => m === method).map(([, p]) => p ?? {});
  const press = async (chunk: string, expectText?: string) => {
    await inputReady();
    stdin.send(chunk);

    if (expectText) {
      await waitFor(() => expect(last()).toContain(expectText));
    } else {
      await settle();
    }
  };

  return {
    calls,
    last,
    onNotice,
    press,
    stop: () => {
      instance.unmount();
      instance.cleanup();
    },
  };
}

let ui: ReturnType<typeof mount> | undefined;

afterEach(() => {
  ui?.stop();
  ui = undefined;
});

/** Open the form on `main` and wait for its rows (fields: name, URL, cheap, default, m2, m3, m1). */
async function openForm(opts: Parameters<typeof mount>[0] = {}) {
  ui = mount({ edit: "main", ...opts });
  await waitFor(() => expect(ui?.last()).toContain("m2: 8192"));

  return ui;
}

describe("contextWindowError", () => {
  it("takes empty or a whole number from 1024 to 10,000,000", () => {
    expect(
      ["", " ", "1024", "10000000", "32768"].map(contextWindowError),
    ).toEqual(["", "", "", "", ""]);
    expect(
      ["1023", "10000001", "8k", "1.5e4", "-2048"].every((v) =>
        contextWindowError(v),
      ),
    ).toBe(true);
  });
});

describe("ProviderEditForm", { timeout: 60_000 }, () => {
  it("loads the block's models and context windows through provider.get", async () => {
    const f = await openForm();

    expect(f.calls("provider.get")).toEqual([{ name: "main" }]);
    expect(f.last()).toContain("Edit provider main (openai)");
    expect(f.last()).toContain("base URL: https://api.example.com/v1");
    expect(f.last()).toContain("default: m1");
    expect(f.last()).toContain("cheap: m2, m3");
  });

  it("saves the models in full and only the changed windows (a cleared one as null)", async () => {
    const f = await openForm();

    for (let i = 0; i < 4; i++) {
      await f.press(DOWN);
    }

    await f.press(CTRL_U, "m2: ▏");
    await f.press(DOWN);
    await f.press(DOWN);
    await f.press("32768", "m1: 32768");
    await f.press(ENTER);
    await waitFor(() => expect(f.calls("provider.edit")).toHaveLength(1));
    expect(f.calls("provider.edit")[0]).toEqual({
      context_windows: { m1: 32768, m2: null },
      models: { cheap: ["m2", "m3"], default: "m1" },
      name: "main",
    });
    await waitFor(() =>
      expect(f.onNotice).toHaveBeenCalledWith(
        "edited provider main · backup: /tmp/cfg.bak",
      ),
    );
    await waitFor(() => expect(f.last()).toContain("e edit"));
  });

  it("blocks the save on a window outside 1024..10,000,000, with the error inline", async () => {
    const f = await openForm();

    for (let i = 0; i < 5; i++) {
      await f.press(DOWN);
    }

    await f.press("12", "m3: 12▏  a whole number from 1024 to 10000000");
    await f.press(ENTER, "error: m3: a whole number from 1024 to 10000000");
    expect(f.calls("provider.edit")).toEqual([]);
  });

  it("removes the focused model key with Ctrl+D and sends one id as a string", async () => {
    const f = await openForm();

    await f.press(DOWN);
    await f.press(DOWN);
    await f.press(CTRL_D);
    await waitFor(() => expect(f.last()).not.toContain("cheap:"));
    expect(f.last()).not.toContain("m3:");
    await f.press(ENTER);
    await waitFor(() => expect(f.calls("provider.edit")).toHaveLength(1));
    expect(f.calls("provider.edit")[0]).toEqual({
      models: { default: "m1" },
      name: "main",
    });
  });

  it("sends a changed base URL and shows an RPC error inline", async () => {
    const f = await openForm({
      onEdit: () => Promise.reject(new Error("model id m9 is not served")),
    });

    await f.press(DOWN);
    await f.press(CTRL_U);
    await f.press(
      "http://localhost:8000/v1",
      "base URL: http://localhost:8000/v1",
    );
    await f.press(ENTER, "error: model id m9 is not served");
    expect(f.calls("provider.edit")[0]).toMatchObject({
      base_url: "http://localhost:8000/v1",
    });
    expect(f.onNotice).not.toHaveBeenCalled();
  });
});

const KEYED = {
  ...GET,
  key_env: "MAIN_KEY",
  key_preview: "sk-\u2026wxyz",
  key_set: true,
  takes_key: true,
};

const SECRET = ["sk", "live", "0123456789abcdefwxyz"].join("-"); // built at run time: no key-like literal

describe(
  "ProviderEditForm name, key and model checklist",
  { timeout: 60_000 },
  () => {
    it("renames the block with new_name and reopens the list on the new name", async () => {
      const f = await openForm({
        onEdit: () =>
          Promise.resolve({ backup: "", provider: { name: "renamed" } }),
      });

      await f.press(CTRL_U, "name: ▏");
      await f.press("renamed", "name: renamed▏");
      await f.press(ENTER);
      await waitFor(() => expect(f.calls("provider.edit")).toHaveLength(1));
      expect(f.calls("provider.edit")[0]).toMatchObject({
        name: "main",
        new_name: "renamed",
      });
    });

    it("refuses a bad name without calling the gateway", async () => {
      const f = await openForm();

      await f.press(CTRL_U);
      await f.press("two words", "name: two words▏");
      await f.press(ENTER, "error: name: a letter first");
      expect(f.calls("provider.edit")).toEqual([]);
    });

    it("shows the key masked, reveals it with ^r, and saves a new one before the edit", async () => {
      const order: string[] = [];
      const f = await openForm({
        get: KEYED,
        handle: (method) => {
          order.push(method);

          if (method === "provider.key") {
            return Promise.resolve({ api_key: SECRET, name: "main" });
          }

          return method === "model.save_key"
            ? Promise.resolve({ provider: {} })
            : undefined;
        },
        onEdit: () => {
          order.push("provider.edit");

          return Promise.resolve({ backup: "", provider: { name: "main" } });
        },
      });

      expect(f.last()).toContain("API key: sk-\u2026wxyz");
      expect(f.last()).toContain("MAIN_KEY");
      expect(f.last()).not.toContain(SECRET);
      await f.press(DOWN);
      await f.press(DOWN);
      await f.press(CTRL_R, SECRET);
      expect(f.calls("provider.key")).toEqual([{ name: "main" }]);
      await f.press(CTRL_R, "sk-\u2026wxyz"); // hidden again
      await f.press("newkey-123", "\u2022".repeat(10));
      expect(f.last()).not.toContain("newkey-123");
      await f.press(ENTER);
      await waitFor(() => expect(f.calls("provider.edit")).toHaveLength(1));
      expect(f.calls("model.save_key")).toEqual([
        { api_key: "newkey-123", slug: "main" },
      ]);
      expect(order.indexOf("model.save_key")).toBeLessThan(
        order.indexOf("provider.edit"),
      );
    });

    it("refuses a key with a blank and a key the gateway rejects leaves the block unedited", async () => {
      const f = await openForm({
        get: KEYED,
        handle: (method) =>
          method === "model.save_key"
            ? Promise.reject(
                new Error("MAIN_KEY is also the key variable of other"),
              )
            : undefined,
      });

      await f.press(DOWN);
      await f.press(DOWN);
      await f.press("has space");
      await f.press(
        ENTER,
        "error: API key: that does not look like an API key",
      );
      await f.press(CTRL_U);
      await f.press("okkey123");
      await f.press(ENTER, "error: MAIN_KEY is also the key variable of other");
      expect(f.calls("provider.edit")).toEqual([]);
    });

    it("has no key row for a block that takes none", async () => {
      const f = await openForm({ get: { ...GET, takes_key: false } });

      expect(f.last()).not.toContain("API key");
    });

    it("picks models from the endpoint's list and marks the default", async () => {
      const f = await openForm({
        handle: (method) =>
          method === "provider.models"
            ? Promise.resolve({
                detail: "HTTP 200, 4 models",
                models: ["m9", "m1", "m8"],
                ok: true,
              })
            : undefined,
      });

      await f.press(CTRL_O, "Models of main: 3 shown of 5");
      expect(f.calls("provider.models")).toEqual([{ name: "main" }]);
      expect(f.last()).toContain("[x] m1  (default)");
      expect(f.last()).toContain("[ ] m9");
      await f.press(DOWN);
      await f.press(DOWN);
      await f.press(DOWN); // m9
      await f.press(SPACE, "[x] m9");
      await f.press(CTRL_D, "[x] m9  (default)");
      await f.press(ENTER, "Edit provider main"); // keep the pick
      await f.press(ENTER);
      await waitFor(() => expect(f.calls("provider.edit")).toHaveLength(1));
      expect(f.calls("provider.edit")[0]).toMatchObject({
        models: { cheap: ["m2", "m3"], default: ["m9", "m1"], m9: "m9" },
      });
    });

    it("still lists the configured models when the endpoint cannot be listed", async () => {
      const f = await openForm({
        handle: (method) =>
          method === "provider.models"
            ? Promise.resolve({
                detail: "HTTP 401",
                hint: "the endpoint rejected the key",
                models: [],
                ok: false,
              })
            : undefined,
      });

      await f.press(CTRL_O, "could not list the endpoint (HTTP 401)");
      expect(f.last()).toContain("the endpoint rejected the key");
      expect(f.last()).toContain("[x] m1  (default)");
      await f.press("\u001b", "Edit provider main"); // Esc: back without a change
      expect(f.calls("provider.edit")).toEqual([]);
    });
  },
);

describe("ProviderPicker e", { timeout: 60_000 }, () => {
  it("opens the edit form on a provider row", async () => {
    ui = mount();
    await waitFor(() => expect(ui?.last()).toContain("e edit"));
    await ui.press("e", "Edit provider main");
    await waitFor(() =>
      expect(ui?.calls("provider.get")).toEqual([{ name: "main" }]),
    );
  });

  it("offers no edit form for claude-cli or the add row", async () => {
    ui = mount();
    await waitFor(() => expect(ui?.last()).toContain("e edit"));
    await ui.press(DOWN);
    await ui.press("e");
    await ui.press(DOWN);
    await ui.press("e");
    await settle(100);
    expect(ui.last()).not.toContain("Edit provider");
    expect(ui.calls("provider.get")).toEqual([]);
  });
});
