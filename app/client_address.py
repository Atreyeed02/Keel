"""
Who the client is: the one place Keel decides it, for the request log, the
write rate limit and the scheme of any absolute URL it builds.

On Azure Container Apps a visitor's request goes visitor -> Envoy, the
platform's ingress proxy -> Keel. Observed on the deployed app (2026-11-27),
and in Microsoft's ingress documentation:

- the peer of every request is an Envoy instance, from the platform's
  reserved 100.100.0.0/17 (seen: 100.100.0.86 and 100.100.0.129, taking
  turns), so FORWARDED_ALLOW_IPS there is 100.100.0.0/17;
- Envoy appends the address it saw to X-Forwarded-For, which arrives as
  [whatever the client sent..., the client]: one hop, on the right;
- Envoy overwrites X-Forwarded-Proto, so a client cannot set the scheme;
- True-Client-IP, X-Real-IP and CF-Connecting-IP pass through as the client
  sent them, so none of them is read.

uvicorn's own ProxyHeadersMiddleware does the work, unchanged: for a peer
that FORWARDED_ALLOW_IPS trusts, X-Forwarded-Proto becomes the scheme, and
X-Forwarded-For is read from the right, skipping trusted hops. The first
untrusted hop becomes the client: on Azure, the visitor Envoy saw.

Why a client cannot choose its own address:

- Anything written into X-Forwarded-For sits to the left of the hop Envoy
  appended, and the middleware never reads past the first untrusted one.
- No other header is read, whatever it says.
- A peer outside FORWARDED_ALLOW_IPS is not trusted at all, so if Envoy ever
  moved outside 100.100.0.0/17, visitors would share its address again:
  that fails safe.
"""

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware


class ClientAddressMiddleware:
    """
    uvicorn's ProxyHeadersMiddleware, trusting the proxies FORWARDED_ALLOW_IPS
    names. Wraps the whole app (app.main.served); uvicorn's own proxy
    handling is off (app/serve.py), so this is the only place headers become
    the client.
    """

    def __init__(self, app, trusted_hosts: str) -> None:
        self.app = app
        self.forwarded = ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts)

    async def __call__(self, scope, receive, send) -> None:
        await self.forwarded(scope, receive, send)
