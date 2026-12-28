# Who may read what with SQL

With this switched on, every person has access levels. A level says which tables, which columns, which rows and which of
your own queries SQL may use for that person. Your logic decides who has which level. It is off by default, and works
for [SQL that the AI writes and for your own queries](SQL.md).

## Switching it on

```yaml
# config/sql.yaml
sql_access_enabled: true
```

The rules are in `config/sql_access.yaml`. The tables, columns and queries they name come from `config/queries.yaml`. A
level can only make that list smaller, never larger.

```yaml
who:                                   # how the level of a person is found
  source: mariadb
  query: SELECT role AS level, region FROM staff WHERE login = :user_id

default:                               # for people without a level. Empty: they can read nothing

levels:                                # the highest first
  management:
    tables: all
    queries: all
  sales:
    queries: [stock]
    tables:
      mariadb:
        customers:                     # nothing behind it: all listed columns, all rows
        orders:
          hide: [margin]
          rows:
            - {region: {person: region}}
            - {owner: {person: user_id}}
```

Here `sales` reads the orders of its own region, and also its own orders in other regions, but never the margin.

See what one person gets, before anybody asks a question:

```bash
rag access --user alice
```

## The logic that finds the level

Choose one of four ways under `who`:

| Way | Use it when |
|---|---|
| `people: {alice: management, bob: [sales, audit]}` | There are a few people, and changes are rare |
| `source` and `query` | A table of yours already knows roles, regions or teams |
| `function: config/access_rules.py:levels` | The level depends on anything else: the time, a contract, another system |
| `scope: access_level` | Your application knows the level already and sends it with each question |

**A query** returns the column `level`, and may return more columns. Those are values for the row rules, such as `region`
above. Somebody with several regions has several rows. `:user_id` is the person who asks; every other trusted value of your
application works in the same way.

**A function** is Python code of yours in the package folder:

```python
# config/access_rules.py
def levels(person, scope):
    if person.endswith("@partner.example"):
        return {"levels": "partner", "values": {"region": ["EU", "US"]}}
    if scope.get("department") == "finance":
        return ["finance"]
    return None                        # no level: the default counts
```

**From your application**, in Python: `rag.ask("...", scope={"user_id": "alice", "access_level": "sales"})`. Over HTTP it
is the header `X-RAG-Level`, with commas between several levels. This header counts only with `who: {scope: ...}`.

The level is looked up again for every question, so a change in your table counts at once.

## What a level can open

| Part | Meaning |
|---|---|
| `tables: all` | Every table in `queries.yaml`, whole |
| `columns: [a, b]` | Only these columns |
| `hide: [a, b]` | All listed columns but these. A column that you add to `queries.yaml` later is then open, so prefer `columns` for sensitive tables |
| `rows` | A list of conditions. A row is readable when it fits **one** of them. Within one, **every** column must fit |
| `queries: [stock]` or `all` | Which of your own queries may run. Left out: none |

One condition compares columns, also columns that nobody may read:

| Rule | A row fits when the column |
|---|---|
| `{person: region}` | equals the person's value, or one of the values |
| `{equals: paid}`, `{equals: [open, paid]}` | equals the value, or one of them |
| `{not_equals: secret}` | is filled in and is none of these |
| `{min: 100, max: 5000}`, `{min: 2026-01-01}` | is a number or a date within these limits |

Put quotes around words that YAML reads as yes or no, such as `"NO"` for Norway.

**Several levels.** If two levels open the same table or query, the one higher in the file counts for it. They are never
mixed, because the columns of one and the rows of the other could together show what neither allows.

**Your own queries** are allowed or not as a whole; row rules do not change them. To limit their rows, use a parameter
with `source: scope`. It can take the trusted values of your application, and the columns of the lookup:

```yaml
sql: SELECT name, total FROM orders WHERE region = :region
parameters:
  region: {type: string, source: scope}
```

It takes one value. A person with several regions cannot run this query.

## What happens with a question

1. The question must name the person: `--user alice`, `scope={"user_id": ...}` or the header `X-RAG-User`. Without a name
   it is refused.
2. The level is found. If that fails, no query runs.
3. The AI is told only of the tables, columns and queries of this person.
4. Its SQL is checked against the same list, and each table is replaced by a subquery with only the allowed columns and
   rows. This happens again directly before the query runs.
5. When rows were left out, the result says so to the AI, so that a total over one region need not look like the total of
   the company.

The answer to a question about closed data is that nothing was found. It does not say that the data exists. The audit
trail keeps the levels that were used.

## What to know

- **The package does not check who somebody is.** It believes the name and the level that your application sends; see
  [ACCESS.md](ACCESS.md#what-the-package-trusts).
- A level that the file does not know, such as `suspended`, opens nothing. It does not get the `default` either.
- A person without any value for a row rule, such as an empty region, cannot read that table.
- Give the package a database user that may only read these tables. These rules come on top of that.
- **Not covered:** rows that a job copies into the document search are documents, with [lists of people](ACCESS.md) of their
  own. Files in the `context` folder go to everyone.
- An answer stays in the chat of the person who got it, also after the level changes. Chats must be separated by person: `user_id`
  belongs in `chat_scope_fields`, or the settings do not load. A question that was stopped and is resumed within
  `resume_hours` can still use rows that it had read before.
- Row rules cost some speed on large tables, because the database first collects the allowed rows. An index on the
  column of the rule helps.
