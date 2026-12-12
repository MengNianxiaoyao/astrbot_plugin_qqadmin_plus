export function createApi(bridge, getAccount) {
  const apiGet = bridge?.apiGet?.bind(bridge);
  const apiPost = bridge?.apiPost?.bind(bridge);

  if (!apiGet || !apiPost) {
    throw new Error("Bridge API is unavailable");
  }

  function withAccount(payload) {
    const account = getAccount?.();
    return account ? { account, ...(payload || {}) } : { ...(payload || {}) };
  }

  function unwrapBridgeResponse(response) {
    if (response && typeof response === "object" && "ok" in response) {
      if (!response.ok) {
        throw new Error(response.message || "Request failed");
      }
      return "data" in response ? response.data : response;
    }
    return response;
  }

  async function safeGet(endpoint, params) {
    const response = await apiGet(endpoint, withAccount(params));
    return unwrapBridgeResponse(response);
  }

  async function safePost(endpoint, body) {
    const response = await apiPost(endpoint, withAccount(body));
    return unwrapBridgeResponse(response);
  }

  return {
    safeGet,
    safePost,
  };
}
