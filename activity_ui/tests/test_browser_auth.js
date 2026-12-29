import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { AuthError, BrowserAuthError, BrowserAuthErrorCodes, InteractionRequiredAuthError } from "@azure/msal-browser";
import { createStreamAuth, SignInRequired } from "../browser/auth.js";

function setup({
  config = {}, account = { homeAccountId: "user" }, redirectResult = null, silentError,
  accessToken = "signed-access-token", refreshedToken = accessToken,
} = {}) {
  const calls = [];
  const client = {
    async initialize() { calls.push("initialize"); },
    async handleRedirectPromise() { calls.push("redirect"); return redirectResult; },
    getActiveAccount() { return account; },
    getAllAccounts() { return []; },
    setActiveAccount(value) { calls.push(["account", value]); },
    async acquireTokenSilent(request) {
      calls.push(["silent", request]);
      if (silentError) throw silentError;
      return { accessToken: request.forceRefresh ? refreshedToken : accessToken };
    },
    async acquireTokenRedirect(request) { calls.push(["signIn", request]); },
  };
  const options = {
    origin: "https://activity.example",
    fetchConfig: async () => ({
      ok: true,
      json: async () => ({ enabled: true, clientId: "client", authority: "https://login.example/tenant", scope: "client/Activity.Read", ...config }),
    }),
    createClient(config) { calls.push(["config", config]); return client; },
  };
  return { calls, options };
}

const dashboardScript = readFileSync(new URL("../static/index.html", import.meta.url), "utf8")
  .match(/<script type="module">([\s\S]*?)<\/script>/)[1]
  .replace(/^\s*import .+ from "\/static\/auth\.js";/m, "");

async function loadDashboard(options, responses = []) {
  const elements = new Map();
  const requests = [];
  const retries = [];
  const streams = [];
  const remaining = [...responses];
  const element = () => ({ appendChild() {} });
  await runInNewContext(dashboardScript, {
    createStreamAuth: () => createStreamAuth(options),
    SignInRequired,
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, { ...element(), hidden: id === "sign-in-btn" });
        return elements.get(id);
      },
      createElement: element,
    },
    async fetch(url, request) {
      requests.push({ url, request });
      if (url === "/events/recent") return { ok: true, json: async () => [] };
      assert.equal(url, "/stream-token");
      const status = remaining.shift();
      if (status instanceof Error) throw status;
      assert.notEqual(status, undefined, "Unexpected stream-token request");
      return { status, ok: status >= 200 && status < 300 };
    },
    setTimeout(callback, delay) { retries.push({ callback, delay }); },
    EventSource: class {
      constructor(url) { streams.push(url); }
      addEventListener() {}
      close() {}
    },
    console: { error() {} },
  }, { filename: "activity_ui/static/index.html" });
  return {
    requests, retries, streams,
    signInButton: elements.get("sign-in-btn"),
    connection: elements.get("conn"),
  };
}

test("explicit development mode needs neither MSAL nor a bearer token", async () => {
  const { calls, options } = setup({ config: { enabled: false } });
  const auth = await createStreamAuth(options);
  assert.deepEqual(await auth.headers(), {});
  assert.deepEqual(calls, []);
});

test("signed-in browser sends an access token and can force a refresh", async () => {
  const { calls, options } = setup();
  const auth = await createStreamAuth(options);
  assert.deepEqual(await auth.headers(true), { Authorization: "Bearer signed-access-token" });
  assert.deepEqual(calls.slice(1, 3), ["initialize", "redirect"]);
  assert.equal(calls[0][1].auth.redirectUri, "https://activity.example/auth/redirect");
  assert.equal(calls[0][1].cache.cacheLocation, "sessionStorage");
  assert.deepEqual(calls.at(-1), ["silent", {
    scopes: ["client/Activity.Read"], account: { homeAccountId: "user" }, forceRefresh: true,
  }]);
});

test("sign-in is user-triggered, not an automatic redirect loop", async () => {
  const { calls, options } = setup({ account: null });
  const auth = await createStreamAuth(options);
  await assert.rejects(auth.headers(), SignInRequired);
  assert.equal(calls.some(([name]) => name === "signIn"), false);
  await auth.signIn();
  assert.equal(calls.at(-1)[0], "signIn");
  assert.deepEqual(calls.at(-1)[1].scopes, ["client/Activity.Read"]);
});

test("redirect result selects the freshly authenticated account", async () => {
  const account = { homeAccountId: "new-user" };
  const { calls, options } = setup({ redirectResult: { account } });
  const auth = await createStreamAuth(options);
  await auth.headers();
  assert.deepEqual(calls.at(-1)[1].account, account);
});

test("expired consent/session asks for interaction without accepting unsigned identity", async () => {
  const { options } = setup({ silentError: new InteractionRequiredAuthError("interaction_required") });
  const auth = await createStreamAuth(options);
  await assert.rejects(auth.headers(), SignInRequired);
});

for (const [name, error] of [
  ["iframe bridge", new BrowserAuthError(BrowserAuthErrorCodes.timedOut, "test-correlation", "redirect_bridge_timeout")],
  ["iframe monitor", new AuthError(BrowserAuthErrorCodes.timedOut, "test-correlation", undefined, "monitor_window_timeout")],
]) {
  test(`${name} timeout offers user-triggered sign-in instead of retrying silently`, async () => {
    const { calls, options } = setup({ silentError: error });
    const auth = await createStreamAuth(options);
    for (const forceRefresh of [false, true]) {
      await assert.rejects(auth.headers(forceRefresh), SignInRequired);
    }
    assert.equal(calls.some(([name]) => name === "signIn"), false);
    await auth.signIn();
    assert.deepEqual(calls.at(-1), ["signIn", {
      scopes: ["client/Activity.Read"], account: { homeAccountId: "user" },
    }]);
  });
}

for (const error of [
  new Error("network unavailable"),
  new BrowserAuthError(BrowserAuthErrorCodes.noNetworkConnectivity, "test-correlation"),
  new BrowserAuthError(BrowserAuthErrorCodes.postRequestFailed, "test-correlation"),
]) {
  test(`${error.errorCode || error.message}: network failures remain retryable rather than prompting for sign-in`, async () => {
    const { calls, options } = setup({ silentError: error });
    const auth = await createStreamAuth(options);
    await assert.rejects(auth.headers(), error);
    assert.equal(calls.some(([name]) => name === "signIn"), false);
  });
}

test("missing auth configuration never enables anonymous mode", async () => {
  const { options } = setup({ config: { enabled: undefined } });
  await assert.rejects(createStreamAuth(options), /Incomplete authentication configuration/);
  options.fetchConfig = async () => ({ ok: false });
  await assert.rejects(createStreamAuth(options), /Unable to load authentication configuration/);
});

for (const status of [401, 403]) {
  test(`dashboard refreshes once after ${status} and uses the updated token`, async () => {
    const { calls, options } = setup({ refreshedToken: "updated-role-token" });
    const ui = await loadDashboard(options, [status, 200]);
    assert.deepEqual(calls.filter(([name]) => name === "silent").map(([, request]) => request.forceRefresh), [false, true]);
    assert.deepEqual(ui.requests.map(({ url }) => url), ["/stream-token", "/stream-token", "/events/recent"]);
    assert.equal(ui.requests[1].request.headers.Authorization, "Bearer updated-role-token");
    assert.equal(ui.signInButton.hidden, true);
    assert.deepEqual(ui.streams, ["/stream"]);
    assert.deepEqual(ui.retries, []);
  });

  test(`dashboard stops on persistent 403 after ${status} and offers interactive recovery`, async () => {
    const { calls, options } = setup();
    const ui = await loadDashboard(options, [status, 403]);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.signInButton.hidden, false);
    assert.match(ui.connection.textContent, /access denied/i);
    assert.match(ui.connection.textContent, /administrator/i);
    assert.match(ui.connection.textContent, /sign in/i);
    assert.deepEqual(ui.retries, []);
    assert.deepEqual(ui.streams, []);
    assert.equal(calls.some(([name]) => name === "signIn"), false);
    await ui.signInButton.onclick();
    assert.deepEqual(calls.at(-1), ["signIn", {
      scopes: ["client/Activity.Read"], account: { homeAccountId: "user" },
    }]);
    assert.equal(calls.filter(([name]) => name === "silent").length, 2);

    const account = { homeAccountId: "user" };
    const resumed = setup({ redirectResult: { account }, accessToken: "approved-reader-token" });
    const recovered = await loadDashboard(resumed.options, [200]);
    assert.equal(recovered.requests[0].request.headers.Authorization, "Bearer approved-reader-token");
    assert.equal(recovered.signInButton.hidden, true);
    assert.deepEqual(recovered.streams, ["/stream"]);
    assert.deepEqual(recovered.retries, []);
    assert.deepEqual(resumed.calls.find(([name]) => name === "silent")[1].account, account);
  });
}

for (const responses of [[503], [new TypeError("fetch failed")], [403, 503]]) {
  test(`dashboard keeps retrying transient stream-authorization failures: ${responses.join(" -> ")}`, async () => {
    const { calls, options } = setup();
    const ui = await loadDashboard(options, responses);
    assert.deepEqual(ui.retries.map(({ delay }) => delay), [5000]);
    assert.equal(ui.signInButton.hidden, true);
    assert.deepEqual(ui.streams, []);
    assert.equal(calls.some(([name]) => name === "signIn"), false);
  });
}

test("dashboard offers sign-in rather than retrying a silent-renewal timeout", async () => {
  const { options } = setup({
    silentError: new BrowserAuthError(BrowserAuthErrorCodes.timedOut, "test-correlation", "redirect_bridge_timeout"),
  });
  const ui = await loadDashboard(options);
  assert.equal(ui.signInButton.hidden, false);
  assert.deepEqual(ui.requests, []);
  assert.deepEqual(ui.retries, []);
  assert.deepEqual(ui.streams, []);
});
