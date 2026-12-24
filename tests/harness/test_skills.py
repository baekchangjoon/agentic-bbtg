import re

import pytest
import yaml

from harness.entry import run
from harness.skills import FIELDS, describe, get_skill, list_skills, problems, skill_problems
from tests.harness.conftest import REPO_ROOT, add_skill, named_skills


def test_req003_new_skill_listed(make_ctx, fake_runtime, project_root):
    add_skill(project_root, "brand-new", "새 스킬의 요약")
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    assert "brand-new" in runtime.messages[0] and "새 스킬의 요약" in runtime.messages[0]


def test_skill_body_excludes_front_matter(project_root):
    add_skill(project_root, "m1", "요약", body="## 목표\n값을 구한다\n")
    skill = get_skill(project_root, "m1")
    assert skill.name == "m1" and skill.summary == "요약"
    assert skill.body.strip() == "## 목표\n값을 구한다" and "description:" not in skill.body
    assert get_skill(project_root, "missing") is None
    assert [m.name for m in list_skills(project_root)] == ["m1", "sample-skill"]


def test_req004_skills_independent_and_declarative():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    skills = list_skills(root)
    assert len(skills) >= 5
    headings = ("## 목표", "## 받는 것", "## 돌려주는 것", "## 제약", "## 조건과 규칙")
    for skill in skills:
        others = [other.name for other in skills if other.name != skill.name]
        # as a word of its own: a file name such as judge_report.py does not name the skill "report",
        # a Korean particle attached to a name (report에) still does
        named = named_skills(skill.body, others)
        assert not named, (skill.name, named)
        assert skill.summary, skill.name
        for heading in headings:
            assert heading in skill.body, (skill.name, heading)
        assert (root / "skills" / skill.name / "SKILL.md").exists(), "folder name must equal skill name"
    texts = [skill.body for skill in skills]
    texts += [(root / "agent/main.md").read_text(), (root / "agent/context/subagent.md").read_text()]
    numbered = re.compile(r"(?m)^\s*(\d+[.)]\s|Step\s*\d+|\d+\s*단계|단계\s*\d+)")
    for text in texts:
        assert not numbered.search(text), numbered.search(text).group(0)


def test_other_skill_names_are_found_with_a_korean_particle_but_not_inside_a_path():
    names = ["run-tests", "report"]
    assert named_skills("결과는 run-tests를 쓴다", names) == ["run-tests"]
    assert named_skills("지적은 report에 적는다", names) == ["report"]
    assert named_skills("결과는 target/surefire-reports/ 아래에 있다", names) == []
    assert named_skills("판정은 judge_report.py로 검증한다", names) == []


def test_req003_every_skill_is_an_agent_skill_under_skills():
    """The form of https://agentskills.io/specification, read here without the harness's own reader."""
    folders = sorted(path for path in (REPO_ROOT / "skills").iterdir() if path.is_dir())
    assert len(folders) >= 11 and [skill.name for skill in list_skills(REPO_ROOT)] == [f.name for f in folders]
    assert problems(REPO_ROOT) == [] and not (REPO_ROOT / "agent/modules").exists()
    for folder in folders:
        text = (folder / "SKILL.md").read_text(encoding="utf-8")
        head = yaml.safe_load(text.split("---", 2)[1])
        assert set(head) <= FIELDS, (folder.name, set(head) - FIELDS)
        assert head["name"] == folder.name and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", head["name"])
        assert 1 <= len(head["name"]) <= 64 and 1 <= len(head["description"]) <= 1024
        assert "쓸 때: " in head["description"], "the description says when to use it"
        for key, value in (head.get("metadata") or {}).items():
            assert isinstance(key, str) and isinstance(value, str), (folder.name, key)
        assert len(text.splitlines()) < 500, "the specification asks for a body under 500 lines"


def test_req003_description_and_flags_are_read_from_the_skill(project_root):
    add_skill(project_root, "apart", "판정한다", use_when="커밋 전에", head="own_session: true\nread_only: true\n")
    add_skill(project_root, "plain", "쓴다")
    apart, plain = (get_skill(project_root, name) for name in ("apart", "plain"))
    assert (apart.summary, apart.use_when, apart.own_session, apart.read_only) == ("판정한다", "커밋 전에", True, True)
    assert describe(apart) == "판정한다. 쓸 때: 커밋 전에"
    assert (plain.summary, plain.use_when, plain.own_session, plain.read_only) == ("쓴다", "", False, False)
    assert apart.folder == project_root / "skills/apart"


HEAD = "name: a-skill\ndescription: 무엇을 한다\n"


@pytest.mark.parametrize("head, word", [
    (HEAD.replace("a-skill", "other-name"), "folder's name"),
    (HEAD.replace("a-skill", "A_Skill"), "lower-case"),
    (HEAD.replace("a-skill", "a--skill"), "lower-case"),
    ("name: a-skill\n", "description"),
    ("name: a-skill\ndescription: " + "가" * 1025 + "\n", "description"),
    (HEAD + "summary: 옛 머리말\n", "summary"),
    (HEAD + "own_session: true\n", "own_session"),
    (HEAD + "metadata:\n  own-session: true\n", "metadata"),
    (HEAD + "compatibility: " + "x" * 501 + "\n", "compatibility"),
    (HEAD + 'compatibility: ""\n', "compatibility"),
    (HEAD + "allowed-tools: [Read]\n", "allowed-tools"),
    (HEAD.replace("a-skill", "-a-skill"), "lower-case"),
    (HEAD.replace("a-skill", "a" * 65), "lower-case"),
    (HEAD + 'metadata:\n  own_session: "true"\n', "own-session"),
    (HEAD + 'metadata:\n  read-only: "yes"\n', "read-only"),
    ("- name\n- description\n", "list of fields"),
    ("name: [a-skill\n", "YAML"),
])
def test_req003_skill_that_departs_from_the_form_is_named_and_not_listed(project_root, head, word):
    folder = project_root / "skills/a-skill"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\n{head}---\n## 목표\n")
    assert any(word in problem for problem in skill_problems(folder)), skill_problems(folder)
    assert get_skill(project_root, "a-skill") is None
    assert any(problem.startswith("skills/a-skill: ") for problem in problems(project_root))


@pytest.mark.parametrize("text, word", [
    ("## 목표\n머리말이 없다\n", "no front matter"),
    (b"---\nname: a-skill\ndescription: \xff\xfe\n---\n", "UTF-8"),
])
def test_req003_file_without_a_readable_head_is_named(project_root, text, word):
    folder = project_root / "skills/a-skill"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_bytes(text if isinstance(text, bytes) else text.encode())
    assert word in skill_problems(folder)[0] and get_skill(project_root, "a-skill") is None


def test_req003_three_hyphens_inside_a_value_do_not_end_the_head(project_root):
    add_skill(project_root, "dashed", "앞 --- 뒤", body="## 목표\n본문의\n---\n줄도 남는다\n")
    skill = get_skill(project_root, "dashed")
    assert skill.summary == "앞 --- 뒤" and skill.body == "## 목표\n본문의\n---\n줄도 남는다\n"


def test_req003_run_is_refused_before_any_session_while_a_skill_is_not_listed(make_ctx, fake_runtime, project_root):
    (project_root / "skills/no-file").mkdir(parents=True)
    old = project_root / "agent/modules/left-behind"
    old.mkdir(parents=True)
    (old / "module.md").write_text("---\nname: left-behind\nsummary: 옛 자리\n---\n")
    runtime = fake_runtime([lambda tools, message: "done"])
    with pytest.raises(ValueError, match="Agent Skills form") as refused:
        run(make_ctx(), runtime)
    assert "skills/no-file: no SKILL.md" in str(refused.value)
    assert "agent/modules/left-behind/module.md" in str(refused.value) and "skills/<name>/SKILL.md" in str(refused.value)
    assert runtime.messages == []
