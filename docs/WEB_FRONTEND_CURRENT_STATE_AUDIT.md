# TradingAgents Web Frontend Current-State Audit

Read-only audit. No code, config, dependency, Docker, or LLM/Local AI settings
were modified while producing this document. Scope: `apps/tradingagents`
(upstream: https://github.com/TauricResearch/TradingAgents) as deployed on
`aiservice01`, plus the adjacent already-deployed web layer discovered during
the audit (see §1 and §21 — this is the single most important finding).

---

## 1. Executive Summary

- **A Web UI for TradingAgents already exists and is running in production.**
  It lives in a sibling project, `apps/tradingagents-web` (FastAPI + vanilla
  HTML/CSS/JS), served at `http://aiservice01/ta/` via nginx, container
  `tradingagents-web` up and healthy. It already implements: the full 8-step
  CLI wizard as a form, live SSE progress, Full Report + **Brief** (LLM
  summary) in **English + Chinese** (Google-translated, LLM-terminology
  corrected), Markdown/plain-text copy, a JSON-file run-history store with
  real run IDs, and a per-ticker run list. Any new web-frontend design work
  should treat this as the starting point, not a green field.
- The deployed core (`apps/tradingagents`) is upstream `main` (commit
  `a33fd4c`) plus a small local patch set: an env-var-driven non-interactive
  run mode (`TRADINGAGENTS_TICKER` etc.) and an `openai_codex` OAuth provider
  (ChatGPT/Codex subscription, no API key) with a `tradingagents login`
  command. No other core files are modified.
- **Live provider is `openai_codex`**, deep/quick model both `gpt-5.4`. This
  provider's `AIMessage` never carries `usage_metadata`, so **token counts
  are not obtainable for the runs actually happening in production** — only
  LLM-call and tool-call counts. This is a hard instrumentation gap, not a
  configuration issue, and it already affects the existing web layer too
  (documented in its own README as a known limitation).
- Token tracking overall is a **single global accumulator per run**
  (`StatsCallbackHandler`): total tokens in/out, LLM calls, tool calls. There
  is no per-agent, per-report, or per-LLM-call breakdown anywhere in the
  codebase, and no hook exists to attribute a callback event to the LangGraph
  node that triggered it.
- Research Depth is exactly three fixed options (Shallow=1 / Medium=3 /
  Deep=5 rounds), Analyst selection is exactly four types (market / social /
  news / fundamentals, fundamentals excluded for crypto). Both are defined
  once in `cli/utils.py` and must not be extended per the task constraints.
- There is no application database (SQL or otherwise) in core TradingAgents.
  Persistence is: markdown/JSON files under `~/.tradingagents/` (results,
  memory log) plus a per-ticker SQLite **LangGraph checkpoint** DB (crash
  resume only, not a run-history DB). The web layer adds its own JSON-file
  run store — still not SQL.
- **Per-ticker "last used settings"** (§16) is not implemented anywhere,
  core or web. The web layer's run-history JSON already contains the full
  request payload per run, so "last used settings for ticker X" is
  derivable client-side (most recent run's `request` field) without any new
  backend storage — a minimal addition, not a new subsystem.

---

## 2. Current Architecture

Repo root: `apps/tradingagents/` (git submodule of `~/services`, remote
`TauricResearch/TradingAgents`, branch `main`).

```text
apps/tradingagents/
├── cli/                       Typer CLI: wizard, display, stats, login
│   ├── main.py                 entry: get_user_selections → run_analysis
│   ├── utils.py                 selectors (provider, models, depth, analysts…)
│   ├── models.py                AnalystType / AssetType enums
│   ├── stats_handler.py         StatsCallbackHandler (global token/call counter)
│   └── config.py
├── tradingagents/
│   ├── default_config.py       DEFAULT_CONFIG + TRADINGAGENTS_* env overrides
│   ├── reporting.py             write_report_tree() — shared CLI/API report writer
│   ├── graph/
│   │   ├── trading_graph.py     TradingAgentsGraph (the real entry point)
│   │   ├── setup.py             LangGraph node/edge wiring
│   │   ├── analyst_execution.py analyst node specs, wall-time tracker
│   │   ├── checkpointer.py      per-ticker SQLite crash-resume checkpoints
│   │   ├── propagation.py, conditional_logic.py, reflection.py, signal_processing.py
│   ├── agents/                  11 agent factories (analysts/researchers/risk/trader/managers)
│   ├── agents/utils/memory.py   TradingMemoryLog — trading_memory.md
│   ├── llm_clients/              per-provider LLM client factory (incl. openai_codex)
│   └── dataflows/                data vendor tools (yfinance, FRED, polymarket…)
├── docker-compose.yml, Dockerfile
├── reports/                     empty; not the real report sink (see §10)
└── (no docs/, no db/, no web/, no frontend/, no results/, no cache/ at repo root)
```

No `results/`, `data/`, or `cache/` directory exists **in the repo** — all
runtime state lives under `~/.tradingagents/` (`_TRADINGAGENTS_HOME` in
`default_config.py`), which inside the container is `/home/appuser/.tradingagents`,
backed by the named Docker volume `tradingagents_tradingagents_data`:

```text
~/.tradingagents/
├── logs/<TICKER>/<DATE>/reports/*.md      per-run report sections (CLI decorator write)
├── logs/<TICKER>/<DATE>/message_tool.log  per-run message/tool trace
├── logs/<TICKER>/TradingAgentsStrategy_logs/full_states_log_<DATE>.json
├── cache/                                  data-vendor response cache
├── cache/checkpoints/<TICKER>.db           LangGraph SqliteSaver (crash resume)
├── memory/trading_memory.md                append-only decision/reflection log
├── oauth/openai-codex-auth.json            ChatGPT/Codex OAuth session (local patch)
└── web/                                    tradingagents-web's own run store (see §21)
    ├── runs/<run_id>.json
    └── <run_id>/{full,brief}_{en,zh}.md
```

The fork adds no directories not present upstream; it adds one new file,
`tradingagents/llm_clients/openai_codex_client.py`, and touches 6 existing
files (diff below is exhaustive — nothing else is locally modified):

```text
cli/main.py                               non-interactive env-driven mode, `login` command
cli/utils.py                              openai_codex row in the provider table
docker-compose.yml                        OAUTH_CLI_KIT_TOKEN_PATH env var
pyproject.toml                            oauth-cli-kit dependency
tradingagents/llm_clients/api_key_env.py   openai_codex → no API key required
tradingagents/llm_clients/factory.py       openai_codex → OpenAICodexClient dispatch
tradingagents/llm_clients/validators.py    openai_codex added to "any model accepted" list
```

---

## 3. CLI Analyze Workflow

Entry point: `pyproject.toml` → `tradingagents = "cli.main:app"`; Dockerfile
`ENTRYPOINT ["tradingagents"]`. The `analyze` Typer callback
(`cli/main.py:1344`, `invoke_without_command=True`) is the default action,
plus a sibling `login` command for OAuth providers.

`get_user_selections()` (`cli/main.py:498`) runs 8 steps, in this fixed order:

| Step | Field | Interactive source | Env override (skips prompt) |
|---|---|---|---|
| 1 | ticker | `get_ticker()` | `TRADINGAGENTS_TICKER` (also gates all others below into non-interactive mode) |
| 2 | analysis_date | `get_analysis_date()` | `TRADINGAGENTS_ANALYSIS_DATE` (optional, defaults to today) |
| 3 | output_language | `ask_output_language()` | `TRADINGAGENTS_OUTPUT_LANGUAGE` |
| 4 | analysts | `select_analysts(asset_type)` checkbox | `TRADINGAGENTS_ANALYSTS` (comma list; default = all valid for asset type) |
| 5 | research_depth | `select_research_depth()` | requires **both** `TRADINGAGENTS_MAX_DEBATE_ROUNDS` and `TRADINGAGENTS_MAX_RISK_ROUNDS` set |
| 6 | llm_provider + backend_url | `select_llm_provider()` (+ region sub-prompt for qwen/minimax/glm) | `TRADINGAGENTS_LLM_PROVIDER` (+ `TRADINGAGENTS_LLM_BACKEND_URL`) |
| 7 | shallow/deep thinker | `select_shallow_thinking_agent()` / `select_deep_thinking_agent()` | `TRADINGAGENTS_QUICK_THINK_LLM` / `TRADINGAGENTS_DEEP_THINK_LLM` |
| 8 | reasoning knob (provider-specific) | `ask_gemini_thinking_config` / `ask_openai_reasoning_effort` / `ask_anthropic_effort` | `TRADINGAGENTS_GOOGLE_THINKING_LEVEL` / `TRADINGAGENTS_OPENAI_REASONING_EFFORT` / `TRADINGAGENTS_ANTHROPIC_EFFORT` (or skipped entirely if provider came from env) |

`asset_type` itself is not a user step — it's derived by
`detect_asset_type(ticker)` right after step 1 (stock vs crypto, by suffix),
and it filters the analyst choices in step 4 (fundamentals excluded for
crypto).

**Fixed, non-configurable at any step:** `max_recur_limit` (100),
`news_article_limit`, `global_news_article_limit`,
`global_news_lookback_days`, `global_news_queries`, `data_vendors`,
`tool_vendors`, `benchmark_map`, `checkpoint_enabled` (only settable via
`--checkpoint/--no-checkpoint` CLI flag or `TRADINGAGENTS_CHECKPOINT_ENABLED`,
never an interactive step), `temperature`, `llm_max_retries`.

`_build_run_config()` (`cli/main.py:1016`) assembles the final `config` dict
from `DEFAULT_CONFIG.copy()` + the 8 selections, honoring "explicit env
wins over interactive selection" for round counts and checkpoint flag.

---

## 4. Existing Run Settings — Full Field List

| Field | Type | Source of truth |
|---|---|---|
| `ticker` | str | user input / `TRADINGAGENTS_TICKER`, normalized via `normalize_symbol` |
| `asset_type` | stock \| crypto | derived, not user-set |
| `analysis_date` | YYYY-MM-DD, not future | user input / env, default today |
| `analysts` | subset of {market, social, news, fundamentals} | user checkbox / env |
| `research_depth` | 1, 3, or 5 | user select / env (sets 2 config keys) |
| `llm_provider` | one of the provider table (§7) | user select / env |
| `backend_url` | str or provider default | resolved / env |
| `quick_think_llm`, `deep_think_llm` | model id str | user select / env |
| `google_thinking_level` / `openai_reasoning_effort` / `anthropic_effort` | provider-specific enum | user select / env, only one populated depending on provider |
| `output_language` | str (report language; agent debate stays English) | user select / env |
| `checkpoint` | bool | `--checkpoint/--no-checkpoint` flag / `TRADINGAGENTS_CHECKPOINT_ENABLED` |
| `temperature`, `llm_max_retries`, `benchmark_ticker` | not exposed in CLI wizard at all | `DEFAULT_CONFIG` / env only |

---

## 5. Research Depth

Defined once, in `cli/utils.py:167` (`select_research_depth`):

```text
Shallow  →  1   (max_debate_rounds = max_risk_discuss_rounds = 1)
Medium   →  3   (max_debate_rounds = max_risk_discuss_rounds = 3)
Deep     →  5   (max_debate_rounds = max_risk_discuss_rounds = 5)
```

The single integer chosen is written to **both** `max_debate_rounds` and
`max_risk_discuss_rounds` in `_build_run_config()` (`cli/main.py:1016-1029`)
— there is no separate debate-depth vs. risk-depth control anywhere. These
two config keys are consumed by `ConditionalLogic(max_debate_rounds=...,
max_risk_discuss_rounds=...)` in `TradingAgentsGraph.__init__`, which gates
how many Bull/Bear and Aggressive/Neutral/Conservative rounds the graph's
conditional edges allow before routing to the Research Manager / Portfolio
Manager. No Fast Scan / Earnings Mode / Macro Mode / Deep Research Plus
exists in this codebase.

---

## 6. Analyst Selection

`AnalystType` enum (`cli/models.py`): `market`, `social` (label "Sentiment
Analyst" — the wire value stays `social` for back-compat), `news`,
`fundamentals`. `filter_analysts_for_asset_type()` (`cli/utils.py:90`)
removes `fundamentals` for crypto tickers; all four are valid for stocks.

**Fixed, always-run, not user-selectable:** Bull Researcher, Bear
Researcher, Research Manager, Trader, Aggressive Analyst, Neutral Analyst,
Conservative Analyst, Portfolio Manager (`MessageBuffer.FIXED_AGENTS`,
`cli/main.py:80`).

Selecting analysts changes the **shape** of the LangGraph, not just which
reports appear: `build_analyst_execution_plan()` (`graph/analyst_execution.py`)
builds an ordered list of `AnalystNodeSpec`s only for the selected keys, and
`GraphSetup.setup_graph()` (`graph/setup.py:61`) only adds nodes/edges for
those specs, chaining `START → analyst₁ → tools₁ → clear₁ → analyst₂ → … →
Bull Researcher`. At least one analyst is required
(`build_analyst_execution_plan` raises if the list is empty).

---

## 7. LLM / Local AI Configuration

**Deployed, live values** (`apps/tradingagents/.env`, non-secret keys only):

```text
TRADINGAGENTS_LLM_PROVIDER   = openai_codex
TRADINGAGENTS_DEEP_THINK_LLM = gpt-5.4
TRADINGAGENTS_QUICK_THINK_LLM= gpt-5.4
OLLAMA_BASE_URL              = http://172.16.10.171:11434/v1   (configured but not the active provider)
```

Dispatch: `create_llm_client(provider, model, base_url, **kwargs)`
(`tradingagents/llm_clients/factory.py`) routes on `provider.lower()` to one
of: `openai`, `anthropic`, `google`, `azure`, `bedrock`, `openai_codex`
(local patch), or the generic `openai_compatible` fallback (used for
`ollama`, `openrouter`, `deepseek`, `mistral`, `groq`, `nvidia`,
`qwen`/`minimax`/`glm` regional variants, vLLM/LM Studio/llama.cpp/custom
relays — anything OpenAI-schema-compatible).

`backend_url` resolution (`cli/utils.py:379`, `resolve_backend_url`): `None`
by default (`DEFAULT_CONFIG["backend_url"]`) so each provider's own SDK
default endpoint is used; the CLI or `TRADINGAGENTS_LLM_BACKEND_URL`
override it. Ollama's URL specifically comes from `OLLAMA_BASE_URL`, not
`backend_url`. The generic `openai_compatible` provider has no default and
always requires an explicit URL.

`_get_provider_kwargs()` (`graph/trading_graph.py:153`) is the single place
reasoning/thinking knobs are translated into client kwargs:
`google_thinking_level` → `thinking_level` (Google only),
`openai_reasoning_effort` → `reasoning_effort` (OpenAI only),
`anthropic_effort` → `effort` (Anthropic only); `temperature` and
`llm_max_retries` are forwarded cross-provider whenever set.

**openai_codex** (local patch, `tradingagents/llm_clients/openai_codex_client.py`):
wraps a ChatGPT/Codex OAuth session (`oauth-cli-kit` package) rather than an
API key. Session token path: `OAUTH_CLI_KIT_TOKEN_PATH` env var, default
`~/.tradingagents/oauth/openai-codex-auth.json` inside the shared Docker
volume — the same volume the web layer mounts, so logging in once via
`tradingagents login openai-codex` on the CLI side authenticates the web
service too. `tradingagents-web`'s own README flags a real upstream gap:
`cli.utils._select_model` has no special case for `openai_codex`, so
selecting it in the interactive CLI wizard raises `KeyError` — the web form
works around it by requiring a manually-typed model ID for this provider
(same as `openrouter`/`azure`).

This entire section is **read-only fact** here; nothing about it should
change for a Web UI beyond calling the same `create_llm_client` /
`DEFAULT_CONFIG` surface the CLI already calls.

---

## 8. LangGraph Execution Flow

Two entry points into the same graph, both bypass `propagate()` for the
live-progress case:

```text
CLI (cli/main.py:run_analysis)
↓
get_user_selections()                    8-step wizard (§3)
↓
_build_run_config(selections, checkpoint)
↓
StatsCallbackHandler()                    one per run
↓
build_analyst_execution_plan(selected_analyst_keys)
↓
TradingAgentsGraph(selected_analyst_keys, config, debug=True, callbacks=[stats_handler])
    ├─ create_llm_client() × 2  (deep + quick)
    ├─ TradingMemoryLog(config)
    ├─ ConditionalLogic(max_debate_rounds, max_risk_discuss_rounds)
    ├─ GraphSetup.setup_graph(selected_analysts) → StateGraph.compile()
↓
graph.resolve_instrument_context(ticker, asset_type)   deterministic identity resolution (#814)
↓
propagator.create_initial_state(...)
↓
graph.graph.stream(init_agent_state, **args)            ← CLI streams directly, NOT via propagate()
    ↓ per chunk: update message_buffer, agent_status, report_sections, wall-time tracker
↓
Market/Sentiment/News/Fundamentals Analyst (selected subset, chained)
↓
Bull Researcher ⇄ Bear Researcher  (debate, max_debate_rounds)
↓
Research Manager  → investment_plan
↓
Trader  → trader_investment_plan
↓
Aggressive/Neutral/Conservative Analyst  (risk debate, max_risk_discuss_rounds)
↓
Portfolio Manager  → final_trade_decision
↓
final_state = merge of all streamed chunks
↓
save_report_to_disk() → write_report_tree()   (on user confirm, or always in non-interactive mode)
```

```text
Programmatic (TradingAgentsGraph.propagate(), used by main.py and by
tradingagents-web's RunExecutor)
↓
_resolve_pending_entries(ticker)          resolves prior pending memory-log entries first
↓
[if checkpoint_enabled] recompile graph with SqliteSaver, resolve resume step
↓
_run_graph(company_name, trade_date, asset_type)
    ├─ past_context = memory_log.get_past_context(ticker)
    ├─ instrument_context = resolve_instrument_context(...)
    ├─ init_agent_state = propagator.create_initial_state(..., past_context, instrument_context)
    ├─ [debug=True] graph.stream(...) and merge chunks   |   [debug=False] graph.invoke(...)
↓
final_state
↓
_log_state()  → ~/.tradingagents/logs/<TICKER>/TradingAgentsStrategy_logs/full_states_log_<DATE>.json
↓
memory_log.store_decision(ticker, trade_date, final_trade_decision)   (pending entry, no LLM call yet)
↓
[if checkpoint_enabled] clear_checkpoint()
↓
return final_state, process_signal(final_trade_decision)
↓
[caller-driven] save_reports() → write_report_tree()
```

Both paths converge on the same `write_report_tree()` writer (`§10`), so a
CLI run and a programmatic/API run produce byte-identical report-tree
layouts.

---

## 9. Runtime Agent Status

Full real agent/team list, exactly as implemented
(`cli/main.py:MessageBuffer`):

```text
Analyst Team:        Market Analyst, Sentiment Analyst, News Analyst, Fundamentals Analyst   (subset per selection)
Research Team:       Bull Researcher, Bear Researcher, Research Manager                       (fixed)
Trading Team:        Trader                                                                   (fixed)
Risk Management:     Aggressive Analyst, Neutral Analyst, Conservative Analyst                 (fixed)
Portfolio Management: Portfolio Manager                                                        (fixed)
```

Status values: `pending`, `in_progress`, `completed`, `error` (the `error`
color exists in the display table but nothing in `cli/main.py` currently
sets an agent to `error` — a raised exception in `graph.stream()` propagates
up and aborts the run rather than marking a per-agent error state).

Status derivation is **not** LangGraph-native — LangGraph's `graph.stream()`
yields per-node state deltas (chunks), and `cli/main.py` inspects each
chunk's *content* (e.g. `chunk.get("market_report")`,
`chunk.get("investment_debate_state")`) to infer status transitions
(`update_analyst_statuses()`, `update_research_team_status()`, and inline
logic in the trading/risk sections of `run_analysis()`). There is no
separate LangGraph callback/event object carrying "node X started/finished"
— status is inferred from which state keys appeared non-empty in the
current chunk versus the accumulated `report_sections`. This is a genuine
and consistent pattern, not per-run inconsistent guessing, but it means any
Web UI reproducing live status must replicate this same
chunk-content-inspection logic (which `tradingagents-web` already does —
its README states it reuses `cli.main.MessageBuffer`,
`update_analyst_statuses`, and `classify_message_type` directly, rewriting
only the research/trading/risk chunk-dispatch block because that logic is
inlined in `run_analysis()` with no extractable function).

`graph.graph.stream(...)` is a **synchronous Python generator** — blocking,
not async, not natively SSE. Both the CLI (rendering into a `rich.Live`
layout) and `tradingagents-web` (translating each chunk into an SSE event
for the browser) consume it by iterating it in a loop on a worker
thread/process; there is no other existing event/callback mechanism to tap.

---

## 10. Reporting System

State fields actually produced by a run (present in `final_state` after
`graph.stream`/`graph.invoke`, per `agents/utils/agent_states.py` usage
across `graph/setup.py` and `cli/main.py`):

| Field | Produced by | Persisted where |
|---|---|---|
| `market_report` | Market Analyst | `reports/market_report.md` (CLI live) · `1_analysts/market.md` (`write_report_tree`) |
| `sentiment_report` | Sentiment Analyst | `.../sentiment_report.md` · `1_analysts/sentiment.md` |
| `news_report` | News Analyst | `.../news_report.md` · `1_analysts/news.md` |
| `fundamentals_report` | Fundamentals Analyst | `.../fundamentals_report.md` · `1_analysts/fundamentals.md` |
| `investment_debate_state` (`bull_history`, `bear_history`, `history`, `current_response`, `judge_decision`) | Bull/Bear Researcher, Research Manager | `2_research/{bull,bear,manager}.md` |
| `investment_plan` | Research Manager's `judge_decision`, surfaced as this key | part of consolidated report |
| `trader_investment_plan` | Trader | `3_trading/trader.md` |
| `risk_debate_state` (`aggressive_history`, `conservative_history`, `neutral_history`, `history`, `judge_decision`) | Aggressive/Conservative/Neutral Analyst, Portfolio Manager | `4_risk/{aggressive,conservative,neutral}.md` |
| `final_trade_decision` | `risk_debate_state["judge_decision"]`, surfaced as this key | `5_portfolio/decision.md` |

All are **Markdown strings** (or dicts of markdown strings for the debate
states) — no structured/JSON report format exists.

Two independent persistence paths exist for the same data:

1. **CLI live-run decorators** (`cli/main.py:run_analysis`,
   `save_report_section_decorator`): as each `MessageBuffer.update_report_section()`
   call happens during streaming, the section is written immediately to
   `results_dir/<TICKER>/<DATE>/reports/<section>.md`. This happens whether
   or not the user later chooses to save — it's a live trace, not the final
   save.
2. **`write_report_tree(final_state, ticker, save_path)`**
   (`tradingagents/reporting.py`) — the actual "save report" writer, shared
   by CLI (`save_report_to_disk`) and `TradingAgentsGraph.save_reports()`.
   It writes the numbered `1_analysts/ … 5_portfolio/` tree **and** a single
   consolidated `complete_report.md` (plain concatenation with `##`/`###`
   headers, no template engine). This only runs when a save is actually
   triggered (CLI: `Y` at the "Save report?" prompt, or always in
   non-interactive mode; API: explicit `save_reports()` call).

Separately, `TradingAgentsGraph._log_state()` (`graph/trading_graph.py:484`)
writes a **third**, JSON-shaped copy of the same state fields to
`results_dir/<TICKER>/TradingAgentsStrategy_logs/full_states_log_<DATE>.json`
on every `propagate()` call — this is the only structured (non-markdown)
artifact in core TradingAgents.

The `reports/` directory at the repo root is empty and unused at runtime —
all real output goes under `results_dir` (`~/.tradingagents/logs` by
default), not the repo tree.

---

## 11. Brief Capability

**Core TradingAgents (upstream + local patch) has no Brief / executive
summary / final-summary concept whatsoever.** `final_trade_decision` is the
closest thing to a terminal answer, but it is the Portfolio Manager's full
debate-judgment markdown, not a condensed summary, and there is no separate
LLM call or prompt in this codebase that produces one.

> Not currently implemented in core TradingAgents.

**However**, the already-deployed `tradingagents-web` layer (§21) *has*
built exactly this, as a genuinely separate feature bolted on top —
`app/briefing.py` (106 lines): after a run completes, it makes one
additional LLM call with the run's own deep-thinking model, prompted to
compress the already-produced full report using only facts present in it
(no new tool calls, so it cannot introduce information the analysis didn't
produce). This is useful context for whoever designs the next Web UI
iteration, but it is explicitly **not** part of the core CLI/graph workflow
and this audit does not treat it as "the" Brief mechanism to build on
faithfully — it's evidence that the approach is viable, already validated,
and non-invasive to core (no core file touches it).

---

## 12. Report Copy

Everything a run produces is Markdown (§10) — directly copy-pasteable as
Markdown with no conversion. Plain-text copy requires a Markdown→text
flattening step; core TradingAgents has **no** such converter anywhere.

`tradingagents-web` has already built one: `app/textify.py` (104 lines),
`markdown_to_text()`, used by its `GET /api/runs/{id}/document.txt` route —
strips markdown syntax while preserving heading/list/table readability and
keeping link URLs inline. Reusable as-is if extending that project; would
need to be written fresh (small, self-contained) if building independently
against core alone.

---

## 13. Token Usage

Single mechanism, `cli/stats_handler.py:StatsCallbackHandler`
(`langchain_core.callbacks.BaseCallbackHandler` subclass), one instance
constructed per run and passed to both `TradingAgentsGraph(callbacks=[...])`
(bound to the LLM clients) and `graph.propagator.get_graph_args(callbacks=[...])`
(bound to tool execution). It is a **single global, thread-locked
accumulator** — four counters total: `llm_calls`, `tool_calls`, `tokens_in`,
`tokens_out`. There is no per-agent, per-node, or per-call breakdown
anywhere; `on_llm_start`/`on_chat_model_start` just increment `llm_calls`,
and `on_llm_end` adds `usage_metadata.input_tokens`/`output_tokens` (when
present) to the two token counters.

| Question | Status | Why |
|---|---|---|
| Whole-run input tokens | **Partially Supported** | Summed correctly *when* the provider populates `AIMessage.usage_metadata` |
| Whole-run output tokens | **Partially Supported** | Same caveat |
| Whole-run total tokens | **Partially Supported** | Sum of the above two |
| Per-agent tokens | **Not Supported** | Callback has no LangGraph node identity; `on_llm_start`/`on_llm_end` fire generically for any chat model call in the process, with no correlation key back to which agent/node issued it |
| Per-report tokens | **Not Supported** | Same root cause, one level up — a report (e.g. Market Analyst) can span multiple LLM calls interleaved with tool calls, and nothing threads a "current section" tag through the callback |
| Per-LLM-call tokens | **Partially Supported** | `on_llm_end` does receive one `LLMResult` per call, so per-call token counts *are* available in principle at the moment the callback fires — but they are immediately folded into the single global accumulator and discarded, not retained per-call |

**Critical caveat for the live deployment**: the active provider is
`openai_codex` (§7). `OpenAICodexClient._generate()`
(`tradingagents/llm_clients/openai_codex_client.py:363`) constructs
`AIMessage(content=content, tool_calls=tool_calls)` with **no
`usage_metadata` set at all** — so for every run happening in production
today, `tokens_in`/`tokens_out` stay at `0`; only `llm_calls`/`tool_calls`
are meaningful. `tradingagents-web`'s own README independently documents
this exact finding ("token 统计对部分 provider 为 0…实测 openai_codex 只有调用次数"),
confirming it's a real, already-observed production gap and not a
theoretical one.

---

## 14. Run History

**Core TradingAgents**: no application-level run-history database or
concept of a Run ID. What exists:

- `~/.tradingagents/logs/<TICKER>/<DATE>/reports/*.md` — one folder per
  ticker+date (not per run; a second run of the same ticker on the same
  date overwrites the first).
- `~/.tradingagents/logs/<TICKER>/<DATE>/message_tool.log` — chronological
  message/tool trace for that ticker+date.
- `~/.tradingagents/logs/<TICKER>/TradingAgentsStrategy_logs/full_states_log_<DATE>.json`
  — one JSON file per ticker+date, overwritten on rerun.
- Wherever the user chose to save via `write_report_tree()` — path is
  user-typed (CLI default: `./reports/<TICKER>_<timestamp>` under the
  **current working directory**, not `results_dir`), so this is scattered
  and not enumerable in general.

So: **findable by Ticker + Date, not by a Run ID** (none exists), and only
the *last* run for a given ticker+date is retained by the automatic paths
— re-running the same ticker/date silently overwrites prior output there.
The user-chosen save path is the only way multiple runs of the same
ticker+date coexist on disk, and it isn't indexed anywhere.

**`tradingagents-web`** (already deployed, §21) does have real Run History:
`RunStore` (`app/store.py`) assigns each run a `uuid.uuid4().hex[:12]` ID,
persists full run detail (request, status, timestamps, report markdown,
documents, stats, agent_status, report_sections) to
`~/.tradingagents/web/runs/<run_id>.json` on completion, survives container
restart (interrupted runs are marked `failed` on reload), and is queryable
by ticker via `GET /api/runs?ticker=X`. History is capped at 200 entries
(`TA_WEB_HISTORY_LIMIT`), oldest pruned first.

---

## 15. Ticker History

| Need | Status | Detail |
|---|---|---|
| List of runs grouped by ticker | **Missing** (core) / **Already available** (web layer) | Core has no index; web layer's `GET /api/tickers` + `GET /api/runs?ticker=X` already implement exactly this |
| Per-run config used | **Missing** (core, not retained distinctly per run) / **Already available** (web layer, `run.request`) | |
| Per-run status | **Missing** (core) / **Already available** (web layer, `run.status`) | |
| Per-run Brief | **Missing everywhere in core**; **Already available** in web layer (`documents.brief`) | See §11 |
| Per-run Full Report | **Can derive from existing files** (core, via `write_report_tree` output if the save path is known) / **Already available** (web layer, `documents.full`) | |
| Per-run token usage | **Missing** (core, not persisted per-run) / **Partially available** (web layer, persists the same global-accumulator `stats` dict, subject to the §13 caveat) | |
| Per-run timestamp | **Can derive from existing files** (core, filesystem mtime / date folder name) / **Already available** (web layer, `created_at`/`started_at`/`finished_at`) | |

---

## 16. Per-Ticker Last-Used Settings

**Not currently implemented — anywhere**, core or web layer. Neither
project persists "the settings last used for ticker X" as a distinct,
queryable record.

The most direct reusable foundation, if this is implemented later: the
`tradingagents-web` `RunStore` already persists the complete `request`
payload (every form field submitted) inside each run's JSON file
(`~/.tradingagents/web/runs/<run_id>.json`, field `request`), and
`GET /api/runs?ticker=X` already returns runs sorted newest-first. "Last
used settings for NVDA" is therefore already **derivable** — pick
`request` from the first (most recent) entry in `GET /api/runs?ticker=NVDA` —
without any new backend storage; it would only need a thin read on top of
data that already exists. No core TradingAgents change would be needed at
all for this specific requirement.

---

## 17. Memory

`tradingagents/agents/utils/memory.py:TradingMemoryLog` — append-only
markdown log, path from `DEFAULT_CONFIG["memory_log_path"]`
(`~/.tradingagents/memory/trading_memory.md`).

Each entry: a tag line `[DATE | TICKER | RATING | pending]` (or, once
resolved, `[DATE | TICKER | RATING | raw_return% | alpha_return% | Nd]`),
followed by `DECISION:\n<final_trade_decision>` and, once resolved,
`REFLECTION:\n<llm-generated reflection>`.

Lifecycle:

1. **Write (pending)** — `store_decision()`, called at the end of every
   `propagate()` (§8), immediately after a run finishes. No LLM call; just
   appends the decision text with an idempotency guard against duplicate
   ticker+date entries.
2. **Read (context injection)** — `get_past_context(ticker)`, called at the
   *start* of the *next* `propagate()` for any ticker. Returns up to 5
   same-ticker resolved entries (full decision + reflection) plus 3
   cross-ticker resolved entries (reflection only, or first 300 chars of
   the decision if no reflection yet), injected into the Portfolio
   Manager's prompt.
3. **Resolve (Phase B)** — `_resolve_pending_entries()`
   (`graph/trading_graph.py:296`), also run at the *start* of every
   `propagate()` for that ticker: fetches realized price returns via
   `yfinance` for any of that ticker's still-pending entries whose holding
   period has now elapsed, computes `raw_return` and `alpha_return` (vs.
   the resolved benchmark — `benchmark_ticker` override or
   `benchmark_map` by exchange suffix, SPY default for US), asks the deep
   model to `reflect_on_final_decision()`, and atomically rewrites the log
   entry from `pending` to resolved with the reflection appended.

Optional rotation: `memory_log_max_entries` (default `None` = unlimited)
prunes oldest **resolved** entries only; pending entries are never dropped.

A Web UI "History / Memory" browser would read this file directly (or via a
thin parser reusing `load_entries()`) — it is plain text, ticker-taggable,
already contains realized return / alpha / reflection exactly as
requested.

---

## 18. Checkpoint System

`tradingagents/graph/checkpointer.py` — LangGraph `SqliteSaver`, **one
SQLite DB per ticker**: `~/.tradingagents/cache/checkpoints/<TICKER>.db`.

- **Enable**: `checkpoint_enabled` config key, settable via
  `--checkpoint/--no-checkpoint` CLI flag or `TRADINGAGENTS_CHECKPOINT_ENABLED`
  env var. Default `False`.
- **Thread ID**: `sha256(f"{TICKER}:{DATE}:{signature}")[:16]`, where
  `signature` folds in `analysts=…|debate=…|risk=…|asset=…` — so a resume
  under a different analyst selection, research depth, or asset type
  starts fresh instead of silently continuing a checkpoint built for a
  different graph shape (explicit upstream fix, #1089).
- **Resume**: `checkpoint_step()` checks for an existing checkpoint tuple
  for that thread ID before a run starts; if found, `graph.stream()`/
  `graph.invoke()` resumes from the last completed node automatically
  (LangGraph-native, not app-level logic).
- **Clear**: `clear_checkpoint()` (single ticker+date+signature, called
  automatically on successful completion) and `clear_all_checkpoints()`
  (all tickers, wired to CLI's `--clear-checkpoints` flag).
- Ticker-independence: **yes**, fully — each ticker's checkpoint state is
  physically isolated in its own DB file, no cross-ticker contention.

A Web UI could offer **Resume** (start a run for a ticker+date that has a
pending checkpoint — happens automatically, nothing to call explicitly
beyond starting the run the normal way), **Restart** (equivalent to
deleting that one checkpoint first — no direct single-thread deletion
function exists today; `clear_checkpoint()` takes ticker+date+signature so
it *can* target one thread, but nothing currently calls it standalone), and
**Clear Checkpoint** (`clear_all_checkpoints()`, already exposed via
`--clear-checkpoints`) — all by calling this existing module, no new logic
needed.

---

## 19. Current Databases

**Application history database**: **none** in core TradingAgents. The
`tradingagents-web` layer's `RunStore` is JSON-file-based (§14), not SQL —
still not a database in the traditional sense, but it is the closest thing
to one that exists in this deployment.

**LangGraph checkpoint database**: SQLite, per-ticker files under
`~/.tradingagents/cache/checkpoints/<TICKER>.db` (§18). This is
crash-resume state only — it is *not* a run-history store, has no report
content, and is cleared on every successful run. **Do not conflate the
two.**

No PostgreSQL, no Redis, anywhere in this deployment (core or web layer).
This audit does not suggest introducing either.

---

## 20. Docker Architecture

`apps/tradingagents/Dockerfile`: two-stage build (`python:3.12-slim`
builder → slim runtime), non-root `appuser`, `ENTRYPOINT ["tradingagents"]`.

`apps/tradingagents/docker-compose.yml`:

```text
services.tradingagents        build: .   tty/stdin_open (interactive CLI; not a long-running service —
                               currently has NO running container; invoked on demand via
                               `docker compose run`)
                               volumes: tradingagents_data:/home/appuser/.tradingagents
                               env: OAUTH_CLI_KIT_TOKEN_PATH (local patch)
services.ollama                profile "ollama" only, not active in current deployment
services.tradingagents-ollama  profile "ollama" only, provider forced to ollama
volumes: tradingagents_data, ollama_data
```

`tradingagents_tradingagents_data` is the volume that **must be preserved**
by anything new: it holds the OAuth token, data-vendor cache, memory log,
and LangGraph checkpoints. It is already shared with
`tradingagents-web` (mounted at the same container path,
`/home/appuser/.tradingagents`) — that's how the web service gets the same
OAuth session, cache, and memory without re-authenticating or re-fetching
anything.

The web layer's own compose file (`deploy/tradingagents/docker-compose.web.yml`,
outside this repo, in the parent `~/services` tree) builds `FROM
tradingagents-tradingagents:latest` — i.e. it reuses the **exact same**
image, dependencies, and `cli/` source as the CLI container, and calls
`TradingAgentsGraph` in-process rather than shelling out to
`docker compose run`. It binds only to `127.0.0.1:8010`; nginx
reverse-proxies `/ta/` to it with buffering disabled (required for SSE).

---

## 21. Existing Web/UI Code

**Inside `apps/tradingagents` itself: none.** No `web/`, `frontend/`,
`ui/`, `templates/`, `static/` (beyond the CLI's single `welcome.txt`
ASCII-art asset), FastAPI/Flask/React/Next.js/Streamlit/Gradio anywhere in
this repo.

**Adjacent, already built and running: `apps/tradingagents-web`.** This is
the single biggest fact this audit surfaces. Summary (full detail in that
project's own `README.md`, which this audit read but does not reproduce
verbatim):

- **Stack**: FastAPI backend (`app/main.py`, ~250 lines) + plain
  HTML/CSS/JS frontend (`static/index.html`, `app.js`, `styles.css`,
  `i18n.js` — no build step, no framework).
- **Pages**: single page, form (left) + report viewer (right) + history
  list (left, bottom), tab-switchable Brief/Full × EN/ZH.
- **API surface**: `GET /api/catalog` (every option the CLI wizard
  offers, imported live from `cli.utils`/`tradingagents.llm_clients` — not
  hand-copied, so it can't drift from the actual CLI options),
  `GET /api/ollama/models`, `GET/POST /api/runs`, `GET /api/runs/{id}`,
  `GET /api/runs/{id}/events` (SSE), `POST /api/runs/{id}/cancel`,
  `DELETE /api/runs/{id}`, `GET /api/tickers`,
  `GET /api/runs/{id}/document.{md,txt}?kind=&lang=`, `GET /api/health`.
- **Already implemented**: full 8-step config as a form; live SSE
  progress (reusing `cli.main.MessageBuffer`/`update_analyst_statuses`/
  `classify_message_type`); Full Report (via `write_report_tree`, byte-
  identical to what the CLI would save) **and** a Brief (LLM-compressed,
  §11); both in **English and Chinese** (Google Translate + a
  post-translation LLM terminology-correction pass that only emits a
  replacement table, never rewrites prose — designed specifically to avoid
  silently altering a number or a risk statement); Markdown/plain-text
  copy for both tabs × both languages; run history with real run IDs,
  survives restart, filterable by ticker; soft-cancel (LangGraph can only
  be interrupted between nodes); bounded concurrency
  (`TA_WEB_MAX_CONCURRENT_RUNS=2`, queues beyond that).
- **Not implemented / known limitations** (from its own README): **no
  authentication** (anyone reaching the nginx vhost can trigger a run and
  spend API budget); `openai_codex`/`openrouter`/`azure` have no model
  dropdown (manual model-ID entry only — and `openai_codex` specifically
  hits an upstream `KeyError` if you tried the equivalent CLI path, §7);
  token stats show `0` for `openai_codex` runs (§13); no per-ticker
  last-used-settings persistence (§16).
- **Deployment**: container `tradingagents-web`, image
  `tradingagents-web-web`, currently `Up 6 days (healthy)`, bound to
  `127.0.0.1:8010`, reverse-proxied at `http://aiservice01/ta/`.

This project can be extended, and per this task's constraints nothing about
it was modified during this audit — it was only read.

---

## 22. Mobile / Responsive Status

Checked in `apps/tradingagents-web/static/` only (core has no UI to check):

- `<meta name="viewport" content="width=device-width, initial-scale=1">`
  present.
- CSS breakpoints at `max-width: 1200px` (layout collapses from 3 columns
  to 2) and `max-width: 800px` (collapses to 1 column) —
  `static/styles.css:54-55`.
- Wide content (report body code blocks, tables) wrapped in
  `overflow-x: auto` containers (`static/styles.css:178,188`) rather than
  overflowing the page.
- Tag/pill rows (analyst badges, etc.) use `flex-wrap: wrap`.

So: genuinely responsive already, not just "renders at any width" by
accident. Not independently verified in an actual mobile browser during
this audit (read-only code review only) — worth a manual pass before
relying on it, but the CSS is deliberately built for it.

---

## 23. Existing API / Service Layer

**Core TradingAgents**: no service layer beyond `TradingAgentsGraph` itself.
`propagate()` (§8) is a **synchronous, blocking** call —
`graph.invoke(init_agent_state, **args)` in the non-debug path, or
`graph.stream(...)` (a blocking generator, consumed eagerly by the CLI's
`for chunk in graph.graph.stream(...)` loop) in the debug path. Nothing
async, nothing REST/SSE/WebSocket/queue-based exists in this repo. The
CLI's only "real-time progress" mechanism is: iterate the blocking
generator on the main thread inside a `rich.Live` context, re-rendering
after each chunk.

**`tradingagents-web`** (§21) is exactly the adapter layer this section
asks about, already built: `RunStore` (`app/store.py`) wraps
`TradingAgentsGraph` calls in a bounded `ThreadPoolExecutor` (since
`graph.stream()`/`graph.invoke()` are blocking and CPU/IO-bound), `RunExecutor`
(`app/runner.py`, 601 lines) drives one run per worker thread and republishes
each chunk as an in-memory event queue that `GET /api/runs/{id}/events`
turns into Server-Sent Events for the browser. This is precisely "Web
Runner / API Adapter" (§26) — it already exists, in production, reusing
core's exact CLI internals rather than reimplementing them.

---

## 24. Token ↔ Report Correspondence

As established in §13, per-report token attribution is **not achievable
with the current instrumentation**, for two independent, compounding
reasons:

1. **No agent/node identity in the callback.** `StatsCallbackHandler`
   (`BaseCallbackHandler`) receives `on_llm_start`/`on_chat_model_start`/
   `on_llm_end` events generically for *any* chat-model invocation in the
   process. LangChain's callback protocol does carry a `run_id`/
   `parent_run_id` per invocation, but nothing in this codebase captures or
   threads that back to "this was the Market Analyst's call" — the
   correlation simply isn't built. LangGraph's own per-node execution
   context is not propagated into the callback either.
2. **A report can span multiple, interleaved LLM + tool calls.** E.g. an
   analyst node commonly does: LLM call → decides to call a tool → tool
   executes (counted separately in `tool_calls`) → LLM call again to
   incorporate the tool result → … until it emits a final report string.
   Even *with* a `run_id`, correlating "these N LLM calls, interleaved with
   M tool calls, together produced `market_report`" requires explicit
   bookkeeping per node that does not exist today — it is not a limitation
   of a single missing field, it is a missing subsystem.

So the requested breakdown:

```text
Market Report       — not obtainable
Sentiment Report     — not obtainable
News Report          — not obtainable
Fundamentals Report  — not obtainable
Research Debate      — not obtainable
Trader                — not obtainable
Risk Debate           — not obtainable
Portfolio Manager     — not obtainable
```

is uniformly **Not Supported**, on top of the separate, more basic
`openai_codex` gap (§13) that already zeroes out even the *global* totals
in production today. Implementing per-report attribution would require
either (a) one `StatsCallbackHandler` instance per node instead of one per
run, wired through `GraphSetup`'s per-node LLM binding, or (b) capturing
`run_id`/`parent_run_id` in every callback event and cross-referencing
against LangGraph's own execution trace — both are real (if scoped)
engineering efforts, not configuration changes, and this audit does not
recommend which to pursue.

---

## 25. Missing Pieces

Evaluated against core TradingAgents **plus** the already-deployed
`tradingagents-web` layer, since that layer already exists and running a
fresh audit while pretending it doesn't would misinform whoever designs
next steps.

| Feature | Status | Existing Component | Missing Piece |
|---|---|---|---|
| Dashboard | PARTIAL | web layer's single-page form+history view | No distinct "dashboard" overview page exists; would be new UI composition over existing `/api/runs`, `/api/tickers` data — no new backend needed |
| Analyze | READY | web layer's full 8-step form → `POST /api/runs`, backed by `cli.utils`/`catalog.py` live-imported options | — |
| Live Status | READY | web layer's SSE `/api/runs/{id}/events`, reusing `MessageBuffer`/`update_analyst_statuses` | — |
| Brief Report | READY (web layer only) / MISSING (core) | `app/briefing.py` | Core TradingAgents has no Brief concept at all (§11) |
| Full Report | READY | `write_report_tree()`, identical CLI/API/web output | — |
| History (run list) | READY (web layer) / MISSING (core) | `RunStore` JSON files, real run IDs | Core has no run-ID concept (§14) |
| Ticker History | READY (web layer) / MISSING (core) | `GET /api/tickers`, `GET /api/runs?ticker=` | — |
| Token History (per-run total) | PARTIAL | `stats` dict persisted per run in web layer | Zeroed for the live `openai_codex` provider (§13); no historical trend view built |
| Token per Report | MISSING | — | Requires new instrumentation, not just new UI (§24) |
| Per-Ticker Last Settings | MISSING | `run.request` already contains everything needed | No dedicated read path/endpoint built yet; trivial to derive (§16), not present today |
| Settings (persisted user prefs beyond per-run) | MISSING | — | No such concept exists in core or web layer today |
| Mobile Layout | READY (web layer) | responsive CSS, viewport meta, overflow containers (§22) | Not manually verified on a real device during this audit |
| Report Copy (MD/plain text) | READY (web layer) / PARTIAL (core, MD only) | `document.{md,txt}` endpoints, `textify.py` | Core has no `.txt` conversion of its own |
| Checkpoint control (resume/restart/clear) | PARTIAL | `checkpointer.py` module fully functional | No UI/API surface exposes it in either core or web layer today |
| Memory/History browser | MISSING | `TradingMemoryLog` file is fully readable and parseable | No UI reads it in either core or web layer today |

---

## 26. Minimal Integration Points

```text
Existing (core):
cli/main.py (analyze command)
        ↓
TradingAgentsGraph(selected_analysts, config, callbacks=[stats_handler])
        ↓
graph.graph.stream(...)  /  propagate()
        ↓
LangGraph node execution → final_state
        ↓
write_report_tree() / TradingMemoryLog / checkpointer.py

Already-built adapter (do not rebuild — extend):
apps/tradingagents-web/app/
├── catalog.py     options, live-imported from cli.utils / tradingagents.llm_clients
├── runner.py      RunExecutor — wraps TradingAgentsGraph in a worker thread,
│                  republishes graph.stream() chunks as an event queue
├── store.py       RunStore — ThreadPoolExecutor scheduling + JSON-file
│                  run-history persistence + SSE-source-of-truth per run
├── briefing.py    Brief generation (additional LLM call, post-hoc)
├── translate.py, refine.py   EN→ZH pipeline (not required for a Web UI per se)
├── textify.py     Markdown → plain-text for copy
└── main.py        FastAPI routes binding the above to HTTP/SSE
```

The **adapter this task is looking for already exists** at
`apps/tradingagents-web`. The one component genuinely absent from it — a
dedicated per-ticker "last used settings" read path (§16) and any UI for
Checkpoint control / Memory browsing (§18, §17, listed MISSING in §25) —
are additive endpoints on top of `RunStore`/`TradingMemoryLog`/
`checkpointer.py`, not changes to `TradingAgentsGraph` or any upstream
file. Nothing about `apps/tradingagents` core needs to change to support
any of the Missing/Partial items in §25.

---

## 27. Important Files

```text
apps/tradingagents/
  pyproject.toml                              entry point: tradingagents = cli.main:app
  cli/main.py                                 wizard, live display, run_analysis, analyze/login commands
  cli/utils.py                                all interactive selectors; provider table; model catalogs
  cli/models.py                               AnalystType, AssetType enums
  cli/stats_handler.py                        StatsCallbackHandler (global token/call accumulator)
  tradingagents/default_config.py             DEFAULT_CONFIG + TRADINGAGENTS_* env-override map
  tradingagents/reporting.py                  write_report_tree() — shared report-tree writer
  tradingagents/graph/trading_graph.py        TradingAgentsGraph — the real programmatic entry point
  tradingagents/graph/setup.py                LangGraph node/edge construction (graph shape)
  tradingagents/graph/analyst_execution.py    analyst node specs, wall-time tracker
  tradingagents/graph/checkpointer.py         per-ticker SQLite crash-resume
  tradingagents/agents/utils/memory.py        TradingMemoryLog — trading_memory.md
  tradingagents/agents/__init__.py            authoritative list of the 11 agent factories
  tradingagents/llm_clients/factory.py        provider → client dispatch
  tradingagents/llm_clients/openai_codex_client.py   local patch — OAuth provider, no usage_metadata
  docker-compose.yml, Dockerfile              build/volume/entrypoint

apps/tradingagents-web/                        already-deployed Web UI (§21) — see its own README.md
  app/main.py, app/runner.py, app/store.py    FastAPI + execution + persistence
  app/catalog.py                              live-imported option source (no hand-copied config)
  app/briefing.py, app/translate.py, app/refine.py, app/textify.py
  static/index.html, app.js, styles.css, i18n.js

deploy/tradingagents/docker-compose.web.yml    web layer's compose (parent ~/services tree)
deploy/nginx/aiservice01.conf                  /ta/ reverse-proxy config, SSE buffering disabled
```
