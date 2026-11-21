# Static build served by nginx (non-root, port 8080), which also proxies /api to the backend.
# Base images pinned by version and multi-arch index digest (see backend/Dockerfile).
FROM node:24.22.2-alpine@sha256:a34ab6d7f6f4813f4d0c5469d74685604b962fbdbf5793a7bc7b4998ecb867c8 AS build
WORKDIR /app
RUN corepack enable
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
# Dev dependencies (vite, typescript) exist only in this stage; the final image has no Node.
RUN pnpm install --frozen-lockfile
COPY . .
RUN pnpm build

FROM nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03 AS runtime
# The image's entrypoint renders /etc/nginx/templates/*.template into conf.d with envsubst
# (only variables that are set): NGINX_REAL_IP_FROM = the proxy in front whose X-Forwarded-For
# is trusted (default: none).
ENV NGINX_REAL_IP_FROM=127.0.0.1/32
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD ["wget", "-q", "--spider", "http://127.0.0.1:8080/healthz"]
