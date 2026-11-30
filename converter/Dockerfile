FROM python:3.12-slim-trixie
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-calc libreoffice-impress fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
# The broker uses only the standard library. Do not ship an unused installer.
RUN python -m pip uninstall --yes pip
WORKDIR /service
COPY server.py validation.py ./
USER 10001:10001
CMD ["python", "server.py"]