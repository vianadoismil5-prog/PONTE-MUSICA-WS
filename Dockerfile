FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY ponte.py kie_music.py ./
CMD ["python3", "ponte.py", "servir"]
