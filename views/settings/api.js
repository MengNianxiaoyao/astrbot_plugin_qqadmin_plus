export function createApi(bridge, getAccount, getVersion) {
  const apiGet = bridge?.apiGet?.bind(bridge);
  const apiPost = bridge?.apiPost?.bind(bridge);

  if (!apiGet || !apiPost) {
    throw new Error("Bridge API is unavailable");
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

  async function request(send, endpoint, payload) {
    const account = getAccount();
    const version = getVersion();
    const response = await send(endpoint, { ...payload, account });
    if (account !== getAccount() || version !== getVersion()) {
      throw new Error("账号已切换，已忽略原账号响应");
    }
    return unwrapBridgeResponse(response);
  }

  return {
    safeGet: (endpoint, params) => request(apiGet, endpoint, params),
    safePost: (endpoint, body) => request(apiPost, endpoint, body),
  };
}
