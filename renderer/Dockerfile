FROM python:3.12-slim-trixie
WORKDIR /app
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 fonts-noto-cjk fonts-noto-color-emoji tini \
    && pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* && useradd --create-home renderer
COPY server.py .
USER renderer
ARG VERSION=dev
ENV RENDERER_VERSION=$VERSION
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["python", "server.py"]
