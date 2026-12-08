FROM quay.io/konflux-ci/yq@sha256:9b73d39c362692d0bc5787c2b5e955cd54713e6bb97195a0fb2e87a6557040ee as yq
# builder and the "final" stages (and any stage that install rpms) MUST be compatible and derived from
# the same ubi base (for instance, don't use a ubi8 "builder" stage with a "final" ubi9)
FROM registry.access.redhat.com/ubi9/ubi-minimal@sha256:8f9823218c47955ba8bb32eb9840a3c0ee5c95a026f301cc96d041afa9fec411 as builder
# Point to the default path used by cachi2-playground. For koflux this is /cachi2/output/deps/generic/
ARG CRATES_PATH="/tmp/output/deps/generic"
ENV PATH="/opt/venv/bin:${PATH}"
COPY --from=yq /usr/bin/yq /usr/bin/yq
COPY scripts/dnf /usr/local/bin/dnf
COPY rpms.in.yaml rpms.in.yaml
RUN RPMS=$(yq '.packages | join(" ")' rpms.in.yaml) &&\
    dnf install ${RPMS} -y &&\
    dnf clean all &&\
    python3.12 -m venv /opt/venv

COPY lockfiles/requirements.txt .
RUN pip install -r requirements.txt

# Install quipucords as editable package, then strip pip so the final image inherits a pip-free venv
WORKDIR /app
COPY . .
RUN pip install -v -e . && pip uninstall pip setuptools wheel -y

FROM registry.access.redhat.com/ubi9/ubi-minimal@sha256:8f9823218c47955ba8bb32eb9840a3c0ee5c95a026f301cc96d041afa9fec411
ARG CPE_NAME="cpe:/a:redhat:discovery:2::el9"
ARG K8S_DESCRIPTION="Quipucords"
ARG K8S_DISPLAY_NAME="quipucords-server"
ARG K8S_NAME="quipucords/quipucords-server"
ARG OCP_TAGS="quipucords"
ARG REDHAT_COMPONENT="quipucords-container"
ARG QUIPUCORDS_LIGHTSPEED_DATA_COLLECTOR_LABEL="quipucords"
ARG QUIPUCORDS_PRODUCT_NAME="Quipucords"

ENV DJANGO_DB_PATH=/var/data/
ENV DJANGO_DEBUG=False
ENV DJANGO_LOG_FILE=/var/log/app.log
ENV DJANGO_LOG_FORMATTER=verbose
ENV DJANGO_LOG_HANDLERS=console,file
ENV DJANGO_LOG_LEVEL=INFO
# TODO Remove DJANGO_SECRET_PATH when we migrate to quipucordsctl
ENV DJANGO_SECRET_PATH=/var/data/secret.txt
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
ENV PATH="/opt/venv/bin:${PATH}"
ENV PYTHONPATH=/app/quipucords
ENV QUIPUCORDS_DATA_DIR=/var/data
ENV QUIPUCORDS_LOG_DIRECTORY=/var/log
ENV QUIPUCORDS_LOG_LEVEL=INFO
ENV QUIPUCORDS_PRODUCTION=True
ENV QUIPUCORDS_LIGHTSPEED_DATA_COLLECTOR_LABEL=${QUIPUCORDS_LIGHTSPEED_DATA_COLLECTOR_LABEL}
ENV QUIPUCORDS_PRODUCT_NAME=${QUIPUCORDS_PRODUCT_NAME}

WORKDIR /app
COPY scripts/dnf /usr/local/bin/dnf
COPY --from=yq /usr/bin/yq /usr/local/bin/yq
COPY rpms.in.yaml .
ARG BUILD_DEPS="crypto-policies-scripts"
RUN DEPS=$(yq '.packages' rpms.in.yaml | grep '# runtime dependencies' -A1000 | yq 'join(" ")') &&\
    dnf install ${DEPS} ${BUILD_DEPS} -y &&\
    dnf clean all
# set cryptographic policy to a mode compatible with older systems (like RHEL5&6)
RUN update-crypto-policies --set LEGACY
# cleanup unecessary
RUN dnf remove ${BUILD_DEPS} -y && \
    dnf clean all &&\
    rpm -e --nodeps python3.12-pip-wheel python3-pip-wheel python3-setuptools-wheel &&\
    rm -rf /usr/local/bin/yq /usr/local/bin/dnf

# Create /deploy
COPY deploy  /deploy

# Create log directories
VOLUME /var/log

# Create /var/data
RUN mkdir -p /var/data
VOLUME /var/data

# copy virtual env prepared on builder layer
COPY --from=builder /opt/venv /opt/venv

# Copy server code
COPY . .

# Collect static files
RUN make server-static

# Allow git to run in /app
RUN git config --file /.gitconfig --add safe.directory /app

# konflux requires the application license at /licenses
RUN mkdir -p /licenses
COPY LICENSE /licenses/LICENSE
# konflux requires a non-root user
# let's follow software collection tradition and use uid 1001
# https://github.com/sclorg/s2i-base-container/blob/3598eab2/core/Dockerfile#L72
RUN useradd -u 1001 -r -g 0 -d /app -c "Quipucords user" quipucords && \
    chown 1001:0 -R /app /deploy /var /opt/venv /licenses
USER 1001

EXPOSE 8000
CMD ["/bin/bash", "/deploy/entrypoint_web.sh"]

LABEL com.redhat.component=${REDHAT_COMPONENT} \
    cpe=${CPE_NAME} \
    description=${K8S_DESCRIPTION} \
    io.k8s.description=${K8S_DESCRIPTION} \
    io.k8s.display-name=${K8S_DISPLAY_NAME} \
    io.openshift.tags=${OCP_TAGS} \
    name=${K8S_NAME} \
    summary=${K8S_DESCRIPTION}
