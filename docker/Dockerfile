# WechatOnCloud —— 在浏览器里访问服务端微信
# 基于 linuxserver 的 KasmVNC 基础镜像（多架构 amd64/arm64）：
# 自带 openbox + nginx(3000/3001) + kclient(音频/文件) + s6 服务编排；KasmVNC 本身换成官方发布包（见下方版本锚定）
FROM lscr.io/linuxserver/baseimage-kasmvnc:debianbookworm

# 微信本体不再在构建时下载/安装，改为运行时由面板点击下载、解压到数据卷 /config
#（见 wechat-ctl.sh）。构建时只装：中文字体、语言环境、下载工具，以及微信运行所
# 需的全部系统库（这些需 root/apt，必须 bake 进镜像）。
ENV DEBIAN_FRONTEND=noninteractive

RUN set -eux; \
    # 中文字体（否则界面/消息显示方块）+ 语言环境 + 下载/解压工具
    apt-get update; \
    apt-get install -y --no-install-recommends \
        curl ca-certificates locales dpkg util-linux \
        fonts-wqy-zenhei fonts-wqy-microhei fonts-noto-cjk fonts-noto-color-emoji \
        libnss3 libgbm1 libasound2 libxss1 \
        xz-utils \
        xdotool xclip \
        xwallpaper xsettingsd; \
    sed -i 's/# zh_CN.UTF-8 UTF-8/zh_CN.UTF-8 UTF-8/' /etc/locale.gen; \
    locale-gen; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# 微信运行时需要、但官方 deb 未声明的额外库（单独成层，避免动到上面缓存的安装层）。
# 微信原生版是 Qt 程序，依赖一组 xcb 平台库；libxcb-cursor0 由 Qt 动态 dlopen，ldd 查不到，需主动装。
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        libatomic1 \
        libxdamage1 \
        libxkbcommon-x11-0 \
        libxcb-icccm4 \
        libxcb-image0 \
        libxcb-keysyms1 \
        libxcb-render-util0 \
        libxcb-xkb1 \
        libxcb-cursor0 \
        # WeChatAppEx 是 Chromium 内核，需 GTK3 全家桶 + 一组 X 扩展 + cups
        libgtk-3-0 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libatspi2.0-0 \
        libcups2 \
        libxcomposite1 \
        libxrandr2 \
        libxfixes3 \
        libxtst6 \
        libxshmfence1 \
        libdrm2; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# ⚠️ KasmVNC 版本锚定（移植上游 3642608）：用 Kasm 官方 bookworm 包替换 base 镜像冻结在 2024-12 的旧版，
# 解决 lastActiveAt 致命错误、非正常断线不自动重连、WebSocket 握手溢出，且编码更省 CPU。
ARG KASMVNC_VERSION=1.5.2
ARG KASMVNC_SHA256_AMD64=5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993
ARG KASMVNC_SHA256_ARM64=b847429cbcf95736fdd5c3be682eea38cae4d689f012eec9c2d5f221b175d1c2
ARG TARGETARCH
RUN set -eux; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
      amd64) sha="${KASMVNC_SHA256_AMD64}" ;; \
      arm64) sha="${KASMVNC_SHA256_ARM64}" ;; \
      *) echo "不支持的架构：$arch" >&2; exit 1 ;; \
    esac; \
    deb="/tmp/kasmvncserver_${KASMVNC_VERSION}_${arch}.deb"; \
    curl -fsSL --retry 3 -o "$deb" \
      "https://github.com/kasmtech/KasmVNC/releases/download/v${KASMVNC_VERSION}/kasmvncserver_debian_bookworm_${KASMVNC_VERSION}_${arch}.deb"; \
    echo "${sha}  ${deb}" | sha256sum -c -; \
    rm -f /usr/share/kasmvnc /etc/kasmvnc /usr/lib/kasmvncserver; \
    rm -rf /usr/local/share/kasmvnc /usr/local/lib/kasmvnc /usr/local/bin/KasmVNC; \
    rm -f /usr/local/bin/Xvnc /usr/local/bin/vncserver /usr/local/bin/vncconfig /usr/local/bin/vncpasswd \
          /usr/local/bin/kasmvncpasswd /usr/local/bin/kasmxproxy; \
    mv /etc/apt/sources.list.d/docker.list /etc/apt/sources.list.d/nodesource.list /tmp/ 2>/dev/null || true; \
    apt-get -o Acquire::Languages=none -o Acquire::Retries=3 update; \
    apt-get install -y --no-install-recommends "$deb"; \
    mv /tmp/docker.list /tmp/nodesource.list /etc/apt/sources.list.d/ 2>/dev/null || true; \
    rm -f "$deb"; \
    ln -s /usr/bin/Xkasmvnc /usr/local/bin/Xvnc; \
    ln -s /usr/share/kasmvnc /usr/local/share/kasmvnc; \
    mkdir -p /usr/share/kasmvnc/www/Downloads; \
    chown 1000:1000 /usr/share/kasmvnc/www/Downloads; \
    dpkg-query -W kasmvncserver; \
    test -x /usr/local/bin/Xvnc && test -f /usr/share/kasmvnc/www/index.html; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# 字体/字体配置目录都在会话 HOME=/config 下（数据卷，运行时才挂载），故不在此预建；
# 由 autostart 在启动时按需 mkdir + 建 ~/.local/share/fonts → /config/.fonts 软链（见 docker/autostart）。

ENV LANG=zh_CN.UTF-8 \
    LC_ALL=zh_CN.UTF-8 \
    LIBGL_ALWAYS_SOFTWARE=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=131072 \
    LP_NUM_THREADS=1 \
    NO_AT_BRIDGE=1

# 改 KasmVNC 1.5.x web 客户端（Vite 打包的 assets/ui-*.js）：
#  (1) 默认开启 IME 输入模式
#  (2) IME 合成中的文字不再按 keysym 实时发给远端（由面板无感输入统一经 xdotool 转发）
#  (3) 读浏览器剪贴板 getType() 抛错（kasmtech/KasmVNC#373）不再触发致命浮层
COPY woc-www-patch.sh /woc/
RUN chmod 755 /woc/woc-www-patch.sh && /woc/woc-www-patch.sh

# KasmVNC 不再去取 image/png 剪贴板（移植上游 4436fe1，#165「大于 1M 的图片粘贴卡死」）；
# 同时改 -NeverShared（移植上游 3642608）：同一实例同一时间只保留一条桌面连接，避免 KasmVNC#371 多连接编码缓存泄漏与双 ws 卡死；
# 并将 -RectThreads 0 改为 -RectThreads 1，避免在多核 NAS 上起大量编码线程与额外内存池。
RUN f=/etc/s6-overlay/s6-rc.d/svc-kasmvnc/run; \
    grep -q -- '-DLP_ClipTypes' "$f" || sed -i 's|/usr/local/bin/Xvnc \$DISPLAY \\|/usr/local/bin/Xvnc $DISPLAY -DLP_ClipTypes text/html \\|' "$f"; \
    sed -i 's/-AlwaysShared/-NeverShared/' "$f"; \
    sed -i 's/-RectThreads 0/-RectThreads 1/' "$f"; \
    grep -q -- '/usr/local/bin/Xvnc \$DISPLAY -DLP_ClipTypes text/html \\' "$f"; \
    grep -q -- '-NeverShared \\' "$f"; \
    ! grep -q -- '-AlwaysShared' "$f"; \
    grep -q -- '-RectThreads 1' "$f"; \
    ! grep -q -- '-RectThreads 0' "$f"

# 限制容器内 nginx 为单 worker（默认 auto 在 8 核 NAS 上会起 8 个 worker，多占十几 MiB RSS）。
RUN set -eux; \
    f=/etc/nginx/nginx.conf; \
    sed -i 's/^[[:space:]]*worker_processes[[:space:]]\+auto;/worker_processes 1;/' "$f"; \
    grep -Eq '^[[:space:]]*worker_processes[[:space:]]+1;' "$f"

# 可选禁用音频（WOC_DISABLE_AUDIO=1，默认 0）：让 svc-kclient 与 svc-pulseaudio 直接驻留 sleep infinity
# （与 base 镜像中 svc-cron/svc-docker 一致，~0.4 MiB），避免起 Node kclient 与 PulseAudio，
# 且避免 svc-kclient 在禁用 pulseaudio 时死等 /defaults/pid。配合 04-woc-audio 让 nginx 直出 /vnc/。
RUN set -eux; \
    for f in /etc/s6-overlay/s6-rc.d/svc-kclient/run /etc/s6-overlay/s6-rc.d/svc-pulseaudio/run; do \
      grep -q 'WOC_DISABLE_AUDIO' "$f" || sed -i '1a if [ "${WOC_DISABLE_AUDIO:-0}" = "1" ]; then exec sleep infinity; fi' "$f"; \
      grep -q 'WOC_DISABLE_AUDIO' "$f"; \
    done

# Openbox 默认把所有窗口强制最大化。微信小程序窗口（WeChatAppEx 进程，无 WM_CLASS）被拉成整屏后，
# 小程序按 rpx 随窗口宽度等比放大，元件变得巨大（用电脑浏览器连也像手机缩放）。
# 追加一条规则：无 class 的 normal 窗口不最大化，让小程序按自己的默认手机尺寸开窗；
# 主窗口 class=wechat 等仍保持最大化。断言规则已写入，否则构建失败。
RUN set -eux; \
    f=/etc/xdg/openbox/rc.xml; \
    sed -i 's#<application class="\*"><maximized>yes</maximized></application>#&<application class="" type="normal"><maximized>no</maximized></application>#' "$f"; \
    grep -q 'application class="" type="normal"' "$f"

# 微信下载/解压控制脚本（运行时由面板经 docker exec 触发，状态写入数据卷 /config/.woc-state）
COPY wechat-ctl.sh /woc/wechat-ctl.sh
RUN chmod 755 /woc/wechat-ctl.sh

# v1.2.0 多应用：应用定义（app-defs.sh，被 autostart/app-ctl 引用）+ 通用安装/状态控制（app-ctl.sh，
# 微信委托回 wechat-ctl.sh、其它应用各自实现）。app-defs.sh 是被 source 的、不需可执行位。
COPY app-defs.sh app-ctl.sh /woc/
RUN chmod 644 /woc/app-defs.sh && chmod 755 /woc/app-ctl.sh

# openbox 会话启动时执行此脚本：等待微信就绪 + 常驻拉起微信 + 最小化自动复原看守
COPY autostart /defaults/autostart
RUN chmod 755 /defaults/autostart

# 启动钩子（00）：给每个实例唯一且持久的 machine-id，避免所有实例共用镜像里烤死的同一个，
# 触发腾讯"设备农场"风控导致登录即被强制退出。须在 autostart（拉起微信）之前执行，故用 00 前缀。
COPY woc-identity.sh /custom-cont-init.d/00-woc-identity
RUN chmod 755 /custom-cont-init.d/00-woc-identity

# 启动钩子（01）：每次启动用镜像内最新 autostart 覆盖数据卷旧副本（否则旧实例升级后用不上新逻辑）
COPY woc-update-autostart /custom-cont-init.d/01-woc-autostart
RUN chmod 755 /custom-cont-init.d/01-woc-autostart

# 启动钩子（02）：把容器环境 WOC_APP_TYPE 写入 /config/.woc-app，供 autostart 选择启动哪个应用。
# 须在 autostart 之前执行；缺 WOC_APP_TYPE 则不写 → autostart 回退微信（向后兼容）。
COPY woc-app-init.sh /custom-cont-init.d/02-woc-app
RUN chmod 755 /custom-cont-init.d/02-woc-app

# 启动钩子（03）：清掉非正常退出（断电 / 强杀）残留的 X 显示锁，否则 Xvnc 可能误判显示被占用而起不来（上游 54f80e1）。
COPY woc-xlock.sh /custom-cont-init.d/03-woc-xlock
RUN chmod 755 /custom-cont-init.d/03-woc-xlock

# 启动钩子（04）：WOC_DISABLE_AUDIO=1 时改写 nginx 令 /vnc/ 直出静态文件、/audio/ 返回 503；未开启时不改 nginx。
COPY woc-audio.sh /custom-cont-init.d/04-woc-audio
RUN chmod 755 /custom-cont-init.d/04-woc-audio

# 桌面会话入口：停止容器时先让应用正常退出，再让 s6 去停 Xvnc（上游 85a9730）。
# S6_SERVICES_GRACETIME 给应用正常退出留足时间；面板 STOP_GRACE_SEC=15 比它长。
COPY woc-startwm.sh /defaults/startwm.sh
RUN chmod 755 /defaults/startwm.sh && grep -q graceful_stop /defaults/startwm.sh
ENV S6_SERVICES_GRACETIME=10000

# 3000 = HTTP web 客户端, 3001 = HTTPS
EXPOSE 3000 3001
