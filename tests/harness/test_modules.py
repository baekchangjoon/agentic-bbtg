from harness.entry import run
from harness.modules import get_module, list_modules
from tests.harness.conftest import add_module, named_modules, write_policy


def test_req003_new_module_listed(make_ctx, fake_runtime, project_root):
    write_policy(project_root, agent={"module_exposure": "delegate"})
    add_module(project_root, "brand-new", "새 모듈의 요약")
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    assert "brand-new" in runtime.messages[0] and "새 모듈의 요약" in runtime.messages[0]


def test_module_body_excludes_front_matter(project_root):
    add_module(project_root, "m1", "요약", body="## 목표\n값을 구한다\n")
    module = get_module(project_root, "m1")
    assert module.name == "m1" and module.summary == "요약"
    assert module.body.strip() == "## 목표\n값을 구한다" and "summary:" not in module.body
    assert get_module(project_root, "missing") is None
    assert [m.name for m in list_modules(project_root)] == ["m1", "sample-module"]


def test_req004_modules_independent_and_declarative():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    modules = list_modules(root)
    assert len(modules) >= 5
    headings = ("## 목표", "## 받는 것", "## 돌려주는 것", "## 제약", "## 조건과 규칙")
    for module in modules:
        others = [other.name for other in modules if other.name != module.name]
        assert not named_modules(module.body, others), module.name
        assert module.summary, module.name
        for heading in headings:
            assert heading in module.body, (module.name, heading)
        assert (root / "agent/modules" / module.name / "module.md").exists(), "folder name must equal module name"
    texts = [module.body for module in modules]
    texts += [(root / "agent/main.md").read_text(), (root / "agent/context/subagent.md").read_text()]
    numbered = re.compile(r"(?m)^\s*(\d+[.)]\s|Step\s*\d+|\d+\s*단계|단계\s*\d+)")
    for text in texts:
        assert not numbered.search(text), numbered.search(text).group(0)


def test_other_module_names_are_found_with_a_korean_particle_but_not_inside_a_path():
    names = ["run-tests", "report"]
    assert named_modules("결과는 run-tests를 쓴다", names) == ["run-tests"]
    assert named_modules("지적은 report에 적는다", names) == ["report"]
    assert named_modules("결과는 target/surefire-reports/ 아래에 있다", names) == []
