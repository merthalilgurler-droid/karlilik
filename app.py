"""
Monereal Kârlılık Paneli
Trendyol ve Ticimax (monereal.com) siparişlerini çekip sipariş bazında net kârı hesaplar.

Ayarlar Render'da "Environment Variables" bölümüne girilir (kodun içine ŞİFRE/ANAHTAR YAZILMAZ):
  PANEL_KULLANICI      Panel giriş kullanıcı adı (ör. admin)
  PANEL_SIFRE          Panel giriş şifresi
  TRENDYOL_SATICI_ID   Trendyol Satıcı ID
  TRENDYOL_API_KEY     Trendyol API Key
  TRENDYOL_API_SECRET  Trendyol API Secret
  TICIMAX_DOMAIN       ör. https://www.monereal.com
  TICIMAX_UYE_KODU     Ticimax WS Yetki Kodu
"""

import base64
import os
import secrets
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

TZ = ZoneInfo("Europe/Istanbul")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Monereal Kârlılık Paneli")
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
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Kullanıcı adı veya şifre hatalı",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


# --------------------------------------------------------------------------
# Hesap ayarları (panelden gönderilir)
# --------------------------------------------------------------------------
class MaliyetKurali(BaseModel):
    anahtar: str          # ürün adında / barkodda / stok kodunda geçen kelime
    maliyet: float        # adet başı maliyet (KDV'siz)


class HesapIstegi(BaseModel):
    baslangic: date
    bitis: date
    kaynaklar: list[str] = ["trendyol", "ticimax"]
    kurallar: list[MaliyetKurali] = [
        MaliyetKurali(anahtar="takım", maliyet=550),
        MaliyetKurali(anahtar="eşofman alt", maliyet=200),
    ]
    varsayilan_maliyet: float = 0
    satis_kdv_orani: float = 10          # %; ürün satırında oran gelmezse kullanılır
    trendyol_kargo: float = 100          # sipariş başı
    trendyol_komisyon_orani: float = 0   # %; finans kaydı bulunamazsa kullanılır
    site_kargo: float = 100              # sipariş başı (monereal.com)
    site_odeme_komisyonu: float = 0      # % (sanal POS vb.)


def kucuk(s: str) -> str:
    return (s or "").replace("I", "ı").replace("İ", "i").lower()


def maliyet_bul(istek: HesapIstegi, *metinler) -> tuple[float, bool]:
    birlesik = kucuk(" ".join(str(m or "") for m in metinler))
    for k in istek.kurallar:
        if k.anahtar and kucuk(k.anahtar) in birlesik:
            return k.maliyet, True
    return istek.varsayilan_maliyet, False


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


# --------------------------------------------------------------------------
# Trendyol
# --------------------------------------------------------------------------
TRENDYOL_BASE = "https://apigw.trendyol.com/integration"
IPTAL_DURUMLARI = {"Cancelled", "UnSupplied", "Returned", "UnDelivered"}


def trendyol_ayar():
    sid = os.environ.get("TRENDYOL_SATICI_ID")
    key = os.environ.get("TRENDYOL_API_KEY")
    sec = os.environ.get("TRENDYOL_API_SECRET")
    if not (sid and key and sec):
        raise HTTPException(400, "Trendyol bilgileri (TRENDYOL_SATICI_ID / API_KEY / API_SECRET) ayarlanmamış.")
    token = base64.b64encode(f"{key}:{sec}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "User-Agent": f"{sid} - SelfIntegration"}
    return sid, headers


async def trendyol_sayfali(client, url, params):
    sonuc, page = [], 0
    while True:
        r = await client.get(url, params={**params, "page": page, "size": 200})
        if r.status_code != 200:
            raise HTTPException(502, f"Trendyol hata {r.status_code}: {r.text[:300]}")
        data = r.json()
        sonuc.extend(data.get("content", []))
        page += 1
        if page >= data.get("totalPages", 0):
            return sonuc


async def trendyol_siparisler(bas: date, bit: date):
    sid, headers = trendyol_ayar()
    async with httpx.AsyncClient(headers=headers, timeout=60) as c:
        siparisler = []
        for s, e in gun_araliklari(bas, bit, 14):
            siparisler += await trendyol_sayfali(
                c, f"{TRENDYOL_BASE}/order/sellers/{sid}/orders",
                {"startDate": s, "endDate": e, "orderByField": "PackageLastModifiedDate",
                 "orderByDirection": "DESC"})
        # Gerçek kesilen komisyon için finans (hakediş) kayıtları
        finans = []
        for s, e in gun_araliklari(bas, bit + timedelta(days=30), 15):
            try:
                finans += await trendyol_sayfali(
                    c, f"{TRENDYOL_BASE}/finance/che/sellers/{sid}/settlements",
                    {"transactionType": "Sale", "startDate": s, "endDate": e})
            except HTTPException:
                break  # finans servisi yetkisi yoksa tahmini komisyonla devam
    return siparisler, finans


def trendyol_hesapla(siparisler, finans, istek: HesapIstegi):
    # (siparişNo, barkod) -> komisyon tutarı
    komisyon = {}
    for f in finans:
        k = (str(f.get("orderNumber")), str(f.get("barcode")))
        komisyon[k] = komisyon.get(k, 0) + abs(float(f.get("commissionAmount") or 0))

    gorulen, satirlar = set(), []
    for p in siparisler:
        no = str(p.get("orderNumber"))
        if p.get("status") in IPTAL_DURUMLARI:
            continue
        tarih = datetime.fromtimestamp((p.get("orderDate") or 0) / 1000, TZ).date()
        if not (istek.baslangic <= tarih <= istek.bitis):
            continue
        ilk_paket = no not in gorulen
        gorulen.add(no)
        lines = p.get("lines", [])
        for i, ln in enumerate(lines):
            adet = int(ln.get("quantity") or 1)
            # price: indirim sonrası birim satış fiyatı (KDV dahil)
            birim = float(al(ln, "price", varsayilan=0) or 0)
            if not birim:
                birim = float(ln.get("amount") or 0) - float(ln.get("discount") or 0) / max(adet, 1)
            brut = birim * adet
            kdv = float(al(ln, "vatBaseAmount", varsayilan=istek.satis_kdv_orani))
            net = brut / (1 + kdv / 100)
            ad = ln.get("productName", "")
            mal_birim, eslesti = maliyet_bul(istek, ad, ln.get("barcode"), ln.get("merchantSku"))
            kom = komisyon.get((no, str(ln.get("barcode"))))
            kom_tahmini = kom is None
            if kom is None:
                kom = brut * istek.trendyol_komisyon_orani / 100
            kargo = istek.trendyol_kargo if (ilk_paket and i == 0) else 0
            satirlar.append(satir("Trendyol", no, tarih, ad, ln.get("barcode") or ln.get("merchantSku"),
                                  adet, brut, net, mal_birim * adet, kom, kargo, eslesti, kom_tahmini))
    return satirlar


# --------------------------------------------------------------------------
# Ticimax (monereal.com)
# --------------------------------------------------------------------------
TICIMAX_IPTAL_SIPARIS = {8, 9}       # İptal Edildi, İade Edildi
TICIMAX_IPTAL_ODEME = {2, 3, 4}      # Hatalı, İade, İptal


def ticimax_client():
    domain = os.environ.get("TICIMAX_DOMAIN", "").rstrip("/")
    uye = os.environ.get("TICIMAX_UYE_KODU")
    if not (domain and uye):
        raise HTTPException(400, "Ticimax bilgileri (TICIMAX_DOMAIN / TICIMAX_UYE_KODU) ayarlanmamış.")
    from zeep import Client
    from zeep.transports import Transport
    client = Client(f"{domain}/Servis/SiparisServis.svc?wsdl", transport=Transport(timeout=60))
    return client, uye


def ticimax_siparisler_sync(bas: date, bit: date):
    from zeep.helpers import serialize_object
    client, uye = ticimax_client()
    filtre = {
        "EntegrasyonAktarildi": -1, "OdemeDurumu": -1, "OdemeTipi": -1,
        "SiparisDurumu": -1, "SiparisID": -1, "UyeID": -1,
        "SiparisTarihiBas": datetime.combine(bas, time.min),
        "SiparisTarihiSon": datetime.combine(bit, time.max),
    }
    sonuc, index = [], 0
    while True:
        sayfa = {"BaslangicIndex": index, "KayitSayisi": 100,
                 "SiralamaDegeri": "ID", "SiralamaYonu": "DESC"}
        r = serialize_object(client.service.SelectSiparis(UyeKodu=uye, f=filtre, s=sayfa)) or []
        sonuc.extend(r)
        if len(r) < 100:
            break
        index += 100
    # Ürünler siparişin içinde gelmiyorsa ayrıca çek
    for s in sonuc:
        urunler = al(s, "Urunler", "SiparisUrunler")
        if isinstance(urunler, dict):  # zeep bazen {"WebSiparisUrun": [...]} döndürür
            urunler = next(iter(urunler.values()), [])
        if not urunler:
            sid = al(s, "ID", "SiparisID")
            urunler = serialize_object(client.service.SelectSiparisUrun(UyeKodu=uye, siparisId=sid)) or []
        s["_urunler"] = urunler
    return sonuc


def sayi(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def ticimax_hesapla(siparisler, istek: HesapIstegi):
    satirlar = []
    for s in siparisler:
        if sayi(al(s, "SiparisDurumu", "Durum")) in TICIMAX_IPTAL_SIPARIS:
            continue
        if sayi(al(s, "OdemeDurumu")) in TICIMAX_IPTAL_ODEME:
            continue
        no = str(al(s, "SiparisNo", "SiparisKodu", "ID", varsayilan=""))
        t = al(s, "SiparisTarihi", "Tarih")
        tarih = t.date() if isinstance(t, datetime) else istek.baslangic
        for i, u in enumerate(s.get("_urunler", [])):
            adet = float(al(u, "Adet", varsayilan=1))
            tutar = float(al(u, "Tutar", "SatisFiyati", "Fiyat", varsayilan=0))
            kdv_tutari = float(al(u, "KdvTutari", varsayilan=0) or 0)
            kdv_orani = float(al(u, "KdvOrani", varsayilan=istek.satis_kdv_orani))
            # Ticimax'ta Tutar KDV hariç, KdvTutari ayrı gelir (kayıt servisindeki yapı).
            # Gerçek veride farklıysa /api/ornek ile kontrol edilip burası düzeltilir.
            if kdv_tutari:
                net = tutar * adet
                brut = (tutar + kdv_tutari) * adet
            else:
                brut = tutar * adet
                net = brut / (1 + kdv_orani / 100)
            ad = al(u, "UrunAdi", "Tanim", "Ad", varsayilan="")
            kod = al(u, "StokKodu", "Barkod", "UrunID", varsayilan="")
            mal_birim, eslesti = maliyet_bul(istek, ad, kod, u.get("Barkod"))
            kom = brut * istek.site_odeme_komisyonu / 100
            kargo = istek.site_kargo if i == 0 else 0
            satirlar.append(satir("monereal.com", no, tarih, ad, kod, adet, brut, net,
                                  mal_birim * adet, kom, kargo, eslesti, istek.site_odeme_komisyonu > 0))
    return satirlar


# --------------------------------------------------------------------------
# Ortak
# --------------------------------------------------------------------------
def satir(kaynak, no, tarih, ad, kod, adet, brut, net, maliyet, komisyon, kargo, eslesti, kom_tahmini):
    kar = net - maliyet - komisyon - kargo
    return {
        "kaynak": kaynak, "siparis_no": no, "tarih": tarih.isoformat(), "urun": ad, "kod": kod,
        "adet": adet, "satis_kdv_dahil": round(brut, 2), "satis_kdv_haric": round(net, 2),
        "kdv": round(brut - net, 2), "maliyet": round(maliyet, 2), "komisyon": round(komisyon, 2),
        "kargo": round(kargo, 2), "kar": round(kar, 2),
        "marj": round(kar / brut * 100, 1) if brut else 0,
        "maliyet_eslesti": eslesti, "komisyon_tahmini": kom_tahmini,
    }


@app.get("/")
def anasayfa(_=Depends(giris_kontrol)):
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


@app.post("/api/hesapla")
async def hesapla(istek: HesapIstegi, _=Depends(giris_kontrol)):
    if istek.bitis < istek.baslangic:
        raise HTTPException(400, "Bitiş tarihi başlangıçtan önce olamaz.")
    if (istek.bitis - istek.baslangic).days > 92:
        raise HTTPException(400, "En fazla 3 aylık aralık seçebilirsin.")
    satirlar, hatalar = [], []
    if "trendyol" in istek.kaynaklar:
        try:
            sip, fin = await trendyol_siparisler(istek.baslangic, istek.bitis)
            satirlar += trendyol_hesapla(sip, fin, istek)
        except HTTPException as e:
            hatalar.append(f"Trendyol: {e.detail}")
    if "ticimax" in istek.kaynaklar:
        try:
            import anyio
            sip = await anyio.to_thread.run_sync(ticimax_siparisler_sync, istek.baslangic, istek.bitis)
            satirlar += ticimax_hesapla(sip, istek)
        except HTTPException as e:
            hatalar.append(f"monereal.com: {e.detail}")
        except Exception as e:  # SOAP hataları
            hatalar.append(f"monereal.com: {type(e).__name__}: {str(e)[:300]}")
    satirlar.sort(key=lambda r: r["tarih"], reverse=True)
    return {"satirlar": satirlar, "hatalar": hatalar}


@app.get("/api/ornek")
async def ornek(kaynak: str, gun: int = 7, _=Depends(giris_kontrol)):
    """Kurulum kontrolü: API'den gelen ham kaydın ilkini gösterir (alan adlarını görmek için)."""
    bit = datetime.now(TZ).date()
    bas = bit - timedelta(days=gun)
    if kaynak == "trendyol":
        sip, fin = await trendyol_siparisler(bas, bit)
        return {"siparis_sayisi": len(sip), "ilk_siparis": sip[:1], "finans_kayit": len(fin), "ilk_finans": fin[:1]}
    import anyio
    sip = await anyio.to_thread.run_sync(ticimax_siparisler_sync, bas, bit)
    return {"siparis_sayisi": len(sip), "ilk_siparis": sip[:1]}


@app.get("/saglik")
def saglik():
    return {"durum": "ok"}
