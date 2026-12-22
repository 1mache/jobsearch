# Local fallback for the GitHub Actions watcher (same steps as .github/workflows/watch.yml).
# Secrets come from user environment variables, set once with:
#   setx TELEGRAM_TOKEN "..." ; setx TELEGRAM_CHAT_ID "..."
Set-Location $PSScriptRoot
$log = Join-Path $env:TEMP "jobsearch-watcher.log"
Start-Transcript -Path $log -Append | Out-Null

foreach ($v in "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID") {
    Set-Item "env:$v" ([Environment]::GetEnvironmentVariable($v, "User"))  # registry, so fresh setx values work
}

git pull -q --ff-only
if ($LASTEXITCODE -ne 0) { Write-Output "git pull failed, skipping run"; Stop-Transcript | Out-Null; exit 1 }

python watcher.py
if ($LASTEXITCODE -eq 0) {
    git add seen.json today.json
    git diff --cached --quiet
    if ($LASTEXITCODE -ne 0) { git commit -q -m "Update seen jobs"; git push -q }
}
Stop-Transcript | Out-Null
