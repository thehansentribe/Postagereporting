# Install Postage Reporting on Windows

Move the app from a Mac (or another host) to a Windows PC using Git for the code and **System → Backup & Restore** for the database and reports.

## What you need on the Windows PC

| Item | Required? | Why |
|------|-----------|-----|
| **Python 3.12** | Yes | Same version as CI (`.python-version`). 3.11+ may work; use 3.12 for parity. |
| **Git** | Yes (recommended) | Clone / pull the repo. You can copy the folder instead, but Git is easier to update. |
| **LibreOffice** | Recommended | Converts legacy `.xls` (Pitney `BM_*.xls`, NetSort `WS3_*.xls`) to `.xlsx`. Not needed if you only use `.csv` / `.xlsx`. |
| **Network** | Yes | Port **8080** for the dashboard (LAN access from other PCs). |

Runtime Python packages (installed automatically by `run.bat` from `requirements.txt`):

- `flask` — web app
- `openpyxl` — Excel read/write
- `waitress` — production WSGI server on Windows/macOS launchers

No Node.js, Docker, or database server is required. SQLite lives in `postage.db` next to the app.

---

## Part A — On the Mac (before you leave it)

### 1. Make sure the Mac has the latest code

```bash
cd /path/to/Postagereporting
git status
git pull
```

Commit and push any local work you still care about so Windows can pull the same revision.

### 2. Create a backup zip

1. Start the app (`run.command` or `python app.py`).
2. Open **System** in the browser.
3. Under **Backup & Restore**:
   - Leave **Include full audit archives** unchecked for a smaller zip (database + rate CSVs + `reports/` + `PostageReports/`). That is enough to keep running reports and history already in the DB.
   - Check **Include full audit archives** only if you also need `watch/`, `processed/`, and `input/` (often **1 GB+**).
4. Click **Download backup**. Save the `postage-backup-*.zip` somewhere you can copy to the Windows PC (USB, network share, cloud).

The zip is a consistent SQLite snapshot plus whitelisted data folders. Restore on Windows is designed so `postage.db` is not replaced while the server still has it open.

---

## Part B — One-time setup on Windows

Use **Command Prompt** or **PowerShell**. Paths below assume you install under `C:\Apps\Postagereporting`; change that if you prefer.

### 1. Install system tools with winget (recommended)

[winget](https://learn.microsoft.com/en-us/windows/package-manager/winget/) is built into modern Windows 10/11 (Homebrew-style CLI installs). Run an elevated or normal terminal:

```bat
winget --version
```

If that works, install everything in one shot:

```bat
winget install --id Python.Python.3.12 -e
winget install --id Git.Git -e
winget install --id TheDocumentFoundation.LibreOffice -e
```

Or as a single command:

```bat
winget install --id Python.Python.3.12 -e --id Git.Git -e --id TheDocumentFoundation.LibreOffice -e
```

Accept any publisher / license prompts. Then **close and reopen** the terminal so PATH updates take effect, and verify:

```bat
py -3.12 --version
git --version
dir "C:\Program Files\LibreOffice\program\soffice.exe"
```

You should see `Python 3.12.x`, a Git version, and `soffice.exe` listed. LibreOffice is optional if you only import `.csv` / `.xlsx` (skip that winget line if you prefer).

If `winget` is missing, install **App Installer** from the Microsoft Store, or use the manual download steps below.

#### Manual install (if you prefer not to use winget)

**Python 3.12**

1. Download: https://www.python.org/downloads/ (latest **3.12.x**)
2. Run the installer and **check “Add python.exe to PATH”.**
3. Prefer the option that installs the **py** launcher (default).

**Git**

1. Download: https://git-scm.com/download/win  
2. Install with defaults.

**LibreOffice (recommended)**

1. Download: https://www.libreoffice.org/download/download-libreoffice/  
2. Install the standard Windows build (default path under `C:\Program Files\LibreOffice` is fine).

The app looks for `soffice.exe` on PATH **or** at:

- `C:\Program Files\LibreOffice\program\soffice.exe`
- `C:\Program Files (x86)\LibreOffice\program\soffice.exe`

No need to add LibreOffice to PATH if it lands in one of those folders.

If `py` is missing after install but `python` works:

```bat
python --version
```

### 2. Clone the repository

```bat
mkdir C:\Apps
cd C:\Apps
git clone https://github.com/thehansentribe/Postagereporting.git
cd Postagereporting
git checkout main
git pull
```

If you do not use Git, copy the whole project folder from the Mac **except** you should still restore data via the backup zip (do not rely on copying a live `postage.db` while the Mac app is running).

### 3. First launch (creates venv + installs deps)

Double-click **`run.bat`**, or from the project folder:

```bat
cd C:\Apps\Postagereporting
run.bat
```

What `run.bat` does:

1. Creates `.venv` with `py -3` / `python` if needed  
2. Runs `pip install -r requirements.txt`  
3. Frees port **8080** if something else is listening  
4. Starts the app with Waitress  
5. Opens `http://127.0.0.1:8080`  
6. Prints the LAN URL (`http://<this-PC-IP>:8080`)

On first run, when Windows Firewall asks, choose **Allow access** (Private networks) so other computers on the LAN can reach the dashboard.

### 4. Manual setup (optional — same as `run.bat`)

Only needed if you prefer not to use the launcher:

```bat
cd C:\Apps\Postagereporting
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
set PORT=8080
set HOST=0.0.0.0
python app.py
```

Dev/tests only (not required on the production Windows host):

```bat
pip install -r requirements-dev.txt
python -m pytest tests\ -q
```

---

## Part C — Restore Mac data onto Windows

1. Copy the `postage-backup-*.zip` from Part A onto the Windows PC.
2. Start the app (`run.bat`) so the System page is available. A fresh empty `postage.db` is fine for now.
3. Open **System → Backup & Restore**.
4. Choose the zip under **Restore file**, click **Restore from backup**.
5. Wait for “Backup staged successfully…”.
6. **Stop the app** (close the `run.bat` window / Ctrl+C), then start it again with `run.bat`.

Restore is applied on the **next startup** (before any DB connection), which is required on Windows. The previous DB is kept as `postage.db.bak-restore-*` in the project folder if you need to roll back.

Confirm in the browser: Import Summary / customers / reports look like the Mac.

---

## Part D — Day-to-day use on Windows

| Task | How |
|------|-----|
| Start server | Double-click `run.bat` |
| Local URL | http://127.0.0.1:8080 |
| Other PCs on LAN | http://\<Windows-PC-IP\>:8080 |
| Drop import files | `watch\incoming\` (or `input\`) — watcher polls ~60s, or use **Scan Now** |
| Update code later | `git pull` then re-run `run.bat` (it refreshes `pip install -r requirements.txt`) |
| New backup | System → Download backup |

For a stable LAN address, set a static IP or DHCP reservation on the Windows PC.

> Access is unauthenticated and everyone shares one database — use only on a trusted, firewalled internal network.

---

## Dependencies checklist (copy/paste)

```bat
REM --- install tools (winget; reopen terminal afterward) ---
winget install --id Python.Python.3.12 -e
winget install --id Git.Git -e
winget install --id TheDocumentFoundation.LibreOffice -e

REM --- verify tools ---
py -3.12 --version
git --version
dir "C:\Program Files\LibreOffice\program\soffice.exe"

REM --- get code ---
mkdir C:\Apps
cd C:\Apps
git clone https://github.com/thehansentribe/Postagereporting.git
cd Postagereporting

REM --- run (venv + pip + server) ---
run.bat
```

Then restore the backup zip from **System**, restart `run.bat`, and verify data.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `winget` not found | Install **App Installer** from the Microsoft Store, or use the manual download links in Part B. |
| `py` / `python` not found | Re-run `winget install --id Python.Python.3.12 -e` (or reinstall with **Add to PATH**); open a **new** terminal. |
| Port 8080 in use | `run.bat` tries to kill the listener; or set `set PORT=8081` before `run.bat`. |
| Cannot convert `.xls` | `winget install --id TheDocumentFoundation.LibreOffice -e`; confirm `soffice.exe` under Program Files as above. |
| Other PCs cannot connect | Allow port 8080 in Windows Defender Firewall; confirm `HOST=0.0.0.0` (default in `run.bat`). |
| Restore “succeeded” but old data still shows | You must **restart** the app after staging restore. |
| Backup zip too large / upload fails | Create a backup **without** “Include full audit archives”. |
| Broken venv | Delete `.venv`, run `run.bat` again. |

```bat
rmdir /s /q .venv
run.bat
```

---

## What is *not* installed from the repo

These stay local (see `.gitignore`) and move via **backup/restore** or optional archive include:

- `postage.db` (+ WAL sidecars)
- `watch/`, `processed/`, `input/`
- `reports/`, `PostageReports/`
- Generated `postage-backup-*.zip` files

Rate reference CSVs (`parcel summary.csv`, `heavy_parcel_rates.csv`) are in the backup zip and restored with it.
