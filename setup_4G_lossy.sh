#!/bin/bash
set -euo pipefail

export PATH=/usr/sbin:/usr/bin:/sbin:/bin

# Network interfaces
IFACE=enp6s0
IFB=ifb-dns

# Network characteristics
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380139
# same as original 4G study
UPLOAD=7.44mbit
DOWNLOAD=22.1mbit
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380169
# 53.3 ms - ~3ms preexisting delay is 50. 25ms times two ways of delay is ~53.3 ms.
DELAY=25ms
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380139
# same jitter as original study 
JITTER=1ms
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380139
# same as original 4G study
LOSS=0.65%
LIMIT=10000

# Initialize virtual ingress interface
modprobe ifb

if ! ip link show "$IFB" >/dev/null 2>&1; then
    ip link add "$IFB" type ifb
fi

ip link set "$IFB" up

# Configure upload shaping
tc qdisc replace dev "$IFACE" root handle 1: netem \
    delay "$DELAY" "$JITTER" distribution normal \
    loss "$LOSS" \
    rate "$UPLOAD" \
    limit "$LIMIT"

# Configure download shaping
tc qdisc replace dev "$IFB" root handle 1: netem \
    delay "$DELAY" "$JITTER" distribution normal \
    loss "$LOSS" \
    rate "$DOWNLOAD" \
    limit "$LIMIT"

# Redirect incoming traffic through IFB
tc qdisc replace dev "$IFACE" handle ffff: ingress

tc filter replace dev "$IFACE" parent ffff: \
    protocol all pref 10 matchall \
    action mirred egress redirect dev "$IFB"

echo "4G lossy network shaping enabled"