"""Command line interface."""
from __future__ import annotations

import argparse
import getpass
import json
import shlex
import sys
import tempfile
from pathlib import Path

from . import __version__
from .adapters.base import AgentRequest
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .controller import Orchestrator, preflight
from .errors import ApprovalError, OrchestratorError
from .policy import Config, load_config
from .reporting import STATUS_TR

EXIT = {"COMPLETE": 0, "READY": 0, "WAIT_FOR_HUMAN_APPROVAL": 0, "PAUSED": 3, "BLOCKED": 4, "HUMAN_REQUIRED": 5}


def _say(text: str) -> None:
    print(text, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestrator", description=(
        "Codex (mimar/denetçi) + Claude Code (geliştirici) otonom geliştirme denetleyicisi"))
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--state-root", type=Path, help="varsayılan: ~/.local/state/ai-orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, text: str, run: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        if run:
            p.add_argument("--run", required=True, metavar="RUN_ID")
        return p

    p = add("preflight", "Araçları, oturumları ve sandbox'ı model çağrısı yapmadan doğrula", False)
    p.add_argument("--config", type=Path)
    p = add("plan", "Mevcut yol haritasından plan üret (1 Codex çağrısı)", False)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--roadmap", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--goal", type=Path, help="proje hedefi dosyası")
    p.add_argument("--baseline", metavar="COMMIT", help="HEAD yerine kullanılacak commit")
    add("show", "Planı ve hash değerini göster")
    p = add("approve", "Planı insan olarak onayla")
    p.add_argument("--hash", help="etkileşimsiz onay için 'show' çıktısındaki hash (en az 12 karakter)")
    for name, text in (("run", "Onaylı planı yürüt"), ("resume", "Kaldığı yerden sürdür")):
        p = add(name, text)
        p.add_argument("--detach", action="store_true", help="arka planda çalıştır")
        p.add_argument("--max-tasks", type=int, help="pilot: en fazla N görev")
        p.add_argument("--max-minutes", type=float, help="pilot: en fazla N dakika")
        p.add_argument("--retry-now", action="store_true", help="kota beklemesini bir kez atla")
        p.add_argument("--retry-blocked", action="store_true", help="engellenen görevleri yeniden dene")
        p.add_argument("--accept-head", action="store_true", help="worktree'deki elle atılmış commitleri kabul et")
    p = add("status", "Durumu göster")
    p.add_argument("--json", action="store_true")
    add("stop", "Güvenle durdur")
    add("report", "Türkçe raporu üret ve yazdır")
    add("next", "Tamamlanan çalışmanın NEXT_LEVEL.md önerisinden yeni plan üret (1 Codex çağrısı)")
    add("list", "Tüm çalışmaları listele", False)
    p = add("demo", "Sahte modellerle çevrimdışı iki görevlik deneme", False)
    p.add_argument("--dir", type=Path, help="çıktıların tutulacağı boş dizin")
    p = add("smoke", "GERÇEK CLI duman testi (kota harcar)", False)
    p.add_argument("--provider", choices=["claude", "codex"], required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--confirm-real-call", action="store_true", required=True)
    return parser


def _finish(status: dict) -> int:
    _print_status(status)
    return EXIT.get(status["status"], 1)


def _print_status(s: dict) -> None:
    _say(f"\nÇalışma : {s['run_id']}{'  (yürütülüyor)' if s['running'] else ''}")
    _say(f"Durum   : {STATUS_TR[s['status']]} ({s['status']})")
    if s["tasks"]:
        _say("Görevler: " + ", ".join(f"{k}={v}" for k, v in s["tasks"].items()))
    if s["reviews"]:
        _say("İnceleme: " + ", ".join(f"{k}={v}" for k, v in s["reviews"].items()))
    for name, w in s["waiting"].items():
        _say(f"Bekleme : {name} {w['kind']} → sonraki deneme {w['next_retry_at']}")
    for label, key in (("Neden   ", "stop_reason"), ("Sonraki ", "next_action"), ("Rapor   ", "report")):
        if s[key]:
            _say(f"{label}: {s[key]}")


def _approve(orch: Orchestrator, args: argparse.Namespace) -> int:
    shown = orch.preview(args.run)
    given = args.hash
    if not given:
        _say(shown["text"])
        _say(f"\nPlan hash: {shown['plan_hash']}")
        if not sys.stdin.isatty():
            raise ApprovalError("Etkileşimsiz ortamda --hash gerekir.")
        if input("Onaylamak için 'onaylıyorum' yazın: ").strip().lower() not in ("onaylıyorum", "onayliyorum"):
            _say("Onaylanmadı.")
            return 1
        given = shown["plan_hash"]
    return _finish(orch.approve(args.run, given, getpass.getuser()))


def _dispatch(args: argparse.Namespace) -> int:
    orch = Orchestrator(args.state_root, say=_say)
    cmd = args.command
    if cmd == "preflight":
        config = load_config(args.config) if args.config else Config()
        for key, value in preflight(config).items():
            _say(f"✔ {key}: {value}")
        sample = Path("/WORKTREE")
        _say("\nKullanılacak çağrılar (prompt stdin'den verilir):")
        for adapter, op, schema in ((CodexAdapter(config), "review", "review"),
                                    (ClaudeAdapter(config), "implement", "worker-result")):
            request = AgentRequest(op, "", sample, schema, 1, Path("log"))
            _say("  " + shlex.join(a if len(a) < 200 else a[:60] + "…" for a in adapter.argv(request)))
        if not config.enable_real_adapters:
            _say("\nNot: enable_real_adapters=false; gerçek model çağrıları kapalı.")
    elif cmd == "plan":
        goal = args.goal.expanduser().read_text(encoding="utf-8") if args.goal else ""
        status = orch.create_plan(args.repo, args.roadmap, load_config(args.config), goal=goal,
                                  baseline=args.baseline)
        return _planned(orch, status)
    elif cmd == "next":
        return _planned(orch, orch.plan_next(args.run))
    elif cmd == "show":
        shown = orch.preview(args.run)
        _say(f"{shown['text']}\n\nPlan hash: {shown['plan_hash']}")
    elif cmd == "approve":
        return _approve(orch, args)
    elif cmd in ("run", "resume"):
        options = {k: getattr(args, k) for k in ("max_tasks", "max_minutes", "retry_now", "retry_blocked",
                                                 "accept_head")}
        if args.detach:
            started = orch.start(args.run, **options)
            _say(f"Arka planda başlatıldı (pid {started['pid']}). Çıktı: {started['console']}")
        else:
            return _finish(orch.run(args.run, **options))
    elif cmd == "status":
        status = orch.status(args.run)
        _say(json.dumps(status, indent=2, ensure_ascii=False)) if args.json else _print_status(status)
    elif cmd == "stop":
        _print_status(orch.stop(args.run))
    elif cmd == "report":
        _say(orch.report(args.run))
    elif cmd == "list":
        for s in orch.list_runs():
            _say(f"{s['run_id']}  {s['status']}  {s['repo']}")
    elif cmd == "demo":
        from .demo import run_demo
        base = args.dir.expanduser().resolve() if args.dir else Path(tempfile.mkdtemp(prefix="orch-demo-"))
        status = run_demo(base, _say)
        _say("\n" + Path(status["report"]).read_text(encoding="utf-8"))
        _say(f"Demo dosyaları: {base}")
        return _finish(status)
    elif cmd == "smoke":
        from .smoke import smoke
        config = load_config(args.config)
        if not config.enable_real_adapters:
            raise ApprovalError("Önce yapılandırmada enable_real_adapters = true yapın.")
        result = smoke(args.provider, config)
        _say(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1
    return 0


def _planned(orch: Orchestrator, status: dict) -> int:
    if status["plan_hash"]:
        shown = orch.preview(status["run_id"])
        _say(f"\n{shown['text']}\n\nPlan hash: {shown['plan_hash']}")
    return _finish(status)


def main(argv: list[str] | None = None) -> int:
    try:
        return _dispatch(_parser().parse_args(argv))
    except OrchestratorError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
