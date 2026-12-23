FROM python:3.13-slim
WORKDIR /srv
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[redis,otel]" && useradd --system --no-create-home cabin && mkdir /data && chown cabin /data
USER cabin
EXPOSE 8700
HEALTHCHECK --interval=15s --timeout=3s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8700/health', timeout=2)"]
CMD ["pointsman", "serve", "-f", "/srv/pointsman.yaml", "--host", "0.0.0.0"]
