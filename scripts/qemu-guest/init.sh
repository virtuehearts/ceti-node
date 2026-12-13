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
exec python3 /usr/local/bin/ceti-guest-agent.py
