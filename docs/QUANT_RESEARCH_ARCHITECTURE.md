# ICC quantitative research and trading-firm architecture

This document is an implementation plan, not a claim that external reference projects are installed.

## Operating model

ICC is a research, risk and paper-execution system. It is not authorized to place live orders.
Every research result must retain its data source, event timestamp, receive timestamp, freshness,
instrument, venue and any transformation applied.

### Proposed desks

1. Market Intelligence — news, filings, earnings, macro releases and event calendars.
2. Quantitative Research — normalized market data, indicators, factors, volatility, correlation
   and statistical analysis.
3. Strategy Research — hypothesis generation, backtesting, walk-forward validation and replay.
4. Independent Red Team — bullish steelman, bearish counter-case, evidence audit and premortem.
5. Risk Office — exposure, sizing, drawdown, correlation, liquidity and independent veto.
6. Portfolio Management — watchlists, allocation proposals, performance and capital tracking.
7. Execution Operations — paper trading, broker adapters, order simulation and reconciliation.
8. Audit — immutable decision records, model/provider usage, source provenance and test evidence.

A strategy cannot approve its own risk. Research agents propose; deterministic risk controls
veto; a human remains responsible for any live-trading authorization.

## Reference adoption decisions

| Reference | Adopt | Integration boundary |
|---|---|---|
| TradingAgents | Adapt specialist roles and research workflow | Existing ICC strategy pipeline; no separate live-trading agent |
| Premotion | Adapt adversarial premortem and evidence review | Independent strategy-review stage; provider-neutral prompts and auditable outputs |
| OpenBB | Prototype as optional external data adapter | Separate Python service or scheduled batch job; authenticated normalized API into ICC |
| GS Quant | Evaluate selected standalone calculations | Optional Python research dependency; no dependency on Goldman Marquee credentials |
| Awesome Free LLM APIs | Use as provider discovery catalogue | OpsHub provider-neutral AI gateway; verify official terms and quotas per provider |
| RuFlo | Evaluate isolated engineering workflows only | No production trading authority, secret access or self-modifying deployment |

## Data and news pipeline

- Normalize instrument identifiers and market sessions across equities, ETFs, indices, FX, metals,
  crypto and other supported markets.
- Keep market data, news and macro events separate but link them by instrument/entity and time.
- Store source, publication time, retrieval time, provider, licence/terms notes and freshness.
- Deduplicate news by canonical URL and content fingerprint.
- Distinguish reported facts, provider metadata, model-derived sentiment and analyst interpretation.
- Never synthesize missing prices or treat a failed feed as a zero value.
- Use stale-data gates before generating setups or backtests.
- News sentiment is a feature to evaluate, not a trading instruction.

## Agent review protocol

1. Research analyst prepares a source-linked thesis and lists unknowns.
2. Bull analyst constructs the strongest evidence-supported positive case.
3. Bear analyst constructs the strongest evidence-supported negative case.
4. Evidence auditor checks citations, timestamps, contradictions and missing data.
5. Premortem analyst assumes the strategy failed and ranks plausible failure modes.
6. Quant reviewer checks sample size, leakage, survivorship bias, costs and out-of-sample results.
7. Risk officer applies deterministic limits and may veto.
8. Synthesizer records disagreements, uncertainty and a decision: reject, watch, paper-test or
   request human review.

Agents must not fabricate consensus or hide unresolved disagreement. No single LLM output is
sufficient to authorize an order.

## Provider and compute constraints

- Keep existing Gemini and Groq integrations; measure quality, latency, limits and usage first.
- Add providers only through a common adapter with health checks, bounded retries and hard
  zero-paid-fallback policy.
- Never place provider secrets in browser code, logs, prompts or returned dashboard payloads.
- OpenBB, GS Quant and most Python research packages require a Python runtime; they cannot be
  installed into the Cloudflare Worker runtime.
- GitHub Actions can run bounded scheduled/batch jobs but is not a permanent data server.
- Do not assume a local Ollama host exists or is reachable.
- Provider free tiers may restrict commercial use, retention, throughput or model availability.

## Delivery sequence

1. Audit existing ICC adapters, feed health, news scanner, portfolio, backtest, walk-forward,
   risk and paper-execution code before adding overlapping implementations.
2. Add normalized news/economic-event records and source provenance with deterministic tests.
3. Add a provider-neutral model registry and usage/health reporting in OpsHub.
4. Add source-linked multi-agent research and independent red-team review in ICC.
5. Prototype OpenBB adapter in a separately deployable Python service or batch workflow.
6. Evaluate GS Quant functions against existing ICC calculations and retain only justified wins.
7. Connect ICC's read-only workspace snapshot to OpsHub's authenticated Markets workspace.
8. Add UI, visual QA and deployment verification after APIs and contracts are stable.

## Non-negotiable safety

- Live execution remains disabled by default.
- No broker order submission, account changes or real-money action without explicit owner approval.
- Risk limits are deterministic, tested and cannot be changed by an LLM or autonomous agent.
- Paper trading is clearly labelled and segregated from live account data.
- Every recommendation includes source provenance, timestamp, assumptions and uncertainty.
- Backtests disclose fees, spread, slippage assumptions, sample size and out-of-sample status.
