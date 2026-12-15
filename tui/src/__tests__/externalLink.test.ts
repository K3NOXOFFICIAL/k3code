import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  __resetLinkTitleCache,
  fetchLinkTitle,
  hostPathLabel,
  isTitleFetchable,
  normalizeExternalUrl,
  urlSlugTitleLabel,
} from "../lib/externalLink.js";

const lookupMock = vi.hoisted(() => vi.fn());
vi.mock("node:dns/promises", () => ({ lookup: lookupMock }));

const PUBLIC = [{ address: "93.184.216.34", family: 4 }];

beforeEach(() => {
  lookupMock.mockReset();
  lookupMock.mockResolvedValue(PUBLIC);
});

afterEach(() => {
  __resetLinkTitleCache();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("external link helpers", () => {
  it("formats URL fallbacks as host + path", () => {
    expect(
      hostPathLabel(
        "https://www.getyourguide.com/culebra-island-l145468/from-fajardo-full-day-cordillera-islands-catamaran-tour-t19894/",
      ),
    ).toBe(
      "getyourguide.com/culebra-island-l145468/from-fajardo-full-day-cordillera-islands-catamaran-tour-t19894",
    );
  });

  it("derives readable title fallbacks from URL slugs", () => {
    expect(
      urlSlugTitleLabel(
        "https://www.getyourguide.com/fajardo-l882/from-fajardo-icacos-island-full-day-catamaran-trip-t19891/",
      ),
    ).toBe("From Fajardo Icacos Island Full Day Catamaran Trip");
  });

  it("keeps x.com status fallbacks link-like instead of generic Status labels", () => {
    expect(
      urlSlugTitleLabel("https://x.com/grok/status/2056065022749479209"),
    ).toBe("x.com/grok/status/2056065022749479209");
  });

  it("normalizes scheme-less links", () => {
    expect(
      normalizeExternalUrl(" expedia.com/things-to-do/puerto-rico-el-yunque "),
    ).toBe("https://expedia.com/things-to-do/puerto-rico-el-yunque");
  });

  it("filters out local/non-http targets for title fetches", () => {
    expect(isTitleFetchable("https://www.expedia.com/things-to-do/foo")).toBe(
      true,
    );
    expect(isTitleFetchable("http://localhost:5174")).toBe(false);
    expect(isTitleFetchable("file:///tmp/demo.html")).toBe(false);
    expect(isTitleFetchable("mailto:hello@example.com")).toBe(false);
  });

  it("blocks private, link-local, and intranet hosts", () => {
    expect(isTitleFetchable("http://10.0.0.12/path")).toBe(false);
    expect(isTitleFetchable("http://172.22.5.4/path")).toBe(false);
    expect(isTitleFetchable("http://192.168.1.22/path")).toBe(false);
    expect(isTitleFetchable("http://169.254.169.254/latest/meta-data")).toBe(
      false,
    );
    expect(isTitleFetchable("http://[fd00::1]/")).toBe(false);
    expect(isTitleFetchable("http://[fe80::1]/")).toBe(false);
    expect(isTitleFetchable("http://printer.local/status")).toBe(false);
    expect(isTitleFetchable("http://intranet/status")).toBe(false);
    expect(isTitleFetchable("https://8.8.8.8/status")).toBe(true);
  });

  it("deduplicates in-flight title fetches and caches results", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        "<html><head><title>El Yunque Tour Water Slide, Rope Swing & Pickup</title></head></html>",
        {
          headers: { "content-type": "text/html; charset=utf-8" },
          status: 200,
        },
      ),
    );

    vi.stubGlobal("fetch", fetchMock);

    const url =
      "https://www.expedia.com/things-to-do/puerto-rico-el-yunque-rainforest-adventure.a46272756.activity-details";

    const [first, second] = await Promise.all([
      fetchLinkTitle(url),
      fetchLinkTitle(url),
    ]);

    expect(first).toBe("El Yunque Tour Water Slide, Rope Swing & Pickup");
    expect(second).toBe("El Yunque Tour Water Slide, Rope Swing & Pickup");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    const third = await fetchLinkTitle(url);

    expect(third).toBe("El Yunque Tour Water Slide, Rope Swing & Pickup");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("shares cache across protocol/www URL variants", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        "<html><head><title>Shared Canonical Title</title></head></html>",
        {
          headers: { "content-type": "text/html" },
          status: 200,
        },
      ),
    );

    vi.stubGlobal("fetch", fetchMock);

    const first =
      "https://www.getyourguide.com/san-juan-puerto-rico-l355/sunset-tours-tc306/";
    const second =
      "http://getyourguide.com/san-juan-puerto-rico-l355/sunset-tours-tc306/";

    const [a, b] = await Promise.all([
      fetchLinkTitle(first),
      fetchLinkTitle(second),
    ]);

    expect(a).toBe("Shared Canonical Title");
    expect(b).toBe("Shared Canonical Title");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("ignores error-like fetched titles", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        "<html><head><title>Just a moment...</title></head></html>",
        {
          headers: { "content-type": "text/html" },
          status: 200,
        },
      ),
    );

    vi.stubGlobal("fetch", fetchMock);

    const url =
      "https://www.getyourguide.com/culebra-island-l145468/from-fajardo-full-day-cordillera-islands-catamaran-tour-t19894/";

    await expect(fetchLinkTitle(url)).resolves.toBe("");
  });

  it("decodes HTML entities in fetched titles", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        "<html><head><title>AT&amp;T &#39;Deals&#39;</title></head></html>",
        {
          headers: { "content-type": "text/html" },
          status: 200,
        },
      ),
    );

    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/offers")).resolves.toBe(
      "AT&T 'Deals'",
    );
  });

  it("skips network fetch for non-fetchable targets", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("http://localhost:3000/path")).resolves.toBe(
      "",
    );
    await expect(fetchLinkTitle("mailto:hello@example.com")).resolves.toBe("");
    await expect(fetchLinkTitle("file:///tmp/demo.html")).resolves.toBe("");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("treats IPv4-mapped IPv6 hex literals as private", () => {
    expect(isTitleFetchable("http://[::ffff:127.0.0.1]/")).toBe(false);
    expect(isTitleFetchable("http://[::ffff:a9fe:a9fe]/")).toBe(false);
  });

  it("does not follow a redirect to a private host", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(null, {
        status: 302,
        headers: { location: "http://127.0.0.1/" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/a")).resolves.toBe("");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]![1].redirect).toBe("manual");
  });

  it("follows a public redirect and reads the title", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(null, { status: 301, headers: { location: "/final" } }),
      )
      .mockResolvedValueOnce(
        new Response("<html><head><title>Final</title></head></html>", {
          headers: { "content-type": "text/html" },
          status: 200,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/a")).resolves.toBe(
      "Final",
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1]![0]).toBe("https://example.com/final");
  });

  it.each([
    ["private", [{ address: "127.0.0.1", family: 4 }]],
    [
      "mixed",
      [
        { address: "93.184.216.34", family: 4 },
        { address: "10.0.0.5", family: 4 },
      ],
    ],
    ["mapped", [{ address: "::ffff:127.0.0.1", family: 6 }]],
    ["empty", []],
  ])("rejects a name resolving to %s addresses", async (_n, answer) => {
    lookupMock.mockResolvedValue(answer);
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://127.0.0.1.nip.io/")).resolves.toBe("");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a name whose lookup fails", async () => {
    lookupMock.mockRejectedValue(new Error("ENOTFOUND"));
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/")).resolves.toBe("");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a redirect whose target resolves to a private address", async () => {
    lookupMock.mockImplementation(async (host: string) =>
      host === "example.com"
        ? PUBLIC
        : [{ address: "169.254.169.254", family: 4 }],
    );
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(null, {
        status: 302,
        headers: { location: "https://metadata.example.org/" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/a")).resolves.toBe("");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("stops after 5 redirects", async () => {
    const fetchMock = vi.fn().mockImplementation(
      async () =>
        new Response(null, {
          status: 302,
          headers: { location: "https://example.com/next" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchLinkTitle("https://example.com/a")).resolves.toBe("");
    expect(fetchMock.mock.calls.length).toBeLessThanOrEqual(6);
  });
});
