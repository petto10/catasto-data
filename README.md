# Cartografia catastale per Android

Pipeline GitHub Actions per distribuire la cartografia catastale dell’Agenzia
delle Entrate. La prima regione è la Lombardia. Le aree seguono l’archivio
originale, con Milano e Monza e Brianza insieme sotto `MI`.

L’app può scaricare un catalogo geografico leggero per riconoscere il comune
corrente. Ogni pacchetto comunale contiene un GeoPackage interrogabile con
coordinate GPS e identificativi catastali, insieme a un archivio PMTiles
per il rendering offline in MapLibre Native. Il manifest consente di
aggiornare solo i comuni o le aree già installati.

- [Architettura, scelta dei formati e contratto Android](docs/architettura.md)
- [Risultati della prova su Bizzarone](docs/prova-bizzarone.md)
- [Licenza e attribuzione dei dati](DATA-LICENSE.md)
- [Licenza MIT del codice](LICENSE)

## Esecuzione su GitHub

La PR esegue i test riproducibili e una prova in sola lettura sullo ZIP
ufficiale. Il job **Fonte ufficiale e prova Bizzarone (A898)** conserva il
pacchetto che supera i controlli come artefatto GitHub Actions per sette giorni.

Dopo il merge, il workflow **Aggiorna catasto** si avvia ogni martedì alle
04:17 UTC, alle 05:17 o 06:17 italiane. Si può avviare anche da **Actions →
Aggiorna catasto → Run workflow**.

- Scegliere `prova` per ispezionare un comune in un artefatto, ad esempio area
  `CO` e comune `A898`.
- Scegliere `pubblica` sul ramo predefinito per aggiornare la regione nel
  manifest pubblico. Le versioni verificate sono disponibili all’indirizzo
  [manifest.json](https://github.com/petto10/catasto-data/releases/latest/download/manifest.json)
  dalla prima pubblicazione riuscita.
- Usare `forza_download` per verificare nuovamente tutti i byte della fonte.
  Usare `consenti_rimozioni` dopo aver verificato che i comuni assenti siano
  stati effettivamente ritirati o accorpati alla fonte.

Il controllo usa lunghezza HTTP, struttura e CRC ZIP, SHA-256 e validatori
HTTP. La URL di consegna ufficiale è configurata come ripiego se l’endpoint
dell’Agenzia risponde 403. La stessa destinazione è documentata nel
[processo di aggiornamento di AgID](https://github.com/AgID/cruscotto-italia/blob/main/scripts/catasto_semestrale.sh#L40-L45).
La pipeline verifica le aree e riusa i pacchetti dei comuni con gli stessi GML
e la stessa versione di conversione. Le bozze contengono gli asset
delle aree già completate. Una release diventa il manifest corrente solo
dopo che tutti gli asset necessari sono pubblici e verificati. Le URL delle
versioni precedenti rimangono valide.

## Monitoraggio

**Monitoraggio workflow catasto** controlla lo stato di **Aggiorna catasto**
e segnala nei risultati di Actions se mancano controlli settimanali riusciti da
più di dieci giorni. Si avvia su push al ramo predefinito, ogni mercoledì e
manualmente. Il controllo si può avviare con `riattiva=true` per ripristinare
una pianificazione sospesa per inattività e poi avviare **Aggiorna catasto**
manualmente.

GitHub può sospendere i workflow pianificati di un repository pubblico dopo
60 giorni di inattività. Se entrambi i workflow vengono sospesi, nessun job
pianificato può segnalare la sospensione. Lo stato resta visibile in **Actions**
e nell’API pubblica
[stato di Aggiorna catasto](https://api.github.com/repos/petto10/catasto-data/actions/workflows/aggiorna-catasto.yml).
Le release già pubblicate restano scaricabili. [Documentazione GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

Se un’esecuzione fallisce, aprire il job dell’area o della fonte per trovare
l’errore. I tentativi ulteriori usano nuove bozze. Le eventuali bozze del
tentativo fallito possono essere rimosse dalla pagina **Releases** una volta
verificato che siano ancora bozze. I log riportano disponibilità su disco,
versione GDAL, pacchetti ricostruiti, riusi e controlli di integrità.

## Sviluppo e altre regioni

Su Ubuntu 24.04 servono `gdal-bin`, `python3-gdal` e Python di sistema.
Per interagire con GitHub Releases serve anche la CLI `gh`.

```bash
/usr/bin/python3 -m unittest discover -s tests -v
/usr/bin/python3 -m catasto.pipeline plan --area CO --municipality A898 --output .work/plan
/usr/bin/python3 -m catasto.pipeline area --area CO --plan .work/plan \
  --source-dir .work/plan/source --output .work/out
/usr/bin/python3 -m catasto.verify --catalog .work/plan/comuni-lombardia.sqlite .work/out
```

Per aggiungere una regione, configurare le URL ufficiali, le aree e il codice
regionale Istat in [catasto/regions.json](catasto/regions.json). I job per le aree
sono generati dal piano e lo stesso manifest contiene più regioni. Il catalogo
Istat usa un’edizione dichiarata dei confini e registra i disallineamenti
temporali con l’anagrafica. Aggiornare l’edizione quando Istat pubblica
i nuovi confini.
