FROM python:3.13-slim

# agent 需要的專案工具（node、make、編譯器…）加在這裡
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "fastapi>=0.115" "uvicorn>=0.30"

# 不能用 root：Claude Code 拒絕在 root 下略過權限檢查
RUN useradd --create-home agent \
    && mkdir /workspace && chown agent /workspace
USER agent

ARG CLAUDE_VERSION=latest
RUN curl -fsSL https://claude.ai/install.sh -o /tmp/install.sh \
    && bash /tmp/install.sh "$CLAUDE_VERSION" \
    && rm /tmp/install.sh
ENV PATH="/home/agent/.local/bin:$PATH" DISABLE_AUTOUPDATER=1

COPY server.py /app/server.py
WORKDIR /workspace
EXPOSE 8000
HEALTHCHECK --interval=10s --start-period=10s CMD curl -fsS http://localhost:8000/health
CMD ["uvicorn", "--app-dir", "/app", "server:app", "--host", "0.0.0.0", "--port", "8000"]
