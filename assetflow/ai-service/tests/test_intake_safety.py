"""접수·실행 API 의 안전장치 회귀 테스트.

LLM 은 가짜 응답으로 바꾸므로 OpenAI 를 호출하지 않는다. DB 는 테스트마다 복제한
진짜 PostgreSQL 이고, 커밋과 롤백도 운영과 똑같이 일어난다.
"""

import json

import pytest
from sqlalchemy import text

from tests.seed import (
    add_assignment, add_item, add_user, approve_pending, audit_log_rows, rows, scalar,
    seed_base, seed_pending,
)

# 화면이 보내는 UUID 와 같은 길이의 멱등 키
KEY = "11111111-1111-4111-8111-111111111111"


class FakeReply:
    """LangChain 응답 중 decide 노드가 읽는 두 값만 흉내 낸다."""

    def __init__(self, content):
        self.content = content                                           # LLM 이 쓴 글
        self.usage_metadata = {"input_tokens": 100, "output_tokens": 10}  # 토큰 사용량


@pytest.fixture
def llm(monkeypatch, head_db):
    """정해 둔 답을 차례로 돌려주는 가짜 LLM. 호출 횟수는 calls 로 확인한다."""
    import app.routers.requests
    import app.services.nodes

    class FakeLLM:
        replies: list = []   # 돌려줄 답. 앞에서부터 하나씩 꺼낸다.
        calls: list = []     # 받은 메시지. 길이가 곧 호출 횟수다.

        def __init__(self, **kwargs):
            pass             # 모델 이름 같은 설정은 쓰지 않는다.

        def invoke(self, messages):
            FakeLLM.calls.append(messages)
            return FakeReply(FakeLLM.replies.pop(0))

    FakeLLM.replies, FakeLLM.calls = [], []                                   # 테스트마다 비운다
    monkeypatch.setattr(app.services.nodes, "ChatOpenAI", FakeLLM)            # 진짜 LLM 을 막는다
    monkeypatch.setattr(app.routers.requests, "engine", head_db.engine)       # 트레이스도 테스트 DB 에 쓴다
    return FakeLLM


def reply(item_id, qty=1, liability=False) -> str:
    """형식이 올바른 LLM 답."""
    return json.dumps({"target_item_id": item_id, "qty": qty,
                       "is_liability_topic": liability, "missing": []})


def seed_faulty_dock(db, *, stock: int = 5) -> dict:
    """점검에서 고장이 확인된 독과 규정 3개를 만든다."""
    with db.engine.begin() as c:
        base = seed_base(c, stock=stock, item_qty=2)
        c.execute(text(
            "INSERT INTO inspection (assignment_item_id, status, inspected_by, inspected_at) "
            "VALUES (:i, 'confirmed_faulty', :o, now())"
        ), {"i": base["item_id"], "o": base["operator_id"]})
        # 임베딩 조각이 없으면 검색은 규정 전체를 후보로 준다. API 키가 필요 없다.
        for key, subject in (("REPLACE-FAULTY", "replacement"),
                             ("INSPECTION-REQUIRED", "inspection"),
                             ("REPLACE-STOCK", "stock")):
            c.execute(text(
                "INSERT INTO policy (policy_key, version, effective_from, condition_text, "
                "                    allowed_action, subject) "
                "VALUES (:k, 1, '2026-01-01', '조건', '행동', CAST(:s AS policy_subject))"
            ), {"k": key, "s": subject})
    return base


def ask(api, user_id: int, *, key: str | None = None):
    """독 교체를 요청한다."""
    headers = {"x-user-id": str(user_id)}
    if key is not None:
        headers["Idempotency-Key"] = key
    return api.post("/requests", headers=headers,
                    json={"message": "독 하나 교체해 주세요"})


# ── 1. 실행 거부의 감사 기록 ────────────────────────────────────────

def test_a_denied_execution_is_refused_and_still_audited(api, head_db):
    """권한 없는 실행은 409 이고, 거부 기록이 커밋되며, 업무 데이터는 그대로다."""
    with head_db.engine.begin() as c:
        base = seed_base(c, stock=5, item_qty=2)
        case = approve_pending(c, base, seed_pending(c, base, qty=1))

    response = api.post("/executions",
                        headers={"x-user-id": str(base["employee_id"])},
                        json={"request_id": case["request_id"], "proposal_version": 1})

    assert response.status_code == 409
    assert response.json() == {"detail": "실행 권한이 없다"}
    assert audit_log_rows(head_db) == [{
        "action": "execute_replacement", "target_type": "assignment_item",
        "target_id": str(base["item_id"]), "result": "denied",
        "reason": "실행 권한이 없다"}]
    assert rows(head_db, "SELECT 1 FROM request_execution") == []             # 실행 기록 없음
    assert scalar(head_db, "SELECT on_hand_qty FROM asset_stock") == 5        # 재고 그대로
    assert scalar(head_db, "SELECT status::text FROM stock_reservation") == "held"  # 예약 그대로
    assert scalar(head_db, "SELECT state::text FROM request") == "ready_to_execute"  # 상태 그대로


# ── 2. LLM 응답 형식 ───────────────────────────────────────────────

BAD_REPLIES = {
    "JSON 이 아님": lambda i: "죄송하지만 도와드릴 수 없습니다",
    "객체가 아님": lambda i: "[1, 2]",
    "수량이 글자": lambda i: reply(i, qty="1"),
    "귀책 여부가 글자": lambda i: reply(i, liability="false"),
    "귀책 여부가 없음": lambda i: json.dumps({"target_item_id": i, "qty": 1}),
}


@pytest.mark.parametrize("name", BAD_REPLIES)
def test_a_malformed_reply_twice_leaves_nothing_behind(api, head_db, llm, name):
    """두 번 모두 형식이 틀리면 502 로 알리고 접수를 되돌린다.

    처리안 없는 요청은 담당자 목록에 나오지 않는다. "검토로 보냈다"고 답하면
    아무도 보지 못하는 요청이 남으므로, 접수되지 않았다고 사실대로 알린다.
    """
    base = seed_faulty_dock(head_db)
    bad = BAD_REPLIES[name](base["item_id"])
    llm.replies = [bad, bad]

    response = ask(api, base["employee_id"], key=KEY)

    assert response.status_code == 502
    assert response.json() == {
        "detail": "요청 내용을 해석하지 못해 접수하지 않았다. 다시 보내 주십시오"}
    assert len(llm.calls) == 2                                                # 딱 한 번만 다시 묻는다
    assert rows(head_db, "SELECT 1 FROM request") == []                       # 숨은 요청이 남지 않는다
    # 업무 데이터는 되돌려도 실패 원인과 실제로 쓴 토큰은 남는다.
    assert rows(head_db, "SELECT outcome, prompt_tokens, completion_tokens "
                         "FROM node_trace WHERE node_name = 'decide'") == [("failed", 200, 20)]


def test_the_same_key_works_after_a_failed_reply(api, head_db, llm):
    """실패한 응답은 저장하지 않으므로, 같은 멱등 키로 다시 보내면 정상 처리된다."""
    base = seed_faulty_dock(head_db)
    llm.replies = ["해석 불가", "해석 불가", reply(base["item_id"])]

    failed = ask(api, base["employee_id"], key=KEY)
    retried = ask(api, base["employee_id"], key=KEY)

    assert failed.status_code == 502
    assert retried.status_code == 200
    assert retried.json()["route"] == "propose"
    assert scalar(head_db, "SELECT count(*) FROM request") == 1
    pending = api.get("/proposals/pending",
                      headers={"x-user-id": str(base["operator_id"])}).json()["items"]
    assert [p["request_id"] for p in pending] == [retried.json()["request_id"]]  # 담당자 목록에 보인다


def test_a_malformed_reply_is_retried_once(api, head_db, llm):
    """두 번째 답이 올바르면 정상 처리하고, 토큰은 두 호출을 합쳐 기록한다."""
    base = seed_faulty_dock(head_db)
    llm.replies = ["```json {}```", reply(base["item_id"])]

    response = ask(api, base["employee_id"])

    assert response.status_code == 200
    assert response.json()["route"] == "propose"
    assert rows(head_db, "SELECT prompt_tokens, completion_tokens FROM node_trace "
                         "WHERE node_name = 'decide'") == [(200, 20)]


def test_a_valid_reply_is_not_retried(api, head_db, llm):
    """정상 답이면 LLM 을 한 번만 부른다. 비용과 평가 조건이 그대로다."""
    base = seed_faulty_dock(head_db)
    llm.replies = [reply(base["item_id"])]

    assert ask(api, base["employee_id"]).json()["route"] == "propose"
    assert len(llm.calls) == 1


# ── 3. 재고 부족의 근거 규정 ───────────────────────────────────────

def test_a_stock_shortage_cites_the_stock_policy(api, head_db, llm):
    """점검은 끝났고 재고만 없으면 점검 규정이 아니라 재고 규정을 인용한다."""
    base = seed_faulty_dock(head_db, stock=0)
    llm.replies = [reply(base["item_id"])]

    body = ask(api, base["employee_id"]).json()

    assert body["route"] == "need_review"
    assert body["reason"] == "교체 재고가 0 개뿐이다"
    assert body["policy_refs"] == [{"policy_key": "REPLACE-STOCK", "version": 1}]


# ── 4. 접수 멱등 키의 주인 ─────────────────────────────────────────

def test_an_intake_key_replays_only_for_its_owner(api, head_db, llm):
    """같은 사용자의 재시도에는 저장된 응답을, 다른 사용자에게는 409 만 준다."""
    base = seed_faulty_dock(head_db)
    with head_db.engine.begin() as c:
        other_id = add_user(c, "lee")
        add_item(c, base, assignment_id=add_assignment(c, other_id))
    llm.replies = [reply(base["item_id"])]

    first = ask(api, base["employee_id"], key=KEY)
    again = ask(api, base["employee_id"], key=KEY)
    other = ask(api, other_id, key=KEY)

    assert first.status_code == 200
    assert again.json() == first.json()                                       # 재시도는 같은 응답
    assert other.status_code == 409                                           # 남의 응답은 주지 않는다
    assert set(other.json()) == {"detail"}
    assert len(llm.calls) == 1                                                # LLM 은 처음 한 번뿐
    assert scalar(head_db, "SELECT count(*) FROM request") == 1
