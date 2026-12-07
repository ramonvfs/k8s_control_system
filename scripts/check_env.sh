#!/usr/bin/env bash
# Read-only pre-flight check for a data collection run.
#
#   scripts/check_env.sh [--role gen|node] [--max-offset-ms MS] [host ...]
#
# Without hosts, checks this machine. With hosts, runs the same checks on each
# one over ssh (no install needed there) and also checks that all of them
# follow the same chrony reference (WARN if not).
#
#   gen  (load generator): ephemeral port range, tcp_tw_reuse, tcp_timestamps,
#                          TIME_WAIT sockets, clock sync.
#   node (cluster node):   conntrack usage, clock sync.
#
# Nothing is changed; fixes are in docs/architecture.md (port exhaustion, clocks).
# Exit status: 0 if no FAIL, 1 otherwise.

set -u

ROLE=gen
MAX_OFFSET_MS=1
MIN_PORTS=60000          # "1024 65535" gives 64 512
LOCAL_ONLY=0
HOSTS=()

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --role) ROLE="$2"; shift 2 ;;
        --max-offset-ms) MAX_OFFSET_MS="$2"; shift 2 ;;
        --local) LOCAL_ONLY=1; shift ;;
        -h|--help) usage ;;
        -*) echo "unknown option: $1" >&2; usage ;;
        *) HOSTS+=("$1"); shift ;;
    esac
done
case "$ROLE" in gen|node) ;; *) echo "--role must be gen or node" >&2; exit 2 ;; esac

FAILS=0
HOST=$(hostname -s)

report() {  # status check detail
    printf '%-12s %-4s %-20s %s\n' "$HOST" "$1" "$2" "$3"
    [ "$1" = FAIL ] && FAILS=$((FAILS + 1))
    return 0
}

sysctl_get() { cat "/proc/sys/${1//.//}" 2>/dev/null; }

check_ports() {
    local range lo hi n
    range=$(sysctl_get net.ipv4.ip_local_port_range)
    read -r lo hi <<<"$range"
    n=$((hi - lo + 1))
    if [ "$n" -ge "$MIN_PORTS" ]; then
        report OK ip_local_port_range "$lo-$hi ($n ports)"
    else
        report FAIL ip_local_port_range "$lo-$hi ($n ports, ~$((n / 60)) new conn/s); want 1024 65535"
    fi

    local reuse ts
    reuse=$(sysctl_get net.ipv4.tcp_tw_reuse)
    if [ "$reuse" = 1 ]; then
        report OK tcp_tw_reuse 1
    else
        report FAIL tcp_tw_reuse "$reuse (2 = loopback only); want 1"
    fi

    ts=$(sysctl_get net.ipv4.tcp_timestamps)
    if [ "$ts" = 1 ]; then
        report OK tcp_timestamps 1
    else
        report FAIL tcp_timestamps "$ts; tcp_tw_reuse needs 1"
    fi

    if command -v ss >/dev/null; then
        report INFO time_wait "$(ss -Htan state time-wait | wc -l) sockets"
    fi
}

check_conntrack() {
    local count max
    count=$(sysctl_get net.netfilter.nf_conntrack_count)
    max=$(sysctl_get net.netfilter.nf_conntrack_max)
    if [ -z "$count" ] || [ -z "$max" ]; then
        report INFO nf_conntrack "module not loaded"
        return
    fi
    if [ $((count * 100)) -ge $((max * 80)) ]; then
        report WARN nf_conntrack "$count / $max (>= 80%)"
    else
        report OK nf_conntrack "$count / $max"
    fi
}

check_clock() {
    if ! command -v chronyc >/dev/null; then
        local sync
        sync=$(timedatectl show -p NTPSynchronized --value 2>/dev/null)
        report FAIL chrony "chronyc not found (NTPSynchronized=${sync:-unknown}); install chrony"
        return
    fi

    local line
    if ! line=$(chronyc -c tracking 2>/dev/null) || [ -z "$line" ]; then
        report FAIL chrony "chronyd not running"
        return
    fi

    # -c fields: 1 ref id, 2 ref name, 3 stratum, 5 system time offset (s), 14 leap status
    local refid refname stratum offset leap
    IFS=, read -r refid refname stratum _ offset _ _ _ _ _ _ _ _ leap <<<"$line"

    if [ "$leap" != Normal ] || [ "$refid" = 00000000 ] || [ "$refid" = 7F7F0101 ]; then
        report FAIL chrony_sync "not synchronised (leap=$leap ref=$refid)"
        return
    fi

    local offset_ms
    offset_ms=$(awk -v o="$offset" 'BEGIN { o = o < 0 ? -o : o; printf "%.3f", o * 1000 }')
    if awk -v a="$offset_ms" -v m="$MAX_OFFSET_MS" 'BEGIN { exit !(a <= m) }'; then
        report OK chrony_offset "${offset_ms} ms (stratum $stratum)"
    else
        report FAIL chrony_offset "${offset_ms} ms > ${MAX_OFFSET_MS} ms"
    fi
    report INFO chrony_ref "$refname ($refid)"
    echo "REF $HOST $refname"
}

run_local() {
    if [ "$ROLE" = gen ]; then check_ports; else check_conntrack; fi
    check_clock
    [ "$FAILS" -eq 0 ]
}

if [ "$LOCAL_ONLY" = 1 ]; then   # invoked over ssh: keep REF lines for the caller
    run_local
    exit $?
fi
if [ "${#HOSTS[@]}" -eq 0 ]; then
    run_local | grep -v '^REF '
    exit "${PIPESTATUS[0]}"
fi

# Remote mode: run this script on each host and compare chrony references.
status=0
refs=""
for h in "${HOSTS[@]}"; do
    out=$(ssh -o BatchMode=yes -o ConnectTimeout=5 "$h" \
            bash -s -- --local --role "$ROLE" --max-offset-ms "$MAX_OFFSET_MS" <"$0" 2>&1)
    rc=$?
    if [ "$rc" -eq 255 ]; then
        printf '%-12s %-4s %-20s %s\n' "$h" FAIL ssh "$(tail -n1 <<<"$out")"
        status=1
        continue
    fi
    [ "$rc" -ne 0 ] && status=1
    grep -v '^REF ' <<<"$out"
    refs+=$(grep '^REF ' <<<"$out")$'\n'
done

n_refs=$(awk 'NF { print $3 }' <<<"$refs" | sort -u | wc -l)
if [ "$n_refs" -gt 1 ]; then
    # WARN, not FAIL: a host that is itself the LAN time server follows its
    # upstream, so its reference differs from its clients' by design.
    echo "WARN: hosts follow different chrony references (fine if one of them serves the others):"
    awk 'NF { printf "  %s -> %s\n", $2, $3 }' <<<"$refs"
fi
exit "$status"
