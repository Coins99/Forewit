FROM ghcr.io/astral-sh/uv:0.12.7@sha256:95f2aa1fe59274951cfe9b0cbc7972e879ff1004bc8945d130a32eb0dbd85945 AS uv
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/forewit/demo
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONPATH=/opt/forewit/src:/opt/forewit \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FOREWIT_DEMO_DOCKER=1
COPY demo/pyproject.toml demo/uv.lock ./
RUN uv sync --locked --no-dev --no-cache && mkdir -p /state /receiver /authority && chown 10001:10001 /state /receiver /authority
COPY src/mailbrief ../src/mailbrief
COPY scripts/forewit_eval/walkthrough.py scripts/forewit_eval/Forewit_Task_Scenarios.json ../scripts/forewit_eval/
COPY demo/forewit_demo ./forewit_demo
USER 10001:10001
ENTRYPOINT ["/opt/forewit/demo/.venv/bin/python", "-m", "forewit_demo"]
CMD ["api"]
