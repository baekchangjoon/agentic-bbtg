"""사전 실험의 도구 서버: kiro가 띄우는 stdio MCP 서버.

표준 라이브러리만 쓴다. 도구는 넷이고 판단은 하지 않는다. 에이전트의 읽기와 쓰기는 모두
컨테이너 안에서 일어난다 (호스트의 파일 도구는 주지 않는다).

- ``exec``: 빌드 컨테이너에서 셸 명령 한 줄을 실행한다 (``docker exec``).
- ``write``: 컨테이너 안의 파일 하나를 주어진 내용으로 쓴다.
- ``record``: 판단 기록 한 건을 ``decisions.jsonl``에 덧붙인다.
- ``finish``: 끝났음을 ``finish.json``에 적는다.

모든 호출은 ``actions.jsonl``에 한 줄씩 남는다 (나중에 분석하고 그림으로 그리기 위한 것).

    python tools_server.py <tool-config.json>

``tool-config.json``은 실행기(``run_spike.py``)가 쓴다:
``{"run_dir", "exec_prefix": [...docker exec 인자...], "exec_limit", "exec_timeout_sec", "actor"}``
"""
import json
import subprocess
import sys
import time
from pathlib import Path

SERVER_NAME = "spike"
OUTPUT_CAP = 12000  # 도구 결과로 돌려주는 출력의 끝부분 글자 수

REASON_FIELDS = {
    "issue": "사안: 무엇을 정해야 했는가",
    "background": "배경: 무엇을 보고 판단했는가",
    "basis": "판단 근거",
    "decision": "결정",
    "alternatives": "고르지 않은 대안과 그 이유",
}

TOOLS = [
    {
        "name": "exec",
        "description": "빌드 컨테이너에서 셸 명령 한 줄을 실행하고 종료 코드와 출력의 끝부분을 돌려준다. "
                       "작업 폴더는 /work/ws 이다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "sh -c 로 실행할 명령"},
                "why": {"type": "string", "description": "이 명령을 실행하는 이유 (한 줄)"},
            },
            "required": ["command", "why"],
        },
    },
    {
        "name": "write",
        "description": "컨테이너 안의 파일 하나를 주어진 내용 전체로 쓴다 (없으면 만들고 있으면 덮어쓴다). "
                       "상대 경로는 /work/ws 기준이다. 파일을 읽을 때는 exec 로 cat, grep 등을 쓴다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "파일 경로"},
                "content": {"type": "string", "description": "파일 내용 전체"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "record",
        "description": "판단 기록 한 건을 남긴다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string",
                         "description": "decision(판단) 또는 notify(하지 않고 알리기만 하는 행위)"},
                "target": {"type": "string", "description": "관련 대상 (없으면 빈 문자열)"},
                **{name: {"type": "string", "description": text}
                   for name, text in REASON_FIELDS.items()},
            },
            "required": ["kind", *REASON_FIELDS],
        },
    },
    {
        "name": "finish",
        "description": "일을 끝낸다. 한 번만 부른다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "done, nothing-to-do, stopped 중 하나"},
                "actions": {"type": "array", "items": {"type": "string"},
                            "description": "이번 요청에서 한 상위 행위들 (예: generate, run-existing, "
                                           "augment, fix-test, delete, report-bug)"},
                "tests": {"type": "array", "items": {"type": "string"},
                          "description": "실행기가 한 번 더 돌려 확인할 테스트 클래스 이름 (없으면 빈 목록)"},
                "verify_command": {"type": "string",
                                   "description": "그 테스트들을 /work/ws 에서 돌리는 셸 명령 한 줄. "
                                                  "실행기가 이 명령을 한 번 더 돌려 통과를 확인한다 "
                                                  "(테스트가 없으면 빈 문자열)"},
                "summary": {"type": "string", "description": "무엇을 했고 왜 그렇게 했는지"},
            },
            "required": ["status", "actions", "tests", "verify_command", "summary"],
        },
    },
]


def send(message):
    sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def text_result(payload, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": is_error}


class Tools:
    def __init__(self, config):
        self.run_dir = Path(config["run_dir"])
        self.exec_prefix = list(config["exec_prefix"])
        self.exec_limit = int(config["exec_limit"])
        self.exec_timeout = float(config["exec_timeout_sec"])
        self.actor = config.get("actor", "main")
        self.exec_count = 0
        self.sequence = 0

    def log(self, name, line):
        self.sequence += 1
        entry = {"seq": self.sequence, "at": round(time.time(), 3), "actor": self.actor, **line}
        with open(self.run_dir / name, "a", encoding="utf-8") as log_file:
            log_file.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def call(self, name, arguments):
        if (self.run_dir / "finish.json").exists():
            return text_result({"error": "이미 finish 했다"}, True)
        if name == "exec":
            return self.run_command(arguments)
        if name == "write":
            return self.write_file(arguments)
        if name == "record":
            return self.record(arguments)
        if name == "finish":
            return self.finish(arguments)
        return text_result({"error": f"모르는 도구: {name}"}, True)

    def run_command(self, arguments):
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return text_result({"error": "command 가 비어 있다"}, True)
        if self.exec_count >= self.exec_limit:
            self.log("actions.jsonl", {"tool": "exec", "refused": "exec limit"})
            return text_result({"error": f"exec 상한 {self.exec_limit}회를 다 썼다"}, True)
        self.exec_count += 1
        started = time.time()
        try:
            done = subprocess.run([*self.exec_prefix, "sh", "-c", command], capture_output=True,
                                  timeout=self.exec_timeout)
            code = done.returncode
            output = (done.stdout + done.stderr).decode("utf-8", "replace")
        except subprocess.TimeoutExpired as expired:
            code = -1
            output = ((expired.stdout or b"") + (expired.stderr or b"")).decode("utf-8", "replace")
            output += f"\n[{self.exec_timeout:.0f}초 시간 초과]"
        seconds = round(time.time() - started, 1)
        self.log("actions.jsonl", {"tool": "exec", "command": command[:2000],
                                   "why": str(arguments.get("why", ""))[:500],
                                   "exit_code": code, "seconds": seconds,
                                   "output_chars": len(output)})
        return text_result({"exit_code": code, "seconds": seconds,
                            "output_tail": output[-OUTPUT_CAP:],
                            "exec_left": self.exec_limit - self.exec_count}, code != 0)

    def write_file(self, arguments):
        path, content = arguments.get("path"), arguments.get("content")
        if not isinstance(path, str) or not path.strip() or not isinstance(content, str):
            return text_result({"error": "path 와 content 가 필요하다"}, True)
        # 내용은 표준 입력으로 넘긴다. 경로는 셸이 풀지 않게 인자로 넘긴다.
        done = subprocess.run(
            [*self.exec_prefix[:2], "-i", *self.exec_prefix[2:], "sh", "-c",
             'mkdir -p "$(dirname "$1")" && cat > "$1"', "write", path],
            input=content.encode("utf-8"), capture_output=True, timeout=60)
        self.log("actions.jsonl", {"tool": "write", "path": path[:500], "chars": len(content),
                                   "exit_code": done.returncode})
        if done.returncode != 0:
            return text_result({"error": done.stderr.decode("utf-8", "replace")[-500:]}, True)
        return text_result({"written": path, "chars": len(content)})

    def record(self, arguments):
        missing = [name for name in REASON_FIELDS
                   if not str(arguments.get(name, "")).strip()]
        if missing:
            return text_result({"error": "비어 있는 항목: " + ", ".join(missing)}, True)
        entry = {"kind": str(arguments.get("kind", "decision"))[:40],
                 "target": str(arguments.get("target", ""))[:300],
                 **{name: str(arguments[name])[:4000] for name in REASON_FIELDS}}
        self.log("decisions.jsonl", entry)
        self.log("actions.jsonl", {"tool": "record", "kind": entry["kind"],
                                   "target": entry["target"]})
        return text_result({"recorded": True})

    def finish(self, arguments):
        entry = {"status": str(arguments.get("status", ""))[:40],
                 "actions": [str(a)[:60] for a in arguments.get("actions") or []][:20],
                 "tests": [str(t)[:300] for t in arguments.get("tests") or []][:50],
                 "verify_command": str(arguments.get("verify_command", ""))[:2000],
                 "summary": str(arguments.get("summary", ""))[:4000]}
        (self.run_dir / "finish.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log("actions.jsonl", {"tool": "finish", "status": entry["status"],
                                   "actions": entry["actions"]})
        return text_result({"finished": True})


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    tools = Tools(config)
    for raw in sys.stdin.buffer:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("id") is None:
            continue  # 알림에는 답하지 않는다
        request_id, method = message["id"], message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": "0.1.0"}}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            try:
                result = tools.call(params.get("name"), arguments)
            except Exception as error:  # noqa: BLE001 - 클라이언트는 항상 답을 받아야 한다
                result = text_result({"error": f"도구 실행 실패: {type(error).__name__}"}, True)
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
        else:
            send({"jsonrpc": "2.0", "id": request_id,
                  "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
