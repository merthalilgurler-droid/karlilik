# Monereal Kârlılık Paneli: Kurulum ve Güncelleme

## A. Zaten kurduysan: güncelleme (sürüm 7)
1. GitHub'da `karlilik` deposunu aç → **Add file → Upload files**
2. Zip'ten çıkan klasörün içindekileri sürükle: `app.py`, `depo.py`, `alis.py`, `requirements.txt`, `KURULUM.md` ve `static` klasörü
   (Aynı adlı dosyalar otomatik olarak yenisiyle değiştirilir.)
3. **Commit changes** → Render birkaç dakika içinde yeni sürümü kendiliğinden kurar
4. Aşağıdaki **B. Veritabanı (Neon)** adımını yap

## B. Veritabanı (Neon): maliyetlerin kalıcı saklanması için
1. **neon.com** → **Sign up** (Google veya GitHub hesabınla girebilirsin, kart istemez)
2. İlk projeyi oluştururken:
   - Project name: `karlilik`
   - Region: **Europe (Frankfurt)** (Render'la aynı bölge olsun)
3. Proje açılınca **Connect** butonuna bas. Çıkan bağlantı adresini kopyala.
   `postgresql://...neon.tech/neondb?sslmode=require` gibi başlar.
4. Render → `karlilik` servisi → **Environment** → **Edit** → **Add Environment Variable**
   - Key: `DATABASE_URL`
   - Value: kopyaladığın adres
5. **Save Changes**. Servis yeniden başlar.

Bu adres veritabanının şifresini içerir; kimseyle paylaşma, sadece Render'a gir.

Panelin üstünde kırmızı "Veritabanı bağlı değil" uyarısı görünmüyorsa bağlantı tamamdır.

## C. İlk kurulum (sıfırdan)
1. GitHub → **+ → New repository** → ad: `karlilik`, **Private** → Create
2. "uploading an existing file" → klasörün içindekileri sürükle → **Commit changes**
3. Render → **New → Web Service** → GitHub → `karlilik` → Connect
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
4. Environment Variables:

| Key | Ne yazılacak |
|---|---|
| `PANEL_KULLANICI` | Panel giriş adı |
| `PANEL_SIFRE` | Panel giriş şifresi |
| `TRENDYOL_SATICI_ID` | Trendyol Satıcı ID |
| `TRENDYOL_API_KEY` | Trendyol API Key |
| `TRENDYOL_API_SECRET` | Trendyol API Secret |
| `TICIMAX_DOMAIN` | `https://www.monereal.com` |
| `TICIMAX_UYE_KODU` | Ticimax WS yetki kodu |
| `DATABASE_URL` | Neon bağlantı adresi (B adımı) |

## Panel nasıl kullanılır
Sağ üstten tarih aralığını ve kanalları seç; tüm sayfalar bu aralığa göre hesaplanır.

- **Özet:** Tüm giderler düşülmüş net kâr, ciro, sipariş, ortalama sipariş kârı, iade oranı; günlük ciro/kâr grafiği, cirodan net kâra döküm, en çok ve en az kâr getiren ürünler, kanal karşılaştırması.
- **Siparişler:** Sipariş, ürün, gün ve kanal bazında tablo. İadeler kırmızı etiketle görünür (gidiş + dönüş kargosu zarar olarak yazılır). Excel'e aktarılabilir.
- **Kritik marj uyarıları:** Marjı kritik eşiğin altındaki siparişler (olası nedeniyle), güncel fiyatıyla hedefin altında kalan ürünler ve önerilen fiyat, maliyeti girilmemiş satılan ürünler.
- **Ürünler ve fiyatlar:** Ürün bazında maliyet, satış fiyatı, komisyon; fiyat hesaplayıcı.
  - **Alış fiyatı listesi:** Sevkiyat Excel'ini (her sayfa bir sevkiyat: tarih + Model kodu / Yaş / Miktar / Birim fiyatı) "Excel yükle" ile yükle. Her model ve yaş aralığı için en son tarihli fiyat maliyet olur. Ürün, Trendyol'daki model kodu (veya stok kodu) ve yaş bedeniyle eşleştirilir. Yeni sevkiyat ekledikçe dosyanın tamamını yeniden yükle.
  - Maliyet sırası: ürüne elle girilen maliyet › alış listesi › kelime kuralı › varsayılan.
- **Yurt dışı siparişler:** Trendyol'un mikro ihracat olarak işaretlediği siparişler KDV'siz (%0) hesaplanır, 🌍 ülke rozetiyle gösterilir ve kanal karşılaştırmasında "Trendyol · Yurt dışı" olarak ayrı satırda çıkar. Yurt dışı kargo tutarı ve stopaj Ayarlar'dan ayarlanır.
- **Değişken komisyon:** Her sipariş kendi oranıyla hesaplanır. Sıra: Trendyol hakediş kaydındaki gerçek kesinti › siparişte gelen komisyon oranı (o haftanın teklifi) › ürüne girilen oran › varsayılan. Ürünler sayfasında her ürüne son siparişindeki oran otomatik yazılır. **"Komisyonları Trendyol'dan çek"** butonu son 90 günün satış kayıtlarından her ürünün güncel oranını alır; satışı olmayan ürünler için Trendyol panelinden indirdiğin barkod + komisyon listesini **"Komisyon Excel'i yükle"** ile ekleyebilirsin. "Komisyon teklifi karşılaştır" aracıyla haftalık teklifteki seçenekleri (fiyat sınırı + oran) yan yana karşılaştırabilirsin.
- **Giderler:** Reklam, ambalaj gibi siparişe bağlı olmayan giderler. Özetteki net kârdan düşülür.
- **Hakediş kontrolü:** Trendyol'un hakediş kayıtlarını siparişlerle karşılaştırır: satış tutarı farkı, beklenenden yüksek komisyon oranı, iade edilip komisyonu geri gelmeyen sipariş, teslim edildiği halde hakediş kaydı oluşmayan sipariş. Ödeme tarihlerini de gösterir.
- **Ayarlar:** Komisyon, kargo, platform hizmet bedeli, iade kargosu, stopaj (%1, KDV hariç satıştan), hedef ve kritik marj, kelime kuralları, yedek.

**İlk iş:** Ayarlar'a Trendyol'daki kategori komisyon oranını ve faturandaki sipariş başı platform hizmet bedelini gir.

## İlk kontrol
Kurulumdan sonra şu adreslerin çıktısını Claude'a gönder (şifre içermez):
- `.../api/ornek?kaynak=trendyol`
- `.../api/ornek?kaynak=ticimax`
