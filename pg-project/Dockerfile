FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/pg-humming-amm
RUN groupadd --gid 10001 pgmm \
    && useradd --uid 10001 --gid pgmm --no-create-home pgmm \
    && install -o pgmm -g pgmm -d /data
COPY pgmm/ /opt/pg-humming-amm/pgmm/
RUN chmod -R a+rX /opt/pg-humming-amm/pgmm
WORKDIR /data
USER 10001:10001
ENTRYPOINT ["python", "-m", "pgmm"]
CMD ["replay"]
