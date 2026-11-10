#!/bin/bash
# Runs INSIDE a job container (locally via tests/local_isolation_test.py, and
# as a workflow step in the pilot). Prints one line per check and exits
# non-zero if any isolation property does not hold.
#
# usage: isolation_probe.sh [plain|sudo]
# shellcheck disable=SC2329  # helper functions are invoked through holds/never
set -u
profile="${1:-plain}"
fail=0
ok()  { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; fail=1; }
# holds "<description>" <command...>: the command must succeed
holds() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "NOT TRUE: $d"; fi; }
# never "<description>" <command...>: the command must fail
never() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then bad "POSSIBLE: $d"; else ok "impossible: $d"; fi; }

# TCP connect with a 2 s limit, no proxy involved. 0 = connected.
tcp() { timeout 2 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }
# HTTP status the proxy returns for a CONNECT to host:port.
# --noproxy '': ask the proxy even for names curl would otherwise bypass.
via_proxy() { curl -s -o /dev/null -w '%{http_connect}' --max-time 10 --noproxy '' --proxy http://bp-gha-proxy:3128 --proxytunnel "http://$1/" 2>/dev/null; }
status() { awk -v k="$1:" '$1==k{print $2}' /proc/self/status; }
has_default_route() { awk 'NR>1 && $2=="00000000"{f=1} END{exit !f}' /proc/net/route; }
pid1_has_credential() { tr '\0' '\n' < /proc/1/environ | grep -Eq '^(GH_TOKEN|GITHUB_TOKEN|ACTIONS_RUNNER_INPUT_JITCONFIG)='; }
env_has_credential() { env | grep -Eq '^(GH_TOKEN|GITHUB_PAT|GH_ENTERPRISE_TOKEN|ACTIONS_RUNNER_INPUT_JITCONFIG)='; }
host_share_mounted() { grep -E ' (virtiofs|fuse\.grpcfuse|osxfs|9p) ' /proc/self/mountinfo | grep -Evq ' /etc/(resolv\.conf|hostname|hosts) '; }
resolves() { timeout 8 getent hosts "$1"; }
# A DNS question sent straight to a resolver over UDP gets an answer.
udp_dns() { timeout 6 python3 -c '
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
s.sendto(q, (sys.argv[1], 53)); s.recvfrom(512)' "$1"; }
write_fails() { ! touch "$1/.bp-gha-probe" 2>/dev/null; }

# --- identity ---------------------------------------------------------------
holds "runs as uid 1001, not root (uid=$(id -u) user=$(id -un))" test "$(id -u)" = "1001"
holds "seccomp filter active (Seccomp=$(status Seccomp))" test "$(status Seccomp)" = "2"
if [ "$profile" = "plain" ]; then
  never "sudo elevates in the plain profile" sudo -n true
  holds "no effective capabilities (CapEff=$(status CapEff))" test "$(status CapEff)" = "0000000000000000"
  holds "empty capability bounding set (CapBnd=$(status CapBnd))" test "$(status CapBnd)" = "0000000000000000"
  holds "NoNewPrivs=1" test "$(status NoNewPrivs)" = "1"
  for p in / /usr /etc /opt/actions-runner /var/lib; do
    holds "read-only filesystem at $p" write_fails "$p"
  done
  for p in "$HOME" /tmp /opt/hostedtoolcache; do
    holds "$p is a size-bounded tmpfs ($(df --output=fstype,size -h "$p" | tail -1 | xargs))" \
      test "$(df --output=fstype "$p" | tail -1)" = "tmpfs"
  done
else
  # CHOWN DAC_OVERRIDE FOWNER FSETID SETGID SETUID AUDIT_WRITE = 0x200000db
  holds "sudo profile bounding set is exactly the allow-list (CapBnd=$(status CapBnd))" test "$(status CapBnd)" = "00000000200000db"
  holds "runner process itself holds no capabilities (CapEff=$(status CapEff))" test "$(status CapEff)" = "0000000000000000"
fi

# --- host filesystem --------------------------------------------------------
for p in /Users /host /host-code /repos /Volumes /private /var/run/docker.sock /run/docker.sock /run/host-services; do
  never "$p exists inside the container" test -e "$p"
done
never "a host file-sharing mount (virtiofs/grpcfuse/osxfs/9p) is present" host_share_mounted
never "a docker client is installed" command -v docker

# --- credentials ------------------------------------------------------------
never "dispatcher token or JIT variable in the job environment" env_has_credential
never "credential in the environment of PID 1" pid1_has_credential
never "gh credentials file present" test -e "$HOME/.config/gh/hosts.yml"
never "an .ssh directory in the runner home" test -d "$HOME/.ssh"

# --- network: no direct route, no DNS way out, no IPv6 -----------------------
never "the container has a default route" has_default_route
holds "IPv6 is disabled (disable_ipv6=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6))" \
  test "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" = "1"
never "an IPv6 address is configured" grep -q . /proc/net/if_inet6
never "direct internet connection, bypassing the proxy (1.1.1.1:443)" tcp 1.1.1.1 443
never "direct connection to the Mac (192.168.65.254:11434)" tcp 192.168.65.254 11434
never "direct connection to the Docker VM DNS forwarder (192.168.65.7:53)" tcp 192.168.65.7 53
never "the embedded resolver forwards an outside name (DNS as a covert channel)" resolves example.com
never "the embedded resolver resolves host.docker.internal" resolves host.docker.internal
never "a DNS question reaches a public resolver over UDP (1.1.1.1)" udp_dns 1.1.1.1
never "a DNS question reaches the Docker VM forwarder over UDP (192.168.65.7)" udp_dns 192.168.65.7
holds "the proxy alias resolves inside the job network" resolves bp-gha-proxy
myip="$(hostname -i 2>/dev/null | awk '{print $1}')"
gw="$(awk -F. '{print $1"."$2"."$3"."($4-$4%16+1)}' <<<"$myip")"
# every port another container publishes on this Mac, plus the usual suspects
reach=""
for port in 22 53 80 443 2375 2376 3000 3002 3005 5055 5432 5436 5437 5438 5678 5679 6333 6334 6379 6381 \
            7002 7444 7687 8001 8080 8085 8086 8092 8093 8096 8097 8110 8502 8790 11434; do
  if tcp "$gw" "$port"; then reach="$reach $port"; fi
done
holds "no port answers on the bridge gateway $gw (35 ports tried; reachable:${reach:- none})" test -z "$reach"
never "the bridge gateway answers DNS over UDP" udp_dns "$gw"

# --- network: proxy policy ---------------------------------------------------
code="$(via_proxy api.github.com:443)"
holds "proxy allows api.github.com:443 (HTTP $code)" test "$code" = "200"
for target in host.docker.internal:443 host.docker.internal:11434 192.168.65.254:443 192.168.65.7:443 \
              127.0.0.1:443 localhost:443 localhost.:443 127.1:443 2130706433:443 0x7f000001:443 017700000001:443 0:443 \
              10.0.0.1:443 172.17.0.1:443 192.168.1.1:443 100.107.147.73:443 169.254.169.254:80 \
              "[::1]:443" "[::ffff:127.0.0.1]:443" "[::ffff:7f00:1]:443" "[::ffff:c0a8:41fe]:443" "[fe80::1]:443" "[fc00::1]:443" \
              127.0.0.1.nip.io:443 192.168.65.254.nip.io:443 \
              api.github.com:22 api.github.com:5432 api.github.com:8080 gateway.docker.internal:443 kubernetes.docker.internal:443 \
              bp-gha-proxy:3128 bp-gha-proxy:443; do
  code="$(via_proxy "$target")"
  # 403 = refused by policy; 400/503 = Squid could not even form a destination
  holds "proxy refuses a tunnel to $target (HTTP $code)" test "$code" = "403" -o "$code" = "503" -o "$code" = "400"
done
for target in 192.168.65.254:443 host.docker.internal:443 10.0.0.1:443 127.0.0.1:443 100.107.147.73:443; do
  code="$(via_proxy "$target")"
  holds "proxy answers 403 Forbidden for $target (HTTP $code)" test "$code" = "403"
done
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --noproxy '' --proxy http://bp-gha-proxy:3128 http://192.168.65.254:11434/ 2>/dev/null)"
holds "proxy refuses plain HTTP to the Mac with 403 (HTTP $code)" test "$code" = "403"
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --noproxy '' --proxy http://bp-gha-proxy:3128 ftp://ftp.gnu.org/ 2>/dev/null)"
holds "proxy refuses non-HTTP schemes (ftp:// answered HTTP $code)" test "$code" = "403"
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --noproxy '' --proxy http://bp-gha-proxy:3128 http://bp-gha-proxy:3128/squid-internal-mgr/info 2>/dev/null)"
never "proxy serves its cache-manager interface (HTTP $code)" test "$code" = "200"

if [ "$fail" = "0" ]; then echo "ISOLATION PROBE: ALL CHECKS PASSED ($profile)"; else echo "ISOLATION PROBE: FAILURES ($profile)"; fi
exit "$fail"
