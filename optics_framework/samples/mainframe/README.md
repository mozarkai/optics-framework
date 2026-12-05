# Mainframe (TN3270) Sample Project

Automate IBM z/OS 3270 green-screen applications using Optics Framework's pure-Python `tn3270` driver (`IBM/tnz`) and `tn3270_screen` element source.

## Quickstart Demo (No Mainframe Required)

Install the mainframe extra (`tnz` + `ebcdic`):

```bash
optics setup --install mainframe
# or inside this repo:
poetry install --extras mainframe
```

Create your project from the sample template:

```bash
optics init bank-demo --template mainframe
cd bank-demo
```

In terminal 1, start the bundled RFC 2355 TN3270E banking simulator:

```bash
python mock_mainframe.py --port 3270
```

In terminal 2, inspect and execute the suite:

```bash
optics doctor . --check
optics dry_run .
optics execute .
```

Generate standalone pytest code from the CSV suite:

```bash
optics generate . --framework pytest
```

## Features Demonstrated

- **Field & label locators:** `label=USERID`, `field=ACCOUNT NUMBER`, `pos=row,col`, `id:rRRcCC`
- **Secret masking (`@:` + 3270 non-display attribute):** `@:SYS1` is redacted across terminal XML, CRT screenshots, structured logs, and JUnit XML
- **PF-key legend clicking & back navigation:** `key=Inquiry`, `key=Exit`, `Go Back` (maps to `PF3`)
- **Fixed-grid region extraction:** `region=9,27,9,35` reads account balance cleanly
- **Broadcast interstitial handling:** `popup_rules` with `action.type: key` (`ENTER`) dismisses logon notices automatically
- **On-screen ABEND detection:** `error_definitions.csv` flags `ABEND`, `DFHAC2001`, `ICH408I`, and `IKJ56700A`

## Connecting to a Real z/OS Host

Override `MAINFRAME_HOST` and `MAINFRAME_PORT`, or edit `config.yaml` directly (use `tn3270s://host:992` for TLS):

```bash
MAINFRAME_HOST=zos.corp.internal MAINFRAME_PORT=992 optics execute .
```
