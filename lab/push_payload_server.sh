#!/usr/bin/env bash
# Install and start payload_server.py on the Linux lab VM over SSM (no SSH, no internet needed).
# usage: lab/push_payload_server.sh <linux-instance-id> [region]
set -euo pipefail
ID="$1"
REGION="${2:-eu-west-1}"
DIR="$(cd "$(dirname "$0")" && pwd)"
SRV="$(base64 < "$DIR/payload_server.py" | tr -d '\n')"
STAGE="$(base64 < "$DIR/payloads/stage.ps1" | tr -d '\n')"

PARAMS="$(python3 - "$SRV" "$STAGE" <<'PY'
import json, sys
srv, stage = sys.argv[1:3]
print(json.dumps({"commands": [
    "set -e",
    "mkdir -p /opt/mhl/payloads",
    f"echo {srv} | base64 -d > /opt/mhl/payload_server.py",
    f"echo {stage} | base64 -d > /opt/mhl/payloads/stage.ps1",
    "systemctl stop mhl-payload 2>/dev/null || true",
    "systemd-run --unit mhl-payload --property=StandardOutput=append:/opt/mhl/payload.log "
    "python3 /opt/mhl/payload_server.py --bind 0.0.0.0 --port 8000",
    "sleep 2",
    "curl -s -o /dev/null -w 'payload server HTTP %{http_code}\\n' http://127.0.0.1:8000/stage.ps1",
]}))
PY
)"

CID="$(aws ssm send-command --region "$REGION" --instance-ids "$ID" \
  --document-name AWS-RunShellScript --parameters "$PARAMS" \
  --query Command.CommandId --output text)"
sleep 8
aws ssm get-command-invocation --region "$REGION" --command-id "$CID" --instance-id "$ID" \
  --query '[Status, StandardOutputContent, StandardErrorContent]' --output text
