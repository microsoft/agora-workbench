import assert from "node:assert/strict";
import test from "node:test";
import { InteractionRequiredAuthError } from "@azure/msal-browser";
import { createStreamAuth, SignInRequired } from "../browser/auth.js";

function setup({ config = {}, account = { homeAccountId: "user" }, redirectResult = null, silentError } = {}) {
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
      return { accessToken: "signed-access-token" };
    },
    async acquireTokenRedirect(request) { calls.push(["signIn", request]); },
  };
  const options = {
    origin: "https://activity.example",
    fetchConfig: async () => ({
      ok: true,
      json: async () => ({ enabled: true, clientId: "client", authority: "https://login.example/tenant", scope: "api://client/Activity.Read", ...config }),
    }),
    createClient(config) { calls.push(["config", config]); return client; },
  };
  return { calls, options };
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
    scopes: ["api://client/Activity.Read"], account: { homeAccountId: "user" }, forceRefresh: true,
  }]);
});

test("sign-in is user-triggered, not an automatic redirect loop", async () => {
  const { calls, options } = setup({ account: null });
  const auth = await createStreamAuth(options);
  await assert.rejects(auth.headers(), SignInRequired);
  assert.equal(calls.some(([name]) => name === "signIn"), false);
  await auth.signIn();
  assert.equal(calls.at(-1)[0], "signIn");
  assert.deepEqual(calls.at(-1)[1].scopes, ["api://client/Activity.Read"]);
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

test("network failures remain retryable rather than prompting for sign-in", async () => {
  const error = new Error("network unavailable");
  const { options } = setup({ silentError: error });
  const auth = await createStreamAuth(options);
  await assert.rejects(auth.headers(), error);
});

test("missing auth configuration never enables anonymous mode", async () => {
  const { options } = setup({ config: { enabled: undefined } });
  await assert.rejects(createStreamAuth(options), /Incomplete authentication configuration/);
  options.fetchConfig = async () => ({ ok: false });
  await assert.rejects(createStreamAuth(options), /Unable to load authentication configuration/);
});
