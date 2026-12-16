# The shared framework image: Python, pythonSoftIOC, pyepics. p4p too.
ARG BASE=ghcr.io/infn-epics/epik8s-softioc-mng:2.8.1
FROM ${BASE}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
# One thread for numpy's matrix products: more only spin, and took 7 cores for 2 images/s
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /opt/ioc
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir . && pyioc check --devtype beamimage
LABEL org.epik8s.pyioc.devtypes="beamimage"
# ioc-chart starts it with `start: pyioc-run` (the IOC entry is in /tmp/iocconfig.yaml);
# the pod runs as uid 1000, so nothing here may need root at run time.
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["pyioc-run"]
