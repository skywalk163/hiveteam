#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D6 本地 TCP 正向代理：把 WS 客户端的 Host 头重写成 relay 认可的域名。

fb98 上 8443 回环不通（容器 conmon forwarding 问题），直连容器 IP 又因 Host
不匹配被 relay 以 404 拒绝。本代理监听 127.0.0.1:<port>，把原始 HTTP/WS 请求
（含 Upgrade）转发到 <upstream>，并把 Host 头改写为 <host-header>；不做 CONNECT，
websockets 客户端直接把本代理当成 relay 地址连接。

只监听 127.0.0.1，不对外暴露。
"""
import argparse
import socket
import threading


def handle(client, upstream, host_header):
    try:
        data = client.recv(65536)
        if not data:
            return
        # rewrite first Host: header
        lines = data.split(b"\r\n")
        for i, line in enumerate(lines):
            if line.lower().startswith(b"host:"):
                lines[i] = b"Host: " + host_header.encode()
                break
        data = b"\r\n".join(lines)
        up = socket.create_connection(upstream, timeout=10)
        up.sendall(data)
        client.settimeout(300)
        up.settimeout(300)
        def pump(src, dst):
            try:
                while True:
                    chunk = src.recv(65536)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass
        t = threading.Thread(target=pump, args=(up, client), daemon=True)
        t.start()
        pump(client, up)
        t.join(timeout=2)
        up.close()
    except Exception:
        pass
    finally:
        try:
            client.close()
        except Exception:
            pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--listen", default="127.0.0.1:0")
    p.add_argument("--upstream", required=True)
    p.add_argument("--host-header", required=True)
    a = p.parse_args()
    host, port = a.listen.rsplit(":", 1)
    up_host, up_port = a.upstream.rsplit(":", 1)
    upstream = (up_host, int(up_port))
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, int(port)))
    srv.listen(32)
    bound = srv.getsockname()[1]
    print("listening on 127.0.0.1:%d -> %s (Host: %s)" % (bound, a.upstream, a.host_header), flush=True)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c, upstream, a.host_header), daemon=True).start()


if __name__ == "__main__":
    main()
