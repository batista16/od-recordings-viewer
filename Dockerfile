# One image for Docker and the Home Assistant add-on (amd64 and arm64).
#   docker run -p 8099:8099 -v /path/to/footage:/footage:ro -v odv-data:/data \
#     -e TZ=Europe/Amsterdam ghcr.io/batista16/od-recordings-viewer
# Under Home Assistant the Supervisor writes /data/options.json and the entrypoint uses it;
# otherwise /config/config.json if mounted, else /footage as a single local source.
FROM python:3.12-alpine
ARG BUILD_VERSION=dev
LABEL io.hass.type="addon" \
      io.hass.version="${BUILD_VERSION}" \
      org.opencontainers.image.title="SafeKeep Viewer for OverDrive" \
      org.opencontainers.image.source="https://github.com/batista16/od-recordings-viewer" \
      org.opencontainers.image.licenses="MIT"
RUN apk add --no-cache ffmpeg tzdata
WORKDIR /app
COPY odviewer ./odviewer
COPY overlay ./overlay
COPY upstream ./upstream
COPY LICENSE NOTICE ./
COPY hosting/docker/default-config.json /app/default-config.json
COPY hosting/docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 8099
VOLUME ["/data"]
ENTRYPOINT ["/entrypoint.sh"]
