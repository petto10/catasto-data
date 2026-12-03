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

## Confronto sullo stesso comune

Con gli stessi livelli MVT, zoom 12–16 e campi di visualizzazione, il
contenitore MBTiles è risultato di 348.160 byte e il PMTiles di 292.730 byte.
Le 42 tile compresse sono identiche tra i due contenitori. La mediana di
cinque codifiche con GDAL 3.10.3 è stata di 0,649 secondi per MBTiles e
0,722 per PMTiles. Nello stesso ambiente la ricerca catastale su GeoPackage
ha avuto una mediana di 0,571 ms e la ricerca GPS di 0,775 ms su 150 query,
inclusa l’apertura del database. Queste misure riguardano il runner Cloud.

## Verifica della fornitura regionale

Il download completo della Lombardia misura 1.429.844.316 byte, SHA-256
`6cb60414fe0bfe2e6677d826c0899185f24e0eb48a7f1867fef81cc38aeeed20`.
Il piano ha riconosciuto tutte le 11 aree. L’audit ha verificato i CRC di
11 ZIP territoriali, 1.499 ZIP comunali e 2.998 GML. I GML occupano
13.178.705.842 byte non compressi. Le intestazioni dichiarano 8.768.620 elementi
nel livello particelle e 34.891 fogli, tutti in EPSG:6706. `MI` contiene
188 ZIP comunali e mantiene accorpate Milano e Monza e Brianza.

Il maggiore archivio territoriale è `BS.zip` con 241.142.663 byte. Il
maggiore GML del livello particelle è quello di Milano (`F205`), con
197.800.370 byte. La scansione ha individuato 45 identificativi con spazi
o frazioni, per esempio `A846_090600.1176 1/2`. La pipeline conserva e
indicizza questi valori.

Dopo Bizzarone è stato convertito anche il solo comune di Milano come prova
di capacità sul GML più grande. La conversione e il packaging hanno richiesto
circa 90 secondi nel runner Cloud. Per 131.674 elementi nel livello particelle
e 706 fogli sono stati prodotti un GeoPackage da 93.560.832 byte,
un PMTiles da 21.747.591 byte e uno ZIP da 61.834.889 byte.
