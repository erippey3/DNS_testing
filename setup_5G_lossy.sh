#!/bin/bash
set -euo pipefail

export PATH=/usr/sbin:/usr/bin:/sbin:/bin

# Network interfaces
IFACE=enp6s0
IFB=ifb-dns

# Network characteristics
# https://insights.opensignal.com/reports/2024/01/usa/mobile-network-experience
# Average of 3 mobile networks to 2 sig figs
UPLOAD=17mbit
DOWNLOAD=150mbit
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380169
# 27.4 - ~3ms preexisting delay is 24. 12ms times two ways of delay is 24ms.
DELAY=12ms
# https://dl.acm.org/doi/epdf/10.1145/3366423.3380139
# same jitter as original study 
JITTER=1ms
# https://ieeexplore.ieee.org/abstract/document/9524600
# loss is same as this study under heavy bandwidth usage +1.5% same as original 
# study
LOSS=0.302%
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

echo "5G lossy network shaping enabled"