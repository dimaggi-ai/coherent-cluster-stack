FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml Makefile README.md ./
COPY bom/ ./bom/
COPY schemas/ ./schemas/
COPY scorecard/ ./scorecard/
COPY src/ ./src/
COPY tests/ ./tests/

ENV PYTHONPATH=/app/src:/app
EXPOSE 9400

CMD ["python3", "-m", "coherent_cluster_stack.m2_harness", "--mode", "docker"]
