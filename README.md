# STIGer v7

STIGer turns source security requirements into candidate STIG rules. The v7 workflow plans requirements, generates Check and Fix commands, tests them on a target through SSH, asks a Verifier to assess the observed result, and exports finalized rules as XCCDF.

This repository contains the application code, GUI templates, system prompts, and agent skill guides. It does **not** contain run histories, an embedding database, source security documents, API keys, SSH keys, VM disks, or snapshots.

## Requirements

- Python 3.11 or newer.
- VMware Workstation and its `vmrun` executable for VM recovery.
- A target reachable through SSH using a dedicated non-root account and an SSH private key. The account needs the privileges required by the Check and Fix commands.
- A `noncompliant` snapshot of the target VM. Keep this baseline unchanged.
- An SRG XCCDF file, a folder of development documents, and an existing embedding database built from that same document set.
- Access to a supported LLM provider. Enter API credentials in the GUI; do not put them in this repository.

## Install and start

On Windows PowerShell, from the repository root:

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m app.main --workflow-version 7 --port 8001
```

Open `http://127.0.0.1:8001`. In the GUI, select your SRG file, development document folder, matching existing embedding database, target SSH settings, VMware settings, and LLM models. Paths and credentials are entered locally at runtime. The source document and database contents are never bundled with this repository.

The repository includes an empty `assets/library` folder as a placeholder. Supply your own SRG file through the GUI.

## Run and recovery behavior

STIGer processes one SRG at a time. A new run restores `noncompliant` before beginning. To save the current run's VM state, pause or complete the run and click **Update snapshot** beside **Download Dashboard json**. This replaces that run's previous `latest` snapshot. Resuming an earlier run loads its saved snapshot, or `noncompliant` if none exists, and reapplies finalized Fixes recorded after that point. If SSH fails during a Fix, recovery uses the last known-good snapshot and replays finalized Fixes; it does not save the interrupted VM state as a new checkpoint.

Run records, exports, and generated scripts are written under `runs/` and are ignored by Git. Back up that directory separately if you need to preserve an experiment. Each saved run can retain its own VMware snapshot, so check available disk space before creating many runs.

## Outputs

The GUI provides XCCDF, Dashboard, and `fix_data` downloads. SCC is an external compliance scanner; its benchmark, scanner, and reports are not part of this repository.
