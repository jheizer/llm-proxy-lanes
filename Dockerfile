FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY llm_proxy ./llm_proxy

LABEL org.opencontainers.image.source=https://github.com/jheizer/llm-proxy-lanes

ENV PORT=8111 \
    UPSTREAM=http://127.0.0.1:8080

EXPOSE 8111

CMD ["sh", "-c", "uvicorn llm_proxy.app:app --host 0.0.0.0 --port ${PORT}"]
