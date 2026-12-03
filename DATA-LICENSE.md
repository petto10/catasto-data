# Licenza e attribuzione dei dati

Il codice del repository è distribuito con licenza MIT. I dati elaborati
mantengono la licenza [Creative Commons Attribuzione 4.0 Internazionale](https://creativecommons.org/licenses/by/4.0/).

## Cartografia catastale

**Fonte e titolare: Agenzia delle Entrate — Cartografia catastale.**
[Dati catastali per la consultazione e lo scarico](https://geodati.gov.it/geoportale/visualizzazione-metadati/scheda-metadati?metadataid=age%3Afornitura_dati_catasto) · [Fornitura della Lombardia](https://wfs.cartografia.agenziaentrate.gov.it/inspire/wfs/GetDataset.php?dataset=LOMBARDIA.zip)

Modifiche apportate dal progetto: estrazione e conversione dal GML in GeoPackage,
aggiunta degli indici di ricerca, reproiezione e generalizzazione per le tile
vettoriali PMTiles, ripacchettamento per la distribuzione. Gli identificativi e
le geometrie di interrogazione provengono dai file dell'Agenzia. Le tile
rappresentano le geometrie alla scala di visualizzazione.

Dicitura da visualizzare nell'app: **Cartografia catastale © Agenzia delle Entrate,
CC BY 4.0. Elaborazione catasto-data.**

## Catalogo amministrativo

**Fonte: Istat — Confini delle unità amministrative a fini statistici,
versione generalizzata, e Codici delle unità amministrative.**
[Confini](https://www.istat.it/notizia/confini-delle-unita-amministrative-a-fini-statistici-al-1-gennaio-2018-2/) · [Codici](https://www.istat.it/classificazione/codici-delle-unita-amministrative/) · [Note legali](https://www.istat.it/note-legali/)

Modifiche apportate: selezione regionale, collegamento dei codici comunali,
riproiezione in WGS 84 e indicizzazione spaziale. I confini sono generalizzati
a fini statistici e possono differire dai limiti catastali.
