FROM cloudflare/cloudflared:2026.12.2 AS cloudflared

FROM python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata libgomp1 libssl3 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r homelink && useradd -r -g homelink -d /tmp -s /usr/sbin/nologin homelink
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY get_engine.py /tmp/get_engine.py
RUN python /tmp/get_engine.py && rm /tmp/get_engine.py
COPY --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared
COPY wireguard/homelink-wireguard-* wireguard/SHA256SUMS /tmp/wireguard/
COPY turn/homelink-turn-* turn/SHA256SUMS /tmp/turn/
RUN arch=$(uname -m | sed 's/x86_64/amd64/; s/aarch64/arm64/') \
    && for name in wireguard turn; do (cd /tmp/$name && sha256sum -c SHA256SUMS && install -m 755 "homelink-$name-$arch" "/usr/local/bin/homelink-$name") || exit 1; done \
    && rm -rf /tmp/wireguard /tmp/turn
WORKDIR /app
COPY hl ./hl
COPY web ./web
COPY start.sh ./
RUN chmod -R a+rX /app && chmod 755 /app/start.sh
EXPOSE 8099 8098 10220 51820/udp 3478/udp 3478/tcp
CMD ["/app/start.sh"]
