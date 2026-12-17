# Deployment auf SAP BTP Cloud Foundry (Streamable HTTP)

Der Server läuft auf CF im HTTP-Modus (`--transport http`), nicht über stdio.

## Dateien

| Datei | Zweck |
|---|---|
| `manifest.yml` | App-Definition (512 MB, Python-Buildpack, Health-Check `/health`) |
| `Procfile` | Startkommando, bindet `0.0.0.0:$PORT` |
| `requirements.txt` | Nur Laufzeit-Abhängigkeiten (Dev-Tools: `requirements-dev.txt`) |
| `.python-version` | Python 3.13 für das Buildpack |
| `.cfignore` | Hält Tests, Doku und Secrets aus dem Upload |

## Deploy

```bash
cf login -a <api-endpoint> --sso
cf target -o <org> -s <space>

# Token für den MCP-Endpunkt erzeugen und beim Push übergeben
cf push --var mcp_token="$(openssl rand -hex 32)" --no-start

# Datasphere-Zugangsdaten setzen (nicht ins Manifest schreiben!)
cf set-env sap-datasphere-mcp DATASPHERE_BASE_URL     https://<tenant>.eu10.hcs.cloud.sap
cf set-env sap-datasphere-mcp DATASPHERE_TENANT_ID    <tenant-id>
cf set-env sap-datasphere-mcp DATASPHERE_CLIENT_ID    <client-id>
cf set-env sap-datasphere-mcp DATASPHERE_CLIENT_SECRET <client-secret>
cf set-env sap-datasphere-mcp DATASPHERE_TOKEN_URL    https://<tenant>.authentication.eu10.hana.ondemand.com/oauth/token

cf start sap-datasphere-mcp
```

Test:

```bash
curl https://<app-route>/health
curl -X POST https://<app-route>/mcp \
  -H "Authorization: Bearer <mcp_token>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Sicherheit

- Auf CF startet der Server **nur mit** `MCP_HTTP_AUTH_TOKEN` (sonst Abbruch). Der Token
  schützt den Zugriff auf die Datasphere-Tools mit den OAuth-Credentials der App.
- Ein statischer Bearer-Token ist das Minimum. Für Mehrbenutzerbetrieb XSUAA und
  Approuter vorschalten.
- `/health` ist ohne Token erreichbar (für den CF-Health-Check).
- Secrets besser über einen User-Provided Service oder den Credential Store der BTP halten
  als über `cf set-env`.

## Hinweise

- Standardmäßig stateless: mehrere Instanzen (`instances: N`) sind unproblematisch.
  Der Consent- und Cache-Zustand ist allerdings pro Instanz im Speicher.
- Client-URL: `https://<app-route>/mcp` (der Client muss Streamable HTTP unterstützen).
- Der Datasphere-Tenant muss von der CF-Umgebung aus erreichbar sein.
