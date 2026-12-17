# The place where code written by a model runs. Started by openskydive.sandbox without network, mounts or rights.
# Base images are fixed by digest and Python packages by hash, so a rebuild gives the same contents.
FROM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS node

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --from=node /usr/local/bin/node /usr/local/bin/node
# The packages are downloaded outside by "openskydive sandbox", because security programs that inspect encrypted traffic
# are trusted by Windows but not in here. The hashes are checked again.
RUN --network=none --mount=type=bind,target=/context pip install --no-cache-dir --no-index --find-links /context/wheels \
      --require-hashes --requirement /context/requirements.txt \
    && useradd --uid 1000 --no-create-home coder \
    && mkdir /work /skills
ENV HOME=/tmp MPLBACKEND=Agg MPLCONFIGDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/work
USER 1000:1000
WORKDIR /work
