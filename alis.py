"""
Alış fiyatı listesi (Excel) okuma ve ürünle eşleştirme.

Beklenen yapı: her sayfa bir sevkiyat; sayfada bir tarih hücresi ve
"Model kodu | ... | Yaş | Miktar | Birim fiyatı | Tutar" başlıklı bir tablo.
Her (model, yaş aralığı) için EN SON tarihli birim fiyat alınır.

Excel yaş aralıklarını sayıya çevirmiş olabilir: "7-10" -> 7.1, "9-12" -> 9.12, "13-16" -> 13.16.
"""

import io
import re
from datetime import date, datetime

TR = str.maketrans("ÇĞİIÖŞÜçğıiöşü", "CGIIOSUCGIIOSU")


def kod_normal(s) -> str:
    """Model/stok kodlarını karşılaştırılabilir hale getirir: büyük harf, Türkçe harfsiz, tek tip ayraç."""
    s = str(s or "").translate(TR).upper().strip()
    s = re.sub(r"[\s_./]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


def yas_coz(v) -> tuple[int | None, int | None, str]:
    """Excel'deki yaş değerini (min, max, metin) olarak çözer."""
    if v is None:
        return None, None, ""
    if isinstance(v, str):
        m = re.findall(r"\d+", v)
        if len(m) >= 2:
            a, b = int(m[0]), int(m[1])
            return a, b, f"{a}-{b}"
        if len(m) == 1:
            return int(m[0]), int(m[0]), m[0]
        return None, None, v.strip().upper()  # ör. S-XL
    if isinstance(v, (int, float)):
        metin = f"{v:.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
        if "." not in metin:
            return int(v), int(v), metin
        a_s, b_s = metin.split(".")
        a, b = int(a_s), int(b_s)
        if b < a:          # 7.1 aslında 7-10, 6.1 -> 6-10
            b *= 10
        return a, b, f"{a}-{b}"
    return None, None, str(v)


def excel_oku(veri: bytes) -> tuple[list[dict], list[str]]:
    """Excel'deki tüm sevkiyat satırlarını döndürür."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(veri), data_only=True, read_only=True)
    kayitlar, uyarilar = [], []
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        tarih, baslik, sutun = None, None, None
        for i, r in enumerate(rows):
            if tarih is None:
                for v in r:
                    if isinstance(v, datetime):
                        tarih = v.date(); break
                    if isinstance(v, date):
                        tarih = v; break
            hdr = [kod_normal(h).lower() for h in r]
            if any(h.startswith("model-kodu") for h in hdr):
                try:
                    sutun = {
                        "kod": next(j for j, h in enumerate(hdr) if h.startswith("model-kodu")),
                        "ad": next((j for j, h in enumerate(hdr) if h.startswith("model-adi")), None),
                        "yas": next(j for j, h in enumerate(hdr) if h.startswith("yas")),
                        "fiyat": next(j for j, h in enumerate(hdr) if h.startswith("birim")),
                        "miktar": next((j for j, h in enumerate(hdr) if h.startswith("miktar")), None),
                    }
                    baslik = i
                except StopIteration:
                    pass
                break
        if baslik is None:
            uyarilar.append(f"{ws.title}: başlık satırı bulunamadı, atlandı")
            continue
        if tarih is None:
            uyarilar.append(f"{ws.title}: tarih bulunamadı, atlandı")
            continue
        for r in rows[baslik + 1:]:
            kod = r[sutun["kod"]] if sutun["kod"] < len(r) else None
            fiyat = r[sutun["fiyat"]] if sutun["fiyat"] < len(r) else None
            if not isinstance(kod, str) or not kod.strip() or not isinstance(fiyat, (int, float)):
                continue
            # Model adı bazen kod sütununun hemen yanında, bazen "Model adı" sütununda
            ad = ""
            for j in [sutun["kod"] + 1, sutun["ad"]]:
                if j is not None and j < len(r) and isinstance(r[j], str) and r[j].strip():
                    ad = r[j].strip(); break
            ymin, ymax, ymetin = yas_coz(r[sutun["yas"]] if sutun["yas"] < len(r) else None)
            kayitlar.append({"sayfa": ws.title, "tarih": tarih.isoformat(), "model": kod.strip(), "ad": ad,
                             "yas_min": ymin, "yas_max": ymax, "yas": ymetin, "fiyat": float(fiyat)})
    return kayitlar, uyarilar


def son_fiyatlar(kayitlar: list[dict]) -> list[dict]:
    """Her (model, yaş aralığı) için en son tarihli fiyat. Aynı gün birden fazlaysa sonraki sayfa geçerli."""
    son: dict = {}
    for k in kayitlar:  # sayfa sırasıyla
        anahtar = (kod_normal(k["model"]), k["yas"])
        if anahtar not in son or k["tarih"] >= son[anahtar]["tarih"]:
            son[anahtar] = k
    return sorted(son.values(), key=lambda x: (x["model"], x["yas_min"] or 0))


# ---------------------------------------------------------------------------
# Eşleştirme
# ---------------------------------------------------------------------------
def _taban(kod: str) -> str:
    return re.sub(r"-TK$", "", kod)


class AlisListesi:
    def __init__(self, satirlar: list[dict]):
        self.modeller: dict[str, list[dict]] = {}
        for s in satirlar:
            self.modeller.setdefault(kod_normal(s["model"]), []).append(s)
        tabanlar: dict[str, set] = {}
        for m in self.modeller:
            tabanlar.setdefault(_taban(m), set()).add(m)
        # "-TK" eki olmadan da tek bir modele karşılık geliyorsa kabul et
        self.taban = {t: next(iter(ms)) for t, ms in tabanlar.items() if len(ms) == 1}
        self.uzunluk_sirali = sorted(self.modeller, key=len, reverse=True)

    def model_bul(self, *adaylar) -> str | None:
        temiz = [kod_normal(a) for a in adaylar if a]
        for c in temiz:                      # 1) birebir
            if c in self.modeller:
                return c
        for c in temiz:                      # 2) "-TK" olmadan birebir
            if _taban(c) in self.taban:
                return self.taban[_taban(c)]
        for c in temiz:                      # 3) stok kodu model koduyla başlıyor / içeriyor
            for m in self.uzunluk_sirali:
                if re.search(rf"(^|-){re.escape(m)}(-|$)", c):
                    return m
            for t, m in self.taban.items():
                if len(t) >= 5 and re.search(rf"(^|-){re.escape(t)}(-|$)", c):
                    return m
        return None

    def fiyat(self, model: str, beden: str | None) -> tuple[float, str, str] | None:
        """(fiyat, açıklama, tür) — tür: 'tam' (yaş aralığı tuttu) veya 'yaklasik'."""
        bantlar = self.modeller.get(model)
        if not bantlar:
            return None
        yas = None
        if beden:
            m = re.search(r"\d+", str(beden))
            yas = int(m.group()) if m else None
        if yas is not None:
            uyan = [b for b in bantlar if b["yas_min"] is not None and b["yas_min"] <= yas <= (b["yas_max"] or b["yas_min"])]
            if uyan:
                b = max(uyan, key=lambda x: x["tarih"])
                return b["fiyat"], f"{b['model']} {b['yas']} yaş · {b['tarih']}", "tam"
        elif beden:
            uyan = [b for b in bantlar if b["yas"] and b["yas"] == kod_normal(beden)]
            if uyan:
                b = max(uyan, key=lambda x: x["tarih"])
                return b["fiyat"], f"{b['model']} {b['yas']} · {b['tarih']}", "tam"
        # Beden bilinmiyor / tutmadı: en son sevkiyattaki en yüksek fiyat (temkinli)
        son_tarih = max(b["tarih"] for b in bantlar)
        b = max((x for x in bantlar if x["tarih"] == son_tarih), key=lambda x: x["fiyat"])
        neden = "beden bilinmiyor" if not beden else f"'{beden}' için yaş aralığı yok"
        return b["fiyat"], f"{b['model']} en yüksek ({neden}) · {b['tarih']}", "yaklasik"
