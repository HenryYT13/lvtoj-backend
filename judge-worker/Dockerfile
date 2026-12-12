FROM gcc:14.2-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends python3-venv && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir fastapi "uvicorn[standard]" pydantic websockets

COPY judge_server.py .

RUN useradd -m judgeuser
USER judgeuser

EXPOSE 9000
CMD ["/opt/venv/bin/uvicorn", "judge_server:app", "--host", "0.0.0.0", "--port", "9000"]
