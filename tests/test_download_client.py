"""HTTP 客户端复用（连接池与单份 SSL context）与 zstd 支持。"""
import httpx
import zstandard

from app.core import download


def test_zstd_content_encoding_is_supported():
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