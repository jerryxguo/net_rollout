# One image for the rollout (net_rollout) and the device lab (net_lab).
FROM python:3.13-slim AS build
RUN pip install --no-cache-dir uv==0.13.6   # pinned, same version as the lockfile was made with
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin netops
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY lab ./lab
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001
CMD ["net_rollout", "--help"]
