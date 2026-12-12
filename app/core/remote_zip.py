"""远程 zip 的单文件读取：用 HTTP Range 只取目标成员，不下载整个包。

插件市场要给目录里每个 WASM 插件算兼容性，只需要它包内的 ``wasm.json``
（几 KB），而插件包本身有 2 MiB 上下。逐个整包下载太重，这里按 zip 的
中央目录定位成员，只取「文件尾的目录 + 成员本身」两小段。

服务器不支持分段读取时退回整包下载（仍受大小上限约束）。两种方式都走
``core.download``：https、域名白名单、逐跳重定向校验一条不少。
"""
import io
import re
import struct
import zipfile
import zlib

from . import download

#: zip 目录在文件尾，取最后 64 KiB 足够覆盖几十个条目的中央目录。
_TAIL_BYTES = 64 * 1024
#: 本地文件头（30 字节 + 文件名 + 扩展字段）和成员正文一起取，留这点余量。
_LOCAL_HEADER_MARGIN = 1024
_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
_EOCD = struct.Struct("<IHHHHIIH")
_ENTRY = struct.Struct("<IHHHHHHIIIHHHHHII")
_LOCAL = struct.Struct("<IHHHHHIIIHH")


class RemoteZipError(ValueError):
    """远程 zip 里读不到目标成员（信息可直接展示）。"""


class RangeUnsupported(RemoteZipError):
    """服务器忽略了 Range，只能整包下载。"""


def _range(url: str, spec: str, *, limit: int, user_agent: str,
           trusted_hosts: set[str] | None,
           timeout: float) -> tuple[bytes, int, int]:
    """按 ``Range`` 取一段，返回 ``(数据, 这段在文件里的起始偏移, 文件总大小)``。

    服务器忽略 Range 时回 200 和整个文件：只要没超过上限就原样交给调用方。
    """
    try:
        status, headers, body = download.request(
            url, user_agent=user_agent, trusted_hosts=trusted_hosts,
            max_bytes=limit, extra_headers={"Range": spec}, timeout=timeout)
    except download.DownloadTooLarge as exc:
        raise RangeUnsupported("服务器不支持分段读取") from exc
    if status != 206:
        return body, 0, len(body)
    match = _RANGE.match(str(headers.get("content-range") or ""))
    if not match or int(match.group(2)) - int(match.group(1)) + 1 != len(body):
        raise RemoteZipError("服务器返回的分段范围与正文不符")
    total = match.group(3)
    return body, int(match.group(1)), int(total) if total != "*" else len(body)


def _eocd(tail: bytes) -> tuple[int, int, int]:
    """从文件尾解析 EOCD，返回 ``(中央目录大小, 中央目录偏移, EOCD 在 tail 里的位置)``。"""
    position = len(tail)
    while True:
        position = tail.rfind(b"PK\x05\x06", 0, position)
        if position < 0:
            raise RemoteZipError("不是有效的 zip（找不到文件尾目录）")
        if position + _EOCD.size <= len(tail):
            break
    _sig, disk, cd_disk, _here, _entries, size, offset, comment = \
        _EOCD.unpack_from(tail, position)
    if disk or cd_disk or size == 0xFFFFFFFF or offset == 0xFFFFFFFF:
        raise RemoteZipError("不支持多卷 / zip64 归档")
    if position + _EOCD.size + comment > len(tail):
        raise RemoteZipError("zip 文件尾目录不完整")
    return size, offset, position


def _entries(central: bytes) -> list[tuple[str, int, int, int, int, int]]:
    """解析中央目录：``(文件名, 标志, 压缩方式, 压缩后大小, 原始大小, 本地头偏移)``。"""
    out = []
    cursor = 0
    while cursor + _ENTRY.size <= len(central) \
            and central[cursor:cursor + 4] == b"PK\x01\x02":
        fields = _ENTRY.unpack_from(central, cursor)
        flags, method, packed, plain, local = (
            fields[3], fields[4], fields[8], fields[9], fields[16])
        name_len, extra_len, comment_len = fields[10], fields[11], fields[12]
        if packed == 0xFFFFFFFF or local == 0xFFFFFFFF:
            raise RemoteZipError("不支持 zip64 归档")
        name = central[cursor + _ENTRY.size:cursor + _ENTRY.size + name_len]
        out.append((name.decode("utf-8", "replace"), flags, method,
                    packed, plain, local))
        cursor += _ENTRY.size + name_len + extra_len + comment_len
    if not out:
        raise RemoteZipError("zip 中央目录里没有条目")
    return out


def _member(data: bytes, name: str) -> bytes:
    """从整包字节里取成员（整包已在手里时的路径）。"""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if n == name or n.endswith("/" + name)]
        if not names:
            raise RemoteZipError(f"插件包里没有 {name}")
        return archive.read(names[0])


def _locate(entries, name: str) -> tuple[int, int, int, int, int]:
    for entry in entries:
        if entry[0] == name or entry[0].endswith("/" + name):
            return entry[1:]
    raise RemoteZipError(f"插件包里没有 {name}")


def read_member(url: str, name: str, *, user_agent: str,
                trusted_hosts: set[str] | None = None,
                max_bytes: int = 256 * 1024, timeout: float = 20.0) -> bytes:
    """只取远程 zip 里的一个成员，不下载整包。"""
    tail, tail_start, total = _range(
        url, f"bytes=-{_TAIL_BYTES}", limit=_TAIL_BYTES, user_agent=user_agent,
        trusted_hosts=trusted_hosts, timeout=timeout)
    if tail_start == 0 and len(tail) == total:
        return _member(tail, name)   # 包本身比 tail 还小，或服务器回了整包

    size, offset, position = _eocd(tail)
    if offset >= tail_start and offset + size <= tail_start + position:
        central = tail[offset - tail_start:offset - tail_start + size]
    else:
        central, start, _total = _range(
            url, f"bytes={offset}-{offset + size - 1}", limit=max_bytes,
            user_agent=user_agent, trusted_hosts=trusted_hosts, timeout=timeout)
        if start != offset:
            raise RangeUnsupported("服务器不支持分段读取")
    flags, method, packed, plain, local = _locate(_entries(central), name)
    if flags & 0x1 or method not in (0, 8) or packed > max_bytes:
        raise RemoteZipError(f"{name} 用了不支持的封装或超过大小上限")

    head, start, _total = _range(
        url, f"bytes={local}-{local + packed + _LOCAL_HEADER_MARGIN}",
        limit=packed + _LOCAL_HEADER_MARGIN + _LOCAL.size + 2048,
        user_agent=user_agent, trusted_hosts=trusted_hosts, timeout=timeout)
    if start != local:
        raise RangeUnsupported("服务器不支持分段读取")
    if head[:4] != b"PK\x03\x04":
        raise RemoteZipError("zip 成员本地头无效")
    local_header = _LOCAL.unpack_from(head, 0)
    data_start = _LOCAL.size + local_header[9] + local_header[10]
    if data_start + packed > len(head):
        raise RemoteZipError(f"{name} 的本地头超出预期")
    content = head[data_start:data_start + packed]
    if method == 0:
        return content
    return zlib.decompress(content, -15)


def read_member_fallback(url: str, name: str, *, user_agent: str,
                         trusted_hosts: set[str] | None = None,
                         timeout: float = 20.0) -> bytes:
    """先试分段读取；服务器不支持时整包下载（仍受下载大小上限约束）。"""
    try:
        return read_member(url, name, user_agent=user_agent,
                           trusted_hosts=trusted_hosts, timeout=timeout)
    except RangeUnsupported:
        return _member(download.download(url, user_agent=user_agent,
                                         trusted_hosts=trusted_hosts,
                                         timeout=timeout), name)
