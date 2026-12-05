# Skriptlar bo‘limi
Mavjud PySide6 tabining qidiruv, jadval va amallar saqlandi. Guruhlash menyusi olib tashlangan; aloqalar grafda qoladi.
Tafsilot yoki grafni ko‘rish uchun qatorni ikki marta bosing yoki o‘ng menyudan foydalaning.

1. `core/scripts.py` foydalanuvchi paketlari, muhitlar, buyruqlar va manifestlarni o‘qiydi.
2. `core/scripts_catalog.py` o‘qish rejimida APT inventarini, loyiha ildizlarini, kesh va yangilanish ma’lumotlarini birlashtiradi.
3. `gui/scripts_tab.py` Qt oqimlarida katalogni yuklaydi, ro‘yxat, filtrlar va tafsilotlarni boshqaradi.
4. `gui/script_graph.py` Qt Graphics View yordamida aloqalarni chizadi; bir bosish tafsilotni, ikki bosish yangi markazni ochadi.

Ma’lumotlar: `Tool` o‘rnatilgan nusxani manba, muhit va nom orqali ajratadi; loyiha manifestining
e’lonlari fayl yo‘lini saqlaydi. Aloqa yozuvi ikki tugun, tur va dalil yo‘lidan iborat.
`UpdateInfo` yangi versiya, ma’lum bo‘lsa yuklama baytlari va disk hajmi farqini saqlaydi.

**Sozlash:** Skriptlar → Loyihalar → Skriptlar sozlamalari. Tizim paketlari dastlab yashirin;
yoqilganda ham ularga o‘zgartirish tugmalari berilmaydi. Istisnolar nom yoki glob bilan ishlaydi.
Mahalliy APT indeksi tarmoqsiz o‘qiladi. Ochiq registrlarni tekshirish ixtiyoriy, paket nomi
registrga yuborilishi haqida ilova oldindan so‘raydi. Interval 0 bo‘lsa avtomatik tekshiruv o‘chiq.

**APT filtri:** Faqat terminal buyrug‘i yoki tizim xizmati fayliga ega paketlar
ko‘rsatiladi. Grafik ishga tushirgich, grafik bog‘liqlik yoki grafik interfeys
belgilari bo‘lgan paketlar chiqarib tashlanadi. Turi aniqlanmagan paketlar ham
yashiriladi. Bu faqat ro‘yxatga ta’sir qiladi va paketlarni o‘chirmaydi.

**Hajm:** APT uchun kandidat paketning Size va Installed-Size qiymatlari ko‘rsatiladi
(butun tranzaksiya emas). PyPI’da bir necha mos bo‘lishi mumkin bo‘lgan arxiv chiqsa hajm
noma’lum qoladi. npm uchun shartli tarball hajmi va unpackedSize, Cargo uchun crate arxivi;
kompilyatsiya qilingan Rust binarining kelajak hajmi taxmin qilinmaydi.
Manifest e’loni va paketning ish vaqtida ishlatilishi ikki xil tushuncha.

**Sinash:** `QT_QPA_PLATFORM=offscreen venv/bin/python -m pytest -q`.
Chekka holatlar: tizim va blacklist filtri, mavjud bo‘lmagan registr, noma’lum hajm, kesh,
bir nomli turli muhitlar, o‘zaro bog‘lanishlar, yakka katta graf va xatodan keyin davom etish.
Graf 120 tugunlik ko‘rinish bilan cheklangan; ikki marta bosib boshqa tugundan davom eting.

API manbalari: [Debian apt-mark](https://manpages.debian.org/bookworm/apt/apt-mark.8.en.html),
[PyPI JSON](https://docs.pypi.org/api/json/) va [npm versiya metama’lumoti](https://docs.npmjs.com/cli/v11/commands/npm-view/).
