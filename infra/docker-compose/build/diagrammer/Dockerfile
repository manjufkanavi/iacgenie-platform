# IaCGenie diagrammer sidecar — builds the pinned next-ai-draw-io fork.
# The fork clone lives OUTSIDE this repo, so source is fetched at build time
# from GitHub. Bump DIAGRAMMER_REF (full SHA) to update; never float a branch.
# Build needs internet: the archive below + draw.war (~50 MB) in `npm run build`.
ARG DIAGRAMMER_REPO=https://github.com/manjufkanavi/next-ai-draw-io.git
ARG DIAGRAMMER_REF=5a0dd0fc1df7443a53512469761b7362461f7ec4

FROM node:24-alpine AS source
ARG DIAGRAMMER_REPO
ARG DIAGRAMMER_REF
RUN mkdir -p /src \
 && apk add --no-cache git \
 && git clone "$DIAGRAMMER_REPO" /src \
 && git -C /src checkout --detach "$DIAGRAMMER_REF"

# ---- mirror of fork Dockerfile from here (deps/builder/runner), with
# ---- COPY sources rewritten to --from=source /src:
FROM node:24-alpine AS deps
RUN apk add --no-cache libc6-compat
WORKDIR /app
COPY --from=source /src/package.json /src/package-lock.json* ./
ARG ELECTRON_SKIP_BINARY_DOWNLOAD=1
RUN npm install

FROM node:24-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY --from=source /src .
ENV NEXT_TELEMETRY_DISABLED=1
ARG NEXT_PUBLIC_DRAWIO_BASE_URL=""
ENV NEXT_PUBLIC_DRAWIO_BASE_URL=${NEXT_PUBLIC_DRAWIO_BASE_URL}
ARG NEXT_PUBLIC_SHOW_ABOUT_AND_NOTICE=false
ENV NEXT_PUBLIC_SHOW_ABOUT_AND_NOTICE=${NEXT_PUBLIC_SHOW_ABOUT_AND_NOTICE}
ARG NEXT_PUBLIC_BASE_PATH=""
ENV NEXT_PUBLIC_BASE_PATH=${NEXT_PUBLIC_BASE_PATH}
ARG NEXT_PUBLIC_SELFHOSTED=""
ENV NEXT_PUBLIC_SELFHOSTED="${NEXT_PUBLIC_SELFHOSTED}"
RUN npm run build

FROM node:24-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
RUN addgroup --system --gid 1001 nodejs
RUN adduser --system --uid 1001 nextjs
COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
RUN mkdir -p /app/data && chown nextjs:nodejs /app/data
USER nextjs
EXPOSE 3000
ENV PORT=3000
ENV HOSTNAME="0.0.0.0"
CMD ["sh", "-c", "HOSTNAME=0.0.0.0 exec node server.js"]
