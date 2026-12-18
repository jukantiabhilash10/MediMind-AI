# MediMind — production container image
FROM python:3.12-slim

# Tesseract is a system binary (not a pip package) required for the real
# OCR medicine-photo scanning feature. The app degrades gracefully without
# it, but you want it installed for the full feature set.
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as a non-root user
RUN useradd --create-home appuser && chown -R appuser:appuser /app
USER appuser

ENV PORT=5000
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT}/health', timeout=4)" || exit 1

# 2 workers x 4 threads is a reasonable default for a small deployment;
# tune based on your host's CPU/memory. Increase --timeout if OCR scans on
# large photos are timing out.
CMD ["sh", "-c", "gunicorn wsgi:app --bind 0.0.0.0:${PORT} --workers 2 --threads 4 --timeout 120"]
