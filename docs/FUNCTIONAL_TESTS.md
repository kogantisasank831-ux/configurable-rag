# Functional tests

These 12 tests use the package as a person does. Each one makes a new project folder from the starter files, changes
settings in `config`, and runs the `rag` command or the HTTP API against a real PostgreSQL database.

**They need no AI key and cost nothing.** A small stand-in on your computer takes the place of the AI model and gives
replies that each test has written down. So the tests show that the package finds, protects, passes on and records the
right things. They do not show how well a real model answers or writes SQL.

## Run them

You need Python 3.12 or 3.13, and Docker running. In the folder of the package:

```bash
python3 scripts/run_functional.py
```

On Windows, type `py` instead of `python3`. The script installs what it needs in `.venv`, starts a test database of its
own on port 15432, and removes it at the end. Your settings, documents and databases are not used.

Every line should end in `PASSED`. To run one test, give its number: `python3 scripts/run_functional.py --only test_04`.

Without Docker, use a PostgreSQL server for tests, version 13 or later, with a user that may create databases:

```bash
export RAG_TEST_POSTGRES_URL='postgresql://user:password@host:5432/database'
python3 scripts/run_functional.py
```

Each test creates a database named `rag_functional_...` there and deletes it afterwards. Nothing else is touched.

## What each test shows

| Test | What happens | What must be true |
|---|---|---|
| 01 Setup check | `rag check` with a good setup, then with the AI model switched off | The first passes. The second fails and names only the AI model |
| 02 Documents without AI | Add two documents, search, change one, delete it | The right document comes first. After the change only the new text is found, after deletion nothing of it |
| 03 Answer from a document | Ask about annual leave; then the AI gives an answer without a source | The first answer names its document. The second is withheld. Both are in the audit trail |
| 04 Access to documents | Alice may see RFQ-118, Bob RFQ-119 | Bob is refused RFQ-118 before the AI is called. A general question of Bob never brings up Alice's price |
| 05 Your own SQL query | Ask for the status of an RFQ, change it in the database, ask again | Each answer has the status of that moment, and the AI sees only the RFQ that was asked for |
| 06 SQL written by the AI | The AI writes a good query, then tries to delete rows and to read a hidden salary column | The good query gives the right counts. The others are refused, and no row is lost |
| 07 Chat | Ask, ask a follow-up, delete the chat | The follow-up is understood from the earlier question. Another person sees nothing. Deleting removes the text |
| 08 Guardrails | Email addresses in the question, document and answer; a blocked topic | The AI, the reader and the audit trail never get an address. The blocked question shows your message |
| 09 A PDF without search | Convert a PDF price list to Markdown and ask about it | The answer comes from the PDF, with document search off |
| 10 Backup model | The first model is down, then both are | The backup answers. With both down the person is told so, and no answer is made up |
| 11 Question routes | "What is a PO?" and "What is the status of RFQ-118?" | The first uses general knowledge and says so. The second uses only the database |
| 12 HTTP API | An application calls the API without a key, with a wrong key, for nobody, for Alice and for Bob | Only the call for Alice is answered |

## If one fails

The lines under the name of the test show the command that failed and what it printed. "The package called the AI more
often than the test expected" means that a change added a model call; check that it is wanted, then change the test.

"port is already allocated" means that another program uses port 15432. Stop it, or use `RAG_TEST_POSTGRES_URL`.

## With a real AI model

Real answers need a real model and your own questions. The steps are in [integration/README.md](../integration/README.md),
under "Real hosted model".
