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
from .adapters.base import AgentRequest, Isolation
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .controller import CLOSED, OVERAGE, Orchestrator, missing_evidence, preflight, security_fingerprint
from .errors import ApprovalError, ConfigError, OrchestratorError
from .policy import Config, billing_variables, load_config
from .reporting import STATUS_TR

EXIT = {"ROADMAP_COMPLETE": 0, "RELEASE_READY": 0, "READY": 0, "WAIT_FOR_HUMAN_APPROVAL": 0, "PAUSED": 3, "BLOCKED": 4, "HUMAN_REQUIRED": 5}


def _say(text: str) -> None:
    print(text, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestrator", description=(
        "Codex (mimar/denetçi) + Claude Code (geliştirici) otonom geliştirme denetleyicisi"))
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--state-root", type=Path, help="varsayılan: ~/.local/state/ai-orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)

    def overage(p: argparse.ArgumentParser) -> None:
        p.add_argument("--confirm-no-overage", action="store_true",
                       help="iki hesapta da ücretli ek kullanımın kapalı olduğunu onayla")

    def closed(p: argparse.ArgumentParser) -> None:
        p.add_argument("--confirm-sessions-closed", action="store_true",
                       help="devralınan oturumların etkileşimli terminallerinin kapalı olduğunu onayla")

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
    overage(p)
    p = add("sessions", "Projenin mevcut Codex/Claude oturumlarını listele (salt okunur, model çağrısı yok)", False)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--json", action="store_true")
    p = add("import", "Mevcut projeyi ve oturumları devralmaya hazırla (model çağrısı yok, onay ister)", False)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--roadmap", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    for name in ("codex", "claude"):
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument(f"--{name}-session", metavar="ID", help="devralınacak oturumun tam kimliği")
        group.add_argument(f"--new-{name}-session", action="store_true", help="devralma yerine yeni oturum aç")
        p.add_argument(f"--{name}-cwd", type=Path, metavar="DIR", help="oturum başka dizinde açıldıysa o dizin")
    p.add_argument("--goal", type=Path, help="proje hedefi dosyası")
    p.add_argument("--existing-plan", type=Path, action="append", default=[], metavar="FILE", help="yinelenebilir")
    p.add_argument("--decisions", type=Path, action="append", default=[], metavar="FILE",
                   help="önceki karar kayıtları; yinelenebilir")
    p.add_argument("--baseline", metavar="COMMIT", help="HEAD yerine kullanılacak commit")
    add("show", "Planı veya devralma önizlemesini ve hash değerini göster")
    p = add("amend", "Süren çalışma için yetki zarfının yeni sürümünü öner; onaylanana kadar hiçbir şey değişmez")
    p.add_argument("--config", type=Path, required=True, help="yeni sürümün tam yapılandırması")
    p.add_argument("--reason", required=True)
    p = add("approve", "Planı, yetki zarfını veya zarfın önerilen yeni sürümünü insan olarak onayla")
    p.add_argument("--hash", help="etkileşimsiz onay için 'show' çıktısındaki hash (en az 12 karakter)")
    closed(p)
    overage(p)
    for name, text in (("run", "Onaylı planı yürüt"), ("resume", "Kaldığı yerden sürdür")):
        p = add(name, text)
        p.add_argument("--detach", action="store_true", help="arka planda çalıştır")
        p.add_argument("--max-tasks", type=int, help="pilot: en fazla N görev")
        p.add_argument("--max-minutes", type=float, help="pilot: en fazla N dakika")
        p.add_argument("--retry-now", action="store_true", help="kota beklemesini bir kez atla")
        p.add_argument("--retry-blocked", action="store_true", help="engellenen görevleri yeniden dene")
        p.add_argument("--accept-head", action="store_true", help="worktree'deki elle atılmış commitleri kabul et")
        p.add_argument("--retry-next-level", action="store_true", help="üretilemeyen sonraki seviye önerisini yeniden iste")
        p.add_argument("--terminate-orphan", action="store_true",
                       help="çöken denetleyiciden kalan, bu çalışmaya ait model sürecini sonlandır")
    p = add("status", "Durumu göster")
    p.add_argument("--json", action="store_true")
    add("stop", "Güvenle durdur")
    add("report", "Türkçe raporu üret ve yazdır")
    p = add("log", "Olay kaydının son satırlarını göster")
    p.add_argument("--lines", type=int, default=40, metavar="N")
    p = add("decisions", "Plan revizyonlarını, kabul ve reddedilen yönetim kararlarını göster")
    p.add_argument("--json", action="store_true")
    p = add("answer", "Bekleyen soruları yanıtla; Codex yanıtı plan kararlarına çevirir")
    p.add_argument("--text", required=True)
    add("release", "Devralınan oturumların sahipliğini bırak (etkileşimli kullanım için)")
    p = add("reclaim", "Bırakılan oturumları geri al")
    closed(p)
    p = add("rollover", "Oturumun yerine yenisinin geçmesine izin ver (eski oturum korunur)")
    p.add_argument("--provider", choices=["codex", "claude"], required=True)
    p.add_argument("--mode", choices=["fork", "handoff"], required=True,
                   help="fork: konuşmanın kopyası; handoff: yeni konuşma + proje defteri")
    p.add_argument("--reason", required=True)
    p = add("next", "Tamamlanan çalışmanın NEXT_LEVEL.md önerisinden yeni plan üret (1 Codex çağrısı)")
    overage(p)
    add("list", "Tüm çalışmaları listele", False)
    p = add("demo", "Sahte modellerle çevrimdışı deneme", False)
    p.add_argument("--dir", type=Path, help="çıktıların tutulacağı boş dizin")
    p.add_argument("--takeover", action="store_true",
                   help="V3 senaryosu: oturum devralma, dinamik görev, onarım ve nihai kabul")
    p = add("verify-isolation", "Kurulu CLI'ların izolasyonunu ve oturum sürdürmesini yerel sahte API ile sına "
            "(model ve kota yok)", False)
    p.add_argument("--config", type=Path)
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
    for name, own in s["sessions"].items():
        _say(f"Oturum  : {name} {own['id'] or '(ilk çağrıda açılacak)'} nesil {own['generation']}, "
             f"{'sahiplik denetleyicide' if own['owned'] else 'sahiplik denetleyicide DEĞİL'}, "
             f"süreklilik {'görüldü' if own['verified'] else 'henüz kanıtlanmadı'}")
    if s["gates"]:
        _say("Kapılar : " + ", ".join(f"{k}={v}" for k, v in s["gates"].items()))
    if s["pending_envelope"]:
        _say(f"Onay    : yetki zarfının yeni sürümü bekliyor (şu anki sürüm {s['envelope_version']}); 'show' ile inceleyin")
    for question in s["questions"]:
        _say(f"Soru    : {question}")
    if s["mock"]:
        _say("Not     : sahte modellerle yapılan çalışma; gerçek entegrasyonu kanıtlamaz")
    for label, key in (("Neden   ", "stop_reason"), ("Sonraki ", "next_action"), ("Rapor   ", "report")):
        if s[key]:
            _say(f"{label}: {s[key]}")


def _approve(orch: Orchestrator, args: argparse.Namespace) -> int:
    shown = orch.preview(args.run)
    given, takeover = args.hash, bool(orch.status(args.run)["sessions"])
    closed, no_overage = args.confirm_sessions_closed, args.confirm_no_overage
    if not given:
        _say(shown["text"])
        _say(f"\nPlan hash: {shown['plan_hash']}")
        if not sys.stdin.isatty():
            raise ApprovalError("Etkileşimsiz ortamda --hash gerekir.")
        if not shown["amendment"]:
            _say(f"\nBu onayla şunları da doğrularsınız:\n  - {OVERAGE.split(' ve --')[0]}.")
            if takeover:
                _say(f"  - {CLOSED.split(' ve --')[0]}.")
        if input("Onaylamak için 'onaylıyorum' yazın: ").strip().lower() not in ("onaylıyorum", "onayliyorum"):
            _say("Onaylanmadı.")
            return 1
        given, closed, no_overage = shown["plan_hash"], True, True
    return _finish(orch.approve(args.run, given, getpass.getuser(), sessions_closed=closed, no_overage=no_overage))


def _sessions(orch: Orchestrator, args: argparse.Namespace) -> None:
    found = orch.sessions(args.repo)
    if args.json:
        _say(json.dumps(found, indent=2, ensure_ascii=False))
        return
    for s in found:
        _say(f"{s['provider']:6}  {s['id']}  {s['modified']}  {s['cwd']}"
             + (f"  [sahibi: {s['owned_by']}]" if s["owned_by"] else ""))
    _say(f"\n{len(found)} oturum bulundu. En yenisi otomatik seçilmez; devralınacak kimlikleri 'import' komutuna açıkça "
         "verin. Emin değilseniz 'codex resume' ve 'claude --resume' seçim ekranlarından içeriğine bakın.")


def _import(orch: Orchestrator, args: argparse.Namespace) -> int:
    goal = args.goal.expanduser().read_text(encoding="utf-8") if args.goal else ""
    status = orch.import_project(
        args.repo, args.roadmap, load_config(args.config), goal=goal, baseline=args.baseline,
        sessions={"codex": (args.codex_session, args.codex_cwd), "claude": (args.claude_session, args.claude_cwd)},
        documents=[("existing_plan", p) for p in args.existing_plan] + [("decision_record", p) for p in args.decisions])
    return _planned(orch, status)


def _decisions(orch: Orchestrator, args: argparse.Namespace) -> None:
    data = orch.decisions(args.run)
    if args.json:
        _say(json.dumps(data, indent=2, ensure_ascii=False))
        return
    _say(f"Güncel teknik plan revizyonu: {data['revision']}")
    for revision in data["revisions"]:
        for d in revision["decisions"]:
            _say(f"  r{revision['revision']} {d['type']} {d['decision_id']} "
                 f"{d['task_ids'] + [t['id'] for t in d['tasks']]}: {d['rationale']}")
    for r in data["rejected"]:
        _say(f"  REDDEDİLDİ (r{r['revision']}, {r['op']}): {'; '.join(r['problems'])}")


def _dispatch(args: argparse.Namespace) -> int:
    orch = Orchestrator(args.state_root, say=_say)
    cmd = args.command
    if cmd == "preflight":
        config = load_config(args.config) if args.config else Config()
        for key, value in preflight(config).items():
            _say(f"✔ {key}: {value}")
        if billing := billing_variables():
            _say(f"! Ortamda API/ücretlendirme değişkenleri var, model süreçlerine aktarılmaz: {', '.join(billing)}")
        sample = Path("/WORKTREE")
        _say("\nKullanılacak çağrılar (prompt stdin'den verilir):")
        for adapter, op, schema in ((CodexAdapter(config), "review", "review"),
                                    (ClaudeAdapter(config), "implement", "worker-result")):
            request = AgentRequest(op, "", sample, schema, 1, Path("log"))
            request.isolation = Isolation(Path("/GIT_DIR"))
            for session in (None, "OTURUM_KİMLİĞİ"):
                request.resume_session = session
                _say("  " + shlex.join(a if len(a) < 200 else a[:60] + "…" for a in adapter.argv(request)))
        if not config.enable_real_adapters:
            _say("\nNot: enable_real_adapters=false; gerçek model çağrıları kapalı.")
    elif cmd == "plan":
        goal = args.goal.expanduser().read_text(encoding="utf-8") if args.goal else ""
        status = orch.create_plan(args.repo, args.roadmap, load_config(args.config), goal=goal, baseline=args.baseline,
                                  overage_confirmed_by=getpass.getuser() if args.confirm_no_overage else "")
        return _planned(orch, status)
    elif cmd == "next":
        return _planned(orch, orch.plan_next(args.run, getpass.getuser() if args.confirm_no_overage else ""))
    elif cmd == "sessions":
        _sessions(orch, args)
    elif cmd == "import":
        return _import(orch, args)
    elif cmd == "answer":
        return _finish(orch.answer(args.run, args.text, getpass.getuser()))
    elif cmd == "release":
        _print_status(orch.release(args.run))
        _say("Oturumları artık etkileşimli açabilirsiniz. Geri vermeden önce terminalleri kapatın, sonra: python -m "
             f"orchestrator reclaim --run {args.run} --confirm-sessions-closed")
    elif cmd == "reclaim":
        _print_status(orch.reclaim(args.run, getpass.getuser(), args.confirm_sessions_closed))
    elif cmd == "rollover":
        _print_status(orch.rollover(args.run, args.provider, args.mode, args.reason, getpass.getuser()))
    elif cmd == "decisions":
        _decisions(orch, args)
    elif cmd == "log":
        for e in orch.events(args.run)[-max(args.lines, 1):]:
            rest = {k: v for k, v in e.items() if k not in ("time", "event")}
            _say(f"{e['time']} {e['event']} {json.dumps(rest, ensure_ascii=False)[:600]}")
    elif cmd == "show":
        shown = orch.preview(args.run)
        _say(f"{shown['text']}\n\nPlan hash: {shown['plan_hash']}")
    elif cmd == "amend":
        shown = orch.amend(args.run, load_config(args.config), args.reason)
        _say(f"{shown['text']}\n\nZarf hash: {shown['plan_hash']}\nOnay: python -m orchestrator approve --run {args.run}")
    elif cmd == "approve":
        return _approve(orch, args)
    elif cmd in ("run", "resume"):
        options = {k: getattr(args, k) for k in ("max_tasks", "max_minutes", "retry_now", "retry_blocked",
                                                 "accept_head", "retry_next_level", "terminate_orphan")}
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
        from .demo import run_demo, run_takeover_demo
        base = args.dir.expanduser().resolve() if args.dir else Path(tempfile.mkdtemp(prefix="orch-demo-"))
        status = (run_takeover_demo if args.takeover else run_demo)(base, _say)
        _say("\n" + Path(status["report"]).read_text(encoding="utf-8"))
        _say(f"Demo dosyaları: {base}")
        return _finish(status)
    elif cmd == "smoke":
        from .smoke import smoke
        config = load_config(args.config)
        if not config.enable_real_adapters:
            raise ApprovalError("Önce yapılandırmada enable_real_adapters = true yapın.")
        # Nothing real is started before the isolation was proven for this version and configuration.
        versions, fingerprint = preflight(config, resume=True), security_fingerprint(config)
        if missing := missing_evidence(config, {args.provider: versions[args.provider]}, orch.shared, None, True):
            raise ApprovalError("Duman testi başlatılmadı, çağrı yapılmadı: " + "; ".join(missing))
        result = smoke(args.provider, config)
        _say(json.dumps(result, indent=2, ensure_ascii=False))
        if result["ok"]:
            orch.shared.add_receipt("smoke", args.provider, fingerprint, {"version": result["version"], "checks": result["checks"]})
        return 0 if result["ok"] else 1
    elif cmd == "verify-isolation":
        from .rehearsal import verify_isolation
        config = load_config(args.config) if args.config else Config()
        if config.agent_isolation != "strict":
            raise ConfigError("agent_isolation='none': doğrulanacak süreç yalıtımı yok; tek kullanımlık VM/hesap "
                              "kullanmak sizin sorumluluğunuzdadır.")
        ok, fingerprint = True, security_fingerprint(config)
        for name, result in verify_isolation(config).items():
            _say(f"{name} {result['version']}")
            for check, passed in result["checks"].items():
                _say(f"  {'✔' if passed else '✖'} {check}")
            if result["error"]:
                _say(f"  hata: {result['error']}")
            if result["ok"]:
                orch.shared.add_receipt("isolation", name, fingerprint,
                                        {"version": result["version"], "checks": result["checks"]})
            ok = ok and result["ok"]
        _say("\nModel çağrılmadı. Bu, kurulu CLI sürümlerinin araç sınırlarını ve oturum sürdürmesini yerel sahte API ile "
             "sınar; gerçek modelin ve gerçek hesabın davranışını kanıtlamaz (bkz. smoke).")
        return 0 if ok else 1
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
