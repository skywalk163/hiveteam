#!/bin/sh
# D4 云底座 · loopback 健康检查绕行（仅 FreeBSD/pf + podman 环境需要）
#
# 背景：fb98（FreeBSD 15.1）上 relay 由 root podman 发布 0.0.0.0:8443->3000，
# pf 的 cni-rdr 锚点同时写了 `rdr ... to 127.0.0.1 port 8443 -> 10.89.1.114:3000`，
# 与 conmon 的端口转发叠加成双向转换，导致**本机自访问** 127.0.0.1:8443 三次握手
# 收到 SYN-ACK 后被 RST（见 docs/d4-云底座.md 的抓包记录）。容器 IP:3000 直连是好的，
# LAN/公网客户端经 em0 的 rdr 也是好的——坏的只有本机回环。
#
# 绕行：在 127.0.0.1:38443 起一个用户态 TCP 转发到健康的容器 IP:3000，
# 再用一条 pf 锚点规则把 127.0.0.1:8443 重定向到 38443。锚点名 zzz-d4fwd
# 排序在 cni-rdr/* 之后，覆盖 podman 那条坏规则；只对 127.0.0.1->127.0.0.1 生效，
# 不影响 LAN/公网流量，也不改 podman 生成的规则。
#
# 普通 Linux ECS（Docker Compose + iptables）不需要本脚本：Docker 的 nat OUTPUT
# 链自带 loopback hairpin，compose.yml 的 8443:3000 直接 `curl 127.0.0.1:8443` 就通。
#
# 用法（FreeBSD fb98）：
#   sudo -n sh deploy/loopback-health.sh up     # 起转发 + 装 pf 规则（幂等）
#   sudo -n sh deploy/loopback-health.sh down   # 撤销 pf 规则 + 停转发
#   sh deploy/loopback-health.sh check          # 只看健康状态
#
# 本脚本不写任何密钥；容器 IP 运行时探测，不落盘。

set -eu

ACTION=${1:-check}
FWD_PORT=38443
PUB_PORT=8443
ANCHOR=cni-rdr/zzz-d4fwd
PF_CONF=/tmp/d4-loopback-fwd.conf

relay_ip() {
    # 优先 podman（fb98 用 root podman），再试 docker；取 relay 容器在 buzz-net 的 IP。
    for cli in "sudo -n podman" "sudo -n docker" "docker"; do
        ip=$($cli inspect buzz-prod_relay_1 \
             --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' 2>/dev/null || true)
        [ -n "$ip" ] && { printf '%s\n' "$ip"; return 0; }
    done
    return 1
}

fwd_running() {
    pgrep -f "127.0.0.1,$FWD_PORT" >/dev/null 2>&1
}

start_fwd() {
    ip=$(relay_ip) || { echo "找不到 relay 容器 IP（relay 没起？）" >&2; return 1; }
    if fwd_running; then
        echo "转发已在运行 -> 127.0.0.1:$FWD_PORT -> $ip:3000"
        return 0
    fi
    # exec + nohup 让进程脱离本 shell，避免 PIPE 无人读卡死（light/hive 通用坑）。
    ( exec nohup python3 -c "
import socket,threading,sys
UP=('$ip',3000)
def pipe(a,b):
    try:
        while True:
            d=a.recv(65536)
            if not d: break
            b.sendall(d)
    except Exception: pass
    try: b.shutdown(socket.SHUT_WR)
    except Exception: pass
def h(c):
    try:
        u=socket.create_connection(UP,timeout=10)
        threading.Thread(target=pipe,args=(c,u),daemon=True).start()
        pipe(u,c)
    except Exception: pass
    finally: c.close()
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
s.bind(('127.0.0.1',$FWD_PORT)); s.listen(50)
while True:
    c,_=s.accept(); threading.Thread(target=h,args=(c,),daemon=True).start()
" ) >/tmp/d4-loopback-fwd.log 2>&1 &
    sleep 1
    echo "已起转发 127.0.0.1:$FWD_PORT -> $ip:3000"
}

install_pf() {
    printf '%s\n' \
      "rdr pass inet proto tcp from 127.0.0.1 to 127.0.0.1 port = $PUB_PORT -> 127.0.0.1 port $FWD_PORT" \
      > "$PF_CONF"
    pfctl -a "$ANCHOR" -f "$PF_CONF"
    pfctl -F states >/dev/null 2>&1 || true
    echo "已装 pf 规则 $ANCHOR: 127.0.0.1:$PUB_PORT -> 127.0.0.1:$FWD_PORT"
}

case "$ACTION" in
    up)
        start_fwd
        install_pf
        sh "$0" check
        ;;
    down)
        pfctl -a "$ANCHOR" -F all >/dev/null 2>&1 || true
        echo "已撤销 pf 规则 $ANCHOR"
        # 只杀本脚本起的转发（按端口匹配），不碰 relay 容器。
        pkill -f "127.0.0.1,$FWD_PORT" 2>/dev/null || true
        echo "已停转发"
        ;;
    check)
        printf 'container :3000  '
        ip=$(relay_ip 2>/dev/null || echo 10.89.1.114)
        curl -sf -m 6 -o /dev/null -w 'HTTP %{http_code}\n' \
             -H 'Host: 127.0.0.1:8443' "http://$ip:3000/_liveness" 2>/dev/null \
          || echo 'FAIL'
        printf 'loopback  :8443  '
        curl -sf -m 6 -o /dev/null -w 'HTTP %{http_code}\n' \
             "http://127.0.0.1:$PUB_PORT/_liveness" 2>/dev/null || echo 'FAIL'
        ;;
    *)
        echo "用法: $0 {up|down|check}" >&2
        exit 2
        ;;
esac
