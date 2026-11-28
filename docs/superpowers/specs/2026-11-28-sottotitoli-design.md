# Sottotitoli

Design del 2026-11-28, discusso con Giacomo e provato sul TV lo stesso giorno. Dove non è scritto "scelta di Claude", la decisione è di Giacomo.

## Perché

Giacomo guarda la coda sul CRT e ogni tanto c'è un video in inglese (l'esempio: "Scene by Scene - David Lynch", BBC). Senza sottotitoli fatica a seguire il parlato; gli bastano anche quelli in inglese. Su 34 video in coda, una trentina sono in italiano e lì i sottotitoli darebbero solo fastidio.

Ad aprile 2026 un primo tentativo era fallito: il WebVTT passato al ricevitore standard del Chromecast non compariva. Da allora il video gira nella nostra pagina (`crt/receiver_page/index.html`), che può disegnare il testo da sé.

## Cosa si costruisce

Un comando `Sottotitoli` nella schermata di pausa apre l'elenco dei sottotitoli che YouTube ha per il video evidenziato. Giacomo ne sceglie uno, il video riparte e la pagina disegna i sottotitoli sopra il video, nel font teletext. La scelta resta legata a quel video.

## Obiettivi

- Accendere i sottotitoli di un video in pochi tasti dal Flipper, senza perdere il punto: pausa, destra, OK, OK.
- Scegliere tra le tracce che il video ha davvero: quelle scritte da una persona, in qualsiasi lingua, e quella automatica nella lingua parlata.
- Leggerli bene dalla scrivania, che è più lontana del divano.
- Nessun cambiamento per i video su cui non sono stati chiesti.

## Non obiettivi

- Traduzioni a macchina di YouTube (oltre 150 per video): fuori dall'elenco. YouTube limita proprio quelle richieste e la qualità, partendo da un testo automatico, è scarsa.
- Sottotitoli accesi da soli sui video non italiani: YouTube non sempre dichiara la lingua. Si può aggiungere dopo senza rifare i dati.
- Un tasto o una voce nuova sul Flipper per accenderli senza mettere in pausa. Niente cambia nella FAP né nel bridge.
- Sottotitoli sull'anteprima muta delle righe.
- Mostrare nella playlist quali video hanno i sottotitoli accesi o disponibili *(scelta di Claude: l'elenco mostra già la scelta del video evidenziato)*.
- Sottotitoli bruciati nel video.

## Anti-obiettivi (sarebbe un fallimento anche se funziona)

- Sottotitoli su un video per cui Giacomo non li ha scelti.
- Una lingua diversa da quella scelta, per esempio una traduzione a macchina presa al posto della traccia originale.
- Un video che va in errore, o non parte, perché YouTube non ha dato i sottotitoli.
- Pausa o ripresa più lente di oggi perché si aspettano i sottotitoli.
- Dopo un salto (-15 s, +30 s) un sottotitolo vecchio o un vuoto: Giacomo torna indietro proprio per rileggere.
- Una battuta che resta a schermo fuori dal suo momento: sopra la schermata di pausa, la calibrazione, il video successivo, o per tutto un lungo silenzio.
- La scelta dimenticata dopo un riavvio del daemon, una ricodifica, una riconnessione della pagina o la ripresa di un video già visto.
- File dei sottotitoli cancellati dalla pulizia delle 24 ore, o lasciati in cache dopo `Elimina` e dopo la rimozione dal sync.
- Video che scatta o audio fuori sincrono quando i sottotitoli sono accesi.

## Vincoli

- **Geometria**: tutto quello che si disegna sopra il video sta nel riquadro largo 75% con `scaleX(1.3333)`, dentro i margini di calibrazione (`applyMargins`).
- **Niente animazioni sopra il video**: il testo cambia a scatti, mai con transizioni.
- **Chrome 90** sul Chromecast, JavaScript in stile ES5 come il resto della pagina.
- **I comandi di `PlayerCore` non si sospendono mai**: ogni richiesta a YouTube parte in un task in background, come le eliminazioni (`_delete_tasks`), e il comando risponde subito.
- **La pagina non ha test eseguibili** (`tests/test_receiver_page.py` cerca solo testo nel sorgente): la logica che si può sbagliare sta nel daemon, dove pytest la copre.
- **yt-dlp in produzione**: versione 2026.10.26, client `android_vr`. Nella prova una richiesta di testo su quattro è andata in timeout a 10 s.
- **Stato su disco**: resta alla versione 3. Un cambio di versione farebbe ripartire da zero un daemon più vecchio.

## Strade considerate

1. **La pagina disegna il testo sopra il video (scelta).** Il daemon scarica il testo e lo impagina in battute pronte; la pagina le mostra a tempo. Cambiare traccia è immediato, aspetto e posizione sono nostri e seguono i margini. Il rischio era la fluidità con una scritta che cambia sopra il video: la prova sul TV l'ha escluso.
2. **Traccia nativa del `<video>` (`<track>` e `::cue`).** Scartata: il browser non permette di trasformare quel testo, che sul TV uscirebbe schiacciato del 25% e fuori dai margini. Sul Chromecast i sottotitoli nativi non si sono mai visti funzionare.
3. **Bruciati nel video con ffmpeg.** Scartata: ogni cambio di traccia sarebbe una codifica intera (17 minuti per un video in produzione) e un file in più in cache per ogni scelta. Con un elenco di tracce è impraticabile. Restava il ripiego se la strada 1 avesse dato scatti.

Giacomo ha scelto la 1.

## Le prove (2026-11-28)

**Senza TV.** Scaricato da YouTube il testo in formato `json3` dell'intervista a Lynch (solo automatici) e di "Universe Is Twice as Old" (tracce scritte a mano in inglese e italiano):

- Gli automatici hanno i tempi parola per parola, più punteggiatura e maiuscole.
- Le tracce scritte a mano hanno battute lunghe fino a 157 caratteri in una riga sola: vanno spezzate.
- Tra un parlato e l'altro ci sono eventi che contengono solo un a capo, e tag come `[Music]` e `[Applause]`.

**Sul TV**, con un ramo usa e getta (`spike/subtitles-overlay`, commit `1f8106e`) e i testi veri. Giacomo ha guardato dalla scrivania:

| Cosa | Esito |
|---|---|
| Fluidità del video e sincronia dell'audio | A posto |
| Sottotitoli a tempo con la voce, all'inizio e al minuto 35 | A posto |
| Sottotitolo giusto subito dopo un salto | A posto |
| Pausa, anteprima di un'altra riga, ritorno, ripresa | Niente resta a schermo, alla ripresa tornano |
| Accenti italiani (è, à, ò, ù, é, ì) nel font Bedstead | A posto |
| Misura della griglia a 40 colonne | Leggibile ma piccola: scelta la misura più grande del 25% |
| Solo testo con contorno nero | Ottimo sullo scuro, illeggibile sul chiaro: scartato |
| Riquadro nero al 35% | Sul bianco si legge male: scartato |
| Riquadro nero al 50% | Scelto |
| Posizione | Scelta la più bassa, sul bordo inferiore dell'area calibrata |

Misure della pagina durante la prova: il controllo ogni 100 ms non ha mai tardato più di 113 ms; `currentTime` avanza a passi di al massimo 252 ms, quindi un sottotitolo può sgarrare di un quarto di secondo.

## Aspetto dei sottotitoli

```
(video)



      The American director David
      Lynch made the cult film of
────────────── bordo inferiore dell'area calibrata
```

- **Font**: Bedstead, il 25% più grande della griglia della schermata (32 colonne sulla larghezza invece di 40), interlinea in proporzione.
- **Righe**: al massimo 2, di al massimo 30 caratteri.
- **Posizione**: centrati, appoggiati al bordo inferiore dell'area calibrata. Una battuta di una riga sola sta sulla riga più bassa.
- **Fondo**: nero al 50% dietro ogni riga, largo quanto il testo più un carattere per lato.
- **Testo**: bianco `#f0f0f0`, come la schermata.
- Con la schermata di pausa a video i sottotitoli non si vedono: la schermata li copre. Per rileggere una battuta c'è -15 s *(scelta di Claude; nella prova Giacomo l'ha visto così)*.

## Come si scelgono

### Il comando

`Sottotitoli` è il secondo comando della riga, subito dopo `Riprendi`/`Riproduci`, sempre presente e con l'etichetta fissa:

```
Riprendi Sottotitoli Elimina Stop Calib…
Sync 21:10              OK = Sottotitoli
```

- Agisce sul video della riga evidenziata, come `Elimina`.
- `Elimina` passa da un tasto destra a due.
- Colore: bianco, condiviso con `Spegni` (i sette colori sono già assegnati; i due comandi non stanno mai insieme nella parte visibile della riga) *(scelta di Claude)*.

### L'elenco

OK su `Sottotitoli` apre l'elenco al posto della playlist:

```
P100 CRT QUEUE          sab 28 nov 21:10:05
▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
SOTTOTITOLI                       7 tracce
Universe Is Twice as Old, Physicist Cla…
  Nessuno
  English (UK)
  English (automatici)
  Italiano
  Deutsch
  Español
  Français
  Português



Su/Giù = scegli            OK = conferma
```

- **Righe 5-14**: `Nessuno`, poi le tracce. Riga evidenziata nero su giallo, come nella playlist. Oltre dieci voci l'elenco va a sottopagine come la playlist *(scelta di Claude)*.
- **Riga 4**: il titolo del video a cui l'elenco si riferisce *(scelta di Claude)*.
- **Riga dei comandi**: vuota. **Riga 18**: l'aiuto qui sopra.
- **Cosa entra**: le tracce scritte da una persona, in tutte le lingue, e la traccia automatica nella lingua parlata, segnata `(automatici)`. Mai le traduzioni a macchina, mai `live_chat`.
- **Ordine** *(scelta di Claude)*: prima la lingua parlata (scritta a mano, poi automatica), poi italiano, poi inglese, poi le altre in ordine alfabetico.
- **Nomi** *(scelta di Claude)*: nella propria lingua per le più comuni (`English`, `Italiano`, `Deutsch`, `Español`, `Français`, `Português`), altrimenti il nome che dà YouTube. Le varianti regionali tra parentesi (`English (UK)`).
- **Scritture che Bedstead non sa disegnare** (arabo, ebraico, cinese, birmano...): quelle tracce non entrano nell'elenco *(scelta di Claude)*.
- **Voce evidenziata all'apertura**: la traccia accesa su quel video; se i sottotitoli sono spenti, la prima traccia dell'elenco, cioè la lingua parlata quando YouTube la dichiara. "Spenti" e "mai scelti" sono la stessa cosa: chi apre l'elenco con i sottotitoli spenti vuole accenderli, e `Nessuno` si evidenzia solo andandoci *(scelta di Claude)*.

### Tasti nell'elenco

| Tasto | Effetto |
|---|---|
| Su / Giù (`prev`, `next`) | Muovono l'evidenziazione. |
| OK (`toggle`) | Conferma la voce e fa partire il video come farebbe `Riprendi`/`Riproduci`: riprende quello in pausa, oppure avvia quello della riga, salvando la posizione di quello in pausa. |
| Sinistra / Destra (`seek/*`) | Chiudono l'elenco senza cambiare niente; si torna alla playlist con `Sottotitoli` ancora selezionato *(scelta di Claude)*. |
| Comandi espliciti (`stop`, `delete/current`, `calibrate`, `loop/toggle`, `sync`, `play/{id}`) | Chiudono l'elenco senza cambiare la scelta e agiscono come sulla playlist *(scelta di Claude)*. |

La fase notte e la chiusura per inattività valgono come sulla playlist: un tasto di navigazione sveglia soltanto *(scelta di Claude)*.

### Avvisi

| Quando | Dove | Testo |
|---|---|---|
| OK su `Sottotitoli` con il video della riga non pronto | Riga 18, 2 s | `Non ancora pronto` |
| OK su `Sottotitoli` e l'elenco delle tracce non è ancora noto | Elenco aperto, riga 5 | `Cerco i sottotitoli…` finché arriva (vedi "Mentre cerca") |
| Il video non ha tracce, o YouTube non risponde alla ricerca dell'elenco | Riga 18 della playlist, 2 s | `Sottotitoli non disponibili` |
| Scelta confermata e testo pronto | Sul video, al posto del sottotitolo, 2 s | `Sottotitoli: English (UK)` |
| Scelto `Nessuno` (e prima erano accesi) | Sul video, 2 s | `Sottotitoli disattivati` |
| Il testo non si riesce a scaricare | Sul video, 2 s | `Sottotitoli non disponibili` |

### Mentre cerca

Caso raro, perché l'elenco delle tracce si prepara prima (vedi "Da dove arriva il testo"): capita su un video appena preparato senza tracce, o se YouTube non aveva risposto. Finché c'è `Cerco i sottotitoli…` *(scelte di Claude)*:

- L'elenco è vuoto: nemmeno `Nessuno`.
- OK, Su e Giù non fanno niente (ack senza azione, come un OK su una riga non pronta). Nessuna conferma differita: un OK premuto durante la ricerca non sceglie una traccia che Giacomo non ha ancora visto.
- Sinistra, Destra e i comandi espliciti chiudono l'elenco come sempre; la ricerca in corso finisce comunque e il suo risultato si salva.
- Quando l'elenco arriva, la schermata si ridisegna con le tracce e la prima evidenziata. Se non arriva o è vuoto, si torna alla playlist con `Sottotitoli non disponibili`.

Gli avvisi sul video hanno lo stesso aspetto dei sottotitoli; una battuta che arriva li sostituisce subito. Giacomo ha approvato l'avviso di conferma; testi e durate degli altri sono *scelte di Claude*, sul modello di `Loop attivo` / `Loop disattivato`.

## Da dove arriva il testo

- **Elenco delle tracce**: sta nei dati che yt-dlp restituisce già per il titolo (`fetch_title`, `crt/pipeline.py:18`), senza richieste in più. Si salva sul video quando viene preparato. Per i video già in cache quando arriva questa funzione, il daemon lo chiede a YouTube all'avvio, in background e un video alla volta con una pausa tra l'uno e l'altro, come fa già per durate e anteprime (`backfill_durations`): così al primo uso l'elenco dell'intervista a Lynch è già pronto *(scelta di Claude)*. Se all'apertura l'elenco salvato manca ancora o è vuoto, si chiede a YouTube in quel momento (da qui `Cerco i sottotitoli…`): un video caricato da poco può ricevere gli automatici più tardi.
- **Lingua parlata**: la traccia automatica la cui chiave finisce in `-orig`; altrimenti `info["language"]`; altrimenti sconosciuta, e allora l'elenco non ha una voce automatica.
- **Testo**: si scarica solo quando una traccia viene scelta, in formato `json3`, per le scritte a mano e per le automatiche. Il file grezzo si tiene in cache; le battute impaginate si ricavano quando la pagina le chiede, così una correzione all'impaginazione non richiede di riscaricare.
- **Il video riparte subito**: lo scaricamento è in background e i sottotitoli compaiono appena pronti (qualche secondo la prima volta).
- **Se fallisce**: avviso sul video, la scelta resta, il video non cambia stato. Si riprova alla riproduzione successiva di quel video. Nessun timer.
- **Mai dentro `download_video`**: le opzioni `writesubtitles` di yt-dlp possono far fallire il download del video.

## Impaginazione

Vale per tutte le tracce: al massimo 2 righe da 30 caratteri per battuta, battute in ordine e senza sovrapposizioni.

- **Automatici**: le parole si raggruppano in blocchi fermi. Un blocco compare intero quando viene detta la sua prima parola e resta fino al blocco successivo, o fino a 2,5 s dopo l'ultima parola se segue un silenzio. Una pausa di oltre 1,2 s nel parlato chiude il blocco. Una frase che finisce su una seconda riga piena almeno a metà chiude il blocco.
- **Scritti a mano**: le battute più lunghe di due righe si dividono in più blocchi in sequenza, con il tempo della battuta ripartito in proporzione al testo. La divisione va bilanciata: nella prova restava ogni tanto una parola sola a schermo per mezzo secondo. Nessun blocco sotto 1 secondo, salvo che la battuta originale sia più corta.
- **Pulizia**: via le battute fatte solo di un tag (`[Music]`, `[Applause]`), via i `>>`, entità HTML decodificate, spazi normalizzati. Virgolette tipografiche, trattini lunghi, puntini di sospensione e spazi non separabili diventano i corrispondenti semplici. Niente punteggiatura o maiuscole inventate.

I numeri (2,5 s, 1,2 s, 1 s) vengono dalla prova e sono *scelte di Claude*.

## Indicazioni per chi costruisce (non prescrizioni)

- **Modulo nuovo** `crt/subtitles.py` con funzioni pure: scelta e ordinamento delle tracce dai dati di yt-dlp, conversione `json3` → battute; più una funzione bloccante che scarica il testo (una sola sessione yt-dlp per `extract_info` e richiesta del testo, perché l'indirizzo firmato scade; timeout di 10 s sul socket e 30 s in tutto).
- **`QueueItem`**: l'elenco delle tracce (sconosciuto, vuoto o lista) e la traccia scelta (nessuna = spenti). Si leggono con `.get` come gli altri campi, così i file di stato di oggi si caricano.
- **File**: il testo grezzo in `TEMP_DIR`, con un nome che parte dall'id del video e dice la traccia, costruito da un helper in `crt/config.py`. Va aggiunto a `QueueItem.delete_files` e all'insieme dei file in uso di `cleanup_temp_files`.
- **Rotta**: `GET /receiver/cues/{video_id}` restituisce le battute della traccia scelta, `no-store`, 404 se non c'è. `/media/` non va bene: risponde sempre `video/mp4`.
- **Messaggio alla pagina**: uno nuovo, separato da `load`, che dice a quale file video appartengono le battute e da dove prenderle (o che sono spenti), più l'eventuale avviso. La pagina disegna solo se quel file è quello caricato, così `load`, `blank` e i ricaricamenti di `#main` non cambiano. Va rimandato dopo ogni `load` e a ogni nuova connessione della pagina (`_on_receiver_connect`), come il resto dello stato.
- **Tempo nella pagina**: un controllo ogni 100 ms su `main.currentTime`, acceso solo con i sottotitoli attivi. Non disegna quando la schermata è a video, il file caricato è un altro, `#main` sta cercando, caricando, è in priming o revocato (`mainStale`), o c'è la calibrazione. Scrive nel DOM solo quando la battuta cambia, con `textContent`.
- **Schermata**: l'elenco è un secondo stato di `Screen` (`crt/screen.py`), logica pura come il resto. La riga dei comandi con una voce in più va riprovata con `_fits`.
- **Nessun endpoint `/control` nuovo**: il bridge del Flipper non cambia.
- Lo spike `spike/subtitles-overlay` (commit `787bfb7`) è usa e getta: serve da riferimento per misure e formato, non da base del codice. I testi `json3` catturati nella prova stanno in `spike/fixtures/` di quel ramo e sono i dati di partenza per i test; `spike/cues.py` è la conversione di prova.

## Verifica

**Con pytest:**

- Tracce: lingua parlata, esclusione di traduzioni a macchina e `live_chat`, ordine, nomi, video senza lingua dichiarata, scritture escluse.
- Impaginazione, sui file veri catturati nella prova: ordine, nessuna sovrapposizione, limiti di righe e caratteri, nessuna battuta vuota o ripetuta, solo caratteri che Bedstead ha, nessun blocco sotto 1 s oltre i casi ammessi.
- Stato: i file di oggi si caricano; scelta ed elenco sopravvivono a salvataggio, ricarica e ricodifica.
- File: `delete_files` e `cleanup_temp_files`.
- `Screen`: comando in seconda posizione, elenco, tasti, sottopagine, avvisi.
- Elenco delle tracce: riempimento all'avvio per i video che non l'hanno, un errore di YouTube non ferma gli altri.
- `PlayerCore`: il comando non si sospende; OK durante `Cerco i sottotitoli…` non fa niente; due conferme di fila fanno partire un solo scaricamento; uno scaricamento fallito non tocca stato del video né scelta; dopo `load` e dopo una riconnessione parte il messaggio dei sottotitoli.
- Rotta delle battute.

**Sul TV, con Giacomo:**

1. Intervista a Lynch: pausa, destra, OK, OK. Il video riparte, compare `Sottotitoli: English (automatici)`, poi i sottotitoli a tempo.
2. -15 s e +30 s: la battuta giusta subito.
3. Pausa e ripresa; anteprima di un'altra riga e ritorno.
4. Stop, poi di nuovo quel video: i sottotitoli ci sono ancora. Lo stesso dopo un riavvio del daemon.
5. "Universe Is Twice as Old": elenco con più tracce, scelta dell'italiano, poi `Nessuno`.
6. Un video italiano mai toccato: nessun sottotitolo.
7. `Elimina` su un video con sottotitoli: in cache non resta il file del testo.

## Lasciato a chi costruisce

- Forma esatta dei campi nuovi, del nome del file, del messaggio alla pagina e del JSON delle battute.
- Come bilanciare la divisione delle battute lunghe.
- La tabella dei nomi delle lingue e l'elenco delle scritture escluse.
- Come ordinare le varianti regionali di una stessa lingua.
- Se `/status` e la TUI mostrano la traccia scelta: non richiesto.
