FROM python:3.11-slim-bookworm

ARG TARGETARCH

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    unzip \
    gcc \
    g++ \
    fp-compiler \
    golang-go \
    rustc \
    pypy3 \
    && rm -rf /var/lib/apt/lists/*

# Install pinned Java 8 (Temurin 8u432) and Java 25 (Temurin 25) + Kotlin 2.0.21
RUN set -eux; \
    arch="${TARGETARCH:-amd64}"; \
    if [ "$arch" = "amd64" ]; then jarch="x64"; else jarch="aarch64"; fi; \
    mkdir -p /opt/java/jdk8 /opt/java/jdk25 /opt/kotlin; \
    curl -fsSL "https://api.adoptium.net/v3/binary/latest/8/ga/linux/${jarch}/jdk/hotspot/normal/eclipse" -o /tmp/jdk8.tar.gz \
      && tar -xzf /tmp/jdk8.tar.gz -C /opt/java/jdk8 --strip-components=1 \
      && rm -f /tmp/jdk8.tar.gz; \
    curl -fsSL "https://api.adoptium.net/v3/binary/latest/25/ga/linux/${jarch}/jdk/hotspot/normal/eclipse" -o /tmp/jdk25.tar.gz \
      && tar -xzf /tmp/jdk25.tar.gz -C /opt/java/jdk25 --strip-components=1 \
      && rm -f /tmp/jdk25.tar.gz; \
    curl -fsSL "https://github.com/JetBrains/kotlin/releases/download/v2.0.21/kotlin-compiler-2.0.21.zip" -o /tmp/kotlin.zip \
      && unzip -q /tmp/kotlin.zip -d /opt \
      && mv /opt/kotlinc/* /opt/kotlin/ \
      && rmdir /opt/kotlinc \
      && rm -f /tmp/kotlin.zip

ENV JAVA_8_HOME=/opt/java/jdk8
ENV JAVA_25_HOME=/opt/java/jdk25
ENV PATH="/opt/java/jdk25/bin:/opt/kotlin/bin:${PATH}"

WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.115.6 uvicorn==0.34.0 pydantic==2.10.4

COPY judge_languages.py judge_server.py ./

RUN useradd -m judgeuser
USER judgeuser

EXPOSE 9000
CMD ["uvicorn", "judge_server:app", "--host", "0.0.0.0", "--port", "9000"]
