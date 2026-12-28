"""A project folder like a user's, a throwaway PostgreSQL database, and a stand-in for the AI model.

Nothing inside the package is replaced: the tests run the `rag` command, which reads the starter files in `config`,
calls the stand-in over HTTP through LiteLLM and stores everything in PostgreSQL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
import sqlalchemy as sa

ROOT = Path(__file__).parents[2]
STARTER = ROOT / "examples" / "starter" / "config"
API_KEY = "functional-test-key"


class StandInAI:
    """An OpenAI-compatible server on this computer. It gives the replies of the test, in order.

    A reply is a text, or a function that writes one from what the model was sent. It keeps every request, so a test
    can check what the AI was told.
    """

    def __init__(self) -> None:
        self.replies: list[str | Callable[[str], str]] = []
        self.received: list[tuple[str, str]] = []  # model, everything it was sent
        self.unexpected = 0
        self.unavailable: set[str] = set()
        ai = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, body = ai._answer(sent)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _answer(self, sent: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = "\n".join(str(message["content"]) for message in sent["messages"])
        self.received.append((sent["model"], text))
        if sent["model"] in self.unavailable:
            return 503, {"error": {"message": "The stand-in is switched off", "type": "server_error"}}
        if not self.replies:
            self.unexpected += 1
            return 400, {"error": {"message": "The test expected no call", "type": "invalid_request_error"}}
        reply = self.replies.pop(0)
        message = {"role": "assistant", "content": reply(text) if callable(reply) else reply}
        return 200, {
            "id": "stand-in",
            "object": "chat.completion",
            "created": 0,
            "model": sent["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    def will_reply(self, *replies: str | Callable[[str], str]) -> None:
        self.replies += replies

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def if_told(fact: str, answer: str) -> Callable[[str], str]:
    """Give the answer only when the fact really reached the model, so that a broken lookup fails the test."""
    return lambda sent: answer if fact in sent else f"I was not told: {fact}"


class Project:
    def __init__(self, folder: Path, database: str, ai: StandInAI) -> None:
        self.folder, self.database, self.ai = folder, database, ai
        shutil.copytree(STARTER, folder / "config")
        self.secrets = {"RAG_POSTGRES_URL": database}
        self.initialized = False
        self._write_env()

    def _write_env(self) -> None:
        lines = [f'{name}="{value}"' for name, value in self.secrets.items()]
        (self.folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def secret(self, name: str, value: str) -> None:
        self.secrets[name] = value
        self._write_env()

    def set(self, **settings: Any) -> None:
        """Change lines in the files of config, as a person would in an editor."""
        for name, value in settings.items():
            changed = 0
            for path in (self.folder / "config").glob("*.yaml"):
                text = path.read_text(encoding="utf-8")
                line = f"{name}: {json.dumps(value)}"
                text, count = re.subn(rf"^{name}:.*$", lambda _: line, text, flags=re.MULTILINE)
                if count:
                    path.write_text(text, encoding="utf-8")
                changed += count
            assert changed == 1, f"The setting {name} is in {changed} places in the starter files"

    def use_ai(self) -> None:
        self.set(ai_model="openai/stand-in", ai_url=self.ai.url)
        self.secret("RAG_AI_KEY", "not-a-real-key")

    def use_search(self) -> None:
        self.set(search_enabled=True)

    def use_business_data(self, mode: str, queries: str) -> None:
        self.set(business_postgres_enabled=True, sql_mode=mode)
        self.secret("RAG_BUSINESS_POSTGRES_URL", self.database)
        self.file("config/queries.yaml", queries)

    def file(self, name: str, text: str) -> str:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return name

    def add_document(self, name: str, text: str, about: dict[str, Any] | None = None) -> None:
        """Put a document into the search. The first one also runs `rag init`, as start.py does."""
        if not self.initialized:
            self.rag("init")
            self.initialized = True
        self.file(name, text)
        more = ["--metadata", self.file(f"{name}.json", json.dumps(about))] if about else []
        self.rag("ingest", name, *more)

    def sql(self, *statements: str) -> list[Any]:
        """Run SQL as the owner of the business database. Returns the rows of the last statement."""
        engine = sa.create_engine(_driver(self.database))
        try:
            with engine.begin() as connection:
                for statement in statements:
                    done = connection.exec_driver_sql(statement)
                return [tuple(row) for row in done] if done.returns_rows else []
        finally:
            engine.dispose()

    def _environment(self) -> dict[str, str]:
        # Settings and keys of the person who runs the tests must not take part.
        kept = {k: v for k, v in os.environ.items() if not k.startswith(("RAG_", "OPENAI_", "LITELLM_"))}
        local = "127.0.0.1,localhost"
        more = {"NO_PROXY": local, "no_proxy": local, "LITELLM_LOCAL_MODEL_COST_MAP": "True"}
        source = os.pathsep.join(filter(None, (str(ROOT / "src"), kept.get("PYTHONPATH"))))
        return {**kept, **more, "PYTHONPATH": source, "PYTHONUTF8": "1"}

    def _command(self, *arguments: str) -> list[str]:
        return [sys.executable, "-m", "configurable_rag.cli", *arguments]

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._command(*arguments),
            cwd=self.folder,
            env=self._environment(),
            capture_output=True,
            encoding="utf-8",
            timeout=120,
        )

    def rag(self, *arguments: str) -> Any:
        """Run a command that must succeed, and return the JSON that it prints."""
        done = self.run(*arguments)
        assert done.returncode == 0, f"rag {' '.join(arguments)} failed:\n{done.stdout}\n{done.stderr}"
        return json.loads(done.stdout)

    def refused(self, *arguments: str) -> str:
        """Run a command that must be refused, and return what the person is told."""
        done = self.run(*arguments)
        assert done.returncode == 2, (
            f"rag {' '.join(arguments)} was not refused:\n{done.stdout}\n{done.stderr}"
        )
        return done.stderr.strip().splitlines()[-1]

    @contextmanager
    def serving(self) -> Iterator[Callable[..., tuple[int, Any]]]:
        """Start `rag serve` and give a function that calls it."""
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        self.set(api_port=port)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(
            path: str, body: Any = None, *, key: str | None = API_KEY, person: str | None = None
        ) -> tuple[int, Any]:
            headers = {"Content-Type": "application/json"}
            headers |= {"Authorization": f"Bearer {key}"} if key else {}
            headers |= {"X-RAG-User": person} if person else {}
            data = None if body is None else json.dumps(body).encode()
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data, headers)
            try:
                with opener.open(request, timeout=60) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)

        log = self.folder / "server.log"
        with log.open("wb") as output:
            server = subprocess.Popen(
                self._command("serve"),
                cwd=self.folder,
                env=self._environment(),
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 60
                while True:
                    try:
                        call("/health")
                        break
                    except OSError:
                        said = log.read_text(encoding="utf-8", errors="replace")
                        assert server.poll() is None, f"The API stopped:\n{said}"
                        assert time.monotonic() < deadline, f"The API did not start:\n{said}"
                        time.sleep(0.2)
                yield call
            finally:
                server.terminate()
                server.wait(timeout=30)


def _driver(url: str) -> sa.URL:
    return sa.make_url(url).set(drivername="postgresql+psycopg")


@pytest.fixture
def ai() -> Iterator[StandInAI]:
    server = StandInAI()
    yield server
    server.close()
    assert not server.unexpected, "The package called the AI more often than the test expected"
    assert not server.replies, f"The package never asked for {len(server.replies)} of the replies"


@pytest.fixture
def project(tmp_path: Path, ai: StandInAI) -> Iterator[Project]:
    """An empty project with a new database, which is deleted afterwards."""
    url = os.environ.get("RAG_TEST_POSTGRES_URL")
    if not url:
        message = "Set RAG_TEST_POSTGRES_URL, or use scripts/run_functional.py"
        if os.environ.get("RAG_REQUIRE_INTEGRATION") == "1":
            pytest.fail(message, pytrace=False)
        pytest.skip(message)
    name = f"rag_functional_{uuid.uuid4().hex[:12]}"
    server = sa.create_engine(_driver(url), isolation_level="AUTOCOMMIT")
    try:
        with server.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        try:
            folder = tmp_path / "project"
            folder.mkdir()
            address = sa.make_url(url).set(database=name).render_as_string(hide_password=False)
            yield Project(folder, address, ai)
        finally:
            with server.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        server.dispose()
