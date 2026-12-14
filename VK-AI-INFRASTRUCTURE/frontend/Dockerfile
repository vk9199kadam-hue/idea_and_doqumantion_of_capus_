# Stage 1: Build static offline React + TypeScript bundle
FROM node:22-alpine@sha256:2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498 AS builder

WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci

COPY tsconfig.json tailwind.config.js postcss.config.js vite.config.ts index.html ./
COPY src ./src
RUN npm test && npm run build

# Stage 2: Serve static assets & same-origin /api proxy via non-root Nginx (UID 101)
FROM nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /build/dist /usr/share/nginx/html

USER 101
EXPOSE 8080
