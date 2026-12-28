# 陌生人的瀏覽器，和「邀請人」那台：都不在陌生人的電腦裡面，陌生人的電腦才保持乾淨
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk libsodium23 openssl git && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "playwright==1.55.0" "cryptography~=51.0" "google-auth[requests]>=2.40,<3" \
    && playwright install --with-deps --only-shell chromium
