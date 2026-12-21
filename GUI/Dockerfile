ARG nginx_version=nginx:1.30.7-alpine

FROM node:22.0.0-alpine AS image
WORKDIR /usr/ckb
COPY ./package*.json ./

FROM image AS build
RUN npm ci --legacy-peer-deps
COPY . .
RUN ./node_modules/.bin/vite build
VOLUME /usr/ckb

FROM $nginx_version AS web
COPY ./nginx/http-nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build ./usr/ckb/build/assets /opt/ckb-static/ckb/assets
COPY --from=build ./usr/ckb/build/index.html /opt/ckb-static
COPY --from=build ./usr/ckb/build/favicon.ico /opt/ckb-static
COPY ./nginx/nginx-runtime.conf /etc/nginx/nginx.conf
RUN apk add --no-cache bash
COPY ./nginx/scripts/env.sh /docker-entrypoint.d/env.sh
USER 101:101
EXPOSE 3001

ENTRYPOINT [ "bash", "/docker-entrypoint.d/env.sh" ]
