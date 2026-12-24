"""Deterministic Turkish report built only from persisted state and Git."""
from __future__ import annotations

from pathlib import Path

from . import gates
from .errors import OrchestratorError
from .gates import obligations
from .gitops import Git
from .state import RunState, RunStore, atomic_write, parse_iso, utcnow

STATUS_TR = {
    "PREFLIGHT": "Ön kontrol", "PLANNING": "Planlanıyor", "RECONCILING": "Mevcut plan uzlaştırılıyor", "WAIT_FOR_HUMAN_APPROVAL": "İnsan onayı bekleniyor",
    "READY": "Hazır", "IMPLEMENTING": "Geliştiriliyor", "VERIFYING": "Doğrulanıyor",
    "MILESTONE_REVIEW": "İnceleniyor", "NEXT_LEVEL": "Sonraki seviye hazırlanıyor",
    "WAITING_FOR_QUOTA": "Kota yenilenmesi bekleniyor", "WAITING_FOR_RETRY": "Geçici hata, yeniden denenecek",
    "PAUSED": "Duraklatıldı", "BLOCKED": "Engellendi", "HUMAN_REQUIRED": "İnsan müdahalesi gerekli",
    "ROADMAP_COMPLETE": "Yol haritası Tamamlandı (yayına hazırlık ayrı değerlendirilir)",
    "FINAL_VALIDATION": "Nihai kalite kontrolü", "RELEASE_READY": "Yayına hazır (anlaşılan kapılara göre)"}
OBLIGATION_TR = {
    "ALREADY_COMPLETE": "baseline'da tamamdı", "REVIEWED": "incelendi", "VERIFIED": "testleri geçti, incelenmedi",
    "CLAIMED": "yalnızca iddia", "BLOCKED": "engelli", "OUTSTANDING": "bekliyor",
    "SKIPPED_WITH_EVIDENCE": "kanıtla atlandı"}
GATE_TR = {"PASS": "geçti", "FAIL": "KALDI", "UNAVAILABLE": "ÇALIŞTIRILAMADI", "UNCONFIGURED": "TANIMSIZ",
           "NOT_APPLICABLE": "uygulanmaz"}
NEXT_TR = {"NOT_STARTED": "henüz istenmedi", "DONE": "hazır", "FAILED": "ÜRETİLEMEDİ"}


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _local(stamp: str | None) -> str:
    return f"{parse_iso(stamp).astimezone():%Y-%m-%d %H:%M}" if stamp else "-"


def build_report(store: RunStore, st: RunState, plan: dict) -> str:
    titles = {t["id"]: t["title"] for t in plan.get("tasks", [])}
    end = parse_iso(st.finished_at) if st.finished_at else utcnow()
    runtime = str(end - parse_iso(st.started_at)).split(".")[0] if st.started_at else "başlamadı"
    out = [f"# Sabah Raporu — {st.run_id}", ""]
    if st.mock:
        out += ["> **SAHTE MODEL ÇALIŞMASI:** Yanıtlar betiktendir; gerçek Codex/Claude davranışını, izinlerini veya "
                "oturum devralmayı kanıtlamaz.", ""]
    out += [
           f"- **Durum:** {STATUS_TR[st.status]} (`{st.status}`)",
           f"- **Hedef:** {_cell(st.goal[:300]) or 'Yol haritası: ' + st.roadmap_path}",
           f"- **Depo:** {st.repo}", f"- **Worktree / dal:** {st.worktree} / `{st.branch}`",
           f"- **Baseline → güncel commit:** `{st.baseline_commit[:12]}` → `{st.head[:12]}`",
           f"- **Başlangıç:** {_local(st.started_at)} — **geçen süre (beklemeler dahil):** {runtime}",
           f"- **Durma nedeni:** {_cell(st.stop_reason) or '-'}",
           f"- **Sonraki adım:** {_cell(st.next_action) or '-'}",
           f"- **Yol haritası:** {_roadmap(st, plan)}",
           f"- **Yayına hazırlık:** {_readiness(st)}",
           f"- **Sonraki seviye önerisi:** {NEXT_TR[st.next_level_status]} (`{st.next_level_status}`)",
           f"- **Teknik plan revizyonu:** {st.plan_revision}",
           f"- **Yetki zarfı:** sürüm {len(st.envelopes) + 1}" + (
               f", {_local(st.envelopes[-1]['at'])} tarihinde {st.envelopes[-1]['by']} onayladı" if st.envelopes else "")
           + (" — yeni sürüm ONAYINIZI BEKLİYOR" if st.pending_envelope else ""),
           f"- **Yalıtım:** {st.isolation or 'henüz çalışmadı'}"]
    human = st.status in ("HUMAN_REQUIRED", "BLOCKED", "WAIT_FOR_HUMAN_APPROVAL")
    out.append("- **İnsan incelemesi:** " + ("ŞİMDİ GEREKLİ" if human else
               "birleştirme/push öncesinde zorunlu (otomatik push veya merge yapılmaz)"))

    groups = [("İncelenmiş (Codex PASS)", ("REVIEWED",)),
              ("Doğrulanmış, incelenmemiş", ("VERIFIED",)),
              ("Uygulanmış, doğrulanmamış (yalnızca iddia)", ("IMPLEMENTED",)),
              ("Engellenen", ("BLOCKED",)),
              ("Kalan", ("PENDING", "IMPLEMENTING", "NEEDS_REPAIR", "AWAITING_DECISION")),
              ("Teknik kararla iptal edilen", ("CANCELLED",))]
    if st.questions:
        out += ["", "## Yanıtınızı bekleyen sorular"] + [f"- {_cell(q)}" for q in st.questions]
        out.append(f"\nYanıt: `python -m orchestrator answer --run {st.run_id} --text \"...\"`")
    if st.sessions:
        out += ["", "## Sağlayıcı oturumları", "",
                "| Sağlayıcı | Etkin oturum | Köken | Nesil | Sahiplik | Süreklilik |", "|---|---|---|---|---|---|"]
        for s in st.sessions.values():
            out.append(f"| {s.provider} | `{s.active_id or '-'}` | {'devralındı' if s.origin == 'imported' else 'yeni'} | "
                       f"{s.generation} | {'denetleyicide' if s.owned else 'BIRAKILDI'} | "
                       f"{'görüldü ' + _local(s.verified_at) if s.verified_at else 'henüz kanıtlanmadı'} |")
        out += [f"- {s.provider} nesil {h['generation']}: `{h.get('previous') or '-'}` → `{h['id']}` "
                f"({h.get('mode', '-')}; neden: {_cell(h['reason'])}; onay: {h['by'] or '-'})"
                for s in st.sessions.values() for h in s.history if "generation" in h]
        if any(s.compactions for s in st.sessions.values()):
            out.append("- Sağlayıcı bağlam özetlemesi: " + ", ".join(
                f"{s.provider} {s.compactions} kez" for s in st.sessions.values()))
    out += ["", "## Görevler"]
    if not st.tasks:
        out.append("Henüz yürütülen görev yok." if titles or not plan else "Planda yapılacak görev yok.")
    for title, statuses in groups:
        members = [t for t in st.tasks.values() if t.status in statuses]
        if members:
            out += ["", f"### {title} ({len(members)})"]
            for t in members:
                extra = " — değişiklik gerekmedi" if t.no_change else ""
                extra += f" — karar {t.origin} ile eklendi" if t.origin != "plan" else ""
                extra += f" — neden: {_cell(t.blocker)[:600]}" if t.status == "BLOCKED" else ""
                extra += f" — yarım çalışma: `{t.archived_ref}`" if t.archived_ref and t.status == "BLOCKED" else ""
                out.append(f"- **{t.id}** {titles.get(t.id, '')} (`{t.status}`, {t.total_attempts} deneme){extra}")
                out += [f"  - bilinen sorun: {_cell(i)}" for i in t.known_issues]

    trace = obligations(plan, st) if plan else []
    if trace:
        out += ["", "## Yol haritası izlenebilirliği", "", "| Kimlik | Madde | Durum | Görevler / kanıt |",
                "|---|---|---|---|"]
        out += [f"| {r['id']} | {_cell(r['item'])} | {OBLIGATION_TR[r['status']]} (`{r['status']}`) | "
                f"{', '.join(r['tasks'] or r['evidence_paths']) or '-'} |" for r in trace]

    out += _final(st)
    out += _revisions(store, st)

    if st.reviews:
        out += ["", "## İncelemeler"]
        for r in st.reviews.values():
            out.append(f"- **{r.title}**: `{r.status}` (onarım turu: {r.repair_rounds}, aralık: "
                       f"`{(r.base or '-')[:12]}..{(r.head or '-')[:12]}`) {_cell(r.summary)}")
            out += [f"  - [{f['severity']}] {f['task_id']} {_cell(f['file'])}: {_cell(f['description'])}"
                    for f in r.findings]

    checks = [("baseline", c) for c in st.baseline_checks] + \
             [(t.id, c) for t in st.tasks.values() for c in t.checks] + \
             [("yayın kapısı", c) for c in st.final.checks.values()]
    out += ["", "## Gerçek test komutları (son sonuçlar)"]
    if checks:
        out += ["", "| Görev | Komut | Çıkış kodu | Süre (sn) | Log |", "|---|---|---|---|---|"]
        out += [f"| {who} | `{_cell(' '.join(c['argv']))}` | {c['returncode']} | {c['seconds']} | {c['log']} |"
                for who, c in checks]
    else:
        out.append("Çalıştırılan kontrol yok.")

    out += _device(store, st)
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
        out += ["", "Operatörün elle eklediği commitler (incelemeleri yukarıda ayrı satırdadır): "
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
            seen = " — aynı hesabı kullanan başka bir çalışma bildirdi" if p.observed else ""
            out.append(f"\n**{p.name} bekliyor** ({p.kind}): {_cell(p.message)[:300]} — bildirilen yenilenme: "
                       f"{_local(p.reset_at) if p.reset_at else 'bildirilmedi, aralıklı yoklanacak'}, sonraki deneme: "
                       f"{_local(p.next_retry_at)}{seen}")

    names = {"attempt_failed": "Başarısız deneme", "scope_violation": "Kapsam ihlali",
             "provider_wait": "Sağlayıcı beklemesi", "task_blocked": "Engellenen görev",
             "plan_rejected": "Reddedilen plan", "review_invalid": "Geçersiz inceleme",
             "internal_error": "İç hata", "interrupted_work": "Yarıda kalan çalışma",
             "command_refused": "Reddedilen komut isteği", "hidden_files": "Karantinaya alınan dosyalar",
             "decisions_rejected": "Reddedilen yönetim kararı", "device": "Emülatör", "result_recovered": "Kurtarılan yanıt",
             "orphan_terminated": "Sonlandırılan sahipsiz süreç", "acceptance_invalid": "Geçersiz nihai değerlendirme",
             "audit_invalid": "Tamamlanamayan kalite taraması", "no_progress": "İlerlemeyen kalite döngüsü",
             "next_level_failed": "Üretilemeyen sonraki seviye önerisi"}
    issues = [e for e in store.events() if e.get("event") in names]
    out += ["", "## Hatalar ve yeniden denemeler"]
    for e in issues[-40:]:
        detail = e.get("reason") or e.get("paths") or e.get("problems") or e.get("kind") or ""
        out.append(f"- {_local(e['time'])} {names[e['event']]} {e.get('task') or e.get('provider') or ''}: "
                   f"{_cell(detail)[:300]}")
    if not issues:
        out.append("Yok.")
    if st.next_level_status != "NOT_STARTED":
        out += ["", "## Sonraki geliştirme seviyesi (öneri)", "",
                "Onaylı kapsamın dışındadır; yeni bir onay olmadan uygulanmaz.", "", st.next_level_summary]
        if store.next_level_file.exists():
            out.append(f"\nAyrıntılar: {store.next_level_file}")
    return "\n".join(out) + "\n"


def _roadmap(st: RunState, plan: dict) -> str:
    rows = obligations(plan, st) if plan else []
    done = sum(r["status"] in ("REVIEWED", "ALREADY_COMPLETE", "SKIPPED_WITH_EVIDENCE") for r in rows)
    return f"{done}/{len(rows)} yükümlülük karşılandı" if rows else "teknik plan henüz yok"


def _readiness(st: RunState) -> str:
    if st.status == "RELEASE_READY":
        return f"HAZIR — yalnızca `{(st.release_ready_head or '')[:12]}` için; dağıtım izni değildir"
    if not st.final.gates:
        return "değerlendirilmedi"
    return "HAZIR DEĞİL" + (f" ({len(st.final.problems)} engel)" if st.final.problems else " (değerlendirme sürüyor)")


def _final(st: RunState) -> list[str]:
    final = st.final
    if not final.gates:
        return []
    out = ["", "## Yayın kapıları", "",
           f"Kalite döngüsü {final.cycle}, kanıt commit'i `{final.head[:12]}`, plan revizyonu {final.revision}.", "",
           "| Kapı | Kategori | Zorunlu | Sonuç | Ayrıntı |", "|---|---|---|---|---|"]
    out += [f"| {g['id']} | {g['category']} | {'evet' if g['required'] else 'hayır'} | {GATE_TR[g['status']]} | "
            f"{_cell(g['detail']) or ', '.join(g['checks'])} |" for g in final.gates]
    if final.problems:
        out += ["", "Yayına hazır olmayı engelleyenler:"] + [f"- {_cell(p)}" for p in final.problems]
    if final.audit:
        out += ["", f"Geliştirici kalite taraması (iddia, {len(final.audit['findings'])} bulgu): "
                + _cell(final.audit["summary"])]
        out += [f"- [{f['severity']}] {f['id']} {_cell(f['file'])}: {_cell(f['description'])}"
                for f in final.audit["findings"]]
    if final.acceptance:
        out += ["", f"Codex nihai değerlendirmesi: `{final.acceptance['verdict']}` — {_cell(final.acceptance['summary'])}"]
        out += [f"- ölçüt {c['id']}: {c['status']} — {_cell(c['evidence'])} ({', '.join(c['evidence_refs']) or '-'})"
                for c in final.acceptance["criteria"]]
        out += [f"- bulgu {f['id']} [{f['severity']}] {f['resolution']}: {_cell(f['reason'] or f['description'])}"
                + (f" (kanıt: {_cell(', '.join(proof))})" if (proof := [
                    *f.get("evidence_refs", []), *(e["path"] for e in f.get("code_evidence", []))]) else "")
                for f in gates.judged(final.acceptance, st)]
    if len(final.history) > 1:
        out += ["", "Önceki döngüler:"] + [f"- {h['cycle']}: {h['verdict']} @ `{h['head'][:12]}` — {_cell(h['summary'])}"
                                           for h in final.history[:-1]]
    return out


def _revisions(store: RunStore, st: RunState) -> list[str]:
    out = []
    for path in sorted(store.revisions.glob("[0-9]*.json")):
        record = store.read_json(path)
        if record["revision"] <= st.plan_revision:
            out += [f"- revizyon {record['revision']} — {d['type']} `{d['decision_id']}` "
                    f"({', '.join(d['task_ids'] + [t['id'] for t in d['tasks']]) or '-'}): {_cell(d['rationale'])}"
                    for d in record["decisions"]]
    out += [f"- REDDEDİLDİ ({r['op']}, revizyon {r['revision']}): "
            f"{', '.join(d['type'] + ' ' + d['decision_id'] for d in r['decisions'])} — {_cell('; '.join(r['problems']))[:400]}"
            for r in st.rejected_decisions]
    return ["", "## Yönetim kararları", *out] if out else []


def _device(store: RunStore, st: RunState) -> list[str]:
    """Screenshots, newest last; the pictures are embedded for viewers that show them."""
    out = []
    for e in st.evidence[-40:]:
        path = store.evidence / e["file"]
        if path.is_file():
            out.append(f"- {_local(e['at'])} {e['task'] or 'nihai kontrol'} @ `{e['head'][:12]}`: `{path}`")
    if not out:
        return []
    shown = [e for e in st.evidence if (store.evidence / e["file"]).is_file()][-6:]
    return ["", "## Emülatör kanıtları", "", f"{len(st.evidence)} ekran görüntüsü (son {len(out)} tanesi). Bir görüntü, "
            "alındığı anda çalışan koda aittir; commit sonradan değişmiş olabilir.", "", *out, "",
            *(f"![{_cell(e['file'])}]({store.evidence.name}/{e['file']})" for e in shown)]


def write_report(store: RunStore, state: RunState, plan: dict) -> Path:
    atomic_write(store.report_file, build_report(store, state, plan))
    return store.report_file
