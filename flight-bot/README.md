# Flight Bot

Bot Telegram che monitora i prezzi dei voli Pisa-Cagliari/Cagliari-Pisa nei
weekend più eventuali monitoraggi manuali su date specifiche, e avvisa
quando il prezzo scende.

Tratte automatiche (default, modificabili da Telegram con `/automatiche`):
weekend a Pisa — andata CAG→PSA sabato dalle 14:00, ritorno PSA→CAG lunedì
05:00-07:30; weekend a Cagliari — andata PSA→CAG venerdì dalle 17:00 oppure
sabato tutto il giorno (due combinazioni), ritorno CAG→PSA domenica dalle
12:00. Orizzonte 52 settimane (156 ricerche automatiche), soli voli diretti.
`/automatiche` mostra la configurazione, `/automatiche pisa ritorno lunedi
05:00-07:30` la modifica (giorno e/o fascia, es. `14:00-`, `-07:30`,
`tutto`), `/automatiche reset` ripristina i default. Solo nel gruppo
configurato; la configurazione è persistente su DB e le ricerche vengono
riallineate subito (quelle esistenti con stessi giorni sono riusate con
storico intatto, le automatiche future fuori configurazione disattivate,
promosse escluse).

Soglie alert (default, modificabili da Telegram con `/soglie`): calo 5%
(stessa fonte), rincaro 5% (solo manuali/promossi), calo forte
cross-source 20% (o nuovo minimo storico materiale), prezzo obiettivo
50€ con alert immediato a prezzo <= obiettivo (anti-spam per livello:
nuovo alert solo se scende ulteriormente, o dopo risalita sopra
obiettivo e ridiscesa). Deduplicazione: ordinario e cross-source
condividono un livello già notificato per direzione (ribasso/rincaro);
un nuovo alert parte solo se il prezzo migliora quel livello di almeno
la percentuale di ripetizione (default 2%, `/soglie ripetizione 2`,
0 = spenta) o se una rilevazione intermedia è rimbalzata di almeno il
10% oltre il livello (riarmo, ciclo nuovo). L'alert obiettivo bypassa
la deduplicazione ma fissa il livello di ribasso. Il livello si azzera
con il cambio date (`/modifica`, nuova baseline) e alla riattivazione
di un monitoraggio eliminato; le soppressioni sono loggate, senza
messaggi Telegram.
`/soglie` mostra la configurazione, `/soglie calo 7,5` / `/soglie
obiettivo 45` la modificano, `/soglie salute 2` imposta i cicli
consecutivi senza successi prima dell'alert guasto provider (1-10)
e `/soglie quota 80` la percentuale del tetto mensile interno
SerpApi per l'avviso quota (50-100), `/soglie reset` ripristina i
default. Solo
nel gruppo configurato; configurazione persistente su DB. Gli alert
delle ricerche automatiche non promosse hanno il pulsante "⭐ Promuovi",
che le trasforma in monitoraggio completo come `/monitora CHIAVE`.

Analisi storica (Fase 4): ogni alert con almeno 5 rilevazioni precedenti
della stessa ricerca e stessa fonte mostra minimo storico, distanza del
prezzo attuale e fascia di convenienza (entro +10% dal minimo
conveniente, +10-25% normale, oltre caro). `/statistiche` riassume per
rotta e fonte rilevazioni, minimo, media e mesi di partenza più
economici/cari (per prezzo medio del mese); `/statistiche CHIAVE` limita
a una ricerca, `/statistiche PSA CAG` a una rotta. Sotto 5 rilevazioni
lo storico è dichiarato insufficiente. All'avvio il bot registra nel
menu "/" di Telegram tutti i comandi disponibili.

Salute del bot: `/stato` (solo gruppo configurato) mostra avvio del
processo, ultimo e prossimo ciclo di controllo, ricerche attive
(automatiche/promosse/manuali), ultimo controllo vero per fonte,
stato provider persistito (ok/degradato/guasto/bloccato) e ultimo
prezzo rilevato, ricerche in errore consecutivo (contatori in
memoria, azzerati a ogni riavvio), quota SerpApi interna usata/residua e
ultimo alert inviato. Ogni tentativo di provider (ciclo automatico e
`/cerca`) lascia una riga nel registro esiti `check_event`
(prezzo / nessuna tariffa / bloccato / errore, con kind e status):
scrittura best-effort isolata, retention 90 giorni con prune nel job
giornaliero delle 03:00, tabella additive (rollback = drop). `/stato`
mostra per fonte ultimo controllo riuscito, ultimo fallimento,
conteggi esiti e fallimenti per tipo delle ultime 24 ore.
Notifiche guasto/ripristino per provider (sostituiscono il vecchio
alert amministrativo generico): a fine ciclo la macchina a stati
persistita `provider_health` (tabella additive, rollback = drop +
rimozione righe `health_cycles`/`quota_warning_pct` da
`alert_config`) valuta gli eventi del registro. Ryanair/Google:
guasto dopo 2 cicli consecutivi senza successi e con almeno un
errore tecnico (soglia `/soglie salute`), una sola notifica con
fonte/kind/status/ricerche coinvolte e una al ripristino (primo
ciclo con un successo). Google bloccato dal consenso e' uno stato
noto distinto: una notifica all'ingresso e una all'uscita, mai
ricorrente, e al deploy lo stato viene seminato dal registro cosi'
il blocco gia' noto non genera un alert nuovo. SerpApi: errore
auth/config immediato, altri errori tecnici dopo 3 tentativi
definitivi senza successi; avviso quota mensile alla soglia
`/soglie quota` (default 80%) una volta al mese e avviso a
esaurimento, senza avviso orario ne' messaggio di ripristino. Un
invio Telegram fallito resta in attesa su DB e si ritenta al ciclo
successivo senza duplicare la transizione.
Il primo ciclo di controllo parte 5 minuti dopo l'avvio del processo
(non dopo l'intero intervallo di 180 minuti), cosi' un deploy non apre
una finestra cieca di 3 ore; i cicli seguenti restano ogni 180 minuti.

Gestione monitoraggi manuali/promossi: `/elenco` mostra per ciascuno i
pulsanti Modifica/Elimina. `/elimina CHIAVE` (con conferma) disattiva un
manuale conservando lo storico per le statistiche; un promosso torna
automatico sulla stessa riga (se le sue date non sono nella
configurazione automatica, viene disattivato subito come farebbe la
sincronizzazione, storico conservato). `/modifica CHIAVE [GG-MM-AAAA
[GG-MM-AAAA|senza-ritorno]] [andata FASCIA] [ritorno FASCIA]` cambia date
e/o fasce orarie con la stessa chiave (la data è facoltativa: es.
`/modifica CHIAVE andata 06:00-12:00` cambia solo la fascia,
`/modifica CHIAVE senza-ritorno` toglie solo il ritorno): il cambio date
azzera la baseline degli alert (i prezzi delle vecchie date restano per
le statistiche, attribuiti alle loro date originali, ma non generano
confronti), il cambio sola fascia mantiene la continuità.
Ricreare con `/monitora` la stessa configurazione di un monitoraggio
eliminato riattiva la stessa riga (storico e limite giornaliero SerpApi
conservati, fasce orarie azzerate come in una nuova creazione).
Duplicati tra ricerche: se `/monitora` o la selezione di un volo da
`/cerca` cadono su rotta e giorni già coperti da un'automatica attiva,
niente viene creato finché non scegli con i pulsanti tra promuovere
l'automatica (fascia weekend, anche rincari, stessa riga e storico) e
creare una manuale separata (tutti gli orari da `/monitora`, fascia del
volo scelto da `/cerca`); la scelta scade dopo 15 minuti e viene
riverificata al tocco. `/modifica` che sposta un monitoraggio su date
di una gemella attiva dell'altro tipo e la promozione con una manuale
gemella già attiva avvisano nel messaggio di conferma senza bloccare:
entrambe restano attive (fasce/topic diversi, possibili alert doppi),
nessuna pulizia automatica dei duplicati esistenti e nessun gate alert
tra ricerche gemelle.
`/elimina`, `/modifica`, i loro pulsanti in `/elenco` e la riattivazione
via `/monitora` sono disponibili solo nel gruppo configurato;
`/elenco` e la creazione di un nuovo monitoraggio con `/monitora` non
hanno questo vincolo. Ogni monitoraggio può avere
una nota libera (`/monitora ... nota testo`, `/modifica CHIAVE nota
testo`, `nota rimuovi` la cancella), mostrata in `/elenco` e negli
alert. `/cerca` e `/modifica` senza argomenti (come toccandoli dal menu
"/") avviano procedure guidate a pulsanti: aeroporti frequenti o codice
IATA scritto a mano, calendario inline con navigazione mesi (giorni
passati non selezionabili, ritorno non prima dell'andata, sola andata),
fasce orarie a pulsanti; la /cerca guidata mostra riepilogo e chiede
conferma prima di cercare, mentre le modifiche guidate si salvano
subito a ogni scelta. Le forme testuali restano invariate. Quando una
guidata chiede testo libero (codice IATA, nota) manda un prompt con
risposta forzata (ForceReply selettivo, con menzione di chi ha
premuto il pulsante) e accetta solo la risposta a
quel messaggio: cosi' funziona anche con la privacy mode attiva nei
gruppi (Telegram consegna al bot le risposte ai suoi messaggi) e un
testo libero o una risposta a un prompt vecchio non viene scambiato
per l'input corrente.

Fonti prezzi (decisione 2026-12-18): weekend automatici PSA-CAG Ryanair
con fallback Google Flights (`fast-flights`); `/cerca` Ryanair con
fallback SerpApi; monitoraggi manuali su altre tratte SerpApi (piano
gratuito da 250 ricerche/mese e 50/ora; il contatore persistente del bot
applica tetti interni piu' prudenti, 200/mese e 40/ora, e lo scheduler
limita i monitoraggi manuali a max 1 controllo/giorno per ricerca). eDreams è stato scartato di
proposito: niente scraper dedicato integrato nel bot, dato che i prezzi
Prime si scostano poco da Google Flights — il controllo va fatto a mano
su eDreams quando arriva un alert.

## Struttura

```
config.py        # rotte, topic Telegram, periodi rossi di default
auto_routes.py    # tratte automatiche configurabili (default, generazione, sync)
alert_thresholds.py # soglie alert configurabili (default, validazione, DB)
history.py       # analisi storica prezzi (minimo, convenienza, statistiche)
health.py        # salute bot per /stato (aggregazioni, stato processo)
check_events.py  # registro esiti controlli provider (collector, retention)
provider_health.py # stati provider e notifiche guasto/ripristino/quota
models.py         # schema DB (SQLAlchemy)
db.py              # connessione/sessione DB
scrapers/
  google_flights.py  # basato su fast-flights, verificato (vedi sotto)
  ryanair.py         # calendario tariffe mensile Ryanair
  serpapi.py         # motore Google Flights via SerpApi (quota protetta)
quota_manager.py     # contatore persistente quota SerpApi
calibration.py    # auto-calibrazione finestra ottimale d'acquisto periodi rossi
alerts.py           # valutazione ribassi + invio messaggi Telegram
scheduler.py       # job periodici (generazione weekend, scraping, calibrazione)
bot.py               # comandi Telegram per i monitoraggi manuali
main.py             # entry point
```

## Setup

1. `pip install -r requirements.txt`
2. Copia `.env.example` in `.env` e compila:
   - `TELEGRAM_BOT_TOKEN`: token del bot da BotFather
   - `TELEGRAM_CHAT_ID`: ID del gruppo Telegram con i topic abilitati
   - `TOPIC_PSA_CAG`, `TOPIC_CAG_PSA`, `TOPIC_MANUAL`: ID dei tre topic
     (si trovano nell'URL quando apri il topic da Telegram desktop/web)
   - `DATABASE_URL`: connection string Postgres del provider cloud scelto
     (Supabase, Neon e Railway hanno tutti un tier gratuito sufficiente
     per iniziare — nessuno è stato ancora scelto, da decidere)
   - `SERPAPI_KEY`: chiave SerpApi (opzionale; senza, la fonte SerpApi
     è disabilitata con errore di configurazione e nessuna chiamata).
     Opzionali `SERPAPI_MONTHLY_LIMIT` (default 200) e
     `SERPAPI_HOURLY_LIMIT` (default 40)
3. `python main.py`

### Acquisizione diagnostica temporanea Google Flights

Per acquisire le risposte di una ricerca automatica, imposta
`FLIGHTBOT_CAPTURE_SEARCH_ID` all'ID numerico della ricerca da osservare.
La cattura include le tratte outbound e return delle ricerche pianificate; le
ricerche manuali non producono file. Il contenuto di `script.ds:1` viene scritto
senza modifiche e senza altre richieste a Google. La variabile può essere
impostata nell'ambiente del processo o nel file `.env` già caricato da
`python-dotenv`.

La directory predefinita è
`~/.local/state/flight-bot/captures`; per cambiarla imposta
`FLIGHTBOT_CAPTURE_DIR`. Le directory mancanti vengono create con permessi
`0700`. La directory finale di cattura deve appartenere all'utente del bot
ed avere permessi `0700`: se esiste già e non rispetta questi requisiti,
la cattura si interrompe senza modificarla. I file
`google-flights-<ID ricerca>-outbound.json` e
`google-flights-<ID ricerca>-return.json` vengono creati con permessi `0600` e
non vengono mai sovrascritti. Ogni tratta è acquisita indipendentemente; se il
file di una tratta esiste già, l'evento diagnostico segnala che quella cattura
è già avvenuta. Verifica directory e file con:

```bash
stat -c '%a %U %n' ~/.local/state/flight-bot/captures
stat -c '%a %U %n' ~/.local/state/flight-bot/captures/*
```

Per riarmare una tratta, arresta il bot, elimina il relativo file
`google-flights-<ID ricerca>-<tratta>.json` e riavvia il processo con
`FLIGHTBOT_CAPTURE_SEARCH_ID` impostato. Per disattivare la cattura rimuovi la
variabile dall'ambiente o dal `.env` e riavvia il bot. Il contenuto catturato
può includere dati di volo ed è conservato localmente: gestiscilo come dato
diagnostico privato. La cattura è limitata a 5 MiB; errori di cattura non
interrompono lo scraping e nei log non viene mai scritto il contenuto.

## Cosa è già deciso e implementato

- Schema DB con storico prezzi, per calcolare medie e calibrare i periodi rossi
- Generazione automatica dei weekend PSA-CAG/CAG-PSA in un orizzonte scorrevole
  (default 52 settimane), con creazione della riga di monitoraggio anche
  prima che il volo sia "rilasciato": il primo scrape utile lo valorizza
  appena la compagnia lo pubblica
- Comando `/monitora` per aggiungere monitoraggi manuali su date specifiche
- Alert solo sui ribassi (soglia configurabile, default 5%), instradati
  automaticamente sul topic giusto in base al tipo di monitoraggio
- Nota "momento migliore per comprare" negli alert quando il volo cade in un
  periodo rosso e il prezzo rilevato è dentro la finestra ottimale
- Auto-calibrazione: finché non c'è abbastanza storico (default: 8 campioni
  per rotta+periodo) si usano i range di default in `config.py`; dopo,
  `calibration.py` calcola la finestra reale osservata e la usa al posto del default

### Sullo scraper Google Flights

`scrapers/google_flights.py` usa la libreria `fast-flights`, un progetto
open-source di terze parti che ho verificato leggendo il suo codice sorgente
(non fa scraping del DOM: replica la richiesta interna di Google Flights e
legge il JSON che la pagina incorpora in un tag `<script>`). Ho anche
verificato che la costruzione della query (codifica rotta/date nel formato
protobuf che Google si aspetta) funziona correttamente eseguendola.

Quello che NON ho potuto verificare da questo ambiente: la chiamata di rete
vera e propria verso google.com, perché il sandbox in cui ho scritto questo
codice non ha accesso a quel dominio. Il primo test reale va fatto da te,
lanciando `python main.py` o uno script minimo che chiama
`scrape_google(...)` su una rotta/data note.

## Cosa manca prima di poter andare in produzione

1. **Primo test reale dello scraper** (vedi sopra) — priorità più alta.
2. **Scelta del provider cloud** per DB e hosting del processo (il bot deve
   girare 24/7 per lo scheduler — serve un servizio tipo Railway/Render/Fly.io,
   non solo il DB).
3. **Gestione errori/robustezza**: al momento uno scraping fallito viene
   solo loggato; da valutare se serve un alert Telegram (es. su un topic di
   servizio a parte) quando lo scraper fallisce ripetutamente, per accorgersi
   se Google ha cambiato la struttura dei dati interni (raro ma possibile:
   in tal caso va aggiornata la libreria fast-flights, non il nostro codice).
4. **Pulizia dei monitoraggi scaduti**: le ricerche con `departure_date` nel
   passato restano nel DB come `active=True` — serve un job che le disattivi.
5. Nessun test automatico incluso per ora.


## Aggiornamenti — monitoraggio a 360°, chiavi volo, baseline storiche

- **Chiave univoca per volo**: ogni monitoraggio (auto o manuale) ha una chiave tipo
  `PSACAG0491` (origine+destinazione+ID), mostrata in ogni alert.
- **Rincari**: segnalati (oltre ai ribassi) solo per i monitoraggi manuali e per i
  voli automatici "promossi". Sui ~104 weekend automatici normali, solo i ribassi.
- **Confronto stessa fonte**: gli alert ordinari confrontano solo con l'ultimo
  prezzo della stessa fonte (il primo prezzo di una fonte non genera alert) e
  mostrano la fonte. Eccezione: se un'altra fonte trova un calo forte (≥20%
  rispetto all'ultima rilevazione, o minimo storico della ricerca), l'alert
  parte dichiarando il cambio fonte e il confronto indicativo; non si ripete
  per lo stesso livello di prezzo. Il tipo di ogni alert (ordinario o
  cross-source) e' registrato in `alert_sent.alert_type` al momento
  dell'invio e l'anti-spam si basa su quel dato; le righe precedenti alla
  colonna (NULL) non fissano il livello. La colonna viene aggiunta in modo
  idempotente all'avvio se manca (migrazione additive).
- **Promozione**: `/monitora PSACAG0491` trasforma un weekend automatico in
  monitoraggio completo — i suoi alert si spostano nel topic dei monitoraggi
  manuali e iniziano a includere anche i rincari.
- **Baseline storiche**: ogni alert include un confronto con lo storico della
  rotta (`baseline.py`), separato per periodo normale (ultimi 12 mesi, esclusi
  periodi rossi) e periodo rosso (ultime 3 edizioni dello stesso periodo, es.
  solo altri Natali) — per non far sembrare sempre "caro" un prezzo di alta
  stagione confrontandolo con un minimo raggiungibile solo in bassa stagione.
- **Pulizia automatica**: i monitoraggi con `departure_date` passata vengono
  disattivati ogni notte (restano nel DB come storico per le baseline, solo
  `active` passa a `False`).

Logica testata end-to-end con un DB SQLite in memoria (baseline, generazione
chiavi, formattazione messaggi) — non solo verificata sintatticamente.


## Aggiornamento — orario del volo negli alert, nessun filtro orario sui weekend automatici

- Ogni alert mostra ora l'orario reale del volo (es. "Andata: 14/11/2026 19:35"),
  non solo la data.
- I weekend automatici NON applicano nessun filtro orario: partenza del sabato
  e ritorno della domenica sono accettati a qualsiasi orario. Resta attivo il
  vincolo dei soli voli diretti. L'orario effettivo del volo viene mostrato
  nell'alert. (Superato dalle tratte automatiche configurabili in testa al
  README: ora valgono le fasce di `/automatiche`.)
- I monitoraggi manuali (`/monitora ORIGINE DESTINAZIONE DATA`) NON applicano
  nessun filtro orario: coprono tutti i voli disponibili in quella data.
- **Punto non verificabile da qui**: per le ricerche andata+ritorno, l'orario
  di ritorno mostrato assume che l'ultima tappa nel payload di Google sia
  quella di ritorno (vedi commento in `scrapers/google_flights.py`). Da
  confermare al primo test reale — se l'orario di ritorno risultasse errato,
  è quel punto del codice da correggere.


## Aggiornamento — risolto il muro di consenso cookie UE su Google Flights

Il cookie statico "CONSENT=YES+" (tecnica diffusa ma vecchia) NON bypassa più
il muro di consenso per i visitatori UE — verificato con un test reale dal
Raspberry Pi (IP italiano), tornava ancora la pagina di consenso invece dei
risultati. La soluzione verificata funzionante: individuare il modulo
"Accetta" nella pagina di consenso e inviarlo per davvero via POST (stesso
meccanismo di un click reale nel browser). Fatto questo, il client riusa il
cookie di consenso ottenuto per tutte le richieste successive nello stesso
processo — il passaggio extra si paga solo alla primissima richiesta di ogni
avvio del bot. Testato con successo: primo volo reale recuperato a 26€
(PSA→CAG). Vedi i commenti in `scrapers/google_flights.py` per i dettagli.

File di debug (`debug_scraper.py`, `debug_scraper2.py`) lasciati nel progetto:
tornano utili se Google dovesse mai cambiare di nuovo la pagina di consenso.


## Aggiornamento — solo voli senza scali (weekend automatici + /cerca), nuovo comando /cerca

- I weekend automatici ora considerano SOLO voli senza scali (`direct_only=True`
  nello scheduler): se il volo più economico del giorno ha uno scalo, viene
  ignorato e si guarda il più economico tra quelli diretti.
- Nuovo comando `/cerca ORIGINE DESTINAZIONE GG-MM-AAAA [ritorno]`: mostra fino
  a 6 opzioni di volo senza scali con prezzo attuale, tramite bottoni inline
  Telegram. Scegliendone uno, nasce un monitoraggio manuale a tutti gli
  effetti (chiave, monitoraggio completo con rincari, topic monitoraggi
  manuali) che traccia il prezzo più basso in una fascia oraria di ±1 ora
  attorno all'orario scelto (non un volo esatto: più robusto, dato che Google
  Flights non permette di tracciare un volo specifico per compagnia+orario).
  La fascia è configurabile in `config.py` (`SEARCH_TIME_WINDOW_HOURS`).
- Autocomplete dei comandi "/" registrato su Telegram (`set_my_commands`),
  con /monitora, /cerca, /elenco elencati con descrizione.
- Logica di filtro "solo diretti" e di conteggio delle tappe testata con dati
  finti (non contro Google reale): un'opzione con scalo più economica di
  quelle dirette viene correttamente esclusa.
