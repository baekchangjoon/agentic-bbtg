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
# quality-skills는 커밋을 고정해 받고, 쓰는 두 스킬(restassured-unslop, restassured-semgrep)만 남긴다.
ARG QUALITY_SKILLS_COMMIT=b4bb5bb007c3fafe12789401b59417d600ecdf96
ARG SEMGREP_VERSION=1.189.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv \
    && python3 -m venv /opt/semgrep \
    && /opt/semgrep/bin/pip install --no-cache-dir "semgrep==${SEMGREP_VERSION}" \
    && ln -s /opt/semgrep/bin/semgrep /usr/local/bin/semgrep \
    && rm -rf /var/lib/apt/lists/*
RUN git clone -q https://github.com/baekchangjoon/quality-skills.git /tmp/quality-skills \
    && git -C /tmp/quality-skills checkout -q "${QUALITY_SKILLS_COMMIT}" \
    && mkdir -p /opt/quality-skills \
    && cp -r /tmp/quality-skills/skills/restassured-unslop /tmp/quality-skills/skills/restassured-semgrep /opt/quality-skills/ \
    && rm -rf /tmp/quality-skills \
    # unslop은 io.restassured라는 글자가 없는 파일을 건너뛴다. 공용 도우미를 거쳐 REST Assured를 쓰는
    # 테스트도 검사할 수 있게, 그 조건만 뺀 규칙 파일을 하나 더 둔다.
    && grep -v '^@content' /opt/quality-skills/restassured-unslop/scripts/rules.tsv \
       > /opt/quality-skills/restassured-unslop/scripts/rules-any-java.tsv
# 검사 도구가 밖으로 사용 통계를 보내거나 새 버전을 확인하지 않게 한다.
ENV SEMGREP_SEND_METRICS=off SEMGREP_ENABLE_VERSION_CHECK=0

WORKDIR /work
CMD ["sleep", "infinity"]
