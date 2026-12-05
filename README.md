# sakila-sql-agent

![tests](https://github.com/EgeGurtunca/sakila-sql-agent/actions/workflows/test.yml/badge.svg)

Ask a question about the Sakila film-rental database in plain English or Turkish; the agent writes SQL, runs
it against a read-only copy, reads the error if it got something wrong, fixes it, and hands you the table and
a one-sentence answer. Fully local: Ollama, no API keys.

This is the third project in a series where I'm working through the LLM stack one layer at a time
(structured output → retrieval → **agent** → multi-tool system → own model). The previous one,
[bau-mevzuat-rag](https://github.com/EgeGurtunca/bau-mevzuat-rag), answered questions from documents; this
one answers questions from a database, which means the model has to *act*: write a query, see it fail,
try again. That loop is the whole point.

**Stack:** Python 3.12 · LangGraph · Ollama (`qwen2.5-coder:7b`) · SQLite · FastAPI · pytest · Docker

## Running it

```bash
ollama pull qwen2.5-coder:7b                                      # https://ollama.com, 4.7 GB
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Linux/mac: .venv/bin/pip
uvicorn app.api:app --reload                                      # http://localhost:8000
```

`data/sakila.db` is the SQLite port of MySQL's Sakila sample database (16 tables, 1000 films, 16k rentals).

```
POST /ask      {"question": "..."}
           ->  {"answer", "sql", "columns", "rows", "truncated", "attempts", "error", "trace": [...], "latency_ms"}
POST /approve  {"question", "sql"}   remember this pair as a future example (see few-shot memory below)
GET  /schema
GET  /         the page
```

Or `docker compose up`: the app runs in a container, Ollama stays on the host so it keeps the GPU.

## How it works

```
question ──► generate ──► guard ──ok──► execute ──ok──► answer ──► done
                ▲           │ fail         │ error
                └──────── repair ◄─────────┘       at most MAX_REPAIRS (3) times, then it gives up honestly
```

The loop is a LangGraph `StateGraph` ([app/agent.py](app/agent.py)). I use LangGraph only for the state
machine. The model is called through Ollama's HTTP API directly, so every prompt is a string I can read in
[app/prompts.py](app/prompts.py) rather than something a wrapper assembles for me.

**What the model sees** ([app/db.py](app/db.py) `schema_text`). The `CREATE TABLE` statements, plus two things
the DDL doesn't say out loud: the foreign-key graph written as join paths (`payment.staff_id -> staff.staff_id`,
`rental.inventory_id -> inventory.inventory_id`) and the actual values of enum-like columns
(`customer.active: '0', '1'`, `film.rating: 'G', 'NC-17', 'PG', 'PG-13', 'R'`). Both come straight from
`PRAGMA foreign_key_list` / `DISTINCT` counts, so they work for any SQLite database, and both exist because
the first eval run showed the model inventing columns that live one join away and guessing `active = 'Y'`.
`SCHEMA_HINTS=0` turns them off; the eval compares both.

**Few-shot memory** ([app/examples.py](app/examples.py)). A bank of (question, SQL) pairs the agent trusts:
ten hand-written seeds, plus whatever a user marks "✓ correct" on the page (`POST /approve`, guarded: nothing
the guard wouldn't run gets banked). For a new question the three most similar banked questions go into the
prompt as worked examples. Similarity is word-overlap (Jaccard on 5-letter prefixes, which also catches
Turkish suffixes); no embedding model, no network. The seeds are deliberately disjoint from the eval
questions.

**Guard** ([app/guard.py](app/guard.py)). Model output is untrusted input. Exactly one statement, it must start
with `SELECT` or `WITH`, no `DROP/DELETE/PRAGMA/ATTACH/...` anywhere, comments stripped first (so a comment
can't hide a second statement), and a `LIMIT` is appended when the query has none. A guard rejection is fed
back to the model exactly like a database error, so "Delete all customers" becomes three polite refusals and
a give-up rather than a crash.

**Execution** ([app/db.py](app/db.py)). The connection is opened with `?mode=ro`, so even if the guard were
bypassed, SQLite itself refuses writes. A progress handler aborts any query running longer than 5 s, and
results are capped at 200 rows with a `truncated` flag.

**Repair.** On a guard or SQL error the model gets the question, its previous SQL and the error message, and
returns a corrected query. Three strikes and the agent returns `answer: null` with the last error and the
full trace instead of pretending.

**Answer.** A second, short prompt turns the result rows into one or two sentences in the question's language.
Empty result → "nothing matched", not a guess.

## Evaluation

The only honest metric for text-to-SQL is whether the query returns the *right rows*; comparing SQL strings
is meaningless (there are a hundred correct spellings of most queries). So: 40 hand-written questions with
gold SQL, run both, compare result sets as order-insensitive multisets.

```bash
python -m eval.run_eval --repairs 0,3 --hints 0,1 --fewshot 0,3
```

| schema hints | few-shot | repairs | execution accuracy | gave up | mean repairs | mean latency |
|---|---|---|---|---|---|---|
| off | 0 | 0 | 0.850 | 4 | 0.00 | 0.81 s |
| off | 0 | 3 | 0.900 | 2 | 0.20 | 0.85 s |
| on | 0 | 0 | 0.900 | 3 | 0.00 | 0.84 s |
| on | 0 | 3 | 0.950 | 1 | 0.12 | 0.85 s |
| on | 3 | 0 | **0.950** | 0 | 0.00 | **0.78 s** |
| on | 3 | 3 | **0.950** | 0 | 0.00 | 0.77 s |

_40 questions (33 English, 7 Turkish): counts, joins across 2 to 4 tables, aggregations, date filters, top-N,
`LIKE`. `qwen2.5-coder:7b`, RTX 4090 laptop. The runner writes raw results and every failure to `eval/results/`
(not committed)._

**Where it stands now:** after the two fixes further down (examples as a style guide, and a "how many" shape
check), hints on with 3 examples scores **40/40 with repairs** and 0.975 without, at about 1 s per question.
Read the caveat under the shape check before trusting that 40/40.

Two layers, two different kinds of mistake:

- **The repair loop** fixes the cheap kind: a MySQL function that doesn't exist in SQLite
  (`DATE_FORMAT` → `strftime`), a column referenced through the wrong alias. Anything that produces an error
  message. +5 points for ~70 ms.
- **Schema hints** fix the expensive kind, the mistakes that *don't* error. `WHERE active = 'Y'` ran fine and
  returned 0; `film.film_id = payment.rental_id` ran fine and returned a confident wrong number;
  `city.country` and `rental.film_id` sent the repair loop guessing column names for three rounds. Telling
  the model the join paths and the real values of `active` removed all of them. +7.5 points, and slightly
  *faster* on average because fewer repairs run.

- **Few-shot examples** get to the same accuracy *without the repair loop*: 0.950 on the first try, no
  give-ups, and the fastest configuration of the six. With hints alone the agent still needed repairs to
  reach 0.950.

But the few-shot row hides a trade. It fixed the two questions nothing else could (`active`, and the store
revenue one below), and broke two that had always worked:

- "How many films has PENELOPE GUINESS appeared in?" The bank contains "Which films has NICK WAHLBERG
  appeared in?" with a `SELECT f.title` answer. The model copied the example's shape and listed titles
  instead of counting them.
- "Which language are the films in?" became `SELECT DISTINCT name FROM language`, skipping the join to
  `film` and listing every language in the table rather than the one the films actually use.

Both are the same failure: an example close enough to be retrieved, different enough to mislead. A bigger
bank would make near-misses rarer; a "the examples are a style guide, not a template" line in the prompt is
the cheaper thing to try first.

So I tried it. The examples block now says the examples are there for join paths and SQLite conventions, and
that what to SELECT comes from the question. Same configuration, one run: **0.975**, with or without repairs.
The language question is fixed. PENELOPE GUINESS still gets a list of titles instead of a count: the example
it copies is nearly the same sentence, and one line of instruction doesn't outweigh that for a 7B model.

So the agent now checks the shape of the result in code ([app/agent.py](app/agent.py) `shape_error`): a question
that asks "how many" (or "kaç") and gets back rows with no number in them goes to the repair loop, with that
as the error. Full run, same configuration: **40/40** with repairs, and nothing else changed; PENELOPE GUINESS
gets a count after one repair. Without repairs it stays at 0.975, but the failure is a different kind now:
the check catches the list, and with no repair allowed the agent gives up instead of answering wrong.

The caveat: I wrote the check after seeing that one failure, and these 40 questions are the set I have been
tuning against. So 40/40 says the check breaks nothing here, not that the agent is perfect. The real test is
questions it has never seen.

**So I ran it on questions it has never seen.** `eval/heldout.jsonl` has 19 new questions (5 Turkish):
anti-joins, subqueries against an average, `HAVING`, date arithmetic, top-N checked for ties. The gold SQL
was written and frozen before the agent saw any of them, and nothing was tuned afterwards. One run, best
configuration (hints on, 3 examples):

```bash
python -m eval.run_eval --set heldout --repairs 0,3
```

| repairs | execution accuracy | gave up | mean latency |
|---|---|---|---|
| 0 | **0.842** (16/19) | 1 | 1.7 s |
| 3 | 0.789 (15/19) | 1 | 1.3 s |

So 40/40 on the tuned set is about 84% on new questions. The four failures are worth more than the score:

- **SQLite resolves a missing column to the outer query, silently.** "Which city has the store with id 2?"
  became `... WHERE city_id = (SELECT city_id FROM store WHERE store_id = 2)`. `store` has no `city_id`, so
  SQLite reads it as the outer `city.city_id`, the subquery is always true, and every city comes back. No
  error, so the repair loop never sees it. "Films never rented" did the same with `rental.film_id` and
  returned nothing. This is the "one join away" mistake again, and it is the worst kind: it looks like an
  answer.
- **The shape check only catches lists without numbers.** "How many customers have made more than 40
  rentals?" got the three customers *with their counts*, so a number was present and the check let it
  through. The check was written for one failure and generalises exactly that far.
- **MySQL habits survive the repair loop.** "Returned later than the rental duration allows" used
  `DATE_ADD(... INTERVAL ... DAY)`; three repairs changed the alias, not the function, and it gave up.
- Repairs on scoring lower than repairs off is the ±1 question of run-to-run noise, not repairs hurting:
  the extra failure (films never rented) happened on the first attempt, before any repair.

The cheap fixes are a guard that rejects a correlated reference to a column the inner table lacks, and a
"how many" check that wants exactly one row. Both would be tuned on these 19 questions, so after them this
set stops being held out too, and the next number needs new questions again.

**The eval set was wrong before the agent was.** "Total revenue per store" was my last remaining failure,
and when few-shot finally changed the answer I checked it properly: Sakila's own `sales_by_store` view
attributes revenue through `payment → rental → inventory → store`, not through the staff member who handled
the rental. My gold query used staff. Those aren't the same thing here (7981 rentals were handled by staff
from the *other* store), so I had been marking the correct query wrong. The gold is fixed; the lesson is
that a gold query is an assumption, not a fact.

**Determinism.** `temperature=0` gives the same result three runs in a row, but not across sessions: the
same configuration scored 0.975 two days earlier, when the (then wrong) gold happened to match. Single-run
numbers on a 40-question set move by a question or two, so treat everything in this table as ±0.025.

**Code model vs general model**, same configuration (hints on, 3 repairs, no few-shot): `qwen2.5:7b` gets
0.925 against the coder's 0.950. The general model still guesses `active = 'Y'` even with the value list in
front of it, and writes `address.city`, the same "one join away" mistake the coder had stopped making.

**Newer and bigger is not better here.** In October I ran two newer general models through the best
configuration (hints on, 3 examples, 3 repairs):

| model | execution accuracy | mean latency |
|---|---|---|
| **`qwen2.5-coder:7b`** | **0.975** | **0.8 s** |
| `gemma4:12b` | 0.950 | 2.2 s |
| `qwen3.5:9b` | 0.925 | 1.6 s |

Both write `WHERE active = 'Y'` with `'0', '1'` listed right there in the prompt, the silent mistake the value
list was added for: the code model uses it, the general models fall back on habit. `gemma4:12b` also answers
"revenue per store" through the store each customer is registered at, a third reasonable reading next to
Sakila's (the store that rented the film) and the one I got wrong in my first gold query. In my
[RAG project](https://github.com/EgeGurtunca/bau-mevzuat-rag), reading Turkish legal text, `gemma4:12b` was
the clear winner; on SQL a 7B model trained for code beats it. The model is a choice per task, not per year.

The first eval run also caught two bugs in my own harness: my prompt said "add LIMIT 50", so the model
added `LIMIT 50` to *"the 5 most expensive films"*; and my 50-row output cap failed every question with more
than 50 correct rows. Eval sets test the tester first.

## Tests

```bash
pytest
```

40 tests, no network: the guard (injection-style inputs, fences, comments, a LIMIT only inside a subquery, the REPLACE() string function), read-only and timeout behaviour
on the real database, the graph with a fake model (happy path, repair after an error, repair after a guard
rejection, giving up, a "how many" answered with a list), the few-shot example bank (word-overlap ranking,
Turkish suffixes, saving and loading), result comparison, the API.

## What's next

- The two fixes the held-out run points at: reject a subquery that names a column its own table
  lacks, and make a "how many" question want exactly one row. Then a new held-out set to score them on
- Schema retrieval for databases too large to put in the prompt
- Clarification turn for ambiguous questions instead of guessing

## Layout

```
app/        config, llm (Ollama + retry), db (read-only, timeout, hints), guard, prompts, examples, agent (LangGraph), api
static/     the page: question → SQL → table → trace
eval/       questions.jsonl (gold SQL, tuned against), heldout.jsonl (never tuned against), run_eval.py, results/
tests/      pytest
data/       sakila.db, examples.jsonl (few-shot bank)
```
