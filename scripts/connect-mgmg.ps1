# Connects AIPRO to mgmg-db in one go (run it yourself, once, on your PC):
#   1. asks for mgmg-db's External Database URL (Render -> mgmg-db -> Connect); it is not shown or saved
#   2. runs scripts/mgmg_reader.sql there (the read-only login aipro_reader and its aipro_feed functions)
#   3. gives aipro_reader a new random password (letters and digits)
#   4. checks the new login can read, and copies the ready MGMG_READER_URL to the clipboard
# Then: Render -> aipro-api -> Environment -> MGMG_READER_URL -> paste -> Save.
# Safe to run again: it replaces the functions and sets a new password (paste the new address after).

param(
    [string]$Psql = "D:\MGM\mgmg-agents\.venv\Lib\site-packages\pgserver\pginstall\bin\psql.exe"
)
$ErrorActionPreference = "Stop"
$sql = Join-Path $PSScriptRoot "mgmg_reader.sql"
if (-not (Test-Path $Psql)) { throw "psql not found at $Psql - pass -Psql <path to psql.exe>" }
if (-not (Test-Path $sql)) { throw "mgmg_reader.sql not found next to this script" }

if ($env:MGMG_ADMIN_URL) {
    $url = $env:MGMG_ADMIN_URL   # for testing only
} else {
    $secure = Read-Host "Paste mgmg-db's External Database URL" -AsSecureString
    $url = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
$url = $url.Trim()
if ($url -notmatch '^postgres(?:ql)?://[^:/@]+:[^@]+@(?<host>[^/?]+)/(?<db>[^?]+)') {
    throw "That is not a postgresql://user:password@host/database address. Copy the External Database URL from Render."
}
$hostPort = $Matches["host"]
$dbName = $Matches["db"]

Write-Host "1/3 Creating the read-only login and its functions on mgmg-db..."
& $Psql -v ON_ERROR_STOP=1 -q -f $sql -d $url | Out-Host  # options first: psql on Windows ignores any after
if ($LASTEXITCODE -ne 0) { throw "mgmg_reader.sql failed (see above). Nothing to paste yet." }

Write-Host "2/3 Setting a new password for aipro_reader..."
$chars = [char[]]"ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$password = -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
"ALTER ROLE aipro_reader PASSWORD '$password';" | & $Psql -v ON_ERROR_STOP=1 -q -d $url | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Could not set the password (is this mgmg-db's owner URL?)." }

$local = $hostPort -match '^(localhost|127\.0\.0\.1)(:|$)'
$reader = "postgresql://aipro_reader:$password@$hostPort/$dbName" + $(if ($local) { "" } else { "?sslmode=require" })

Write-Host "3/3 Checking the new login..."
$check = & $Psql -t -A -c "SELECT count(*) FROM aipro_feed.people()" -d $reader
if ($LASTEXITCODE -ne 0) { throw "The new login can't read (see the message above)." }
Write-Host "   OK - it sees $("$check".Trim()) registered people in OPS Manager Bot."

Set-Clipboard -Value $reader
Write-Host ""
Write-Host "Done. MGMG_READER_URL is copied to your clipboard." -ForegroundColor Green
Write-Host "Render -> aipro-api -> Environment -> MGMG_READER_URL -> paste -> Save."
