import json

from delphi_client import DelphiClient, fmt_usdc
from main import eligible_markets, fact_key, load_env

load_env()
c = DelphiClient()
mk = eligible_markets(c)
print("eligible:", len(mk), "slots:", sum(m["_slots_left"] for m in mk))
for m in mk[:6]:
    yes = float(m["odds"]["yes"])
    print(
        " ",
        m["address"][:10],
        f"yes={yes:.2f}",
        "$" + fmt_usdc(m["pots"]["judgement"]),
        "cutoff", m["evidenceCutoffAt"][:16],
        f"{m['_hours_to_cutoff']}h",
        m["question"][:60],
    )

note = "As of 2026-11-28: sample fact for dry-run validation."
print("fact_key sample:", fact_key(mk[0]["address"], note))
print("items in submission:", 1 + 1, "note_len:", len(note))
