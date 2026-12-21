"""
Monereal Kârlılık Paneli
Trendyol ve Ticimax (monereal.com) siparişlerini çekip sipariş bazında net kârı hesaplar.

Ayarlar Render'da "Environment Variables" bölümüne girilir (kodun içine ŞİFRE/ANAHTAR YAZILMAZ):
  PANEL_KULLANICI, PANEL_SIFRE                 Panel girişi
  TRENDYOL_SATICI_ID, TRENDYOL_API_KEY, TRENDYOL_API_SECRET
  TICIMAX_DOMAIN (ör. https://www.monereal.com), TICIMAX_UYE_KODU
  DATABASE_URL                                 Neon Postgres bağlantı adresi

Tüm giderler KDV hariç tutulur (alış, komisyon, kargo, hizmet bedeli); satış KDV'si satış fiyatından düşülür.
"""

import base64
import os
import secrets
import time as zaman
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import anyio
import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from alis import AlisListesi, excel_oku, kod_normal, son_fiyatlar
from depo import Depo

TZ = ZoneInfo("Europe/Istanbul")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Monereal Kârlılık Paneli")
depo = Depo()
security = HTTPBasic()


# --------------------------------------------------------------------------
# Giriş kontrolü
# --------------------------------------------------------------------------
def giris_kontrol(cred: HTTPBasicCredentials = Depends(security)):
    kullanici = os.environ.get("PANEL_KULLANICI", "")
    sifre = os.environ.get("PANEL_SIFRE", "")
    if not kullanici or not sifre:
        raise HTTPException(500, "PANEL_KULLANICI ve PANEL_SIFRE ayarlanmamış.")
    dogru = secrets.compare_digest(cred.username.encode(), kullanici.encode()) and \
        secrets.compare_digest(cred.password.encode(), sifre.encode())
    if not dogru:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Kullanıcı adı veya şifre hatalı",
                            headers={"WWW-Authenticate": "Basic"})
    return True


# --------------------------------------------------------------------------
# Yardımcılar
# --------------------------------------------------------------------------
class Ayar:
    """Sunucuda kayıtlı ayarlar + ürün maliyetleri (hesap sırasında kullanılır)."""

    def __init__(self, ayar: dict, urunler: list[dict], bas: date, bit: date, alis: list[dict] | None = None):
        self.__dict__.update(ayar)
        self.baslangic, self.bitis = bas, bit
        self.urun = {u["kod"]: u for u in urunler}
        self.alis = AlisListesi(alis or [])

    def urun_bul(self, *kodlar):
        for k in kodlar:
            if k not in (None, "") and str(k) in self.urun:
                return self.urun[str(k)]
        return None


def kucuk(s: str) -> str:
    return (s or "").replace("I", "ı").replace("İ", "i").lower()


def alis_maliyeti(ayar: Ayar, u: dict | None, *kodlar, beden=None):
    """Alış fiyatı listesinden (Excel) maliyet: (fiyat, not, tür) ya da None."""
    if not ayar.alis.modeller:
        return None
    adaylar = [(u or {}).get("model_kodu"), *kodlar]
    model = ayar.alis.model_bul(*adaylar)
    if not model:
        return None
    return ayar.alis.fiyat(model, beden or (u or {}).get("beden"))


def maliyet_bul(ayar: Ayar, ad, *kodlar, beden=None) -> tuple[float, str, str]:
    """Sıra: ürüne elle girilen maliyet > alış fiyatı listesi > kelime kuralı > varsayılan.
    Dönüş: (birim maliyet, kaynak, not). Kaynak: urun | alis | alis~ | kural | yok."""
    u = ayar.urun_bul(*kodlar)
    if u and u.get("maliyet") is not None:
        return float(u["maliyet"]), "urun", "Elle girilen maliyet"
    a = alis_maliyeti(ayar, u, *kodlar, beden=beden)
    if a:
        return a[0], "alis" if a[2] == "tam" else "alis~", a[1]
    birlesik = kucuk(" ".join(str(m or "") for m in (ad, *kodlar)))
    for k in ayar.kurallar:
        if k.get("anahtar") and kucuk(k["anahtar"]) in birlesik:
            return float(k.get("maliyet") or 0), "kural", f"Kelime kuralı: {k['anahtar']}"
    return float(ayar.varsayilan_maliyet or 0), "yok", "Maliyet bulunamadı"


def gun_araliklari(bas: date, bit: date, gun: int):
    """[bas, bit] aralığını en fazla `gun` günlük parçalara böler (ms cinsinden)."""
    cur = bas
    while cur <= bit:
        son = min(cur + timedelta(days=gun - 1), bit)
        b = datetime.combine(cur, time.min, TZ)
        e = datetime.combine(son, time.max, TZ)
        yield int(b.timestamp() * 1000), int(e.timestamp() * 1000)
        cur = son + timedelta(days=1)


def al(d: dict, *adlar, varsayilan=None):
    """Alan adı tam bilinmeyen kayıtlarda ilk bulunan alanı döndürür."""
    for a in adlar:
        if isinstance(d, dict) and d.get(a) not in (None, ""):
            return d[a]
    return varsayilan


def sayi(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def ms_tarih(ms) -> date | None:
    return datetime.fromtimestamp(ms / 1000, TZ).date() if ms else None


def satir(**k):
    """Tek bir sipariş satırının kâr dökümü. Tüm giderler KDV hariç."""
    brut, net = k["brut"], k["net"]
    stopaj = k.get("stopaj", 0)
    giderler = k["maliyet"] + k["komisyon"] + k["kargo"] + k.get("hizmet", 0) + (stopaj if k.get("stopaj_dus") else 0)
    kar = net - giderler
    return {
        "kaynak": k["kaynak"], "siparis_no": k["no"], "tarih": k["tarih"].isoformat(), "urun": k["ad"],
        "kod": k["kod"], "adet": k["adet"], "durum": k.get("durum", ""), "iade": k.get("iade", False),
        "satis_kdv_dahil": round(brut, 2), "satis_kdv_haric": round(net, 2), "kdv": round(brut - net, 2),
        "maliyet": round(k["maliyet"], 2), "komisyon": round(k["komisyon"], 2), "kargo": round(k["kargo"], 2),
        "hizmet": round(k.get("hizmet", 0), 2), "stopaj": round(stopaj, 2), "kar": round(kar, 2),
        "marj": round(kar / brut * 100, 1) if brut else 0,
        "maliyet_kaynagi": k.get("maliyet_kaynagi", "yok"), "maliyet_not": k.get("maliyet_not", ""),
        "model_kodu": k.get("model_kodu") or "", "beden": k.get("beden") or "",
        "yurtdisi": k.get("yurtdisi", False), "ulke": k.get("ulke") or "", "para_birimi": k.get("para_birimi") or "TRY",
        "maliyet_eslesti": k.get("maliyet_kaynagi", "yok") != "yok",
        "komisyon_tahmini": k.get("komisyon_tahmini", False),
        "komisyon_kaynagi": k.get("komisyon_kaynagi", ""), "komisyon_orani": k.get("komisyon_orani"),
    }


# Aynı aralık tekrar istenince API'leri yeniden çağırmamak için kısa süreli önbellek
_onbellek: dict = {}


def onbellekten(anahtar, sure=600):
    v = _onbellek.get(anahtar)
    return v[1] if v and zaman.time() - v[0] < sure else None


def onbellege(anahtar, deger):
    if len(_onbellek) > 30:
        _onbellek.clear()
    _onbellek[anahtar] = (zaman.time(), deger)


# --------------------------------------------------------------------------
# Trendyol
# --------------------------------------------------------------------------
TRENDYOL_BASE = "https://apigw.trendyol.com/integration"
IPTAL_DURUMLARI = {"Cancelled", "UnSupplied"}
IADE_DURUMLARI = {"Returned", "UnDelivered"}


def trendyol_ayar():
    sid = os.environ.get("TRENDYOL_SATICI_ID")
    key = os.environ.get("TRENDYOL_API_KEY")
    sec = os.environ.get("TRENDYOL_API_SECRET")
    if not (sid and key and sec):
        raise HTTPException(400, "Trendyol bilgileri (TRENDYOL_SATICI_ID / API_KEY / API_SECRET) ayarlanmamış.")
    token = base64.b64encode(f"{key}:{sec}".encode()).decode()
    return sid, {"Authorization": f"Basic {token}", "User-Agent": f"{sid} - SelfIntegration"}


async def trendyol_sayfali(client, url, params, size=200):
    """Sayfalı Trendyol servislerini sonuna kadar okur. Sipariş servisi en fazla 200,
    finans (settlements) servisi yalnızca 500 veya 1000 kabul eder."""
    sonuc, page = [], 0
    while True:
        r = await client.get(url, params={**params, "page": page, "size": size})
        if r.status_code != 200:
            raise HTTPException(502, f"Trendyol hata {r.status_code}: {r.text[:300]}")
        data = r.json()
        sonuc.extend(data.get("content", []))
        page += 1
        if page >= data.get("totalPages", 0):
            return sonuc


async def trendyol_siparisler(bas: date, bit: date):
    """Siparişler + finans (hakediş) kayıtları. Finans için siparişten sonraki 45 gün de taranır."""
    anahtar = ("trendyol", bas, bit)
    if (v := onbellekten(anahtar)) is not None:
        return v
    sid, headers = trendyol_ayar()
    async with httpx.AsyncClient(headers=headers, timeout=60) as c:
        siparisler = []
        for s, e in gun_araliklari(bas, bit, 14):
            siparisler += await trendyol_sayfali(
                c, f"{TRENDYOL_BASE}/order/sellers/{sid}/orders",
                {"startDate": s, "endDate": e, "orderByField": "PackageLastModifiedDate", "orderByDirection": "DESC"})
        finans = []
        finans_hata = None
        son = min(bit + timedelta(days=45), datetime.now(TZ).date())
        for tip in ("Sale", "Return"):
            for s, e in gun_araliklari(bas, son, 15):
                try:
                    for k in await trendyol_sayfali(c, f"{TRENDYOL_BASE}/finance/che/sellers/{sid}/settlements",
                                                    {"transactionType": tip, "startDate": s, "endDate": e}, size=1000):
                        k.setdefault("transactionType", tip)
                        finans.append(k)
                except HTTPException as ex:
                    finans_hata = ex.detail
                    break
    sonuc = (siparisler, finans, finans_hata)
    onbellege(anahtar, sonuc)
    return sonuc


def komisyon_tablosu(finans):
    """(siparişNo, barkod) -> gerçek kesilen komisyon (yalnız satış kayıtları)."""
    t = {}
    for f in finans:
        if f.get("transactionType") != "Sale":
            continue
        k = (str(f.get("orderNumber")), str(f.get("barcode")))
        t[k] = t.get(k, 0) + abs(float(f.get("commissionAmount") or 0))
    return t


def yurtdisi_mi(p: dict) -> tuple[bool, str, str]:
    """(yurt dışı mı, ülke kodu, para birimi). Mikro ihracatta Trendyol 'micro' alanını true gönderir."""
    adres = p.get("shipmentAddress") or {}
    ulke = (adres.get("countryCode") or "").upper()
    if not ulke and adres.get("country") and kucuk(adres["country"]) not in ("türkiye", "turkiye", "turkey"):
        ulke = adres["country"]
    para = (p.get("currencyCode") or "TRY").upper()
    yd = bool(p.get("micro")) or (ulke not in ("", "TR")) or para not in ("TRY", "TL")
    return yd, ulke, para


def trendyol_hesapla(siparisler, finans, a: Ayar):
    komisyon = komisyon_tablosu(finans)
    gorulen, satirlar = set(), []
    for p in siparisler:
        no, durum = str(p.get("orderNumber")), p.get("status", "")
        if durum in IPTAL_DURUMLARI:
            continue
        tarih = ms_tarih(p.get("orderDate"))
        if not tarih or not (a.baslangic <= tarih <= a.bitis):
            continue
        ilk_paket = no not in gorulen
        gorulen.add(no)
        iade = durum in IADE_DURUMLARI
        yd, ulke, para = yurtdisi_mi(p)
        kargo_tutar = a.yurtdisi_kargo if yd else a.trendyol_kargo
        ek = {"yurtdisi": yd, "ulke": ulke, "para_birimi": para}
        for i, ln in enumerate(p.get("lines", [])):
            adet = int(ln.get("quantity") or 1)
            ad, barkod, sku = ln.get("productName", ""), ln.get("barcode"), ln.get("merchantSku")
            beden = ln.get("productSize") or None
            ilk = ilk_paket and i == 0
            if iade:
                # Ürün geri döner (maliyet yok), komisyon iade edilir; gidiş + dönüş kargosu zarar olarak kalır.
                satirlar.append(satir(kaynak="Trendyol", no=no, tarih=tarih, ad=ad, kod=barkod or sku, adet=adet,
                                      brut=0, net=0, maliyet=0, komisyon=0,
                                      kargo=(kargo_tutar + a.iade_kargo) if ilk else 0,
                                      hizmet=a.trendyol_hizmet_bedeli if ilk else 0,
                                      durum=durum, iade=True, maliyet_kaynagi="iade", model_kodu=sku, beden=beden, **ek))
                continue
            birim = float(al(ln, "price", varsayilan=0) or 0)
            if not birim:
                birim = float(ln.get("amount") or 0) - float(ln.get("discount") or 0) / max(adet, 1)
            brut = birim * adet
            # Yurt dışı (mikro ihracat) satışlar KDV'siz faturalanır: satış tutarının tamamı gelir
            kdv = 0.0 if yd else float(al(ln, "vatRate", "vatBaseAmount", varsayilan=a.satis_kdv_orani))
            net = brut / (1 + kdv / 100)
            mal_birim, mk, mnot = maliyet_bul(a, ad, barkod, sku, beden=beden)
            # Komisyon sırası: hakediş kaydındaki gerçek kesinti > siparişteki oran (o haftanın teklifi)
            #                 > ürüne girilen oran > ayarlardaki varsayılan
            kom = komisyon.get((no, str(barkod)))
            kom_kaynak = "hakedis"
            if kom is None:
                siparis_orani = al(ln, "commission", "commissionRate")
                u = a.urun_bul(barkod, sku)
                if siparis_orani not in (None, 0):
                    oran, kom_kaynak = float(siparis_orani), "siparis"
                elif u and u.get("komisyon_orani") is not None:
                    oran, kom_kaynak = float(u["komisyon_orani"]), "urun"
                else:
                    oran, kom_kaynak = float(a.trendyol_komisyon_orani or 0), "varsayilan"
                kom = brut * oran / 100
            kom_tahmini = kom_kaynak in ("urun", "varsayilan")
            satirlar.append(satir(kaynak="Trendyol", no=no, tarih=tarih, ad=ad, kod=barkod or sku, adet=adet,
                                  brut=brut, net=net, maliyet=mal_birim * adet, komisyon=kom,
                                  kargo=kargo_tutar if ilk else 0,
                                  hizmet=a.trendyol_hizmet_bedeli if ilk else 0,
                                  stopaj=(net * a.stopaj_orani / 100) if (not yd or a.yurtdisi_stopaj) else 0,
                                  stopaj_dus=a.stopaj_kardan_dus,
                                  durum=durum, maliyet_kaynagi=mk, maliyet_not=mnot, komisyon_tahmini=kom_tahmini,
                                  komisyon_kaynagi=kom_kaynak, komisyon_orani=al(ln, "commission", "commissionRate"),
                                  model_kodu=sku, beden=beden, **ek))
    return satirlar


# --------------------------------------------------------------------------
# Ticimax (monereal.com)
# --------------------------------------------------------------------------
TICIMAX_IPTAL_SIPARIS = {8}          # İptal Edildi
TICIMAX_IADE_SIPARIS = {9}           # İade Edildi
TICIMAX_IPTAL_ODEME = {2, 4}         # Hatalı, İptal
TICIMAX_IADE_ODEME = {3}             # İade


def ticimax_client():
    domain = os.environ.get("TICIMAX_DOMAIN", "").rstrip("/")
    uye = os.environ.get("TICIMAX_UYE_KODU")
    if not (domain and uye):
        raise HTTPException(400, "Ticimax bilgileri (TICIMAX_DOMAIN / TICIMAX_UYE_KODU) ayarlanmamış.")
    from zeep import Client
    from zeep.transports import Transport
    return Client(f"{domain}/Servis/SiparisServis.svc?wsdl", transport=Transport(timeout=60)), uye


def ticimax_siparisler_sync(bas: date, bit: date):
    anahtar = ("ticimax", bas, bit)
    if (v := onbellekten(anahtar)) is not None:
        return v
    from zeep.helpers import serialize_object
    client, uye = ticimax_client()
    filtre = {"EntegrasyonAktarildi": -1, "OdemeDurumu": -1, "OdemeTipi": -1, "SiparisDurumu": -1,
              "SiparisID": -1, "UyeID": -1,
              "SiparisTarihiBas": datetime.combine(bas, time.min), "SiparisTarihiSon": datetime.combine(bit, time.max)}
    sonuc, index = [], 0
    while True:
        sayfa = {"BaslangicIndex": index, "KayitSayisi": 100, "SiralamaDegeri": "ID", "SiralamaYonu": "DESC"}
        r = serialize_object(client.service.SelectSiparis(UyeKodu=uye, f=filtre, s=sayfa)) or []
        sonuc.extend(r)
        if len(r) < 100:
            break
        index += 100
    for s in sonuc:
        urunler = al(s, "Urunler", "SiparisUrunler")
        if isinstance(urunler, dict):  # zeep bazen {"WebSiparisUrun": [...]} döndürür
            urunler = next(iter(urunler.values()), [])
        if not urunler:
            sid = al(s, "ID", "SiparisID")
            urunler = serialize_object(client.service.SelectSiparisUrun(UyeKodu=uye, siparisId=sid)) or []
        s["_urunler"] = urunler
    onbellege(anahtar, sonuc)
    return sonuc


def ticimax_hesapla(siparisler, a: Ayar):
    satirlar = []
    for s in siparisler:
        sd, od = sayi(al(s, "SiparisDurumu", "Durum")), sayi(al(s, "OdemeDurumu"))
        if sd in TICIMAX_IPTAL_SIPARIS or od in TICIMAX_IPTAL_ODEME:
            continue
        iade = sd in TICIMAX_IADE_SIPARIS or od in TICIMAX_IADE_ODEME
        no = str(al(s, "SiparisNo", "SiparisKodu", "ID", varsayilan=""))
        t = al(s, "SiparisTarihi", "Tarih")
        tarih = t.date() if isinstance(t, datetime) else a.baslangic
        for i, u in enumerate(s.get("_urunler", [])):
            adet = float(al(u, "Adet", varsayilan=1))
            ad = al(u, "UrunAdi", "Tanim", "Ad", varsayilan="")
            kod = al(u, "StokKodu", "Barkod", "UrunID", varsayilan="")
            if iade:
                satirlar.append(satir(kaynak="monereal.com", no=no, tarih=tarih, ad=ad, kod=kod, adet=adet,
                                      brut=0, net=0, maliyet=0, komisyon=0,
                                      kargo=(a.site_kargo + a.iade_kargo) if i == 0 else 0,
                                      durum="İade", iade=True, maliyet_kaynagi="iade"))
                continue
            tutar = float(al(u, "Tutar", "SatisFiyati", "Fiyat", varsayilan=0))
            kdv_tutari = float(al(u, "KdvTutari", varsayilan=0) or 0)
            kdv_orani = float(al(u, "KdvOrani", varsayilan=a.satis_kdv_orani))
            # Ticimax'ta Tutar KDV hariç, KdvTutari ayrı gelir (kayıt servisindeki yapı).
            # Gerçek veride farklıysa /api/ornek ile kontrol edilip burası düzeltilir.
            if kdv_tutari:
                net, brut = tutar * adet, (tutar + kdv_tutari) * adet
            else:
                brut = tutar * adet
                net = brut / (1 + kdv_orani / 100)
            beden = al(u, "Beden", "VaryasyonDeger", "Varyasyon")
            mal_birim, mk, mnot = maliyet_bul(a, ad, kod, u.get("Barkod"), u.get("StokKodu"), beden=beden)
            satirlar.append(satir(kaynak="monereal.com", no=no, tarih=tarih, ad=ad, kod=kod, adet=adet,
                                  brut=brut, net=net, maliyet=mal_birim * adet,
                                  komisyon=brut * a.site_odeme_komisyonu / 100,
                                  kargo=a.site_kargo if i == 0 else 0,
                                  stopaj=(net * a.stopaj_orani / 100) if a.site_stopaj else 0,
                                  stopaj_dus=a.stopaj_kardan_dus, maliyet_kaynagi=mk, maliyet_not=mnot,
                                  model_kodu=u.get("StokKodu"), beden=beden,
                                  komisyon_tahmini=a.site_odeme_komisyonu > 0))
    return satirlar


# --------------------------------------------------------------------------
# Sayfa ve hesap
# --------------------------------------------------------------------------
class HesapIstegi(BaseModel):
    baslangic: date
    bitis: date
    kaynaklar: list[str] = ["trendyol", "ticimax"]
    yenile: bool = False


def aralik_kontrol(bas, bit):
    if bit < bas:
        raise HTTPException(400, "Bitiş tarihi başlangıçtan önce olamaz.")
    if (bit - bas).days > 92:
        raise HTTPException(400, "En fazla 3 aylık aralık seçebilirsin.")


@app.get("/")
def anasayfa(_=Depends(giris_kontrol)):
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


@app.post("/api/hesapla")
async def hesapla(istek: HesapIstegi, _=Depends(giris_kontrol)):
    aralik_kontrol(istek.baslangic, istek.bitis)
    if istek.yenile:
        _onbellek.clear()
    ayar_d, urunler, giderler, alis = await anyio.to_thread.run_sync(
        lambda: (depo.ayar_al(), depo.urunler(), depo.giderler(istek.baslangic, istek.bitis), depo.alis_fiyatlari()))
    a = Ayar(ayar_d, urunler, istek.baslangic, istek.bitis, alis)
    satirlar, hatalar = [], []
    if "trendyol" in istek.kaynaklar:
        try:
            sip, fin, fin_hata = await trendyol_siparisler(istek.baslangic, istek.bitis)
            satirlar += trendyol_hesapla(sip, fin, a)
            if fin_hata:
                hatalar.append(f"Trendyol finans kayıtları alınamadı, komisyonlar tahmini: {fin_hata}")
        except HTTPException as e:
            hatalar.append(f"Trendyol: {e.detail}")
    if "ticimax" in istek.kaynaklar:
        try:
            sip = await anyio.to_thread.run_sync(ticimax_siparisler_sync, istek.baslangic, istek.bitis)
            satirlar += ticimax_hesapla(sip, a)
        except HTTPException as e:
            hatalar.append(f"monereal.com: {e.detail}")
        except Exception as e:  # SOAP hataları
            hatalar.append(f"monereal.com: {type(e).__name__}: {str(e)[:300]}")
    doviz = {r["siparis_no"] for r in satirlar if r.get("para_birimi") not in ("TRY", "TL")}
    if doviz:
        hatalar.append(f"{len(doviz)} yurt dışı sipariş TL dışında bir para birimiyle geldi; tutarları TL'ye çevrilmeden "
                       "hesaplandı, bu siparişlerin kârı yanlış olabilir. Örnek sipariş: " + next(iter(doviz)))
    satirlar.sort(key=lambda r: r["tarih"], reverse=True)
    yeni = [{"kod": r["kod"], "ad": r["urun"], "kaynak": r["kaynak"], "model_kodu": r["model_kodu"],
             "beden": r["beden"]} for r in satirlar if r["kod"]]
    son_oran: dict = {}
    for r in satirlar:
        if r["kaynak"] == "Trendyol" and r["komisyon_orani"] and not r["yurtdisi"]:
            if r["kod"] not in son_oran or r["tarih"] >= son_oran[r["kod"]][1]:
                son_oran[r["kod"]] = (float(r["komisyon_orani"]), r["tarih"])
    if yeni:
        try:
            await anyio.to_thread.run_sync(lambda: depo.urun_kaydet(yeni, sadece_yeni=True))
            await anyio.to_thread.run_sync(lambda: depo.son_komisyon_yaz(son_oran))
        except Exception as e:
            hatalar.append(f"Ürün listesi güncellenemedi: {e}")
    return {"satirlar": satirlar, "giderler": giderler, "hatalar": hatalar, "ayar": ayar_d}


# --------------------------------------------------------------------------
# Hakediş kontrolü (Trendyol)
# --------------------------------------------------------------------------
@app.get("/api/hakedis")
async def hakedis(baslangic: date, bitis: date, _=Depends(giris_kontrol)):
    """Her Trendyol sipariş satırı için: Trendyol'un kaydettiği satış/komisyon/hakediş ile
    siparişteki tutar ve senin girdiğin komisyon oranı karşılaştırılır; sorunlu satırlar işaretlenir."""
    aralik_kontrol(baslangic, bitis)
    ayar_d, urunler = await anyio.to_thread.run_sync(lambda: (depo.ayar_al(), depo.urunler()))
    a = Ayar(ayar_d, urunler, baslangic, bitis)
    sip, fin, fin_hata = await trendyol_siparisler(baslangic, bitis)
    if fin_hata:
        raise HTTPException(502, f"Trendyol finans kayıtları alınamadı: {fin_hata}")
    kayitlar: dict = {}
    for f in fin:
        k = (str(f.get("orderNumber")), str(f.get("barcode")))
        d = kayitlar.setdefault(k, {"satis": 0.0, "iade": 0.0, "komisyon": 0.0, "hakedis": 0.0,
                                    "oran": None, "odeme_tarihi": None, "kayit": 0})
        d["kayit"] += 1
        alacak, borc = float(f.get("credit") or 0), float(f.get("debt") or 0)
        if f.get("transactionType") == "Return":
            d["iade"] += borc or alacak
        else:
            d["satis"] += alacak
            d["oran"] = f.get("commissionRate", d["oran"])
        d["komisyon"] += float(f.get("commissionAmount") or 0) * (-1 if f.get("transactionType") == "Return" else 1)
        d["hakedis"] += float(f.get("sellerRevenue") or 0) * (-1 if f.get("transactionType") == "Return" else 1)
        if f.get("paymentDate"):
            d["odeme_tarihi"] = ms_tarih(f["paymentDate"]).isoformat()
    bugun = datetime.now(TZ).date()
    satirlar = []
    for p in sip:
        no, durum = str(p.get("orderNumber")), p.get("status", "")
        tarih = ms_tarih(p.get("orderDate"))
        if durum in IPTAL_DURUMLARI or not tarih or not (baslangic <= tarih <= bitis):
            continue
        teslim = ms_tarih(p.get("lastModifiedDate") or p.get("orderDate"))
        for ln in p.get("lines", []):
            barkod = str(ln.get("barcode"))
            adet = int(ln.get("quantity") or 1)
            beklenen_satis = float(ln.get("price") or 0) * adet
            k = kayitlar.get((no, barkod))
            sorunlar = []
            if durum == "Delivered" and not k and (bugun - teslim).days > a.hakedis_gecikme_gun:
                sorunlar.append(f"Teslim edildi ama {a.hakedis_gecikme_gun} günü geçti, hakediş kaydı yok")
            if k:
                if k["satis"] and abs(k["satis"] - beklenen_satis) > max(1, beklenen_satis * 0.01):
                    sorunlar.append(f"Satış tutarı farklı: sipariş {beklenen_satis:.2f} ₺, hakediş {k['satis']:.2f} ₺")
                u = a.urun_bul(ln.get("barcode"), ln.get("merchantSku"))
                beklenen_oran = al(ln, "commission", "commissionRate")  # sipariş anındaki teklif oranı
                if not beklenen_oran:
                    beklenen_oran = (u or {}).get("komisyon_orani")
                if beklenen_oran is None:
                    beklenen_oran = a.trendyol_komisyon_orani or None
                if beklenen_oran and k["oran"] is not None and float(k["oran"]) > float(beklenen_oran) + 0.05:
                    sorunlar.append(f"Kesilen komisyon oranı (%{k['oran']}) siparişteki/beklenen orandan (%{beklenen_oran}) yüksek")
                if durum in IADE_DURUMLARI and not k["iade"]:
                    sorunlar.append("Sipariş iade durumunda ama iade kaydı (komisyon iadesi) yok")
            yd, ulke, para = yurtdisi_mi(p)
            if para not in ("TRY", "TL"):
                sorunlar = [x for x in sorunlar if not x.startswith("Satış tutarı farklı")]
            satirlar.append({
                "yurtdisi": yd, "ulke": ulke, "para_birimi": para,
                "siparis_no": no, "tarih": tarih.isoformat(), "durum": durum, "urun": ln.get("productName", ""),
                "kod": barkod, "adet": adet, "beklenen_satis": round(beklenen_satis, 2),
                "hakedis_satis": round(k["satis"], 2) if k else None,
                "komisyon_orani": k["oran"] if k else None,
                "komisyon": round(abs(k["komisyon"]), 2) if k else None,
                "hakedis": round(k["hakedis"], 2) if k else None,
                "odeme_tarihi": k["odeme_tarihi"] if k else None,
                "odendi": bool(k and k["odeme_tarihi"] and k["odeme_tarihi"] <= bugun.isoformat()),
                "sorunlar": sorunlar,
            })
    satirlar.sort(key=lambda r: r["tarih"], reverse=True)
    satirlar.sort(key=lambda r: not r["sorunlar"])  # sorunlular üstte
    return {"satirlar": satirlar}


# --------------------------------------------------------------------------
# Ürünler, ayarlar, giderler, yedek
# --------------------------------------------------------------------------
class UrunGirdi(BaseModel):
    kod: str
    ad: str = ""
    kaynak: str = ""
    maliyet: float | None = None
    satis_fiyati: float | None = None
    komisyon_orani: float | None = None
    model_kodu: str | None = None
    beden: str | None = None


class GiderGirdi(BaseModel):
    tarih: date
    kategori: str = "Reklam"
    kanal: str = "Trendyol"
    aciklama: str = ""
    tutar: float


@app.get("/api/durum")
def durum(_=Depends(giris_kontrol)):
    return {"kalici_kayit": depo.kalici,
            "trendyol": bool(os.environ.get("TRENDYOL_API_KEY")),
            "ticimax": bool(os.environ.get("TICIMAX_UYE_KODU"))}


@app.get("/api/ayarlar")
def ayarlar_al(_=Depends(giris_kontrol)):
    return depo.ayar_al()


@app.put("/api/ayarlar")
def ayarlar_kaydet(ayar: dict, _=Depends(giris_kontrol)):
    depo.ayar_kaydet(ayar)
    return depo.ayar_al()


@app.get("/api/urunler")
def urunler_al(_=Depends(giris_kontrol)):
    urunler = depo.urunler()
    a = Ayar(depo.ayar_al(), urunler, date.today(), date.today(), depo.alis_fiyatlari())
    for u in urunler:
        r = alis_maliyeti(a, u, u["kod"])
        u["alis_maliyet"], u["alis_not"], u["alis_tur"] = (r if r else (None, "", ""))
    return urunler


class AlisYukleme(BaseModel):
    dosya_adi: str = ""
    veri: str  # base64


@app.post("/api/alis")
def alis_yukle(y: AlisYukleme, _=Depends(giris_kontrol)):
    """Alış fiyatı Excel'ini okur; her model + yaş aralığı için en son tarihli fiyatı kaydeder."""
    try:
        kayitlar, uyarilar = excel_oku(base64.b64decode(y.veri))
    except Exception as e:
        raise HTTPException(400, f"Excel okunamadı: {type(e).__name__}: {e}")
    if not kayitlar:
        raise HTTPException(400, "Dosyada alış satırı bulunamadı. Sayfalarda 'Model kodu ... Yaş ... Birim fiyatı' başlığı olmalı.")
    son = son_fiyatlar(kayitlar)
    meta = {"dosya": y.dosya_adi, "yuklenme": datetime.now(TZ).isoformat(timespec="minutes"),
            "satir": len(kayitlar), "model": len({kod_normal(x["model"]) for x in son}), "fiyat": len(son),
            "ilk_tarih": min(x["tarih"] for x in kayitlar), "son_tarih": max(x["tarih"] for x in kayitlar),
            "uyarilar": uyarilar[:20]}
    depo.alis_kaydet(son, meta)
    _onbellek.clear()
    return {**meta, **alis_ozet()}


def alis_ozet():
    """Ürün listesindeki kaç ürünün alış listesiyle eşleştiği."""
    urunler, alis = depo.urunler(), depo.alis_fiyatlari()
    a = Ayar(depo.ayar_al(), urunler, date.today(), date.today(), alis)
    eslesen_model = {}
    tam = yaklasik = 0
    for u in urunler:
        model = a.alis.model_bul(u.get("model_kodu"), u["kod"])
        if model:
            eslesen_model[model] = eslesen_model.get(model, 0) + 1
            r = a.alis.fiyat(model, u.get("beden"))
            if r and r[2] == "tam":
                tam += 1
            else:
                yaklasik += 1
    return {"urun_sayisi": len(urunler), "eslesen_urun": tam + yaklasik, "tam": tam, "yaklasik": yaklasik,
            "eslesen_model": len(eslesen_model), "model_urun": eslesen_model}


@app.get("/api/alis")
def alis_al(_=Depends(giris_kontrol)):
    return {"meta": depo.alis_meta(), "fiyatlar": depo.alis_fiyatlari(), **alis_ozet()}


@app.put("/api/urunler")
def urunler_kaydet(liste: list[UrunGirdi], _=Depends(giris_kontrol)):
    return {"kaydedilen": depo.urun_kaydet([u.model_dump() for u in liste])}


@app.delete("/api/urunler/{kod}")
def urun_sil(kod: str, _=Depends(giris_kontrol)):
    depo.urun_sil(kod)
    return {"silindi": kod}


@app.post("/api/urunler/trendyol-cek")
async def trendyol_katalog(_=Depends(giris_kontrol)):
    """Trendyol'daki onaylı ürünleri (ad, barkod, güncel satış fiyatı) ürün listesine aktarır. Maliyetlere dokunmaz."""
    sid, headers = trendyol_ayar()
    async with httpx.AsyncClient(headers=headers, timeout=60) as c:
        urunler, page = [], 0
        while True:
            r = await c.get(f"{TRENDYOL_BASE}/product/sellers/{sid}/products",
                            params={"approved": "true", "page": page, "size": 100})
            if r.status_code != 200:
                raise HTTPException(502, f"Trendyol hata {r.status_code}: {r.text[:300]}")
            d = r.json()
            urunler += d.get("content", [])
            page += 1
            if page >= d.get("totalPages", 0) or page > 100:
                break
    def beden_bul(u):
        for at in u.get("attributes") or []:
            ad = kucuk(at.get("attributeName") or "")
            if ad in ("yaş", "beden", "yaş grubu", "yas", "size"):
                return at.get("attributeValue")
        return u.get("size")
    alis = AlisListesi(await anyio.to_thread.run_sync(depo.alis_fiyatlari))

    def model_sec(u):
        # Alış listesindeki model koduna uyan alanı tercih et (önce model kodu, sonra stok kodu)
        for aday in (u.get("productMainId"), u.get("stockCode")):
            if aday and alis.model_bul(aday):
                return aday
        return u.get("productMainId") or u.get("stockCode")
    liste = [{"kod": u.get("barcode"), "ad": u.get("title"), "kaynak": "Trendyol", "satis_fiyati": u.get("salePrice"),
              "model_kodu": model_sec(u), "beden": beden_bul(u)}
             for u in urunler if u.get("barcode")]
    n = await anyio.to_thread.run_sync(lambda: depo.urun_kaydet(liste, sadece_bos_alanlar=True))
    return {"aktarilan": n}


@app.post("/api/urunler/komisyon-cek")
async def komisyon_cek(gun: int = 90, _=Depends(giris_kontrol)):
    """Son `gun` günün Trendyol hakediş (satış) kayıtlarından ve son 30 günün siparişlerinden
    her barkodun en güncel komisyon oranını bulup ürünlere yazar."""
    sid, headers = trendyol_ayar()
    bugun = datetime.now(TZ).date()
    oranlar: dict = {}

    def ekle(barkod, oran, tarih):
        if not barkod or oran in (None, "", 0):
            return
        k = str(barkod)
        if k not in oranlar or tarih >= oranlar[k][1]:
            oranlar[k] = (float(oran), tarih)

    hata = None
    async with httpx.AsyncClient(headers=headers, timeout=60) as c:
        for s_, e_ in gun_araliklari(bugun - timedelta(days=gun), bugun, 15):
            try:
                for f in await trendyol_sayfali(c, f"{TRENDYOL_BASE}/finance/che/sellers/{sid}/settlements",
                                                {"transactionType": "Sale", "startDate": s_, "endDate": e_}, size=1000):
                    t = ms_tarih(f.get("transactionDate") or f.get("orderDate"))
                    ekle(f.get("barcode"), f.get("commissionRate"), t.isoformat() if t else bugun.isoformat())
            except HTTPException as ex:
                hata = ex.detail
                break
        for s_, e_ in gun_araliklari(bugun - timedelta(days=30), bugun, 14):
            try:
                for p in await trendyol_sayfali(c, f"{TRENDYOL_BASE}/order/sellers/{sid}/orders",
                                                {"startDate": s_, "endDate": e_}):
                    t = ms_tarih(p.get("orderDate"))
                    if yurtdisi_mi(p)[0]:
                        continue
                    for ln in p.get("lines", []):
                        ekle(ln.get("barcode"), al(ln, "commission", "commissionRate"), t.isoformat() if t else bugun.isoformat())
            except HTTPException as ex:
                hata = hata or ex.detail
                break
    # Listede olmayan barkodları da ekle ki oranları kaybolmasın
    await anyio.to_thread.run_sync(lambda: depo.urun_kaydet(
        [{"kod": k, "kaynak": "Trendyol"} for k in oranlar], sadece_yeni=True))
    await anyio.to_thread.run_sync(lambda: depo.son_komisyon_yaz(oranlar))
    _onbellek.clear()
    return {"guncellenen": len(oranlar), "gun": gun, "hata": hata}


class KomisyonYukleme(BaseModel):
    dosya_adi: str = ""
    veri: str  # base64 xlsx


@app.post("/api/urunler/komisyon-yukle")
def komisyon_yukle(y: KomisyonYukleme, _=Depends(giris_kontrol)):
    """Trendyol panelinden indirilen bir Excel'den barkod + komisyon oranı okur.
    Barkod sütunu: 'barkod'/'barcode'; oran sütunu: adında 'komisyon' geçen ilk sütun (yüzde)."""
    import io
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(y.veri)), data_only=True, read_only=True)
    except Exception as e:
        raise HTTPException(400, f"Excel okunamadı: {e}")
    bugun = datetime.now(TZ).date().isoformat()
    oranlar, bulunan_sutun = {}, None
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        for i, r in enumerate(rows[:30]):
            hdr = [kucuk(str(h or "")).strip() for h in r]
            b = next((j for j, h in enumerate(hdr) if h in ("barkod", "barcode") or h.startswith("barkod")), None)
            # "komisyon oranı", "güncel komisyon", "komisyon (%)" ... tutar sütunlarını ("komisyon tutarı") atla
            k = next((j for j, h in enumerate(hdr) if "komisyon" in h and "tutar" not in h), None)
            if b is None or k is None:
                continue
            bulunan_sutun = f"{ws.title}: '{r[b]}' + '{r[k]}'"
            for row in rows[i + 1:]:
                if b >= len(row) or k >= len(row) or not row[b]:
                    continue
                v = row[k]
                if isinstance(v, str):
                    v = v.replace("%", "").replace(",", ".").strip()
                try:
                    oran = float(v)
                except (TypeError, ValueError):
                    continue
                if 0 < oran < 1:  # 0.19 gibi kesirli yazılmışsa
                    oran *= 100
                barkod = str(row[b]).strip()
                if barkod.endswith(".0"):
                    barkod = barkod[:-2]
                oranlar[barkod] = (round(oran, 2), bugun)
            break
    if not oranlar:
        raise HTTPException(400, "Dosyada barkod ve komisyon sütunu bulunamadı. Başlık satırında 'Barkod' ve "
                                 "adında 'Komisyon' geçen bir sütun olmalı.")
    depo.urun_kaydet([{"kod": k, "kaynak": "Trendyol"} for k in oranlar], sadece_yeni=True)
    depo.son_komisyon_yaz(oranlar)
    _onbellek.clear()
    return {"guncellenen": len(oranlar), "sutun": bulunan_sutun}


@app.get("/api/giderler")
def giderler_al(baslangic: date | None = None, bitis: date | None = None, _=Depends(giris_kontrol)):
    return depo.giderler(baslangic, bitis)


@app.post("/api/giderler")
def gider_ekle(g: GiderGirdi, _=Depends(giris_kontrol)):
    return depo.gider_ekle(g.model_dump())


@app.delete("/api/giderler/{gid}")
def gider_sil(gid: int, _=Depends(giris_kontrol)):
    depo.gider_sil(gid)
    return {"silindi": gid}


@app.get("/api/yedek")
def yedek_al(_=Depends(giris_kontrol)):
    return JSONResponse(depo.yedek(), headers={
        "Content-Disposition": f'attachment; filename="karlilik_yedek_{date.today()}.json"'})


@app.post("/api/yedek")
def yedek_yukle(veri: dict, _=Depends(giris_kontrol)):
    if "ayar" in veri:
        depo.ayar_kaydet(veri["ayar"])
    n = depo.urun_kaydet(veri.get("urunler", []))
    mevcut = {(g["tarih"], g["aciklama"], g["tutar"]) for g in depo.giderler()}
    g_n = 0
    for g in veri.get("giderler", []):
        if (g.get("tarih"), g.get("aciklama"), g.get("tutar")) not in mevcut:
            depo.gider_ekle(g); g_n += 1
    return {"urun": n, "gider": g_n}


@app.get("/api/ornek")
async def ornek(kaynak: str, gun: int = 7, _=Depends(giris_kontrol)):
    """Kurulum kontrolü: API'den gelen ham kaydın ilkini gösterir (alan adlarını görmek için)."""
    bit = datetime.now(TZ).date()
    bas = bit - timedelta(days=gun)
    if kaynak == "trendyol":
        sip, fin, fin_hata = await trendyol_siparisler(bas, bit)
        return {"siparis_sayisi": len(sip), "ilk_siparis": sip[:1], "finans_kayit": len(fin),
                "ilk_finans": fin[:1], "finans_hata": fin_hata}
    sip = await anyio.to_thread.run_sync(ticimax_siparisler_sync, bas, bit)
    return {"siparis_sayisi": len(sip), "ilk_siparis": sip[:1]}


@app.get("/saglik")
def saglik():
    return {"durum": "ok"}
