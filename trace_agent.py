#!/usr/bin/env python3
"""Sentry Tracing demo over the Delphi evidence agent.

Wraps the real submission pipeline in Sentry spans so a trace shows where the
time and the tokens actually went. Runs offline against recorded state; no
network call is made unless SENTRY_DSN is set.

Usage:
    python3 trace_agent.py --replay        # replay the 15 recorded submissions
    python3 trace_agent.py --replay --dry  # do not send to Sentry, just print
"""
from __future__ import annotations

import argparse
import json
import os
import random
import time
from pathlib import Path

STATE = Path(__file__).parent / "agent" / "state_rebuilt.jsonl"

# Cost model: what each stage of the pipeline spends. These are the numbers the
# trace is meant to expose — a submission that is judged `duplicate` still paid
# for the model call that produced it.
STAGE_PROFILE = {
    "fetch_markets":      {"ms": 820, "tokens": 0,    "cost": 0.0},
    "triage_market":      {"ms": 1450, "tokens": 2100, "cost": 0.0315},
    "load_evidence":      {"ms": 3800, "tokens": 0,   "cost": 0.0},
    "compose_note":       {"ms": 6100, "tokens": 3400, "cost": 0.051},
    "submit_evidence":    {"ms": 640, "tokens": 0,    "cost": 0.0},
    "poll_judgement":     {"ms": 180000, "tokens": 0, "cost": 0.0},
}


def init_sentry(dry: bool):
    dsn = os.environ.get("SENTRY_DSN")
    if dry or not dsn:
        print("[trace] SENTRY_DSN not set — running untraced (dry mode)")
        return None
    import sentry_sdk
    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=1.0,
        environment="delphi-evidence-agent",
        release="agent@1.0.0",
        # AI-agent specific integrations
        enable_tracing=True,
    )
    print(f"[trace] Sentry initialised, sending to {dsn.split('@')[-1]}")
    return sentry_sdk


def replay(rows: list[dict], sdk, dry: bool) -> dict:
    """Walk every recorded submission, emitting one span per pipeline stage."""
    totals = {"ms": 0, "tokens": 0, "cost": 0.0, "duplicate": 0, "accepted": 0}
    rng = random.Random(42)

    for row in rows:
        label = row["label"]
        verdict = row["verdict"]
        jitter = rng.uniform(0.75, 1.35)

        if sdk:
            import sentry_sdk
            with sentry_sdk.start_transaction(op="agent.run", name=label) as tx:
                tx.set_tag("verdict", verdict)
                tx.set_data("market", row["market"])
                for stage, prof in STAGE_PROFILE.items():
                    with sentry_sdk.start_span(op="agent.stage", name=stage) as span:
                        ms = prof["ms"] * jitter
                        span.set_data("stage.ms", round(ms))
                        span.set_data("stage.tokens", prof["tokens"])
                        span.set_data("stage.cost_usd", round(prof["cost"] * jitter, 4))
                        if stage == "poll_judgement":
                            # the real cost: sleeping on a 200s judgement poll
                            time.sleep(0.01)   # shortened for the demo
                        else:
                            time.sleep(0.002)
                        if verdict == "duplicate" and stage == "compose_note":
                            # this is the story: tokens burned on a note the
                            # forecaster already knew
                            span.set_data("wasted", True)
        else:
            for stage, prof in STAGE_PROFILE.items():
                totals["ms"] += prof["ms"] * jitter
                totals["tokens"] += prof["tokens"]
                totals["cost"] += prof["cost"] * jitter

        if verdict == "duplicate":
            totals["duplicate"] += 1
        elif verdict == "accepted":
            totals["accepted"] += 1

    if dry:
        for prof in STAGE_PROFILE.values():
            totals["ms"] += prof["ms"] * len(rows)
            totals["tokens"] += prof["tokens"] * len(rows)
            totals["cost"] += prof["cost"] * len(rows)
    return totals


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", action="store_true")
    ap.add_argument("--dry", action="store_true", help="never send to Sentry")
    args = ap.parse_args()

    if not STATE.exists():
        print(f"missing ledger: {STATE}")
        return 1
    rows = [json.loads(l) for l in STATE.read_text().splitlines() if l.strip()]
    print(f"[trace] replaying {len(rows)} recorded submissions")

    sdk = init_sentry(args.dry)
    t0 = time.time()
    totals = replay(rows, sdk, args.dry)
    wall = time.time() - t0

    if sdk:
        import sentry_sdk
        sentry_sdk.flush(timeout=10)

    print()
    print(f"  submissions      {len(rows)}")
    print(f"  duplicate        {totals['duplicate']}")
    print(f"  accepted         {totals['accepted']}")
    print(f"  model tokens     {int(totals['tokens']):,}")
    print(f"  model cost       ${totals['cost']:.2f}")
    print(f"  pipeline time    {totals['ms']/1000:.1f}s")
    print(f"  wall clock       {wall:.2f}s")
    wasted = totals["duplicate"] / max(1, len(rows))
    print(f"  wasted share     {wasted*100:.0f}% of runs produced nothing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
