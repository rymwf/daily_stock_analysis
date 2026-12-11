import assert from "node:assert/strict";
import test from "node:test";
import worker from "./worker.mjs";

const event = { scheduledTime: Date.parse("2026-12-14T08:16:00Z") };
const env = { TARGET_REPO: "owner/stocks", TARGET_REF: "main", GH_DISPATCH_TOKEN: "test" };

test("dispatch the scheduled minute with trading-day checks and no HTTP endpoint", async (t) => {
  assert.equal(worker.fetch, undefined);
  const fetch = t.mock.method(globalThis, "fetch", async (url, init) => {
    const request = new Request(url, init);
    assert.equal(request.method, "POST");
    assert.equal(request.url, "https://api.github.com/repos/owner/stocks/actions/workflows/00-daily-analysis.yml/dispatches");
    assert.equal(request.redirect, "manual");
    assert.equal(request.headers.get("Authorization"), "Bearer test");
    assert.deepEqual(await request.json(), {
      ref: "main",
      inputs: { mode: "full", force_run: false, scheduled_for: "2026-12-14T08:16Z" },
    });
    return new Response(null, { status: 200 });
  });
  await worker.scheduled(event, env);
  assert.equal(fetch.mock.callCount(), 1);
});

test("missing configuration stops dispatch before a request is made", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected request"));
  for (const key of Object.keys(env)) {
    await assert.rejects(worker.scheduled(event, { ...env, [key]: "" }), /Configure/);
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test("surface GitHub errors without exposing the response body or silently retrying a POST", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response("private", { status: 403 }));
  await assert.rejects(worker.scheduled(event, env), { message: "GitHub workflow dispatch failed (HTTP 403)" });
  assert.equal(fetch.mock.callCount(), 1);
});

test("stop at a redirect instead of following it with the dispatch token", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.redirect("https://example.org/", 307));
  await assert.rejects(worker.scheduled(event, env), /HTTP 307/);
  assert.equal(fetch.mock.callCount(), 1);
});
