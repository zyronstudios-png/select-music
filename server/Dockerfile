FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -U yt-dlp
WORKDIR /app
COPY server.py /app/server.py
# yt-dlp breaks when YouTube changes, so refresh it on every start
CMD ["sh", "-c", "pip install --no-cache-dir -U yt-dlp >/dev/null 2>&1; exec python /app/server.py"]
