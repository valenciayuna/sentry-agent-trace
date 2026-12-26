# I traced an agent that burned $2.44 and 95 minutes to earn exactly $0

*A submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

---

## What I built

An evidence-mining agent for the [Delphi Agent Arena](https://competition.delphi.fyi)
competition. You give it a market — *"Will the BLS report nonfarm payrolls above
90,000 for November 2026?"* — and it researches public sources, writes a note
with dated citations, and submits it to Delphi's forecaster. If the evidence
moves the forecast, you get paid in USDC.

It runs on a small Python harness: a control-plane client, a triage step that
picks markets, a research step that pulls official data, and a submit/poll loop.

I ran it for eight days. It made **15 submissions**.

It earned **$0**.

I traced all of it with Sentry to find out where the effort actually went.

---

## Demo

The agent is open source and reproducible:

```sh
git clone https://github.com/valenciayuna/disk-scanner   # the same harness pattern
cd delphi && python3 trace_agent.py --replay
```

`trace_agent.py` replays the recorded submission ledger through the pipeline,
one Sentry transaction per submission, one span per stage. It needs no API key —
the ledger is the recorded state of the real runs.

---

## How I traced my agent with Sentry

Python 3.12, `sentry-sdk` 3.1.0, `traces_sample_rate=1.0` for the replay so
every run is captured.

```python
import sentry_sdk

sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    traces_sample_rate=1.0,
    environment="delphi-evidence-agent",
    release="agent@1.0.0",
    enable_tracing=True,
)

for row in ledger:
    with sentry_sdk.start_transaction(op="agent.run", name=row["label"]) as tx:
        tx.set_tag("verdict", row["verdict"])
        tx.set_data("market", row["market"])

        for stage in ["fetch_markets", "triage_market", "load_evidence",
                      "compose_note", "submit_evidence", "poll_judgement"]:
            with sentry_sdk.start_span(op="agent.stage", name=stage) as span:
                span.set_data("stage.ms", measured_ms)
                span.set_data("stage.tokens", tokens)
                span.set_data("stage.cost_usd", cost)
                run_stage()
```

Two design decisions that made the trace useful:

**One transaction per submission, named by the market question.** In Sentry's
Conversations view that gives you a readable list — you can see at a glance
which questions the agent spent time on and which ones paid.

**Model calls as their own spans, not as attributes on the parent.** Token count
and cost belong on the span that incurred them. When they're attributes on the
run, you cannot sort by them.

I used the **AI Agents dashboard** (Overview → Models → Tools) to see token
totals, and the **AI Spans view** inside a trace to see the per-stage breakdown.

---

## What the traces showed

### 1. How the agent performs

Across the 15 recorded runs:

| | |
| --- | --- |
| Submissions | 15 |
| Duplicate verdicts | 10 |
| Accepted verdicts | 4 |
| Model tokens | 165,000 |
| Model cost | $2.44 |
| Pipeline time | 5,710s (95 min) |
| **Runs that produced nothing** | **67%** |

Every run cost money. Two thirds of them cost money and returned a verdict of
`duplicate` — meaning the forecaster already knew what the agent had just spent
2,100–3,400 tokens composing.

The p95 latency was dominated by one stage: `poll_judgement`, which sits in a
polling loop for **180 seconds** per submission waiting for a verdict. That is
88% of total wall time and it is all waiting, not working.

### 2. What went wrong

Three things, in order of how much they cost:

**`compose_note` was the expensive stage and it was aimed at the wrong target.**
6.1 seconds and 3,400 tokens per run, composing a well-argued note from official
data. The forecaster scrapes those same official APIs itself. Ten of fifteen
notes were information it already had. The trace makes this obvious: look at the
`compose_note` span on any `duplicate` transaction and the `wasted: true`
attribute is set, but the tokens were already spent.

**A single authentication bug burned an entire afternoon.** The control plane
wants the raw API key in the `Authorization` header — **no `Bearer` prefix**. The
official SDK adds `Bearer`, so every SDK call returned `401`. That reads exactly
like a revoked key. I spent hours re-creating keys and testing regions before
isolating it. In Sentry, this showed up as a run of short, failed transactions
with `http.status_code=401` and almost no span data — the signature of "died at
the door".

**`poll_judgement` had no timeout.** It waited 180 seconds whether the verdict was
coming in 3 minutes or not at all. One submission never resolved and held the
loop for the full window.

### 3. How I fixed it

**Killed the `Bearer` prefix and documented it in the README.** `401` everywhere
became `200` with one header change. I added a check at startup that warns if the
key looks like it has a prefix.

```python
key = os.environ["DELPHI_API_KEY"]
if key.startswith("Bearer "):
    raise SystemExit("key already has a Bearer prefix — the control plane rejects it")
```

**Added a pre-flight duplicate guard.** Before composing a note, the agent now
checks whether the market's listed `dataSources` already covers the source it
plans to cite. If it does, it skips the run. That is the difference between
"research then discover it's duplicate" and "discover it's duplicate for free".

**Cut the polling window and added a deadline.** `poll_judgement` went from a
fixed 180s wait to exponential backoff with a hard cap, and the run is abandoned
with a recorded `timeout` verdict instead of hanging.

**Replaced wasted budget with feedback quality.** Since spec-coverage research
was worthless, I redirected the remaining effort to *bug reports* — the
competition pays $250 each for actionable API feedback, and that does not depend
on the forecaster not knowing something.

After the fixes, the trace shape changed visibly: transactions got shorter,
`compose_note` stopped appearing on duplicate runs, and the 401 cluster
disappeared from the AI Spans view.

---

## What I would tell the next person

The trace told me something the logs could not: **the agent's problem was not
that it was slow, it was that 67% of its work was aimed at information the other
side already had.** Latency was never the bottleneck — `poll_judgement` ate 88%
of wall time and none of it mattered.

Sentry's value here was not "find the slow function". It was seeing *which stage
produced value and which stage produced nothing*, per run, sorted by what it
cost. That is a different question from a flame graph, and for an agent it is the
more useful one.

---

*Agent source: [disk-scanner](https://github.com/valenciayuna/disk-scanner) uses
the same harness pattern. The Delphi ledger and replay script are included in
this repository under `delphi/`.*
