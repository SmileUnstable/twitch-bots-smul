FROM python:3.12-slim

WORKDIR /app
COPY marshall/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY marshall/botmarshall.py .
COPY data/marshall/commands.json /defaults/commands.json
COPY data/marshall/gad-grades.json /defaults/gad-grades.json
COPY marshall/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-u", "botmarshall.py"]
