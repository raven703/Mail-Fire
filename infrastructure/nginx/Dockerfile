FROM ubuntu:26.04@sha256:d66b366dac61b575bee2aef07e9c26e8070096fbe84a3d4d3eb0da069b5d76db
COPY infrastructure/nginx/nginx.asc /etc/apt/keyrings/nginx.asc
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates \
    && echo 'deb [signed-by=/etc/apt/keyrings/nginx.asc] https://nginx.org/packages/ubuntu resolute nginx' > /etc/apt/sources.list.d/nginx.list \
    && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get dist-upgrade -y \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nginx=1.30.8-1~resolute \
    && rm -rf /var/lib/apt/lists/*
COPY config/nginx.official.conf /etc/nginx/nginx.conf
COPY config/nginx.django.conf /etc/nginx/conf.d/default.conf
USER 101:101
EXPOSE 8080
ENTRYPOINT ["nginx"]
CMD ["-g", "daemon off;"]