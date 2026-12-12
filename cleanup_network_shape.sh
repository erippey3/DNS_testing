#!/bin/bash
set -euo pipefail

export PATH=/usr/sbin:/usr/bin:/sbin:/bin

IFACE=enp6s0
IFB=ifb-dns

# Stop redirecting incoming traffic first
tc qdisc del dev "$IFACE" ingress 2>/dev/null || true

# Remove upload shaping
tc qdisc del dev "$IFACE" root 2>/dev/null || true

# Remove download shaping and virtual interface
if ip link show "$IFB" >/dev/null 2>&1; then
    tc qdisc del dev "$IFB" root 2>/dev/null || true
    ip link set "$IFB" down
    ip link del "$IFB"
fi

echo "Network shaping removed"