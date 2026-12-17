# Optional local SIP gateway. chan_websocket JSON control requires >=22.8.0.
# Pin the source and verify its published SHA-256; no credentials at build time.
FROM debian:bookworm-slim AS build
ARG ASTERISK_VERSION=22.12.0
ARG ASTERISK_SHA256=f8b2ba98aac6c4ff3376bc0a2868bea6ed577ca684efb7ec739ae6e8ce6e35e2
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential pkg-config ca-certificates curl bzip2 \
    libedit-dev libjansson-dev libsqlite3-dev libssl-dev libxml2-dev uuid-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl --fail --location --retry 3 \
      "https://downloads.asterisk.org/pub/telephony/asterisk/asterisk-${ASTERISK_VERSION}.tar.gz" \
      --output asterisk.tar.gz \
    && printf '%s  asterisk.tar.gz\n' "$ASTERISK_SHA256" | sha256sum --check - \
    && tar -xzf asterisk.tar.gz --strip-components=1 \
    && ./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/var \
         --with-pjproject-bundled --libdir=/usr/lib \
    && make menuselect.makeopts \
    && menuselect/menuselect --disable BUILD_NATIVE \
         --enable chan_websocket --enable chan_pjsip \
         --enable res_ari --enable res_ari_channels --enable res_ari_bridges \
         --enable res_http_websocket menuselect.makeopts \
    && make -j2 \
    && make install DESTDIR=/install \
    && test -f /install/usr/lib/asterisk/modules/chan_websocket.so \
    && test -f /install/usr/lib/asterisk/modules/chan_pjsip.so \
    && test -f /install/usr/lib/asterisk/modules/res_ari_channels.so \
    && if [ -d /install/var/run ] && [ ! -L /install/var/run ]; then \
         mkdir -p /install/run \
         && cp -a /install/var/run/. /install/run/ \
         && rm -rf /install/var/run; \
       fi

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 libedit2 libjansson4 libsqlite3-0 libssl3 libxml2 libuuid1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 asterisk \
    && useradd --uid 10001 --gid asterisk --no-create-home --shell /usr/sbin/nologin asterisk
COPY --from=build /install/ /
COPY docker/fritzbox/configure.py /usr/local/lib/smitline-fritzbox/configure.py
RUN mkdir -p /run/asterisk && chown 10001:10001 /run/asterisk
USER 10001:10001
ENTRYPOINT ["python3", "/usr/local/lib/smitline-fritzbox/configure.py"]
