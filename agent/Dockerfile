FROM python:3.13-slim

# Install Node.js 22 (needed for MCP server subprocess)
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates && \
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Install the MCP server globally at a pinned version (keep in sync with
# MCP_OBSIDIAN_PACKAGE in src/mcp_client.py — a test enforces it). The agent
# launches the installed `mcp-obsidian` binary directly, never the registry.
RUN npm install -g @mauricio.wolff/mcp-obsidian@0.8.2

WORKDIR /app

# Install Python dependencies
COPY pyproject.toml ./
COPY uv.lock ./
RUN uv sync --frozen --no-dev
RUN uv run python -m playwright install --with-deps chromium

# Copy application code
COPY src/ ./src/
COPY system_prompt.md ./

CMD ["uv", "run", "python", "-m", "src.main"]
