# SAP Datasphere MCP-Server auf SAP BTP Cloud Foundry

Diese Anleitung beschreibt die Einrichtung des Servers in der BTP (Cloud Foundry) im Standardmodus
**`oauth_proxy`**: Der Server hat **eine feste Verbindung** zu SAP Datasphere über einen OAuth-Client
(Client-ID und Client-Secret, Purpose *Interactive Usage*). **Jeder User meldet sich zuerst an** und
arbeitet danach mit seinen eigenen Datasphere-Rechten. Es gibt keinen technischen Benutzer.

Weitere Betriebsarten und Hintergründe stehen in [DEPLOYMENT_CF.md](DEPLOYMENT_CF.md).

## So funktioniert es

```
MCP-Client ──(1) verbindet, Login nötig──► MCP-Server (CF)
Browser    ◄─(2) Weiterleitung zum Datasphere-Login (fester Client des Servers)
Datasphere ──(3) Rücksprung auf /oauth/callback──► MCP-Server tauscht Code gegen User-Tokens
MCP-Client ──(4) Aufrufe mit MCP-Token──► MCP-Server ──(5) Datasphere-Token des Users──► Datasphere
```

- Der MCP-Client braucht **keine** Datasphere-Zugangsdaten. Er registriert sich selbst beim Server.
- Der Server hält die Tokens der User nur im Arbeitsspeicher und erneuert sie bei Bedarf.
- Hat Ihr Browser schon eine Anmeldung (z. B. Single Sign-On über Entra ID), läuft der Login ohne
  sichtbare Maske durch. Der Server hat den User trotzdem authentifiziert.

## Voraussetzungen

- BTP-Subaccount mit Cloud Foundry (Org und Space, Rolle *Space Developer*)
- Zugriff auf SAP Business Application Studio (BAS) oder eine Shell mit `cf` CLI
- SAP Datasphere mit Admin-Rechten (System → Administration → App Integration)
- Ein MCP-Client mit OAuth-Unterstützung (Custom Connector in claude.ai, MCP Inspector u. a.)

## Schritt 1: Repository und Branch holen

```bash
git clone <repo-url>
cd sap-datasphere-mcp
git checkout claude/zen-noether-6kj2qz
```

## Schritt 2: `manifest.yml` anpassen

Zwei Stellen müssen zusammenpassen. Der Host-Teil ist in beiden gleich und muss in der CF-Domain
noch frei sein:

```yaml
  - name: sap-datasphere-mcp-0232
  ...
      MCP_PUBLIC_URL: "https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com"
```

- `name` bestimmt die Standardroute: `<name>.<Domain>`. Die Domain zeigt `cf domains`.
- `MCP_PUBLIC_URL` ist die öffentliche https-URL der App, ohne Schrägstrich am Ende und ohne Pfad.
  Der Server baut daraus seine OAuth-Adressen.
- Ersetzen Sie die Beispielwerte (`0232`, `eu10-004`) durch Ihre eigenen.

## Schritt 3: OAuth-Client in Datasphere anlegen

System → Administration → App Integration → OAuth Clients → *Add a New OAuth Client*:

| Feld | Wert |
|---|---|
| Purpose | **Interactive Usage** |
| Redirect URI | `<MCP_PUBLIC_URL>/oauth/callback` |

Beispiel: `https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com/oauth/callback`

Die Redirect-URI muss **exakt** mit der Adresse aus Schritt 2 übereinstimmen. Das ist die Adresse des
Servers, nicht die Ihres MCP-Clients.

Notieren Sie sich nach dem Speichern:
- **Client-ID**
- **Client-Secret** (wird nur einmal angezeigt)
- **Authorization URL** des Clients
- **Token URL** des Clients

Außerdem brauchen die User in Datasphere eine Rolle mit dem Recht **Consumption API User** und eine
Consumer-Rolle. Ohne diese Rechte schlagen Datenabfragen mit 403 fehl.

Zusätzlich benötigen Sie Ihren **Datasphere-Host** (z. B. `mytenant.eu20.hcs.cloud.sap`, ohne
`https://`) und die **Tenant-ID**.

## Schritt 4: Bei Cloud Foundry anmelden

```bash
cf login -a <API-Endpoint> --sso
cf target -o <org> -s <space>
```

Im BAS sind Sie meist schon angemeldet. `cf target` zeigt den aktuellen Stand.

## Schritt 5: App pushen, aber noch nicht starten

```bash
cf push --no-start \
  --var dsp_host=<tenant>.eu20.hcs.cloud.sap \
  --var dsp_tenant_id=<tenant-id> \
  --var dsp_authorization_url=<Authorization URL> \
  --var dsp_token_url=<Token URL>
```

Ersetzen Sie die Platzhalter in `<...>` durch Ihre Werte aus Schritt 3. Das Client-Secret gehört
**nicht** ins Manifest.

## Schritt 6: Client-ID und Client-Secret setzen

Client-ID und Secret enthalten Sonderzeichen, zum Beispiel `!`, `|` oder `$`. **Setzen Sie die Werte
in einfache Hochkommas (`'...'`).** Die Bash deutet diese Zeichen sonst als eigene Befehle.

```bash
cf set-env sap-datasphere-mcp-0232 DATASPHERE_CLIENT_ID 'sb-xxxxxxxx!b615760|client!b1234'
cf set-env sap-datasphere-mcp-0232 DATASPHERE_CLIENT_SECRET 'Ihr-Client-Secret'
```

Beispiel für den Fehler ohne Hochkommas:

```
bash: !b615760: event not found
```

Das ist keine Fehlermeldung von `cf`, sondern von der Bash: Das `!` in der Client-ID startet dort die
History-Expansion. Ein Wert in **einfachen** Hochkommas wird unverändert übergeben. In doppelten
Hochkommas schützt das `!` nicht.

Hinweise:
- Ein einfaches Hochkomma im Wert selbst kommt bei diesen IDs normalerweise nicht vor.
- Geben Sie nur den reinen Wert ein, ohne Leerzeichen am Anfang oder Ende.
- Prüfen Sie den Wert (zeigt auch das Secret an, nicht weitergeben):

  ```bash
  cf env sap-datasphere-mcp-0232 | grep DATASPHERE_CLIENT_ID
  ```

## Schritt 7: App starten und prüfen

```bash
cf start sap-datasphere-mcp-0232
cf logs sap-datasphere-mcp-0232 --recent
curl https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com/health
```

Im Log sollte stehen:

```
OAuth proxy enabled. Register this redirect URI at the Datasphere OAuth client: https://.../oauth/callback
```

Die genannte Adresse muss zur Redirect-URI aus Schritt 3 passen. `/health` liefert
`{"status":"ok", ...}`.

Prüfen, ob die OAuth-Endpunkte da sind:

```bash
curl https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com/.well-known/oauth-authorization-server
```

Das muss JSON mit `issuer`, `authorization_endpoint` und `registration_endpoint` liefern.

Nach jeder Änderung an Umgebungsvariablen (`cf set-env`) starten Sie die App neu:

```bash
cf restart sap-datasphere-mcp-0232
```

## Schritt 8: Callback-URL des MCP-Clients freigeben

Der Server erlaubt als Callback eines MCP-Clients nur `localhost`, `127.0.0.1`, `claude.ai` und
`claude.com`. Nutzt Ihr Client eine andere Callback-URL, lehnt der Server die Registrierung ab. Tragen Sie die
URL dann ein, die Standardliste bleibt dabei erhalten:

```bash
cf set-env sap-datasphere-mcp-0232 MCP_ALLOWED_REDIRECT_URIS 'https://platform.ambersearch.de/api/mcp/callback'
cf restart sap-datasphere-mcp-0232
```

Mehrere URLs trennen Sie mit Kommas. `:*` am Host erlaubt einen beliebigen Port.

Das ist die Callback-URL des **MCP-Clients**. Sie gehört **nicht** in den OAuth-Client in Datasphere.
Dort steht nur die Adresse des Servers aus Schritt 3.

## Schritt 9: MCP-Client verbinden

Tragen Sie im MCP-Client die URL ein:

```
https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com/mcp
```

Die OAuth-Felder (Client-ID, Secret) lassen Sie **leer**. Der Client registriert sich selbst. Beim
ersten Verbinden läuft der Datasphere-Login.

Bestätigen, wer verbunden ist:

```bash
cf logs sap-datasphere-mcp-0232 --recent | grep "User logged in"
```

Die Zeile `User logged in via Datasphere: <user>` nennt den angemeldeten User. Sie steht unter `ERR`,
weil Python Logs auf stderr schreibt. Es ist kein Fehler.

## Fehlersuche

| Symptom | Ursache | Lösung |
|---|---|---|
| `bash: !...: event not found` beim `cf set-env` | `!` in der Client-ID, Werte nicht in einfachen Hochkommas | Wert in `'...'` setzen (Schritt 6) |
| Staging-Fehler zu Python 3.13 | Buildpack kennt die Version nicht (`cf buildpacks`) | In `.python-version` den Wert `3.12` setzen |
| Push abgelehnt, Route bereits vergeben | Host in der Domain nicht eindeutig | Anderen Namen in `name` und `MCP_PUBLIC_URL` (Schritt 2) |
| Log: `oauth_proxy needs DATASPHERE_CLIENT_ID, ...` | Variablen fehlen | Schritt 5 und 6 prüfen |
| Log: `Client registration rejected: redirect_uris [...]` | Callback des MCP-Clients nicht erlaubt | `MCP_ALLOWED_REDIRECT_URIS` setzen (Schritt 8) |
| Client ruft nach `/.well-known/...` nichts weiter auf | Client unterstützt keine automatische Registrierung, oder Metadaten werden abgelehnt | Log nach dem Versuch prüfen. Keine Zeile `POST /register` heißt, der Client erwartet eine feste Client-ID |
| Datasphere zeigt Fehler zur `redirect_uri` | Redirect-URI im OAuth-Client stimmt nicht exakt mit `MCP_PUBLIC_URL/oauth/callback` überein | Schritt 3 korrigieren |
| Datenabfragen liefern 403 | Recht *Consumption API User* fehlt | Datasphere-Rolle ergänzen |
| Nach App-Neustart verlangt der Client wieder Login | Sessions liegen nur im Speicher | Normal. Neu anmelden |
| `Client ID '...' not found` beim Verbinden (JSON im Browser-Tab) | Der Client nutzt eine Client-ID aus einer Registrierung, die der Server nicht mehr kennt (Registrierung vor dem Update oder anderes Datasphere-Secret) | Verbindung im MCP-Client löschen und neu anlegen. Danach überleben Registrierungen Neustarts |
| Kein Login-Fenster sichtbar | Single Sign-On: Sie sind beim Identity Provider (z. B. Entra ID) schon angemeldet | Normal. Der Server hat den User trotzdem authentifiziert (Log prüfen) |

## Sicherheit und Grenzen

- **Secret:** Das Client-Secret liegt als Umgebungsvariable in der App. Wer es kennt, kann sich als
  diese Anwendung ausgeben, kommt aber ohne User-Login nicht an Daten. Besser als `cf set-env` ist ein
  User-Provided Service oder der Credential Store der BTP.
- **Speicher:** Tokens und Sessions liegen nur im Arbeitsspeicher. Die Registrierungen der MCP-Clients nicht: Sie stecken signiert in der Client-ID und überleben Neustarts, solange das Datasphere-Client-Secret gleich bleibt. Deshalb steht im Manifest
  `instances: 1`. Mehrere Instanzen bräuchten einen gemeinsamen Speicher (z. B. Redis), der nicht gebaut ist.
- **Redirect-URIs:** Nur die freigegebenen Clients können sich registrieren (Schritt 8). Ohne diese
  Beschränkung könnte jeder einen Client anlegen und Login-Codes von Usern abgreifen.
- **Cache:** Der Ergebnis-Cache ist pro Login-Session getrennt. Kein User sieht Ergebnisse, die mit den
  Rechten eines anderen geholt wurden.
- **Nicht gegen Ihren Tenant getestet:** Ob Datasphere für *Interactive Usage* die Redirect-URI Ihrer
  App zulässt und wie lange dessen Refresh-Token gilt, zeigt sich erst im Betrieb.
- **Consent-Zustand** (`auth/consent_manager.py`) ist weiterhin prozessweit und nicht pro User.
- **Lokal (stdio):** Der lokale Betrieb nutzt weiterhin den technischen User aus `.env`.
