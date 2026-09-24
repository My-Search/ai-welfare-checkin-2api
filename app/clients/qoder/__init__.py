"""Qoder（qoder.com.cn 国内站）接入：cosy 签名协议 + 设备指纹 + 端点。

模块划分：
- ``cosy``        —— 签名 / 会话加密 / 自定义 base64 编码（纯协议）
- ``fingerprint`` —— 稳定设备指纹派生
- ``region``      —— CN 端点常量
- ``transport``   —— cosy 签名 HTTP 请求封装（Bearer COSY）
- ``oauth``       —— 设备授权（PKCE）与 PAT 交换
"""
from . import cosy, fingerprint, region, transport  # noqa: F401

__all__ = ["cosy", "fingerprint", "region", "transport"]
