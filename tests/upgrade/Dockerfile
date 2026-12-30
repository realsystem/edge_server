# A server like the real ones: Ubuntu with systemd and a sudo user. The deploy script installs the rest.
FROM ubuntu:26.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    systemd systemd-sysv dbus sudo curl ca-certificates git python3 openssl iproute2 iptables kmod \
    && useradd -m -s /bin/bash edge && echo "edge ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/edge
STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
