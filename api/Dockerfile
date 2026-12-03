# REST API (FastAPI + uvicorn) için hafif imaj. dbt/Airflow bağımlılıkları gerekmez.
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements-api.txt .
RUN pip install --no-cache-dir -r requirements-api.txt
COPY src ./src
RUN useradd --create-home bvt
USER bvt
EXPOSE 8000
CMD ["uvicorn", "bvt.api:app", "--host", "0.0.0.0", "--port", "8000"]
