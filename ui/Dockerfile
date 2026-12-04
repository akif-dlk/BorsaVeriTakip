# Streamlit arayüzü için hafif imaj. Veritabanı sürücüsü gerekmez: veri REST API'den gelir.
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false STREAMLIT_SERVER_HEADLESS=true
WORKDIR /app
COPY requirements-ui.txt .
RUN pip install --no-cache-dir -r requirements-ui.txt
COPY src ./src
RUN useradd --create-home bvt
USER bvt
EXPOSE 8501
CMD ["streamlit", "run", "src/bvt/dashboard/app.py", "--server.address=0.0.0.0", "--server.port=8501"]
