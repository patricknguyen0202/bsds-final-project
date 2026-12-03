# Locust image for the stress runs (master and workers use the same image).
# Built from the repo root so the image gets api.yaml, which testkit reads at ../api.yaml:
#   docker build -f system-tests/locust/Dockerfile -t quiz-locust .
FROM python:3.11-slim

WORKDIR /app/system-tests
COPY api.yaml /app/api.yaml
COPY system-tests/pyproject.toml ./
COPY system-tests/testkit ./testkit
# Editable, so testkit finds config/, fixtures/ and ../api.yaml next to its source.
RUN pip install --no-cache-dir -e ".[locust]"
COPY system-tests/config ./config
COPY system-tests/fixtures ./fixtures
COPY system-tests/locust ./locust

EXPOSE 8089 5557
ENTRYPOINT ["locust", "-f", "locust/locustfile.py"]
