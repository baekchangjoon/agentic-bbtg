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

WORKDIR /work
CMD ["sleep", "infinity"]
