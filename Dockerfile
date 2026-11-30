FROM python:3.12-slim

WORKDIR /app

# Single dependency source: pyproject.toml (version comes from llm_proxy_lanes/__init__.py)
COPY pyproject.toml ./
COPY llm_proxy_lanes ./llm_proxy_lanes
RUN pip install --no-cache-dir .

LABEL org.opencontainers.image.source=https://github.com/jheizer/llm-proxy-lanes

ENV PORT=8111

EXPOSE 8111

CMD ["sh", "-c", "uvicorn llm_proxy_lanes.app:app --host 0.0.0.0 --port ${PORT}"]
