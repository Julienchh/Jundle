FROM python:3.12-alpine

WORKDIR /app
COPY server.py /app/server.py
COPY web/ /app/web/

RUN adduser -D -u 1000 bandle
USER bandle

EXPOSE 8088 8089
CMD ["python", "-u", "/app/server.py"]
