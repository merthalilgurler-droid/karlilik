# Monereal Kârlılık Paneli: Kurulum

## 1. Dosyaları GitHub'a yükle
1. github.com → sağ üstte **+** → **New repository**
2. Repository name: `karlilik`, **Private** seç → **Create repository**
3. Açılan sayfada **"uploading an existing file"** bağlantısına tıkla
4. Zip'ten çıkardığın **karlilik klasörünün içindekileri** (app.py, requirements.txt, static klasörü, KURULUM.md) sürükleyip bırak
   - `static` klasörünü klasör olarak sürükle; içindeki index.html ile birlikte yüklenmeli
5. Aşağıda **Commit changes** butonuna bas

## 2. Render'da servisi oluştur
1. Render → **New → Web Service** → **GitHub** butonu → izin ver
2. Listede `karlilik` deposunu seç → **Connect**
3. Ayarlar:
   - **Language:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
   - **Instance Type:** önce Free ile deneyebilirsin

## 3. Gizli bilgileri gir (Environment Variables)
Aynı sayfada **Environment Variables** bölümüne şunları ekle (Key → Value):

| Key | Ne yazılacak |
|---|---|
| `PANEL_KULLANICI` | Panele girişte kullanacağın ad (ör. monereal) |
| `PANEL_SIFRE` | Panele girişte kullanacağın güçlü bir şifre |
| `TRENDYOL_SATICI_ID` | Trendyol Satıcı ID |
| `TRENDYOL_API_KEY` | Trendyol API Key |
| `TRENDYOL_API_SECRET` | Trendyol API Secret |
| `TICIMAX_DOMAIN` | `https://www.monereal.com` |
| `TICIMAX_UYE_KODU` | Ticimax WS yetki kodu |

Trendyol bilgileri: Satıcı Paneli → Hesap Bilgilerim → Entegrasyon Bilgileri
Ticimax yetki kodu: Ticimax paneli → Ayarlar → WS Yetki Kodu Yönetimi

Bu bilgileri kimseyle (mesajla da) paylaşma, sadece Render'a gir.

## 4. Yayına al
**Deploy Web Service**'e bas. Birkaç dakika sonra üstte `https://karlilik-xxxx.onrender.com` gibi bir adres çıkar. Adresi aç, kullanıcı adı ve şifreni gir.

## 5. İlk kontrol
Bu iki adresi aç, ekrandaki çıktıyı kopyalayıp Claude'a gönder (içinde şifre yok, sadece sipariş verisi var):
- `.../api/ornek?kaynak=trendyol`
- `.../api/ornek?kaynak=ticimax`

Böylece Trendyol ve Ticimax'tan gelen alanların doğru okunduğu kontrol edilir.

## Notlar
- Ücretsiz pakette servis 15 dk kullanılmazsa uyur; açılması yaklaşık 1 dakika sürer.
- Maliyet kuralları ve oranlar panelde "Maliyet ve kesinti ayarları" bölümünden değiştirilir ve o tarayıcıda saklanır.
- Kod değiştiğinde GitHub'daki dosyayı güncellemen yeterli; Render otomatik yeniden kurar.
