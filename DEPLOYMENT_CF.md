# Deployment auf SAP BTP Cloud Foundry mit Principal Propagation

Der Server läuft auf CF per Streamable HTTP und ruft Datasphere **als der angemeldete User** auf
(`MCP_AUTH_MODE=principal_propagation`). Es gibt keinen technischen User und kein
gemeinsames Secret im App-Code. Grundlage ist der SAP-Blog
[MCP server for SAP Datasphere: access data as the logged-in user with principal propagation](https://community.sap.com/t5/artificial-intelligence-blogs-posts/mcp-server-for-sap-datasphere-access-data-as-the-logged-in-user-with/ba-p/14515568).
Dort stehen die Schritte 1–11 (Datasphere, IAS, Trust, OAuth-Client, Destination) im Detail.

```
MCP-Client ──Bearer <XSUAA-JWT>──► MCP-Server (CF)
                                     │ 1. JWT prüfen (Signatur, Issuer, Audience, Ablauf)
                                     │ 2. JWT als X-user-token an den Destination-Service
                                     ▼
                              Destination-Service ──SAML-Bearer──► Datasphere-Token des Users
                                     │
MCP-Server ──Bearer <Datasphere-Token>──► Datasphere Consumption API (mit den Rechten des Users)
```

## Was Sie in der BTP einmalig einrichten (Blog, Schritte 1–11)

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

## Service-Instanzen anlegen (Ersatz für Blog Schritt 10–11)

```bash
cf create-service xsuaa application xsuaa-instance-mcp -c xs-security.json
cf create-service destination lite destination-instance-mcp
```

`xs-security.json` enthält die Redirect-URIs für den Login (`localhost:8765` für
`scripts/xsuaa_login.py`, MCP Inspector, claude.ai). Ergänzen Sie dort Ihren Client, falls er
eine andere Callback-URL nutzt, und aktualisieren Sie die Instanz mit
`cf update-service xsuaa-instance-mcp -c xs-security.json`.

## Deploy aus SAP Business Application Studio

1. Repository klonen, Branch `claude/zen-noether-6kj2qz` auswählen.
2. Terminal: `cf login -a <API-Endpoint> --sso`, danach Org und Space wählen (BAS ist meist
   schon angemeldet, `cf target` zeigt den Stand).
3. Service-Instanzen anlegen (siehe oben), Destination im Subaccount pflegen.
4. Pushen:

```bash
cf push --var dsp_host=<tenant>.eu20.hcs.cloud.sap --var dsp_tenant_id=<tenant-id>
```

5. Prüfen:

```bash
cf logs sap-datasphere-mcp --recent
curl https://<app-route>/health
```

Der Python-Buildpack nimmt die Version aus `.python-version` (3.13). Falls der Buildpack Ihres
Landscapes 3.13 noch nicht kennt (`cf buildpacks`), setzen Sie dort `3.12`.

## Testen mit einem User-Token

Service-Key der XSUAA-Instanz anlegen und `url`, `clientid`, `clientsecret` exportieren:

```bash
cf create-service-key xsuaa-instance-mcp mcp-key && cf service-key xsuaa-instance-mcp mcp-key
export XSUAA_URL=... XSUAA_CLIENT_ID=... XSUAA_CLIENT_SECRET=...
python scripts/xsuaa_login.py --manual      # im BAS; lokal ohne --manual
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

## Fehlersuche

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

## Grenzen

- **Cache pro User:** Der Ergebnis-Cache ist nach User getrennt. Ein User sieht nie
  Ergebnisse, die mit den Rechten eines anderen geholt wurden.
- **Consent-Zustand** (`auth/consent_manager.py`) ist weiterhin prozessweit und nicht pro User.
  Betrifft nur Tools, die eine Einwilligung abfragen.
- Der Datasphere-Tenant ist über `DATASPHERE_BASE_URL` fest konfiguriert und muss mit dem Host
  der Destination übereinstimmen.
- Lokaler Betrieb (stdio) nutzt weiter den technischen User (`.env`).
- Nicht gegen eine echte BTP getestet. Die Tests (`tests/test_principal_propagation.py`)
  laufen gegen lokale Attrappen für XSUAA, Destination-Service und Datasphere.
