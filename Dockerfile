FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data COOKIE_SECURE=true
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py sap_adapter.py sample_employees.csv ./
COPY static ./static
COPY templates/source ./templates/source
CMD ["sh","-c","exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
