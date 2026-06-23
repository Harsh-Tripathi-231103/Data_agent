# Sales Fabric Agent

Code Repository for Sales Fabric Ai agent.

## Structure

```text
app/              Flask web app hosted by SalesFabricAgent-Dev
agent_tools/      Python Azure Functions tool backend hosted by SalesFabricAgentFunctionApp
docs/context/     Notes and seed chunks for Azure AI Search context
scripts/          PowerShell deployment helpers
```

## App Service

Azure resource:

```text
Resource group: Bonide_SalesFabric_Agent_RG
App Service:    SalesFabricAgent-Dev
Runtime:        Python 3.10
Startup:        gunicorn --chdir webapp app:app
```

Local run:

```powershell
cd app
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:AIPROJECT_ENDPOINT = "https://your-ai-foundry-project-endpoint"
$env:AIPROJECT_AUTH = "browser"
$env:AIFOUNDRY_MODEL_DEPLOYMENT = "gpt-5.1"
$env:AGENT_ID = "your-agent-id"
$env:TOOLS_BASE_URL = "http://localhost:7071/api"
$env:FUNCTION_HOST_KEY = ""
$env:FABRIC_SERVER = "tcp:your-workspace.datawarehouse.fabric.microsoft.com,1433"
$env:FABRIC_DATABASE = "your-warehouse-name"
$env:FABRIC_AUTH = "AzureIdentityBrowser"
$env:FABRIC_USER = "your.name@company.com"
$env:FABRIC_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
python .\webapp\app.py
```

Set App Service credentials in the terminal session before running the web app. `app/local.settings.sample.json` is only a reference file for the expected values.

## Function App

Azure resource:

```text
Resource group: Bonide_SalesFabric_Agent_RG
Function App:   SalesFabricAgentFunctionApp
Runtime:        Python
```

Local run:

```powershell
cd agent_tools
Copy-Item .\local.settings.sample.json .\local.settings.json
func start
```

Edit `agent_tools/local.settings.json` with real local values. Do not commit it.
Large exports are written to OneLake. The app download button retrieves that OneLake file through the local Function endpoint.

## Deployment

Deploy App Service:

```powershell
.\scripts\deploy-app-service.ps1
```

Deploy Function App:

```powershell
.\scripts\deploy-function-app.ps1
```
