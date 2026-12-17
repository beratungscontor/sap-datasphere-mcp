# Deployment auf SAP BTP Cloud Foundry

> Kurzanleitung für den Standardmodus (`oauth_proxy`): [README-BTP-CF.md](README-BTP-CF.md)

Der Server läuft auf CF per Streamable HTTP (`--transport http`). Es gibt drei Betriebsarten
(`MCP_AUTH_MODE`). In allen ruft der Server Datasphere **als der angemeldete User** auf, ohne
gemeinsamen technischen User:

| | A: `oauth_proxy` (Standard) | B: `token_passthrough` | C: `principal_propagation` |
|---|---|---|---|
| Manifest | `manifest.yml` | `manifest-token-passthrough.yml` | `manifest-principal-propagation.yml` |
| Datasphere-Client | fest in der App, *Interactive Usage* | liegt beim MCP-Client, *Interactive Usage* | in der Destination, *API Access* + *SAML2.0 Bearer* |
| Client-ID/Secret in CF | **ja** (`cf set-env`) | nein | nein |
| Login des Users | zuerst am Server, dann Datasphere-Login im Browser | am MCP-Client | XSUAA, IAS, Identity Provider |
| Zusätzlich nötig | nichts | nichts | XSUAA, Destination, IAS-Gruppe `sac`, SAML-Trust |
| Token-Speicher im Server | ja (im Speicher) | nein | nein |

## A: OAuth-Proxy (Standard)

```
MCP-Client ──(1) Login──► MCP-Server (CF) ──(2) Browser-Login, fester Client──► Datasphere
MCP-Client ──(3) Bearer <MCP-Token>──► MCP-Server ──(4) Datasphere-Token des Users──► Datasphere API
```

1. Der MCP-Client findet die OAuth-Endpunkte des Servers (`/.well-known/...`), registriert sich
   selbst (`/register`) und schickt den User zu `/authorize`.
2. Der Server leitet den Browser des Users zum Login bei Datasphere weiter. Er nutzt dabei seinen
   **festen OAuth-Client** (Client-ID und Secret aus den CF-Umgebungsvariablen).
3. Nach dem Login kommt Datasphere auf `/oauth/callback` zurück. Der Server tauscht den Code gegen
   die **Tokens des Users**, hält sie im Speicher und gibt dem MCP-Client ein eigenes Token.
4. Bei jedem Aufruf setzt der Server das passende Datasphere-Token des Users ein und erneuert
   es bei Bedarf mit dem Refresh-Token. Der MCP-Client braucht keine Datasphere-Zugangsdaten.

Ohne Login lehnt der Server jede Anfrage ab (401 mit Verweis auf die Anmeldung).

### Einrichtung in Datasphere

1. System → Administration → App Integration → OAuth Clients → *Add a New OAuth Client*:
   Purpose **Interactive Usage**, **Redirect URI = `https://<app-route>/oauth/callback`**.
   Die App-Route steht fest in `manifest.yml` (`MCP_PUBLIC_URL`). Sie kennen die Redirect-URI
   also schon vor dem Push.
2. Client-ID, Secret, *Authorization URL* und *Token URL* des Clients kopieren.
3. Die User brauchen in Datasphere die Rolle mit **Consumption API User** und eine
   Consumer-Rolle (sonst 403 bei Datenabfragen).

### Deploy aus SAP Business Application Studio

```bash
cf login -a <API-Endpoint> --sso

# In manifest.yml vorher Appname und MCP_PUBLIC_URL anpassen (siehe unten)
cf push --no-start \
  --var dsp_host=<tenant>.eu20.hcs.cloud.sap --var dsp_tenant_id=<tenant-id> \
  --var dsp_authorization_url=<Authorization URL> --var dsp_token_url=<Token URL>

# Secret nicht ins Manifest, sondern direkt setzen
cf set-env sap-datasphere-mcp-0232 DATASPHERE_CLIENT_ID     <client-id>
cf set-env sap-datasphere-mcp-0232 DATASPHERE_CLIENT_SECRET <client-secret>

cf start sap-datasphere-mcp-0232
cf logs sap-datasphere-mcp-0232 --recent
curl https://<app-route>/health
```

`MCP_PUBLIC_URL` in `manifest.yml` ist die öffentliche URL der App, z. B.
`"https://sap-datasphere-mcp-0232.cfapps.eu10-004.hana.ondemand.com"`. Sie muss zur Route der App
passen: Ohne `routes:` vergibt CF die Route `<Appname>.<Domain>` (`cf domains` zeigt die Domain).
Appname und Host-Teil der URL also gleich halten. Der Host muss in der Domain eindeutig sein, sonst
lehnt CF den Push ab. Statt vieler `--var` können Sie eine Datei `vars.yml` anlegen und mit
`cf push --vars-file vars.yml` übergeben (das Secret gehört nicht hinein).

Der Log nennt beim Start die Redirect-URI, die im Datasphere-Client stehen muss
(`OAuth proxy enabled. Register this redirect URI ...`). Besser als `cf set-env` ist ein
User-Provided Service oder der Credential Store der BTP. Der Python-Buildpack nimmt die Version aus
`.python-version` (3.13). Kennt Ihre Landscape 3.13 noch nicht (`cf buildpacks`), setzen Sie `3.12`.

### Verbinden

Im MCP-Client die URL `https://<app-route>/mcp` eintragen (Custom Connector in claude.ai, MCP
Inspector). Es sind **keine** Client-ID und kein Secret im Client nötig. Beim ersten Verbinden
öffnet sich der Datasphere-Login. Danach läuft alles mit den Rechten dieses Users.

### Sicherheit und Grenzen von A

- **Redirect-URIs der MCP-Clients:** Clients dürfen sich nur mit `localhost`, `127.0.0.1`,
  `claude.ai` und `claude.com` registrieren. Weitere Callback-URLs ergänzen Sie mit
  `MCP_ALLOWED_REDIRECT_URIS` (kommagetrennt, `:*` = beliebiger Port, z. B.
  `https://vscode.dev/redirect`). Abgelehnte Registrierungen stehen im Log. Ohne diese Beschränkung könnte jeder einen Client
  registrieren und Codes von Usern abgreifen, die sich darüber anmelden.
- **Speicher:** Sessions und Tokens liegen nur im Arbeitsspeicher. Nach Neustart oder bei mehreren
  Instanzen müssen sich die User neu anmelden. Deshalb `instances: 1`. Für mehr Instanzen
  braucht es einen gemeinsamen Speicher (z. B. Redis), das ist nicht gebaut.
- **Ein gemeinsamer Client:** Das Secret liegt in der App. Wer es kennt, kann sich als diese
  Anwendung ausgeben, aber nicht ohne User-Login an Daten kommen.
- Der Ergebnis-Cache ist pro Session getrennt, kein User sieht Ergebnisse eines anderen.
- Nicht gegen einen echten Datasphere-Tenant getestet. Offen ist insbesondere, ob Datasphere für
  *Interactive Usage* die Redirect-URI Ihrer App zulässt und wie lange dessen Refresh-Token gilt.
- Consent-Zustand (`auth/consent_manager.py`) ist weiterhin prozessweit.
- Lokaler Betrieb (stdio) nutzt weiter den technischen User (`.env`).

---

## B: Token-Durchreichung

```
MCP-Client ──(1) OAuth-Login──► Datasphere  (Client "Interactive Usage")
MCP-Client ──(2) Bearer <Datasphere-Token>──► MCP-Server (CF) ──► Datasphere Consumption API
```

Der Server speichert keine Tokens und kein Secret. Er reicht das Token des Clients weiter, die
Rechte sind die des angemeldeten Users.

**Sicherheitsmodell:** Der Server kann die Signatur eines Datasphere-Tokens nicht prüfen und
vertraut ihm deshalb nicht. Datasphere prüft das Token bei jedem weitergereichten Aufruf. Lokal
verlangt der Server nur ein JWT, das noch nicht abgelaufen ist. Der Ergebnis-Cache ist pro Token
getrennt. Ein User sieht nie Ergebnisse, die mit den Rechten eines anderen geholt wurden.
Die MCP-Spezifikation rät von Durchreichung ab, weil das Token nicht für den MCP-Server
ausgestellt ist. Für den dauerhaften Betrieb ist Variante B sauberer.

### Einrichtung in Datasphere

1. System → Administration → App Integration → OAuth Clients → *Add a New OAuth Client*:
   Purpose **Interactive Usage**, Redirect URI(s) = Callback des MCP-Clients (zum Testen mit dem
   Skript: `http://localhost:8765/callback`).
2. Client-ID und Secret kopieren, dazu *Authorization URL* und *Token URL* des Clients.
3. Der User braucht in Datasphere die Rolle mit **Consumption API User** und eine Consumer-Rolle
   (sonst 403 bei Datenabfragen).

### Deploy aus SAP Business Application Studio

```bash
cf login -a <API-Endpoint> --sso
cf push -f manifest-token-passthrough.yml --var dsp_host=<tenant>.eu20.hcs.cloud.sap --var dsp_tenant_id=<tenant-id>
cf logs sap-datasphere-mcp --recent
curl https://<app-route>/health
```

Der Python-Buildpack nimmt die Version aus `.python-version` (3.13). Kennt Ihre Landscape
3.13 noch nicht (`cf buildpacks`), setzen Sie dort `3.12`.

### Testen

```bash
export OAUTH_CLIENT_ID=... OAUTH_CLIENT_SECRET=...
export OAUTH_AUTHORIZE_URL=<Authorization URL> OAUTH_TOKEN_URL=<Token URL>
python scripts/oauth_login.py --manual      # im BAS; lokal ohne --manual
```

Das Skript gibt das Token und seine Claims aus (bei Datasphere: Scope mit mehr als
`openid`/`uaa.user` heißt, dass Rechte vergeben wurden). Dann:

```bash
curl -X POST https://<app-route>/mcp \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_spaces","arguments":{}}}'
```

Für einen echten MCP-Client (Custom Connector in claude.ai, MCP Inspector) tragen Sie dort
Client-ID, Secret und die Datasphere-URLs ein. Optional setzen Sie `MCP_AUTHORIZATION_SERVER` auf
den Host der Datasphere-Authentifizierung. Dann veröffentlicht der Server
`/.well-known/oauth-protected-resource` (RFC 9728) für die Erkennung. Datasphere bietet keine
Dynamic Client Registration, der Client braucht Client-ID und Secret.

### Grenzen von B

- Nicht gegen einen echten Datasphere-Tenant getestet. Offen ist, ob Datasphere für *Interactive
  Usage* die Redirect-URI Ihres MCP-Clients zulässt.
- Das Token läuft ab. Erneuern muss der Client (Refresh-Token), der Server tut das nicht.
- Consent-Zustand (`auth/consent_manager.py`) ist weiterhin prozessweit.
- Lokaler Betrieb (stdio) nutzt weiter den technischen User (`.env`).

---

## C: Principal Propagation (Enterprise-SSO)

Grundlage ist der SAP-Blog
[MCP server for SAP Datasphere: access data as the logged-in user with principal propagation](https://community.sap.com/t5/artificial-intelligence-blogs-posts/mcp-server-for-sap-datasphere-access-data-as-the-logged-in-user-with/ba-p/14515568).
Dort stehen die Schritte 1–11 im Detail. Der Datasphere-Client ist hier **nicht** *Interactive
Usage*, sondern *API Access* mit *SAML2.0 Bearer*. Sein Secret liegt in der Destination.

```
MCP-Client ──Bearer <XSUAA-JWT>──► MCP-Server (CF)
                                     │ 1. JWT prüfen (Signatur, Issuer, Audience, Ablauf)
                                     │ 2. JWT als X-user-token an den Destination-Service
                                     ▼
                              Destination-Service ──SAML-Bearer──► Datasphere-Token des Users
                                     │
MCP-Server ──Bearer <Datasphere-Token>──► Datasphere Consumption API (mit den Rechten des Users)
```

### Was Sie in der BTP einmalig einrichten (Blog, Schritte 1–11)

| Blog-Schritt | Kurz |
|---|---|
| 1–2 | Datasphere-User mit identischer E-Mail wie in IAS. Rolle mit **Consumption API User** + Consumer-Rolle (sonst 403) |
| 3–4 | Trust BTP ↔ IAS. In der IAS-Anwendung des Subaccounts Attribut **Groups = `sac`** |
| 5–6 | IDP-Metadaten des Subaccounts exportieren, in Datasphere als *Trusted Identity Provider* eintragen |
| 7–8 | OAuth-Client, Purpose **API Access**, Grant **SAML2.0 Bearer**. `OAuth2SAMLTokenURL` (mit `/alias/`) und `OAuth2SAMLAudience` notieren |
| 9 | Destination **`Datasphere_Token_Exchange_MCP`** (Werte unten) |

Destination (Blog Schritt 9): Type `HTTP`, URL `https://<dsp-host>`, Proxy `Internet`,
Authentication `OAuth2SAMLBearerAssertion`, Audience = `OAuth2SAMLAudience`
(genau eine URL), AuthnContextClassRef `urn:oasis:names:tc:SAML:2.0:ac:classes:PreviousSession`,
Client Key / Token Service User = Client-ID, Token Service Password = Client-Secret,
Token Service URL = `OAuth2SAMLTokenURL`. Additional Properties: `userIdSource=user_name`,
`nameIdFormat=urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified`.
Anderer Destination-Name: Umgebungsvariable `MCP_DESTINATION_NAME`.

### Service-Instanzen anlegen (Ersatz für Blog Schritt 10–11)

```bash
cf create-service xsuaa application xsuaa-instance-mcp -c xs-security.json
cf create-service destination lite destination-instance-mcp
```

`xs-security.json` enthält die Redirect-URIs für den Login (`localhost:8765` für
`scripts/oauth_login.py`, MCP Inspector, claude.ai). Ergänzen Sie dort Ihren Client, falls er
eine andere Callback-URL nutzt, und aktualisieren Sie die Instanz mit
`cf update-service xsuaa-instance-mcp -c xs-security.json`.

### Deploy aus SAP Business Application Studio

1. Repository klonen, Branch `claude/zen-noether-6kj2qz` auswählen.
2. Terminal: `cf login -a <API-Endpoint> --sso`, danach Org und Space wählen (BAS ist meist
   schon angemeldet, `cf target` zeigt den Stand).
3. Service-Instanzen anlegen (siehe oben), Destination im Subaccount pflegen.
4. Pushen:

```bash
cf push -f manifest-principal-propagation.yml --var dsp_host=<tenant>.eu20.hcs.cloud.sap --var dsp_tenant_id=<tenant-id>
```

5. Prüfen:

```bash
cf logs sap-datasphere-mcp --recent
curl https://<app-route>/health
```

Der Python-Buildpack nimmt die Version aus `.python-version` (3.13). Falls der Buildpack Ihres
Landscapes 3.13 noch nicht kennt (`cf buildpacks`), setzen Sie dort `3.12`.

### Testen mit einem User-Token

Service-Key der XSUAA-Instanz anlegen und `url`, `clientid`, `clientsecret` exportieren:

```bash
cf create-service-key xsuaa-instance-mcp mcp-key && cf service-key xsuaa-instance-mcp mcp-key
export XSUAA_URL=... XSUAA_CLIENT_ID=... XSUAA_CLIENT_SECRET=...
python scripts/oauth_login.py --manual      # im BAS; lokal ohne --manual
```

Das Skript prüft die beiden Claims aus Blog Schritt 13: `user_name` (= E-Mail in Datasphere)
und die SAML-Gruppe `sac`. Mit dem ausgegebenen Token:

```bash
curl -X POST https://<app-route>/mcp \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_spaces","arguments":{}}}'
```

Der Endpunkt veröffentlicht `/.well-known/oauth-protected-resource` (RFC 9728) mit XSUAA als
Authorization Server. XSUAA bietet keine Dynamic Client Registration: Der MCP-Client braucht
deshalb Client-ID und Secret der XSUAA-Instanz (Custom Connector in claude.ai, MCP Inspector).

### Fehlersuche

| Meldung / Symptom | Ursache | Lösung |
|---|---|---|
| HTTP 401 vom MCP-Server | Token fehlt, abgelaufen, falsche Instanz | Neu anmelden. Token muss von `xsuaa-instance-mcp` stammen |
| `Cannot determine user to propagate` | Destination ohne `userIdSource` | `userIdSource=user_name` |
| `None of the audiences ... matched` | Mehrere Audience-URLs | Nur `OAuth2SAMLAudience` eintragen |
| `No subject confirmation methods were met` | Token Service URL ohne `/alias/...` | `OAuth2SAMLTokenURL` verwenden |
| `Bad credentials` | Passwort in der Destination fehlt | Client-Secret neu eintragen (Bearbeiten kann es leeren) |
| `Unauthorized grant type` | OAuth-Client mit *Interactive Usage* | Neuen Client mit *API Access* anlegen |
| 401 von Datasphere, Token-Scope nur `openid`/`uaa.user` | Gruppe `sac` fehlt | IAS-Attribut `Groups=sac` (Log-Warnung des Servers) |
| 403 bei Datenabfragen | Consumption-API-Recht fehlt | Datasphere-Rolle ergänzen |

### Grenzen

- **Cache pro User:** Der Ergebnis-Cache ist nach User getrennt. Ein User sieht nie
  Ergebnisse, die mit den Rechten eines anderen geholt wurden.
- **Consent-Zustand** (`auth/consent_manager.py`) ist weiterhin prozessweit und nicht pro User.
  Betrifft nur Tools, die eine Einwilligung abfragen.
- Der Datasphere-Tenant ist über `DATASPHERE_BASE_URL` fest konfiguriert und muss mit dem Host
  der Destination übereinstimmen.
- Lokaler Betrieb (stdio) nutzt weiter den technischen User (`.env`).
- Nicht gegen eine echte BTP getestet. Die Tests (`tests/test_principal_propagation.py`)
  laufen gegen lokale Attrappen für XSUAA, Destination-Service und Datasphere.
