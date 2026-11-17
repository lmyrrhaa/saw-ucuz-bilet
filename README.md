# SAW Ucuz Bilet Avcısı

Sabiha Gökçen çıkışlı **aktarmasız, gidiş-dönüş** biletleri 6 saatte bir tarar; bölge bütçesinin altına düşenleri Telegram'a yollar.

**Kaynaklar:**
- **SerpApi / Google Flights (ana kaynak):** canlı fiyat, Pegasus/AJet kampanyaları dahil. Aylık kota (ücretsiz 250) günün çalışmalarına eşit bölünür. Bildirimde ✅ ile işaretlenir.
- **Aviasales Data API:** her çalışmada tüm rotaları ücretsiz tarar, SerpApi'nin hangi tarih/şehirlere bakacağını seçer. Doğrulanmamış fırsatlar "önbellek, doğrulanmadı" diye gelir.

**Ne taranır:** önümüzdeki 6 ayın hafta sonları (Cum-Paz, Cmt-Paz, Cum-Pzt, Prş-Paz) ve 12 ay içindeki resmi tatil + köprü pencereleri (Yılbaşı, Ramazan, 23 Nisan, 1 Mayıs, Kurban 9 gün, 15 Temmuz, 30 Ağustos, 29 Ekim). Her çalışmada yaklaşık 115 tarih çifti.

**Bütçeler (EUR, gidiş-dönüş):** Balkanlar 60 · Orta/Batı Avrupa 90 · Uzak Avrupa 110 · Orta Doğu/Kafkasya/K. Afrika 110 · Asya 340 · Uzun mesafe 490. Hepsi `config.yaml` içinde.

**Saatler:** günde 8 kez, İstanbul saatiyle 06:04, 08:43, 11:26, 14:09, 16:51, 19:34, 22:17, 00:56.

## Kurulum (yaklaşık 10 dk)

1. **Travelpayouts token:** [travelpayouts.com](https://www.travelpayouts.com) adresinden ücretsiz kayıt ol → *Tools → API* → token'ı kopyala. Aviasales programına katılman gerekebilir; bu da ücretsiz.
2. **Telegram botu:** Telegram'da `@BotFather` → `/newbot` → token'ı al. Botuna bir mesaj at, sonra `https://api.telegram.org/bot<TOKEN>/getUpdates` adresini aç ve `chat.id` değerini not al.
3. **GitHub:** yeni bir **private** repo aç ve bu klasördeki dosyaları yükle (`.github` klasörü dahil).
4. Repo → *Settings → Secrets and variables → Actions* bölümüne secret'ları ekle: `TP_TOKEN`, `SERPAPI_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
5. *Actions* sekmesi → **SAW ucuz bilet taraması** → **Run workflow** ile ilk testi yap.

## Bilmen gerekenler

- Fiyatlar Aviasales önbelleğinden gelir: başkalarının son 2–7 günde yaptığı aramalar. Gerçek fiyat biraz farklı olabilir, o yüzden almadan önce mesajdaki Aviasales veya Google Flights linkinden kontrol et. Popüler Pegasus/AJet rotalarında veri bol, nadir rotalarda boşluk olabilir.
- Aynı uçuş için tekrar bildirim yalnızca fiyat %5 daha düşerse gelir (`data/notified.json`).
- `data/price_history.csv`: her taramada her şehrin bulunan en ucuz fiyatı. Zamanla bölge bütçelerini buna bakarak ayarlayabilirsin.
- Private repoda aylık kullanım yaklaşık 250 dakika; ücretsiz kota 2.000 dakika.
- Yeni tatil eklemek veya bütçe değiştirmek için `config.yaml` dosyasını düzenleyip commit'le.

Yerelde test: `pip install -r requirements.txt && TP_TOKEN=xxx DRY_RUN=1 python flight_watch.py`
