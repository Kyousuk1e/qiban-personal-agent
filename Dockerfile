FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 QIBAN_BIND_HOST=0.0.0.0
WORKDIR /app
COPY pyproject.toml README.md ./
COPY qiban ./qiban
RUN pip install --no-cache-dir . && useradd --uid 10001 --create-home qiban && mkdir -p data workspace && chown -R qiban:qiban /app
USER qiban
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4317/health',timeout=4)"
CMD ["python", "-m", "qiban"]
