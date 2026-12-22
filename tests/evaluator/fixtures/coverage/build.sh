#!/usr/bin/env bash
# Rebuilds the fixed coverage example next to this script, inside a throwaway container of the
# sandbox image (JDK, JaCoCo agent and CLI come from the image; no network is needed).
#
#   classes/                  fixture.A and fixture.B compiled with debug information (driver.Run is not part of it)
#   fixture.CaseIT#one.exec   one case: runs only A.first
#   fixture.CaseIT#two.exec   another case: runs A.second, B.one and B.two
#   empty.exec                a run that executed none of the fixture classes
#
# Merged line coverage of the two cases over classes/ (jacococli report, LINE counters):
#   one.exec alone: LINE_COVERED=3 of 13 lines, two.exec alone: LINE_COVERED=9 of 13
#   merged: LINE_COVERED=11 LINE_MISSED=2 (13 lines: A 6, B 7)
# The exec files are produced by a real run, so rebuilding changes their bytes (session ids, times);
# the committed files are the fixed ones. Rebuild only to change the example, then update the values above.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
image="${BBTG_SANDBOX_IMAGE:-bbtg-sandbox:batch}"
run_label="bbtg-run=coverage-fixture-$$"

cleanup() {
  local left
  left="$(docker ps -aq --filter "label=${run_label}")"
  if [ -n "${left}" ]; then docker rm -f ${left} >/dev/null; fi
}
trap cleanup EXIT INT TERM

docker run --rm --network none --user "$(id -u):$(id -g)" --label "${run_label}" -v "${here}:/fixture" -w /fixture "${image}" bash -euc '
  rm -rf classes ./*.exec
  mkdir -p /tmp/driver-classes
  javac -g --release 11 -d classes src/fixture/*.java
  javac --release 11 -cp classes -d /tmp/driver-classes src/driver/Run.java
  agent=/opt/jacoco/jacocoagent.jar
  for name in one two; do
    java "-javaagent:${agent}=destfile=fixture.CaseIT#${name}.exec,includes=fixture.*" \
         -cp "classes:/tmp/driver-classes" driver.Run "${name}"
  done
  java "-javaagent:${agent}=destfile=empty.exec,includes=fixture.*" -cp "classes:/tmp/driver-classes" driver.Run none
  for exec in "fixture.CaseIT#one.exec" "fixture.CaseIT#two.exec"; do
    java -jar /opt/jacoco/jacococli.jar report "${exec}" --classfiles classes --csv /tmp/one.csv >/dev/null
    echo "${exec}: $(tail -n +2 /tmp/one.csv | awk -F, "{c+=\$9; m+=\$8} END {print \"LINE_COVERED=\" c \" LINE_MISSED=\" m}")"
  done
  java -jar /opt/jacoco/jacococli.jar report "fixture.CaseIT#one.exec" "fixture.CaseIT#two.exec" \
       --classfiles classes --csv /tmp/merged.csv >/dev/null
  cat /tmp/merged.csv
  echo "merged: $(tail -n +2 /tmp/merged.csv | awk -F, "{c+=\$9; m+=\$8} END {print \"LINE_COVERED=\" c \" LINE_MISSED=\" m}")"
'
