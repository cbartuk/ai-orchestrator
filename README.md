# ai-orchestrator

Mevcut bir projenin Codex ve Claude Code oturumlarını devralıp, aralarındaki elle mesaj taşımayı otomatikleştiren
yerel denetleyici. Projeyi kendi yol haritasından, üzerinde anlaşılmış yayın kapılarına kadar götürür.

| Rol | Kim | Ne yapar |
|---|---|---|
| Teknik yönetici / denetçi | Codex CLI (salt okunur) | Mutabakat, teknik kararlar, kilometre taşı incelemesi, nihai kabul |
| Geliştirici | Claude Code (yalnızca dosya araçları) | Görevleri uygular, test yazar, hataları düzeltir, kalite taraması yapar |
| Operasyon yöneticisi | Python (model token'ı harcamaz) | Yetki, sıra, komutlar, test, commit, kota beklemesi, kurtarma, rapor |

Şartname: [orchestrator-plan-v3.md](orchestrator-plan-v3.md) (V2: [orchestrator-plan-v2.md](orchestrator-plan-v2.md))

> **Olgunluk:** Bütün akış sahte modellerle, CLI sınırları ise kurulu CLI'larla yerel sahte API üzerinden sınandı.
> Gerçek hesapla oturum devralma ve gözetimsiz çalışma **henüz kanıtlanmadı**. Aşağıdaki sırayı atlamayın.

## Kurulum

Linux, Python 3.11+, Git, `bwrap` (bubblewrap), Codex CLI, Claude Code. Python bağımlılığı yoktur.

```bash
cd ~/ai-orchestrator
python3 -m orchestrator --help          # kurulum gerektirmez, bu dizinden çalışır

# İsteğe bağlı: her yerden `ai-orchestrator` komutu
python3 -m venv .venv && .venv/bin/pip install -e .
```

Sistem genelinde hiçbir ayar değiştirilmez ve açılışta otomatik başlayan bir servis kurulmaz.

## 1. Model kullanmadan doğrulayın

Bu bölümdeki komutlar model çağırmaz ve kota harcamaz.

```bash
python3 -m unittest -q                  # tüm testler
python3 -m orchestrator demo            # yol haritasından plana, geliştirmeye ve incelemeye çevrimdışı deneme
python3 -m orchestrator demo --takeover # devralma, dinamik görev, kapı hatası, onarım ve nihai kabul
python3 -m orchestrator preflight       # sürüm, parametre, oturum açma ve sandbox kontrolü
python3 -m orchestrator verify-isolation # kurulu CLI'ların yalıtımı ve oturum sürdürmesi (yerel sahte API)
```

Testler daha çabuk bitsin diye modüller ayrı terminallerde aynı anda çalıştırılabilir: `tests.test_units`,
`tests.test_runner`, `tests.test_cli`, `tests.test_takeover`, `tests.test_management`, `tests.test_boundaries`,
`tests.test_autonomy`, `tests.test_hardening`, `tests.test_capabilities`, `tests.test_docs`.

`verify-isolation` ve `smoke` kayıtları, CLI sürümüne ve **güvenlikle ilgili etkin yapılandırmanın parmak izine**
bağlıdır: izinler, erişilebilir yollar ve gerçek hedefleri, sandbox politikası, komut profilleri, CLI'ların konumu ve
denetleyicinin ürettiği izin parametreleri. Bunlardan biri değişince eski kayıt geçersiz sayılır ve komutlar yeniden
gerekir. Süre, deneme sayısı, model adı ve ürün ölçütü gibi ayarlar parmak izini etkilemez. `agent_isolation = "strict"`
iken geçerli `verify-isolation` kaydı olmadan gerçek çalışma ve duman testi başlamaz.

## 2. Hesap ve ücret ayarları

```bash
codex login status                      # "Logged in using ChatGPT" görünmeli
claude auth status --text
```

- Model süreçlerine yalnızca izinli ortam değişkenleri geçer; `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` ve sağlayıcı
  yönlendirmeleri aktarılmaz. Abonelik oturumu doğrulanamazsa çalışma başlamaz.
- **Ücretli ek kullanımı (extra usage / credits) iki sağlayıcının hesap sayfasından siz kapatın.** Denetleyici bunu
  göremez ve kapatamaz; bu yüzden `--confirm-no-overage` onayını ister.
- Claude ücretli kullanıma geçtiğini bildirirse sonuç saklanır ve çalışma durur (`on_overage = "stop"`). Bu bilgi
  ancak çağrıdan **sonra** gelir: o tek çağrının ücreti oluşmuş olabilir.

## 3. Yapılandırma

```bash
mkdir -p ~/.config/ai-orchestrator
cp examples/config.toml ~/.config/ai-orchestrator/projem.toml
```

1. `[[verification]]`: projenizin gerçek test, lint, tür denetimi ve derleme komutları.
2. `[[setup]]`: yeni worktree'de `node_modules`, `.venv` bulunmaz. Kurulum yalnızca burada, kilit dosyasına bağlı
   olarak (`npm ci`, `yarn install --immutable`) ve gerekiyorsa `network = true` ile yapılır.
3. `[[profile]]`: Claude'un geliştirirken isteyebileceği ek komutlar. Kabuk yoktur; Claude yalnızca türü belli
   parametreleri doldurur.
4. `[[gate]]`: dokuz yayın kategorisinin her biri için ya kontrol ya da `not_applicable` gerekçesi.
5. `product_acceptance`, `out_of_scope`, `allowed_paths`, `autonomous_risk`: Codex'in tek başına karar
   verebileceği alanın sınırları. `product_authority = "delegated"` bu alandaki ürün ve teknik kararları ona bırakır.
6. Araçlarınız ev dizinindeyse (`~/.nvm` gibi) `readonly_paths` içine yazın. Sonra `enable_real_adapters = true` yapın.

```bash
python3 -m orchestrator preflight --config ~/.config/ai-orchestrator/projem.toml
python3 -m orchestrator verify-isolation --config ~/.config/ai-orchestrator/projem.toml
```

## 4. Gerçek duman testi (kota harcar)

Geçici bir depoda, geçici bir oturumla çalışır; projelerinize ve oturumlarınıza dokunmaz. **Her komut iki gerçek çağrı
yapar:** oturumu bir dizinde açar, worktree'den sürdürür; belleğin, kimliğin ve izin sınırlarının korunduğuna bakar.
Web araması, `web_domains` veya `image_paths` açıksa üçüncü bir çağrı bu araçları dener. Çalışıp çalışmadıkları
`capabilities` altında bildirilir ve sonucu etkilemez; onaysız sitenin kapalı kalması ise zorunlu bir kontroldür.
Çağrıların hepsi yalnızca bu geçici depoyu gören yalıtımla başlar. Önce aynı yapılandırmayla
`verify-isolation` geçmiş olmalıdır; `agent_isolation = "none"` ile veya yalıtım kurulamazsa çağrı yapılmadan durur.

```bash
python3 -m orchestrator smoke --provider claude --config ~/.config/ai-orchestrator/projem.toml --confirm-real-call
python3 -m orchestrator smoke --provider codex --config ~/.config/ai-orchestrator/projem.toml --confirm-real-call
```

İkisi de geçmeden `--max-tasks` sınırı olmayan (gözetimsiz) çalışma reddedilir. Yalıtımın kapsamadığı noktalar sonuçta
`limits` alanında ve aşağıdaki "Güvenlik modeli ve sınırları" bölümünde yazar. Deneme oturumu, sağlayıcının oturum
listesinde kalır.

## 5. Mevcut oturumları devralma

```bash
# Oturumları listele. Salt okunur; mesaj içeriği okunmaz.
python3 -m orchestrator sessions --repo ~/projects/my-project

# Önizleme hazırla. Model çağrılmaz, henüz hiçbir oturum devralınmaz. RUN_ID yazdırılır.
python3 -m orchestrator import --repo ~/projects/my-project \
  --roadmap ~/projects/my-project/ROADMAP.md \
  --config ~/.config/ai-orchestrator/projem.toml \
  --codex-session CODEX_OTURUM_ID --claude-session CLAUDE_OTURUM_ID \
  --goal ~/PROJECT_GOAL.md \
  --existing-plan ~/projects/my-project/PLAN.md --decisions ~/projects/my-project/DECISIONS.md
```

- En yeni oturum asla kendiliğinden seçilmez; kimliği siz verirsiniz. Devralmak istemediğiniz taraf için
  `--new-codex-session` veya `--new-claude-session` yazın.
- Oturum deponun başka bir dizininde açıldıysa `--codex-cwd DIR` / `--claude-cwd DIR` ekleyin.
- `--existing-plan` ve `--decisions` yinelenebilir. `--goal`, `--existing-plan`, `--decisions` isteğe bağlıdır.
- Depo temiz değilse devralma reddedilir; hiçbir değişikliğiniz stash, reset veya commit edilmez.

```bash
python3 -m orchestrator show --run RUN_ID
# ŞİMDİ bu projenin etkileşimli Codex ve Claude terminallerini kapatın, sonra yetkiyi onaylayın:
python3 -m orchestrator approve --run RUN_ID
```

`approve` sınırları gösterir ve yazılı onay ister. Etkileşimsiz ortamda aynı onay açıkça verilmelidir:

```bash
python3 -m orchestrator approve --run RUN_ID --hash PLAN_HASH --confirm-sessions-closed --confirm-no-overage
```

**Terminaller neden kapalı kalmalı?** Aynı konuşmaya iki süreç yazarsa geçmiş çatallanır veya bozulur. Denetleyicinin
kilidi yalnızca kendi çalışmaları arasında geçerlidir; Codex ve Claude'un etkileşimli CLI'ları bu kilidi **tanımaz**.

## 6. Gözetimli pilot: tek görev

```bash
python3 -m orchestrator run --run RUN_ID --max-tasks 1
python3 -m orchestrator report --run RUN_ID
python3 -m orchestrator decisions --run RUN_ID
```

İlk çağrıda Codex, eski konuşmasıyla mevcut kodu ve planı uzlaştırır; biten işler yeniden planlanmaz. Çelişki veya
belirsizlik varsa çalışma `HUMAN_REQUIRED` olur ve sorular yazdırılır:

```bash
python3 -m orchestrator answer --run RUN_ID --text "Ödeme bu sürümde yok; parola sıfırlama var."
python3 -m orchestrator resume --run RUN_ID --max-tasks 1
```

Raporda iki oturumun da "süreklilik görüldü" olduğunu ve commit'in beklediğiniz gibi olduğunu kontrol edin.

## 7. Gözetimsiz çalışma

Makine açık ve uyanık kalmalıdır. Üretim kimlik bilgisi bulunmayan ayrı bir kullanıcı hesabı veya VM kullanın.

```bash
tmux new -s orch 'systemd-inhibit --what=idle:sleep python3 -m orchestrator run --run RUN_ID'
# veya tmux olmadan arka planda:
python3 -m orchestrator run --run RUN_ID --detach
```

```bash
python3 -m orchestrator status --run RUN_ID          # --json da var
python3 -m orchestrator log --run RUN_ID --lines 40
python3 -m orchestrator report --run RUN_ID
python3 -m orchestrator stop --run RUN_ID            # güvenli duraklatma
python3 -m orchestrator resume --run RUN_ID          # kaldığı yerden
python3 -m orchestrator list
```

`run` / `resume` seçenekleri:

| Seçenek | Anlamı |
|---|---|
| `--max-tasks N` | Gözetimli pilot: en fazla N görev, sonra duraklar |
| `--max-minutes N` | Süre sınırı; tek başına çalışmayı gözetimli saymaz |
| `--detach` | Arka planda çalıştırır (gözetimsiz sayılır) |
| `--retry-now` | Kota beklemesini bir kez atlar (kota erken yenilendiyse) |
| `--retry-blocked` | Engellenen görevleri ve başarısız incelemeleri yeniden dener |
| `--accept-head` | Worktree'de elle attığınız commitleri kabul eder; ilgili incelemeler ve hazırlık durumu sıfırlanır |
| `--retry-next-level` | Üretilemeyen sonraki seviye önerisini yeniden ister |
| `--terminate-orphan` | Çöken denetleyiciden kalan, kimliği doğrulanmış model sürecini sonlandırır |

Çıkış kodları: `0` tamam, `2` hata, `3` duraklatıldı, `4` engellendi, `5` insan gerekli.

### Süren bir çalışmanın yetkilerini değiştirme

Yapılandırma dosyasını düzenlemek süren çalışmayı etkilemez. Yeni yetkiler yeni bir **zarf sürümü** olarak onaylanır;
dal, worktree, commit'ler, oturumlar, görev geçmişi ve kota kayıtları aynen kalır:

```bash
python3 -m orchestrator verify-isolation --config ~/.config/ai-orchestrator/projem-v2.toml
python3 -m orchestrator amend --run RUN_ID --config ~/.config/ai-orchestrator/projem-v2.toml --reason "test veritabanı"
python3 -m orchestrator show --run RUN_ID      # eskisiyle farkı ve yeni yetkileri gösterir
python3 -m orchestrator approve --run RUN_ID
python3 -m orchestrator resume --run RUN_ID --detach
```

`amend` yalnızca öneridir; onaya kadar hiçbir şey değişmez. Onay gösterilen sürümün hash'ine bağlıdır ve her sürüm bir
öncekinin hash'ini taşır. Doğrulama komutları değiştiyse bitmiş görevler kodları korunarak **yeniden doğrulanır**; eski
sonuç yeni kontrolün kanıtı sayılmaz. Güvenlik ayarı değiştiyse `verify-isolation` ve `smoke` yinelenmelidir.

### Bilgisayar yeniden başlarsa veya süreç çökerse

Kendiliğinden yeniden açılmaz. `resume` yeterlidir: alınmış ama uygulanmamış yanıtlar diskten okunur (yeniden
sorulmaz), yarım dosyalar korunur, commit'ler iki kez atılmaz. Git HEAD kayıtla uyuşmazsa durur ve nedenini yazar.
Eski model süreci hâlâ yaşıyorsa:

```bash
python3 -m orchestrator resume --run RUN_ID --terminate-orphan
```

## 8. Oturumları geri alma

```bash
python3 -m orchestrator release --run RUN_ID
# Artık asıl proje dizininden `codex resume ID` / `claude --resume ID` ile açabilirsiniz (kimlikler `status` çıktısında).
# Geri vermek için terminalleri kapatın:
python3 -m orchestrator reclaim --run RUN_ID --confirm-sessions-closed
```

Oturum bozulduysa veya bağlam dolduysa yerine yenisi **yalnızca sizin onayınızla** geçer; eskisi silinmez:

```bash
python3 -m orchestrator rollover --run RUN_ID --provider claude --mode handoff --reason "Bağlam doldu"
```

`fork` konuşmanın kopyasıyla, `handoff` proje defterinden yeni bir konuşmayla sürer.

## 9. Sonucu alma

Her şey `orchestrator/RUN_ID` dalında ve ayrı bir worktree'de kalır. Push, birleştirme ve dağıtım size aittir:

```bash
git -C ~/projects/my-project log --oneline main..orchestrator/RUN_ID
git -C ~/projects/my-project diff main...orchestrator/RUN_ID
git -C ~/projects/my-project merge orchestrator/RUN_ID
git -C ~/projects/my-project worktree remove ~/.local/share/ai-orchestrator/worktrees/RUN_ID
```

| Durum | Anlamı |
|---|---|
| `ROADMAP_COMPLETE` | Bütün görevler doğrulandı ve incelendi. **Yayın kapıları geçti demek değildir** |
| `RELEASE_READY` | Ayrıca bütün zorunlu kapılar son commit'te geçti ve Codex her ölçütü kanıtla kabul etti. Dağıtım izni değildir |

Kritik ve yüksek bulgular açıklamayla kapatılamaz; denetleyici kanıtı kendisi denetler. `RESOLVED` için bulgudan sonra
atılmış, bulgunun dosyasını değiştiren bir commit ve son commit'te geçen bir kapı; `NOT_A_DEFECT` için geçen bir kapı ve
bulgunun dosyasından birebir kod alıntısı gerekir. Denetleyici alıntının var olduğunu kanıtlar, yorumunun doğruluğunu
kanıtlayamaz: kapatılan bulgular kanıtlarıyla raporda listelenir, birleştirmeden önce bakın.

`status`, `list` ve `report` tamamlanmış bir çalışmayı her seferinde yeniden denetler. Yeni commit, commit edilmemiş veya
Git'in yok saydığı beklenmeyen/değişmiş/silinmiş dosya, başka dal ya da değişmiş onay kaydı varsa eski sonuç geçerli
gösterilmez. İzin verilen üretilmiş dizinlerin (`allowed_generated`, örn. `node_modules`) içeriği izlenmez.

Sonraki seviye önerisi `NEXT_LEVEL.md` dosyasına yazılır ve yeni onay olmadan uygulanmaz:

```bash
python3 -m orchestrator next --run RUN_ID --confirm-no-overage
```

## Devralmadan, yol haritasından başlama

Sürdürülecek oturum yoksa Codex tek çağrıyla plan üretir, siz planı onaylarsınız. Bu akış `ROADMAP_COMPLETE` ile biter:

```bash
python3 -m orchestrator plan --repo ~/projects/my-project \
  --roadmap ~/projects/my-project/ROADMAP.md \
  --config ~/.config/ai-orchestrator/projem.toml --goal ~/PROJECT_GOAL.md --confirm-no-overage
python3 -m orchestrator show --run RUN_ID
python3 -m orchestrator approve --run RUN_ID
python3 -m orchestrator run --run RUN_ID --max-tasks 1
```

## Nasıl davranır

- **Yetki:** Onayladığınız amaç, yollar, komutlar, kapılar ve sınırlar tek hash'e bağlanır ve değişmez. Codex bunun
  içinde görev ekleyebilir, bölebilir, sıralayabilir; her değişiklik gerekçesiyle ayrı bir plan revizyonu olur.
  Yeni ürün özelliği, ücretli servis, gerçek kimlik bilgisi, yıkıcı işlem, üretim ve push kararları her zaman size
  sorulur; ağ, izin ve yeni bağımlılık da, `delegated_requires` ile Codex'e bırakmadıysanız. Yetki devri zarfı
  genişletmez: yalnızca zarfta tanımlı komut, servis ve siteler kullanılabilir.
- **Danışma:** Codex bir kararda Claude'un görüşünü isteyebilir (`CONSULT`). Claude salt okunur yanıtlar; kararı Codex
  verir ve gerekçesiyle kaydeder.
- **Görev:** Claude bitti dese de kapsam denetimi ve gerçek testler geçmeden commit atılmaz. En fazla 3 deneme; sonra
  yarım iş `refs/orchestrator/RUN_ID/...` altında saklanır, Codex'e bir kez danışılır, bağımsız görevler sürer. Görev
  yeniden açılınca saklanan iş yeni commit'lerin üzerine birleştirilir; çakışırsa uygulanmaz, Claude'a yeri gösterilir.
- **Eksik kanıt:** Kodu biten ama kanıtı eksik görev `BLOCKED` ile bekletilebilir. Engel kalkınca yeniden yazılmaz,
  yalnızca yeniden doğrulanır ve incelenir.
- **İnceleme kapısı:** Başka kilometre taşına bağlı görev, o taş Codex'ten PASS almadan başlamaz.
- **Kota:** Yapay çağrı/token sınırı yoktur. 5 saatlik veya haftalık kota dolunca durum diske yazılır, bildirilen
  yenilenme saatinden sonra aynı oturum ve aynı işle sürülür; bu bir deneme sayılmaz. Saat bildirilmezse 30 dk → 6 saat
  artan aralıklarla denenir. Aynı hesabı kullanan çalışmalar beklemeyi paylaşır ve tek deneme yapar.
- **Diğer hatalar:** Oturum açma, faturalama ve tanınmayan hatalar beklenmez; çalışma `HUMAN_REQUIRED` olur. Geçici
  ağ/sunucu hataları sınırlı sayıda yeniden denenir.
- **Nihai döngü:** Kapılar → Claude kalite taraması → Codex kabulü → gerekiyorsa onarım. Döngü sayısı sınırlıdır;
  aynı hata yinelenirse durur ve size bırakır.

Dosyalar: `~/.local/state/ai-orchestrator/RUN_ID/` (0700) içinde `state.json`, `events.jsonl`, `approved-plan.json`,
`plan-revisions/`, `envelopes/`, `evidence/` (ekran görüntüleri), `generated-images/`, `service-backups/`, `ledger.json`, `morning-report.md`, `NEXT_LEVEL.md`, `logs/`, `handoffs/`, `quarantine/`. Konum
`--state-root` veya `AI_ORCHESTRATOR_STATE` ile değişir; oturum sahipliği ve kota paylaşımı için **bütün çalışmalar
aynı konumu kullanmalıdır**. V2 çalışmaları ilk yazmada yükseltilir, eski durum `state.v1.json` olarak kalır.

## Güvenlik modeli ve sınırları

**Worktree tek başına güvenlik sınırı değildir.**

- Test ve kurulum komutları `bwrap` içinde çalışır: sistem ve Git verisi salt okunur, `/home`, `/run`, `/tmp` gizli, ağ
  kapalı (`[[setup]] network = true` hariç). Her çalıştırmadan önce yalıtım sınanır.
- `services` ve `hosts` ağı açmaz: komut yalnızca denetleyicideki bir geçide bağlanır. Geçit tanımlı `127.0.0.1`
  portlarını ve tanımlı adların 443 portunu açar; yerel ağ adresine çözülen adları, düz HTTP'yi ve başka veritabanı
  adlarını reddeder. İçeriği denetlemez: izinli bir siteye veri gönderilebilir. Veritabanı filtresi bağlantı anındadır;
  yetkili bir rol bağlandıktan sonra sunucuda başka işler yapabilir. Yalnızca geliştirme sunucusu tanımlayın.
- Android işlemleri sabit listedir (`device-install`, `device-screenshot`, `device-tap`, `device-location` …) ve yalnızca
  tanımlı emülatör ile uygulama için yapılır. Modeller `adb` çalıştıramaz.
- `asset-download` lisansı asset'in kendi sayfasında arar (CC0, CC BY 3.0/4.0, OFL 1.1), kaynağı dosyanın yanına yazar.
  Farklı lisanslar barındıran sitelerde (`opengameart.org`, `poly.pizza`, `game-icons.net`) yalnızca o asset'in lisans alanı
  geçerlidir ve sayfa dosyaya bağlantı vermelidir. Bu bir metin eşleşmesidir, hukuki inceleme değildir.
  Sitenin robots ve kullanım kuralları denetlenmez: `asset_hosts` içine yalnızca otomatik erişime izin veren siteleri yazın.
- `image_paths` tanımlıysa Codex'in **abonelikteki yerleşik** görsel aracıyla ürettiği PNG'ler devredilir: denetleyici yalnızca
  o oturumun görsel dizinini açar, her dosyayı baştan sona çözüp doğrular ve `generated-images/` altına kopyalar. Claude
  `CODEX_HOME` dizinini görmez; `image-import` ile yalnızca `image_paths` altına, köken kaydıyla yerleştirir.
  Küçültme ve WebP için sistemde `python3-pil` gerekir.
- `claude_web_search` ve `codex_web_search` aramaları sağlayıcı üzerinden yapılır; arama metni makinenizden çıkar. Modellere
  gizli bilgi yazmamaları söylenir, bu teknik olarak zorlanmaz.
- `[[service]] backup`: denetleyici, servisi kullanan her komuttan önce bu sabit komutu **sizin haklarınızla** çalıştırır, çıktısını
  `service-backups/` altına yazar; yedek alınamazsa komut çalışmaz. Eski yedekleri siz silersiniz. `[[profile]] committed`:
  yazılan yollar HEAD'den farklıysa komut reddedilir; henüz denetlenmemiş kod o servise ulaşamaz. İkisi de kodun
  yapacağı işi denetlemez, yalnızca geri dönüşü ve önceden doğrulanmış olmasını sağlar.
- **Worktree'den çalıştırdığınız sunucular (Metro, `tsx watch`, Vite) modelin yazdığı kodu yalıtımın dışında çalıştırır.**
  Metro, `app.json` eklentilerini, Babel ayarlarını ve npm paketlerini sizin haklarınızla yürütür.
- Claude süreci de `bwrap` içindedir: asıl depoyu, ana dizini ve denetleyici durumunu göremez; Bash ve MCP araçları
  yoktur, web yalnızca `web_domains` ve `claude_web_search` ile açılır. Sürecin ağı API için açıktır; yerel ağ servisleri de süreçten erişilebilir kalır. Giriş için Claude
  yapılandırma dizini sürece görünür, başka projelerin oturumları görünmez.
- Codex'in **çalıştırdığı komutlar** bir izin profiliyle yalnızca worktree'yi okuyabilir, yazamaz ve ağa çıkamaz.
  Codex **sürecinin kendisi** ayrıca kapsüllenmez, çünkü iç içe sandbox bu sistemde çalışmıyor; süreç kullanıcınızın
  haklarıyla çalışır ve `CODEX_HOME` dizinine erişir.
- `readonly_paths` ve `agent_readonly_paths` ile tanımlanan yolların yazılamadığı her ön kontrolde ve
  `verify-isolation` sırasında gerçek ama zararsız bir yazma denemesiyle sınanır.
- `agent_isolation = "none"` ile duman testi yapılamaz, dolayısıyla gözetimsiz çalışma da başlatılamaz.
- `allowed_registries` yalnızca önizlemede gösterilir; ağ düzeyinde zorlanmaz. Zorlanan sınır `hosts` listesidir.
- Git'in yok saydığı beklenmeyen dosyalar `quarantine/` altına taşınır; silinmez.
- Loglardaki gizli bilgiler kalıplarla maskelenir; bu en iyi çabadır, garanti değildir.
- Kota hesabı eşlemesi Codex'te giriş diziniyle (`CODEX_HOME`) yapılır.

### CLI notları

Codex CLI 0.180.0 ve Claude Code 2.1.358 ile sınandı. `claude --max-turns` resmi belgelerde vardır ama `--help`
çıktısında görünmez; `preflight` bunu geçersiz bir değerle, model çağrısı yapmadan sınar. Bir sürüm gerekli
parametreyi desteklemiyorsa çalışma başlamaz.

## HAYDAR entegrasyonu

Kararlı yüzey `orchestrator.controller.Orchestrator` sınıfıdır; JSON uyumlu veri döndürür:

```python
from pathlib import Path
from orchestrator.controller import Orchestrator
from orchestrator.policy import load_config

orch = Orchestrator()
orch.sessions(Path("~/projects/x"))
s = orch.import_project(Path("~/projects/x"), Path("~/projects/x/ROADMAP.md"), load_config(Path("projem.toml")),
                        sessions={"codex": ("CODEX_ID", None), "claude": ("CLAUDE_ID", None)})
p = orch.preview(s["run_id"])                      # p["text"] insana gösterilir/okunur
# Yalnızca insan açıkça onayladıysa:
orch.approve(s["run_id"], p["plan_hash"], "can", sessions_closed=True, no_overage=True)
orch.run(s["run_id"], max_tasks=1)                 # gözetimli pilot
orch.start(s["run_id"])                            # arka planda, gözetimsiz
orch.status(s["run_id"])
orch.events(s["run_id"], after=0)
orch.answer(s["run_id"], "yanıt", "can")
orch.stop(s["run_id"])
orch.report(s["run_id"])
orch.release(s["run_id"])
```

Onayı, kotayı veya politikayı atlayan bir yöntem yoktur; ancak onayların arkasında gerçekten bir insan olduğunu HAYDAR
sağlamalıdır. Yeni bir model eklemek için `adapters/base.py` içindeki `Adapter` arayüzünü uygulayıp `adapter_factory`
ile verin.
