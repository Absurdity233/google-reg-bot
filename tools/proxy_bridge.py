"""
HTTP → HTTPS 代理桥
===================

有些住宅代理只提供 **HTTPS 入口**（TLS 到代理本身，例如
`https://user:pass@host:5443`）。Playwright 的 `proxy.server` 只认
`http://` 和 `socks5://`，直接填 https 会失败。

这个桥接器在本机开一个普通 HTTP CONNECT 代理，把隧道转发到上游 HTTPS 代理：

    playwright ──HTTP CONNECT──▶ 127.0.0.1:8899 ──TLS──▶ 住宅代理 ──▶ 目标

用法：

    python tools/proxy_bridge.py --upstream https://user:pass@host:5443 --port 8899

然后 config.yaml：

    proxy:
      gateway: "http://127.0.0.1:8899"

只依赖标准库。--insecure 跳过上游证书校验（部分住宅代理用自签证书）。
"""

from __future__ import annotations

import argparse
import base64
import socket
import ssl
import threading
from urllib.parse import unquote, urlparse

BUFSIZE = 65536


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(BUFSIZE)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass


class Bridge:
    def __init__(self, upstream: str, insecure: bool = False):
        p = urlparse(upstream)
        if not p.hostname or not p.port:
            raise SystemExit(f"上游代理地址不合法: {upstream}")
        self.host = p.hostname
        self.port = p.port
        self.auth = ""
        if p.username:
            raw = f"{unquote(p.username)}:{unquote(p.password or '')}"
            self.auth = "Proxy-Authorization: Basic " + base64.b64encode(
                raw.encode()
            ).decode() + "\r\n"

        self.ctx = ssl.create_default_context()
        if insecure:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    # ------------------------------------------------------------------
    def _upstream_tunnel(self, target: str) -> ssl.SSLSocket:
        sock = socket.create_connection((self.host, self.port), timeout=30)
        tls = self.ctx.wrap_socket(sock, server_hostname=self.host)
        tls.sendall(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
            f"{self.auth}Proxy-Connection: keep-alive\r\n\r\n".encode()
        )
        # 读掉上游的响应头（200 之后就是裸隧道）
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = tls.recv(BUFSIZE)
            if not chunk:
                break
            buf += chunk
        if b" 200 " not in buf.split(b"\r\n", 1)[0] + b" ":
            raise OSError(f"上游拒绝隧道: {buf[:120]!r}")
        return tls

    # ------------------------------------------------------------------
    def handle(self, client: socket.socket) -> None:
        try:
            client.settimeout(30)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(BUFSIZE)
                if not chunk:
                    return
                head += chunk

            line = head.split(b"\r\n", 1)[0].decode("latin-1")
            method, target, _ = (line.split(" ") + ["", ""])[:3]

            if method.upper() != "CONNECT":
                # 明文 HTTP：直接回 405，浏览器对 http 目标很少用
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return

            upstream = self._upstream_tunnel(target)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

            t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except Exception:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except Exception:
                pass
        finally:
            try:
                client.close()
            except Exception:
                pass


def serve(upstream: str, port: int = 8899, insecure: bool = True) -> None:
    bridge = Bridge(upstream, insecure=insecure)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(128)
    print(f"[bridge] 127.0.0.1:{port}  ->  {bridge.host}:{bridge.port} (TLS)")
    while True:
        client, _ = srv.accept()
        threading.Thread(target=bridge.handle, args=(client,), daemon=True).start()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", required=True, help="https://user:pass@host:port")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--strict-tls", action="store_true", help="校验上游证书")
    args = ap.parse_args()
    serve(args.upstream, args.port, insecure=not args.strict_tls)


if __name__ == "__main__":
    main()
