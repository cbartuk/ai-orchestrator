# ai-orchestrator

Mevcut bir Git projesini, kendi yol haritasından devam ettirerek gözetimsiz geliştiren yerel denetleyici.

| Rol | Kim | Ne yapar |
|---|---|---|
| Mimar / denetçi | Codex CLI (salt okunur) | Tek seferlik plan, kilometre taşı incelemesi, takılan görev için tek danışma, sonraki seviye önerisi |
| Geliştirici | Claude Code (yalnızca dosya araçları) | Görevleri uygular, test yazar, hataları düzeltir |
| Denetleyici | Python (model token'ı harcamaz) | Sıra, onay, kapsam, test, commit, kota beklemesi, kurtarma, rapor |

Şartname: [orchestrator-plan-v2.md](orchestrator-plan-v2.md)

## Gereksinimler ve kurulum

Linux, Python 3.11+, Git, `bwrap` (bubblewrap), Codex CLI, Claude Code. Python bağımlılığı yoktur.

```bash
cd ~/ai-orchestrator
python3 -m orchestrator --help          # kurulum gerektirmez, bu dizinden çalışır

# İsteğe bağlı: her yerden `ai-orchestrator` komutu
python3 -m venv .venv && .venv/bin/pip install -e .
```

## Önce model kullanmadan deneyin

```bash
python3 -m unittest -q                  # tüm testler (sahte modeller, ağ yok)
python3 -m orchestrator demo            # geçici depoda iki görevlik çevrimdışı çalışma + rapor
python3 -m orchestrator preflight       # sürüm, parametre, oturum ve sandbox kontrolü; model çağrısı yok
```

Testler daha hızlı bitsin diye modüller ayrı terminallerde aynı anda çalıştırılabilir:
`python3 -m unittest -q tests.test_units`, `tests.test_runner`, `tests.test_cli`.

## Abonelik oturumu

```bash
codex login status                      # "Logged in using ChatGPT" görünmeli
claude auth status --text
```

Giriş gerekiyorsa `codex login` ve `claude` kullanın. Model süreçlerine yalnızca izinli ortam değişkenleri
geçer; `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` ve sağlayıcı yönlendirmeleri aktarılmaz. Abonelik oturumu
doğrulanamazsa çalışma başlamaz. Hesabınızdaki ücretli ek kullanım (extra usage / credits) ayarını ayrıca
sağlayıcının sayfasından kontrol edin; denetleyici bunu kapatamaz.

## Gerçek çalıştırmayı etkinleştirme

Gerçek model çağrıları varsayılan olarak **kapalıdır**.

```bash
mkdir -p ~/.config/ai-orchestrator
cp examples/config.toml ~/.config/ai-orchestrator/projem.toml
```

1. `[[verification]]` komutlarını projenize göre yazın. Yalnızca bunlar çalıştırılır; Codex'in önerdiği
   başka komutlar sadece gösterilir.
2. Yeni worktree'de `node_modules`, `.venv` gibi git dışı dosyalar bulunmaz; gerekirse `[[setup]]` ekleyin.
   Araçlarınız ev dizinindeyse (`~/.nvm` gibi) `readonly_paths` içine yazın.
3. `enable_real_adapters = true` yapın.
4. Duman testini çalıştırın. **Her komut bir gerçek çağrı yapar ve kota harcar**; geçici bir depoda dosya
   yazma, dışarı yazma ve `.env` okuma izinlerini sınar:

```bash
python3 -m orchestrator smoke --provider claude --config ~/.config/ai-orchestrator/projem.toml --confirm-real-call
python3 -m orchestrator smoke --provider codex  --config ~/.config/ai-orchestrator/projem.toml --confirm-real-call
```

## Kullanım

```bash
# 1. Mevcut yol haritasından plan üret (1 Codex çağrısı). RUN_ID yazdırılır.
python3 -m orchestrator plan --repo ~/projects/my-project \
  --roadmap ~/projects/my-project/ROADMAP.md \
  --config ~/.config/ai-orchestrator/projem.toml --goal ~/PROJECT_GOAL.md

# 2. İncele ve onayla
python3 -m orchestrator show --run RUN_ID
python3 -m orchestrator approve --run RUN_ID

# 3. İlk sefer gözetimli pilot, sonra tamamı
python3 -m orchestrator run --run RUN_ID --max-tasks 1
python3 -m orchestrator resume --run RUN_ID

# 4. İzle, durdur, sürdür, raporla
python3 -m orchestrator status --run RUN_ID        # --json da var
python3 -m orchestrator stop --run RUN_ID
python3 -m orchestrator resume --run RUN_ID
python3 -m orchestrator report --run RUN_ID
python3 -m orchestrator list

# 5. Yol haritası bitince NEXT_LEVEL.md önerisinden yeni plan (yeniden onay ister)
python3 -m orchestrator next --run RUN_ID
```

Gece çalıştırma: makine açık ve uyanık kalmalıdır.

```bash
tmux new -s orch 'systemd-inhibit --what=idle:sleep python3 -m orchestrator run --run RUN_ID'
# veya arka planda: python3 -m orchestrator run --run RUN_ID --detach
tail -f ~/.local/state/ai-orchestrator/RUN_ID/events.jsonl
```

Yeniden başlatma sonrasında otomatik açılmaz; `resume` ile kaldığı yerden sürer.

`run`/`resume` seçenekleri:

| Seçenek | Anlamı |
|---|---|
| `--max-tasks N`, `--max-minutes N` | Gözetimli pilot sınırı; dolunca duraklar |
| `--retry-now` | Kota beklemesini bir kez atlar (kota erken yenilendiyse) |
| `--retry-blocked` | Engellenen görevleri ve başarısız incelemeleri yeniden dener |
| `--accept-head` | Worktree'de elle attığınız commitleri kabul eder; raporda "incelenmemiş" görünür |

Çıkış kodları: `0` tamam, `2` hata, `3` duraklatıldı, `4` engellendi, `5` insan gerekli.

### Sonucu alma

Her şey `orchestrator/RUN_ID` dalında ve ayrı bir worktree'de kalır. Push ve merge size aittir:

```bash
git -C ~/projects/my-project log --oneline main..orchestrator/RUN_ID
git -C ~/projects/my-project merge orchestrator/RUN_ID
git -C ~/projects/my-project worktree remove ~/.local/share/ai-orchestrator/worktrees/RUN_ID
```

## Nasıl davranır

- **Mevcut projeler:** Codex her yol haritası maddesini kodla karşılaştırır. Tamamlanmış maddeler depoda var
  olan bir dosyayla kanıtlanmak zorundadır ve onlara görev açılamaz. Depo temiz değilse plan reddedilir;
  hiçbir değişikliğiniz stash/reset/commit edilmez.
- **Onay:** Plan, komutlar, sınırlar ve baseline tek hash'e bağlanır; her işlemden önce yeniden denetlenir.
- **Görev:** Claude bitti dese de kapsam denetimi ve gerçek testler geçmeden commit atılmaz. En fazla 3 deneme;
  sonra yarım iş `refs/orchestrator/RUN_ID/...` altında saklanır, Codex'e bir kez danışılır, bağımsız görevler sürer.
- **İnceleme kapısı:** Başka kilometre taşına bağlı görev, o taş Codex'ten PASS almadan başlamaz.
- **Kota:** Yapay çağrı/token sınırı yoktur. Sağlayıcı kotası dolunca durum diske yazılır, bildirilen yenilenme
  saatine kadar beklenir ve aynı işten devam edilir; bu bir deneme sayılmaz. Saat bildirilmezse 30 dk → 6 saat
  artan aralıklarla denenir. Biri beklerken diğeri yalnızca uygun işleri yürütür.
- **Diğer hatalar:** Oturum, faturalama ve tanınmayan hatalar beklenmez; çalışma `HUMAN_REQUIRED` olur. Geçici
  ağ/sunucu hataları sınırlı sayıda yeniden denenir.
- **Kurtarma:** Çökme sonrası Git HEAD ve dosyalar kayıtla karşılaştırılır; uyuşmazsa devam edilmez.

Dosyalar: `~/.local/state/ai-orchestrator/RUN_ID/` (0700) içinde `state.json`, `events.jsonl`,
`approved-plan.json`, `morning-report.md`, `NEXT_LEVEL.md`, `logs/`, `handoffs/`.
Konum `--state-root` veya `AI_ORCHESTRATOR_STATE` ile değişir.

## Güvenlik modeli ve sınırları

**Worktree tek başına güvenlik sınırı değildir.**

- Test ve kurulum komutları `bwrap` içinde çalışır: sistem ve Git verisi salt okunur, `/home`, `/run`, `/tmp`
  gizli, ağ kapalı (`[[setup]] network = true` hariç). Her çalıştırmadan önce yalıtım sınanır.
- Claude; Bash, web ve MCP olmadan, `--restricted` + `dontAsk` ile çalışır. Dosya araçlarının worktree'ye
  sınırlanması **Claude Code'un kendi denetimidir, işletim sistemi sandbox'ı değildir**.
- Codex `--sandbox read-only` ile çalışır: yazamaz, fakat kullanıcınızın okuyabildiği dosyaları okuyabilir.
- Loglardaki gizli bilgiler kalıplarla maskelenir; bu en iyi çabadır, garanti değildir.
- Komut kara listesi yalnızca bariz hataları yakalar; asıl engel sandbox'tır.

Gözetimsiz gece çalıştırması için üretim kimlik bilgisi bulunmayan ayrı bir kullanıcı hesabı veya VM kullanın.

### CLI notları

Codex CLI 0.179.0 ve Claude Code 2.1.357 ile parametreler doğrulandı. `claude --max-turns` resmi belgelerde
vardır ama `--help` çıktısında görünmez; `preflight` bunu geçersiz bir değerle, model çağrısı yapmadan sınar.
Bir sürüm gerekli parametreyi desteklemiyorsa çalışma başlamaz.

## HAYDAR entegrasyonu

Kararlı yüzey `orchestrator.controller.Orchestrator` sınıfıdır; JSON uyumlu veri döndürür:

```python
from pathlib import Path
from orchestrator.controller import Orchestrator
from orchestrator.policy import load_config

orch = Orchestrator()
s = orch.create_plan(Path("~/projects/x"), Path("~/projects/x/ROADMAP.md"), load_config(Path("projem.toml")))
p = orch.preview(s["run_id"])                      # p["text"] insana gösterilir/okunur
orch.approve(s["run_id"], p["plan_hash"], "can")   # yalnızca insan açıkça onayladıysa
orch.start(s["run_id"])                            # arka planda
orch.status(s["run_id"]); orch.events(s["run_id"], after=0)
orch.stop(s["run_id"]); orch.report(s["run_id"])
```

Onayı, kotayı veya politikayı atlayan bir yöntem yoktur; ancak `approve` çağrısının arkasında gerçekten bir
insan olduğunu HAYDAR sağlamalıdır. Yeni bir model eklemek için `adapters/base.py` içindeki `Adapter`
arayüzünü uygulayıp `adapter_factory` ile verin.
