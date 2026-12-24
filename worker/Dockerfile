FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -y && \
    apt-get install -y --no-install-recommends stress-ng ffmpeg python3 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /worker
COPY worker_agent.py .

EXPOSE 8001
CMD ["python3", "worker_agent.py"]
