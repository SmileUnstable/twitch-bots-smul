FROM ubuntu:22.04

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        libpulse0 \
        libpulse-dev \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY valheim/start-valheim.sh /usr/local/bin/start-valheim
RUN chmod 755 /usr/local/bin/start-valheim

WORKDIR /server
STOPSIGNAL SIGINT
ENTRYPOINT ["/usr/local/bin/start-valheim"]
