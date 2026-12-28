# 陌生人的電腦：剛裝好的 Ubuntu，加上 README「1. 準備」要求的東西，沒有別的。
# 不能從這台主機放任何 repo、設定或資料進來；公開版內容由 check.py 在開機後用 git bundle 交給它。
FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus dbus-user-session libpam-systemd polkitd sudo locales \
      git curl ca-certificates python3 bsdutils iproute2 iptables \
      docker.io docker-compose-v2 docker-buildx \
    && locale-gen en_US.UTF-8 && rm -rf /var/lib/apt/lists/*
# 容器跟主機共用核心：會改到整台機器的服務一律不准跑。systemd-binfmt 會清掉 WSL 的 Windows 互通（wsl.exe、explorer.exe 全失效）
RUN systemctl mask systemd-binfmt.service proc-sys-fs-binfmt_misc.automount proc-sys-fs-binfmt_misc.mount \
      systemd-sysctl.service systemd-modules-load.service systemd-udevd.service systemd-udev-trigger.service \
      systemd-timesyncd.service systemd-resolved.service systemd-networkd.service \
      console-getty.service getty@.service e2scrub_reap.service
RUN (userdel -r ubuntu || true) && useradd -m -u 1000 -s /bin/bash -G docker alex
# 替身：真的 Claude／Codex 要登入帳號，終端機和檔案管理員要有桌面
COPY claude codex /usr/local/bin/
COPY x-terminal-emulator xdg-open /usr/local/bin/
RUN chmod 755 /usr/local/bin/*
VOLUME ["/var/lib/docker", "/var/lib/containerd"]
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
