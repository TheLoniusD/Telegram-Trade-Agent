"""
Rigioco (prezzi.py): comandi del trader letti dai diari.

"Gold running 75pips now, close half and BE your entry" contiene due comandi:
chiusura parziale e pareggio. Il bot li esegue entrambi (prima la chiusura, poi
il pareggio; mai un Trade Active insieme a una chiusura parziale). Fino al 20/10
il rigioco teneva solo la chiusura e perdeva il pareggio: 13/10 SELL 4187 +210 $
nel rigioco (posizioni lasciate andare al TP) contro −31 $ reali (stop di
protezione), 20/10 SELL 4128 −77 $ contro −38 $.
"""
from banco import *

import prezzi

T0 = 1_760_950_000.0   # istante qualsiasi: il rigioco usa solo le differenze


def diario(*messaggi):
    """Eventi MESSAGE + CLASSIFIED come nel journal.jsonl, con il tempo già calcolato (_t)."""
    events = []
    for msg_id, seconds, text, intent, reply_to, data in messaggi:
        t = T0 + seconds
        events.append({"event": "MESSAGE", "msg_id": msg_id, "text": text, "reply_to": reply_to, "_t": t})
        events.append({"event": "CLASSIFIED", "msg_id": msg_id, "intent": intent, "data": data, "_t": t})
    return events


def dati(direction="SELL", entry_min=None, entry_max=None, stop_loss=None, take_profit=None,
         running_pips=None, move_sl_to_be=False, close_percentage=None):
    return {"symbol": "XAUUSD", "direction": direction, "entry_min": entry_min, "entry_max": entry_max,
            "stop_loss": stop_loss, "take_profit": take_profit or [], "is_reentry": False,
            "running_pips": running_pips or [],
            "update_details": {"move_sl_to_be": move_sl_to_be, "close_percentage": close_percentage,
                               "layer_target": None}}


SEGNALE = (1, 0, "GOLD SELL NOW\n\nSell @ 4128 - 4133\n\nSL🔴4138\nTP✅4118\nTP✅4108", "NEW_SIGNAL", None,
           dati(entry_min=4128.0, entry_max=4133.0, stop_loss=4138.0, take_profit=[4118.0, 4108.0]))
META_E_PAREGGIO = (3, 2400, "Gold running 75pips now, close half and BE your entry", "UPDATE_SIGNAL", 1,
                   dati(running_pips=[75.0], move_sl_to_be=True, close_percentage=50.0))


scenario("\"Close half and BE your entry\": chiusura parziale e pareggio, nell'ordine")
signals = prezzi.extract_signals(diario(SEGNALE, META_E_PAREGGIO))
kinds = [kind for _, kind, _ in signals[0]["events"]]
check(kinds == ["HALF", "BE"], "comandi: chiusura parziale, poi pareggio (non Trade Active)", kinds)

scenario("\"Lets close all first\" letto come aggiornamento al 100% (29/10): chiusura, non chiusura parziale")
CHIUDI_TUTTO = (5, 2400, "Gold is running 60pips from last entry now, lets close all first", "UPDATE_SIGNAL", None,
                dati(close_percentage=100.0))
signals = prezzi.extract_signals(diario(SEGNALE, CHIUDI_TUTTO))
kinds = [kind for _, kind, _ in signals[0]["events"]]
check(kinds == ["CLOSE"], "comando: chiusura di tutto", kinds)

scenario("\"Lets close half now\" e un minuto dopo \"close half and BE\" (20/10 SELL 4128): resta il pareggio")
SOLO_META = (2, 2340, "Lets close half now", "UPDATE_SIGNAL", 1, dati(close_percentage=50.0))
signals = prezzi.extract_signals(diario(SEGNALE, SOLO_META, META_E_PAREGGIO))
kinds = [kind for _, kind, _ in signals[0]["events"]]
check(kinds == ["HALF", "BE"], "la seconda chiusura parziale è ignorata, il pareggio no", kinds)

scenario("Ticket in perdita a \"close half and BE\": stop di protezione, non posizioni lasciate al TP")
# SELL a mercato a 4.128,20; al comando il prezzo è a 4.129,50 (in perdita: niente chiusura,
# pareggio rifiutato, protezione a 3/4 = 4.135,55); poi sale a 4.136 e scende fino a 4.105.
SPREAD = 0.2
prezzi_tick = [(1, 4128.2), (2400, 4129.5), (2405, 4136.0), (3000, 4115.0), (3600, 4105.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(diario(SEGNALE, META_E_PAREGGIO))[0]
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
reasons = sorted(x["reason"] for x in esito["tickets"].values())
check(reasons == ["protezione", "protezione"], "e1 ed e2 chiusi dallo stop di protezione", reasons)
check(vicino(esito["result"], -105.0, 0.5), "risultato −105 $ (3/4 del rischio), non i due TP",
      round(esito["result"], 2))

scenario("Segnale completo come messaggio nuovo (dal 21/12): un solo segnale, le risposte valgono per lui")
RAPIDO = (10, 0, "Gold sell now @4128", "NEW_SIGNAL", None, dati(entry_min=4128.0))
COMPLETO = (11, 60) + SEGNALE[2:]
IN_RISPOSTA = (12, 2400, "Gold running 75pips now, close half and BE your entry", "UPDATE_SIGNAL", 11,
               dati(running_pips=[75.0], move_sl_to_be=True, close_percentage=50.0))
signals = prezzi.extract_signals(diario(RAPIDO, COMPLETO, IN_RISPOSTA))
check(len(signals) == 1, "un segnale", len(signals))
check(prezzi.levels_at(signals[0], T0 + 100)["sl"] == 4138.0, "con lo SL del messaggio completo")
check([kind for _, kind, _ in signals[0]["events"]] == ["HALF", "BE"], "comandi collegati al segnale")
check(len(prezzi.extract_signals(diario(RAPIDO, COMPLETO), merge_full=False)) == 2,
      "variante \"doppio\": due segnali, come il bot fino al 26/12")

# Varianti del 20/10 per il pareggio colpito subito dopo il Trade Active (19–20/10):
# SELL a 4.128,20; Trade Active a 4.126,00 (e1 incassato), il prezzo torna a 4.128
# (colpisce il pareggio a 4.127,20) e poi scende fino a 4.105 (TP2 4.108).
TRADE_ACTIVE = (4, 600, "Trade Active ✅\nGold Sell Running 60+ Pips", "UPDATE_SIGNAL", 1,
                dati(running_pips=[60.0], move_sl_to_be=True))
prezzi_tick = [(1, 4128.2), (600, 4126.0), (630, 4128.0), (3000, 4115.0), (3600, 4105.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(diario(SEGNALE, TRADE_ACTIVE))[0]


def rigioca(strategia):
    rules = dict(prezzi.BASE_RULES, **prezzi.STRATEGIES[strategia][1])
    tickets = prezzi.simulate_signal(signal, points, rules, risk=140.0, hours=8)["tickets"]
    return {key: (x["reason"], x["sl"]) for key, x in tickets.items()}


scenario("Regole attuali: e1 incassato al Trade Active, e2 a pareggio colpito subito")
esito = rigioca("attuale")
check(esito["e1"][0] == "incasso TA", "e1 incassato al Trade Active", esito["e1"])
check(esito["e2"][0] == "BE" and vicino(esito["e2"][1], 4127.2), "e2 chiuso a pareggio (4.127,20)", esito["e2"])

scenario("Variante \"e2 senza pareggio\": e2 tiene lo SL del trader e arriva al TP2")
esito = rigioca("e2 senza pareggio")
check(esito["e1"][0] == "incasso TA", "e1 incassato al Trade Active", esito["e1"])
check(esito["e2"][0] == "TP" and esito["e2"][1] == 4138.0, "e2 al TP2 con lo SL del trader (4.138)", esito["e2"])

scenario("Variante \"pareggio a metà rischio\": stop di e2 a metà della distanza, arriva al TP2")
esito = rigioca("pareggio a metà rischio")
check(esito["e2"][0] == "TP" and vicino(esito["e2"][1], 4133.1), "e2 al TP2 con lo stop a 4.133,10", esito["e2"])

# Variante del 20/10 "segnale rapido senza agente": "Gold sell 4121" arriva a T0,
# l'agente lo classifica 3 secondi dopo. All'arrivo il prezzo è a 4.121,30 (nella zona),
# alla classificazione è sceso a 4.120,50 (oltre il bordo): con le regole attuali l'ordine
# resta limite a 4.121 e il prezzo non ci torna più; scende fino ai TP provvisori 4.111/4.101.
RAPIDO = [{"event": "MESSAGE", "msg_id": 7, "text": "Gold sell 4121", "reply_to": None, "_t": T0},
          {"event": "CLASSIFIED", "msg_id": 7, "intent": "NEW_SIGNAL", "_t": T0 + 3,
           "data": dati(entry_min=4121.0)}]
prezzi_tick = [(0.5, 4121.3), (3.5, 4120.5), (60, 4118.0), (600, 4110.0), (1200, 4100.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(RAPIDO)[0]

scenario("Segnale rapido: ora di arrivo del messaggio e formato riconosciuti")
check(signal["t_msg"] == T0 and signal["t"] == T0 + 3 and signal["quick"], "arrivo T0, classificazione T0+3, rapido",
      (signal["t_msg"] - T0, signal["t"] - T0, signal["quick"]))
check(prezzi.tick_windows([signal])[0][0] <= T0, "i tick partono dall'arrivo del messaggio")

scenario("Regole attuali: prezzo oltre il bordo alla classificazione, segnale mai entrato")
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
states = {key: (x["state"], x["price"]) for key, x in esito["tickets"].items()}
check(states == {"e1": ("pending", 4121.0), "e2": ("pending", 4121.0)} and esito["result"] == 0,
      "e1 ed e2 limite a 4.121, mai eseguiti", states)

scenario("Variante \"segnale rapido senza agente\": a mercato all'arrivo, e1 ed e2 ai TP")
esito = rigioca("segnale rapido senza agente")
check(esito["e1"][0] == "TP" and esito["e2"][0] == "TP", "e1 al TP1, e2 al TP2", esito)

scenario("Un segnale nel formato completo non cambia con la variante (passa comunque dall'agente)")
COMPLETO = [dict(RAPIDO[0], text="GOLD SELL NOW\n\nSell @ 4121 - 4126\n\nSL🔴4131"), RAPIDO[1]]
signal = prezzi.extract_signals(COMPLETO)[0]
check(not signal["quick"], "non è un segnale rapido")
check(rigioca("segnale rapido senza agente") == rigioca("attuale"), "stesso esito delle regole attuali")

# SL scritto male dal trader (22/10 SELL 4065, "SL 4175" invece di 4075): come il bot,
# il rigioco tiene lo SL provvisorio 4075. Il prezzo sale a 4.085 e poi scende fino ai TP.
SELL_4065 = (11, 0, "Gold sell 4065", "NEW_SIGNAL", None, dati(entry_min=4065.0))
SL_SBAGLIATO = (11, 60, "GOLD SELL NOW\n\nSell @ 4065 - 4070\n\nSL🔴4175\nTP✅4055\nTP✅4045", "UPDATE_SIGNAL",
                None, dati(entry_min=4065.0, entry_max=4070.0, stop_loss=4175.0, take_profit=[4055.0, 4045.0]))
prezzi_tick = [(1, 4065.1), (120, 4070.0), (1800, 4085.0), (3600, 4050.0), (5400, 4040.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(diario(SELL_4065, SL_SBAGLIATO))[0]

scenario("SL scritto male nel completamento (22/10 \"SL 4175\"): non vale, resta lo SL provvisorio")
livelli = prezzi.levels_at(signal, T0 + 60)
check(livelli["sl"] is None and livelli["entry_max"] == 4070.0 and livelli["tps"] == [4055.0, 4045.0],
      "zona e TP del trader applicati, SL 4175 scartato", livelli)
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
reasons = sorted(x["reason"] for x in esito["tickets"].values())
check(reasons == ["SL", "SL"] and vicino(esito["result"], -140.0, 0.5),
      "e1 ed e2 allo SL provvisorio 4075 (−140 $), non tenuti fino ai TP", (reasons, round(esito["result"], 2)))

scenario("Variante \"SL scritto male applicato (fino al 27/10)\": come il bot del 22/10, fino ai TP")
esito = rigioca("SL scritto male applicato (fino al 27/10)")
check(esito["e1"] == ("TP", 4175.0) and esito["e2"] == ("TP", 4175.0), "e1 ed e2 ai TP con lo SL 4175", esito)

# 28/10 BUY 4048: il messaggio nuovo non è mai arrivato, solo le sue modifiche. L'agente le
# classifica come aggiornamento; il bot le apre con il recupero (order_manager), il rigioco
# fino al 29/10 le ignorava (−126 $ reali, stop pieno, mancanti).
RECUPERO = [
    {"event": "MESSAGE", "msg_id": 21, "is_edit": True, "text": "Gold buy 4048", "reply_to": None, "_t": T0},
    {"event": "CLASSIFIED", "msg_id": 21, "intent": "UPDATE_SIGNAL", "_t": T0 + 4,
     "data": dati(direction="BUY", entry_min=4048.0)},
    {"event": "MESSAGE", "msg_id": 21, "is_edit": True, "reply_to": None, "_t": T0 + 60,
     "text": "GOLD BUY NOW\n\nBuy @ 4048 - 4043\n\nSL🔴4038\nTP✅4058\nTP✅4068"},
    {"event": "CLASSIFIED", "msg_id": 21, "intent": "UPDATE_SIGNAL", "_t": T0 + 64,
     "data": dati(direction="BUY", entry_min=4048.0, entry_max=4043.0, stop_loss=4038.0, take_profit=[4058.0, 4068.0])},
]

scenario("Segnale arrivato solo come modifica (28/10 BUY 4048): il rigioco lo apre come il recupero del bot")
signals = prezzi.extract_signals(RECUPERO)
check(len(signals) == 1 and signals[0]["buy"] and signals[0]["t"] == T0 + 4, "un segnale BUY dalla classificazione delle 04:09",
      [(s["label"], s["t"] - T0) for s in signals])
livelli = prezzi.levels_at(signals[0], T0 + 64) if signals else {}
check(livelli.get("sl") == 4038.0 and livelli.get("tps") == [4058.0, 4068.0], "la modifica completa dà SL e TP", livelli)

scenario("Un aggiornamento con prezzo in risposta a un segnale noto resta un comando, non un segnale nuovo")
RISPOSTA = [dict(RECUPERO[0], msg_id=22, reply_to=1), dict(RECUPERO[1], msg_id=22)]
signals = prezzi.extract_signals(diario(SEGNALE) + RISPOSTA)
check(len(signals) == 1 and signals[0]["id"] == 1, "solo il segnale SELL 4128", [s["id"] for s in signals])

# "Cut lose 60pips now" (19/11), senza risposta, che l'agente legge come aggiornamento
# senza modifiche: come il bot dal 24/11, chiusura dell'ultimo segnale se in perdita.
# SELL a 4.128,20; al messaggio il prezzo è a 4.131 (in perdita), poi sale oltre lo SL 4.138.
CUT = (8, 600, "Cut lose 60pips now", "UPDATE_SIGNAL", None, dati(direction=None))
prezzi_tick = [(1, 4128.2), (600, 4131.0), (1200, 4140.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(diario(SEGNALE, CUT))[0]

scenario("\"Cut lose 60pips now\" letto dall'agente come aggiornamento: comando di cut loss sull'ultimo segnale")
kinds = [kind for _, kind, _ in signal["events"]]
check(kinds == ["CUT"], "comando: cut loss", kinds)
esito = rigioca("attuale")
check(all(r == "cut loss" for r, _ in esito.values()), "e1 ed e2 chiusi dal cut loss, non allo SL", esito)

scenario("Variante \"senza cut loss (fino al 24/11)\": come il bot di prima, allo stop pieno")
esito = rigioca("senza cut loss (fino al 24/11)")
check(all(r == "SL" for r, _ in esito.values()), "e1 ed e2 allo SL del trader", esito)

scenario("Cut loss con l'operazione in guadagno: niente chiusura")
prezzi_tick = [(1, 4128.2), (600, 4125.0), (1200, 4140.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
esito = rigioca("attuale")
check(all(r == "SL" for r, _ in esito.values()), "resta lo SL del trader", esito)

scenario("Cut loss condizionato (\"if solid break\"): nessun cut loss")
CONDIZIONATO = (9, 600, "Cut lose if solid break 4136", "UPDATE_SIGNAL", 1, dati(stop_loss=4136.0))
signal = prezzi.extract_signals(diario(SEGNALE, CONDIZIONATO))[0]
check("CUT" not in [kind for _, kind, _ in signal["events"]], "nessun comando di cut loss",
      [kind for _, kind, _ in signal["events"]])

# 02/11: "Gold buy 3898" con il prezzo a 3.900,50, poi la modifica con la zona scritta male
# ("Buy @ 3898 - 3993" invece di 3893). Il bot lascia l'ordine limite a 3.898 (una modifica
# cambia solo SL e TP), mai eseguito. Il rigioco fino al 26/12 lo spostava al bordo nuovo, 3.993,
# e lo dava per eseguito a quel prezzo: -1.120 $ inesistenti.
BUY_3898 = (31, 0, "Gold buy 3898", "NEW_SIGNAL", None, dati(direction="BUY", entry_min=3898.0))
ZONA_SBAGLIATA = (31, 64, "GOLD BUY NOW\n\nBuy @ 3898 - 3993\n\nSL🔴3888\nTP✅3908\nTP✅3918", "UPDATE_SIGNAL", None,
                  dati(direction="BUY", entry_min=3898.0, entry_max=3993.0, stop_loss=3888.0,
                       take_profit=[3908.0, 3918.0]))
prezzi_tick = [(1, 3900.5), (60, 3901.0), (70, 3902.0), (600, 3907.0), (1200, 3909.0)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
signal = prezzi.extract_signals(diario(BUY_3898, ZONA_SBAGLIATA))[0]

scenario("Zona scritta male nella modifica (02/11 \"3898 - 3993\"): l'ordine in attesa resta a 3.898, mai eseguito")
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
stati = {key: (x["state"], x["price"]) for key, x in esito["tickets"].items()}
check(stati == {"e1": ("pending", 3898.0), "e2": ("pending", 3898.0)} and esito["result"] == 0,
      "e1 ed e2 limite a 3.898, risultato 0", (stati, round(esito["result"], 1)))

scenario("Se il prezzo torna a 3.898 l'ordine entra lì, con SL e TP del trader")
prezzi_tick = [(1, 3900.5), (70, 3902.0), (600, 3897.5), (1200, 3908.5), (1800, 3918.5)]
points = [(T0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
check(all(x["entry"] == 3898.0 and x["orig_sl"] == 3888.0 and x["reason"] == "TP" for x in esito["tickets"].values()),
      "ingresso 3.898, SL 3.888, ai due TP", {k: (x["entry"], x["orig_sl"], x["reason"]) for k, x in esito["tickets"].items()})
check(vicino(esito["result"], 210.0, 0.5), "risultato +210 $ (70 + 140)", round(esito["result"], 1))

# Bordo corretto di 2 $ nella modifica (22/10 SELL 4064, poi "Sell @ 4066 - 4071"): anche qui
# il bot lascia l'ordine dov'era; si controlla che bot e rigioco facciano la stessa cosa.
broker.reset(price=4062.0)
invia(41, "Gold sell 4064", classe("NEW_SIGNAL", direction="SELL", entry_min=4064.0))
invia(41, "GOLD SELL NOW · Sell @ 4066 - 4071 · SL🔴4076 · TP✅4056 · TP✅4046",
      classe("UPDATE_SIGNAL", direction="SELL", entry_min=4066.0, entry_max=4071.0, stop_loss=4076.0,
             take_profit=[4056.0, 4046.0]), edit=True)
SELL_4064 = (41, 0, "Gold sell 4064", "NEW_SIGNAL", None, dati(entry_min=4064.0))
BORDO_4066 = (41, 60, "GOLD SELL NOW\n\nSell @ 4066 - 4071", "UPDATE_SIGNAL", None,
              dati(entry_min=4066.0, entry_max=4071.0, stop_loss=4076.0, take_profit=[4056.0, 4046.0]))
signal = prezzi.extract_signals(diario(SELL_4064, BORDO_4066))[0]
points = [(T0 + s, 0, 4062.0, 4062.0, 4062.0, 4062.0, SPREAD) for s in (1, 60, 120)]

scenario("Bordo spostato di 2 $ dalla modifica (22/10): bot e rigioco lasciano l'ordine a 4.064, con SL e TP nuovi")
bot = sorted((o.price_open, o.sl, o.tp) for o in broker.orders.values())
esito = prezzi.simulate_signal(signal, points, dict(prezzi.BASE_RULES), risk=140.0, hours=8)
rig = sorted((x["price"], x["sl"], x["tp"]) for x in esito["tickets"].values())
check(bot == [(4064.0, 4076.0, 4046.0), (4064.0, 4076.0, 4056.0)], "bot: limite 4.064, SL 4.076, TP 4.056 / 4.046", bot)
check(rig == bot, "rigioco: uguale al bot", rig)
pulisci()

# Fascia oraria senza nuovi ingressi (26/12): conta l'ora italiana del messaggio.
# Il banco spegne la fascia del bot; il rigioco usa la funzione vera.
prezzi.in_no_entry_hours = fascia_vera
prezzi_tick = [(1, 4128.2), (1200, 4117.0), (2400, 4107.0)]


def segnale_alle(ora_utc):
    """Il SELL 4128 scritto il 28/12 alle ora_utc (ora italiana = UTC+1), con prezzi che vanno ai due TP."""
    t0 = datetime(2026, 12, 28, ora_utc, 30, tzinfo=timezone.utc).timestamp()
    events = [dict(e, _t=e["_t"] - T0 + t0) for e in diario(SEGNALE)]
    return prezzi.extract_signals(events)[0], [(t0 + s, 0, p, p, p, p, SPREAD) for s, p in prezzi_tick]


def risultato(ora_utc, strategia):
    segnale, punti = segnale_alle(ora_utc)
    rules = dict(prezzi.BASE_RULES, **prezzi.STRATEGIES[strategia][1])
    return prezzi.simulate_signal(segnale, punti, rules, risk=140.0, hours=8)


scenario("Fascia 03–06: segnale delle 04:30 non aperto con le regole attuali, aperto con la variante di prima")
check(prezzi.BASE_RULES["no_entry"] == order_manager.NO_ENTRY_HOURS, "stessa fascia del bot")
esito = risultato(3, "attuale")
check(not esito["started"] and esito["result"] == 0, "non aperto", esito)
esito = risultato(3, "ingressi anche 03-06 (fino al 26/12)")
check(esito["started"] and esito["result"] > 100, "variante di prima: ai due TP", round(esito["result"], 1))
esito = risultato(6, "attuale")
check(esito["started"] and esito["result"] > 100, "segnale delle 07:30 aperto come sempre", round(esito["result"], 1))

fine()
