# Multi-Tool AI Agent with Human-in-the-Loop

A conversational AI agent built with LangGraph that can search the web, do calculations, check stock prices, answer questions from uploaded PDFs, and buy/sell stocks but pauses and asks for human approval before doing anything financial.

**Live demo:** https://shubham-agent.duckdns.org (hosted on AWS — see [Deployment](#deployment-aws))

---

## What this project does

- **Web search** -> for general/current-event questions
- **Calculator** -> add, subtract, multiply, divide
- **Stock price lookup** -> live stock prices, with caching to avoid redundant API calls
- **RAG (PDF Q&A)** -> upload a PDF, ask questions about it, the agent retrieves relevant chunks and answers from them
- **Buy/Sell stock** -> pauses and waits for human approval before executing (the "human-in-the-loop" part), with guardrails on trade quantity and symbol format
- **Multi-user accounts** -> each user has their own chat threads and documents, isolated from other users

---

## Tech Stack

| Layer | What I used |
|---|---|
| Agent framework | LangGraph |
| LLM (agent) | Groq — `openai/gpt-oss-120b` |
| LLM (eval judge) | Google Gemini — `gemini-3.5-flash-lite` (deliberately a different provider than the agent, to avoid the judge being biased toward its own model's reasoning style) |
| Conversation memory | PostgreSQL via `PostgresSaver` (LangGraph checkpointer) on a `psycopg` connection pool |
| Vector database (RAG) | pgvector (PostgreSQL extension), hosted on Neon |
| Embeddings | `sentence-transformers/all-MiniLM-L6-v2` (384 dimensions, runs locally on CPU) |
| Backend API | FastAPI (streams responses over SSE) |
| Authentication | JWT (access + refresh tokens), Argon2 password hashing |
| Frontend | Streamlit |
| Observability | LangSmith |
| Containers | Docker, one image per service, orchestrated with Docker Compose |
| Hosting | AWS EC2 (`t3.small`, Ubuntu, Sydney region) |
| HTTPS / reverse proxy | Caddy (automatic Let's Encrypt certificates) |
| DNS | DuckDNS subdomain pointing at an Elastic IP |

---

## Architecture (production)

```
Browser ──HTTPS──▶ Caddy  (ports 80/443, the only public entry point)
                     │
                     ▼
                Streamlit frontend  (8501, internal only)
                     │  plain HTTP over the Docker network
                     ▼
                FastAPI backend  (8000, internal only)
                     │
      ┌──────────────┼────────────────┬───────────────┐
      ▼              ▼                ▼               ▼
 Neon Postgres     Groq API     Alpha Vantage    DuckDuckGo
 (users, threads,  (LLM)        (stock prices)   (web search)
  checkpoints,
  pgvector chunks)
```

Everything except the external APIs runs on one EC2 instance, in the same AWS region as the Neon database. The backend has no public port at all -> the Streamlit container calls it server-side over the Docker network, so the browser never talks to it directly.

---

## Guardrails

Rule-based, not semantic -> deliberately kept simple and explainable rather than reaching for an external guardrails library.

- **Input guardrail** -> a Pydantic validator on the chat request blocks messages containing known prompt-injection phrases (e.g. "ignore previous instructions") before they ever reach the agent.
- **Trade-param guardrails** -> before a buy/sell request reaches human approval, it's checked for a valid stock symbol format and a sane quantity range, rejecting obviously bad trades early.
- **Thread isolation** -> every chat route checks that the thread belongs to the logged-in user. The RAG tool reads the thread ID from the LangGraph run config, not from a model-supplied argument, so the LLM cannot be talked into querying another user's documents.

**Known limitation:** keyword/phrase-based blocking can be bypassed by rephrasing. There's no semantic detection and no output-side guardrail. I scoped this deliberately for a v1, not because I think it's a complete solution.

---

## Evaluation Suite

An automated eval suite, not just manual testing -> 25 test cases across happy paths, edge cases, and ambiguous input, using two different scoring approaches depending on what's being checked:

- **Deterministic checks** (tool selection, keyword presence) for cases with an objectively correct answer - e.g. did it call `get_stock_price`, does "48" appear in the calculator response.
- **LLM-as-judge** for open-ended answers that keyword matching can't fairly evaluate - e.g. grading whether an explanation of REST vs GraphQL is actually accurate, using a rubric instead of a fixed keyword.
- **Faithfulness checking** for RAG specifically - a component-level metric that compares the agent's final answer against the actual retrieved chunks, flagging claims that aren't backed by the source material (catches hallucination that a general "is this a good answer?" check would miss).

**Real bugs this suite caught, not just theoretical value:**
- The agent was silently doing bitwise XOR math itself and presenting it as calculator output, despite the calculator tool only supporting add/subtract/multiply/divide. Fixed via a system prompt rule.
- A RAG summary combined two facts that were mentioned separately in the source PDF ("supervised learning" and "scikit-learn" discussed in different sections) into an implied connection ("supervised learning with scikit-learn") that the document never actually stated. Left as a documented limitation rather than fixed, since it's a subtle synthesis-hallucination pattern, not a simple prompt fix.

**Known limitations:**
- Application-level (end-to-end, black-box) evaluation, not full component-level. I have faithfulness (generator side) but no retriever precision/recall against labeled ground truth - that would require manually labeling which chunks should be retrieved per question, which I haven't built.
- The judge itself hasn't been validated against human judgment on any cases - I'm trusting Gemini's grading without a sanity-check sample.
- 25 cases is a reasonable v1 breadth, not comprehensive coverage.
- Each case runs once, and some cases depend on live APIs (stock prices, web search), so a failure can come from a rate limit or outage rather than a regression.

---

## Latency Optimization

Found and fixed using LangSmith tracing, not guesswork — every change here was measured before and after.

**What I found:** the slowest parts weren't tool calls or the LLM's raw speed — they were long, unbounded response generation and repeated identical API calls.

**Fixes applied, with measured results:**
- **`max_tokens` cap + concise-by-default system prompt rule** — cut a 3.9K-token, 3.19s response down to 888 tokens / 1.12s (**-65%**) on the same query, without breaking the agent's ability to give genuinely detailed answers when explicitly asked (verified separately — a request for a "full detailed breakdown" still completes properly under the raised cap).
- **In-memory caching for stock prices (60s TTL) and web search (300s TTL)** — repeated identical queries dropped from ~0.7s to ~0.00s.
- **Reduced RAG retrieval overhead** — lowered the MMR `fetch_k` candidate pool from 20 to 12, cutting retrieval time from 1.00s to 0.48s (**-52%**) without changing the final number of chunks returned to the LLM.

**A real bug found during verification, not before:** my first caching implementation had a `return` statement placed before the cache-save line, meaning the cache-saving code was unreachable dead code — the cache silently never worked despite looking correct. Caught by testing with an isolated script instead of trusting the first "it looks right" pass.

**Known limitation:** tool calls run sequentially, not in parallel, even when a single request needs two independent tools (e.g. stock price + web search). I verified this directly rather than assuming — `ToolNode`'s parallel execution only triggers when the LLM requests multiple tools in one response, and this model tends to call them one at a time. Forcing true parallelism would need custom graph routing, which I've scoped as a future improvement rather than building now.

### Database distance (found while deploying)

After moving the database to Sydney, a trace of a simple chat turn run from my laptop in India took **7.23s**, while the Groq call inside it took only **0.44s**. A small script that timed raw queries showed why: about **0.4s per query** and **2.4s for a new connection**. A single chat turn makes many sequential database calls (auth lookup, ownership check, checkpoint reads and writes), so the network distance to the database dominated everything.

Running the same query check from the EC2 instance in the same region as the database gave **about 1–3 ms per query** — roughly 300× faster. The lesson I took from this: measure where the time actually goes before optimizing the model or the prompt.

---

## Deployment (AWS)

The app runs on a single EC2 `t3.small` (2 GB RAM, plus 2 GB swap for the embedding model) in the Sydney region, using the AWS Free plan credits. Neon's database lives in the same region so database calls stay in the low milliseconds.

**How it's set up:**
- **Two images, built separately.** The backend image installs CPU-only PyTorch and bakes the embedding model into the image so the first request isn't a download. The frontend image only installs Streamlit and `requests`. Both run as a non-root user and have health checks.
- **Docker Compose** (`docker-compose.prod.yml`) runs three services: `backend`, `frontend` and `caddy`. Secrets are passed in through a server-side `.env` file and are never baked into an image.
- **Caddy** terminates HTTPS and obtains and renews the Let's Encrypt certificate automatically. A named volume keeps the certificate across restarts.
- **Security group:** only SSH (restricted to my IP), HTTP and HTTPS are open. Ports 8000 and 8501 are not exposed to the internet.
- **Elastic IP + DuckDNS** give the demo a stable address and a free hostname.

**Deploying a change** (manual — no CI/CD yet):
```bash
# from the project root: upload the changed files
scp -i <key.pem> backend/api/main.py ubuntu@<server>:~/app/backend/api/main.py

# on the server: rebuild and restart
cd ~/app && docker compose -f docker-compose.prod.yml up -d --build
```

**Problems I hit and fixed along the way:**
- **Disk filled up during the first build.** The frontend's requirements file still contained the full dependency list, so the Streamlit image pulled in PyTorch and gigabytes of CUDA libraries. Splitting the requirements per service fixed it.
- **Region mismatch.** My AWS account was fixed to Sydney while my Neon project was in Singapore. Instead of changing the AWS account type (which would have forfeited the Free plan's no-surprise-bill protection), I created a new Neon project in Sydney and re-ran the setup scripts.
- **Bots find new sites within seconds.** A scanner hit the site right after the HTTPS certificate was issued, which is why registration needs to be protected on a public deployment.

**Cost and lifetime:** about $20–25/month in compute at normal prices, covered by the AWS signup credits. The Free plan ends on May 19, 2027, so the demo may go offline after that unless I upgrade or move it.

---

## Production hardening done before deploying

Found by reading my own code before putting it on a public server:

- **API key leak fixed.** The stock tool put the Alpha Vantage key in the URL and returned raw exception text, which can include that URL. It now passes the key as a request parameter and returns fixed error messages.
- **Rate limits are no longer reported as "unknown ticker".** Alpha Vantage signals rate limiting in a different response field than a missing symbol; the tool now tells the two apart (this also made the stock eval cases less flaky).
- **Thread ID no longer chosen by the model.** The RAG tool takes it from the run config.
- **Connection pool for the checkpointer** instead of one global connection, with a liveness check on checkout so a database that suspended while idle doesn't break the app.
- **Document filename no longer lives only in memory.** It's looked up from the database when needed, so a server restart doesn't make the agent forget that a PDF was uploaded.
- **Index on `document_chunks.thread_id`** so per-thread vector searches don't scan the whole table.

---

## Project Structure

```
Agent uisng Langgraph/
├── backend/
│   ├── api/
│   │   ├── __init__.py
│   │   └── main.py                  # FastAPI app — auth, threads, chat streaming, approvals
│   ├── Agent_backend.py             # the LangGraph agent — tools, graph, guardrails, caching
│   ├── Dockerfile                   # backend image (CPU torch, baked embedding model)
│   ├── .dockerignore
│   ├── requirements.txt             # backend dependencies only
│   ├── setup_auth_tables.py         # one-time: users table
│   ├── setup_auth_security_tables.py# one-time: refresh tokens, token_version
│   ├── setup_thread_tables.py       # one-time: app_threads (thread ownership)
│   ├── setup_vector_store.py        # one-time: pgvector table for PDF chunks
│   └── latency_check.py             # times raw DB queries (used to find the distance problem)
├── frontend/
│   ├── Agent_frontend.py            # Streamlit UI
│   ├── Dockerfile                   # frontend image (Streamlit + requests only)
│   ├── .dockerignore
│   └── requirements.txt
├── eval/
│   ├── eval_agent.py                # runs test questions through the agent automatically
│   ├── eval_guardrails.py           # tests guardrails in isolation
│   ├── eval_judge.py                # LLM-as-judge + faithfulness checking (Gemini)
│   ├── golden_dataset.py            # 25 test cases: happy paths, edge cases, judge criteria
│   ├── run_report.py                # prints pass/fail results with judge reasoning
│   ├── test_cache.py                # isolated test for stock price / search caching
│   ├── test_judge.py                # isolated test for the LLM-judge function
│   └── sample.pdf                   # test file used for the RAG eval case
├── images/
├── .devcontainer/
├── .vscode/
├── Agent/                           # local virtual environment (not committed)
├── Caddyfile                        # reverse-proxy config used in production
├── docker-compose.yml               # local Postgres + pgvector (development only)
├── docker-compose.prod.yml          # production stack: backend + frontend + caddy
├── requirements.txt                 # full local dev environment
├── agent_metrics.json
├── test_postgres.py
├── .env                             # local secrets (not committed)
├── .gitignore
└── README.md
```

> `chatbot.db*` (legacy SQLite) and `faiss_indexes/` (legacy FAISS) were removed after migrating to PostgreSQL + pgvector.

---

## How to run this locally

1. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

2. **Start the database** (or use a hosted Neon Postgres instance instead)
   ```bash
   docker-compose up -d
   ```

3. **Set up `backend/.env`**
   ```
   DATABASE_URL=your_postgres_connection_string
   JWT_SECRET_KEY=a_long_random_string
   GROQ_API_KEY=your_key
   GOOGLE_API_KEY=your_key            # for the eval suite's LLM-judge (Gemini)
   ALPHA_VANTAGE_API_KEY=your_key
   LANGSMITH_TRACING=true
   LANGSMITH_API_KEY=your_key
   LANGSMITH_PROJECT=multi-utility-agent
   ```

4. **Run the one-time table setup scripts** from the `backend/` folder (in order)
   ```bash
   cd backend
   python setup_auth_tables.py
   python setup_auth_security_tables.py
   python setup_thread_tables.py
   python setup_vector_store.py
   ```
   The LangGraph checkpoint tables are created automatically when the backend starts.
   On a managed Postgres, enable the extension first: `CREATE EXTENSION IF NOT EXISTS vector;`

5. **Start the backend and frontend** (two terminals)
   ```bash
   cd backend && uvicorn api.main:app --reload
   cd frontend && streamlit run Agent_frontend.py
   ```

6. **Run the evaluation suite**
   ```bash
   cd eval
   python run_report.py
   python eval_guardrails.py
   ```

### Or run the production stack with Docker

From the project root, with a `.env` file there (same keys as above, using a hosted database URL, since `localhost` inside a container is the container itself):
```bash
docker compose -f docker-compose.prod.yml up --build
```
For a local test, either add a `ports: ["8501:8501"]` entry to the `frontend` service and visit `http://localhost:8501`, or point a domain at the machine and let Caddy handle HTTPS as on the server.

---

## Features Checklist

- [x] Multi-tool LangGraph agent (search, calculator, stock price, RAG, trading)
- [x] Human-in-the-loop approval for buy/sell actions
- [x] PostgreSQL-backed conversation memory (checkpointer, connection pool)
- [x] pgvector-based RAG for PDF question-answering
- [x] JWT authentication with refresh token rotation
- [x] Per-user thread ownership checks on every route
- [x] Input guardrails (blocks prompt injection attempts)
- [x] Tool-level guardrails (blocks unsafe trade quantities/invalid stock symbols)
- [x] Automated evaluation suite — 25 cases, keyword + LLM-judge + faithfulness checking
- [x] LangSmith tracing for observability
- [x] Latency profiling and optimization (caching, token capping, retrieval tuning, database proximity) — measured, not assumed
- [x] Containerized (separate backend and frontend images, non-root, health-checked)
- [x] Deployed on AWS EC2 with automatic HTTPS (Caddy) and a private backend
- [x] Pre-deploy security pass (leaked API key, model-controlled thread ID, dead connections)
- [ ] Invite-code gate on registration and per-account login throttling
- [ ] Output-side guardrails (scoped out for now)
- [ ] Semantic (non-keyword) guardrail detection
- [ ] Component-level retrieval metrics (precision/recall against labeled ground truth)
- [ ] Parallel tool-call execution (currently sequential by model behavior)
- [ ] CI/CD (deploys are currently manual `scp` + `docker compose up --build`)
- [ ] Infrastructure as code (the server was set up by hand)

---

## Honest Limitations

I'd rather document these clearly than let the project look more finished than it is:

- Guardrails are rule-based, not semantic — bypassable by rephrasing an attack.
- No output-side content filtering, only input and tool-parameter checks.
- Registration on the public demo is not gated yet, and there is no rate limiting on chat requests, so a determined visitor could use up the free-tier API quotas behind it.
- Eval suite is application-level (end-to-end), not full component-level — I have faithfulness checking for the RAG generator, but no retriever precision/recall against labeled ground truth.
- The LLM-judge's grading has not been validated against human judgment on any sample.
- Tool calls execute sequentially, not in parallel, even for independent requests — verified via tracing, not assumed.
- A documented (not fixed) hallucination pattern exists where the agent can combine two independently true facts from a source document into an implied connection the document never actually stated.
- Deployment is one small instance: no autoscaling, no redundancy, and the response and stock caches live in process memory, so they reset on restart.
- Authentication and ownership checks still open a new database connection per request instead of using the pool.
- The demo runs on the AWS Free plan, which ends on May 19, 2027, and depends on free-tier limits of Groq and Alpha Vantage.

---

## About Me

Built by **Shubham Kumar**, final-year B.Tech Computer Engineering student, while learning and job-hunting for AI/ML Engineer roles.

GitHub: [Shubham-kumar1-hub](https://github.com/Shubham-kumar1-hub)