FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app.py bridge.py config.py audio.py llm.py soniox_stt.py soniox_tts.py ./
RUN useradd --system --no-create-home agent
USER agent

# Most hosts supply PORT; config.py reads PORT before HTTP_PORT.
ENV PORT=8080
EXPOSE 8080
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --no-access-log
