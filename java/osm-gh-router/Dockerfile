# Embedded-GraphHopper routing agent — a JVM runner that joins the fleet via the
# fw-agent AgentPoller and serves osm.Routing.GraphHopper.RouteBatch alongside the
# Python osm runners. Java 17 matches the graphhopper-core 8.0 the graphs were
# built with.
#
# Self-contained + reproducible: builds the fw-agent SDK and the shaded fat jar
# from source inside the image — no local mvn, ~/.m2, or pre-built target/ jar
# needed. Build context is THIS directory (java/osm-gh-router):
#
#   docker build -t osm-gh-router:latest .              # local, this host's arch
#   fw fleet agent-image gh-router                        # fleet: multi-arch + push
#
# Run it against the shared infra (mirrors the env the Python osm runners use):
#   docker run -d --name gh-router --network <osm-net> \
#     -e FW_MONGODB_URL=mongodb://mongodb:27017 -e FW_MONGODB_DATABASE=facetwork \
#     -e FW_S3_ENDPOINT=http://<minio>:9000 -e FW_S3_REGION=us-east-1 \
#     -e FW_S3_ACCESS_KEY=... -e FW_S3_SECRET_KEY=... \
#     -e FW_OSM_OUTPUT_BASE=s3://afl-cache/osm-output -e FW_TASK_LIST=osm \
#     osm-gh-router:latest

# ── Stage 1: build the fat jar (fw-agent SDK + graphhopper-core + AWS SDK) ────
# Pinned to the BUILD host's platform: the jar is architecture-neutral bytecode,
# so it is compiled ONCE, natively, and copied into every target platform's
# runtime stage. Without the pin a multi-arch build runs Maven under QEMU for
# the foreign half, which is slow and buys nothing.
FROM --platform=$BUILDPLATFORM maven:3.9-eclipse-temurin-17 AS build

# The fw-agent SDK lives in the facetwork repo; build + install it to the local
# Maven repo so this module can depend on afl:fw-agent. Pin a branch/tag with
# --build-arg FW_AGENT_REF (default main) and an exact commit with FW_AGENT_SHA.
# ⚠️ Without FW_AGENT_SHA this layer is CACHED: a rebuild reuses the SDK the
# first build cloned, whatever main says now. `fw fleet agent-image` always
# passes the commit, which is also what makes the cache key change.
ARG FW_AGENT_REF=main
ARG FW_AGENT_SHA=
RUN git clone --depth 1 --branch "${FW_AGENT_REF}" \
        https://github.com/rlemke/facetwork.git /tmp/facetwork \
    && if [ -n "${FW_AGENT_SHA}" ]; then \
           git -C /tmp/facetwork fetch --depth 1 origin "${FW_AGENT_SHA}" \
           && git -C /tmp/facetwork checkout -q "${FW_AGENT_SHA}"; \
       fi \
    && echo "fw-agent SDK at $(git -C /tmp/facetwork rev-parse HEAD)" \
    && mvn -q -f /tmp/facetwork/agents/java/fw-agent/pom.xml -DskipTests install \
    && rm -rf /tmp/facetwork/.git

WORKDIR /build
# Copy the POM first so dependency resolution caches when only sources change.
COPY pom.xml .
RUN mvn -q -DskipTests dependency:go-offline || true
COPY src ./src
RUN mvn -q -DskipTests clean package

# ── Stage 2: runtime ─────────────────────────────────────────────────────────
# Resolved per TARGET platform (eclipse-temurin publishes amd64 + arm64), so a
# `--platform linux/amd64,linux/arm64` build yields one manifest list and every
# fleet host pulls its native JRE. A single-arch push of this image is what put
# `exec format error` crash-loops on the x86 hosts (2026-09-29): build it with
# `fw fleet agent-image gh-router`, which refuses to publish fewer platforms
# than the fleet runs.
FROM eclipse-temurin:17-jre
WORKDIR /app
COPY --from=build /build/target/osm-gh-router.jar /app/osm-gh-router.jar
# GraphHopper loads/imports a whole state graph into heap; give it room.
ENV JAVA_TOOL_OPTIONS="-Xmx4g"
ENTRYPOINT ["java", "-jar", "/app/osm-gh-router.jar"]
