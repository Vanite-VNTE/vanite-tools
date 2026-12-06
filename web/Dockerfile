FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
WORKDIR /opt/vanite
COPY web/requirements.txt web/faucet-requirements.txt ./web/
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r web/requirements.txt -r web/faucet-requirements.txt \
    && install -d -m 0700 -o 65532 -g 65532 /var/lib/vanite-explorer /var/lib/vanite-claims /var/lib/vanite-faucet-key
COPY vanite/__init__.py vanite/chain_records.py vanite/protocol.py vanite/sdk_mining.py vanite/sdk_tx.py vanite/transport.py vanite/ownership.py ./vanite/
COPY web/__init__.py web/chain.py web/data.py web/network.py web/pages.py web/server.py web/faucet.py web/faucet_worker.py ./web/
COPY web/static/ ./web/static/
COPY vanite/public_rpc.py ./vanite/
COPY web/wallet_rpc.py ./web/
ENV VANITE_BIND=0.0.0.0 VANITE_INDEX=/var/lib/vanite-explorer/index-v3.sqlite3 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
VOLUME ["/var/lib/vanite-explorer"]
USER 65532:65532
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s CMD ["python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=2).read()"]
CMD ["python","-m","web.server"]
