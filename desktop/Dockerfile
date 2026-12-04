FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
RUN apt-get update && apt-get install --no-install-recommends -y binutils tk xvfb xauth fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/vanite-build-requirements.txt
RUN python -m pip install --only-binary=:all: --no-cache-dir -r /tmp/vanite-build-requirements.txt
WORKDIR /source
