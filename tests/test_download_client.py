"""HTTP 客户端复用与市场目录单飞。

插件市场首屏会发上百个请求；每次 new ``httpx.Client`` 都重新加载 CA 证书，
32 位 Python 上单次可达数秒。这里钉住两件事：客户端只建一次，并发打开目录
只抓一轮远程源。
"""
import threading

import httpx
import zstandard

from app.core import download
from app.plugin_market import service


def test_zstd_content_encoding_is_supported():
    """上游目录返回 zstd；缺依赖时 httpx 解码会报 AttributeError/ImportError。"""
    raw = zstandard.ZstdCompressor().compress(b"hello-zstd")
    response = httpx.Response(
        200, headers={"content-encoding": "zstd"}, content=raw)
    assert response.read() == b"hello-zstd"


def test_http_client_is_reused(monkeypatch):
    created = []

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def close(self):
            pass

    monkeypatch.setattr(download, "_CLIENT", None)
    monkeypatch.setattr(download.httpx, "Client", FakeClient)
    monkeypatch.setattr(download.ssl, "create_default_context",
                        lambda **kwargs: object())

    first = download._client()
    second = download._client()

    assert first is second
    assert len(created) == 1
    assert created[0]["follow_redirects"] is False
    assert "verify" in created[0]


def test_catalog_build_is_single_flight(monkeypatch):
    calls = []
    started = threading.Event()
    release = threading.Event()

    def slow_native():
        calls.append(1)
        started.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(service.sources, "native_entries", slow_native)
    monkeypatch.setattr(service.sources, "magpie_entries",
                        lambda force=False: ([], []))
    monkeypatch.setattr(service.sources, "github_entries",
                        lambda force=False: ([], []))
    monkeypatch.setattr(service, "_merge_github_repos",
                        lambda entries, force: (entries, []))
    monkeypatch.setattr(service.adapters, "annotate", lambda entries: entries)
    service.invalidate_cache()

    results = []
    first = threading.Thread(target=lambda: results.append(
        service._all_entries(False)))
    second = threading.Thread(target=lambda: results.append(
        service._all_entries(False)))
    try:
        first.start()
        assert started.wait(5), "首个目录构建没有开始"
        second.start()
        release.set()
        first.join(10)
        second.join(10)
    finally:
        release.set()
        service.invalidate_cache()

    assert len(calls) == 1, "并发打开目录重复抓取了远程源"
    assert len(results) == 2