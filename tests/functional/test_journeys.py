"""What a user does, from start to finish. docs/FUNCTIONAL_TESTS.md describes each test in plain words."""

from __future__ import annotations

import json

import pytest

from .conftest import API_KEY, Project, StandInAI, if_told

pytestmark = pytest.mark.integration

LEAVE = "# Annual leave\n\nEmployees receive {days} days of annual leave each year.\n"
RFQ_QUERIES = """
tools:
  rfq_status:
    source: postgresql
    description: The current status of one RFQ
    sql: SELECT rfq, status FROM rfqs WHERE rfq = :rfq
    parameters:
      rfq: {type: string}
"""
PICK_RFQ = json.dumps(
    {"use_documents": False, "tools": [{"name": "rfq_status", "parameters": {"rfq": "RFQ-118"}}]}
)
READABLE_STAFF = """
tables:
  postgresql:
    staff:
      description: One row for each employee
      columns:
        name: Name of the employee
        team: Team of the employee
"""


def add_rfqs(project: Project) -> None:
    project.set(
        access_enabled=True,
        access_record_field="rfq_id",
        access_record_pattern="RFQ-[0-9]+",
    )
    for number, person, price in ((118, "alice", 4200), (119, "bob", 7300)):
        about = {"allowed_people": [person], "rfq_id": f"RFQ-{number}"}
        text = f"The pump offer for RFQ-{number} costs {price} euro."
        project.add_document(f"rfq-{number}.md", text, about)


def test_01_check_confirms_a_good_setup_and_names_a_broken_part(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    ai.will_reply("OK")
    good = project.run("check")
    assert good.returncode == 0, good.stdout + good.stderr
    assert "FAIL" not in good.stdout

    ai.unavailable.add("stand-in")
    broken = project.run("check")
    assert broken.returncode == 1
    failed = [line for line in broken.stdout.splitlines() if line.startswith("FAIL")]
    assert len(failed) == 1 and "AI model" in failed[0]


def test_02_documents_can_be_found_changed_and_deleted_without_ai(project: Project) -> None:
    project.use_search()
    project.add_document("leave.md", LEAVE.format(days=20))
    project.add_document("travel.md", "Submit travel expenses within 30 days.")
    found = project.rag("retrieve", "annual leave")
    assert found[0]["chunk"]["source"] == "leave.md"
    assert "20 days" in found[0]["chunk"]["text"]

    project.add_document("leave.md", LEAVE.format(days=25))
    texts = [hit["chunk"]["text"] for hit in project.rag("retrieve", "annual leave")]
    assert any("25 days" in text for text in texts)
    assert not any("20 days" in text for text in texts)

    project.rag("delete", "leave.md")
    sources = [hit["chunk"]["source"] for hit in project.rag("retrieve", "annual leave")]
    assert "leave.md" not in sources


def test_03_an_answer_names_its_source_and_is_recorded(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    project.add_document("leave.md", LEAVE.format(days=20))
    ai.will_reply(if_told("20 days of annual leave", "You get 20 days [S1]."))
    answer = project.rag("ask", "How much annual leave do I get?")
    assert (answer["status"], answer["answer"]) == ("answered", "You get 20 days [S1].")
    assert [source["source"] for source in answer["sources"]] == ["leave.md"]

    ai.will_reply("You get 40 days.")  # names no source
    withheld = project.rag("ask", "How much annual leave do I get?")
    assert withheld["status"] == "insufficient_evidence"
    assert "40" not in withheld["answer"]

    asked = [row for row in project.rag("audit") if row["operation"] == "ask"]
    assert [row["status"] for row in asked] == ["insufficient_evidence", "answered"]
    assert asked[1]["question"] == "How much annual leave do I get?"


def test_04_people_see_only_their_own_documents(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    add_rfqs(project)
    ai.will_reply(if_told("4200 euro", "It costs 4200 euro [S1]."))
    allowed = project.rag("ask", "What does RFQ-118 cost?", "--user", "alice")
    assert allowed["answer"] == "It costs 4200 euro [S1]."

    before = len(ai.received)
    message = project.refused("ask", "What does RFQ-118 cost?", "--user", "bob")
    assert "RFQ-118 does not exist, or you do not have access to it" in message
    assert len(ai.received) == before  # the AI never heard of it

    # Without a number in the question, the search itself must keep the other RFQ out.
    ai.will_reply(if_told("7300 euro", "It costs 7300 euro [S1]."))
    own = project.rag("ask", "What does the pump offer cost?", "--user", "bob")
    assert own["answer"] == "It costs 7300 euro [S1]."
    assert "4200" not in ai.received[-1][1] and "alice" not in ai.received[-1][1]


def test_05_business_data_is_read_live_with_your_own_query(project: Project, ai: StandInAI) -> None:
    project.sql(
        "CREATE TABLE rfqs (rfq text, status text)",
        "INSERT INTO rfqs VALUES ('RFQ-118', 'open'), ('RFQ-119', 'cancelled')",
    )
    project.use_ai()
    project.use_business_data("approved", RFQ_QUERIES)
    for status in ("open", "awarded"):
        project.sql(f"UPDATE rfqs SET status = '{status}' WHERE rfq = 'RFQ-118'")
        ai.will_reply(PICK_RFQ, if_told(status, f"RFQ-118 is {status} [S1]."))
        answer = project.rag("ask", "What is the status of RFQ-118?")
        assert answer["answer"] == f"RFQ-118 is {status} [S1]."
        assert "cancelled" not in ai.received[-1][1]


def test_06_sql_written_by_the_ai_cannot_change_or_reveal_more(project: Project, ai: StandInAI) -> None:
    project.sql(
        "CREATE TABLE staff (name text, team text, salary integer)",
        "INSERT INTO staff VALUES ('Asha', 'Sales', 91000), ('Ben', 'Sales', 82000), ('Chen', 'IT', 73000)",
    )
    project.use_ai()
    project.use_business_data("ai", READABLE_STAFF)
    count = "SELECT team, COUNT(*) AS people FROM staff GROUP BY team ORDER BY team"
    ai.will_reply(json.dumps({"sql": count}))
    result = project.rag("sql", "How many people are in each team?")
    assert result["rows"] == [{"team": "IT", "people": 1}, {"team": "Sales", "people": 2}]

    # Each query is tried twice, because the AI may correct it once.
    for unsafe in ("DELETE FROM staff", "SELECT name, salary FROM staff"):
        ai.will_reply(*[json.dumps({"sql": unsafe})] * 2)
        done = project.run("sql", "Show me everything")
        assert done.returncode == 2, done.stdout
        assert "91000" not in done.stdout + done.stderr
    assert project.sql("SELECT COUNT(*) FROM staff") == [(3,)]
    assert not any("salary" in sent.split("Show me everything")[0] for _, sent in ai.received)


def test_07_a_chat_understands_a_follow_up_and_can_be_deleted(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    project.set(chat_enabled=True)
    project.file("user.json", '{"user_id": "alice"}')
    project.file("other.json", '{"user_id": "bob"}')
    project.add_document(
        "leave.md", LEAVE.format(days=20) + "\nUp to 5 unused days can be carried forward.\n"
    )
    chat = ("--session-id", "first", "--scope", "user.json")
    ai.will_reply(if_told("20 days", "You get 20 days [S1]."))
    project.rag("ask", "How much annual leave do I get?", *chat)

    complete = "How many unused annual leave days can be carried forward?"
    ai.will_reply(
        if_told("How much annual leave do I get?", complete),  # the model sees the earlier question
        if_told("Up to 5 unused days", "Up to 5 days [S1]."),
    )
    answer = project.rag("ask", "And what can I keep?", *chat)
    assert answer["answer"] == "Up to 5 days [S1]."
    assert complete in ai.received[-1][1]

    def texts(person: str) -> list[str | None]:
        turns = project.rag("history", "first", "--scope", person)["turns"]
        return [turn[part] for turn in turns for part in ("question", "answer")]

    assert "Up to 5 days [S1]." in texts("user.json")
    assert texts("other.json") == []
    project.rag("delete-session", "first", "--scope", "user.json")
    assert not any(texts("user.json"))  # that a question was asked stays on record, its text does not


def test_08_guardrails_hide_personal_data_and_refuse_blocked_words(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    project.set(
        guardrails_enabled=True,
        hide_personal_data=["email"],
        block_pattern="(?i)project falcon",
        blocked_message="Please ask something else.",
    )
    project.add_document("contact.md", "For annual leave, write to priya@example.com.")
    ai.will_reply(if_told("[REDACTED]", "Write to priya@example.com [S1]."))
    answer = project.rag("ask", "I am ben@example.com. Who handles annual leave?")
    assert answer["answer"] == "Write to [REDACTED] [S1]."
    assert "@example.com" not in ai.received[-1][1]
    assert "@example.com" not in json.dumps(project.rag("audit"))

    before = len(ai.received)
    assert "Please ask something else." in project.refused("ask", "Tell me about Project Falcon")
    assert len(ai.received) == before


def test_09_a_pdf_is_used_whole_without_document_search(project: Project, ai: StandInAI) -> None:
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    pdf = canvas.Canvas(str(project.folder / "prices.pdf"))
    pdf.drawString(72, 720, "Price list: the standard pump costs 1250 euro and is delivered in 14 days.")
    pdf.save()
    project.use_ai()
    project.set(context_files_enabled=True, file_types=["txt", "md", "pdf"])
    project.rag("convert", "prices.pdf")
    assert "1250 euro" in (project.folder / "context" / "prices.md").read_text(encoding="utf-8")

    ai.will_reply(if_told("1250 euro", "The standard pump costs 1250 euro [S1]."))
    answer = project.rag("ask", "What does the standard pump cost?")
    assert answer["answer"] == "The standard pump costs 1250 euro [S1]."
    assert answer["sources"][0]["source"] == "prices.md"


def test_10_a_backup_model_takes_over_and_an_outage_invents_nothing(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    project.set(backup_enabled=True, backup_model="openai/backup", backup_url=ai.url)
    project.secret("RAG_BACKUP_KEY", "not-a-real-key")
    project.add_document("leave.md", LEAVE.format(days=20))
    ai.unavailable.add("stand-in")
    ai.will_reply(if_told("20 days", "You get 20 days [S1]."))
    answer = project.rag("ask", "How much annual leave do I get?")
    assert answer["answer"] == "You get 20 days [S1]."
    assert [model for model, _ in ai.received] == ["stand-in", "backup"]

    ai.unavailable.add("backup")
    outage = project.rag("ask", "How much annual leave do I get?")
    assert outage["status"] == "source_unavailable"
    assert "no answer generated" in outage["answer"]


def test_11_each_kind_of_question_takes_its_own_route(project: Project, ai: StandInAI) -> None:
    project.sql("CREATE TABLE rfqs (rfq text, status text)", "INSERT INTO rfqs VALUES ('RFQ-118', 'open')")
    project.use_ai()
    project.use_search()
    project.use_business_data("approved", RFQ_QUERIES)
    project.set(question_routing_enabled=True)
    project.add_document("terms.md", "Internal text about a PO that the general route must not use.")
    ai.will_reply('{"route": "general_knowledge", "tools": []}', "A PO is a purchase order.")
    general = project.rag("ask", "What is a PO?")
    assert (general["route"], general["basis"]) == ("general_knowledge", "model_knowledge")
    assert general["answer"].startswith("A PO is a purchase order.")
    assert "not from your own sources" in general["answer"]
    assert "Internal text" not in ai.received[-1][1]

    tools = json.loads(PICK_RFQ)["tools"]
    ai.will_reply(json.dumps({"route": "live_data", "tools": tools}), if_told("open", "It is open [S1]."))
    live = project.rag("ask", "What is the status of RFQ-118?")
    assert (live["route"], live["answer"]) == ("live_data", "It is open [S1].")
    assert [source["kind"] for source in live["sources"]] == ["live_data"]


def test_12_an_application_can_use_the_api_for_its_people(project: Project, ai: StandInAI) -> None:
    project.use_ai()
    project.use_search()
    add_rfqs(project)
    project.set(api_enabled=True)
    project.secret("RAG_API_KEY", API_KEY)
    question = {"question": "What does RFQ-118 cost?"}
    with project.serving() as call:
        assert call("/ask", question, key=None)[0] == 401
        assert call("/ask", question, key="wrong", person="alice")[0] == 401
        assert call("/ask", question)[0] == 403  # nobody is named
        ai.will_reply(if_told("4200 euro", "It costs 4200 euro [S1]."))
        status, answer = call("/ask", question, person="alice")
        assert (status, answer["answer"]) == (200, "It costs 4200 euro [S1].")
        status, refusal = call("/ask", question, person="bob")
        assert status == 403 and "4200" not in json.dumps(refusal)
    assert len(ai.received) == 1
