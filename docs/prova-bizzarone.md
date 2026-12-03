# Prova Bizzarone, provincia di Como

La prova locale ha elaborato i due GML originali, estratti da
`CO.zip → A898_BIZZARONE.zip` nella fornitura della Lombardia.
L’endpoint indicato dall’Agenzia ha risposto HTTP 403 nell’ambiente Cloud.
La destinazione ufficiale di consegna ha risposto HTTP 206 consentendo di
estrarre `CO.zip` dallo ZIP regionale senza modificare i file interni.
La lunghezza dell’archivio regionale indicata dal server è 1.429.844.316 byte.
La data di modifica HTTP è il 23 settembre 2026.
[Endpoint dell’Agenzia](https://wfs.cartografia.agenziaentrate.gov.it/inspire/wfs/GetDataset.php?dataset=LOMBARDIA.zip) ·
[Consegna ufficiale](https://wfs-download.cartografia.agenziaentrate.eu/wfsdownload/LOMBARDIA.zip) ·
[Documentazione del redirect nel processo AgID](https://github.com/AgID/cruscotto-italia/blob/main/scripts/catasto_semestrale.sh#L40-L45)

## Input e risultati

| File | Dimensione (byte) |
| --- | ---: |
| `CO.zip` originale | 120.596.792 |
| `A898_BIZZARONE.zip` originale | 248.092 |
| `A898_BIZZARONE_ple.gml` | 2.499.253 |
| `A898_BIZZARONE_map.gml` | 40.981 |
| `catasto.gpkg` | 1.249.280 |
| `catasto.pmtiles` | 292.730 |
| `catasto-lombardia-co-A898.zip` nella prima prova | 719.529 |
| `comuni-lombardia.sqlite` | 1.970.176 |

Gli ZIP e i file estratti hanno superato la verifica CRC. Lo SHA-256
dello ZIP originale di Bizzarone è
`cd851930d8eb9a297ca934d72bc0423ab598014c0819bd427d473dfb92a9275a`.
Come parte dell’ispezione dell’area di Como sono stati verificati i 147
ZIP comunali contenuti in `CO.zip`, ciascuno con un GML delle particelle e
uno dei fogli.

- **Geometrie e attributi.** GDAL ha letto WFS 2.0/GML 3.2 con
  `CadastralParcel`, `CadastralZoning`, geometria `msGeometry` e coordinate
  EPSG:6706 in ordine latitudine/longitudine nel GML. Il controllo ha confrontato
  le geometrie WKB e gli identificativi prima e dopo la conversione in
  GeoPackage. Sono stati conservati 1.760 elementi nel livello particelle,
  di cui 1.727 poligoni e 33 multipoligoni, e 6 fogli. Zero geometrie invalide
  nei due livelli. Estensione WGS 84
  `[8.9287774, 45.82850168, 8.96211189, 45.84344235]`.
- **Ricerca catastale.** Comune `A898`, sezione assente, foglio `4` e
  particella `1` restituiscono `A898_000400.1`.
- **Ricerca GPS.** Il punto `8.940744843221141, 45.835586`
  restituisce la stessa particella tramite R-Tree e intersezione con la
  geometria. Il punto `0, 0` non restituisce particelle. Il catalogo Istat
  identifica Bizzarone a partire dal medesimo punto.
- **Pacchetto.** Verificati CRC dello ZIP, SHA-256, lettura GeoPackage e
  apertura dei due livelli vettoriali `particelle` e `fogli` nel PMTiles v3.
  La conversione e il packaging del comune hanno impiegato circa 1,6 secondi
  nel runner Cloud con GDAL 3.10.3, esclusi il download e il catalogo.
- **Catalogo.** Le fonti Istat hanno prodotto 1.502 geometrie comunali e 1.501
  codici amministrativi correnti. Il catalogo espone anche il codice
  catastale di Lirio insieme all’amministrazione corrente di Montalto Pavese.

I tempi e le dimensioni sono misure di questa prova. Il dispositivo Android
e la pubblicazione dell’intera regione non sono stati collaudati durante
questa prova.
