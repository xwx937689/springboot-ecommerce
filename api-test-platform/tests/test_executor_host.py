"""Phase 21 - 端到端实弹：执行器 host 默认 127.0.0.1（避开 Windows localhost→IPv6 ::1 坑）。"""
import httpx

from executor.auth import HOST, SERVICE_PORTS, AuthProvider
from executor.provision import Provisioning


def test_default_host_avoids_ipv6_localhost():
    assert HOST == "127.0.0.1"


def test_provision_url_uses_host():
    p = Provisioning(httpx.Client(), AuthProvider(httpx.Client()))
    assert p._url("product-service", "/api/products") == (
        f"http://{HOST}:{SERVICE_PORTS['product-service']}/api/products"
    )
