# D-20261228-01: Cut SQL down to access levels before the AI sees it

- Date: 2026-12-28
- Status: proposed
- Decided by: Sasank (owner) asked for access levels on tables, columns and rows, found by a logic; the design is Claude's
- Related IDs: RAG-038, RAG-039, RAG-047, RAG-065 to RAG-070
- Supersedes: none

## Context
AI-written SQL had one list of tables and columns for everybody, and `scope` for own rows. A person could not have more or
fewer columns than another, and approved queries were open to everyone who could ask.

## Options considered
- Roles and row security in the database: the strongest, but it differs per server, MySQL has no row security, and every
  project would need to manage database users for people.
- Checking the finished SQL or its result: a total over hidden rows no longer shows where it came from.
- Levels that cut the list of tables down for each request, before the AI is asked and again before the query runs.

## Decision
The third. Four ways find the level: a list, a query, a Python function or the calling application. When two levels open
the same table, the higher one counts; their columns and rows are never combined. Rows are limited inside the subquery that
already replaces each table. That subquery ends in a limit, because PostgreSQL and MariaDB otherwise ran the conditions of
the question first, and an error such as a division by zero could tell what a hidden row holds.

## Consequences
The database collects the allowed rows first, which costs speed on large tables. Approved queries are allowed or not as a
whole. A read-only database user with few rights stays necessary.
