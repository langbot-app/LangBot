FROM mcr.microsoft.com/playwright:v1.65.2-noble
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv fonts-noto-cjk fonts-noto-color-emoji tini \
    && rm -rf /var/lib/apt/lists/* && python3 -m venv /opt/renderer \
    && /opt/renderer/bin/pip install --no-cache-dir -r requirements.txt
COPY server.py .
USER pwuser
ARG VERSION=dev
ENV RENDERER_VERSION=$VERSION
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["/opt/renderer/bin/python", "server.py"]
