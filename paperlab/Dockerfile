FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PAPERLAB_HOME=/state
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY paperlab/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && useradd -m lab && mkdir /state && chown lab /state
COPY trader-scanner /app/trader-scanner
COPY trader-entry /app/trader-entry
COPY trader-exit /app/trader-exit
COPY trader-alerts /app/trader-alerts
COPY trader-timemachine /app/trader-timemachine
COPY trader-analyst /app/trader-analyst
COPY trader-pelosi /app/trader-pelosi
COPY trader-budget /app/trader-budget
COPY trader-risk /app/trader-risk
COPY trader-broker /app/trader-broker
COPY trader-news /app/trader-news
COPY tests/fixtures /app/tests/fixtures
COPY paperlab /app/paperlab
WORKDIR /app/paperlab
USER lab
CMD ["python","lab.py","schedule"]
