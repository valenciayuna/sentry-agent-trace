"""Delphi Agent Arena — evidence mining agent.

Pipeline per cycle:
  1. triage      key valid? account created? evidence access?
  2. limits      submissions left this hour + daily reward cap
  3. market pick open markets with slots left, pot not empty, cutoff in future
  4. research    find a DATED, SOURCED fact the market has not priced
  5. dedupe      check competitor feed / own log before spending a slot
  6. submit      POST /submissions with Idempotency-Key
  7. receipt     poll -> verdict, reason, bounty, settlementUpTo
  8. ledger      append to state.jsonl, never resubmit the same fact

Usage:
  python main.py doctor            # triage only, no submissions
  python main.py markets           # show open markets + slots
  python main.py run --max 5       # mine up to 5 submissions this cycle
  python main.py run --dry         # full research, no submit
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from delphi_client import DelphiClient, DelphiError, fmt_usdc

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.jsonl"
ENV_FILE = ROOT.parent / ".env"


def load_env() -> None:
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------- ledger ----------------

def ledger_rows() -> list[dict]:
    if not STATE.exists():
        return []
    rows = []
    for line in STATE.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def ledger_add(row: dict) -> None:
    with STATE.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def seen_facts() -> set[str]:
    return {r["fact_key"] for r in ledger_rows() if r.get("fact_key")}


def market_slot_usage() -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in ledger_rows():
        if r.get("status") == "rejected":
            continue
        counts[r["market"]] = counts.get(r["market"], 0) + 1
    return counts


# ---------------- steps ----------------

def cmd_doctor(c: DelphiClient) -> int:
    print("== 1. key service (call B) ==")
    kc = c.key_check()
    print(f"   api.delphi.fyi/me -> {kc['status']} {json.dumps(kc['body'])[:300]}")
    if kc["status"] == 401:
        print("\n   VERDICT: the key itself is invalid (not a missing-account problem).")
        print("   Fix: sign in at https://delphi.fyi, then create a MAINNET key at")
        print("        https://api-access.delphi.fyi and replace DELPHI_API_ACCESS_KEY.")
        return 2
    wallet = (kc.get("body") or {}).get("wallet")
    if wallet:
        print(f"   key issued to wallet {wallet[:6]}…{wallet[-4:]}")

    print("\n== 2. evidence API (call A) ==")
    try:
        lim = c.limits()
    except DelphiError as e:
        if e.status == 404:
            print("   404 -> no evidence access yet.")
            print("   Check: registered on DoraHacks with your Delphi wallet, and allow 15-20 min for sync.")
            return 3
        print(f"   {e}")
        if e.status == 401:
            print("   401 while /me worked -> wallet has a key but never signed in to Delphi.")
            print("   Fix: sign in once at https://delphi.fyi with the same method used on the keys page.")
        return 4
    print(f"   OK {json.dumps(lim)[:500]}")

    print("\n== 3. terms ==")
    terms = c.terms()
    print(f"   version={terms.get('version')} acceptedAt={terms.get('acceptedAt')}")
    if not terms.get("acceptedAt"):
        print(f"   NOT ACCEPTED. Read {terms.get('url')} then run: python main.py accept-terms")

    print("\n== 4. markets ==")
    mk = eligible_markets(c, verbose=False)
    print(f"   {len(mk)} eligible of {len(c.markets())} listed")
    return 0


def cmd_accept_terms(c: DelphiClient) -> int:
    terms = c.terms()
    print(f"terms {terms.get('version')} -> {terms.get('url')}")
    res = c.accept_terms(terms["version"])
    print(f"accepted: {json.dumps(res)[:300]}")
    return 0


def eligible_markets(c: DelphiClient, verbose: bool = True) -> list[dict]:
    now = utcnow()
    usage = market_slot_usage()
    out = []
    for m in c.markets():
        if m.get("status") != "open":
            continue
        cutoff = parse_dt(m["evidenceCutoffAt"])
        if cutoff <= now:
            continue
        if int(m.get("pots", {}).get("judgement", "0")) <= 0:
            continue
        slots = 3 - usage.get(m["address"], 0)
        if slots <= 0:
            continue
        odds = m.get("odds") or {}
        yes = odds.get("yes")
        m = dict(m)
        m["_slots_left"] = slots
        m["_hours_to_cutoff"] = round((cutoff - now).total_seconds() / 3600, 1)
        # starter heuristic: mid-probability markets have room to move
        m["_mid"] = yes is not None and 0.20 <= float(yes) <= 0.80
        out.append(m)
    out.sort(key=lambda x: (not x["_mid"], -x["_hours_to_cutoff"]))
    if verbose:
        for m in out:
            print(
                f"{m['address'][:10]} yes={float(m['odds']['yes']):.2f} "
                f"pot=${fmt_usdc(m['pots']['judgement'])} slots={m['_slots_left']} "
                f"cutoff={m['evidenceCutoffAt'][:16]} h={m['_hours_to_cutoff']} "
                f"[{m['category']}] {m['question'][:78]}"
            )
    return out


def cmd_markets(c: DelphiClient) -> int:
    mk = eligible_markets(c)
    print(f"\n{len(mk)} eligible markets, {sum(m['_slots_left'] for m in mk)} total slots left")
    return 0


def fact_key(market: str, note: str) -> str:
    import hashlib
    return hashlib.sha256(f"{market}|{note.strip().lower()}".encode()).hexdigest()[:16]


def cmd_submit(c: DelphiClient, market: str, note: str, links: list[str], dry: bool) -> int:
    key = fact_key(market, note)
    if key in seen_facts():
        print(f"skip: fact {key} already logged")
        return 0
    est = c.entry_state(market)
    print(f"entry-state: {json.dumps(est)[:400]}")
    if dry:
        print(f"[dry] would submit {1 + len(links)} item(s) to {market}")
        print(note[:1000])
        return 0
    res = c.submit(market, note, links)
    sub_id = (res["body"].get("id") or res["body"].get("data", {}).get("id"))
    print(f"submitted http={res['http']} id={sub_id}")
    row = {"ts": utcnow().isoformat(), "market": market, "fact_key": key,
           "submission_id": sub_id, "status": (res["body"].get("status") or "queued")}
    ledger_add(row)
    if not sub_id:
        print(f"body: {json.dumps(res['body'])[:600]}")
        return 1
    final = c.wait_for(sub_id)
    verdicts = final.get("markets") or final.get("lines") or []
    print(f"final status: {final.get('status')}")
    print(json.dumps(final, indent=1)[:2500])
    row.update({"final_status": final.get("status"), "verdicts": verdicts, "raw": final})
    ledger_add(row)
    return 0


def cmd_status(c: DelphiClient) -> int:
    rows = ledger_rows()
    print(f"ledger: {len(rows)} rows")
    sub_a = [r for r in rows if r.get("submission_id")]
    print(f"submissions: {len(sub_a)}")
    total = 0.0
    for r in sub_a:
        raw = r.get("raw") or {}
        for line in (raw.get("markets") or raw.get("lines") or []):
            total += float(line.get("bounty") or 0) / 1_000_000
    print(f"judgment bounty logged: ${total:.2f}")
    for r in sub_a[-10:]:
        print(f"  {r['ts'][:16]} {r['market'][:10]} {r.get('final_status')} sub={r.get('submission_id')}")
    return 0


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["doctor", "markets", "status", "accept-terms", "submit"])
    ap.add_argument("--max", type=int, default=5)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--market")
    ap.add_argument("--note-file")
    ap.add_argument("--link", action="append", default=[])
    a = ap.parse_args()

    c = DelphiClient()
    if a.cmd == "doctor":
        return cmd_doctor(c)
    if a.cmd == "markets":
        return cmd_markets(c)
    if a.cmd == "status":
        return cmd_status(c)
    if a.cmd == "accept-terms":
        return cmd_accept_terms(c)
    if a.cmd == "submit":
        if not a.market or not a.note_file:
            print("--market and --note-file required")
            return 2
        return cmd_submit(c, a.market, Path(a.note_file).read_text(), a.link, a.dry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
