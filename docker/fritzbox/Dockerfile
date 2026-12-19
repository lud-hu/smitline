# Optional local SIP gateway. chan_websocket JSON control requires Asterisk >=22.8.0.
# Prebuilt community image (github.com/andrius/asterisk, MIT), pinned by digest so it
# cannot change unnoticed. Bump tag and digest together. No credentials at build time.
FROM andrius/asterisk:22.12.0-alpine@sha256:2d8045c14e6814c8f815490107f14bb3f9eb52525155bb0fa6c26ac6cd8c7094
RUN apk add --no-cache python3 \
    && for module in chan_websocket chan_pjsip res_ari_channels res_ari_bridges res_http_websocket; do \
         test -f /usr/lib/asterisk/modules/$module.so || { echo "missing $module" >&2; exit 1; }; \
       done \
    && addgroup -g 10001 smitline \
    && adduser -D -H -u 10001 -G smitline -s /sbin/nologin smitline \
    && mkdir -p /run/asterisk && chown 10001:10001 /run/asterisk
COPY docker/fritzbox/configure.py /usr/local/lib/smitline-fritzbox/configure.py
USER 10001:10001
# The base image's health check assumes /etc/asterisk; ours renders config under /run.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=12 \
  CMD ["asterisk", "-C", "/run/asterisk/config/asterisk.conf", "-rx", "core show uptime"]
ENTRYPOINT ["python3", "/usr/local/lib/smitline-fritzbox/configure.py"]
