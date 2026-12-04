# Lab setup: collecting real data (S01 first)

This guide gets you from zero to real S01 (PowerShell download cradle) measurements. The
orchestrator (`memhalflife lab run`) then runs every replicate by itself: reset, attack, image at
T+0/5/15/60, hash, analyse.

## Why the lab is in AWS

- Volatility 3 needs **x86-64 Windows** memory. An Apple Silicon Mac can't run x86 Windows VMs
  in VirtualBox or UTM at usable speed, and ARM64 Windows memory isn't supported by Volatility's
  Windows plugins.
- A cloud lab also *is* the cloud angle. Images are taken the way a real responder would on EC2
  (in-guest WinPmem triggered over SSM), so every run also measures a real acquisition-latency
  profile (`cloud_vm_ssm_winpmem`).

If you have an x86 machine with a hypervisor, use `lab/configs/s01_manual.toml` instead. The
orchestrator keeps time and you run the commands it prints.

## What you build

```
 Your Mac (operator + analysis)                 AWS eu-west-1, private VPC (no internet)
 ┌──────────────────────────────┐   SSM API    ┌───────────────────────────────────────────┐
 │ memhalflife lab run          │ ───────────▶ │ Windows Server 2022  (victim, t3.medium)  │
 │ Volatility 3, reports        │              │   C:\mhl\tools\winpmem   C:\mhl\img\      │
 │                              │              │        │ cradle (HTTP 8000)                │
 │                              │   S3 (images)│        ▼                                   │
 │                              │ ◀─────────── │ Ubuntu 24.04  (payload server, t3.micro)  │
 └──────────────────────────────┘              │ VPC endpoints: ssm, ssmmessages,           │
                                               │ ec2messages (interface), s3 (gateway)     │
                                               └───────────────────────────────────────────┘
```

Nothing in the VPC can reach the internet. Tools reach the VMs through S3, and you never open
RDP or SSH.

## 1. One-time AWS setup (Console, about 45 minutes)

Use **eu-west-1 (Ireland)** and an account you own. Replace `REPLACE_ME` and `ACCOUNT_ID`
everywhere.

1. **S3 bucket** `REPLACE_ME-memhalflife-images`: block all public access, default encryption
   on, versioning on. Memory images contain secrets.
2. **VPC** `10.0.0.0/16` with one **private subnet** `10.0.1.0/24`. Don't attach an internet
   gateway or a NAT gateway.
3. **VPC endpoints** in that subnet:
   - Interface endpoints `com.amazonaws.eu-west-1.ssm`, `.ssmmessages` and `.ec2messages`. Turn
     private DNS on and give them a security group that allows TCP 443 from `10.0.0.0/16`.
   - Gateway endpoint `com.amazonaws.eu-west-1.s3`, attached to the subnet's route table.
4. **Security groups**
   - `mhl-victim` (Windows): no inbound. Outbound only to `10.0.0.0/16` on 443 and 8000, plus
     443 to the S3 prefix list (`com.amazonaws.eu-west-1.s3`). The S3 gateway endpoint uses S3's
     own IP ranges, not the VPC range.
   - `mhl-payload` (Ubuntu): inbound TCP 8000 from `mhl-victim`. Outbound only to `10.0.0.0/16`
     on 443.
5. **Instance role** `mhl-lab-instance`: attach the managed policy
   `AmazonSSMManagedInstanceCore` and the inline policy `lab/aws/instance-role-policy.json`.
6. **Your own credentials** on the Mac: attach `lab/aws/operator-policy.json` to your
   IAM user or SSO role, then run `aws configure` or `aws sso login`.
7. **Instances** (no public IP, instance role `mhl-lab-instance`):
   - Victim: *Windows Server 2022 Base*, `t3.medium` (4 GiB RAM), **60 GiB gp3** (four
     4 GiB images per rep fit on the disk), SG `mhl-victim`.
   - Payload server: *Ubuntu 24.04*, `t3.micro`, SG `mhl-payload`. Note its private IP.
8. Wait until both show **Online** in *Systems Manager → Fleet Manager*.

> **Cost control:** Windows instances bill per hour, and so does **each interface endpoint**,
> even when the instances are stopped. Stop the instances between sessions, and delete the
> endpoints when the study is done. Check current prices in the AWS Pricing Calculator before
> you start.

## 2. Install the tools on your Mac

```bash
git clone https://github.com/Varunpoojari/memhalflife && cd memhalflife
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,yara,lab]" volatility3
```

Volatility downloads Windows symbol files from Microsoft the first time it sees a new Windows
build. The Mac needs internet for that, and the VMs don't.

## 3. Put the tools on the VMs

```bash
# WinPmem: download winpmem_mini_x64_rc2.exe from https://github.com/Velocidex/WinPmem/releases
# (if the file name differs, update the winpmem var in the config)
aws s3 cp winpmem_mini_x64_rc2.exe s3://REPLACE_ME-memhalflife-images/tools/

# Payload server on the Ubuntu VM (sends the files over SSM, starts a systemd unit)
lab/push_payload_server.sh i-UBUNTU_ID
```

Edit `lab/configs/s01_aws.toml`: set `instance_id` (Windows), `bucket`, and `payload_url` to
`http://<ubuntu-private-ip>:8000/stage.ps1`. Then:

```bash
memhalflife lab cmd setup --config lab/configs/s01_aws.toml   # copies WinPmem from S3
memhalflife lab cmd check --config lab/configs/s01_aws.toml
```

`check` should print `winpmem present: True`, about 4 GB RAM, plenty of free disk and
`payload server HTTP 200`. Take an **AMI snapshot of the Windows instance** now so you can
rebuild the exact same victim later.

## 4. Pilot run: one rep before committing hours

```bash
memhalflife lab run --config lab/configs/s01_aws.toml --dry-run          # read the plan
caffeinate -i memhalflife lab run --config lab/configs/s01_aws.toml --reps 1 --no-controls
memhalflife report --dataset runs --out results
```

The pilot has worked if:

- `runs/custody.jsonl` has four lines, all with `"hash_match": true`.
- `runs/S01/r01/t0/` contains `windows.cmdline.CmdLine.json` and the other plugin outputs.
- The report has **no** synthetic banner, and the console shows few or no "could not be judged"
  warnings. A lot of those usually means Volatility couldn't get symbols. Run
  `vol -f <image> windows.info` by hand to see why.
- At T+0, the cradle command line (`DownloadString ... http://`) shows up as `Y`.

`caffeinate -i` keeps the Mac awake. The run is driven from your machine, so a sleeping laptop
stops it.

## 5. Full run

```bash
caffeinate -i memhalflife lab run --config lab/configs/s01_aws.toml --start-rep 2
memhalflife report --dataset runs --out results
memhalflife report --dataset runs_control --out results_control
memhalflife latency fit                    # measured profile, ready for profiles/latency.toml
```

- **Duration:** each rep takes roughly 2 hours (reboot, 5 min warm-up, 60 min timeline, then
  transfer and analysis of four images). The full run is a weekend job.
- **Resuming:** if a run stops, rerun with `--start-rep N` to continue from that rep.
- **Control reps (`c01`, `c02`)** run the identical pipeline without the attack. Anything that
  scores in `runs_control` is noise from the tooling, not from the attack. A likely example: the
  SSM agent's own `powershell.exe` during acquisition can match the weight-1 "powershell in the
  process list" artefact. Report the control DCS next to the attack curves.
- **Disk space:** images are deleted locally once analysed (`keep_images = false`). Hashes stay
  in `custody.jsonl` and the originals stay in S3.

## Methodology notes to record

- **Serial imaging:** one run is imaged at all four timepoints. WinPmem itself allocates memory
  and writes to disk, which is part of the observer effect, and the controls measure some of it.
- **Variant:** `$hold = 0` in `lab/payloads/stage.ps1` is a short-lived attacker, and that's
  the primary S01 experiment. `$hold = 600` (beacon-like) is a separate experiment, so give it
  its own dataset.
- **Timing:** T+0 is when the stage's marker file appears, meaning the attack is complete. Each
  image's *actual* offset and acquisition time are in `custody.jsonl`.
- **What to record:** Windows build, WinPmem and Volatility versions, instance type and region,
  Defender state (leave it **on**, as it is on real hosts) and the git commit of this repo. See
  the checklist in [METHODOLOGY.md](METHODOLOGY.md).

## Clean-up

Stop both instances after each session. When the study is done, terminate them, delete the VPC
endpoints, and either set an S3 lifecycle rule or delete the images you no longer need.
