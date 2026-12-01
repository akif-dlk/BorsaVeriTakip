# Streaming servisleri (producer; Gün 16'da consumer) için hafif imaj. Kod imaja kopyalanır.
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
RUN useradd --create-home bvt
USER bvt
