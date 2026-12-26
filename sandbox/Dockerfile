# 에이전트의 명령이 실행되는 격리된 컨테이너의 이미지.
# 서비스, DB, 외부 호출 대역을 이 컨테이너 안의 프로세스로 띄울 수 있게 재료를 넣어 둔다.
# 사용자는 root다. 더 필요한 것은 에이전트가 안에서 설치할 수 있다.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git unzip zip procps netcat-openbsd iproute2 jq less \
      openjdk-11-jdk-headless openjdk-17-jdk-headless openjdk-21-jdk-headless \
      maven \
      mysql-server postgresql redis-server \
    && rm -rf /var/lib/apt/lists/*

# 테스트 코드의 정적 검사 도구. 에이전트가 만든 테스트를 커밋 전에 검사하는 데 쓴다.
# quality-skills는 커밋을 고정해 받고, 쓰는 세 스킬만 남긴다. restassured-unslop과 restassured-semgrep은 코드의
# 모양을 보는 검사 도구이고, judge-tests는 테스트가 결함을 잡는지를 제품 코드를 읽어 판정하는 방법과 그 결과를
# 검증하는 스크립트다.
ARG QUALITY_SKILLS_COMMIT=9b947319db0c3f66e6bb0efe6f64e8f5c525b265
ARG SEMGREP_VERSION=1.189.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv \
    && python3 -m venv /opt/semgrep \
    && /opt/semgrep/bin/pip install --no-cache-dir "semgrep==${SEMGREP_VERSION}" \
    && ln -s /opt/semgrep/bin/semgrep /usr/local/bin/semgrep \
    && rm -rf /var/lib/apt/lists/*
RUN git clone -q https://github.com/baekchangjoon/quality-skills.git /tmp/quality-skills \
    && git -C /tmp/quality-skills checkout -q "${QUALITY_SKILLS_COMMIT}" \
    && mkdir -p /opt/quality-skills \
    && cp -r /tmp/quality-skills/skills/restassured-unslop /tmp/quality-skills/skills/restassured-semgrep \
             /tmp/quality-skills/skills/judge-tests /opt/quality-skills/ \
    && rm -rf /tmp/quality-skills \
    # unslop은 io.restassured라는 글자가 없는 파일을 건너뛴다. 공용 도우미를 거쳐 REST Assured를 쓰는
    # 테스트도 검사할 수 있게, 그 조건만 뺀 규칙 파일을 하나 더 둔다.
    && grep -v '^@content' /opt/quality-skills/restassured-unslop/scripts/rules.tsv \
       > /opt/quality-skills/restassured-unslop/scripts/rules-any-java.tsv
# 검사 도구가 밖으로 사용 통계를 보내거나 새 버전을 확인하지 않게 한다.
ENV SEMGREP_SEND_METRICS=off SEMGREP_ENABLE_VERSION_CHECK=0

# 대역과 커버리지 도구. 컨테이너 안에는 Docker가 없어 대역을 이미지로 띄울 수 없으므로 이미지에 넣는다.
# JAR는 Maven 저장소에서 받아 고정한 SHA-1로 확인한다. Central이 막혔을 때는 호스트가 전용 캐시를 내준다.
#   uv run python -m tests.support.dep_cache serve image   (README의 빌드 절 참고)
ARG MAVEN_REPO=https://repo.maven.apache.org/maven2
ARG JACOCO_VERSION=0.8.12
ARG JACOCO_CLI_SHA1=4b92df4f57d37f7d262ce15f4600d4593f9f1a58
ARG JACOCO_AGENT_SHA1=2bec6efe140e3a38a81607181476a4016ef2c613
ARG WIREMOCK_VERSION=3.13.2
ARG WIREMOCK_SHA1=8bfbad28c85f7b4927694491f2c8030c898c72a9
RUN mkdir -p /opt/jacoco /opt/wiremock \
    && curl -fsSL "${MAVEN_REPO}/org/jacoco/org.jacoco.cli/${JACOCO_VERSION}/org.jacoco.cli-${JACOCO_VERSION}-nodeps.jar" \
         -o /opt/jacoco/jacococli.jar \
    && curl -fsSL "${MAVEN_REPO}/org/jacoco/org.jacoco.agent/${JACOCO_VERSION}/org.jacoco.agent-${JACOCO_VERSION}-runtime.jar" \
         -o /opt/jacoco/jacocoagent.jar \
    && curl -fsSL "${MAVEN_REPO}/org/wiremock/wiremock-standalone/${WIREMOCK_VERSION}/wiremock-standalone-${WIREMOCK_VERSION}.jar" \
         -o /opt/wiremock/wiremock-standalone.jar \
    && printf '%s  %s\n' "${JACOCO_CLI_SHA1}" /opt/jacoco/jacococli.jar \
         "${JACOCO_AGENT_SHA1}" /opt/jacoco/jacocoagent.jar \
         "${WIREMOCK_SHA1}" /opt/wiremock/wiremock-standalone.jar | sha1sum -c -

# Mountebank(TCP 같은 프로토콜의 대역)와 그것이 요구하는 Node(22 LTS).
ARG NODE_VERSION=22.24.0
ARG NODE_SHA256_ARM64=2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152
ARG NODE_SHA256_X64=d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2
ARG MOUNTEBANK_VERSION=2.10.0
RUN apt-get update && apt-get install -y --no-install-recommends xz-utils \
    && case "$(dpkg --print-architecture)" in \
         arm64) node_arch=arm64; node_sha256="${NODE_SHA256_ARM64}" ;; \
         amd64) node_arch=x64; node_sha256="${NODE_SHA256_X64}" ;; \
         *) echo "unsupported architecture" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.xz" -o /tmp/node.tar.xz \
    && echo "${node_sha256}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 --no-same-owner \
    && rm -f /tmp/node.tar.xz /usr/local/CHANGELOG.md /usr/local/LICENSE /usr/local/README.md \
    && npm install -g --omit=dev "@mbtest/mountebank@${MOUNTEBANK_VERSION}" \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

# 평가 도구. /opt/semgrep의 Python으로 돌리므로 그 환경에 의존성을 uv.lock과 같은 판으로 넣는다.
# 이 이미지 안에서만 평가 도구가 git을 직접 부른다(BBTG_SANDBOX=1).
ARG PYYAML_VERSION=6.0.5
ARG TREE_SITTER_VERSION=0.27.0
ARG TREE_SITTER_JAVA_VERSION=0.23.5
RUN /opt/semgrep/bin/pip install --no-cache-dir "pyyaml==${PYYAML_VERSION}" \
      "tree-sitter==${TREE_SITTER_VERSION}" "tree-sitter-java==${TREE_SITTER_JAVA_VERSION}"
COPY evaluator/ /opt/bbtg-eval/evaluator/
# 평가할 저장소가 평가 도구나 그 라이브러리를 대신하지 못하게 한다. -I(격리 모드)는 모든 PYTHON* 환경 변수,
# 사용자 site, 현재 폴더(평가할 저장소)를 무시한다. -I는 PYTHONPATH도 무시하므로 .pth 파일로 평가 도구의 위치를 알린다.
# env -i는 쓰지 않는다. 평가가 돌리는 테스트 명령은 호출한 쪽의 환경(JAVA_HOME, DB 설정 등)을 그대로 받아야 한다.
RUN echo /opt/bbtg-eval > "$(/opt/semgrep/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/bbtg-eval.pth" \
    && printf '%s\n' '#!/bin/sh' \
      'exec /usr/bin/env -u BBTG_EVAL_SEMGREP /opt/semgrep/bin/python -I -m evaluator.cli "$@"' \
      > /usr/local/bin/bbtg-eval \
    && chmod +x /usr/local/bin/bbtg-eval
ENV BBTG_SANDBOX=1

# Kafka. 브로커 하나를 ZooKeeper 없이 이 컨테이너 안의 프로세스로 띄울 수 있다. 내려받은 파일은 체크섬으로 확인한다.
# 저장 폴더(/var/lib/kafka)는 여기서 한 번 초기화해 둔다. 명령은 PATH에 있다(kafka-server-start.sh, kafka-topics.sh 등).
#   kafka-server-start.sh -daemon /opt/kafka/config/kraft/server.properties   -> localhost:9092
ARG KAFKA_VERSION=3.9.1
ARG KAFKA_SHA512=1ea204ba73411737a275429ca976d440f007ff0957b90b19be41dc5a4bae52617267769be9f0b5791714d0b3c4c760605bd426faea39edd90763585523fa2cfe
RUN curl -fsSL "https://archive.apache.org/dist/kafka/${KAFKA_VERSION}/kafka_2.13-${KAFKA_VERSION}.tgz" -o /tmp/kafka.tgz \
    && echo "${KAFKA_SHA512}  /tmp/kafka.tgz" | sha512sum -c - \
    && mkdir -p /opt/kafka && tar -xzf /tmp/kafka.tgz -C /opt/kafka --strip-components=1 \
    && rm -rf /tmp/kafka.tgz /opt/kafka/site-docs \
    && sed -i 's#^log.dirs=.*#log.dirs=/var/lib/kafka#' /opt/kafka/config/kraft/server.properties \
    && /opt/kafka/bin/kafka-storage.sh format -t "$(/opt/kafka/bin/kafka-storage.sh random-uuid)" \
         -c /opt/kafka/config/kraft/server.properties \
    && printf 'export PATH="/opt/kafka/bin:$PATH"\n' > /etc/profile.d/kafka.sh
ENV PATH="/opt/kafka/bin:${PATH}"

# JDK 23. 패키지 저장소에 없어 Temurin의 배포본을 받아 체크섬으로 확인한다. 기본 `java`는 바꾸지 않는다(JDK 21 그대로).
# 다른 JDK와 같은 자리(/usr/lib/jvm)에 두므로 Gradle의 toolchain이 찾는다.
ARG JDK23_VERSION=23.0.2_7
ARG JDK23_SHA256_ARM64=fb43ae1202402842559cb6223886ec1663b90ffbec48479abbcb92c92c9012eb
ARG JDK23_SHA256_AMD64=870ac8c05c6fe563e7a3878a47d0234b83c050e83651d2c47e8b822ec74512dd
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in arm64) name=aarch64; sum="${JDK23_SHA256_ARM64}" ;; amd64) name=x64; sum="${JDK23_SHA256_AMD64}" ;; \
         *) echo "no JDK 23 for $arch" >&2; exit 1 ;; esac \
    && tag="jdk-$(echo "${JDK23_VERSION}" | sed 's/_/%2B/')" \
    && curl -fsSL "https://github.com/adoptium/temurin23-binaries/releases/download/${tag}/OpenJDK23U-jdk_${name}_linux_hotspot_${JDK23_VERSION}.tar.gz" -o /tmp/jdk23.tgz \
    && echo "${sum}  /tmp/jdk23.tgz" | sha256sum -c - \
    && mkdir -p "/usr/lib/jvm/java-23-temurin-${arch}" \
    && tar -xzf /tmp/jdk23.tgz -C "/usr/lib/jvm/java-23-temurin-${arch}" --strip-components=1 \
    && rm -f /tmp/jdk23.tgz

WORKDIR /work
CMD ["sleep", "infinity"]
