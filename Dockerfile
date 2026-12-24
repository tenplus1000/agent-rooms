FROM python:3.12-slim

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libsodium23 && rm -rf /var/lib/apt/lists/*
# Remote authentication, Web Push and optional FCM HTTP v1.
RUN pip install --no-cache-dir "cryptography~=51.0" "google-auth[requests]>=2.40,<3"
COPY rooms/ ./rooms/

ENV ROOMS_HOST=0.0.0.0 \
    ROOMS_PORT=8775 \
    ROOMS_REMOTE_PORT=8776 \
    ROOMS_DATA=/data

EXPOSE 8775 8776
CMD ["python", "-m", "rooms.server"]
