# -*- coding: utf-8 -*-
"""
Akakce Indirim Listesi
----------------------
Akakce "Son 6 Ayin En Ucuz Fiyatli Urunleri" listesinin tamamini kategori kategori ceker,
ana/alt kategori, marka ve cinsiyet bilgisiyle birlikte indirim oranina gore siralanmis
bir HTML raporu (indirimler.html) ve CSV uretir. Sadece Python standart kutuphanesi.

Kullanim:
  AkakceIndirim.exe / python akakce_indirim.py            -> raporu acar (yoksa hazirlar)
  AkakceIndirim.exe --guncelle                             -> sessizce gunceller (zamanlanmis gorev)
  akakce-guncelle:calistir  (sayfadaki buton)              -> --guncelle ile ayni
"""
import csv
import html
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

APP_NAME = "AkakceIndirim"
BASE = "https://www.akakce.com/son-alti-ayin-en-ucuz-fiyatli-urunleri/"
PER_PAGE = 32
MAX_PAGES = 50                 # site bir listede 50. sayfadan sonrasini vermiyor
CAP = PER_PAGE * MAX_PAGES     # 1600: bundan buyuk kategoriler alt kategorilere bolunur
DELAY = 2.0                    # istekler arasi bekleme (sn), siteyi yormamak icin (429 gelirse artar)

FROZEN = getattr(sys, "frozen", False)
WEB = os.environ.get("AKAKCE_WEB") == "1"   # sunucu kurulumu: butonlar /api/guncelle'ye istek atar
if os.environ.get("AKAKCE_DATA"):           # sunucu: veri klasoru ortam degiskeninden
    DATA = os.environ["AKAKCE_DATA"]
elif FROZEN:  # kurulu uygulama: veriler kullanicinin AppData klasorunde
    DATA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_NAME)
else:
    DATA = os.path.dirname(os.path.abspath(__file__))
os.makedirs(DATA, exist_ok=True)

OUT_HTML = os.path.join(DATA, "indirimler.html")
OUT_CSV = os.path.join(DATA, "indirimler.csv")
VERI = os.path.join(DATA, "veri.json")      # son raporun tum urunleri + tarama zamanlari
BILGI = os.path.join(DATA, "bilgi.json")    # kalici onbellek: urun id -> kategori / sitedeki cinsiyet

GENDER_EVERY_DAYS = 7          # cinsiyet listeleri bu kadar gunde bir taranir (urunun cinsiyeti degismez)
QUICK_QUERY = "s=3"            # hizli guncelleme: "En Yeniler" sirasi (listeye yeni dusen urunler basta)
                               # sitede indirime gore siralama yok: s=1 populer, 2 ucuz, 3 yeni, 4 pahali
QUICK_PAGES = 50               # hizli guncellemede taranacak sayfa sayisi
STATUS = os.path.join(DATA, "durum.js")
LOG = os.path.join(DATA, "calisma.log")
LOCK = os.path.join(DATA, "calisiyor.lock")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
ITEM_RE = re.compile(r'<li data-pr="(\d+)"([^>]*)>(.*?)</li>', re.S)


# ---------------------------------------------------------------- yardimcilar
def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    if not FROZEN:
        try:
            print(line)
        except Exception:
            pass
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def write_atomic(path, text, encoding="utf-8"):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding, newline="") as f:
        f.write(text)
    for _ in range(5):  # tarayici o an dosyayi okuyorsa kisa bekleyip tekrar dene
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.3)


def read_status():
    try:
        with open(STATUS, encoding="utf-8") as f:
            return json.loads(f.read().split("=", 1)[1].rstrip(";\n "))
    except Exception:
        return {}


def set_status(**kw):
    st = read_status()
    st.update(kw)
    try:
        write_atomic(STATUS, "window.DURUM=" + json.dumps(st, ensure_ascii=False) + ";")
    except OSError:
        pass


FAILED = []


def fetch(url, tries=6):
    """Sayfayi getirir. Site 429 (cok fazla istek) derse soyledigi kadar / giderek artan surelerle bekler."""
    global DELAY
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "tr-TR,tr;q=0.9"})
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", errors="replace")
            time.sleep(DELAY)
            return body
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            err = e
            if e.code == 429:
                DELAY = min(DELAY + 0.5, 5.0)  # site yavaslamamizi istiyor
                try:
                    wait = int(e.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                wait = max(wait, 30 * (i + 1))
                log(f"429 cok fazla istek, {wait} sn bekleniyor (istek araligi {DELAY} sn)")
                set_status(mesaj=f"Site yavaşlamamızı istedi, {wait} sn bekleniyor…")
                time.sleep(wait)
                continue
        except Exception as e:
            err = e
        time.sleep(5 * (i + 1))
    log(f"HATA: {url} alinamadi: {err}")
    FAILED.append(url)
    return None


def page_count(s):
    m = re.search(r'"countOfProducts":(\d+)', s or "")
    return int(m.group(1)) if m else 0


def sub_categories(s):
    m = re.search(r'"subCategories":(\[.*?\])', s or "")
    try:
        return json.loads(m.group(1)) if m else []
    except ValueError:
        return []


def gender_filters(s):
    m = re.search(r'"name":"Cinsiyet","filters":(\[.*?\])', s or "")
    try:
        return [(g["id"], g["name"]) for g in json.loads(m.group(1))] if m else []
    except ValueError:
        return []


def guess_gender(name):
    """Sitenin cinsiyet listesinde olmayan urunler icin addan tahmin."""
    n = " " + name.replace("İ", "i").replace("I", "ı").lower() + " "
    has = lambda *w: any(re.search(r"[\s(,/-]" + x + r"[\s),/-]", n) for x in w)
    kadin, erkek = has("kadın", "kadin", "bayan"), has("erkek")
    if has("kız", "kiz"):
        return "Kız"
    if has("unisex", "uniseks") or (kadin and erkek):
        return "Unisex"
    if kadin:
        return "Kadın"
    if erkek:
        return "Erkek"
    return ""


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def parse_price(block):
    m = re.search(r'class="pt_v8">(.*?)TL', block, re.S)
    if not m:
        return None
    txt = re.sub(r"<[^>]+>", "", m.group(1))
    txt = re.sub(r"\s", "", txt).replace(".", "").replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        return None


def parse_page(s):
    items = []
    for pid, attrs, block in ITEM_RE.findall(s or ""):
        href = re.search(r'href="([^"]+)"', block)
        name = re.search(r'<h3[^>]*>(.*?)</h3>', block, re.S)
        img = re.search(r'<img[^>]*src="([^"]+)"', block)
        disc = re.search(r'%(\d+)</i>', block)
        offers = re.search(r'\+(\d+)\s*FİYAT', block)
        brand = re.search(r'data-mk="([^"]*)"', attrs)
        url = href.group(1) if href else ""
        img_url = img.group(1) if img else ""
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        items.append({
            "id": pid,
            "ad": html.unescape(re.sub(r"<[^>]+>", "", name.group(1)).strip()) if name else "",
            "url": "https://www.akakce.com" + url if url.startswith("/") else url,
            "resim": img_url,
            "marka": html.unescape(brand.group(1)).strip() if brand else "",
            "fiyat": parse_price(block),
            "indirim": int(disc.group(1)) if disc else 0,
            "satici": int(offers.group(1)) if offers else 0,
        })
    return items


# ---------------------------------------------------------------- tarama
class Crawler:
    def __init__(self):
        self.items = {}
        self.total = 0
        self.visited = set()

    def progress(self, msg):
        pct = min(99, int(100 * len(self.items) / self.total)) if self.total else 0
        set_status(calisiyor=True, yuzde=pct, mesaj=msg)

    def walk_list(self, query, first, label, msg):
        """Bir listeyi (kategori veya filtre) sayfa sayfa gezer."""
        found = []
        pages = min(MAX_PAGES, math.ceil(page_count(first) / PER_PAGE)) or 1
        for p in range(1, pages + 1):
            s = first if p == 1 else fetch(f"{BASE}?{query}&p={p}")
            if s is None and p > 1 and FAILED and FAILED[-1].endswith(f"&p={p}"):
                continue  # bu sayfa alinamadi, sonrakilerle devam et
            page = parse_page(s)
            if not page:
                break
            found.extend(page)
            if label is not None:
                for it in page:
                    if it["id"] not in self.items:
                        it["ana"], it["alt"] = label
                        it["cinsiyet"] = ""
                        self.items[it["id"]] = it
            self.progress(msg)
        return found

    def walk_category(self, code, label, first=None, depth=0):
        if code in self.visited:
            return
        self.visited.add(code)
        s = first or fetch(f"{BASE}?c={code}")
        if not s:
            return
        n = page_count(s)
        subs = [c for c in sub_categories(s) if c["ctCode"] not in self.visited]
        if n > CAP and subs and depth < 4:  # 1600 sinirini asiyor -> alt kategorilere bol
            for c in subs:
                self.walk_category(c["ctCode"], label, None, depth + 1)
        else:
            self.walk_list(f"c={code}", s, label, " › ".join(x for x in label if x))

    def quick(self):
        """Hizli mod: tek bir listenin ilk QUICK_PAGES sayfasi (kategori/cinsiyet onbellekten gelir)."""
        q = QUICK_QUERY or "x=1"
        first = fetch(BASE + ("?" + QUICK_QUERY if QUICK_QUERY else ""))
        if not first:
            return []
        self.total = min(page_count(first), QUICK_PAGES * PER_PAGE)
        pages = min(QUICK_PAGES, math.ceil(self.total / PER_PAGE)) or 1
        found = []
        for p in range(1, pages + 1):
            s = first if p == 1 else fetch(f"{BASE}?{q}&p={p}")
            page = parse_page(s)
            if not page and s is not None:
                break
            for it in page:
                if it["id"] not in self.items:
                    self.items[it["id"]] = it
                    found.append(it)
            self.progress("Hızlı güncelleme")
        return found

    def genders(self, root):
        """Sitenin cinsiyet filtrelerini tarar -> {id: cinsiyet}, [cinsiyet adlari]"""
        out = {}
        gs = gender_filters(root)
        for gid, gname in gs:
            first = fetch(f"{BASE}?f={gid}")
            for it in self.walk_list(f"f={gid}", first, None, f"Cinsiyet: {gname}"):
                out.setdefault(it["id"], gname)
        return out, [g for _, g in gs]

    def run(self, with_gender):
        root = fetch(BASE)
        if not root:
            return [], None, None
        self.total = page_count(root)
        mains = sub_categories(root)
        for m in mains:
            s = fetch(f"{BASE}?c={m['ctCode']}")
            if not s:
                continue
            self.visited.add(m["ctCode"])
            subs = sub_categories(s)
            if subs:
                for c in subs:
                    self.walk_category(c["ctCode"], (m["ctName"], c["ctName"]))
            else:
                self.walk_category(m["ctCode"], (m["ctName"], ""), s)
        # kategori disinda kalan olursa genel listeden tamamla
        if len(self.items) < self.total * 0.95:
            self.walk_list("x=1", root, ("Diğer", ""), "Genel liste")
        gmap, gnames = self.genders(root) if with_gender else (None, None)
        return list(self.items.values()), gmap, gnames


# ---------------------------------------------------------------- rapor
def fmt_stamp(st):
    return datetime.strptime(st, "%Y%m%d%H%M%S").strftime("%d.%m.%Y %H:%M") if st else "—"


def build_html(items, genders, when, stamp, veri=None):
    rows = [[it["id"], it["ad"], it["url"], it["resim"], it["ana"], it["alt"], it["marka"],
             it["cinsiyet"], it["fiyat"] or 0, it["indirim"], it["satici"], it.get("durum", "")]
            for it in items]
    data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    gjs = json.dumps(genders or [], ensure_ascii=False)
    n_disc = sum(1 for it in items if it["indirim"] > 0)
    if items:
        sub = f"{len(items):,} ürün · {n_disc:,} tanesinde indirim var".replace(",", ".")
        veri = veri or {}
        sub += f" · Tam tarama: {fmt_stamp(veri.get('tam'))}"
        if veri.get("hizli") and veri.get("hizli") > (veri.get("tam") or ""):
            sub += f" · Hızlı güncelleme: {fmt_stamp(veri.get('hizli'))}"
    else:
        sub = "İlk liste hazırlanıyor, birkaç dakika sürer…"
    return TEMPLATE.replace("__DATA__", data).replace("__GENDERS__", gjs).replace("__WEB__", "true" if WEB else "false") \
        .replace("__STAMP__", stamp).replace("__SUB__", html.escape(sub)).replace("__WHEN__", html.escape(when))


TEMPLATE = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Akakçe İndirimleri — __WHEN__</title>
<style>
:root{--bg:#fff;--bg2:#f6f7f8;--fg:#1a1a1a;--mut:#6b6b6b;--line:#e3e3e3;--acc:#0a7a3d;--acc2:#e7f4ec;--hi:#fff1cc}
@media(prefers-color-scheme:dark){:root{--bg:#141414;--bg2:#1d1d1d;--fg:#eee;--mut:#9a9a9a;--line:#2c2c2c;--acc:#4cc285;--acc2:#16301f;--hi:#3a3220}}
*{box-sizing:border-box}
body{font:14px/1.45 system-ui,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg);margin:0 auto;padding:20px;max-width:1200px}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mut)}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:16px}
#up{flex:none;font:inherit;font-weight:600;padding:9px 16px;border-radius:6px;border:0;background:var(--acc);color:#fff;cursor:pointer;text-decoration:none;display:inline-block}
#up:hover{filter:brightness(1.1)}#up.busy{opacity:.65;pointer-events:none}
#st{color:var(--mut);font-size:12px;text-align:right;margin-top:5px;max-width:260px}#st a{color:var(--acc);font-weight:600}
#upFull{font-size:12px;color:var(--mut);text-decoration:underline;display:inline-block;margin-top:6px}#upFull.busy{display:none}
.bar{display:grid;grid-template-columns:2fr 2fr 1.5fr 1.2fr;gap:10px;margin-bottom:10px}
.bar2{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-bottom:12px;color:var(--mut)}
.act{text-align:right;flex:none}
#fbtn{display:none}
.bar2 label{display:flex;align-items:center;gap:6px;white-space:nowrap}
/* ---- tablet ---- */
@media(max-width:1000px){.bar{grid-template-columns:1fr 1fr}}
/* ---- telefon: kart gorunumu, katlanir filtre paneli ---- */
@media(max-width:700px){
  body{padding:12px}
  h1{font-size:17px}.sub{font-size:12px}
  .top{flex-direction:column;gap:10px;margin-bottom:12px}
  .act{text-align:left;width:100%;display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px}
  #up{flex:1;text-align:center}#upFull{margin-top:0}#st{text-align:left;max-width:none;width:100%}
  #fbtn{display:block;width:100%;font:inherit;font-weight:600;padding:10px;margin-bottom:10px;border-radius:6px;border:1px solid var(--line);background:var(--bg2);color:var(--fg);cursor:pointer;text-align:left}
  #fbtn:after{content:"▾";float:right;color:var(--mut)}
  #flt{display:none}#flt.open{display:block}
  .bar{grid-template-columns:1fr}
  .bar2{display:grid;grid-template-columns:1fr;gap:8px}
  .bar2 label{justify-content:space-between}.bar2 label input,.bar2 label select{flex:1;min-width:0}
  input,select,.ms-in{font-size:16px}  /* iOS'ta odaklaninca sayfa buyumesin */
  .ms-dd{max-height:55vh}.ms-o{padding-top:9px;padding-bottom:9px}
  thead{display:none}
  table,tbody{display:block}
  tr{display:grid;grid-template-columns:64px 1fr auto;grid-template-areas:"i n d" "i p s";column-gap:10px;row-gap:2px;padding:10px 0;border-bottom:1px solid var(--line)}
  #b td{border:0;padding:0}
  td.i{grid-area:i;align-self:start}td.i img{width:64px;height:64px}
  td.n{grid-area:n;min-width:0;overflow-wrap:anywhere}td.n a{font-weight:600;line-height:1.3}
  td.d{grid-area:d;text-align:right;align-self:start}
  td.p{grid-area:p;font-weight:600}
  td.s{grid-area:s;text-align:right;color:var(--mut);font-size:12px;align-self:end}td.s:after{content:" satıcı"}
}
input,select{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
input[type=number]{width:90px}
/* --- select2 tarzi coklu secim --- */
.ms{position:relative}
.ms-box{min-height:36px;border:1px solid var(--line);border-radius:6px;padding:3px 26px 3px 4px;display:flex;flex-wrap:wrap;gap:4px;align-items:center;cursor:text;background:var(--bg);position:relative}
.ms-box:after{content:"▾";position:absolute;right:9px;top:50%;transform:translateY(-50%);color:var(--mut);pointer-events:none}
.ms.open .ms-box{border-color:var(--acc);box-shadow:0 0 0 2px var(--acc2)}
.ms-chip{background:var(--acc2);color:var(--fg);border-radius:4px;padding:2px 4px 2px 7px;font-size:12px;display:flex;align-items:center;gap:3px;max-width:100%}
.ms-chip span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ms-chip b{cursor:pointer;padding:0 4px;color:var(--mut);font-weight:400}.ms-chip b:hover{color:var(--fg)}
.ms-in{border:0;outline:0;padding:4px;flex:1;min-width:60px;background:transparent}
.ms-dd{display:none;position:absolute;z-index:20;left:0;right:0;top:calc(100% + 3px);background:var(--bg);border:1px solid var(--line);border-radius:6px;box-shadow:0 8px 24px rgba(0,0,0,.15);max-height:340px;overflow:auto}
.ms.open .ms-dd{display:block}
.ms-g{padding:7px 10px 3px;font-weight:700;font-size:12px;color:var(--mut);cursor:pointer;position:sticky;top:0;background:var(--bg2)}
.ms-g:hover{color:var(--acc)}
.ms-o{padding:6px 10px 6px 22px;cursor:pointer;display:flex;justify-content:space-between;gap:8px}
.ms-o.flat{padding-left:10px}.ms-o:hover,.ms-o.act{background:var(--acc2)}
.ms-o.sel:before{content:"✓";margin-left:-14px;width:14px;color:var(--acc);font-weight:700}
.ms-o i{color:var(--mut);font-style:normal;font-size:12px}
.ms-none{padding:10px;color:var(--mut)}
/* --- tablo --- */
table{width:100%;border-collapse:collapse}th,td{padding:8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}
th{position:sticky;top:0;background:var(--bg);font-weight:600;z-index:5;cursor:pointer;user-select:none;white-space:nowrap}
td img{width:56px;height:56px;object-fit:contain;background:#fff;border-radius:4px}
td.d{font-weight:700;color:var(--acc);font-size:16px;white-space:nowrap}td.p{white-space:nowrap;font-variant-numeric:tabular-nums}
a{color:inherit;text-decoration:none}td a:hover{text-decoration:underline}
.cat{color:var(--mut);font-size:12px}
.tag{font-size:11px;padding:1px 6px;border-radius:4px;background:var(--hi);margin-left:4px;white-space:nowrap}
#more{display:block;margin:16px auto;font:inherit;padding:9px 20px;border-radius:6px;border:1px solid var(--line);background:var(--bg2);color:var(--fg);cursor:pointer}
.clear{color:var(--acc);cursor:pointer;font-weight:600}
</style></head><body>
<div class="top"><div><h1>Son 6 ayın en ucuz ürünleri — indirim oranına göre</h1><div class="sub">__SUB__ · Kaynak: akakce.com</div></div>
<div class="act"><a id="up" href="akakce-guncelle:hizli" title="En popüler 1.600 ürünün fiyatlarını yeniler (~3 dk)">↻ Hızlı güncelle</a>
<div><a id="upFull" href="akakce-guncelle:tam" title="Tüm ürünleri ve kategorileri yeniden tarar">Tam güncelleme (~15 dk)</a></div><div id="st"></div></div></div>
<button id="fbtn" type="button" onclick="document.getElementById('flt').classList.toggle('open')">Filtreler</button>
<div id="flt"><div class="bar"><div id="fCat"></div><div id="fBrand"></div><div id="fGen"></div><input id="q" placeholder="Ürün adında ara…"></div>
<div class="bar2">
<label>Min. indirim % <input id="m" type="number" min="0" max="100" value="0"></label>
<label>Fiyat <input id="pmin" type="number" min="0" placeholder="en az"> – <input id="pmax" type="number" min="0" placeholder="en çok"> TL</label>
<label>Sırala <select id="so"><option value="d">İndirim (yüksek → düşük)</option><option value="pa">Fiyat (artan)</option><option value="pd">Fiyat (azalan)</option><option value="s">Satıcı sayısı</option><option value="n">Ürün adı</option></select></label>
<span id="cnt"></span><span class="clear" id="clr">Filtreleri temizle</span></div></div>
<table><thead><tr><th data-s="d">İndirim</th><th></th><th data-s="n">Ürün</th><th data-s="pa">Fiyat</th><th data-s="s">Satıcı</th></tr></thead><tbody id="b"></tbody></table>
<button id="more"></button>
<script>
const D=__DATA__, GENDERS=__GENDERS__, STAMP="__STAMP__";
const $=id=>document.getElementById(id), lc=s=>(s||'').toLocaleLowerCase('tr');
const fmt=n=>n.toLocaleString('tr-TR',{minimumFractionDigits:2,maximumFractionDigits:2});
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

/* ---------- select2 tarzi coklu secim bileseni ---------- */
function MultiSelect(el,groups,ph,onChange,byCount){
  // groups: [{label|null, opts:[{v,l,c}]}]
  const sel=new Set();let act=-1,vis=[];
  el.className='ms';el.innerHTML='<div class="ms-box"><input class="ms-in"></div><div class="ms-dd"></div>';
  const box=el.firstChild,inp=box.querySelector('input'),dd=el.lastChild;
  const lab=new Map();groups.forEach(g=>g.opts.forEach(o=>lab.set(o.v,o.l)));
  function chip(text,vals){const c=document.createElement('div');c.className='ms-chip';c.innerHTML='<span title="'+esc(text)+'">'+esc(text)+'</span><b>×</b>';
    c.querySelector('b').onclick=e=>{e.stopPropagation();vals.forEach(v=>sel.delete(v));upd()};box.insertBefore(c,inp)}
  let cnt=null; // diger filtrelere gore guncel sayilar (render() verir)
  const cOf=o=>cnt?(cnt.get(o.v)||0):o.c;
  const avail=g=>g.opts.filter(o=>cOf(o)>0||sel.has(o.v)); // sifir sonuclu secenekler gizlenir (secili olan kalir)
  function chips(){box.querySelectorAll('.ms-chip').forEach(c=>c.remove());const done=new Set();
    // bir grubun mevcut seceneklerinin hepsi seciliyse tek etiket: "Elektronik (tümü)"
    groups.forEach(g=>{const vs=avail(g).map(o=>o.v);if(g.label&&vs.length>1&&vs.every(v=>sel.has(v))){chip(g.label+' (tümü)',vs);vs.forEach(v=>done.add(v))}});
    for(const v of sel)if(!done.has(v))chip(lab.get(v),[v]);
    inp.placeholder=sel.size?'':ph}
  function list(){const t=lc(inp.value);let h='';vis=[];
    groups.forEach((g,gi)=>{let os=avail(g).filter(o=>!t||lc(o.l).includes(t)||lc(g.label).includes(t));if(!os.length)return;
      if(byCount)os=os.slice().sort((a,b)=>(a.v==='')-(b.v==='')||cOf(b)-cOf(a)||a.l.localeCompare(b.l,'tr'));
      if(g.label)h+='<div class="ms-g" data-g="'+gi+'" title="Gruptakilerin tümünü seç/kaldır">'+esc(g.label)+'<i style="float:right;font-style:normal">'+os.reduce((s,o)=>s+cOf(o),0)+'</i></div>';
      os.forEach(o=>{h+='<div class="ms-o'+(g.label?'':' flat')+(sel.has(o.v)?' sel':'')+'" data-i="'+vis.length+'">'+esc(o.l)+'<i>'+cOf(o)+'</i></div>';vis.push(o.v)})});
    dd.innerHTML=h||'<div class="ms-none">Sonuç yok</div>';act=Math.min(act,vis.length-1);hl()}
  function hl(){dd.querySelectorAll('.ms-o').forEach(o=>o.classList.toggle('act',+o.dataset.i===act))}
  function upd(){chips();list();onChange()}
  function toggle(v){sel.has(v)?sel.delete(v):sel.add(v);inp.value='';upd();inp.focus()}
  dd.addEventListener('mousedown',e=>{e.preventDefault();const o=e.target.closest('.ms-o'),g=e.target.closest('.ms-g');
    if(o)toggle(vis[+o.dataset.i]);
    else if(g){const os=avail(groups[+g.dataset.g]).map(o=>o.v);const all=os.every(v=>sel.has(v));os.forEach(v=>all?sel.delete(v):sel.add(v));upd()}});
  box.addEventListener('mousedown',e=>{if(e.target.tagName!=='B'){e.preventDefault();inp.focus();el.classList.add('open');list()}});
  inp.addEventListener('focus',()=>{el.classList.add('open');list()});
  inp.addEventListener('blur',()=>el.classList.remove('open'));
  document.addEventListener('mousedown',e=>{if(!el.contains(e.target))el.classList.remove('open')});
  inp.addEventListener('input',()=>{act=0;el.classList.add('open');list()});
  inp.addEventListener('keydown',e=>{
    if(e.key==='ArrowDown'){act=Math.min(act+1,vis.length-1);hl();e.preventDefault()}
    else if(e.key==='ArrowUp'){act=Math.max(act-1,0);hl();e.preventDefault()}
    else if(e.key==='Enter'&&act>=0&&vis[act]!==undefined){toggle(vis[act]);e.preventDefault()}
    else if(e.key==='Backspace'&&!inp.value&&sel.size){sel.delete([...sel].pop());upd()}
    else if(e.key==='Escape')inp.blur()});
  chips();
  return {sel,clear(){sel.clear();upd()},setCounts(m){cnt=m;chips();if(el.classList.contains('open'))list()}};
}

/* ---------- filtre secenekleri ---------- */
function counts(idx){const m=new Map();D.forEach(r=>m.set(r[idx],(m.get(r[idx])||0)+1));return m}
const catMap=new Map();D.forEach(r=>{const k=r[4]+'|'+r[5];catMap.set(k,(catMap.get(k)||0)+1)});
const catGroups=[...new Set(D.map(r=>r[4]))].sort((a,b)=>a.localeCompare(b,'tr')).map(ana=>({label:ana,
  opts:[...catMap].filter(([k])=>k.split('|')[0]===ana).map(([k,c])=>({v:k,l:k.split('|')[1]||ana,c})).sort((a,b)=>a.l.localeCompare(b.l,'tr'))}));
D.forEach(r=>{if(r[6]==='-')r[6]=''});  // sitede markasiz urunler "-" geliyor
const bc=counts(6);
const brandGroups=[{label:null,opts:[...bc].map(([v,c])=>({v,l:v||'(Markasız)',c})).sort((a,b)=>b.c-a.c||a.l.localeCompare(b.l,'tr'))}];
const gc=counts(7);
const genGroups=[{label:null,opts:[...GENDERS,''].filter(g=>gc.get(g)).map(g=>({v:g||'-',l:g||'Belirtilmemiş',c:gc.get(g)}))}];

const fCat=MultiSelect($('fCat'),catGroups,'Kategori seç…',render);
const fBrand=MultiSelect($('fBrand'),brandGroups,'Marka seç…',render,true);
const fGen=MultiSelect($('fGen'),genGroups,'Cinsiyet…',render);

/* ---------- listeleme ---------- */
let shown=100,cur=[];
const sorters={d:(a,b)=>b[9]-a[9]||a[8]-b[8],pa:(a,b)=>a[8]-b[8],pd:(a,b)=>b[8]-a[8],s:(a,b)=>b[10]-a[10],n:(a,b)=>a[1].localeCompare(b[1],'tr')};
function render(reset=true){
  if(reset)shown=100;
  const t=lc($('q').value),mm=+$('m').value||0,p0=+$('pmin').value||0,p1=+$('pmax').value||Infinity;
  // Her kutu (kategori/marka/cinsiyet) kendisi haric tum filtrelere uyan urunlere gore sayilir
  const cC=new Map(),bC=new Map(),gC=new Map(),inc=(m,k)=>m.set(k,(m.get(k)||0)+1);cur=[];
  for(const r of D){
    if(!(r[9]>=mm&&r[8]>=p0&&r[8]<=p1&&(!t||lc(r[1]).includes(t))))continue;
    const ck=r[4]+'|'+r[5],gk=r[7]||'-';
    const okC=!fCat.sel.size||fCat.sel.has(ck),okB=!fBrand.sel.size||fBrand.sel.has(r[6]),okG=!fGen.sel.size||fGen.sel.has(gk);
    if(okB&&okG)inc(cC,ck);if(okC&&okG)inc(bC,r[6]);if(okC&&okB)inc(gC,gk);
    if(okC&&okB&&okG)cur.push(r)}
  fCat.setCounts(cC);fBrand.setCounts(bC);fGen.setCounts(gC);
  cur.sort(sorters[$('so').value]);
  $('b').innerHTML=cur.slice(0,shown).map(r=>{
    const tag=r[11]==='yeni'?'<span class="tag">YENİ</span>':(r[11]?'<span class="tag">↓ '+esc(r[11])+'</span>':'');
    return '<tr><td class="d">'+(r[9]?'%'+r[9]:'–')+'</td><td class="i"><img loading="lazy" src="'+esc(r[3])+'" alt=""></td><td class="n"><a href="'+esc(r[2])+'" target="_blank" rel="noopener">'+esc(r[1])+'</a>'+tag+
      '<div class="cat">'+esc(r[4])+(r[5]?' › '+esc(r[5]):'')+(r[6]?' · '+esc(r[6]):'')+(r[7]?' · '+esc(r[7]):'')+'</div></td><td class="p">'+fmt(r[8])+' TL</td><td class="s">'+r[10]+'</td></tr>'}).join('');
  const nf=fCat.sel.size+fBrand.sel.size+fGen.sel.size+(t?1:0)+(mm?1:0)+(p0||p1<Infinity?1:0);
  $('fbtn').textContent='Filtreler'+(nf?' ('+nf+')':'')+' · '+cur.length.toLocaleString('tr-TR')+' ürün';
  $('cnt').textContent=cur.length.toLocaleString('tr-TR')+' ürün';
  const left=cur.length-shown;$('more').style.display=left>0?'':'none';$('more').textContent='Daha fazla göster ('+left.toLocaleString('tr-TR')+' kaldı)';
}
$('more').onclick=()=>{shown+=200;render(false)};
['q','m','pmin','pmax','so'].forEach(id=>$(id).addEventListener('input',()=>render()));
document.querySelectorAll('th[data-s]').forEach(th=>th.onclick=()=>{let s=th.dataset.s;if(s==='pa'&&$('so').value==='pa')s='pd';$('so').value=s;render()});
$('clr').onclick=()=>{['q','pmin','pmax'].forEach(id=>$(id).value='');$('m').value=0;[fCat,fBrand,fGen].forEach(f=>f.clear())};
render();

/* ---------- guncelleme butonu + durum takibi ---------- */
// Buton Windows'ta kayitli akakce-guncelle: baglantisiyla uygulamayi baslatir.
// Sayfa durum.js dosyasini birkac saniyede bir okuyup ilerlemeyi gosterir.
const up=$('up'),upF=$('upFull'),st=$('st'),LBL='↻ Hızlı güncelle';let clickedAt=0;
function busy(on,txt){[up,upF].forEach(b=>b.classList.toggle('busy',on));up.textContent=on?txt:LBL}
const WEB=__WEB__;
[up,upF].forEach(b=>b.addEventListener('click',e=>{
  if(WEB){ // sunucu surumu: guncellemeyi sunucudaki kucuk API baslatir
    e.preventDefault();busy(true,'Başlatılıyor…');st.textContent='';
    fetch('api/guncelle?mod='+(b===upF?'tam':'hizli'),{method:'POST'}).then(r=>r.json()).then(j=>{
      if(j.ok){clickedAt=Date.now();sessionStorage.setItem('akUp','1')}else{busy(false);st.textContent=j.mesaj||'Başlatılamadı'}
    }).catch(()=>{busy(false);st.textContent='Sunucuya ulaşılamadı'});return}
  clickedAt=Date.now();sessionStorage.setItem('akUp','1');busy(true,'Başlatılıyor…');st.textContent=''}));
function poll(){const s=document.createElement('script');s.src='durum.js?r='+Date.now();
  s.onload=s.onerror=()=>{s.remove();show(window.DURUM||{})};document.head.appendChild(s)}
function show(d){
  if(d.calisiyor){busy(true,(d.mod==='tam'?'Tam güncelleme… %':'Güncelleniyor… %')+(d.yuzde||0));st.textContent=d.mesaj||'';return}
  if(d.son&&d.son!==STAMP){  // sayfadakinden farkli (yeni) bir rapor yazilmis
    if(sessionStorage.getItem('akUp')||!D.length){sessionStorage.removeItem('akUp');location.reload();return}
    busy(false);st.innerHTML='Yeni liste hazır · <a href="#" onclick="location.reload();return false">Yenile</a>';return}
  if(clickedAt&&Date.now()-clickedAt>20000){clickedAt=0;busy(false);
    st.textContent=d.hata?('Hata: '+d.hata):(WEB?'Güncelleme başlamadı, biraz sonra tekrar deneyin.':'Güncelleme başlamadı. Tarayıcı “uygulamayı aç” diye sorduysa izin verin.');return}
  if(!clickedAt){busy(false);if(d.hata)st.textContent='Son güncelleme başarısız: '+d.hata;
    else if(sessionStorage.getItem('akUp')&&d.son===STAMP){sessionStorage.removeItem('akUp');st.textContent='Liste güncellendi ✓'}}
}
if(WEB){const a=document.createElement('a');a.href='indirimler.csv';a.className='clear';a.textContent='CSV indir';a.setAttribute('download','');$('clr').after(a)}
poll();setInterval(poll,4000);
</script></body></html>"""


CSV_COLS = ["indirim", "ad", "fiyat", "satici", "ana", "alt", "marka", "cinsiyet", "url", "id", "resim"]


def load_veri():
    """Son raporun verisi. Yoksa (eski surumden gecis) indirimler.csv'den kurulur."""
    v = load_json(VERI, None)
    if v:
        return v
    v = {"urunler": [], "tam": None, "hizli": None, "cinsiyet_tarihi": None, "cinsiyetler": []}
    if os.path.exists(OUT_CSV):
        try:
            with open(OUT_CSV, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f, delimiter=";"))
            if rows and "ana" in rows[0]:
                for r in rows:
                    r["fiyat"] = float(r["fiyat"]) if r["fiyat"] else None
                    r["indirim"], r["satici"] = int(r["indirim"] or 0), int(r["satici"] or 0)
                v["urunler"] = rows
                v["tam"] = datetime.fromtimestamp(os.path.getmtime(OUT_CSV)).strftime("%Y%m%d%H%M%S")
                v["cinsiyetler"] = sorted({r["cinsiyet"] for r in rows if r["cinsiyet"]})
                v["cinsiyet_tarihi"] = v["tam"]  # o surum cinsiyetleri siteden almisti
                bilgi = load_json(BILGI, {})
                for r in rows:
                    bilgi.setdefault(r["id"], {"ana": r["ana"], "alt": r["alt"], "cinsiyet": r["cinsiyet"]})
                write_atomic(BILGI, json.dumps(bilgi, ensure_ascii=False))
                log(f"Eski CSV'den {len(rows)} urun aktarildi")
        except Exception as e:
            log(f"Eski CSV okunamadi: {e!r}")
    return v


def update(mode):
    """mode: 'tam' = tum urunler + kategoriler (+ haftalik cinsiyet), 'hizli' = tek liste, bilgiler onbellekten"""
    log(f"Basladi ({mode})")
    set_status(calisiyor=True, yuzde=0, mesaj="Başlıyor…", hata="", mod=mode)
    veri = load_veri()
    bilgi = load_json(BILGI, {})
    prev = {i["id"]: i for i in veri.get("urunler", [])}
    if mode == "hizli" and not prev:
        mode = "tam"  # ilk calisma: hizli modun birlesecegi veri yok
        set_status(mod=mode)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d%H%M%S")
    try:
        cr = Crawler()
        if mode == "tam":
            last_g = veri.get("cinsiyet_tarihi")
            due = not last_g or (now - datetime.strptime(last_g, "%Y%m%d%H%M%S")).days >= GENDER_EVERY_DAYS
            items, gmap, gnames = cr.run(with_gender=due)
            if gmap is not None:
                for b in bilgi.values():
                    b["cinsiyet"] = ""   # site listeleri yenilendi
                for pid, g in gmap.items():
                    bilgi.setdefault(pid, {})["cinsiyet"] = g
                veri["cinsiyet_tarihi"], veri["cinsiyetler"] = stamp, gnames
        else:
            fresh = cr.quick()
            items = []
            if fresh:
                merged = {k: dict(v) for k, v in prev.items()}
                for it in fresh:
                    old = merged.get(it["id"])
                    if old:
                        old.update({k: it[k] for k in ("ad", "url", "resim", "marka", "fiyat", "indirim", "satici")})
                    else:
                        b = bilgi.get(it["id"], {})
                        it["ana"], it["alt"] = b.get("ana") or "Yeni eklenenler", b.get("alt", "")
                        merged[it["id"]] = it
                items = list(merged.values())
    except Exception as e:  # beklenmeyen hata: onceki rapor kalir
        log(f"HATA: {e!r}")
        set_status(calisiyor=False, hata=str(e))
        return 1
    if not items:
        log("HATA: hic urun alinamadi, onceki rapor korundu")
        set_status(calisiyor=False, hata="Siteden ürün alınamadı (internet bağlantısını kontrol edin)")
        return 1

    for it in items:
        b = bilgi.setdefault(it["id"], {})
        if mode == "tam" or it.get("ana") != "Yeni eklenenler":
            b["ana"], b["alt"] = it["ana"], it["alt"]
        it["cinsiyet"] = b.get("cinsiyet") or guess_gender(it["ad"])
        old = prev.get(it["id"])
        flag = ""
        if prev and old is None:
            flag = "yeni"
        elif old and old.get("fiyat") and it["fiyat"] and it["fiyat"] < old["fiyat"] - 0.01:
            flag = f'{old["fiyat"]:,.0f}'.replace(",", ".")
        elif old and mode == "hizli" and it["fiyat"] == old.get("fiyat"):
            flag = old.get("durum", "")  # hizli guncellemede onceki isaretler kaybolmasin
        it["durum"] = flag
    items.sort(key=lambda x: (-x["indirim"], x["fiyat"] or 0))
    veri["urunler"] = items
    veri[mode] = stamp
    genders = veri.get("cinsiyetler") or ["Erkek", "Kadın", "Kız", "Unisex"]

    write_atomic(OUT_HTML, build_html(items, genders, now.strftime("%d.%m.%Y %H:%M"), stamp, veri))
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLS, delimiter=";", extrasaction="ignore")
    w.writeheader()
    w.writerows(items)
    write_atomic(OUT_CSV, "﻿" + buf.getvalue(), encoding="utf-8")
    write_atomic(VERI, json.dumps(veri, ensure_ascii=False))
    write_atomic(BILGI, json.dumps(bilgi, ensure_ascii=False))
    set_status(calisiyor=False, yuzde=100, mesaj="", son=stamp, hata="")
    log(f"Bitti ({mode}): {len(items)} urun, {sum(1 for i in items if i['indirim'])} indirimli"
        + (f", {len(FAILED)} sayfa alinamadi" if FAILED else ""))
    return 0


def locked_update(modes):
    # ayni anda iki kez calismasin; 45 dk'dan eski kilit bayat sayilir
    if os.path.exists(LOCK) and time.time() - os.path.getmtime(LOCK) < 45 * 60:
        log("Zaten calisiyor, atlandi")
        return 0
    open(LOCK, "w").close()
    rc = 0
    try:
        for m in modes:
            rc = update(m) or rc
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass
        if read_status().get("calisiyor"):
            set_status(calisiyor=False)
    return rc


def open_report():
    if not os.path.exists(OUT_HTML):
        write_atomic(OUT_HTML, build_html([], [], "—", "0"))  # "hazirlaniyor" sayfasi; bitince kendini yeniler
        start_background_update("--tam")
    elif time.time() - os.path.getmtime(OUT_HTML) > 20 * 3600:
        start_background_update("--hizli")  # bugun guncellenmemis -> arka planda hizli guncelle
    os.startfile(OUT_HTML)


def start_background_update(flag):
    args = [sys.executable, flag] if FROZEN else [sys.executable, os.path.abspath(__file__), flag]
    subprocess.Popen(args, cwd=DATA, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True)


if __name__ == "__main__":
    a = " ".join(sys.argv[1:]).lower()
    if "hizli" in a:                                   # --hizli, akakce-guncelle:hizli
        sys.exit(locked_update(["hizli"]))
    if "tam" in a or "guncelle" in a:                  # --tam, --guncelle, akakce-guncelle:tam
        sys.exit(locked_update(["tam"]))
    open_report()
