"""Early, fail-closed test setup. Loaded before test module collection."""

import inspect
import os
import socket
import sys

# Do not use setdefault: a production shell may already export real credentials.
if "app.config" in sys.modules or "app.database" in sys.modules:
    raise RuntimeError("Application configuration was imported before pytest isolation")
os.environ["LVTOJ_TEST_MODE"] = "1"
os.environ["DISABLE_TEST_INTEGRITY_WORKER"] = "1"


def _deny_external_network(event, args):
    # In-process ASGI TestClient and Unix socketpairs still work.
    # Block all real IP connections, including localhost (where a real service
    # could be running), as well as DNS and UDP sends. Mock external services.
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        sock = args[0]
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise RuntimeError("Real network access is disabled during pytest")
    if event in ("socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr", "socket.getnameinfo"):
        raise RuntimeError("Real DNS/network lookup is disabled during pytest")


sys.addaudithook(_deny_external_network)


# FastAPI 0.110 / Starlette 0.36 pass the old app= argument to HTTPX.
# HTTPX 0.28 removed that argument. Starlette already supplies its own ASGI
# transport, so ignoring this redundant keyword is safe for TestClient only.
# Keep the production httpx installation and Zalo bot dependencies untouched.
import httpx

_httpx_client_init = httpx.Client.__init__
if "app" not in inspect.signature(_httpx_client_init).parameters:
    def _testclient_compat_init(self, *args, **kwargs):
        if "app" in kwargs:
            if kwargs.get("transport") is None:
                raise TypeError("Legacy app= requires an explicit ASGI test transport")
            kwargs.pop("app")
        return _httpx_client_init(self, *args, **kwargs)

    httpx.Client.__init__ = _testclient_compat_init
