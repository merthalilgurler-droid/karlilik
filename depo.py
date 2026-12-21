"""
Ürün maliyetleri ve ayarların saklandığı yer.
DATABASE_URL tanımlıysa Postgres (Neon) kullanılır; yoksa geçici olarak yerel bir JSON dosyası.
(Render'ın ücretsiz paketinde yerel dosya her yeniden başlatmada silinir, bu yüzden DATABASE_URL önerilir.)
"""

import json
import os
import threading
from datetime import datetime

VARSAYILAN_AYAR = {
    "kurallar": [{"anahtar": "takım", "maliyet": 550}, {"anahtar": "eşofman alt", "maliyet": 200}],
    "varsayilan_maliyet": 0,
    "satis_kdv_orani": 10,
    "trendyol_kargo": 100,
    "trendyol_komisyon_orani": 0,
    "site_kargo": 100,
    "site_odeme_komisyonu": 0,
    "hedef_marj": 20,
    "kritik_marj": 10,
    "trendyol_hizmet_bedeli": 0,      # sipariş (gönderi) başı, KDV hariç
    "iade_kargo": 100,                # iade dönüş kargosu, sipariş başı
    "stopaj_orani": 1,                # %, KDV hariç satış üzerinden (Trendyol)
    "stopaj_kardan_dus": True,
    "site_stopaj": False,             # site satışlarında da (sanal POS) stopaj kesiliyorsa
    "hakedis_gecikme_gun": 30,        # teslimden bu kadar gün sonra hakediş kaydı yoksa uyar
}

URUN_ALANLARI = ["kod", "ad", "kaynak", "maliyet", "satis_fiyati", "komisyon_orani"]


def _sayi(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Depo:
    def __init__(self):
        self.url = os.environ.get("DATABASE_URL", "").strip()
        self.kalici = bool(self.url)
        self._kilit = threading.Lock()
        if self.kalici:
            self._pg_kur()
        else:
            self.dosya = os.environ.get("VERI_DOSYASI", os.path.join(os.path.dirname(__file__), "veri.json"))

    # ---------------- Postgres ----------------
    def _baglan(self):
        import psycopg
        return psycopg.connect(self.url, autocommit=True)

    def _pg_kur(self):
        with self._baglan() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS ayarlar (anahtar TEXT PRIMARY KEY, deger JSONB NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS giderler (
                id SERIAL PRIMARY KEY, tarih DATE NOT NULL, kategori TEXT, kanal TEXT,
                aciklama TEXT, tutar DOUBLE PRECISION NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS urunler (
                kod TEXT PRIMARY KEY, ad TEXT, kaynak TEXT,
                maliyet DOUBLE PRECISION, satis_fiyati DOUBLE PRECISION, komisyon_orani DOUBLE PRECISION,
                guncelleme TIMESTAMPTZ DEFAULT now())""")

    # ---------------- JSON yedek ----------------
    def _oku(self):
        try:
            with open(self.dosya, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {"ayar": {}, "urunler": {}, "giderler": []}

    def _yaz(self, veri):
        tmp = self.dosya + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(veri, f, ensure_ascii=False)
        os.replace(tmp, self.dosya)

    # ---------------- Ayarlar ----------------
    def ayar_al(self) -> dict:
        if self.kalici:
            with self._baglan() as c:
                r = c.execute("SELECT deger FROM ayarlar WHERE anahtar='genel'").fetchone()
            kayitli = r[0] if r else {}
        else:
            kayitli = self._oku().get("ayar", {})
        return {**VARSAYILAN_AYAR, **kayitli}

    def ayar_kaydet(self, ayar: dict):
        temiz = {k: ayar[k] for k in VARSAYILAN_AYAR if k in ayar}
        if self.kalici:
            from psycopg.types.json import Jsonb
            with self._baglan() as c:
                c.execute("""INSERT INTO ayarlar (anahtar, deger) VALUES ('genel', %s)
                             ON CONFLICT (anahtar) DO UPDATE SET deger = EXCLUDED.deger""", (Jsonb(temiz),))
        else:
            with self._kilit:
                v = self._oku(); v["ayar"] = temiz; self._yaz(v)

    # ---------------- Ürünler ----------------
    def urunler(self) -> list[dict]:
        if self.kalici:
            with self._baglan() as c:
                cur = c.execute(f"SELECT {', '.join(URUN_ALANLARI)} FROM urunler ORDER BY ad")
                return [dict(zip(URUN_ALANLARI, r)) for r in cur.fetchall()]
        return sorted(self._oku()["urunler"].values(), key=lambda u: (u.get("ad") or "").lower())

    def urun_kaydet(self, liste: list[dict], sadece_yeni=False, sadece_bos_alanlar=False):
        """Ürünleri ekler/günceller.
        sadece_yeni: var olan ürünlere dokunma (siparişlerden otomatik eklerken).
        sadece_bos_alanlar: var olan üründe yalnızca boş alanları doldur (katalog çekerken)."""
        temiz = []
        for u in liste:
            kod = str(u.get("kod") or "").strip()
            if not kod:
                continue
            temiz.append({"kod": kod, "ad": (u.get("ad") or "").strip(), "kaynak": u.get("kaynak") or "",
                          "maliyet": _sayi(u.get("maliyet")), "satis_fiyati": _sayi(u.get("satis_fiyati")),
                          "komisyon_orani": _sayi(u.get("komisyon_orani"))})
        if not temiz:
            return 0
        if self.kalici:
            if sadece_yeni:
                guncelle = "DO NOTHING"
            elif sadece_bos_alanlar:
                guncelle = """DO UPDATE SET
                    ad = COALESCE(NULLIF(urunler.ad, ''), EXCLUDED.ad),
                    satis_fiyati = COALESCE(EXCLUDED.satis_fiyati, urunler.satis_fiyati),
                    maliyet = COALESCE(urunler.maliyet, EXCLUDED.maliyet),
                    komisyon_orani = COALESCE(urunler.komisyon_orani, EXCLUDED.komisyon_orani)"""
            else:
                guncelle = """DO UPDATE SET ad=EXCLUDED.ad, kaynak=EXCLUDED.kaynak, maliyet=EXCLUDED.maliyet,
                    satis_fiyati=EXCLUDED.satis_fiyati, komisyon_orani=EXCLUDED.komisyon_orani, guncelleme=now()"""
            with self._baglan() as c:
                with c.cursor() as cur:
                    cur.executemany(
                        f"""INSERT INTO urunler (kod, ad, kaynak, maliyet, satis_fiyati, komisyon_orani)
                            VALUES (%(kod)s, %(ad)s, %(kaynak)s, %(maliyet)s, %(satis_fiyati)s, %(komisyon_orani)s)
                            ON CONFLICT (kod) {guncelle}""", temiz)
            return len(temiz)
        with self._kilit:
            v = self._oku()
            for u in temiz:
                eski = v["urunler"].get(u["kod"])
                if eski and sadece_yeni:
                    continue
                if eski and sadece_bos_alanlar:
                    eski["ad"] = eski.get("ad") or u["ad"]
                    if u["satis_fiyati"] is not None:
                        eski["satis_fiyati"] = u["satis_fiyati"]
                    for a in ("maliyet", "komisyon_orani"):
                        if eski.get(a) is None:
                            eski[a] = u[a]
                    continue
                v["urunler"][u["kod"]] = u
            self._yaz(v)
        return len(temiz)

    def urun_sil(self, kod: str):
        if self.kalici:
            with self._baglan() as c:
                c.execute("DELETE FROM urunler WHERE kod=%s", (kod,))
        else:
            with self._kilit:
                v = self._oku(); v["urunler"].pop(kod, None); self._yaz(v)

    # ---------------- Giderler (reklam, ambalaj vb.) ----------------
    def giderler(self, bas=None, bit=None) -> list[dict]:
        if self.kalici:
            q, p = "SELECT id, tarih, kategori, kanal, aciklama, tutar FROM giderler", []
            if bas and bit:
                q += " WHERE tarih BETWEEN %s AND %s"; p = [bas, bit]
            with self._baglan() as c:
                rows = c.execute(q + " ORDER BY tarih DESC, id DESC", p).fetchall()
            return [{"id": r[0], "tarih": r[1].isoformat(), "kategori": r[2], "kanal": r[3],
                     "aciklama": r[4], "tutar": r[5]} for r in rows]
        g = self._oku().get("giderler", [])
        if bas and bit:
            g = [x for x in g if str(bas) <= x["tarih"] <= str(bit)]
        return sorted(g, key=lambda x: (x["tarih"], x["id"]), reverse=True)

    def gider_ekle(self, g: dict) -> dict:
        kayit = {"tarih": str(g["tarih"]), "kategori": g.get("kategori") or "Diğer",
                 "kanal": g.get("kanal") or "Genel", "aciklama": g.get("aciklama") or "",
                 "tutar": float(g["tutar"])}
        if self.kalici:
            with self._baglan() as c:
                r = c.execute("""INSERT INTO giderler (tarih, kategori, kanal, aciklama, tutar)
                                 VALUES (%(tarih)s, %(kategori)s, %(kanal)s, %(aciklama)s, %(tutar)s) RETURNING id""",
                              kayit).fetchone()
            return {"id": r[0], **kayit}
        with self._kilit:
            v = self._oku(); g_l = v.setdefault("giderler", [])
            kayit["id"] = max([x["id"] for x in g_l], default=0) + 1
            g_l.append(kayit); self._yaz(v)
        return kayit

    def gider_sil(self, gid: int):
        if self.kalici:
            with self._baglan() as c:
                c.execute("DELETE FROM giderler WHERE id=%s", (gid,))
        else:
            with self._kilit:
                v = self._oku(); v["giderler"] = [x for x in v.get("giderler", []) if x["id"] != gid]; self._yaz(v)

    def yedek(self) -> dict:
        return {"tarih": datetime.now().isoformat(timespec="seconds"),
                "ayar": self.ayar_al(), "urunler": self.urunler(), "giderler": self.giderler()}
