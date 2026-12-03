FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && install -d -o 10001 -g 10001 /data
COPY main.py storage.py provision.py ota.py /app/server/

USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["uvicorn", "server.main:app_from_env", "--factory", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets", "--ws-max-size", "32768", "--ws-max-queue", "8", "--no-access-log"]
