"""
Segnale completo mandato come messaggio NUOVO dopo quello rapido.

Fino al 18/12 il trader modificava "Gold sell now @3670" aggiungendo zona, SL e
TP. Dal 21/12 manda un secondo messaggio: il bot apriva due volte lo stesso
segnale (36 volte in 4 giorni, rischio 4%, fino a 10 posizioni insieme) e i
"Trade Active", che rispondono al secondo messaggio, non raggiungevano le prime
posizioni. Regola: entro 5 minuti, stessa direzione e stesso prezzo, il
segnale completo completa quello rapido (prezzo entro 2 $).
"""
import glob
import os

from banco import *


def nuovo():
    """Scenario pulito: anche lo storico, dove resterebbero i segnali chiusi allo stesso prezzo."""
    pulisci()
    for path in glob.glob(os.path.join("storico", "*.jsonl")):
        os.remove(path)


def rapido(msg_id, direction="SELL", price=3670.0):
    invia(msg_id, f"Gold {direction.lower()} now @{price:g}",
          classe("NEW_SIGNAL", direction=direction, entry_min=price))


def completo(msg_id, direction="SELL", low=3670.0, high=3675.0, sl=3680.0, tps=(3665.0, 3660.0), edit=False):
    invia(msg_id, f"GOLD {direction} NOW\n\n{direction.title()} @ {low:g} - {high:g}\n\nSL🔴{sl:g}\nTP✅{tps[0]:g}\nTP✅{tps[1]:g}",
          classe("NEW_SIGNAL", direction=direction, entry_min=low, entry_max=high, stop_loss=sl, take_profit=list(tps)),
          edit=edit)


def chiudi_allo_stop():
    for t in list(broker.positions):
        broker.broker_close(t, "SL", price=3680.0)
    controllo_periodico()


scenario("Rapido a mercato e completo come messaggio nuovo: una sola operazione con i livelli del trader")
broker.reset(price=3670.2)
rapido(1)
completo(2)
check(len(broker.positions) == 2, "restano 2 posizioni", len(broker.positions))
check(sorted(p.tp for p in broker.positions.values()) == [3660.0, 3665.0], "TP del trader (3665 / 3660)",
      [p.tp for p in broker.positions.values()])
check(all(p.sl == 3680.0 for p in broker.positions.values()), "SL 3680", [p.sl for p in broker.positions.values()])
check(operazione(2) is None, "nessuna operazione per il secondo messaggio")
check("completa il segnale" in racconto(), "racconto: il messaggio completa il segnale")

scenario("\"Trade Active\" in risposta al messaggio completo: agisce sull'operazione")
broker.move_price(3665.5)
trade_active(3, 2, direction="SELL", pips=45.0)
check(len(broker.positions) == 1, "un ticket incassato, uno resta", len(broker.positions))
check("3670" in schede() and "Trade Active" in schede(), "scheda: il Trade Active è collegato all'operazione")

scenario("Modifica del messaggio completo (SL nuovo): vale per la stessa operazione")
invia(2, "GOLD SELL NOW\n\nSell @ 3670 - 3675\n\nSL🔴3672\nTP✅3665\nTP✅3660",
      classe("UPDATE_SIGNAL", direction="SELL", entry_min=3670.0, entry_max=3675.0, stop_loss=3672.0,
             take_profit=[3665.0, 3660.0]), edit=True)
check([p.sl for p in broker.positions.values()] == [3672.0], "SL 3672 sul ticket rimasto",
      [p.sl for p in broker.positions.values()])
nuovo()

scenario("Ordini limite in attesa: il completo non ne aggiunge altri e ne aggiorna SL e TP")
broker.reset(price=3667.0)
rapido(10)
completo(11)
check(len(broker.orders) == 2 and not broker.positions, "2 ordini in attesa, nessuna posizione",
      (len(broker.orders), len(broker.positions)))
check(sorted(o.tp for o in broker.orders.values()) == [3660.0, 3665.0], "TP del trader sugli ordini",
      [o.tp for o in broker.orders.values()])
nuovo()

scenario("Rapido già chiuso allo stop quando arriva il completo: nessuna nuova posizione, nemmeno alle sue modifiche")
broker.reset(price=3670.2)
rapido(20)
chiudi_allo_stop()
completo(21)
check(not broker.positions and not broker.orders, "nessuna nuova posizione", len(broker.positions))
check("già chiuso" in racconto(), "racconto: segnale già chiuso")
L.manager.load_state_from_file()
invia(21, "GOLD SELL NOW\n\nSell @ 3670 - 3675\n\nSL🔴3681\nTP✅3665\nTP✅3660",
      classe("UPDATE_SIGNAL", direction="SELL", entry_min=3670.0, entry_max=3675.0, stop_loss=3681.0,
             take_profit=[3665.0, 3660.0]), edit=True)
check(not broker.positions and not broker.orders, "la modifica non lo riapre (anche dopo un riavvio)",
      len(broker.positions))
nuovo()

scenario("BUY: il prezzo del segnale completo è il bordo alto della zona")
broker.reset(price=3619.8)
rapido(30, "BUY", 3620.0)
completo(31, "BUY", low=3615.0, high=3620.0, sl=3610.0, tps=(3625.0, 3630.0))
check(len(broker.positions) == 2, "restano 2 posizioni", len(broker.positions))
nuovo()

scenario("21/12: rapido \"3646\" e completo \"Sell @ 3647\": è lo stesso segnale")
broker.reset(price=3646.2)
rapido(35, price=3646.0)
completo(36, low=3647.0, high=3652.0, sl=3657.0, tps=(3642.0, 3637.0))
check(len(broker.positions) + len(broker.orders) == 2, "una sola operazione", (len(broker.positions), len(broker.orders)))
nuovo()

scenario("Prezzo diverso: è un altro segnale")
broker.reset(price=3670.2)
rapido(40)
completo(41, low=3665.0, high=3670.0, sl=3675.0, tps=(3655.0, 3645.0))
check(len(broker.positions) + len(broker.orders) == 4, "2 operazioni", len(broker.positions) + len(broker.orders))
nuovo()

scenario("Direzione opposta: è un altro segnale")
broker.reset(price=3670.2)
rapido(45)
completo(46, "BUY", low=3665.0, high=3670.0, sl=3660.0, tps=(3680.0, 3690.0))
check(operazione(46) is not None, "il BUY è aperto")
nuovo()

scenario("Completo 6 minuti dopo il rapido: è un altro segnale")
broker.reset(price=3670.2)
rapido(50)
operazione(50)["created_at"] -= 360
completo(51)
check(len(broker.positions) == 4, "4 posizioni", len(broker.positions))
nuovo()

scenario("Due segnali completi allo stesso prezzo: il secondo non completa un segnale già completo")
broker.reset(price=3670.2)
completo(60)
completo(61)
check(len(broker.positions) == 4, "4 posizioni", len(broker.positions))
nuovo()

scenario("Rapido rifiutato (prezzo scritto male): il completo corretto apre")
broker.reset(price=3670.2)
rapido(70, price=3570.0)
completo(71)
check(len(broker.positions) == 2, "2 posizioni dal messaggio corretto", len(broker.positions))
nuovo()

scenario("Ordine limite eseguito: la scheda non lo lascia \"in attesa\" (24/12 SELL 3640)")
broker.reset(price=3667.0)
rapido(80)
for order in list(broker.orders):
    broker.fill_order(order)
controllo_periodico()
check("in attesa" not in schede().split("═══")[-1], "scheda senza \"in attesa\"", schede().split("═══")[-1])

fine()
