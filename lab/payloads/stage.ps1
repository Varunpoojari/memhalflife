# MemHalfLife lab stage for S01 (T1059.001 download cradle) -- HARMLESS.
#
# The *technique* under study is the download cradle itself: powershell.exe
# fetching a script over HTTP and running it in memory. This stage does nothing
# harmful: it writes a marker file (so the orchestrator knows the attack is
# complete) and can optionally keep the process alive for a while.
#
# $hold = 0    -> the cradle process exits straight away (short-lived attacker)
# $hold = 600  -> the process stays alive for 10 minutes (beacon-like attacker)
# Record which variant you ran; they are different experiments.

$hold = 0

$marker = 'C:\mhl\marker.txt'
Set-Content -Path $marker -Value ("memhalflife S01 stage ran at " + (Get-Date -Format o))

if ($hold -gt 0) { Start-Sleep -Seconds $hold }
