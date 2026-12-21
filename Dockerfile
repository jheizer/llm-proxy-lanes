FROM python:3.12-slim

WORKDIR /app

# Single dependency source: pyproject.toml (version comes from llm_proxy_lanes/__init__.py)
COPY pyproject.toml ./
COPY llm_proxy_lanes ./llm_proxy_lanes
ARG VERSION=unknown
ARG COMMIT=unknown
# Bake git metadata into the dashboard before installing the package.
RUN python -c "import os; from pathlib import Path; p=Path('llm_proxy_lanes/static/dashboard.html'); s=p.read_text(); v=os.environ.get('VERSION','unknown'); c=os.environ.get('COMMIT','unknown'); url='https://github.com/jheizer/llm-proxy-lanes'+(('/commit/'+c) if c!='unknown' else ''); p.write_text(s.replace('__VERSION__',v).replace('__COMMIT_URL__',url))"
RUN pip install --no-cache-dir .

LABEL org.opencontainers.image.source=https://github.com/jheizer/llm-proxy-lanes

ENV PORT=8111

EXPOSE 8111

CMD ["sh", "-c", "uvicorn llm_proxy_lanes.app:app --host 0.0.0.0 --port ${PORT}"]
