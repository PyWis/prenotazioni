# Prenota una call: webapp Flask

Webapp per prenotare call, con un'area pubblica e un'area admin.

## Cosa fa

**Area pubblica**
- `/`: elenco delle call pubbliche.
- `/<link>` (es. `/consulenza-iniziale`): scelta di giorno e orario, poi nome, email, telefono e note.
- Si vedono i prossimi **15 giorni**. Se in quel periodo ci sono meno di **4 orari liberi**, la finestra si allarga finché ce ne sono almeno 4 (sempre entro i 90 giorni).
- Gli orari liberi sono calcolati da: orario settimanale, eccezioni, prenotazioni esistenti, pausa tra le call, preavviso minimo e (se attivo) impegni già presenti nel tuo Google Calendar.

**Area admin** (`/admin`)
- **Password casuale** generata all'avvio: viene stampata nel terminale e salvata in `data/password_admin_iniziale.txt`. Al primo accesso devi cambiarla, poi il file viene cancellato. Finché non la cambi, a ogni riavvio ne viene generata una nuova.
- **Prenotazioni**: prossime, passate e annullate. Puoi annullare (cancella l'evento e, se vuoi, avvisa il cliente) o riprovare l'invio se Google ha dato errore.
- **Disponibilità**: fasce orarie per giorno della settimana, eccezioni per singolo giorno o per un intervallo (chiuso, oppure orari personalizzati), calendario dei prossimi 90 giorni con il numero di call prenotate.
- **Link**: crea link diversi, ognuno con titolo, durata e descrizione. Ogni link può essere pubblico o privato, attivo o disattivato.
- **Impostazioni**: nome del sito, email admin, fuso orario, preavviso minimo, pausa tra le call, intervallo tra gli orari proposti, collegamento a Google.

**Google**
- A ogni prenotazione crea un evento su Google Calendar (con link **Google Meet** se attivo) e invia tramite **Gmail** una email di conferma al cliente e una notifica all'admin.

## Avvio rapido

```bash
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Apri http://127.0.0.1:5000/admin e usa la password mostrata nel terminale.

Variabili d'ambiente utili:

| Variabile | Default | Uso |
|---|---|---|
| `HOST` / `PORT` | `127.0.0.1` / `5000` | indirizzo del server di sviluppo |
| `DATA_DIR` | `./data` | dove salvare database e file |
| `PUBLIC_URL` | – | URL pubblico (es. `https://prenota.miosito.it`), usato per i link e per il redirect OAuth |

## Collegare Google (Gmail + Calendar)

1. Vai su https://console.cloud.google.com e crea un progetto.
2. **API e servizi → Libreria**: abilita **Gmail API** e **Google Calendar API**.
3. **Schermata consenso OAuth** (Google Auth Platform): tipo *Esterno*, inserisci nome e email e aggiungi il tuo account come utente di test.
   > ⚠️ Se l'app resta in modalità "Test", Google fa scadere l'autorizzazione dopo 7 giorni. Per un uso continuativo imposta lo stato di pubblicazione su **In produzione**. Per uso personale puoi farlo senza verifica: al collegamento vedrai solo un avviso "app non verificata" da confermare.
4. **Credenziali → Crea credenziali → ID client OAuth** → tipo **Applicazione web**.
   Come *URI di reindirizzamento autorizzato* usa quello mostrato in **Admin → Impostazioni** (es. `http://localhost:5000/admin/google/callback` oppure `https://tuodominio/admin/google/callback`).
5. Scarica il JSON del client e incollalo in **Admin → Impostazioni → Credenziali OAuth**, poi salva.
6. Clicca **Collega account Google** e autorizza. Usa **Invia email di prova** per verificare.

Le email partono dall'account Google collegato. Le notifiche admin vanno all'"Email admin" impostata (se è vuota, all'account Google stesso).

## In produzione

```bash
PUBLIC_URL=https://prenota.miosito.it gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 app:app
```

- Usa **un solo worker** (`-w 1`) con più thread: il blocco che evita le doppie prenotazioni vale all'interno di un singolo processo.
- Metti davanti un reverse proxy con HTTPS (nginx, Caddy…). L'app legge già gli header `X-Forwarded-*`.
- Fai il backup della cartella `data/` (contiene il database SQLite e il token Google).

## Struttura

```
app.py              logica, rotte, calcolo disponibilità
google_service.py   OAuth, Gmail, Calendar
templates/          pagine HTML (pubbliche, admin, email)
static/style.css    stile
data/               database (creato all'avvio)
```

## Password dimenticata

Ferma l'app, imposta `must_change_password` a `1` e riavvia. Verrà generata una nuova password temporanea:

```bash
sqlite3 data/prenotazioni.db "UPDATE settings SET value='1' WHERE key='must_change_password'"
```
