FROM nousresearch/hermes-agent:stable

USER root
RUN apt-get -o Acquire::Retries=3 update && \
    apt-get -o Acquire::Retries=3 install -y --no-install-recommends postgresql-client && \
    rm -rf /var/lib/apt/lists/*

COPY maxlayer_entrypoint.py /usr/local/bin/maxlayer_entrypoint.py
RUN chmod 0755 /usr/local/bin/maxlayer_entrypoint.py && mkdir -p /opt/data

ENV HERMES_HOME=/opt/data \
    API_SERVER_ENABLED=true \
    API_SERVER_HOST=0.0.0.0 \
    API_SERVER_PORT=8642

EXPOSE 8642
ENTRYPOINT ["python3", "/usr/local/bin/maxlayer_entrypoint.py"]
CMD []
