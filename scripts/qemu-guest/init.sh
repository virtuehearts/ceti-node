#!/bin/sh
# CETI QEMU guest init: mounts, 9p shares, then the guest agent.
# The guest sees ONLY two host directories (workspace + control)
# through virtio-9p; everything else is the guest rootfs.
/bin/busybox --install -s /bin 2>/dev/null
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null || mdev -s
mkdir -p /workspace /control /tmp
mount -t tmpfs tmpfs /tmp
MODDIR=$(echo /lib/modules/*-virt)
for m in kernel/fs/netfs/netfs.ko kernel/net/9p/9pnet.ko \
         kernel/net/9p/9pnet_virtio.ko kernel/fs/9p/9p.ko; do
  insmod "$MODDIR/$m" || echo "insmod failed: $m"
done
ls /sys/bus/virtio/devices/ 2>/dev/null
mount -t 9p -o trans=virtio,version=9p2000.L workspace /workspace \
  || echo "9p workspace mount failed"
mount -t 9p -o trans=virtio,version=9p2000.L control /control \
  || echo "9p control mount failed"
# Network: only when QEMU gave us a NIC (policy-permitted jobs
# get -nic user; everyone else gets -nic none and no interface
# exists, so network tools fail cleanly). Slirp user-net
# provides DHCP + NAT; configure from DHCP with a static
# slirp fallback.
for name in failover.ko net_failover.ko virtio_net.ko; do
  for m in $(find "$MODDIR" -name "$name" 2>/dev/null); do
    insmod "$m" 2>/dev/null
  done
done
IFACE=""
for d in /sys/class/net/*; do
  n=$(basename "$d")
  [ "$n" != "lo" ] && IFACE="$n" && break
done
if [ -n "$IFACE" ]; then
  cat > /tmp/udhcpc.script <<'EOS'
#!/bin/sh
case "$1" in
  bound|renew)
    ip addr add "$ip/$mask" dev "$interface" 2>/dev/null \
      || ip addr add "$ip/24" dev "$interface" 2>/dev/null
    ip link set "$interface" up
    [ -n "$router" ] && ip route add default via "$router" \
      dev "$interface" 2>/dev/null
    : > /etc/resolv.conf
    for ns in $dns; do echo "nameserver $ns" >> /etc/resolv.conf; done
    ;;
esac
EOS
  chmod +x /tmp/udhcpc.script
  ip link set "$IFACE" up 2>/dev/null
  if ! udhcpc -i "$IFACE" -n -q -t 8 -s /tmp/udhcpc.script 2>/dev/null; then
    ip addr add 10.0.2.15/24 dev "$IFACE" 2>/dev/null
    ip route add default via 10.0.2.2 dev "$IFACE" 2>/dev/null
    echo "nameserver 10.0.2.3" > /etc/resolv.conf
  fi
  echo "network up on $IFACE"
fi
exec python3 /usr/local/bin/ceti-guest-agent.py
