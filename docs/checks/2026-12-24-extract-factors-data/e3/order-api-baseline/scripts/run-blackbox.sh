#!/usr/bin/env bash
# order-api 의 블랙박스 API 테스트를 한 번에 돌린다.
# MySQL, WireMock, 서비스를 이 컨테이너 안의 프로세스로 띄우고 `mvn test`를 돌린 뒤, 띄운 것을 끝낸다.
# 이미 떠 있는 것은 다시 띄우지 않고 그대로 쓴다. 아무것도 없는 컨테이너에서도 돈다(의존성은 내려받는다).
#
# 서비스에는 OpenTelemetry 에이전트를 붙인다. 테스트가 요청에 실은 baggage(tid)가 결제 호출까지 전파돼야
# WireMock stub이 테스트마다 따로 맞기 때문이다. 이것이 없으면 병렬로 도는 테스트의 stub이 섞인다.
set -uo pipefail
cd "$(dirname "$0")/.."

DB_PORT="${DB_PORT:-13306}"; WM_PORT="${WM_PORT:-9090}"; APP_PORT="${APP_PORT:-8080}"
RUN="${RUN_DIR:-/tmp/order-api-run}"; mkdir -p "$RUN"
for home in /usr/lib/jvm/java-17-openjdk-*; do [ -d "$home" ] && export JAVA_HOME="$home"; done
export PATH="${JAVA_HOME:+$JAVA_HOME/bin:}$PATH" TZ=Asia/Seoul
MVN="mvn -q -B"
started=()
cleanup() {
  for pid in "${started[@]:-}"; do [ -n "$pid" ] && kill "$pid" 2>/dev/null; done
  [ -n "${own_db:-}" ] && mysqladmin --socket="$RUN/mysql.sock" -uroot shutdown >/dev/null 2>&1
  return 0
}
trap cleanup EXIT INT TERM
fail() { echo "run-blackbox: $1" >&2; [ -n "${2:-}" ] && tail -40 "$2" >&2; exit 2; }
up() { curl -s -o /dev/null -m 3 "$1"; }

# 1. 빌드 (테스트 의존성과 에이전트도 함께 받는다)
$MVN -DskipTests package || fail "build failed"
$MVN dependency:copy -Dartifact=io.opentelemetry.javaagent:opentelemetry-javaagent:2.12.0 \
  -DoutputDirectory=target/otel-agent -Dmdep.stripVersion=true || fail "could not get the OpenTelemetry agent"
repo="$($MVN help:evaluate -Dexpression=settings.localRepository -DforceStdout 2>/dev/null)"
wiremock="$repo/org/wiremock/wiremock-standalone/3.5.4/wiremock-standalone-3.5.4.jar"
[ -f "$wiremock" ] || fail "wiremock jar not found at $wiremock"

# 2. MySQL
if ! mysqladmin -h127.0.0.1 -P"$DB_PORT" -uorder_user -porder_pass ping >/dev/null 2>&1; then
  rm -rf "$RUN/mysql"; mkdir -p "$RUN/mysql"
  mysqld --no-defaults --initialize-insecure --user=root --datadir="$RUN/mysql" --log-error="$RUN/mysql-init.log" >/dev/null 2>&1 || fail "mysqld init failed" "$RUN/mysql-init.log"
  # --no-defaults: 이미지의 설정 파일은 mysql 사용자와 /var/run 아래의 소켓을 전제로 한다
  mysqld --no-defaults --user=root --datadir="$RUN/mysql" --port="$DB_PORT" --bind-address=127.0.0.1 --mysqlx=OFF \
    --socket="$RUN/mysql.sock" --pid-file="$RUN/mysql.pid" --default-time-zone=+09:00 --log-error="$RUN/mysql.log" >/dev/null 2>&1 &
  own_db=1
  for _ in $(seq 60); do mysqladmin --socket="$RUN/mysql.sock" -uroot ping >/dev/null 2>&1 && break; sleep 1; done
  mysql --socket="$RUN/mysql.sock" -uroot <<'SQL' || fail "could not create the database" "$RUN/mysql.log"
CREATE DATABASE IF NOT EXISTS orderdb CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER IF NOT EXISTS 'order_user'@'%' IDENTIFIED WITH mysql_native_password BY 'order_pass';
GRANT ALL PRIVILEGES ON orderdb.* TO 'order_user'@'%';
SQL
  mysql --socket="$RUN/mysql.sock" -uroot --default-character-set=utf8mb4 orderdb < db/init-schema.sql || fail "schema failed" "$RUN/mysql.log"
fi

# 3. WireMock (결제 API 대역)
if ! up "http://localhost:$WM_PORT/__admin/mappings"; then
  mkdir -p "$RUN/wiremock"
  java -jar "$wiremock" --port "$WM_PORT" --root-dir "$RUN/wiremock" >"$RUN/wiremock.log" 2>&1 &
  started+=($!)
  for _ in $(seq 60); do up "http://localhost:$WM_PORT/__admin/mappings" && break; sleep 1; done
  up "http://localhost:$WM_PORT/__admin/mappings" || fail "wiremock did not start" "$RUN/wiremock.log"
fi

# 4. 서비스
if ! up "http://localhost:$APP_PORT/OrderApi/order/detail"; then
  SPRING_DATASOURCE_URL="jdbc:mysql://127.0.0.1:$DB_PORT/orderdb?allowPublicKeyRetrieval=true&useSSL=false&serverTimezone=Asia/Seoul&characterEncoding=UTF-8" \
  SPRING_DATASOURCE_USERNAME=order_user SPRING_DATASOURCE_PASSWORD=order_pass \
  PAYMENT_API_URL="http://localhost:$WM_PORT/api/v1" SERVER_PORT="$APP_PORT" \
  OTEL_TRACES_EXPORTER=none OTEL_METRICS_EXPORTER=none OTEL_LOGS_EXPORTER=none OTEL_PROPAGATORS=tracecontext,baggage \
  java -javaagent:target/otel-agent/opentelemetry-javaagent.jar -jar target/order-api-1.0.0-SNAPSHOT.jar >"$RUN/app.log" 2>&1 &
  started+=($!)
  for _ in $(seq 120); do up "http://localhost:$APP_PORT/OrderApi/order/detail" && break; sleep 1; done
  up "http://localhost:$APP_PORT/OrderApi/order/detail" || fail "the service did not start" "$RUN/app.log"
fi

# 5. 테스트
mvn -B test \
  -Dtest.server.url="http://localhost:$APP_PORT" -Dtest.wiremock.url="http://localhost:$WM_PORT" \
  -Dtest.db.url="jdbc:mysql://127.0.0.1:$DB_PORT/orderdb?allowPublicKeyRetrieval=true&useSSL=false&characterEncoding=UTF-8" "$@"
code=$?
[ $code -ne 0 ] && { echo "--- service log (tail)"; tail -30 "$RUN/app.log"; }
exit $code
