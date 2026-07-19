FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# /data persists FastMCP's OAuth client registrations across restarts —
# mount a volume there or connected clients must re-authorize after redeploys.
RUN useradd -r -u 10001 mcp && mkdir -p /data && chown mcp:mcp /data
USER mcp
ENV FASTMCP_HOME=/data \
    HOST=0.0.0.0 \
    PORT=8000

EXPOSE 8000
CMD ["linkding-mcp"]
