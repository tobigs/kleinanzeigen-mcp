<h1 align="center">kleinanzeigen-mcp</h1>

<p align="center"><sub>Aus derselben Reihe: <a href="https://github.com/Samxel/geizhals-mcp">geizhals-mcp</a> · <a href="https://github.com/Samxel/willhaben-mcp">willhaben-mcp</a> · <a href="https://github.com/Samxel/rabatt-mcp">rabatt-mcp</a></sub></p>

Ein MCP-Server, mit dem eine KI Anzeigen auf
[Kleinanzeigen](https://www.kleinanzeigen.de) durchsuchen, Details zu Anzeigen
und Verkäufern abrufen und die Anzeigen sowie Nachrichten des angemeldeten
Kontos verwalten kann. Er nutzt die API der Kleinanzeigen-Android-App
(`api.kleinanzeigen.de` / `gateway.kleinanzeigen.de`) und gibt der KI die
wichtigen Felder zurück.

Das hier ist der Fork von tobigs. Was die Konto-Tools können und wo sie
aufhören, steht in [`docs/seller-capabilities.md`](docs/seller-capabilities.md).

<p align="center">
  <a href="https://www.kleinanzeigen.de/"><img alt="Listings" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FSamxel%2Fkleinanzeigen-mcp%2Fcoverage%2Fcoverage.json&query=%24.listings&label=Listings&color=green&suffix=%20live&cacheSeconds=3600"></a>
  <a href="https://themen.kleinanzeigen.de/ueber-uns/"><img alt="Monthly visitors" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FSamxel%2Fkleinanzeigen-mcp%2Fcoverage%2Fcoverage.json&query=%24.visitors&label=Visitors&color=ff7300&suffix=%20%2Fmonth&cacheSeconds=3600"></a>
  <a href="https://themen.kleinanzeigen.de/ueber-uns/"><img alt="Commercial users" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FSamxel%2Fkleinanzeigen-mcp%2Fcoverage%2Fcoverage.json&query=%24.commercial_users&label=Commercial%20users&color=1e6fff&cacheSeconds=3600"></a>
</p>

<p align="center">
  <a href="#highlights">Highlights</a> ·
  <a href="#einrichtung">Einrichtung</a> ·
  <a href="#in-claude-einbinden-und-andere-mcp-clients">In Claude einbinden</a> ·
  <a href="#selbst-starten">Starten</a> ·
  <a href="#tools">Tools</a> ·
  <a href="#haftungsausschluss">Haftungsausschluss</a> ·
  <a href="#lizenz">Lizenz</a>
</p>

<p align="center"><sub><a href="README.md">Read this in English</a></sub></p>

## Highlights

- **Anzeigen auch optisch prüfen**  
  Lädt die echten Fotos einer Anzeige herunter, damit eine KI mit Bildverständnis **Zustand, Gebrauchsspuren, Schäden, Vollständigkeit und andere Details** selbst sieht, statt sich nur auf die Beschreibung des Verkäufers zu verlassen. Standardmäßig klein, auf Wunsch scharf genug, um ein Etikett zu lesen.

- **Filter, die die API nicht hat**  
  `title_only`, `require` und `exclude` werden hier auf dem Server angewendet und blättern automatisch weiter. So bekommt eine KI **so viele echte Treffer, wie sie angefragt hat**, statt immer wieder neu zu suchen, um Zubehör und falsche Varianten loszuwerden.

- **Vom Fund bis zur genauen Prüfung**  
  Passende Anzeigen finden und dann **vollständige Beschreibungen, einzeln aufgeführte Merkmale, Standorte, die Bewertung des Verkäufers und alle Fotos** für eine genauere Analyse abrufen, für eine Anzeige oder bis zu zehn auf einmal.

## Einrichtung

Zwei Wege, einer reicht. Bei keinem muss etwas im Hintergrund laufen: Der
Client startet den Server, wenn er ihn braucht.

**Mit [uv](https://docs.astral.sh/uv/), ohne Klonen.** Ein Befehl startet die
aktuelle Version direkt von GitHub:

```bash
uvx --from git+https://github.com/tobigs/kleinanzeigen-mcp kleinanzeigen-mcp --stdio
```

**Aus einem Klon.** Braucht Python 3.10+.

```bash
git clone https://github.com/tobigs/kleinanzeigen-mcp
cd kleinanzeigen-mcp
pip install -r requirements.txt
python main.py --stdio
```

`uv run main.py --stdio` geht auch ohne `pip install`: `main.py` bringt die
Liste seiner Abhängigkeiten selbst mit.

## In Claude einbinden (und andere MCP-Clients)

### Claude Code

Ein Befehl, keine Konfigurationsdatei:

```bash
claude mcp add kleinanzeigen -- uvx --from git+https://github.com/tobigs/kleinanzeigen-mcp kleinanzeigen-mcp --stdio
```

Aus einem Klon zeigst du stattdessen auf `main.py`:

```bash
claude mcp add kleinanzeigen -- python /pfad/zu/kleinanzeigen-mcp/main.py --stdio
```

Mit `--scope user` steht der Server in jedem Projekt zur Verfügung, nicht nur
im aktuellen. `claude mcp list` zeigt, ob die Verbindung steht, `claude mcp
remove kleinanzeigen` entfernt ihn wieder.

### Claude Desktop

Öffne **Settings > Developer > Edit Config**, trag `kleinanzeigen` in
`claude_desktop_config.json` ein und starte Claude Desktop neu:

```json
{
  "mcpServers": {
    "kleinanzeigen": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tobigs/kleinanzeigen-mcp", "kleinanzeigen-mcp", "--stdio"]
    }
  }
}
```

Aus einem Klon nimmst du `"command": "python"` und `"args":
["C:\\pfad\\zu\\kleinanzeigen-mcp\\main.py", "--stdio"]` (der volle Pfad zu
`main.py`, unter macOS/Linux mit normalen Schrägstrichen).

Eigene Connectors (**Settings > Connectors**) verbinden sich aus der Cloud von
Anthropic und erreichen deshalb keinen Server, der nur auf deinem Rechner
läuft. Willst du die Tools auch in claude.ai und den Mobil-Apps nutzen, machst
du den HTTP-Server (siehe [Selbst starten](#selbst-starten)) über cloudflared,
ngrok oder einen Rechner mit öffentlichem Hostnamen erreichbar und trägst die
HTTPS-URL unter **Settings > Connectors > Add custom connector** ein. Dann kann
aber jeder, der die URL kennt, den Server nutzen, also stell eine
Authentifizierung davor.

Suche und Nachschlagen sind als rein lesend markiert. Clients, die das
beachten, fragen deshalb nicht vor jedem dieser Aufrufe nach. Konto-Tools, die
eine Anzeige ändern, Fotos hochladen oder eine Nachricht senden, sind nicht rein
lesend. Standardmäßig (`KLEINANZEIGEN_CONFIRMATION_MODE=approval_required`) tun
sie beim ersten Aufruf nichts: der liefert eine Vorschau und ein
`confirm_token`, und erst derselbe Aufruf mit diesem Token schreibt. In Claude
Desktop kannst du unter **Settings > Connectors > kleinanzeigen** das Dropdown
der lesenden Tools auf **Always allow** stellen und die Konto-Tools auf
Nachfragen lassen.

### Cursor, Codex, VS Code und andere Clients mit JSON-Konfiguration

Derselbe Eintrag wie bei Claude Desktop, in der MCP-Konfiguration des Clients:

```json
{
  "mcpServers": {
    "kleinanzeigen": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/tobigs/kleinanzeigen-mcp", "kleinanzeigen-mcp", "--stdio"]
    }
  }
}
```

Clients, die sich stattdessen mit einer URL verbinden, bekommen `"type":
"http"` und `"url": "http://127.0.0.1:8020/mcp"`, mit dem Server wie unten
gestartet.

## Selbst starten

Ohne `--stdio` startet der Server über Streamable HTTP und zeigt an, wo er
lauscht:

```bash
python main.py
```

```
Starting kleinanzeigen-mcp server on http://127.0.0.1:8020/mcp
```

Diese URL trägst du im Client ein, zum Beispiel mit `claude mcp add
--transport http kleinanzeigen http://127.0.0.1:8020/mcp`. Host, Port und Pfad
stehen oben in `kleinanzeigen/server.py`; der Port unterscheidet sich von
geizhals-mcp (8000) und willhaben-mcp (8010), damit alle drei nebeneinander
laufen können. Mit pip oder uv installiert, machen der Befehl
`kleinanzeigen-mcp` und `python -m kleinanzeigen` dasselbe wie
`python main.py`.

## Tools

Ergebnisse kommen als kompaktes JSON, Felder ohne Wert fallen weg. Jeder
Treffer und jede Anzeige hat eine `url`; die Server-Anweisungen bitten die KI,
jede genannte Anzeige zu verlinken.

<details>
<summary><code>search_kleinanzeigen(query, ...)</code>: Anzeigen nach Suchbegriff und/oder Kategorie durchsuchen</summary>

Suche per Freitext und/oder Kategorie (ID oder Name; ein Name wird so
erkannt, wie ein Modell ihn schreibt: „Handys“ findet „Handy & Telefon“,
„Laptop“ findet „Laptops & Notebooks“, und gibt es den Namen nicht, kommen die
ähnlichsten Kategorien als Vorschlag). Filter für kategoriespezifische
Merkmale, Ort mit Umkreis oder Postleitzahl, Preisspanne, Angebot/Gesuch,
privat/gewerblich, Versand und „Direkt kaufen“, dazu Sortierung und Blättern
(`rows` höchstens 30).

Filter, die hier über die Antwort von Kleinanzeigen laufen und weiterblättern,
bis `rows` Treffer gefunden oder 250 Anzeigen durchgesehen sind:
- `title_only`: Jedes Wort aus `query` muss im Titel stehen
- `require`: Begriffe, die in Titel oder Beschreibung vorkommen müssen
  („128gb“ findet auch „128 GB“). Hierher gehören Spezifikationen: Verkäufer
  schreiben dieselbe Speichergröße auf verschiedene Arten und lassen sie oft
  ganz aus dem Titel weg.
- `exclude`: Anzeigen verwerfen, deren Titel diese Wörter enthält („kabel“
  erwischt „Ladekabel“, „pro“ verschont „Prozessor“)

Bezahlte „TOP“-Platzierungen bleiben draußen, außer mit
`include_top_ads=True`. Sie stehen über jeder Sortierung und sind meist
Reparaturdienste und Aufkäufer („Ankauf“), nicht der gesuchte Artikel. Jeder
Treffer sagt, ob er versendet wird (`ships`) und wie viele Fotos er hat
(`image_count`). `total`, `next_offset` und `has_more` sagen, wo es
weitergeht; `next_offset` zeigt genau auf die Anzeige, bei der eine gefilterte
Suche aufgehört hat, zwischen zwei Seiten geht also kein Treffer verloren.

</details>

<details>
<summary><code>get_ad_detail(ad_id | ids)</code>: eine Anzeige, oder bis zu zehn, vollständig abrufen</summary>

Alles zu einer Anzeige: die volle Beschreibung, Merkmale unter der
Bezeichnung, die auch die Anzeigenseite zeigt („Zustand“, „Speicher“, …),
Kategorie, Ort, Versandoptionen, die Bewertung des Verkäufers und wie viele
Fotos sie hat. Statt `ad_id` gehen auch bis zu 10 `ids`, um mehrere in einem
Aufruf zu vergleichen; sie kommen als `{count, ads, failed}` zurück, und eine
Anzeige, die nicht mehr existiert, landet in `failed`, statt den Rest scheitern
zu lassen.

</details>

<details>
<summary><code>get_ad_images(ad_id, max_images=4, detail="low")</code>: die Fotos einer Anzeige ansehen</summary>

Lädt die Fotos einer Anzeige auf dem Server herunter (höchstens 10) und gibt
sie als echte Bilder zurück, damit ein Client mit Bildverständnis die Fotos
sieht statt nur URLs. `detail="low"` (300×400, rund 160 Tokens pro Foto)
reicht für Zustand und Vollständigkeit; `detail="high"` (720×960, rund 900
Tokens) liest Kleingedrucktes wie ein Etikett, eine Seriennummer oder einen
Bildschirm.

</details>

<details>
<summary><code>get_seller_info(seller_id)</code>: sehen, wer verkauft</summary>

Name, privat oder gewerblich, Mitglied seit, Zahl der Anzeigen, Follower,
Antwortzeit und der Bewertungswert von Kleinanzeigen. Der Profilteil steckt
hinter einem Betrugsschutz, der nach IP-Bereichen filtert, und kann von VPN-
oder Rechenzentrumsadressen aus scheitern; `partial` sagt das dann, und die Bewertung
kommt trotzdem zurück.

</details>

<details>
<summary><code>search_locations(query, limit=10)</code>: eine Orts-ID finden</summary>

Sucht Orts-IDs für den Filter `location_id` nach dem Namensanfang: Bundesländer,
Städte und Stadtteile (höchstens 50 pro Aufruf; `count` sagt, wie viele
passten). Für eine Postleitzahl gibst du der Suche stattdessen `zip_code` mit.

</details>

<details>
<summary><code>get_category_filters(category, key)</code>: die Merkmalfilter einer Kategorie auflisten</summary>

Die Merkmalfilter, die das Argument `attributes` der Suche für eine Kategorie
annimmt, direkt aus dem Suchschema von Kleinanzeigen, mit den `values` jedes
Filters als Zuordnung von Wert zu Bezeichnung (`{"bmw": "BMW"}`). Sie grenzen
viel besser ein als zusätzliche Wörter in `query`: In „PC-Zubehör & Software“
schneiden sie eine Suche direkt auf `grafikkarten` oder `mainboards` zu. Eine
Kategorie mit langen Wertelisten (Autos listen jede Marke) lässt sich mit
`key` auf einen Filter beschränken, per Schlüssel oder Bezeichnung
(`"autos.marke"` oder `"Marke"`).

</details>

<details>
<summary><code>list_categories(query, limit=40)</code>: Kategorie-IDs nachschlagen</summary>

Durchsucht den Kategoriebaum nach den IDs, die die Suche braucht, jeweils mit
Pfad (höchstens 100 pro Aufruf). Der Baum (159 Kategorien) liegt dem Server in
`kleinanzeigen/data/categories.json` bei, das kostet also keine Anfrage. Er
endet recht weit oben: Feinere Einteilungen wie „Grafikkarten“ sind
Merkmalfilter.

</details>

## Dein Konto

Einmal im eigenen Browser anmelden. Der Server tippt kein Passwort und löst
kein CAPTCHA:

```bash
python -m kleinanzeigen.login
```

Das Token liegt in `~/.kleinanzeigen-mcp/token.json` (Modus 0600). Ohne Browser
setzen `KLEINANZEIGEN_ACCESS_TOKEN`, `KLEINANZEIGEN_USER_EMAIL` und
`KLEINANZEIGEN_USER_ID`. Dieselben Variablen gehen der Datei vor.

Die Konto-Tools gelten nur für dieses Konto. Das Bestätigungsverhalten für alle
Schreib-Tools (`create_listing`, `update_listing`, `pause_listing`,
`activate_listing`, `delete_listing`, `upload_images` und `send_message`) wird
beim Serverstart explizit über `KLEINANZEIGEN_CONFIRMATION_MODE` (oder den
CLI-Schalter `--confirmation-mode`, der die Umgebungsvariable überschreibt)
konfiguriert:

| Wert | Verhalten |
|---|---|
| `approval_required` *(Standard)* | Ein schreibendes Tool liefert ohne `confirm_token` eine Vorschau und ein einmaliges `confirm_token` (10 Minuten gültig, an Aktion und Argumente gebunden) und ruft den schreibenden Endpunkt nicht auf. Erst derselbe Aufruf mit diesem Token nach ausdrücklicher Zustimmung schreibt. |
| `approval_not_required` | Autorisierte Schreib-Tools führen direkt ohne Vorschau und ohne `confirm_token` aus (`confirm_token` entfällt im Tool-Schema). Authentifizierung, `KA_UPLOAD_ROOTS`, Schemaprüfung, Versandregeln und rein lesende Tools bleiben unverändert. |

Fehlt die Option oder ist sie ungültig, protokolliert der Server bei ungültigen
Werten eine Warnung und fällt sicher auf `approval_required` zurück. Nach einer
Änderung muss der MCP-Server bzw. Host (z. B. Claude Desktop, der HTTP-Prozess
oder `systemctl --user restart openclaw-gateway.service` bei OpenClaw) neu
gestartet werden, damit Clients die aktualisierten Tool-Schemas und
Server-Anweisungen laden.

`upload_images` braucht kein Benutzer-Token.
`KA_UPLOAD_ROOTS` begrenzt die Verzeichnisse, aus denen gelesen werden darf.

`update_listing` liest die Anzeige zuerst und schickt sie vollständig zurück,
Versandoptionen und „Direkt kaufen“ (`buy_now`) eingeschlossen, nur mit den
übergebenen Feldern geändert; die Vorschau zeigt alten und neuen Wert. `buy_now`
(`true`/`false`) lässt sich auch beim Einstellen mit `create_listing` setzen.

Versand: Kleinanzeigen lehnt eine Anzeige ab, deren Kategorie „Versand möglich“
angibt (`<kategorie>.versand` = `ja`) und die keine Versandoption trägt. Gib
`shipping=["PICKUP"]` für „Nur Abholung“ an oder Versandcodes wie
`["DHL_001", "HERMES_002"]`; das Tool setzt das Versand-Attribut passend.

| Code | Paket |
|---|---|
| `DHL_001`, `DHL_002`, `DHL_003`, `DHL_005`, `DHL_004` | DHL bis 2, 5, 10, 20, 31,5 kg |
| `HERMES_001`, `HERMES_002`, `HERMES_003`, `HERMES_004` | Hermes Päckchen, S, M, L |

`DHL_001` stammt aus echten Anzeigen. Der Rest der Tabelle und der XML-Teil,
der die Codes sendet, stammen aus anderen Open-Source-Clients und sind mit
diesem Server noch nicht durch ein echtes Einstellen bestätigt; siehe
[`docs/seller-capabilities.md`](docs/seller-capabilities.md#shipping-options).
Lehnt Kleinanzeigen einen Schreibaufruf mit einem 4xx ab, enthält der Fehler die
vollständige Antwort des Servers, damit du siehst, welches Feld abgelehnt wurde.

Die Werkzeuge sind `get_my_listings`, `create_listing`, `update_listing`,
`pause_listing`, `activate_listing`, `delete_listing`, `upload_images`,
`get_messages` und `send_message`. Grenzen und die gemessenen Statuscodes
stehen in [`docs/seller-capabilities.md`](docs/seller-capabilities.md).

## Haftungsausschluss

Das ist ein unabhängiges, inoffizielles Projekt ohne Verbindung zu
Kleinanzeigen oder Adevinta; beide unterstützen oder empfehlen es nicht.
„Kleinanzeigen“ und alle zugehörigen Marken gehören ihren jeweiligen Inhabern.

Es nutzt eine inoffizielle Schnittstelle der Kleinanzeigen-App, die sich
jederzeit ändern oder wegfallen kann. Du bist dafür verantwortlich, wie du es
nutzt: Halte dich an die Nutzungsbedingungen von Kleinanzeigen und an geltendes
Recht, überlaste die Server nicht und sammle keine personenbezogenen Daten aus
Anzeigen.

Falls du Rechteinhaber bist und Bedenken zu diesem Repository hast, eröffne
bitte ein Issue, ich melde mich umgehend.

## Lizenz

[`MIT LICENSE`](LICENSE). Ohne Gewähr.

<p align="center"><sub><a href="README.md">Read this in English</a></sub></p>
