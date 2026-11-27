# Settings for push-ar-aging.ps1 (2026-11-27). Copy this file to push-settings.ps1 in the same folder
# (e.g. C:\mgmg-push\push-settings.ps1), fill in the values once, and keep it there: a newer push-ar-aging.ps1 can
# then replace the old one without typing anything again. Never send push-settings.ps1 in a chat or put it in a repo.

$GatewayUrl = "http://localhost:3000"              # or "http://[::1]:3000" if localhost doesn't resolve
$GatewayToken = "PASTE_GATEWAY_API_TOKEN_HERE"     # API_TOKEN from the gateway's .env
$MgmgApiHost = "PASTE_MGMG_API_HOST_HERE"          # mgmg-api-eeky.onrender.com, no https:// prefix
$PushSecret = "PASTE_SAP_PUSH_WEBHOOK_SECRET_HERE" # SAP_PUSH_WEBHOOK_SECRET from Render

# OMAI reads SAP data from the Command Center's database (omai_reader), so it needs no push of its own:
# leave this as it is.
$OmaiHost = "PASTE_OMAI_HOST_HERE"
