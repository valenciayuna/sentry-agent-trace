# Delphi evidence agent — Sentry trace replay

A submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).

An evidence-mining agent for the Delphi Agent Arena competition, traced with
Sentry. 15 real submissions, 8 days, $0 earned. The trace shows where it went.

## Run the replay

```sh
export SENTRY_DSN=https://...   # optional; runs untraced without it
uv run --with sentry-sdk python3 trace_agent.py --replay
```

Output:

```
submissions      15
duplicate        10
accepted          4
model tokens     165,000
model cost       $2.44
pipeline time    5709.8s
wasted share     67% of runs produced nothing
```

Every submission is one Sentry transaction. Every pipeline stage is a span
carrying its own latency, token count and cost, so the AI Agents dashboard can
sort by what each stage actually consumed.

## Read the write-up

[SENTRY_CHALLENGE_POST.md](SENTRY_CHALLENGE_POST.md)

## Layout

```
trace_agent.py            the traced replay harness
SENTRY_CHALLENGE_POST.md  the dev.to submission
agent/state_rebuilt.jsonl the 15 recorded submissions
```
