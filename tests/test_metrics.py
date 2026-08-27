#!/usr/bin/env python3
"""Test der RFC-130-Phase-3-Metriken des Podcast-Indexers.

Ausfuehren::  python3 tests/test_metrics.py

Prueft die reine Metrik-Logik (``bump`` + ``write_metrics``) ohne Netz, ohne
Karakeep und ohne Vault. Der Indexer hatte bis hierhin keinerlei Tests; dieser
deckt genau das ab, was in Phase 3 neu ist.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import karakeep_podcast_indexer as k  # noqa: E402


def main() -> int:
    failures: list[str] = []
    state: dict = {}

    # bump legt an und zaehlt hoch
    k.bump(state, "llm_calls_total", "ok")
    k.bump(state, "llm_calls_total", "ok")
    k.bump(state, "llm_calls_total", "error")
    k.bump(state, "stub_notes_total", "llm_error")
    if state["counters"]["llm_calls_total"] != {"ok": 2, "error": 1}:
        failures.append(f"bump zaehlt falsch: {state['counters']}")

    # Zaehler ueberleben einen Roundtrip durch den State (Timer-Job!)
    import json
    state = json.loads(json.dumps(state))
    k.bump(state, "llm_calls_total", "ok")
    if state["counters"]["llm_calls_total"]["ok"] != 3:
        failures.append("Zaehler ueberlebt den State-Roundtrip nicht")

    state["failed_attempts"] = {"a": 1, "b": 2}

    with tempfile.TemporaryDirectory() as td:
        k.write_metrics(td, total=10, this_run=1, full_this_run=0,
                        light_this_run=1, state=state)
        prom = (Path(td) / "karakeep_podcast_indexer.prom").read_text()

    erwartet = [
        'karakeep_podcast_indexer_llm_calls_total{outcome="ok"} 3',
        'karakeep_podcast_indexer_llm_calls_total{outcome="error"} 1',
        'karakeep_podcast_indexer_stub_notes_total{reason="llm_error"} 1',
        'karakeep_podcast_indexer_stub_notes_total{reason="no_transcript"} 0',
        "karakeep_podcast_indexer_pending_retries 2",
        "karakeep_podcast_indexer_episodes_total 10",
    ]
    for zeile in erwartet:
        if zeile not in prom:
            failures.append(f"Metrikzeile fehlt: {zeile}")

    # Ohne State darf nichts krachen (Aufruf aus dem nothing_to_do-Pfad)
    with tempfile.TemporaryDirectory() as td:
        k.write_metrics(td, 0, 0, 0, 0)
        p = (Path(td) / "karakeep_podcast_indexer.prom").read_text()
        if "karakeep_podcast_indexer_pending_retries 0" not in p:
            failures.append("write_metrics ohne State liefert kein pending_retries 0")

    print("\n".join(f"  - {f}" for f in failures) if failures else "ALLE METRIK-TESTS GRUEN")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
