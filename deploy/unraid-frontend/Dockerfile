ARG FRONTEND_NODE_IMAGE=node:24-alpine
FROM ${FRONTEND_NODE_IMAGE} AS frontend-builder

WORKDIR /src/frontend

COPY frontend/package*.json ./
RUN npm ci

COPY frontend ./
RUN npm run build

FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV MEDIA_DIRS=/media
ENV TRASH_DIR=/trash
ENV APP_DATA_DIR=/data
ENV WHISPER_MODEL=large-v3

COPY deploy/unraid-frontend/requirements.txt ./requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
ARG MOVIEMUSE_OFFLINE_WHEELS=0
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=deploy/unraid-frontend/wheelhouse,target=/wheelhouse \
    if [ "$MOVIEMUSE_OFFLINE_WHEELS" = "1" ]; then export PIP_NO_INDEX=1 PIP_FIND_LINKS=/wheelhouse; fi \
    && python -m pip install --disable-pip-version-check --timeout 60 --retries 5 -r requirements.txt \
    && python -m pip check

ARG MOVIEMUSE_REVISION=local
ENV MOVIEMUSE_STANDARD=1 MOVIEMUSE_BUILD_VERSION=v3.2.10 MOVIEMUSE_REVISION=$MOVIEMUSE_REVISION \
    POSTPROCESS_DOWNLOAD_DIR=/media/moviemuse/downloads POSTPROCESS_OUTPUT_DIR=/media/moviemuse/processing/transcode
COPY app ./app
COPY --from=frontend-builder /src/frontend/dist ./frontend/dist
RUN test -s frontend/dist/index.html && python -c "from app.main import app"

EXPOSE 18180

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18180"]
