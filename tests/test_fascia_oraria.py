"""
Nessun nuovo ingresso tra le 03:00 e le 06:00, ora italiana (26/12).

Rigioco 24/09–24/12: 107 segnali di quella fascia, −1.556 $, in perdita in tutti e
quattro i mesi. Il segnale non viene aperto ma resta in memoria: le sue modifiche,
anche dopo le 06:00, non lo riaprono con il recupero, e i comandi del trader in
risposta a lui non finiscono su un'altra operazione. Le operazioni già aperte si
gestiscono come sempre.
"""
import shutil
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from banco import *


def eventi(kind):
    return [e for e in diario() if e["event"] == kind]


def alle(ora, minuti=0, giorno=(2026, 12, 28)):
    return datetime(*giorno, ora, minuti, tzinfo=ZoneInfo("Europe/Rome")).timestamp()


scenario("La fascia: 03:00 compresa, 06:00 esclusa, ora italiana d'inverno e d'estate")
check(order_manager.NO_ENTRY_HOURS == (3, 6), "default 3-6", order_manager.NO_ENTRY_HOURS)
attesi = [(2, 59, False), (3, 0, True), (4, 30, True), (5, 59, True), (6, 0, False), (14, 0, False)]
for giorno in ((2026, 12, 28), (2026, 7, 1)):
    trovati = [(h, m, fascia_vera(alle(h, m, giorno), (3, 6))) for h, m, _ in attesi]
    check(trovati == attesi, f"orari del {giorno[2]}/{giorno[1]}", trovati)
check(not fascia_vera(alle(4), None), "fascia spenta: nessun blocco")
check(fascia_vera(alle(23), (22, 2)) and fascia_vera(alle(1), (22, 2)) and not fascia_vera(alle(3), (22, 2)),
      "fascia a cavallo della mezzanotte")
check(order_manager.parse_hours("3-6") == (3, 6) and order_manager.parse_hours("0") is None
      and order_manager.parse_hours("") is None, "\"0\" o vuoto = spenta")

# Negli scenari la fascia finisce un minuto fa: PRIMA = messaggio scritto dentro la
# fascia, senza date (adesso) = scritto dopo la fine.
ADESSO = datetime.now(timezone.utc)
PRIMA = ADESSO - timedelta(seconds=120)
FINE = (ADESSO - timedelta(seconds=60)).timestamp()
order_manager.in_no_entry_hours = lambda ts, hours=None: ts < FINE
COMPLETO = "GOLD BUY NOW · Buy @ 4186 - 4181 · SL🔴4176 · TP✅4196 · TP✅4206"


def rapido(msg_id, direction="BUY", price=4186.0, date=PRIMA):
    invia(msg_id, f"Gold {direction.lower()} {price:g}", classe("NEW_SIGNAL", direction=direction, entry_min=price), date=date)


def livelli(intent):
    return classe(intent, direction="BUY", entry_min=4186.0, entry_max=4181.0, stop_loss=4176.0,
                  take_profit=[4196.0, 4206.0])


def vuoto():
    return not broker.positions and not broker.orders


scenario("Segnale nella fascia: nessun ordine, spiegato nel racconto e nel diario")
broker.reset(price=4185.0)
rapido(1)
check(vuoto() and operazione(1) is None, "nessun ordine, nessuna operazione")
blocchi = eventi("ENTRY_BLOCKED")
check(len(blocchi) == 1 and blocchi[0]["direction"] == "BUY" and blocchi[0]["entry_min"] == 4186.0,
      "diario: ENTRY_BLOCKED", blocchi)
check("🌙 [BUY 4186] non aperto: nessun nuovo ingresso tra le 03:00 e le 06:00" in racconto(), "racconto", racconto()[-300:])

scenario("La modifica con SL e TP arriva dopo la fine della fascia: non lo riapre (niente recupero)")
invia(1, COMPLETO, livelli("UPDATE_SIGNAL"), edit=True, date=PRIMA)
check(vuoto() and operazione(1) is None, "ancora nessun ordine", (len(broker.positions), len(broker.orders)))
invia(1, COMPLETO + " 💠", livelli("NEW_SIGNAL"), edit=True, date=PRIMA)
check(vuoto(), "neppure se l'agente la legge come segnale nuovo")
pulisci()

scenario("Il segnale completo come messaggio nuovo, scritto dopo la fascia: stesso segnale, non aperto")
rapido(2)
invia(3, COMPLETO, livelli("NEW_SIGNAL"))
check(vuoto(), "nessun ordine", (len(broker.positions), len(broker.orders)))
invia(3, COMPLETO + " 💠", livelli("UPDATE_SIGNAL"), edit=True)
check(vuoto(), "neppure con una sua modifica")
pulisci()

scenario("I comandi in risposta a un segnale bloccato non toccano un'altra operazione aperta")
rapido(4)
invia(5, "Gold buy 4187", classe("NEW_SIGNAL", direction="BUY", entry_min=4187.0))
check(len(broker.positions) == 2, "dopo la fascia si apre come sempre", len(broker.positions))
broker.move_price(4190.0)
prima = {t: (p.sl, p.tp) for t, p in broker.positions.items()}
trade_active(6, reply_to=4)
pareggio(7, reply_to=4)
invia(8, "Close now", classe("CLOSE_SIGNAL"), reply_to=4)
invia(9, "Lets close half", classe("UPDATE_SIGNAL", close_percentage=50.0), reply_to=4)
check({t: (p.sl, p.tp) for t, p in broker.positions.items()} == prima, "posizioni e stop invariati",
      {t: (p.sl, p.tp) for t, p in broker.positions.items()})
trade_active(10, reply_to=5)
check(len(broker.positions) == 1 and ticket(5, "e2")["be_active"], "il Trade Active sul segnale giusto funziona")
pulisci()

scenario("Operazione aperta prima della fascia: i comandi del trader valgono anche durante")
broker.reset(price=4185.0)
invia(11, "Gold buy 4186", classe("NEW_SIGNAL", direction="BUY", entry_min=4186.0))
rapido(12, price=4183.0)
check(len(broker.positions) == 2, "aperta la prima, non la seconda", len(broker.positions))
broker.move_price(4190.0)
invia(13, "Trade Active ✅ · Gold Buy Running 40+ Pips · BE+ ur entries",
      classe("UPDATE_SIGNAL", be=True, pips=[40.0]), reply_to=11, date=PRIMA)
check(len(broker.positions) == 1 and ticket(11, "e2")["be_active"], "e1 incassato, e2 a pareggio")
pulisci()

scenario("Trade Active su più righe in risposta a un segnale bloccato: le altre aperte vanno a pareggio, come sempre")
broker.reset(price=4185.0)
invia(14, "Gold buy 4186", classe("NEW_SIGNAL", direction="BUY", entry_min=4186.0))
rapido(15, price=4183.0)
broker.move_price(4190.0)
invia(16, "Trade Active ✅ · Gold Buy Running 60+ Pips · Gold Buy Running 40+ Pips · BE+ ur entries",
      classe("UPDATE_SIGNAL", be=True, pips=[60.0, 40.0]), reply_to=15)
check(len(broker.positions) == 2 and all(ticket(14, k)["be_active"] for k in ("e1", "e2")),
      "nessuna chiusura, e1 ed e2 a pareggio", [ticket(14, k)["be_active"] for k in ("e1", "e2")])
pulisci()

scenario("\"Again\" subito dopo la fascia, a meno di 5 minuti dal segnale bloccato: stesso setup, nessun ordine")
shutil.rmtree("storico", ignore_errors=True)   # le operazioni chiuse degli scenari sopra sarebbero più recenti
broker.reset(price=4185.0)
rapido(17)
invia(17, COMPLETO, livelli("UPDATE_SIGNAL"), edit=True, date=PRIMA)
invia(18, "Lets buy again", classe("NEW_SIGNAL", direction="BUY", reentry=True))
check(vuoto(), "nessun ordine", len(broker.positions))

scenario("\"Again\" più tardi: entra, con SL e TP che il trader ha scritto nel segnale bloccato")
L.manager.skipped_signals[17]["created_at"] -= 900
invia(19, "Try buy again", classe("NEW_SIGNAL", direction="BUY", reentry=True))
check(len(broker.positions) == 2 and all(vicino(posizione(19, k).sl, 4176.0) for k in ("e1", "e2")),
      "2 posizioni con SL 4176", [p.sl for p in broker.positions.values()])
check(sorted(p.tp for p in broker.positions.values()) == [4196.0, 4206.0], "TP 4196 / 4206")
broker.move_price(4190.0)
trade_active(20, reply_to=17)
check(len(broker.positions) == 1, "il Trade Active sul segnale bloccato vale per il suo re-entry", len(broker.positions))
pulisci()

scenario("I segnali bloccati restano in memoria dopo un riavvio")
broker.reset(price=4185.0)
rapido(21)
L.manager.skipped_signals = {}
L.manager.load_state_from_file()
L._last_text_by_msg.clear()
invia(21, COMPLETO, livelli("UPDATE_SIGNAL"), edit=True, date=PRIMA)
check(vuoto(), "la modifica dopo il riavvio non lo apre")
pulisci()

scenario("Errore di battitura nella fascia, corretto dopo: non aperto")
rapido(22, price=4286.0)
invia(22, "Gold buy 4186", classe("UPDATE_SIGNAL", direction="BUY", entry_min=4186.0), edit=True, date=PRIMA)
check(vuoto(), "nessun ordine")

fine()
