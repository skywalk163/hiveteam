#!/usr/bin/env python3
"""最简反向代理：把 127.0.0.1:<port> 的请求转发到 relay 容器 IP:3000，并重写 Host。

背景（fb98）：relay 用 Host 头匹配 community，配置的域名是 192.168.0.88:8443；
但本机自访问 8443 被 NAT 反射/pf 规则挡住（连接超时），而容器 IP:3000 直连可用。
本代理保留客户端原本的路径与请求体，只把 Host 改成 relay 期望的值，
让 buzz-cli 用 http://127.0.0.1:<port> 也能命中正确的 community。

用法：
  python3 d1_relay_proxy.py --listen 127.0.0.1:0 --port-file /tmp/p \
      --upstream 10.89.1.114:3000 --host-header 192.168.0.88:8443

端口写 0 表示由内核挑一个空闲端口（fb98 的 18443 被 lightmem-kernel 占着，
前端进程还会用 200/401 冒充 relay，固定端口很容易踩坑）；实际端口写到
--port-file，方便调用方轮询。
"""
import argparse
import http.client
import http.server
import sys
import threading
import urllib.parse


class RelayProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream_host = ""
    upstream_port = 0
    host_header = ""
    verbose = False

    def log_message(self, fmt, *args):
        if self.verbose:
            sys.stderr.write("[proxy] " + (fmt % args) + "\n")
        sys.stderr.flush()

    def _proxy(self):
        # 同时支持正向代理形态：客户端把绝对 URI 放在请求行里
        # （http://192.168.0.88:8443/events），这里剥掉 scheme+authority 再转发。
        target = self.path
        if target.startswith("http://") or target.startswith("https://"):
            parts = urllib.parse.urlsplit(target)
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in ("host", "connection", "proxy-connection"):
                continue
            headers[key] = value
        headers["Host"] = self.host_header
        headers["Connection"] = "close"
        conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=120)
        try:
            conn.request(self.command, target, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() in ("transfer-encoding", "connection", "content-length"):
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except Exception as exc:  # noqa: BLE001 - 代理要回可读的 502，而不是崩掉
            payload = ("proxy upstream error: %s" % exc).encode("utf-8", "replace")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except Exception:
                pass
        finally:
            conn.close()
            self.close_connection = True

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_HEAD = _proxy
    do_OPTIONS = _proxy


class ThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen", default="127.0.0.1:0")
    parser.add_argument("--port-file", default="")
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--host-header", required=True)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    listen_host, listen_port = args.listen.rsplit(":", 1)
    upstream_host, upstream_port = args.upstream.rsplit(":", 1)

    RelayProxyHandler.upstream_host = upstream_host
    RelayProxyHandler.upstream_port = int(upstream_port)
    RelayProxyHandler.host_header = args.host_header
    RelayProxyHandler.verbose = args.verbose

    server = ThreadingHTTPServer((listen_host, int(listen_port)), RelayProxyHandler)
    port = server.server_address[1]
    if args.port_file:
        with open(args.port_file, "w", encoding="utf-8") as fh:
            fh.write("%d\n" % port)
    sys.stderr.write("[proxy] 127.0.0.1:%d -> %s host=%s\n" % (port, args.upstream, args.host_header))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
