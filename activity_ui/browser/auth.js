import { AuthError, BrowserAuthErrorCodes, InteractionRequiredAuthError, PublicClientApplication } from "@azure/msal-browser";

export class SignInRequired extends Error {}

export async function createStreamAuth({
  fetchConfig = () => fetch("/auth/config", { cache: "no-store" }),
  createClient = (config) => new PublicClientApplication(config),
  origin = window.location.origin,
} = {}) {
  const response = await fetchConfig();
  if (!response.ok) throw new Error("Unable to load authentication configuration");
  const config = await response.json();
  if (config.enabled === false) {
    return { headers: async () => ({}), signIn: async () => {} };
  }
  if (config.enabled !== true || !config.clientId || !config.authority || !config.scope) {
    throw new Error("Incomplete authentication configuration");
  }
  const client = createClient({
    auth: {
      clientId: config.clientId,
      authority: config.authority,
      redirectUri: `${origin}/auth/redirect`,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
  await client.initialize();
  const result = await client.handleRedirectPromise();
  const account = result?.account || client.getActiveAccount() || client.getAllAccounts()[0];
  if (account) client.setActiveAccount(account);
  const request = { scopes: [config.scope], account };
  return {
    async headers(forceRefresh = false) {
      if (!account) throw new SignInRequired("Sign in to view activity");
      let result;
      try {
        result = await client.acquireTokenSilent({ ...request, forceRefresh });
      } catch (error) {
        if (
          error instanceof InteractionRequiredAuthError ||
          (error instanceof AuthError && error.errorCode === BrowserAuthErrorCodes.timedOut)
        ) {
          throw new SignInRequired("Sign in again to view activity");
        }
        throw error;
      }
      if (!result.accessToken) throw new Error("No access token returned");
      return { Authorization: `Bearer ${result.accessToken}` };
    },
    signIn: () => client.acquireTokenRedirect(request),
  };
}
