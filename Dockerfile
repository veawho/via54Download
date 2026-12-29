FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY . .

RUN useradd --create-home --uid 10001 mcp \
    && mkdir -p /downloads \
    && chown -R mcp:mcp /app /downloads

USER mcp

# MCP stdio server: JSON-RPC on stdout, logs on stderr.
# --dir sets the default download target inside the container.
CMD ["python", "-m", "via54dl.mcp_server", "--dir", "/downloads"]