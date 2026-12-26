import asyncio
import json
import os
import re
import threading
import time
import traceback

from telethon import TelegramClient, events

from dotenv import load_dotenv
load_dotenv()

import journal
from agent_classifier import agent_classify_telegram_message, warm_up_agent
from order_manager import OrderManager, CLOSABLE_STATUSES, WAITING_MT5, ticket_tp_index, cut_loss_now
from risk_manager import RiskManager, zone_bounds
from mt5_executor import MT5Executor, MT5UnavailableError
from market_hours import is_market_time_open
from logger_config import now_local, setup_logger

logger = setup_logger(__name__)

manager = OrderManager()
risk_agent = RiskManager()
mt5_agent = MT5Executor()

# ==========================================
# CONFIGURAZIONI TELEGRAM
# ==========================================
# Puoi usare le variabili d'ambiente o inserire i dati direttamente qui sotto
TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "")

# Può essere il link (es: 'https://t.me/tuocanale'), l'username (es: '@tuocanale') o l'ID numerico del canale/gruppo
TARGET_CHANNEL = os.getenv("TARGET_CHANNEL", "")

# Inizializzazione del client Telethon (creerà una sessione locale chiamata 'session_test')
tg_client = TelegramClient('session_test', TELEGRAM_API_ID, TELEGRAM_API_HASH)

# Mittenti autorizzati: ID Telegram separati da virgola in ALLOWED_SENDER_IDS (.env).
# Vuoto = accetta tutti i messaggi di TARGET_CHANNEL: è il caso del canale
# ufficiale, dove i post arrivano con l'ID del canale e non di una persona.
ALLOWED_SENDER_IDS = {int(x) for x in os.getenv("ALLOWED_SENDER_IDS", "").replace(" ", "").split(",") if x}

# Simbolo su cui verifichiamo l'apertura del mercato prima di classificare
TRADED_SYMBOL = "XAUUSD"

# Controllo periodico mentre il bot gira da solo: posizioni chiuse dal broker
# (TP/SL scattati, chiusure manuali), stato della connessione a MT5 e un
# battito di vita nel log per capire, a posteriori, se il bot era attivo.
MONITOR_INTERVAL_SECONDS = 30
HEARTBEAT_INTERVAL_SECONDS = 4 * 3600

# Chiusure registrate senza esito perché lo storico di MT5 non lo aveva ancora:
# il 03/11 il TP2 del BUY 3905 è scattato con MT5 scollegato e alla
# riconnessione la posizione non c'era più ma lo storico era vuoto (+126 $
# mai registrati, operazione segnata a +1,50 $). Si riprova a ogni controllo
# periodico per questo tempo (mt5_ticket -> chi l'ha chiusa, operazione, da quando).
CLOSE_INFO_RETRY_SECONDS = 30 * 60
_close_info_missing = {}

# I messaggi inoltrati nel canale sono testimonianze dei follower ("Thanks sir",
# "Got it..continue sell👍"), mai segnali del trader: il 23/09 lo erano tutti.
# Scartarli prima dell'agente risparmia token ed evita che un "continue sell"
# di un follower venga scambiato per un comando.
IGNORE_FORWARDED_MESSAGES = True

# Margine del BE in $ oltre il prezzo di ingresso: lo SL va a ingresso + BE_OFFSET
# per un BUY e a ingresso - BE_OFFSET per un SELL, così un ritorno al prezzo di
# ingresso chiude con un piccolo guadagno invece che a zero. 0 = BE esatto.
# Il 23/09 un SELL portato a BE esatto si è chiuso a 0,00 due minuti dopo.
# 1 $ dall'11/10: nel rigioco con i tick 24/09-09/10 +172 $ rispetto a 0,5 $,
# meglio in 9 giorni su 12; se MT5 lo rifiuta (prezzo troppo vicino) si prova
# il pareggio ridotto (BE_FALLBACK_OFFSET) e poi lo stop di protezione.
BE_OFFSET = float(os.getenv("BE_OFFSET", "1.0"))
# Pareggio ridotto: se MT5 rifiuta il pareggio pieno (prezzo troppo vicino), si
# prova ingresso ± questo prima dello stop di protezione. Nel rigioco i 4 casi
# in cui +1 $ veniva rifiutato chiudevano con la protezione a 1/4 (-21 $
# ciascuno) mentre +0,5 $ sarebbe stato accettato. 0 = nessun gradino ridotto.
BE_FALLBACK_OFFSET = float(os.getenv("BE_FALLBACK_OFFSET", "0.5"))

# Seconda fase dell'ingresso: dopo questi minuti gli ordini limite non eseguiti
# vengono avvicinati al prezzo del segnale (vedi ENTRY_ZONE_DEPTH in risk_manager).
ENTRY_TIGHTEN_AFTER_SECONDS = int(float(os.getenv("ENTRY_TIGHTEN_AFTER_MINUTES", "3")) * 60)

# "Trade Active": quanti ticket al massimo si incassano (ne resta sempre almeno 1).
TRADE_ACTIVE_MAX_CLOSE = int(os.getenv("TRADE_ACTIVE_MAX_CLOSE", "2"))
# Ingressi entro questa distanza dal peggiore contano come lo stesso prezzo:
# si chiude prima il ticket sul TP1 e resta quello sul TP2 (08/10 SELL 4129:
# e2 entrato 10 centesimi peggio di e1 veniva chiuso al posto del TP1).
TRADE_ACTIVE_TIE_DOLLARS = float(os.getenv("TRADE_ACTIVE_TIE", "0.5"))

# Dove va lo SL quando il trader chiede il BE.
# 'entry' = ingresso + BE_OFFSET (default). Il 29/09 il pareggio a metà zona
#           ha chiuso in perdita 5 operazioni su 5 in una giornata laterale.
# 'zone'  = a metà della zona del trader, vicino al SUO pareggio (lui entra in
#           più punti della zona). Il 28/09 lo SL a ingresso+0,5 veniva preso
#           da risalite normali di 1-2$ dopo 1-2 minuti, mentre il trader restava
#           dentro fino al TP. Per chi è entrato sul bordo è una piccola perdita
#           possibile (max metà zona), ma MT5 lo accetta anche se in quel momento
#           siamo leggermente in perdita. Per i ticket entrati oltre metà zona, e
#           per i re-entry senza zona, resta ingresso + BE_OFFSET.
BE_MODE = os.getenv("BE_MODE", "entry")

# Filtro locale PRIMA dell'agente: un messaggio senza nemmeno una parola del
# lessico operativo (solo emoji, "Another profitable day💪", "Thanks sir",
# "READY US SESSION") non può essere un comando, quindi non paghiamo una
# classificazione per sentirci dire IGNORE. L'elenco è volutamente largo:
# meglio una chiamata in più che un segnale perso. Verificato su tutti i
# messaggi del 23/09: nessun segnale o comando reale viene scartato.
OPERATIVE_KEYWORDS = re.compile(
    r"\b(buy|sell|long|short|tp\d?|sl|be\+?|b/e|break\s*even|breakeven|close[ds]?|closing|exit|cut|invalid\w*|"
    r"entry|entries|hit|protect|secure|layers?|collect|half|partial|stop|targets?|gold|xau\w*|again|"
    r"zero\s*float|trade\s*active|risk|hold|pips?)\b",
    re.IGNORECASE,
)

# Il trader tende a ripetere lo stesso comando a distanza di pochi minuti
# (23/09: "Lets close half now" alle 13:40, "Running 65 pips, close half set
# your BE" alle 13:42). Una seconda chiusura parziale sulla stessa operazione
# entro questa finestra è considerata la stessa istruzione: non si chiude altro
# volume (il BE richiesto nel messaggio viene comunque applicato).
PARTIAL_CLOSE_REPEAT_WINDOW_SECONDS = 15 * 60

# Guadagno minimo (in $ di prezzo, dal NOSTRO ingresso) prima di spostare lo SL
# al BE. Il 24/09 il BE applicato appena possibile ha chiuso 7 operazioni su 12
# entro 30 s - 3 min, spesso prima che andassero a TP: il trader conta i pips
# dalla sua zona di ingresso, che è più favorevole del nostro ingresso a
# mercato, quindi quando scrive "BE+" noi siamo spesso appena in pari. Finché
# la posizione non ha questo margine il BE resta in attesa e lo SL originale
# continua a proteggerla. 0 = BE appena il broker lo accetta.
# Default 0: il 25/09, con 3$, 22 BE sono rimasti in attesa e diverse posizioni
# sono finite a stop loss pieno invece che al BE (-638 nella giornata).
BE_MIN_PROFIT = float(os.getenv("BE_MIN_PROFIT", "0"))

# Correzioni di vecchi messaggi: il 25/09 alle 09:49 il trader ha corretto un
# messaggio delle 06:44 ("Lets closed hold now" -> "Lets closed half now") e il
# bot l'ha eseguito come comando nuovo, chiudendo metà dell'operazione aperta
# in quel momento, che non c'entrava. L'edit di un messaggio più vecchio di
# così, che non sia un segnale ancora aperto, viene registrato ma non esegue nulla.
EDIT_MAX_AGE_SECONDS = 10 * 60

# Telegram segnala come "modifica" anche i cambi di reazioni e visualizzazioni
# dei post del canale, con il testo e la data di modifica vecchi. Di solito il
# filtro "testo non cambiato" li scarta, ma dopo un riavvio il bot non ricorda
# più i testi: il 29/09 alle 09:13 due di questi falsi edit del SELL 4144
# (modificato davvero alle 08:25) sono stati riclassificati e, con l'agente
# funzionante, avrebbero riportato lo SL da pareggio a quello originale del
# trader. Una modifica vera ha la data di modifica di pochi secondi fa.
EDIT_FRESHNESS_SECONDS = 120

# Ordini limite nella zona non ancora eseguiti dopo questo tempo vengono
# cancellati: il prezzo è partito senza tornare nella zona del trader.
ENTRY_ORDER_EXPIRY_SECONDS = int(os.getenv("ENTRY_ORDER_EXPIRY_MINUTES", "30")) * 60

# Ingresso rifiutato con MT5 scollegato: per quanto tempo dall'arrivo del segnale
# si riprova appena MT5 torna (vedi wait_for_mt5). Il 17/11 MT5 è tornato dopo 5
# minuti e mezzo dallo scollegamento, 4 e mezzo dopo il segnale.
ENTRY_MT5_WAIT_SECONDS = int(os.getenv("ENTRY_MT5_WAIT_SECONDS", "300"))

# Ultimo testo visto per ogni messaggio: il canale genera molti edit che non
# cambiano il testo (il 23/09 15 su 20). Riclassificarli costa token e rischia
# di ripetere azioni già eseguite.
_last_text_by_msg: dict = {}
_LAST_TEXT_MAX_ENTRIES = 1000

# GIF del trader prima dei segnali: il bot riscalda l'agente (vedi
# handle_media_without_text) solo se non lo ha chiamato da almeno questo tempo.
# Una GIF arrivata subito dopo un'altra chiamata lo trova già pronto.
AGENT_WARMUP_MIN_GAP_SECONDS = 300
_last_agent_call = None     # time.monotonic() dell'ultima chiamata all'agente (o riscaldamento)
_warmup_thread = None       # ultimo riscaldamento lanciato (i test lo aspettano)

# Agente che non risponde. Dal 09/11 alle 03:05 all'11/11 alle 19:37 ogni chiamata
# è fallita (credito Anthropic esaurito, poi chiave non valida): il bot scriveva un
# errore per messaggio e andava avanti, circa 33 segnali persi, e STATO.md diceva
# "Tutto regolare". Ora il primo errore apre lo stato "agente non raggiungibile"
# (AGENT_DOWN), ogni messaggio perso lo dice (AGENT_ERROR), il battito lo ripete e
# la prima chiamata riuscita lo chiude (AGENT_UP). STATO.md legge queste righe.
_agent_down = None          # {"since": ora locale ISO, "messages": messaggi non classificati, "error": ultimo errore}
_agent_lock = threading.Lock()  # il riscaldamento gira in un altro thread


def _short_error(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"[:300]


def agent_failed(e: Exception, where: str, msg_id=None) -> None:
    """Una chiamata all'agente non è riuscita (classificazione o riscaldamento)."""
    global _agent_down
    error = _short_error(e)
    with _agent_lock:
        first = _agent_down is None
        if first:
            _agent_down = {"since": now_local().isoformat(timespec="seconds"), "messages": 0}
        if where == "classificazione":
            _agent_down["messages"] += 1
        _agent_down["error"] = error
        state = dict(_agent_down)
    if first:
        logger.error(f"🚨 Agente non raggiungibile ({where}): {error}", exc_info=e)
        journal.record("AGENT_DOWN", where=where, error=error, since=state["since"], msg_id=msg_id)
    else:
        logger.warning(f"🚨 Agente ancora non raggiungibile ({where}): {error}")
        journal.record("AGENT_ERROR", where=where, error=error, since=state["since"], messages=state["messages"],
                       msg_id=msg_id)


def agent_ok() -> None:
    """Una chiamata all'agente è riuscita: se non rispondeva, il problema è finito."""
    global _agent_down
    with _agent_lock:
        state, _agent_down = _agent_down, None
    if state:
        logger.warning(f"✅ Agente di nuovo raggiungibile (non rispondeva dal {state['since']}, "
                       f"{state['messages']} messaggi non classificati)")
        journal.record("AGENT_UP", since=state["since"], messages=state["messages"], last_error=state.get("error"))


def levels_match_direction(direction: str, stop_loss, take_profit) -> bool:
    """
    SL e TP devono stare ai lati opposti coerenti con la direzione: per un BUY
    SL sotto e TP sopra, per un SELL il contrario. Intercetta un messaggio con
    i livelli dell'operazione opposta (es. edit "GOLD BUY" su una posizione SELL),
    che MT5 rifiuterebbe comunque con "Invalid stops".
    """
    if stop_loss is None or take_profit is None:
        return True
    if direction == "BUY":
        return stop_loss < take_profit
    if direction == "SELL":
        return stop_loss > take_profit
    return True


def breakeven_price(tp_config: dict, trade: dict = None):
    """Prezzo dello SL di breakeven per un ticket (vedi BE_OFFSET e BE_MODE)."""
    entry = tp_config.get("entry_price")
    if entry is None:
        return None
    direction = tp_config.get("direction")
    offset = BE_OFFSET if direction == "BUY" else -BE_OFFSET
    be = entry + offset
    zone = zone_bounds(direction, trade.get("entry_min"), trade.get("entry_max")) if trade and BE_MODE == "zone" else None
    if zone:
        mid = (zone[0] + zone[1]) / 2
        # Il più lontano dal prezzo tra i due: sotto per un BUY, sopra per un SELL
        be = min(be, mid) if direction == "BUY" else max(be, mid)
    return round(be, 2)


def reduced_breakeven_price(tp_config: dict, trade: dict = None):
    """Pareggio ridotto (ingresso ± BE_FALLBACK_OFFSET), solo se meno stretto del pareggio pieno."""
    entry, be_price = tp_config.get("entry_price"), breakeven_price(tp_config, trade)
    if entry is None or be_price is None or BE_FALLBACK_OFFSET <= 0:
        return None
    buy = tp_config.get("direction") == "BUY"
    level = round(entry + BE_FALLBACK_OFFSET if buy else entry - BE_FALLBACK_OFFSET, 2)
    return level if (level < be_price if buy else level > be_price) else None


def sl_already_protective(tp_config: dict, be_price) -> bool:
    """True se lo SL attuale del ticket protegge già almeno quanto il BE."""
    sl = tp_config.get("stop_loss")
    if sl is None or be_price is None:
        return False
    return sl >= be_price if tp_config.get("direction") == "BUY" else sl <= be_price


def be_margin_reached(mt5_ticket: int, quiet: bool = False) -> bool:
    """
    True se la posizione è in guadagno di almeno BE_MIN_PROFIT $ rispetto al
    nostro ingresso. Se il guadagno non è misurabile (TEST MODE, MT5 senza
    dati) non blocca il BE: decide MT5 se accettarlo.
    """
    if BE_MIN_PROFIT <= 0:
        return True
    try:
        move = mt5_agent.favorable_move(mt5_ticket)
    except MT5UnavailableError:
        return False
    if move is None or move >= BE_MIN_PROFIT:
        return True
    if not quiet:
        logger.debug(f"⏳ BE del ticket {mt5_ticket} in attesa: guadagno attuale {move:+.2f}$, "
                    f"minimo richiesto {BE_MIN_PROFIT}$. Lo SL originale resta attivo.")
    return False


def mark_closed_if_complete(trade: dict) -> None:
    """Un'operazione è chiusa quando lo sono tutti i suoi ticket aperti su MT5."""
    opened = [t for t in trade.get("tickets", {}).values() if t.get("mt5_ticket")]
    if opened and all(t.get("closed") for t in opened):
        trade["status"] = "CLOSED"


def execute_trade_active(trade: dict, trader_pips: float) -> None:
    """
    "Trade Active ... Running N+ Pips": chiude i ticket entrati al prezzo
    peggiore, al massimo 2, lasciandone sempre aperto almeno 1 (con 4 aperti
    ne chiude 2, con 2 ne chiude 1, con 1 nessuno), così resta la possibilità
    del TP. A parità di prezzo chiude prima quello sul TP1: resta aperto quello
    sul TP2, che punta al movimento più lungo. Un ticket in perdita non viene
    chiuso in perdita. Gli altri vanno poi a pareggio. Una volta per operazione.
    """
    if trade.get("trade_active_closed"):
        return
    filled = [(k, t) for k, t in trade.get("tickets", {}).items()
              if t.get("mt5_ticket") and not t.get("closed") and not t.get("pending")]
    to_close = min(TRADE_ACTIVE_MAX_CLOSE, len(filled) - 1)
    if to_close <= 0:
        note = ("un solo ticket aperto: resta per il TP, va a pareggio" if filled
                else "nessun ticket aperto: gli ordini in attesa vengono cancellati")
        journal.record("TRADE_ACTIVE_PLAN", ticket_id=trade.get("ticket_id"), trader_pips=trader_pips,
                       closed=[], in_loss=[], note=note)
        return

    buy = filled[0][1].get("direction") == "BUY"
    # Peggiore = ingresso più alto per un BUY, più basso per un SELL; a parità prima il TP1
    worst_first = sorted(filled, key=lambda kt: ((-(kt[1].get("entry_price") or 0)) if buy else (kt[1].get("entry_price") or 0),
                                                 ticket_tp_index(*kt)))
    # Differenze di pochi centesimi (slippage) = stesso prezzo: prima il TP1
    worst_entry = worst_first[0][1].get("entry_price") or 0
    worst_first.sort(key=lambda kt: (0, ticket_tp_index(*kt))
                     if abs((kt[1].get("entry_price") or 0) - worst_entry) <= TRADE_ACTIVE_TIE_DOLLARS else (1, 0))
    closed, in_loss = [], []
    for key, tp_config in worst_first[:to_close]:
        mt5_ticket = tp_config["mt5_ticket"]
        try:
            move = mt5_agent.favorable_move(mt5_ticket)
        except MT5UnavailableError:
            move = None
        if move is None or move <= 0:
            in_loss.append(key)
            continue
        if mt5_agent.close_position(ticket=mt5_ticket, symbol=tp_config.get("symbol")):
            tp_config["closed"] = True
            closed.append(key)
            record_position_closed(mt5_ticket, closed_by="TRADE_ACTIVE", trade=trade)
    if closed:
        trade["trade_active_closed"] = True
    journal.record("TRADE_ACTIVE_PLAN", ticket_id=trade.get("ticket_id"), trader_pips=trader_pips,
                   closed=closed, in_loss=in_loss)
    mark_closed_if_complete(trade)


def execute_layer_close(layer_closes: list) -> None:
    """
    "Secure first layer now", "close lowest layer": chiude su MT5 i ticket del
    layer indicato, solo se in guadagno (come al Trade Active, mai in perdita).
    Un ordine non ancora eseguito viene cancellato; una posizione già chiusa dal
    broker (TP preso) viene solo registrata. Prima dell'08/10 il ticket veniva
    soltanto segnato chiuso in memoria e restava aperto su MT5 senza controllo.
    """
    touched = {}
    for item in layer_closes:
        trade, key = item["trade"], item["key"]
        touched[id(trade)] = trade
        tp_config = trade["tickets"][key]
        mt5_ticket = tp_config.get("mt5_ticket")
        if tp_config.get("closed") or not mt5_ticket:
            continue
        if tp_config.get("pending"):
            cancel_pending_ticket(tp_config, "il trader ha chiesto di chiudere il layer prima che l'ordine venisse eseguito", trade)
            continue
        try:
            position = mt5_agent.get_open_position(mt5_ticket)
            move = mt5_agent.favorable_move(mt5_ticket) if position else None
        except MT5UnavailableError as e:
            logger.error(f"❌ Chiusura del layer {key} ({mt5_ticket}) non eseguita: MT5 non raggiungibile ({e}).")
            journal.record("LAYER_CLOSE", ticket_id=trade.get("ticket_id"), key=key, mt5_ticket=mt5_ticket,
                           closed=False, reason="MT5 non raggiungibile")
            continue
        if position is None:
            sync_ticket_with_broker(tp_config, mt5_ticket)  # già chiusa dal broker: la registra
            continue
        if move is None or move <= 0:
            journal.record("LAYER_CLOSE", ticket_id=trade.get("ticket_id"), key=key, mt5_ticket=mt5_ticket,
                           closed=False, reason="in perdita: resta aperto")
            continue
        if mt5_agent.close_position(ticket=mt5_ticket, symbol=tp_config.get("symbol")):
            tp_config["closed"] = True
            record_position_closed(mt5_ticket, closed_by="LAYER", trade=trade)
            journal.record("LAYER_CLOSE", ticket_id=trade.get("ticket_id"), key=key, mt5_ticket=mt5_ticket, closed=True)
    for trade in touched.values():
        mark_closed_if_complete(trade)


def ticket_in_profit(tp_config: dict) -> bool:
    """True se il ticket si chiuderebbe adesso in guadagno (o se non è misurabile)."""
    try:
        move = mt5_agent.favorable_move(tp_config.get("mt5_ticket"))
    except MT5UnavailableError:
        return False
    return move is None or move > 0


def place_entry(trade_data: dict) -> None:
    """
    Ingresso di un segnale: rischio, ordini su MT5 e stato in memoria. Se nessun
    ordine parte e MT5 non è collegato, l'operazione aspetta (wait_for_mt5) e il
    controllo periodico la riprova appena MT5 torna (retry_waiting_entries).
    """
    validated_orders = risk_agent.validate_and_build_order(trade_data)
    if validated_orders.get("approved"):
        orders_dict = validated_orders.get("orders", {})

        opened_count = 0
        errors = []
        for target_key, order_config in orders_dict.items():
            # Eseguiamo l'apertura su MT5 con il volume calcolato dal Risk Manager
            exec_result = mt5_agent.execute_open(order_config)

            # Scriviamo in memoria i valori REALI restituiti dal broker:
            # prezzo di riempimento e volume effettivo possono differire da
            # quelli pianificati (slippage, riempimento parziale), e sono loro
            # a dover guidare il Breakeven e i controlli successivi.
            if target_key in trade_data["tickets"]:
                ticket_data = trade_data["tickets"][target_key]
                ticket_data["mt5_ticket"] = exec_result.get("mt5_ticket")
                ticket_data["success"] = exec_result.get("success", False)
                ticket_data["volume"] = exec_result.get("volume") or order_config.get("volume")

                fill_price = exec_result.get("fill_price")
                if fill_price:
                    ticket_data["entry_price"] = fill_price
                elif exec_result.get("pending"):
                    # Ordine limite in attesa: il prezzo previsto è il livello limite
                    ticket_data["entry_price"] = order_config.get("limit_price")
                    ticket_data["pending"] = True
                    ticket_data["pending_since"] = time.time()
                    ticket_data["tighten_price"] = order_config.get("tighten_price")
                    journal.record("ENTRY_PENDING", mt5_ticket=ticket_data["mt5_ticket"], key=target_key,
                                   limit_price=order_config.get("limit_price"), volume=ticket_data["volume"])

                # Lo SL inviato a MT5 (anche quello temporaneo della fase
                # rapida) va in memoria: altrimenti resta None e un update
                # successivo con soli TP invierebbe sl=0, togliendolo.
                if exec_result.get("success"):
                    ticket_data["stop_loss"] = order_config.get("stop_loss")
                    trade_data["stop_loss"] = order_config.get("stop_loss")
                    # Anche il TP inviato (es. quello provvisorio di un ingresso senza prezzo)
                    ticket_data["take_profit"] = order_config.get("take_profit")

            if exec_result.get("success"):
                opened_count += 1
            else:
                errors.append(str(exec_result.get("error")))
                logger.warning(f"⚠️ Apertura {target_key} non riuscita: {exec_result.get('error')}")

        # Se anche un solo ticket è a mercato l'operazione resta ACTIVE,
        # così update e chiusure continuano a gestirlo (i ticket non
        # aperti hanno mt5_ticket a None e vengono saltati). Con uno
        # stato diverso il CLOSE la ignorerebbe, lasciando la posizione
        # aperta su MT5 senza più controllo.
        if opened_count == 0 and wait_for_mt5(trade_data, errors):
            return
        trade_data["status"] = "ACTIVE" if opened_count > 0 else "OPEN_FAILED"
        if 0 < opened_count < len(orders_dict):
            logger.warning(f"⚠️ Apertura PARZIALE: {opened_count}/{len(orders_dict)} ticket a mercato, l'operazione resta gestita.")
        journal.record("TRADE_STATUS", **trade_summary(trade_data))

        # Persistiamo SUBITO: fino a questo punto il file su disco
        # contiene ancora mt5_ticket a null. Se il bot si riavviasse
        # ora, perderebbe il riferimento a posizioni già a mercato.
        manager.save_state_to_file()
        logger.debug(f"✅ Memoria aggiornata con successo. Status trade: {trade_data['status']}")

    else:
        if wait_for_mt5(trade_data, [str(validated_orders.get("reason"))]):
            return
        logger.warning(f"⚠️ Risk Manager: {validated_orders.get('reason')}")
        journal.record("RISK_REJECTED", ticket_id=trade_data.get("ticket_id"), reason=validated_orders.get("reason"))
        trade_data["status"] = "REJECTED"
        manager.save_state_to_file()


def wait_for_mt5(trade_data: dict, errors: list) -> bool:
    """
    Nessun ordine partito: se MT5 non è collegato, l'operazione aspetta che
    torni (WAITING_MT5) per ENTRY_MT5_WAIT_SECONDS dall'arrivo del segnale.
    True se aspetta; False se MT5 è collegato (il rifiuto è vero) o il tempo è
    finito: allora vale l'esito di sempre (OPEN_FAILED o REJECTED).
    """
    ok, reason = mt5_agent.check_health()
    if ok:
        return False
    now = time.time()
    first = "mt5_wait_until" not in trade_data
    if first:
        trade_data["mt5_wait_since"] = now
        trade_data["mt5_wait_until"] = now + ENTRY_MT5_WAIT_SECONDS
    if now > trade_data["mt5_wait_until"]:
        return False
    trade_data["status"] = WAITING_MT5
    for tp_config in trade_data.get("tickets", {}).values():
        tp_config.update(mt5_ticket=None, success=False, pending=False)
    if first:
        journal.record("ENTRY_WAIT", ticket_id=trade_data.get("ticket_id"), mt5_reason=reason,
                       errors=errors[:2], wait_seconds=ENTRY_MT5_WAIT_SECONDS)
    manager.save_state_to_file()
    return True


def retry_waiting_entries(mt5_ok: bool) -> None:
    """
    Controllo periodico: gli ingressi in attesa di MT5 si riprovano appena MT5
    torna, con le regole di sempre sul prezzo nuovo (a mercato nella zona,
    altrimenti limite al bordo); scaduta l'attesa, il segnale non viene aperto.
    """
    changed = False
    for trade in list(manager.active_trades.values()):
        if trade.get("status") != WAITING_MT5:
            continue
        token = journal.set_current_message(trade.get("msg_id"))
        try:
            if time.time() > trade.get("mt5_wait_until", 0):
                trade["status"] = "OPEN_FAILED"
                journal.record("ENTRY_WAIT_EXPIRED", ticket_id=trade.get("ticket_id"),
                               wait_seconds=ENTRY_MT5_WAIT_SECONDS)
                journal.record("TRADE_STATUS", **trade_summary(trade))
                changed = True
            elif mt5_ok:
                journal.record("ENTRY_RETRY", ticket_id=trade.get("ticket_id"),
                               waited_seconds=round(time.time() - trade.get("mt5_wait_since", time.time())))
                place_entry(trade)
        finally:
            journal.clear_current_message(token)
    if changed:
        manager.save_state_to_file()


def trade_in_loss(trade: dict) -> bool:
    """
    Per il cut loss: True se tutte le posizioni aperte dell'operazione sono in
    perdita, o se ha solo ordini in attesa (si cancellano). False se una è in
    guadagno o non è misurabile: meglio lasciare lo SL che chiudere a caso.
    """
    for tp_config in trade.get("tickets", {}).values():
        if not tp_config.get("mt5_ticket") or tp_config.get("closed") or tp_config.get("pending"):
            continue
        try:
            move = mt5_agent.favorable_move(tp_config.get("mt5_ticket"))
        except MT5UnavailableError:
            return False
        if move is None or move >= 0:
            return False
    return True


def execute_partial_close(trades: list, percentage: float) -> None:
    """
    "Close half" e simili: chiude circa la percentuale indicata del volume ancora
    aperto sull'intera famiglia (originale + re-entry). Chiude per primi i ticket
    con il TP più LONTANO, che raramente viene raggiunto, e tiene aperti quelli
    col TP più vicino, che hanno più probabilità di incassare; se serve, l'ultimo
    ticket viene chiuso solo in parte. Il 23/09 alle 13:40 questa scelta avrebbe
    reso circa +390 contro circa +15 chiudendo il ticket col TP vicino, che poi è
    stato raggiunto (+381), mentre l'altro è tornato al BE.
    """
    now = time.time()
    last_partial = max((t.get("partial_close_at") or 0 for t in trades), default=0)
    if now - last_partial < PARTIAL_CLOSE_REPEAT_WINDOW_SECONDS:
        minutes = int((now - last_partial) / 60)
        logger.debug(f"ℹ️ Chiusura parziale già eseguita {minutes} minuti fa su questa operazione: "
                    f"considerata una ripetizione dello stesso comando, nessun altro volume chiuso.")
        journal.record("PARTIAL_CLOSE_REPEATED", minutes_since_last=minutes, percentage=percentage)
        return

    # Gli ordini limite non eseguiti non sono a mercato: una chiusura parziale
    # li cancella e la percentuale si calcola solo su ciò che è davvero aperto.
    for trade in trades:
        for t in trade.get("tickets", {}).values():
            if t.get("pending") and not t.get("closed"):
                cancel_pending_ticket(t, "chiusura parziale richiesta dal trader", trade)

    open_tickets = [(trade, t) for trade in trades for t in trade.get("tickets", {}).values()
                    if t.get("mt5_ticket") and not t.get("closed")]
    if not open_tickets:
        logger.debug("ℹ️ Chiusura parziale richiesta ma nessuna posizione aperta.")
        return
    for trade in trades:
        trade["partial_close_at"] = now

    def tp_distance(item):
        tp, entry = item[1].get("take_profit"), item[1].get("entry_price")
        return abs(tp - entry) if tp is not None and entry is not None else float("inf")

    # Senza TP (fase rapida non ancora completata) la distanza è infinita:
    # quei ticket vengono chiusi per primi, come i più lontani.
    open_tickets.sort(key=tp_distance, reverse=True)
    open_volume = sum(t.get("volume") or 0 for _, t in open_tickets)
    to_close = open_volume * percentage / 100

    # Il trader chiede di incassare: un ticket in perdita (entrato più in
    # alto/basso degli altri) non si chiude, resta aperto per il BE. Il 30/09
    # "Lets close half now" chiudeva anche e2, sotto il suo ingresso.
    closable, in_loss = [], []
    for item in open_tickets:
        (closable if ticket_in_profit(item[1]) else in_loss).append(item)
    logger.debug(f"✂️ Chiusura parziale {percentage:g}%: {to_close:.3f} lotti su {open_volume:.2f} aperti "
                f"(arrotondati per difetto allo step del broker), {len(in_loss)} ticket in perdita esclusi.")
    journal.record("PARTIAL_CLOSE_PLAN", percentage=percentage, open_volume=round(open_volume, 2),
                   target_volume=round(to_close, 3),
                   skipped_in_loss=[t.get("mt5_ticket") for _, t in in_loss])

    for trade, tp_config in closable:
        if to_close < 1e-9:
            break
        mt5_ticket = tp_config["mt5_ticket"]
        volume = tp_config.get("volume") or 0

        if volume <= to_close + 1e-9:
            if mt5_agent.close_position(ticket=mt5_ticket, symbol=tp_config.get("symbol")):
                tp_config["closed"] = True
                to_close -= volume
                record_position_closed(mt5_ticket, closed_by="CHIUSURA_PARZIALE", trade=trade)
            continue

        closed_volume = mt5_agent.partial_close_position(mt5_ticket, to_close)
        if closed_volume:
            tp_config["volume"] = round(volume - closed_volume, 2)
            if tp_config["volume"] <= 0:
                tp_config["closed"] = True
                record_position_closed(mt5_ticket, closed_by="CHIUSURA_PARZIALE", trade=trade)
            else:
                journal.record("POSITION_PARTIAL_CLOSED", mt5_ticket=mt5_ticket, closed_volume=closed_volume,
                               remaining_volume=tp_config["volume"], ticket_id=trade.get("ticket_id"))
        break

    for trade in trades:
        mark_closed_if_complete(trade)


def cancel_pending_ticket(tp_config: dict, reason: str, trade: dict = None) -> None:
    """
    Cancella un ordine limite non ancora eseguito e lo toglie dall'operazione.
    Se intanto l'ordine è stato eseguito (MT5 non lo trova più fra quelli in
    attesa), non viene segnato come cancellato: diventa un ticket aperto e il
    chiamante lo gestisce come gli altri. Il 05/10 (SELL 4151) tre ordini
    eseguiti fra due controlli erano stati segnati come cancellati e le
    posizioni, senza più gestione, sono finite allo stop (−104,87 $ mai registrati).
    """
    mt5_ticket = tp_config.get("mt5_ticket")
    if not mt5_agent.cancel_order(mt5_ticket):
        return
    if mt5_agent.test_mode:
        tp_config["pending"] = False
        tp_config["closed"] = True
        journal.record("PENDING_CANCELLED", mt5_ticket=mt5_ticket, reason=reason)
        return
    try:
        refresh_pending_ticket(tp_config, trade, gone_reason=reason)
    except MT5UnavailableError as e:
        # Non sappiamo se è stato cancellato o eseguito: resta in attesa in
        # memoria e il controllo periodico lo chiarirà.
        logger.error(f"❌ Stato dell'ordine {mt5_ticket} dopo la cancellazione non verificabile ({e}).")


def refresh_pending_ticket(tp_config: dict, trade: dict = None,
                           gone_reason: str = "non più presente sul broker") -> str:
    """
    Riallinea un ordine limite allo stato reale su MT5 e ritorna lo stato
    ("PENDING", "FILLED" o "GONE"): se è stato eseguito registra prezzo e volume
    reali, se non esiste più lo chiude in memoria (registrando la chiusura se
    era stato eseguito e già chiuso). Solleva MT5UnavailableError se MT5 non risponde.
    """
    mt5_ticket = tp_config.get("mt5_ticket")
    status, position = mt5_agent.pending_status(mt5_ticket)
    if status == "FILLED":
        tp_config["pending"] = False
        if position:
            tp_config["entry_price"] = position["price_open"]
            tp_config["volume"] = position["volume"]
        logger.debug(f"✅ Ordine limite {mt5_ticket} eseguito a {tp_config.get('entry_price')}.")
        journal.record("PENDING_FILLED", mt5_ticket=mt5_ticket, price=tp_config.get("entry_price"),
                       volume=tp_config.get("volume"))
    elif status == "GONE":
        tp_config["pending"] = False
        tp_config["closed"] = True
        if filled_and_closed(mt5_ticket):
            # Eseguito e già chiuso tra due controlli (il 28/09 in 38
            # secondi): prima veniva registrato come cancellato e la
            # perdita non compariva da nessuna parte.
            logger.warning(f"⚠️ Ordine limite {mt5_ticket} eseguito e già chiuso prima del controllo.")
            journal.record("PENDING_FILLED", mt5_ticket=mt5_ticket, price=tp_config.get("entry_price"),
                           volume=tp_config.get("volume"), note="eseguito e chiuso tra due controlli")
            record_position_closed(mt5_ticket, closed_by="RILEVATA_SU_MT5", trade=trade)
        else:
            logger.debug(f"🗑️ Ordine in attesa {mt5_ticket} cancellato: {gone_reason}.")
            journal.record("PENDING_CANCELLED", mt5_ticket=mt5_ticket, reason=gone_reason)
    return status


def refresh_pending_of(trades: list) -> None:
    """
    Prima di eseguire un comando del trader (Trade Active, BE, chiusure) gli
    ordini limite delle operazioni coinvolte vengono riletti da MT5: quelli
    eseguiti dopo l'ultimo controllo periodico (ogni 30 secondi) vanno gestiti
    come posizioni aperte, non come ordini da cancellare.
    """
    if mt5_agent.test_mode:
        return
    seen = set()
    for trade in trades:
        if id(trade) in seen:
            continue
        seen.add(id(trade))
        for tp_config in trade.get("tickets", {}).values():
            if not tp_config.get("pending") or tp_config.get("closed"):
                continue
            try:
                refresh_pending_ticket(tp_config, trade)
            except MT5UnavailableError as e:
                logger.error(f"❌ Ordine {tp_config.get('mt5_ticket')} non verificabile prima del comando ({e}).")
        mark_closed_if_complete(trade)


def filled_and_closed(mt5_ticket: int) -> bool:
    """True se un ordine sparito dal broker ha uno storico di chiusura (quindi era stato eseguito)."""
    try:
        return bool(mt5_agent.get_close_info(mt5_ticket))
    except Exception as e:
        logger.warning(f"⚠️ Storico dell'ordine {mt5_ticket} non disponibile: {e}")
        return False


def tighten_pending_ticket(tp_config: dict) -> None:
    """
    Seconda fase dell'ingresso: un ordine limite in fondo alla zona non ancora
    eseguito viene avvicinato al prezzo del segnale (vedi ENTRY_ZONE_DEPTH).
    Se il prezzo è già oltre il nuovo livello (più vicino al fondo della zona),
    l'ordine resta dov'è: è sulla buona strada per essere eseguito.
    """
    mt5_ticket, new_price = tp_config["mt5_ticket"], tp_config["tighten_price"]
    old_price = tp_config.get("entry_price")
    tp_config["tighten_price"] = None  # un solo tentativo
    try:
        price = mt5_agent.current_price(tp_config.get("symbol"), tp_config.get("direction"))
    except MT5UnavailableError:
        return
    if price is not None and ((price <= new_price) if tp_config.get("direction") == "BUY" else (price >= new_price)):
        journal.record("PENDING_MOVED", mt5_ticket=mt5_ticket, old_price=old_price, new_price=None,
                       reason="prezzo già oltre il nuovo livello, ordine lasciato in fondo alla zona")
        return
    if mt5_agent.move_pending(mt5_ticket, new_price):
        tp_config["entry_price"] = new_price
        journal.record("PENDING_MOVED", mt5_ticket=mt5_ticket, old_price=old_price, new_price=new_price,
                       reason=f"non eseguito in {ENTRY_TIGHTEN_AFTER_SECONDS // 60} minuti")


def sync_pending_entries() -> None:
    """
    Segue gli ordini limite in attesa: se eseguiti registra prezzo e volume
    reali, se scaduti (ENTRY_ORDER_EXPIRY_MINUTES) li cancella, se spariti
    (cancellati sul broker) li chiude in memoria.
    """
    changed = False
    for trade in manager.active_trades.values():
        if trade.get("status") not in CLOSABLE_STATUSES:
            continue
        for tp_config in trade.get("tickets", {}).values():
            if not tp_config.get("pending") or tp_config.get("closed"):
                continue
            token = journal.set_current_message(trade.get("msg_id"))
            try:
                if refresh_pending_ticket(tp_config, trade) != "PENDING":
                    changed = True
                elif tp_config.get("be_pending"):
                    # Pareggio chiesto mentre MT5 non rispondeva e ordine mai eseguito
                    cancel_pending_ticket(tp_config, "il trader ha chiesto il BE prima che l'ordine venisse eseguito", trade)
                    changed = True
                elif time.time() - (tp_config.get("pending_since") or time.time()) > ENTRY_ORDER_EXPIRY_SECONDS:
                    cancel_pending_ticket(tp_config, f"non eseguito entro {ENTRY_ORDER_EXPIRY_SECONDS // 60} minuti", trade)
                    changed = True
                elif (tp_config.get("tighten_price") is not None
                      and time.time() - (tp_config.get("pending_since") or time.time()) > ENTRY_TIGHTEN_AFTER_SECONDS):
                    tighten_pending_ticket(tp_config)
                    changed = True
            finally:
                journal.clear_current_message(token)
        mark_closed_if_complete(trade)
    if changed:
        manager.save_state_to_file()


def trade_summary(trade: dict) -> dict:
    """Istantanea compatta di un'operazione per il diario."""
    fields = ("mt5_ticket", "direction", "volume", "entry_price", "stop_loss", "take_profit", "closed", "be_active", "pending")
    return {
        "ticket_id": trade.get("ticket_id"),
        "entry_min": trade.get("entry_min"),
        "entry_max": trade.get("entry_max"),
        "signal_stop_loss": trade.get("signal_stop_loss"),
        "reentry": bool(trade.get("reentry")),
        "trade_msg_id": trade.get("msg_id"),
        "root_msg_id": trade.get("root_msg_id"),
        "status": trade.get("status"),
        "tickets": {key: {f: t.get(f) for f in fields} for key, t in trade.get("tickets", {}).items()},
    }


def read_close_info(mt5_ticket: int) -> dict:
    """Esito della chiusura dallo storico di MT5 ({} se non c'è o se MT5 non risponde)."""
    # Solo informativo: un errore qui non deve mai interrompere le chiusure
    # delle altre posizioni della stessa operazione.
    try:
        return mt5_agent.get_close_info(mt5_ticket)
    except Exception as e:
        logger.warning(f"⚠️ Esito della chiusura di {mt5_ticket} non disponibile: {e}")
        return {}


def record_position_closed(mt5_ticket: int, closed_by: str, trade: dict = None) -> None:
    """Registra come si è chiusa una posizione (motivo, prezzo, profitto netto)."""
    info = read_close_info(mt5_ticket)
    ticket_id = trade.get("ticket_id") if trade else None
    logger.debug(f"🏁 Posizione {mt5_ticket} chiusa ({closed_by}) | motivo: {info.get('close_reason', 'n/d')} "
                f"| prezzo: {info.get('close_price', 'n/d')} | profitto: {info.get('profit', 'n/d')}")
    journal.record("POSITION_CLOSED", mt5_ticket=mt5_ticket, closed_by=closed_by, ticket_id=ticket_id, **info)
    if not info and not mt5_agent.test_mode:
        _close_info_missing.setdefault(mt5_ticket, {"closed_by": closed_by, "ticket_id": ticket_id,
                                                    "since": time.time()})


def retry_missing_close_info() -> None:
    """
    Rilegge dallo storico di MT5 l'esito delle chiusure registrate senza: quando
    lo trova lo registra con un secondo POSITION_CLOSED (late=True), che per il
    racconto, le schede e i conteggi prende il posto del primo.
    """
    for mt5_ticket, missing in list(_close_info_missing.items()):
        info = read_close_info(mt5_ticket)
        if info:
            del _close_info_missing[mt5_ticket]
            journal.record("POSITION_CLOSED", mt5_ticket=mt5_ticket, closed_by=missing["closed_by"],
                           ticket_id=missing["ticket_id"], late=True, **info)
        elif time.time() - missing["since"] > CLOSE_INFO_RETRY_SECONDS:
            del _close_info_missing[mt5_ticket]
            logger.warning(f"⚠️ Esito della chiusura di {mt5_ticket} mai arrivato nello storico di MT5 "
                           f"in {CLOSE_INFO_RETRY_SECONDS // 60} minuti.")


def broker_position_lookup(mt5_ticket: int):
    """
    Lookup per OrderManager.reconcile_with_broker: oltre a dire se la posizione
    è ancora aperta, registra nel diario come si è chiusa quella che non lo è
    più (TP/SL scattati o chiusura manuale mentre nessuno guardava).
    """
    state = mt5_agent.get_open_position(mt5_ticket)
    if state is None:
        record_position_closed(mt5_ticket, closed_by="RILEVATA_SU_MT5")
    return state


def sync_ticket_with_broker(tp_config: dict, mt5_ticket: int) -> None:
    """
    Riallinea un ticket in memoria allo stato reale su MT5, dopo un'operazione
    rifiutata: se la posizione non esiste più viene segnata chiusa, altrimenti
    SL/TP in memoria tornano ai valori effettivamente attivi sul broker.
    """
    try:
        if tp_config.get("pending"):
            # Ordine limite non eseguito: si riallineano i livelli dell'ordine
            # (05/10, BUY 4157: la memoria teneva i TP sbagliati del messaggio).
            state = mt5_agent.get_pending_order(mt5_ticket)
            if state is None:
                return  # eseguito o sparito: lo chiarisce il controllo degli ordini
        else:
            state = mt5_agent.get_open_position(mt5_ticket)
    except MT5UnavailableError as e:
        # Senza risposta da MT5 non sappiamo se la posizione sia aperta: meglio
        # non toccare nulla, ci penserà il controllo periodico.
        logger.error(f"❌ Impossibile verificare il ticket {mt5_ticket} su MT5 ({e}): memoria lasciata invariata.")
        return

    if state is None:
        tp_config["closed"] = True
        logger.debug(f"ℹ️ Ticket MT5 {mt5_ticket} non più aperto (TP/SL già raggiunto): segnato come chiuso.")
        record_position_closed(mt5_ticket, closed_by="RILEVATA_SU_MT5")
        return

    # MT5 usa 0.0 per "nessun livello"
    tp_config["stop_loss"] = state["stop_loss"] or None
    tp_config["take_profit"] = state["take_profit"] or None
    logger.warning(f"🔄 Ticket MT5 {mt5_ticket} ancora aperto: memoria riallineata al broker "
                   f"(SL {tp_config['stop_loss']}, TP {tp_config['take_profit']}).")
    journal.record("MEMORY_RESYNC", mt5_ticket=mt5_ticket,
                   stop_loss=tp_config["stop_loss"], take_profit=tp_config["take_profit"])


def media_info(event) -> tuple:
    """(tipo, id) del media di un messaggio: gif, sticker, video, photo, document o altro."""
    # Una GIF è anche un video (Telegram le converte in mp4 animati): va riconosciuta per prima
    for kind in ("gif", "sticker", "video", "photo", "document"):
        item = getattr(event, kind, None)
        if item:
            return kind, getattr(item, "id", None)
    return ("altro" if getattr(event, "media", None) else None), None


def _agent_warmup(msg_id) -> None:
    """Chiamata di riscaldamento, in un thread: i messaggi che arrivano intanto non la aspettano."""
    started = time.monotonic()
    try:
        result = warm_up_agent()
        journal.record("AGENT_WARMUP", msg_id=msg_id, ok=True, seconds=round(time.monotonic() - started, 2), **result)
        agent_ok()
    except Exception as e:
        logger.warning(f"⚠️ Riscaldamento dell'agente non riuscito: {type(e).__name__}: {e}")
        journal.record("AGENT_WARMUP", msg_id=msg_id, ok=False, seconds=round(time.monotonic() - started, 2),
                       error=f"{type(e).__name__}: {e}")
        agent_failed(e, "riscaldamento", msg_id)


def agent_idle() -> bool:
    """True se l'agente non è stato chiamato (né riscaldato) da AGENT_WARMUP_MIN_GAP_SECONDS."""
    return _last_agent_call is None or time.monotonic() - _last_agent_call >= AGENT_WARMUP_MIN_GAP_SECONDS


def start_agent_warmup(msg_id) -> None:
    global _last_agent_call, _warmup_thread
    _last_agent_call = time.monotonic()
    _warmup_thread = threading.Thread(target=_agent_warmup, args=(msg_id,), name="riscaldamento-agente", daemon=True)
    _warmup_thread.start()


def handle_media_without_text(event, sender_id) -> None:
    """
    Foto, GIF o sticker senza testo: non c'è niente da classificare, ma il diario
    registra il tipo di media e il prezzo di quel momento.

    Prima di quasi ogni segnale il trader pubblica una GIF, sempre la stessa, che
    non dice la direzione: dal 23/09 al 20/10 188 segnali rapidi su 196, da pochi
    secondi a 5 minuti prima del testo. Il prezzo alla GIF dice se il prezzo del
    segnale è quello di quando il trader ha deciso (segnali mai entrati perché il
    prezzo era già oltre il bordo). Alla GIF il bot si prepara: controlla MT5 e
    riscalda l'agente, così il segnale non parte da freddo. Nessun ordine.
    """
    kind, media_id = media_info(event)
    fields = {"media": kind, "media_id": media_id}
    market_open, reason = is_market_time_open()
    if market_open:
        ok, reason = mt5_agent.check_health()
        quote = None
        if ok:
            try:
                quote = mt5_agent.quote(TRADED_SYMBOL)
                reason = "nessun prezzo da MT5"
            except MT5UnavailableError as e:
                reason = f"MT5 non ha risposto ({e})"
        fields.update(quote or {"no_price_reason": reason})
        if kind == "gif":
            fields["warmup"] = agent_idle()
    else:
        fields["no_price_reason"] = reason
    journal.record("MESSAGE_SKIPPED", reason="messaggio senza testo", sender_id=sender_id, **fields)
    if fields.get("warmup"):
        start_agent_warmup(event.id)


async def process_message(event, is_edit: bool):
    # Tutti gli eventi del diario registrati durante l'elaborazione (compresi
    # gli ordini inviati da MT5Executor) portano il msg_id di questo messaggio.
    token = journal.set_current_message(event.id)
    try:
        handle_message(event, is_edit)
    except Exception:
        logger.exception("❌ Errore durante l'elaborazione del messaggio")
        journal.record("ERROR", where="process_message", error=traceback.format_exc())
    finally:
        journal.clear_current_message(token)


def handle_message(event, is_edit: bool):
    sender_id = event.sender_id
    text = event.raw_text

    # Filtro mittenti (nessuna chiamata AI per i messaggi scartati)
    if ALLOWED_SENDER_IDS and sender_id not in ALLOWED_SENDER_IDS:
        logger.debug(f"🚫 Messaggio {event.id} scartato: mittente {sender_id} non autorizzato.")
        journal.record("MESSAGE_SKIPPED", reason="mittente non autorizzato", sender_id=sender_id, text=text)
        return

    # Ignoriamo i messaggi vuoti (es. solo foto senza didascalia o sticker): non
    # si classificano, ma la GIF che precede i segnali prepara il bot
    if not text or not text.strip():
        if is_edit:
            journal.record("MESSAGE_SKIPPED", reason="messaggio senza testo", sender_id=sender_id)
        else:
            handle_media_without_text(event, sender_id)
        return

    msg_id = event.id
    reply_to = event.reply_to_msg_id if hasattr(event, 'reply_to_msg_id') else None
    has_media = bool(event.media) if hasattr(event, 'media') else False
    is_forwarded = bool(event.forward) if hasattr(event, 'forward') else False
    timestamp = event.date.timestamp() if getattr(event, 'date', None) else None
    # Firma dell'autore, presente solo nei canali con "firma i messaggi" attiva
    post_author = getattr(event, 'post_author', None)

    logger.debug(f"{'✏️ EDIT' if is_edit else '🆕 NUOVO'} MESSAGGIO | ID: {msg_id} | Reply-To: {reply_to} "
                f"| Mittente: {sender_id}{f' ({post_author})' if post_author else ''} | Testo: {text!r}")
    journal.record("MESSAGE", is_edit=is_edit, reply_to=reply_to, sender_id=sender_id, post_author=post_author,
                   has_media=has_media, is_forwarded=is_forwarded, text=text)

    if is_edit and _last_text_by_msg.get(msg_id) == text:
        logger.debug(f"⏭️ Edit del messaggio {msg_id} scartato: il testo non è cambiato.")
        journal.record("MESSAGE_SKIPPED", reason="edit senza modifiche al testo")
        return

    edit_date = getattr(event, "edit_date", None)
    if is_edit and (edit_date is None or time.time() - edit_date.timestamp() > EDIT_FRESHNESS_SECONDS):
        logger.debug(f"⏭️ Edit del messaggio {msg_id} scartato: nessuna modifica recente del testo "
                     f"(data di modifica {edit_date}), solo reazioni o visualizzazioni.")
        journal.record("MESSAGE_SKIPPED", reason="aggiornamento di reazioni/visualizzazioni, non una modifica")
        return

    # event.date è la data di invio ORIGINALE del messaggio, anche per gli edit
    message_age = time.time() - timestamp if timestamp else 0
    if is_edit and msg_id not in manager.active_trades and message_age > EDIT_MAX_AGE_SECONDS:
        logger.debug(f"⏭️ Edit del messaggio {msg_id} scartato: corregge un messaggio di {int(message_age / 60)} minuti fa "
                    f"che non è un segnale aperto, non va eseguito come comando nuovo.")
        journal.record("MESSAGE_SKIPPED", reason="correzione di un messaggio vecchio")
        return

    if is_forwarded and IGNORE_FORWARDED_MESSAGES:
        logger.debug(f"⏭️ Messaggio {msg_id} scartato: inoltrato (testimonianza, non un segnale del trader).")
        journal.record("MESSAGE_SKIPPED", reason="messaggio inoltrato")
        return

    if not OPERATIVE_KEYWORDS.search(text):
        logger.debug(f"⏭️ Messaggio {msg_id} scartato: nessuna parola operativa (emoji, celebrazione, avviso).")
        journal.record("MESSAGE_SKIPPED", reason="nessuna parola operativa")
        return

    # A mercato chiuso nessuna azione sarebbe eseguibile su MT5: scartiamo il
    # messaggio PRIMA di chiamare l'agente, così non consumiamo token inutilmente.
    # Prima il calendario statico (non richiede MT5), poi lo stato reale del simbolo.
    market_open, market_reason = is_market_time_open()
    if market_open:
        market_open, market_reason = mt5_agent.is_symbol_tradable(TRADED_SYMBOL)

    if not market_open:
        logger.debug(f"⏸️ Messaggio scartato senza classificarlo: {market_reason}")
        journal.record("MESSAGE_SKIPPED", reason=market_reason)
        return

    # Chiamata al tuo Agente 1 passando il testo e lo stato di modifica
    global _last_agent_call
    _last_agent_call = time.monotonic()
    try:
        ai_output = agent_classify_telegram_message(text, is_edit=is_edit, reply_to=reply_to, has_media=has_media,
                                                    is_forwarded=is_forwarded, timestamp=timestamp)
    except Exception as e:
        # Messaggio perso: lo dicono il racconto, il battito e STATO.md (vedi agent_failed).
        # Il testo non viene memorizzato: una modifica con lo stesso testo verrà riprovata.
        agent_failed(e, "classificazione", msg_id)
        return
    agent_ok()

    logger.debug(f"🧠 OUTPUT AGENTE 1: {json.dumps(ai_output, ensure_ascii=False)}")

    # Memorizzato solo dopo una classificazione riuscita: se l'agente fallisce,
    # un edit successivo con lo stesso testo avrà un'altra possibilità.
    _last_text_by_msg[msg_id] = text
    if len(_last_text_by_msg) > _LAST_TEXT_MAX_ENTRIES:
        _last_text_by_msg.pop(next(iter(_last_text_by_msg)))
    journal.record("CLASSIFIED", intent=ai_output.get("intent"), is_actionable=ai_output.get("is_actionable"),
                   data=ai_output.get("data"), reasoning=ai_output.get("raw_reasoning"))

    # "Cut lose … now": chiusura totale dell'operazione in perdita, qualunque cosa
    # abbia letto l'agente (vedi cut_loss_now in order_manager.py)
    if cut_loss_now(text):
        journal.record("CUT_LOSS", agent_intent=ai_output.get("intent"))
        data = dict(ai_output.get("data") or {})
        data["update_details"] = {"move_sl_to_be": False, "close_percentage": None, "layer_target": None,
                                  "cut_loss": True}
        data["stop_loss"], data["take_profit"] = None, []
        ai_output = dict(ai_output, intent="CLOSE_SIGNAL", is_actionable=True, data=data)

    # 2. Passaggio all'Order Manager (il tuo file separato)
    manager_result = manager.handle_agent_output(msg_id, reply_to, ai_output, is_edit=is_edit, in_loss=trade_in_loss,
                                                 signal_time=timestamp)
    if manager_result and manager_result.get("sl_ignored"):
        # SL scritto male dal trader (vedi MAX_SL_DISTANCE in order_manager.py)
        logger.warning(f"⚠️ SL {manager_result['sl_ignored']['stop_loss']} a {manager_result['sl_ignored']['distance']} $ "
                       f"dal prezzo del segnale: probabile errore di battitura, non applicato.")
        journal.record("SL_IGNORED", **manager_result["sl_ignored"])
    if manager_result and manager_result.get("completes"):
        journal.record("SIGNAL_COMPLETED", trade_msg_id=manager_result["completes"])
    if manager_result and manager_result.get("blocked"):
        journal.record("ENTRY_BLOCKED", **manager_result["blocked"])
    if manager_result:
        journal.record("DECISION", action=manager_result.get("action"), reason=manager_result.get("reason"))
    else:
        journal.record("DECISION", action="NESSUNA", reason=f"intent {ai_output.get('intent')}: nessuna azione prevista")

    if manager_result:
        action = manager_result.get("action")
        trade_data = manager_result.get("trade", {})

        # CASO 1: Apertura nuovo ordine (Fase Rapida)
        if action == "OPEN":
            place_entry(trade_data)

        # Ingresso in attesa di MT5 annullato da un comando del trader
        elif action == "WAIT_CANCELLED":
            journal.record("ENTRY_WAIT_CANCELLED", ticket_id=trade_data.get("ticket_id"),
                           reason=manager_result.get("reason"), msg_id=trade_data.get("msg_id"), by_msg_id=msg_id)
            journal.record("TRADE_STATUS", **trade_summary(trade_data))
            manager.save_state_to_file()

        # CASO 2: Aggiornamento ordine esistente (SL/TP reali e/o BE+)
        elif action == "UPDATE":
            trades = manager_result.get("trades", [])
            be_candidates = manager_result.get("be_candidates", [])
            sl_tp_changed = manager_result.get("sl_tp_changed", False)

            # Ordini limite eseguiti dopo l'ultimo controllo periodico: vanno
            # trattati come posizioni aperte prima di decidere cosa chiudere.
            refresh_pending_of(list(trades) + [c["trade"] for c in be_candidates])

            # 2.0 Chiusura parziale ("close half"), PRIMA del BE: il BE va poi
            # applicato solo a ciò che resta aperto.
            if manager_result.get("close_percentage"):
                execute_partial_close(trades, manager_result["close_percentage"])

            # 2.0a "Secure first layer", "close lowest layer": chiusura su MT5 del
            # layer indicato (solo se in guadagno).
            if manager_result.get("layer_closes"):
                execute_layer_close(manager_result["layer_closes"])

            # 2.0b "Trade Active": incassa i ticket peggiori dell'operazione a
            # cui risponde, prima del BE che protegge gli altri.
            if manager_result.get("trade_active_pips"):
                for trade in trades:
                    execute_trade_active(trade, manager_result["trade_active_pips"])

            # 2a. Breakeven, ticket per ticket. MT5 stesso verifica se la posizione
            # esiste ancora: se il TP è già scattato, il broker l'ha già chiusa e
            # set_sl_to_be non applica nulla (ritorna False).
            for candidate in be_candidates:
                parent_trade = candidate["trade"]
                tp_config = candidate["ticket"]
                if tp_config.get("closed"):
                    continue
                if tp_config.get("pending"):
                    # Il trader protegge un'operazione in cui questo ordine non è
                    # mai entrato: il prezzo è andato senza di noi, lo cancelliamo.
                    cancel_pending_ticket(tp_config, "il trader ha chiesto il BE prima che l'ordine venisse eseguito",
                                          parent_trade)
                    if tp_config.get("closed"):
                        continue
                    if tp_config.get("pending"):
                        # Cancellazione non riuscita (MT5 scollegato): la richiesta
                        # di pareggio resta in memoria. Se l'ordine risulta poi
                        # eseguito va a pareggio, se è ancora in attesa viene
                        # cancellato (06/10 BUY 4170: MT5 scollegato per 6 minuti,
                        # ordini eseguiti nel frattempo, pareggio perso, stop pieno).
                        tp_config["be_pending"] = True
                        journal.record("BE_PENDING", mt5_ticket=tp_config.get("mt5_ticket"),
                                       entry_price=breakeven_price(tp_config, parent_trade),
                                       reason="ordine in attesa non cancellato: MT5 non raggiungibile")
                        continue
                    # Eseguito proprio adesso: è una posizione aperta, va a pareggio
                real_mt5_ticket = tp_config.get("mt5_ticket")
                entry_price = breakeven_price(tp_config, parent_trade)
                if sl_already_protective(tp_config, entry_price):
                    # Lo SL attuale è già oltre il livello di BE (es. il trader ha
                    # stretto lo stop): spostarlo sarebbe un peggioramento.
                    tp_config["be_active"] = True
                    continue

                if not be_margin_reached(real_mt5_ticket):
                    # Posizione non ancora abbastanza in guadagno: nessun invio a
                    # MT5, il BE resta in attesa del margine minimo.
                    tp_config["be_pending"] = True
                    journal.record("BE_PENDING", mt5_ticket=real_mt5_ticket, entry_price=entry_price,
                                   reason=f"guadagno sotto il minimo di {BE_MIN_PROFIT}$")
                    continue

                be_applied = mt5_agent.set_sl_to_be(ticket=real_mt5_ticket, entry_price=entry_price)
                if be_applied:
                    tp_config["be_active"] = True
                    tp_config["stop_loss"] = entry_price
                    # Risincronizziamo anche lo stop_loss a livello radice del trade,
                    # altrimenti resta al valore pre-BE (usato per ereditarietà re-entry).
                    parent_trade["stop_loss"] = entry_price
                    logger.debug(f"🎯 BE applicato al ticket MT5 {real_mt5_ticket}")
                else:
                    # BE non applicato: o la posizione non esiste più (TP già
                    # scattato) o il broker ha rifiutato il nuovo SL (es. prezzo
                    # non ancora in profitto). Solo MT5 sa quale dei due: segnare
                    # 'closed' a priori renderebbe una posizione aperta invisibile
                    # alla chiusura successiva.
                    sync_ticket_with_broker(tp_config, real_mt5_ticket)
                    if not tp_config.get("closed"):
                        # Il trader ha chiesto il BE ma il prezzo è ancora troppo
                        # vicino all'ingresso (il 23/09: "running 65 pips" contati
                        # dal fondo della zona). Resta in attesa: il controllo
                        # periodico lo applica appena MT5 lo accetta.
                        tp_config["be_pending"] = True
                        logger.debug(f"⏳ BE del ticket {real_mt5_ticket} in attesa: verrà applicato appena il prezzo lo consente.")
                        journal.record("BE_PENDING", mt5_ticket=real_mt5_ticket, entry_price=entry_price)
                        # Intanto lo stop originale non resta dov'è: lo avviciniamo
                        # il più possibile per limitare la perdita (01/10: SELL 4155
                        # in perdita al Trade Active, pareggio rifiutato, stop pieno).
                        apply_protective_stop(parent_trade, tp_config)

            # 2b. Aggiornamento SL/TP "standard" (fase COMPLETA, invalidation, ecc.),
            # solo se il messaggio conteneva davvero nuovi valori.
            if sl_tp_changed:
                for trade in trades:
                    # Letto una volta sola: in caso di rifiuto lo SL radice viene
                    # riallineato al broker e non deve contaminare il ticket successivo.
                    trade_sl = trade.get("stop_loss")
                    for tp_key, tp_config in trade.get("tickets", {}).items():
                        real_mt5_ticket = tp_config.get("mt5_ticket")
                        if not real_mt5_ticket or tp_config.get("closed"):
                            continue
                        # Solo un nuovo SL del trader vale per tutti i ticket; se il
                        # messaggio cambia solo i TP ognuno tiene il suo SL (dopo il
                        # BE a metà zona i ticket hanno SL diversi fra loro).
                        new_sl = trade_sl if manager_result.get("sl_changed", True) else tp_config.get("stop_loss")

                        new_tp = tp_config.get("take_profit")

                        if not levels_match_direction(tp_config.get("direction"), new_sl, new_tp):
                            logger.warning(f"⚠️ Livelli incoerenti con la posizione {tp_config.get('direction')} #{real_mt5_ticket} "
                                           f"(SL {new_sl}, TP {new_tp}): modifica NON inviata a MT5.")
                            journal.record("LEVELS_INCOHERENT", mt5_ticket=real_mt5_ticket,
                                           direction=tp_config.get("direction"), stop_loss=new_sl, take_profit=new_tp)
                            sync_ticket_with_broker(tp_config, real_mt5_ticket)
                            trade["stop_loss"] = tp_config.get("stop_loss")
                            continue

                        modified = mt5_agent.modify_order_levels(
                            ticket=real_mt5_ticket,
                            stop_loss=new_sl,
                            take_profit=[new_tp] if new_tp is not None else []
                        )
                        if not modified:
                            # MT5 ha rifiutato: la memoria deve tornare ai valori
                            # realmente attivi sul broker, non a quelli del messaggio.
                            sync_ticket_with_broker(tp_config, real_mt5_ticket)
                            trade["stop_loss"] = tp_config.get("stop_loss")
                        elif manager_result.get("sl_changed", True):
                            # Un nuovo SL esplicito del trader sostituisce un BE
                            # ancora in attesa: non va sovrascritto più tardi.
                            tp_config["be_pending"] = False

            # Anche le operazioni messe a pareggio da un Trade Active su più righe,
            # che non fanno parte della catena a cui risponde il messaggio
            touched = list(trades)
            for candidate in be_candidates:
                if all(candidate["trade"] is not t for t in touched):
                    touched.append(candidate["trade"])
            for trade in touched:
                mark_closed_if_complete(trade)
                journal.record("TRADE_STATUS", **trade_summary(trade))
            manager.save_state_to_file()

        # CASO 3: Chiusura posizione (totale su tutta la catena)
        elif action == "CLOSE":
            closing_chain = manager_result.get("closed_chain", [])

            refresh_pending_of(closing_chain)
            for trade in closing_chain:
                all_closed = True

                for tp_key, tp_config in trade.get("tickets", {}).items():
                    real_mt5_ticket = tp_config.get("mt5_ticket")

                    # Niente ticket (mai aperto) o già chiuso: nulla da fare
                    if not real_mt5_ticket or tp_config.get("closed"):
                        continue
                    if tp_config.get("pending"):
                        cancel_pending_ticket(tp_config, "chiusura richiesta dal trader", trade)
                        if tp_config.get("closed"):
                            continue
                        if tp_config.get("pending"):
                            all_closed = False
                            continue
                        # Eseguito proprio adesso: è una posizione aperta, si chiude

                    if mt5_agent.close_position(ticket=real_mt5_ticket, symbol=tp_config.get("symbol")):
                        tp_config["closed"] = True
                        record_position_closed(real_mt5_ticket, closed_by="SEGNALE_CHIUSURA", trade=trade)
                    else:
                        all_closed = False

                # Lo stato riflette l'esito REALE: se anche un solo ticket non
                # è stato chiuso, l'operazione resta segnalata come problematica
                # invece di risultare chiusa mentre è ancora a mercato.
                trade["status"] = "CLOSED" if all_closed else "CLOSE_FAILED"
                if not all_closed:
                    logger.warning(f"⚠️ Chiusura INCOMPLETA per il trade {trade.get('ticket_id')}: verificare manualmente su MT5.")
                journal.record("TRADE_STATUS", **trade_summary(trade))

            manager.save_state_to_file()

    logger.debug(f"📦 ESITO ORDER MANAGER: {json.dumps(manager_result, default=str, ensure_ascii=False)}")
    logger.debug(f"📋 Operazioni attive in memoria: {list(manager.active_trades.keys())}")


# Stop di protezione quando il pareggio viene rifiutato (siamo in perdita o
# troppo vicini): lo stop si avvicina all'ingresso fino a questa quota della
# distanza tra ingresso e stop originale (7,5 $ su 10 $), se MT5 la accetta.
# Fino al 26/12 c'erano anche i gradini a 1/4 e 1/2: chiudevano posizioni che
# poi il prezzo riprendeva (rigioco 24/09–24/12: solo 3/4 +860 $; la perdita
# quando viene colpito passa da 1/4 a 3/4 del rischio).
PROTECTIVE_STOP_STEPS = (0.75,)


def protective_stop_levels(trade: dict, tp_config: dict) -> list:
    """Livelli dello stop di protezione, dal più vicino all'ingresso al più lontano."""
    entry = tp_config.get("entry_price")
    # Riferimento fisso (lo stop del trader al primo tentativo): gli stop di
    # protezione successivi non devono restringere i gradini.
    reference = tp_config.get("protect_reference") or trade.get("signal_stop_loss") or tp_config.get("stop_loss")
    if entry is None or reference is None:
        return []
    tp_config["protect_reference"] = reference
    risk = abs(entry - reference)
    sign = -1 if tp_config.get("direction") == "BUY" else 1
    return [round(entry + sign * step * risk, 2) for step in PROTECTIVE_STOP_STEPS]


def apply_protective_stop(trade: dict, tp_config: dict) -> bool:
    """
    Pareggio rifiutato da MT5: porta lo stop al primo gradino che MT5 accetta
    adesso (pareggio ridotto a +0,5 $, poi 3/4 della distanza dallo
    stop), solo se protegge più dello stop attuale. Il pareggio pieno resta in
    attesa e viene applicato appena possibile.
    """
    mt5_ticket = tp_config.get("mt5_ticket")
    current = tp_config.get("stop_loss")
    buy = tp_config.get("direction") == "BUY"
    reduced = reduced_breakeven_price(tp_config, trade)
    steps = ([(reduced, "BREAKEVEN_REDUCED")] if reduced is not None else []) + \
        [(level, "PROTECTIVE_SL") for level in protective_stop_levels(trade, tp_config)]
    for level, operation in steps:
        if current is not None and (level <= current if buy else level >= current):
            continue  # non migliorerebbe la protezione attuale
        try:
            if not mt5_agent.can_move_sl(mt5_ticket, level):
                continue
        except MT5UnavailableError:
            return False
        if mt5_agent.set_sl_to_be(ticket=mt5_ticket, entry_price=level, operation=operation):
            tp_config["stop_loss"] = level
            journal.record("PROTECTIVE_STOP", mt5_ticket=mt5_ticket, stop_loss=level, previous_stop_loss=current,
                           be_price=breakeven_price(tp_config, trade), reduced_be=operation == "BREAKEVEN_REDUCED")
            return True
        return False
    return False


def retry_pending_breakeven() -> None:
    """
    Applica i BE chiesti dal trader ma rifiutati da MT5 perché il prezzo era
    ancora troppo vicino all'ingresso (o la posizione in perdita). Invia la
    modifica solo quando MT5 la accetterebbe, così non riempie il log di
    rifiuti a ogni giro; finché il pareggio non è possibile, migliora lo stop
    di protezione appena il prezzo lo consente.
    """
    changed = False
    for trade in manager.active_trades.values():
        if trade.get("status") != "ACTIVE":
            continue
        for tp_config in trade.get("tickets", {}).values():
            if (not tp_config.get("be_pending") or tp_config.get("closed") or tp_config.get("be_active")
                    or tp_config.get("pending")):
                continue
            mt5_ticket = tp_config.get("mt5_ticket")
            entry_price = breakeven_price(tp_config, trade)
            try:
                be_possible = be_margin_reached(mt5_ticket, quiet=True) and mt5_agent.can_move_sl(mt5_ticket, entry_price)
            except MT5UnavailableError:
                continue

            # Nel diario l'evento resta legato al messaggio dell'operazione
            token = journal.set_current_message(trade.get("msg_id"))
            if not be_possible:
                # Pareggio ancora impossibile: migliora lo stop di protezione
                # se nel frattempo il prezzo lo consente.
                try:
                    if apply_protective_stop(trade, tp_config):
                        changed = True
                finally:
                    journal.clear_current_message(token)
                continue
            try:
                if mt5_agent.set_sl_to_be(ticket=mt5_ticket, entry_price=entry_price):
                    tp_config.update(be_active=True, be_pending=False, stop_loss=entry_price)
                    trade["stop_loss"] = entry_price
                    logger.debug(f"🎯 BE in attesa applicato al ticket MT5 {mt5_ticket}")
                    journal.record("BE_PENDING_APPLIED", mt5_ticket=mt5_ticket, entry_price=entry_price)
                    changed = True
            finally:
                journal.clear_current_message(token)

    if changed:
        manager.save_state_to_file()


def restore_missing_stops() -> None:
    """
    Una posizione del bot che su MT5 risulta senza SL (rimosso dal broker o a
    mano, o un ordine aperto senza livelli) riceve di nuovo lo SL che ha in
    memoria: nessuna posizione deve restare senza uscita (07/10: due posizioni
    ritenute "senza SL né TP", chiuse a mano). Le trova la riconciliazione.
    """
    for trade, tp_config in getattr(manager, "missing_stops", []):
        mt5_ticket, stop_loss, take_profit = tp_config.get("mt5_ticket"), tp_config.get("stop_loss"), tp_config.get("take_profit")
        token = journal.set_current_message(trade.get("msg_id"))
        try:
            ok = mt5_agent.modify_order_levels(ticket=mt5_ticket, stop_loss=stop_loss,
                                               take_profit=[take_profit] if take_profit is not None else [])
            logger.warning(f"⚠️ Posizione {mt5_ticket} senza SL su MT5: SL {stop_loss} "
                           f"{'rimesso' if ok else 'NON rimesso, verificare a mano'}.")
            journal.record("STOP_RESTORED", mt5_ticket=mt5_ticket, stop_loss=stop_loss, take_profit=take_profit, ok=ok)
        finally:
            journal.clear_current_message(token)
    manager.missing_stops = []


_unknown_orphans = set()


def adopt_orphan_positions() -> None:
    """
    Confronta le posizioni del bot aperte su MT5 con la memoria: quelle che la
    memoria non segue più (segnate chiuse o cancellate per errore) tornano in
    gestione; quelle sconosciute vengono segnalate una volta. Così nessuna
    posizione resta aperta senza pareggio, Trade Active e registrazione.
    """
    try:
        positions = mt5_agent.list_bot_positions()
    except MT5UnavailableError:
        return
    adopted, unknown = manager.adopt_orphans(positions)
    for trade, key, pos in adopted:
        token = journal.set_current_message(trade.get("msg_id"))
        try:
            journal.record("ORPHAN_ADOPTED", mt5_ticket=pos["ticket"], key=key, ticket_id=trade.get("ticket_id"),
                           price_open=pos.get("price_open"), stop_loss=pos.get("stop_loss"),
                           take_profit=pos.get("take_profit"))
            journal.record("TRADE_STATUS", **trade_summary(trade))
        finally:
            journal.clear_current_message(token)
    for pos in unknown:
        if pos["ticket"] in _unknown_orphans:
            continue
        _unknown_orphans.add(pos["ticket"])
        logger.error(f"❌ Posizione {pos['ticket']} del bot aperta su MT5 ma sconosciuta alla memoria "
                     f"({pos.get('direction')} {pos.get('volume')} lotti, SL {pos.get('stop_loss')}).")
        journal.record("ORPHAN_UNKNOWN", **{k: pos.get(k) for k in ("symbol", "direction", "volume", "price_open",
                                                                   "stop_loss", "take_profit")},
                       mt5_ticket=pos["ticket"])


def write_heartbeat(mt5_ok: bool, mt5_reason: str) -> None:
    """Battito periodico: conferma nel log che il bot è vivo e fotografa il conto."""
    account = mt5_agent.account_snapshot()
    live_trades = [t for t in manager.active_trades.values() if t.get("status") in CLOSABLE_STATUSES]
    logger.debug(f"💓 Bot attivo | MT5: {mt5_reason} | operazioni vive: {len(live_trades)} "
                f"| saldo: {account.get('balance')} | equity: {account.get('equity')} "
                f"| posizioni aperte sul conto: {account.get('open_positions')}")
    with _agent_lock:
        agent = {"agent_down_since": _agent_down["since"], "agent_lost_messages": _agent_down["messages"]} \
            if _agent_down else {}
    journal.record("HEARTBEAT", mt5_ok=mt5_ok, mt5_reason=mt5_reason, live_trades=len(live_trades), **account, **agent)


async def monitor_loop():
    """
    Controllo periodico mentre il bot aspetta messaggi:
      - stato di MT5 (terminale raggiungibile, collegato, Algo Trading attivo),
        segnalato nel log solo quando cambia;
      - riconciliazione delle operazioni vive: registra le posizioni chiuse dal
        broker (TP/SL) o a mano, con motivo e profitto, e allinea SL/TP;
      - battito orario nel log.
    Gira nello stesso event loop di Telethon, tra un messaggio e l'altro: non
    si sovrappone mai all'elaborazione di un messaggio.
    """
    mt5_ok = True
    last_heartbeat = None

    while True:
        await asyncio.sleep(MONITOR_INTERVAL_SECONDS)
        try:
            ok, reason = mt5_agent.check_health()
            if ok != mt5_ok:
                mt5_ok = ok
                if ok:
                    logger.info(f"✅ {reason}: situazione tornata normale.")
                else:
                    logger.error(f"❌ Problema MT5: {reason}")
                journal.record("MT5_CONNECTION", ok=ok, reason=reason)

            retry_waiting_entries(ok)

            if ok and not mt5_agent.test_mode:
                sync_pending_entries()
                adopt_orphan_positions()
                manager.reconcile_with_broker(broker_position_lookup)
                retry_missing_close_info()
                restore_missing_stops()
                retry_pending_breakeven()

            if last_heartbeat is None or time.monotonic() - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                last_heartbeat = time.monotonic()
                write_heartbeat(ok, reason)

        except MT5UnavailableError as e:
            logger.warning(f"⚠️ Controllo periodico: MT5 non ha risposto ({e}), riprovo al prossimo giro.")
        except Exception:
            logger.exception("❌ Errore nel controllo periodico")
            journal.record("ERROR", where="monitor_loop", error=traceback.format_exc())


# Listener per i NUOVI messaggi nel canale
@tg_client.on(events.NewMessage(chats=TARGET_CHANNEL))
async def handle_new_message(event):
    await process_message(event, is_edit=False)

# Listener per i MESSAGGI MODIFICATI (gli Edit) nel canale
@tg_client.on(events.MessageEdited(chats=TARGET_CHANNEL))
async def handle_edited_message(event):
    await process_message(event, is_edit=True)


async def main():
    await tg_client.start()
    logger.info(f"🤖 Ascolto attivo sul canale: {TARGET_CHANNEL}")
    logger.info("In attesa di messaggi... (Premi Ctrl+C per fermare)")
    # Il riferimento al task va tenuto: asyncio conserva solo riferimenti deboli
    monitor_task = asyncio.create_task(monitor_loop())
    try:
        await tg_client.run_until_disconnected()
    finally:
        monitor_task.cancel()


def missing_settings() -> list:
    """Parametri indispensabili assenti dal .env (il bot non può funzionare senza)."""
    required = {"ANTHROPIC_API_KEY": os.getenv("ANTHROPIC_API_KEY"), "TELEGRAM_API_ID": TELEGRAM_API_ID,
                "TELEGRAM_API_HASH": TELEGRAM_API_HASH, "TARGET_CHANNEL": TARGET_CHANNEL}
    return [name for name, value in required.items() if not value]


# Avvio del client
if __name__ == "__main__":
    # Il 29/09 alle 09:12 il bot è partito senza la chiave dell'agente e se ne è
    # accorto solo al primo messaggio: meglio fermarsi subito con un errore chiaro.
    missing = missing_settings()
    if missing:
        logger.error(f"❌ Parametri mancanti nel .env: {', '.join(missing)}. Bot non avviato.")
        journal.record("ERROR", where="avvio", error=f"Parametri mancanti nel .env: {', '.join(missing)}")
        raise SystemExit(1)

    account = mt5_agent.account_snapshot()
    journal.record("BOT_START", test_mode=mt5_agent.test_mode, channel=TARGET_CHANNEL,
                   allowed_senders=sorted(ALLOWED_SENDER_IDS), **account)
    if account and not account.get("demo"):
        logger.warning("⚠️ ATTENZIONE: il terminale MT5 è collegato a un conto REALE.")
    if ALLOWED_SENDER_IDS:
        logger.info(f"👤 Accetto solo i messaggi dei mittenti: {sorted(ALLOWED_SENDER_IDS)}")
    else:
        logger.info("👥 Filtro mittenti disattivato: accetto tutti i messaggi del canale.")

    # Riconciliazione con MT5: mentre il bot era spento un TP/SL può essere
    # scattato, o un'operazione può essere stata chiusa a mano dal terminale.
    # In TEST MODE non esistono posizioni reali, quindi si salta.
    if not mt5_agent.test_mode:
        try:
            corrette = manager.reconcile_with_broker(broker_position_lookup)
            logger.info(f"🔄 Riconciliazione con MT5 completata ({corrette} valori allineati).")
        except MT5UnavailableError as e:
            logger.error(f"❌ Riconciliazione iniziale non eseguita, MT5 non risponde ({e}): riproverà il controllo periodico.")
    else:
        logger.info("🧪 TEST MODE: riconciliazione con MT5 saltata.")

    try:
        tg_client.loop.run_until_complete(main())
    except KeyboardInterrupt:
        logger.info("🛑 Bot fermato manualmente.")
    except Exception:
        logger.exception("❌ Il bot si è fermato per un errore imprevisto")
        journal.record("ERROR", where="main", error=traceback.format_exc())
    finally:
        journal.record("BOT_STOP")
