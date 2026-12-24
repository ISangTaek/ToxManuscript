ARG PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends antiword && apt-get clean
COPY requirements.txt /app/requirements.txt
COPY deploy/requirements.txt /app/deploy/requirements.txt
RUN /usr/local/bin/python -m pip install --no-cache-dir -r deploy/requirements.txt
COPY manage.py /app/
COPY desk /app/desk
COPY editorial /app/editorial
COPY static /app/static
COPY templates /app/templates
RUN addgroup --gid 10001 editorial && adduser --disabled-password --gecos '' --uid 10001 --ingroup editorial editorial \
    && WEIDU_DEMO=0 WEIDU_SECRET=static-build-only WEIDU_DATA=/tmp/weidu-static-build \
       /usr/local/bin/python manage.py collectstatic --noinput
USER 10001:10001
CMD ["/usr/local/bin/python", "-m", "gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "2", "--access-logfile", "-", "desk.wsgi:application"]
