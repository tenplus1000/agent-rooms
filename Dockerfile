FROM python:3.12-slim

WORKDIR /app
# 只有遠端簽章認證（rooms/sigauth.py）用得到；固定大版本，升級要自己決定、測過再升
RUN pip install --no-cache-dir "cryptography~=51.0"
COPY rooms/ ./rooms/

ENV ROOMS_HOST=0.0.0.0 \
    ROOMS_PORT=8775 \
    ROOMS_REMOTE_PORT=8776 \
    ROOMS_DATA=/data

EXPOSE 8775 8776
CMD ["python", "-m", "rooms.server"]
