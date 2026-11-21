FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn pydantic

COPY judge_server.py .

RUN useradd -m judgeuser
USER judgeuser

EXPOSE 9000
CMD ["uvicorn", "judge_server:app", "--host", "0.0.0.0", "--port", "9000"]
