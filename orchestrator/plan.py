"""Semantic validation of the architect's plan and the hash-bound approval bundle."""
from __future__ import annotations

import copy
import re

from .gitops import Git
from .policy import GATE_CATEGORIES, HUMAN_ONLY, Config, is_safe_relative, path_violation, within_envelope
from .state import RunState, canonical_hash

QUALITY_ROW = "Q"


def normalise(plan: dict) -> dict:
    """Controller-owned additions: stable obligation ids and the record of dynamic changes."""
    plan = copy.deepcopy(plan)
    for number, row in enumerate(plan["roadmap_trace"], 1):
        row.setdefault("id", f"R{number}")
    plan.setdefault("cancelled", [])
    plan.setdefault("priority", [])
    return plan


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def untraced_lines(roadmap: str, plan: dict) -> list[str]:
    """Roadmap entries that no obligation quotes. Text comparison only finds omissions; whether an
    obligation is understood correctly stays a review question."""
    boxes = re.findall(r"^\s*(?:[-*+]|\d+[.)])\s+\[[ xX~-]\]\s+(.+)$", roadmap, re.M)
    lines = boxes or re.findall(r"^(?:[-*+]|\d+[.)])\s+(.+)$", roadmap, re.M)
    items = [_words(r["item"]) for r in plan["roadmap_trace"]]
    return [line.strip() for line in lines if (w := _words(line)) and not any(w in i or i and i in w for i in items)]


def plan_problems(plan: dict, config: Config, git: Git, baseline: str, check_evidence: bool = True) -> list[str]:
    """Everything the JSON schema cannot express. Empty list = acceptable."""
    out: list[str] = []
    tasks = {t["id"]: t for t in plan["tasks"]}
    if len(tasks) != len(plan["tasks"]):
        out.append("task ids are not unique")
    owner: dict[str, str] = {}
    milestone_ids = [m["id"] for m in plan["milestones"]]
    if len(set(milestone_ids)) != len(milestone_ids):
        out.append("milestone ids are not unique")
    for milestone in plan["milestones"]:
        if not milestone["task_ids"]:
            out.append(f"milestone {milestone['id']} has no tasks")
        for tid in milestone["task_ids"]:
            if tid not in tasks:
                out.append(f"milestone {milestone['id']} references unknown task {tid}")
            elif tid in owner:
                out.append(f"task {tid} belongs to more than one milestone")
            owner[tid] = milestone["id"]
    commands = {c.id for c in config.verification}
    for tid, task in tasks.items():
        if tid not in owner:
            out.append(f"task {tid} belongs to no milestone")
        for dep in task["dependencies"]:
            if dep not in tasks or dep == tid:
                out.append(f"task {tid} has invalid dependency {dep}")
        if not task["allowed_paths"]:
            out.append(f"task {tid} has no allowed_paths")
        out += [f"task {tid} has unsafe path {p!r}" for p in task["allowed_paths"]
                if not is_safe_relative(p)]
        out += [f"task {tid}: path {p!r} is not inside the approved area {config.allowed_paths}"
                for p in task["allowed_paths"] if is_safe_relative(p) and not within_envelope(p, config.allowed_paths)]
        out += [f"task {tid}: path {p!r} is protected ({reason})" for p in task["allowed_paths"]
                if is_safe_relative(p) and not any(c in p for c in "*?")
                and (reason := path_violation(p, ["**"], config)) and "zarf" not in reason]
        if not task["acceptance_criteria"]:
            out.append(f"task {tid} has no acceptance_criteria")
        if not task["verification_ids"]:
            out.append(f"task {tid} has no verification_ids")
        out += [f"task {tid} uses unapproved verification id {v!r}"
                for v in task["verification_ids"] if v not in commands]
    if not out:
        if _cyclic({t: d["dependencies"] for t, d in tasks.items()}):
            out.append("task dependencies contain a cycle")
        # Review gates make a whole milestone wait, so milestones must be acyclic as well.
        links: dict[str, list[str]] = {m: [] for m in milestone_ids}
        for tid, task in tasks.items():
            links[owner[tid]] += [owner[d] for d in task["dependencies"] if owner[d] != owner[tid]]
        if _cyclic(links):
            out.append("milestones depend on each other in a cycle")
    if not plan["roadmap_trace"]:
        out.append("roadmap_trace is empty")
    traced: set[str] = set()
    for row in plan["roadmap_trace"]:
        name = row["item"][:80]
        traced.update(row["task_ids"])
        out += [f"roadmap item {name!r} references unknown task {t}" for t in row["task_ids"] if t not in tasks]
        if row["status"] == "DONE":
            if row["task_ids"]:
                out.append(f"roadmap item {name!r} is DONE and must not have tasks")
            if not row["evidence_paths"]:
                out.append(f"roadmap item {name!r} is DONE without evidence_paths")
            out += [f"roadmap item {name!r}: evidence path {p!r} does not exist in the baseline"
                    for p in row["evidence_paths"] if check_evidence
                    if not is_safe_relative(p) or not git.exists(baseline, p)]
        elif row["status"] in ("PARTIAL", "NOT_STARTED") and not row["task_ids"]:
            out.append(f"roadmap item {name!r} is {row['status']} but has no task")
    out += [f"task {t} is not traced to any roadmap item" for t in tasks if t not in traced]
    return out


def _cyclic(graph: dict[str, list[str]]) -> bool:
    remaining = {k: set(v) for k, v in graph.items()}
    while remaining:
        free = [k for k, deps in remaining.items() if not deps & remaining.keys()]
        if not free:
            return True
        for key in free:
            del remaining[key]
    return False


def make_bundle(state: RunState, plan: dict, config: Config) -> dict:
    """Everything the human approves: plan, exact commands, limits and what they apply to."""
    return {"run_id": state.run_id, "repo": state.repo, "worktree": state.worktree,
            "branch": state.branch, "baseline_commit": state.baseline_commit,
            "roadmap_sha256": state.roadmap_sha256, "goal": state.goal,
            "config": config.to_dict(), "plan": plan,
            **({"takeover": state.takeover} if state.takeover else {})}


def bundle_hash(bundle: dict) -> str:
    return canonical_hash(bundle)


def envelope_lines(bundle: dict) -> list[str]:
    """What the operator authorises. The technical plan may change inside it, the envelope may not."""
    config = Config.from_dict(bundle["config"])
    lines = ["YETKİ ZARFI (yalnızca sizin yeni bir onayınızla değişir; Codex teknik planı yalnızca bunun içinde değiştirebilir)",
             f"  Yol haritası SHA-256: {bundle['roadmap_sha256']}",
             f"  Ürün hedefi: {bundle['goal'].strip()[:500] or '(verilmedi: yalnızca yol haritası)'}"]
    lines += [f"  Kabul ölçütü P{n}: {c}" for n, c in enumerate(config.product_acceptance, 1)]
    lines += [f"  Kapsam dışı: {c}" for c in config.out_of_scope]
    lines += [f"  Değiştirilebilir yollar: {', '.join(config.allowed_paths)}",
              f"  Ek korunan yollar: {', '.join(config.protected_paths) or '-'} (ayrıca .git, AGENTS.md, CLAUDE.md, "
              "CI ve gizli dosyalar her zaman korunur)",
              f"  Özerk risk sınırı: {config.autonomous_risk} | dinamik planlama: "
              f"{'açık' if config.dynamic_planning else 'kapalı'}",
              f"  Bağımlılık değişikliği: {'izinli' if config.allow_dependency_changes else 'yasak'} | sınırsız ağ: "
              f"{', '.join(c.id for c in config.setup if c.network) or 'yok'} | kayıt defterleri: "
              f"{', '.join(config.allowed_registries) or 'paket yöneticisi varsayılanı'}",
              f"  Model süreçleri: agent_isolation={config.agent_isolation} | test sandbox'ı: {config.sandbox_mode}",
              "  Ürün ve teknik kararlar: " + ("Codex'e devredildi (mevcut vizyon içinde)"
                                               if config.product_authority == "delegated" else "operatörde"),
              "  Yalnızca insanın yapabileceği işler: " + "; ".join(
                  v for k, v in HUMAN_ONLY.items() if k not in config.delegated_requires)]
    lines += [f"  Yerel servis {s.id}: {s.address}" + (f", yalnızca {s.postgres_database} veritabanı"
                                                       if s.postgres_database else "") for s in config.service]
    lines += [f"  Servis {s.id}: her kullanımdan önce denetleyici şu sabit komutla yedek alır: {s.backup}"
              for s in config.service if s.backup]
    lines += [f"  Dar ağ izni {c.id}: " + ", ".join([*c.hosts, *(f"servis {s}" for s in c.services)])
              for c in config.setup + config.verification + config.profile if c.hosts or c.services]
    if config.web_domains or config.codex_web_search != "disabled" or config.claude_web_search:
        lines.append(f"  Belge araştırması: Claude WebFetch {', '.join(config.web_domains) or 'kapalı'} | Codex web "
                     f"araması: {config.codex_web_search} | Claude WebSearch: {'açık' if config.claude_web_search else 'kapalı'}")
    if config.asset_hosts:
        lines.append(f"  Ücretsiz asset indirme: {', '.join(config.asset_hosts)} → {', '.join(config.asset_paths)} "
                     "(lisans sayfası denetlenir, köken kaydı yazılır)")
    if config.image_paths:
        lines.append("  Codex görselleri: yalnızca abonelikteki yerleşik araç; denetleyici PNG dosyalarını çözüp doğrular, "
                     f"image-import ile hedef: {', '.join(config.image_paths)}")
    if config.android_serial:
        lines.append(f"  Android: yalnızca {config.android_serial} üzerinde {config.android_package}; adb kabuğu modellere "
                     "verilmez, denetleyici sabit eylemler çalıştırır")
    for command in config.profile:
        lines.append(f"  Komut profili {command.id}: {command.argv} parametreler={command.params}" + (
            f" yalnızca commit edilmiş kodla: {', '.join(command.committed)}" if command.committed else ""))
    if config.gate:
        lines.append("  Yayın kapıları:")
        for gate in config.gate:
            what = f"UYGULANMAZ: {gate.not_applicable}" if gate.not_applicable else \
                f"{gate.checks} → çıkış kodu {gate.expected_exit_code}" + (
                    f", {gate.metric!r} [{gate.minimum if gate.minimum is not None else '-∞'}, "
                    f"{gate.maximum if gate.maximum is not None else '∞'}]" if gate.metric else "")
            lines.append(f"    {gate.id} ({gate.category}, {'zorunlu' if gate.required else 'isteğe bağlı'}): {what}")
    missing = config.missing_gates()
    if missing and len(missing) < len(GATE_CATEGORIES):
        lines.append(f"  TANIMSIZ kapı kategorileri (yayına hazır sayılmayı engeller): {', '.join(missing)}")
    elif missing:
        lines.append("  Yayın kapısı tanımlı değil: çalışma en fazla ROADMAP_COMPLETE olur, RELEASE_READY olamaz.")
    return lines


def takeover_preview(bundle: dict) -> str:
    t = bundle["takeover"]
    lines = [f"DEVRALMA ÖNİZLEMESİ — {bundle['run_id']}", f"Asıl depo (dokunulmaz): {bundle['repo']}",
             f"Çalışma worktree'si: {bundle['worktree']}  (dal: {bundle['branch']})",
             f"Baseline: {bundle['baseline_commit']}", "", "Oturumlar:"]
    for name, s in t["sessions"].items():
        lines.append(f"  {name}: " + (f"{s['id']} (devralınacak; önceki dizin {s['original_cwd']})" if s["id"]
                                      else "YENİ oturum açılacak (açıkça istendi; önceki konuşma bağlamı yok)"))
    lines += ["", "Kaynaklar (içerikleri çalışma dizinine kopyalandı, özgün dosyalar değişmez):",
              f"  yol haritası: {t['roadmap']}"]
    lines += [f"  {d['kind']}: {d['path']} (sha256 {d['sha256'][:12]})" for d in t["documents"]]
    lines += ["", "Belgelerde açık görünen kararlar (metin taraması, kesin değildir):"]
    lines += [f"  - {q}" for q in t["unresolved"]] or ["  bulunamadı"]
    lines += ["", *envelope_lines(bundle), "",
              "Onaydan sonra Codex, mevcut oturumunda yol haritasını kodla uzlaştırıp ilk teknik planı çıkarır. "
              "Zarf içindeki sonraki plan değişiklikleri yeniden onay istemez; ürün kapsamını değiştiren her "
              "çelişki size sorulur."]
    return "\n".join(lines)


def preview(bundle: dict, baseline_checks: list[dict]) -> str:
    if bundle.get("takeover"):
        return takeover_preview(bundle)
    plan, config = bundle["plan"], bundle["config"]
    mark = {"DONE": "✔ tamam", "PARTIAL": "◐ kısmi", "NOT_STARTED": "○ başlanmadı", "BLOCKED": "✖ engelli"}
    lines = [f"PLAN ÖNİZLEME — {bundle['run_id']}", f"Depo: {bundle['repo']}",
             f"Worktree: {bundle['worktree']}  (dal: {bundle['branch']})",
             f"Baseline: {bundle['baseline_commit']}", "", plan["summary"], "", "Yol haritası eşlemesi:"]
    for row in plan["roadmap_trace"]:
        refs = ", ".join(row["task_ids"] or row["evidence_paths"])
        lines.append(f"  [{mark[row['status']]}] {row['item']}  ({refs or '-'}) — {row['evidence']}")
    tasks = {t["id"]: t for t in plan["tasks"]}
    for milestone in plan["milestones"]:
        lines += ["", f"Kilometre taşı {milestone['id']}: {milestone['title']}"]
        for tid in milestone["task_ids"]:
            t = tasks[tid]
            lines += [f"  {tid} [{t['risk']}] {t['title']}",
                      f"      bağımlılık: {', '.join(t['dependencies']) or '-'} | kapsam: "
                      f"{', '.join(t['allowed_paths'])} | doğrulama: {', '.join(t['verification_ids'])}"]
            lines += [f"      • {c}" for c in t["acceptance_criteria"]]
            lines += [f"      ! {r}" for r in t["risk_flags"]]
    lines += ["", "Çalıştırılacak komutlar (yalnızca bunlar):"]
    for section in ("setup", "verification"):
        for c in config[section]:
            extra = (" [ağ açık]" if c["network"] else "") + (" [her görevde]" if c["always"] else "")
            lines.append(f"  {c['id']}: {c['argv']} (cwd={c['cwd']}){extra}")
    if baseline_checks:
        lines += ["", "Baseline kontrolleri:"]
        lines += [f"  {c['id']}: çıkış kodu {c['returncode']}" for c in baseline_checks]
    for title, key in (("Codex'in önerdiği (ÇALIŞTIRILMAYACAK) komutlar", "proposed_commands"),
                       ("Açık sorular", "open_questions"), ("Kapsam çelişkileri", "scope_conflicts")):
        if plan.get(key):
            lines += ["", f"{title}:"] + [f"  - {item}" for item in plan[key]]
    lines += ["", f"Sandbox: {config['sandbox_mode']} | bağımlılık değişikliği: "
              f"{'izinli' if config['allow_dependency_changes'] else 'yasak'} | push/deploy: yasak",
              "", *envelope_lines(bundle)]
    return "\n".join(lines)
