"""Deterministic Turkish report built only from persisted state and Git."""
from __future__ import annotations

from pathlib import Path

from .errors import OrchestratorError
from .gitops import Git
from .state import RunState, RunStore, atomic_write, parse_iso, utcnow

STATUS_TR = {
    "PREFLIGHT": "Ön kontrol", "PLANNING": "Planlanıyor", "WAIT_FOR_HUMAN_APPROVAL": "İnsan onayı bekleniyor",
    "READY": "Hazır", "IMPLEMENTING": "Geliştiriliyor", "VERIFYING": "Doğrulanıyor",
    "MILESTONE_REVIEW": "İnceleniyor", "NEXT_LEVEL": "Sonraki seviye hazırlanıyor",
    "WAITING_FOR_QUOTA": "Kota yenilenmesi bekleniyor", "WAITING_FOR_RETRY": "Geçici hata, yeniden denenecek",
    "PAUSED": "Duraklatıldı", "BLOCKED": "Engellendi", "HUMAN_REQUIRED": "İnsan müdahalesi gerekli",
    "COMPLETE": "Tamamlandı"}


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _local(stamp: str | None) -> str:
    return f"{parse_iso(stamp).astimezone():%Y-%m-%d %H:%M}" if stamp else "-"


def build_report(store: RunStore, st: RunState, plan: dict) -> str:
    titles = {t["id"]: t["title"] for t in plan.get("tasks", [])}
    end = parse_iso(st.finished_at) if st.finished_at else utcnow()
    runtime = str(end - parse_iso(st.started_at)).split(".")[0] if st.started_at else "başlamadı"
    out = [f"# Sabah Raporu — {st.run_id}", "",
           f"- **Durum:** {STATUS_TR[st.status]} (`{st.status}`)",
           f"- **Hedef:** {_cell(st.goal[:300]) or 'Yol haritası: ' + st.roadmap_path}",
           f"- **Depo:** {st.repo}", f"- **Worktree / dal:** {st.worktree} / `{st.branch}`",
           f"- **Baseline → güncel commit:** `{st.baseline_commit[:12]}` → `{st.head[:12]}`",
           f"- **Başlangıç:** {_local(st.started_at)} — **geçen süre (beklemeler dahil):** {runtime}",
           f"- **Durma nedeni:** {_cell(st.stop_reason) or '-'}",
           f"- **Sonraki adım:** {_cell(st.next_action) or '-'}"]
    human = st.status != "COMPLETE" and st.status in ("HUMAN_REQUIRED", "BLOCKED", "WAIT_FOR_HUMAN_APPROVAL")
    out.append("- **İnsan incelemesi:** " + ("ŞİMDİ GEREKLİ" if human else
               "birleştirme/push öncesinde zorunlu (otomatik push veya merge yapılmaz)"))

    groups = [("İncelenmiş (Codex PASS)", ("REVIEWED",)),
              ("Doğrulanmış, incelenmemiş", ("VERIFIED",)),
              ("Uygulanmış, doğrulanmamış (yalnızca iddia)", ("IMPLEMENTED",)),
              ("Engellenen", ("BLOCKED",)),
              ("Kalan", ("PENDING", "IMPLEMENTING", "NEEDS_REPAIR", "AWAITING_DECISION"))]
    out += ["", "## Görevler"]
    if not st.tasks:
        out.append("Henüz yürütülen görev yok." if titles or not plan else "Planda yapılacak görev yok.")
    for title, statuses in groups:
        members = [t for t in st.tasks.values() if t.status in statuses]
        if members:
            out += ["", f"### {title} ({len(members)})"]
            for t in members:
                extra = " — değişiklik gerekmedi" if t.no_change else ""
                extra += f" — neden: {_cell(t.blocker)[:600]}" if t.status == "BLOCKED" else ""
                extra += f" — yarım çalışma: `{t.archived_ref}`" if t.archived_ref and t.status == "BLOCKED" else ""
                out.append(f"- **{t.id}** {titles.get(t.id, '')} (`{t.status}`, {t.total_attempts} deneme){extra}")
                out += [f"  - bilinen sorun: {_cell(i)}" for i in t.known_issues]

    trace = plan.get("roadmap_trace", [])
    if trace:
        out += ["", "## Yol haritası izlenebilirliği", "", "| Madde | Başlangıç durumu | Görevler |", "|---|---|---|"]
        out += [f"| {_cell(r['item'])} | {r['status']} | {', '.join(r['task_ids']) or '-'} |" for r in trace]

    if st.reviews:
        out += ["", "## İncelemeler"]
        for r in st.reviews.values():
            out.append(f"- **{r.title}**: `{r.status}` (onarım turu: {r.repair_rounds}, aralık: "
                       f"`{(r.base or '-')[:12]}..{(r.head or '-')[:12]}`) {_cell(r.summary)}")
            out += [f"  - [{f['severity']}] {f['task_id']} {_cell(f['file'])}: {_cell(f['description'])}"
                    for f in r.findings]

    checks = [("baseline", c) for c in st.baseline_checks] + \
             [(t.id, c) for t in st.tasks.values() for c in t.checks]
    out += ["", "## Gerçek test komutları (son sonuçlar)"]
    if checks:
        out += ["", "| Görev | Komut | Çıkış kodu | Süre (sn) | Log |", "|---|---|---|---|---|"]
        out += [f"| {who} | `{_cell(' '.join(c['argv']))}` | {c['returncode']} | {c['seconds']} | {c['log']} |"
                for who, c in checks]
    else:
        out.append("Çalıştırılan kontrol yok.")

    out += ["", "## Commitler ve değişen dosyalar"]
    try:
        git = Git(Path(st.worktree))
        commits = git.log(st.baseline_commit, st.head)
        out += [f"- `{line}`" for line in commits] or ["Commit yok."]
        changed = git.changes(git.tree_of(st.baseline_commit), git.tree_of(st.head))
        if changed:
            out += ["", "Değişen dosyalar:"] + [f"- {s} `{p}`" for s, _, p in changed]
    except (OrchestratorError, OSError) as exc:
        out.append(f"Git kanıtı okunamadı: {exc}")
    if st.operator_commits:
        out += ["", "Operatörün elle eklediği, Codex tarafından incelenmemiş commitler: "
                + ", ".join(f"`{c[:12]}`" for c in st.operator_commits)]
    if st.partial:
        out += ["", f"Commit edilmemiş yarım çalışma worktree içinde korunuyor (görev {st.partial['task_id']})."]

    out += ["", "## Model kullanımı", "", "| Sağlayıcı | Çağrı | Kota beklemesi | Token kullanımı (CLI bildirimi) |",
            "|---|---|---|---|"]
    for p in st.providers.values():
        usage = ", ".join(f"{k}={v}" for k, v in sorted(p.usage.items())) or "bildirilmedi"
        out.append(f"| {p.name} | {p.calls} | {p.quota_hits} | {usage} |")
    for p in st.providers.values():
        if p.waiting:
            out.append(f"\n**{p.name} bekliyor** ({p.kind}): {_cell(p.message)[:300]} — bildirilen yenilenme: "
                       f"{_local(p.reset_at)}, sonraki deneme: {_local(p.next_retry_at)}")

    names = {"attempt_failed": "Başarısız deneme", "scope_violation": "Kapsam ihlali",
             "provider_wait": "Sağlayıcı beklemesi", "task_blocked": "Engellenen görev",
             "plan_rejected": "Reddedilen plan", "review_invalid": "Geçersiz inceleme",
             "internal_error": "İç hata", "interrupted_work": "Yarıda kalan çalışma"}
    issues = [e for e in store.events() if e.get("event") in names]
    out += ["", "## Hatalar ve yeniden denemeler"]
    for e in issues[-40:]:
        detail = e.get("reason") or e.get("paths") or e.get("problems") or e.get("kind") or ""
        out.append(f"- {_local(e['time'])} {names[e['event']]} {e.get('task') or e.get('provider') or ''}: "
                   f"{_cell(detail)[:300]}")
    if not issues:
        out.append("Yok.")
    if st.next_level_done:
        out += ["", "## Sonraki geliştirme seviyesi (öneri)", "", st.next_level_summary]
        if store.next_level_file.exists():
            out.append(f"\nAyrıntılar: {store.next_level_file}")
    return "\n".join(out) + "\n"


def write_report(store: RunStore, state: RunState, plan: dict) -> Path:
    atomic_write(store.report_file, build_report(store, state, plan))
    return store.report_file
