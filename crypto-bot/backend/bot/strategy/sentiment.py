"""Headline scoring and the news veto.

Headlines are untrusted text: they are matched against fixed word lists, never executed, never
sent to an LLM, and can only *block* a trade. No headline can cause a purchase.
"""
from __future__ import annotations

import re
import time

POS = set("surge surges rally rallies gain gains soar soars bullish adoption approval approved record inflow inflows upgrade rebound recover recovers".split())
NEG = set("crash crashes plunge plunges hack hacked exploit exploited bearish lawsuit ban banned selloff liquidation liquidations outflow outflows fraud fall falls drop drops tumble tumbles insolvency".split())
VETO = re.compile(
    r"\b(coinbase|usdc|circle)\b.*\b(hack|hacked|breach|breached|halts?|halted|insolven\w*|depegs?|depegged|outage|freezes?|suspends?|bankrupt\w*)\b"
    r"|\b(hack|hacked|breach|breached|halts?|halted|insolven\w*|depegs?|depegged|outage|freezes?|suspends?|bankrupt\w*)\b.*\b(coinbase|usdc|circle)\b", re.I)


def analyse(items: list[dict], now: float | None = None) -> dict:
    now = now or time.time()
    fresh = [i for i in items if 0 <= now - i["ts"] < 86400]
    scores = []
    for i in fresh:
        w = set(re.findall(r"[a-z]+", i["title"].lower()))
        p, n = len(w & POS), len(w & NEG)
        if p + n:
            scores.append((p - n) / (p + n))
    alarms = [i for i in fresh if VETO.search(i["title"])]
    return dict(score=round(sum(scores) / len(scores), 2) if scores else 0.0, scored=len(scores), headlines=len(fresh),
                veto=bool(alarms), alarms=[a["title"] for a in alarms[:3]],
                latest=sorted(fresh, key=lambda i: -i["ts"])[:8])
