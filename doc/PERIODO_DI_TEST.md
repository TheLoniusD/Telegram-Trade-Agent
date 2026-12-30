# Periodo di test (conto DEMO)

Regole di trading: [DECISIONI.md](DECISIONI.md).

- **Versione in prova:** `bd342de`, in uso sul server dal **26/12/2026 alle 14:45**; primo giorno di mercato il 28/12.
- **Fine:** **26/02/2027**, con verifica intermedia il 29/01.
- **Saldo alla partenza:** 8.073,69 $ (il 23/09 era 8.128,80 $).

## Regole del test
1. Nessuna nuova regola di trading; solo correzioni di bug, annotate nel diario qui sotto.
2. Un giorno con un guasto (agente, MT5, server) o un'operazione doppia **non è valido** e non entra nel totale.
3. Se il saldo scende sotto **6.200 $** ci si ferma a ragionare.
4. Analisi di ogni giornata; riga nel diario ogni venerdì; rigioco ogni due settimane.

## Come si decide alla fine
- Sui giorni validi: totale, media per segnale, calo massimo.
- Nel rigioco: regole in vigore contro `notte`, `prot 1/4`, `doppio`. Se la fascia 03–06 risulta in guadagno, la regola si toglie.
- Se il risultato è negativo, niente conto reale.

## Punto di partenza
Dal 23/09 al 18/12 il saldo è sceso a 6.015,26 $ (**−26%**). La risalita viene quasi tutta dal 21–24/12 (+2.058 $), con ogni segnale aperto due volte per un bug: **il bot non ha ancora dimostrato di guadagnare**.

## Diario del test

| Giorno | Risultato | Valido | Note |
|---|---|---|---|
| 28/12 | +329,19 $ | sì | 2 segnali non aperti (fascia 03–06); escluse le posizioni del 24/12 chiuse nella notte |
| 29/12 | −282,52 $ | sì | |
| 30/12 (alle 14:05) | +591,68 $ | **no** | credito Anthropic esaurito (06:32–07:25, 08:57–12:05); SELL 3563 aperto più volte |

**Totale valido: +46,67 $ in 2 giorni.**

## Aperto
- Il messaggio completo arrivato dopo 7 minuti (limite 5) apre una seconda operazione; due posizioni non seguite per alcuni minuti (30/12): da analizzare.
- Credito Anthropic: attivare la ricarica automatica (esaurito il 09/11 e il 30/12).
- Rischio per segnale all'1%: da decidere.
- Nessun avviso se il server si ferma o l'agente non risponde.
