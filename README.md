# Fuelis — kuro kainos Lietuvoje ir degalinių paieška

**Palyginkite benzino 95, dyzelino ir dujų (SND) kainas Lietuvos degalinėse.**
Pagrindinis šaltinis — **Lietuvos energetikos agentūros (LEA) portalas**; patikrintos
atskirų operatorių kainos jį papildo. Prie kainų nurodoma jų data ir šaltinis.

🔗 **Tiesioginė versija:** [Fuelis.lt](https://fuelis.lt/)

[Kuro kainos pagal miestą ir savivaldybę](https://fuelis.lt/kainos/) ·
[Atviri duomenys ir API](https://fuelis.lt/atviri-duomenys.html)

---

## ✨ Funkcijos

- 🏛️ **LEA ir operatorių duomenys** — skelbiamos naujausios gautos kainos iš [LEA portalo](https://degalukainos.ena.lt/) ir patikrintų operatorių šaltinių; degalinės be kainos atskiriamos nuo kainų palyginimo
- ⛽ **Trys kuro tipai** — 95 benzinas, dyzelinas, dujos (SND)
- 📍 **Artimiausios prie jūsų** — pagal GPS vietą surūšiuoja degalines pagal atstumą
- 🗺️ **Žemėlapis su kainomis** — kiekviena degalinė pažymėta kainos ženkleliu (pigiausios žalios, brangiausios raudonos)
- ⚡ **Elektromobilių įkrovimas** — jungčių kainos pagal [„Via Lietuva“](https://ev.vialietuva.lt/atviri-duomenys-1) ir [„Ignitis ON“](https://ignitison.lt/zemelapis) duomenis. Palyginamos tik stotelės, kurių visų nurodytų jungčių energijos kainos patvirtintos. Už stovėjimą ar užimtą prieigą gali tekti mokėti papildomai.
- 🚗 **Navigacija** — vienu paspaudimu atidaro **Google Maps** arba **Waze** maršrutą iki degalinės
- 🏙️ **Filtras pagal savivaldybę** ir paieška pagal tinklą / adresą
- 💰 **Rūšiavimas** pagal kainą arba atstumą
- 📊 **Šalies statistika** — pigiausia / vidutinė / brangiausia kiekvienam kurui
- 📱 **PWA** — įsidiekite į telefono ekraną, veikia kaip programėlė ir be interneto (rodo paskutinius duomenis)
- 🔄 **Automatinė patikra** kasdien per GitHub Actions. Kainos data priklauso nuo šaltinio paskelbimo.

---

## 🛠️ Kaip tai veikia

Grynas HTML / CSS / vanilla JS — be karkasų, be kompiliavimo. Talpinama nemokamai GitHub Pages.

```
index.html / app.js          → sąsaja (Leaflet žemėlapis), skaito data/stations.json
data/stations.json           → degalinių kainos + koordinatės + šalies vidurkiai
data/geocode_cache.json      → adresų → lat/lon talpykla (kad geokodavimas nesikartotų)
scripts/fetch_prices.py      → LEA portalo JSON API → stations.json
scripts/merge_chain_coords.py → oficialios LEA / operatorių koordinatės, patikrintos pataisos
scripts/geocode.py           → trūkstamų koordinačių geokodavimas (OSM Nominatim, talpykla)
.github/workflows/           → dažni kainų ir du pilni darbo dienų atnaujinimai
tools/gen_icons.py           → sugeneruoja PWA ikonas
```

### Duomenų šaltinis
Atvėrus degalų sąrašą arba žemėlapį, naršyklė kas minutę tikrina
[LEA viešą žemėlapį](https://api-degalukainos.ena.lt/api/v1/public/prices/latest).
Paslėptame skirtuke ir EV režimu patikros sustoja. Naudojama HTTP spartinančioji atmintinė,
o jei naršyklė palaiko „Web Locks“, skirtukai dalijasi viena patikra. Gavus 429 atsakymą
daroma bent 5 min. pertrauka. Nesiunčiami slapukai, paieškos žodžiai ar koordinatės.
Patikros nenaudoja dirbtinio intelekto, „GitHub Actions“ ar „Cloudflare Workers“.
Prie kainos nurodoma tos degalų rūšies LEA įrašo data arba laikas Lietuvoje.
Jei LEA nurodo lygiai vidurnaktį, rodome tik datą. Įrašo laikas gali nesutapti
su kainos pakeitimo degalinėje laiku. Paskutinės patikros laikas rodomas atskirai.
Per tą pačią minutę atverti skirtukai gauna ir pataisytas kainas, kurių įrašo laikas nepasikeitė.
Pranešimai gali vėluoti, o nutrūkus ryšiui lieka paskutinė žinoma kaina. Atsisiunčiamas rinkinys,
miestų puslapiai ir istorija toliau atnaujinami pagal atskirą grafiką.

[LEA dienos kainų puslapis](https://www.ena.lt/degalu-kainos-degalinese/) nukreipia į
[degalinių žemėlapį](https://degalukainos.ena.lt/). Jo vieša JSON sąsaja
[`/api/v1/public/prices/latest`](https://api-degalukainos.ena.lt/api/v1/public/prices/latest)
pateikia vieną įrašą kiekvienai degalinei. `fetch_prices.py` per `price_engine`
surenka kiekvienos kuro rūšies kainą ir jos pateikimo laiką Lietuvos laiku.
`verify_freshness.py` kainoms, koordinatėms ir galutinei patikrai naudoja tą patį
žemėlapio atsakymą. Jei nuo sėkmingos patikros praėjo mažiau nei 5 minutės
ir netrūksta naujesnės suvestinės, atsakymas naudojamas pakartotinai.
Gavus HTTP 429 paisoma `Retry-After`. Jei antraštės nėra,
laukiama minutę. Vieno vykdymo metu užklausa kartojama daugiausia vieną kartą.
Jei reikia laukti ilgiau nei dvi minutes arba užklausa vėl ribojama, laukimo
terminas išsaugomas kitam vykdymui.
Jei žemėlapis ilgiau nei 45 minutes išlieka nepasiekiamas, apie tai pranešama
pagal tą pačią vieno pranešimo per darbo dieną taisyklę.

Pavienės netinkamos kainos arba įrašai be galiojančio laiko praleidžiami.
Jei klaidų daugiau nei viena ir jos sudaro daugiau kaip 1 % pateiktų kainų,
visas atsakymas atmetamas. Tuščios kainos į šį skaičių neįtraukiamos.
Kai šalies suvestinės dar nėra, taikomos tik naujesnės atskirų degalinių kainos.
Turi sutapti įmonė, adresas ir savivaldybė. Tuščias įrašas ankstesnės kainos neištrina.
Kiekvienos kuro rūšies laikas tikrinamas atskirai. Ankstesnės dienos šalies suvestinė
ir kainų istorija lieka nepakeistos. „Cloudflare“ kas valandą inicijuoja LEA patikrą
13–22 val. UTC pirmadieniais–penktadieniais ir 6–22 val. UTC savaitgaliais.
Darbo savaitės dienomis 22 val. UTC taip pat tikrinami kiti šaltiniai.
„GitHub Actions“ 23-ią minutę tikrina LEA naktimis ir dalį kitų valandų.
Abu tvarkaraščiai kartu apima visas 24 valandas. Atskirų „GitHub“ patikrų
skaičius išlieka toks pat – po 10 pirmadieniais–penktadieniais ir po 17
šeštadieniais bei sekmadieniais. Tikslus paleidimo laikas gali vėluoti.

LEA portalas pateikia operatorių registruotas GPS koordinates. Jos ir tiesioginiai
operatorių degalinių katalogai naudojami tikslesnėms vietoms; `geocode.py` yra atsarginis
adresų geokodavimo kelias. Rezultatai saugomi `data/geocode_cache.json`, todėl jau
žinomiems adresams pakartotinės Nominatim užklausos nereikalingos. LEA Power BI papildomas
registras pateikia ir degalines be kainos; jo SUM rezultatų programa nenaudoja gyvoms kainoms.
Saurida skelbiamos atskirų degalinių kainos papildo LEA tik ten, kur sutapatinta degalinė
ir patikrintas duomenų šviežumas bei kainos pobūdis.

Jei žemėlapis nepasiekiamas arba vėluoja ir trūksta laukiamos darbo dienos suvestinės, `lea_archive.py` iš
[LEA pradinių duomenų puslapio](https://www.ena.lt/dk-pr-pr-duomenys/) atsisiunčia
metų „Excel“ failą. Pasirenkama naujausia iki šios dienos imtinai paskelbta
`ena.lt` failo nuoroda, net jei ji pateikta per „Microsoft Office“ peržiūros priemonę.
Jei tokios nuorodos nėra, tinka ir viena LEA „SharePoint“ nuoroda.
Tikrinami tik naujausios dienos duomenys. Šiame 10 val. rinkinyje
gali trūkti degalinių ir dienos metu pasikeitusių kainų. Jis nepakeičia jau paskelbtų
tos pačios dienos kainų. 2026 m. gruodžio 3–15 d. trūkstami devyni šalies kainų
suvestinių įrašai atkurti iš LEA rytinių pranešimų.

Kai kainų istorijoje tarp dviejų įrašų trūksta darbo dienos, per pilną atnaujinimą
`fetch_lea_history.py` patikrina tų metų LEA duomenis. Naudojamas jau atsisiųstas
failas, jei jo prireikė kainoms. Jei spragų nėra, papildomų užklausų neatliekama.
Diena įtraukiama tik tada, kai visų trijų degalų rūšių mažiausios, vidutinės ir
didžiausios kainos sutampa su tos dienos LEA pranešimu. Jei duomenys nesutampa,
žurnale lieka įspėjimas. Esami istorijos įrašai nekeičiami.

2026 m. balandžio 20 d. ir birželio 11–30 d. trūko 14 darbo dienų.
Šių dienų kainų ribos atkurtos iš [LEA pranešimų](https://www.ena.lt/dk-pr-pr-duomenys/),
o 42 vidurkiai patikrinti pagal [LEA savaitines apžvalgas](https://www.ena.lt/eda-savaiciu-apzvalgos/).
Birželio 11 d. dyzelino (1,851 Eur/l) ir birželio 19 d. benzino (1,699 Eur/l)
vidurkius patvirtino savaitinės apžvalgos ir metų lentelė, nors dienos pranešimuose
skaičiai skyrėsi. Birželio 22 d. SND vidurkį (0,793 Eur/l) patvirtino savaitinė
apžvalga ir dviejų dienų pranešimai, nors metų lentelėje jis skyrėsi.

---

## 🚀 Paleidimas lokaliai

```bash
git clone https://github.com/linciuz/Kuro-kainos-Lietuvoje.git
cd Kuro-kainos-Lietuvoje

# Atidaryti per http (kad veiktų fetch ir service worker):
python -m http.server 8000
# → http://localhost:8000
```

### Duomenų atnaujinimas rankiniu būdu
```bash
pip install -r scripts/requirements.txt
python scripts/fetch_prices.py        # perrašo data/stations.json
python scripts/geocode.py             # įrašo lat/lon (kešuojama geocode_cache.json)
```

Arba paleiskite GitHub Action „Update fuel prices“ rankiniu būdu (Actions skiltyje → Run workflow).

---

## 📦 Android programėlė (.apk)

Svetainė yra PWA, todėl APK galima sukurti be Android SDK:
- **[PWABuilder](https://www.pwabuilder.com)** → įveskite tiesioginės versijos URL → Android → atsisiųskite pasirašytą APK.
- Arba `@bubblewrap/cli` su lokaliu manifestu (reikia JDK 17 + Android cmdline-tools).

APK yra plonas apvalkalas, įkeliantis gyvą svetainę — kainos atsinaujina be programėlės perbūdavojimo.

---

## 📄 Licencija / atsakomybė
Pagrindinis duomenų šaltinis: **Lietuvos energetikos agentūra**; papildomų operatorių
kainų šaltiniai nurodomi atskirai. Kainos informacinės; tikslias kainas patvirtina
degalinė. Fuelis yra nepriklausomas projektas, nesusijęs su LEA.
