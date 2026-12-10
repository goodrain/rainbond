ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG RUN_OWNER
ARG TOOL_LOCK_SHA256
LABEL io.rainbond.acceptance.container-run=${RUN_OWNER}
LABEL io.rainbond.acceptance.tool-lock-sha256=${TOOL_LOCK_SHA256}
COPY ubuntu.sources /etc/apt/sources.list.d/ubuntu.sources
COPY bootstrap-ca.crt /tmp/bootstrap-ca.crt
COPY apt-packages.txt /tmp/apt-packages.txt
COPY tool-lock.json /opt/rainbond-acceptance-tools/tool-lock.json
RUN rm -f /etc/apt/sources.list \
 && find /etc/apt/sources.list.d -maxdepth 1 -type f ! -name ubuntu.sources -delete \
 && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::https::CaInfo=/tmp/bootstrap-ca.crt -o Acquire::Check-Valid-Until=false -o Acquire::AllowInsecureRepositories=false update \
 && xargs -r env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::https::CaInfo=/tmp/bootstrap-ca.crt -o APT::Get::AllowUnauthenticated=false install --yes --no-install-recommends < /tmp/apt-packages.txt \
 && LC_ALL=C dpkg-query -W -f='${Package}=${Version}\n' | LC_ALL=C sort > /opt/rainbond-acceptance-tools/dpkg-packages.txt \
 && rm -rf /var/lib/apt/lists/* /tmp/bootstrap-ca.crt /tmp/apt-packages.txt \
 && systemctl mask apt-daily.service apt-daily.timer apt-daily-upgrade.service apt-daily-upgrade.timer \
 && rm -f /etc/machine-id && touch /etc/machine-id
COPY helm /usr/local/bin/helm
RUN chmod 0755 /usr/local/bin/helm \
 && printf '%s\n' '#!/bin/sh' 'set -eu' 'mount -o remount,rw /sys/fs/cgroup' 'exec /sbin/init' > /usr/local/sbin/acceptance-init \
 && chmod 0755 /usr/local/sbin/acceptance-init
ENV container=docker
STOPSIGNAL SIGRTMIN+3
ENTRYPOINT ["/usr/local/sbin/acceptance-init"]
