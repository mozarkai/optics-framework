# Mainframe Automation for Optics Framework: Primary-Source Research & Architecture Plan

> **Scope:** Research and `/codebase-design` architecture planning that informed the Phase 1 TN3270E implementation on `feat/mainframe-automation` (PRs #1661, #1669, #1679, #1681, #1684, and the consolidated review hardening PR).
> **Primary-Source Policy:** Every protocol fact, library version, license, Galasa Java class, and Optics Framework symbol/file path below was verified directly against official specs (RFCs, IBM GA23-0059), upstream repositories (`galasa-dev/galasa`, `galasa-dev/simplatform`, `IBM/tnz`, `pmattes/x3270`, `zowe/zowe-client-python-sdk`), PyPI metadata, and this workspace.

---

## Executive TL;DR — Answering the Conference Question in 60 Seconds

When someone at a testing conference hears about **Optics Framework** (self-healing UI automation across mobile, web, desktop, smart TV, and BLE) and asks *"Can Optics do anything with mainframes?"*, they mean two closely related things:

1. **Green-screen 3270 / 5250 UI automation:** Driving IBM z/OS terminal screens (CICS banking/insurance apps, TSO/ISPF, IMS) over **TN3270E** (or IBM i / AS/400 over **TN5250**) without brittle desktop screen scraping.
2. **Hybrid omnichannel End-to-End (E2E) journeys:** A real customer action starts on a **Mobile app or Web browser** (e.g., wire transfer, loan application, airline PNR change), settles or gets verified inside a **mainframe CICS 3270 screen** (and/or batch JCL job / z/OSMF REST API), and is asserted back on Web/Mobile.

**What you can say next time:**
> *"Not out of the box today, because Optics ships Appium, Playwright, Selenium, and BLE drivers—no TN3270 driver yet. However, Optics' architecture fits mainframes remarkably well: adding a pure-Python Apache-2.0 TN3270E driver (`IBM/tnz`) behind Optics' existing `DriverInterface` and `ElementSourceInterface` seams unlocks CSV/YAML suites, MCP/AI agents, self-healing, `error_definitions.csv` ABEND detection, and hybrid Web/Mobile + Mainframe journeys in one framework."*

### `code-discipline` Be-Ambitious Framing
* **Field:** Enterprise mainframe terminal protocol automation & hybrid UI test engineering.
* **Expert moves:**
  1. Read raw protocol specs (RFC 1576, RFC 2355, RFC 4777, IBM GA23-0059) and Galasa's actual Java `dev.galasa.zos3270` source instead of secondary blogs.
  2. Identify Optics-specific invariants that naive 3270 ports break (`is_black_screen()` crashing on `CLEAR` screens, level-1/4 fallback re-submitting financial AID keys unless `E0405` stops them, `screen_snapshot._is_web()` emitting invalid CSS selectors for lowercase tags, and `optics serve` SSRF risks).
  3. Run `/codebase-design` ("Design It Twice") across three competing architectures and synthesize a minimal-surface, high-leverage hybrid plan.
* **Rawest materials:** RFC 2355, IBM GA23-0059, `galasa-dev/galasa`, `galasa-dev/simplatform`, `IBM/tnz`, `pmattes/x3270`, `zowe/zowe-client-python-sdk`, and `optics_framework/` source in this repo.
* **Specific tools & methods:** Pure-Python `IBM/tnz` (`>=0.6.8`, Apache-2.0) for TN3270E; synthetic `<screen>` XML + core NumPy/OpenCV monospace PNG rasterizer; in-process RFC 2355 mock server + Galasa **SimBank** (`localhost:2023`) for zero-mainframe CI.
* **Verification criteria (when implementation begins):** `optics execute`, `optics live`, and `optics mcp` passing end-to-end against the in-process RFC 2355 mock server and Galasa SimBank; `scripts/check_layers.py`, `ruff`, `bandit`, `pytest`, `./crapper --threshold 10`, and `./dryer` all green.

---

## 1. Mainframe Computers 101 (Primary-Source Grounded)

### 1.1 What Modern Mainframes Actually Are
* **IBM Z running z/OS** (current hardware: **IBM z16** with Telum on-chip AI inference and quantum-safe cryptography, and **IBM z17**): The dominant enterprise mainframe. Per IBM's official platform data, IBM Z powers **45 of the world's top 50 banks** (and >90 of the largest global banks), **the top 10 global insurers**, and **over two-thirds of the Fortune 100 / ~70% of the Fortune 500**, handling high-volume core banking, insurance claims, airline reservations, healthcare, retail, and government clearing.
  * Sources: https://www.ibm.com/products/z | https://www.ibm.com/products/z16 | https://www.ibm.com/products/z17 | https://www.ibm.com/docs/en/zos
* **IBM i (formerly AS/400 / iSeries)** running **IBM i OS** on IBM Power hardware: Midrange enterprise workhorse widespread in regional banking, manufacturing, retail, and distribution; uses an object-based OS, integrated Db2 for i, RPG/COBOL applications, and the **5250** block-mode terminal protocol (distinct from 3270).
  * Source: https://www.ibm.com/products/ibm-i
* **Unisys ClearPath Forward**: Non-IBM mainframe lineage covering **MCP** (Master Control Program, Burroughs stack lineage) and **OS 2200** (Sperry/Univac 1100/2200 lineage), still active in airlines, financial clearing, and government.
  * Source: https://www.unisys.com/solutions/clearpath-forward/

### 1.2 Core z/OS Runtime Subsystems Testers Interact With
* **CICS (Customer Information Control System):** High-throughput Online Transaction Processing (OLTP) monitor. Workloads run inside **CICS regions**; users/testers invoke **4-character transaction IDs (`transids`)** either via custom business screens (built with **BMS — Basic Mapping Support** maps compiled into 3270 data streams) or IBM system transactions like **`CEDA`** (define/install resources in the CSD) and **`CEMT`** (inquire/alter live tasks, files, and region state).
  * Source: https://www.ibm.com/docs/en/cics-ts
* **TSO / ISPF (Time Sharing Option / Interactive System Productivity Facility):** Interactive developer/operator interface. TSO is the line/command shell (`READY` prompt); ISPF layers panel-driven 3270 menus on top for dataset browsing/editing, JCL submission, and spool viewing (commonly via **SDSF**).
  * Source: https://www.ibm.com/docs/en/zos
* **IMS (Information Management System):** **IMS DB** (hierarchical database) + **IMS TM** (message-driven Transaction Manager with 3270 screens formatted via MFS — Message Format Service).
  * Source: https://www.ibm.com/docs/en/ims
* **Batch / JCL / JES2 & JES3:** Non-interactive high-volume processing (nightly settlement, interest calculation, billing). Jobs are authored in **JCL (Job Control Language)** using `JOB`, `EXEC`, and `DD` (Data Definition) statements and scheduled/spooled by **JES2** or **JES3**. Testers inspect spool outputs (`JESMSGLG`, `JESJCL`, `JESYSMSG`, `SYSOUT`) and assert step **Return Codes** (`RC=0000` normal, `RC=0004` warning, `RC=0008` error, `RC=0012` severe) or diagnose **System ABENDs** (e.g., **`S0C7`** Data Exception when packed-decimal `COMP-3` arithmetic hits invalid bytes, logged as `IEF450I ... ABEND=S0C7 U0000 REASON=00000007`; also `S0C4` protection exception, `S806` module not found, `S322` CPU timeout). Unlike normal RCs, system ABENDs bypass standard `COND=` steps unless `IF/THEN/ELSE` with `ABEND`/`ABENDCC` is coded.
  * Source: https://www.ibm.com/docs/en/zos
* **Data Stores:**
  * **Datasets:** **PS** (Physical Sequential flat files), **PDS / PDSE** (Partitioned Data Set / Extended — libraries of members for JCL, COBOL source, or load modules), **GDG** (Generation Data Group — versioned datasets referenced as `(0)` current, `(-1)` prior, `(+1)` new).
  * **VSAM (Virtual Storage Access Method):** **KSDS** (Key-Sequenced), **ESDS** (Entry-Sequenced), **RRDS** (Relative-Record), **LDS** (Linear).
  * **Db2 for z/OS** (https://www.ibm.com/docs/en/db2-for-zos) and **IBM MQ for z/OS** (https://www.ibm.com/docs/en/ibm-mq).
* **Modern API Layers:**
  * **z/OSMF (z/OS Management Facility) REST APIs:** Built-in HTTPS REST services for JES batch jobs, datasets, USS files, TSO commands, MVS console commands, and workflows (https://www.ibm.com/products/zos/management-facility).
  * **Open Mainframe Project Zowe:** Open-source CLI, API Mediation Layer, VS Code Explorer, and Client SDKs layered atop z/OSMF and service APIs (https://www.zowe.org/ | https://docs.zowe.org/).
  * **IBM z/OS Connect:** Exposes CICS/IMS/Db2/batch programs as OpenAPI REST/JSON APIs (https://www.ibm.com/docs/en/zos-connect/3.0.0).

### 1.3 How 3270 (and 5250) Terminals Work vs. Web DOM / Mobile UI / VT100 SSH
Unlike VT100/SSH character-mode terminals (which stream individual keystrokes immediately) and unlike HTML DOM or Android/iOS accessibility trees (nested widget trees), **3270 is a flat, fixed-grid, half-duplex, block-mode screen buffer** specified by IBM *3270 Information Display System Data Stream Programmer's Reference* (**GA23-0059**):
* Sources: https://archive.org/details/bitsavers_ibm3270GA2mProgrammersReferenceDec88_15821002 | https://x3270.miraheze.org/wiki/3270_data_stream_protocol | https://github.com/IBM/tnz/blob/main/tnz/tnz.py

1. **Block-Mode Screen Buffer & Outbound Orders:**
   * The host transmits a Write command (`Write 0xF1`, `Erase/Write 0xF5` [primary 24x80], `Erase/Write Alternate 0x7E` [alternate geometry], or `Write Structured Field 0xF3`), followed by a 1-byte **WCC (Write Control Character)** and embedded orders:
     * **`SF` (`0x1D`)** Start Field (followed by 1-byte Field Attribute; occupies 1 screen cell, displayed as blank)
     * **`SFE` (`0x29`)** Start Field Extended (field attribute + extended color/highlight/charset pairs)
     * **`SBA` (`0x11`)** Set Buffer Address (12-, 14-, or 16-bit grid address)
     * **`IC` (`0x13`)** Insert Cursor, **`SA` (`0x28`)** Set Attribute, **`RA` (`0x3C`)** Repeat to Address, **`EUA` (`0x12`)** Erase Unprotected to Address.
   * **WCC Bits** (IBM big-endian bit numbering, bit 0 = MSB `0x80` .. bit 7 = LSB `0x01`, verified against GA23-0059 and `IBM/tnz/tnz.py`):
     * Bit 1 (`0x40`): Reset partition
     * Bit 4 (`0x08`): Start printer
     * Bit 5 (`0x04`): Sound audible alarm
     * **Bit 6 (`0x02`): Keyboard Restore** — unlocks keyboard and resets AID
     * **Bit 7 (`0x01`): Reset MDT** — clears Modified Data Tags on all fields
2. **Field Attribute Byte & Extended Attributes (the "DOM metadata" of 3270):**
   * Every field begins at an `SF`/`SFE` position and runs (wrapping around buffer end back to address 0) to the next `SF`/`SFE`. Its 1-byte attribute encodes:
     * **Bit 2 (`0x20`) — Protection:** `0` = Unprotected (editable input), `1` = Protected (read-only label/output; typing into it causes an operator-error keyboard lock `X PROG`).
     * **Bit 3 (`0x10`) — Numeric:** `0` = Alphanumeric, `1` = Numeric-only. When **both Bit 2 & Bit 3 = `1`** (`0x30`), the field is **Autoskip** (cursor automatically jumps past it).
     * **Bits 4–5 (`0x0C`) — Display / Intensity:** `00` = Normal, `01` (`0x04`) = Pen-detectable, `10` (`0x08`) = **Intensified** (bright), `11` (`0x0C`) = **Non-display / Hidden** (used for passwords and hidden state!).
     * **Bit 7 (`0x01`) — MDT (Modified Data Tag):** Set to `1` when modified by user or host. On a Read Modified AID, **only fields with `MDT=1`** are transmitted back to the host.
   * **Extended Attributes (`SFE`/`SA`):** Highlighting (`0x41`: blink, reverse video, underscore), Foreground Color (`0x42`), Character Set (`0x43`), Background Color (`0x45`).
3. **Standard Screen Models (RFC 2355 Section 7.1):**
   * **Model 2:** `24 x 80` (1,920 cells) — `IBM-3278-2-E` / `IBM-3279-2-E` (color)
   * **Model 3:** `32 x 80` (2,560 cells) — `IBM-3278-3-E`
   * **Model 4:** `43 x 80` (3,440 cells) — `IBM-3278-4-E`
   * **Model 5:** `27 x 132` (3,564 cells) — `IBM-3278-5-E`
   * **`IBM-DYNAMIC`:** Custom geometry negotiated via Write Structured Field Read Partition Query.
   * Source: https://www.rfc-editor.org/rfc/rfc2355
4. **Local Keys vs. AID (Attention Identifier) Keys:**
   * **Local keys** (`Tab`, `Backtab`, `Newline`, `Home`, `EraseEOF`, `EraseInput`, `Insert`, `Delete`, `Backspace`, `Reset`) mutate only the local buffer/cursor and **never transmit** to the mainframe.
   * **AID keys** transmit `[AID byte][2-byte cursor addr][SBA + modified-field data...]` (or short-read `[AID byte]` only for `Clear`/`PA1–PA3`) and **immediately lock the keyboard** until the host sends WCC bit 6 (`0x02`):
     * `Enter` (`0x7D`), `Clear` (`0x6D`), `PA1` (`0x6C`), `PA2` (`0x6E`), `PA3` (`0x6B`)
     * `PF1–PF9` (`0xF1–0xF9`), `PF10–PF12` (`0x7A–0x7C`), `PF13–PF21` (`0xC1–0xC9`), `PF22–PF24` (`0x4A–0x4C`)
     * `Attn` (Telnet IP / TN3270E `SNA-CMD`) and `SysReq` (TN3270E `SYSREQ` / `0xF0`).
5. **OIA (Operator Information Area) & Why Sync Is the #1 Cause of Flakiness:**
   * The OIA status line (bottom row) shows keyboard lock indicators (`X SYSTEM`, `X WAIT`, `X PROG`), insert mode, and cursor `(row, col)`.
   * Two failure modes break naive scripts:
     1. *Typing while locked:* Sending text before WCC Keyboard Restore drops characters or triggers an operator-error lock.
     2. *Multi-write / async settle races:* Mainframes (e.g., VTAM → CICS → BMS map) often send an intermediate write (`"PLEASE WAIT"` or screen clear) that unlocks the keyboard *before* the target panel arrives 50–150 ms later. Fixed `sleep()` is brittle, and **`Wait(Unlock)` alone is insufficient**—reliable drivers pair **WCC keyboard-unlock wait + quiet-buffer settle** (and/or explicit screen-text wait).
6. **EBCDIC & TN3270 / TN3270E over Telnet + TLS:**
   * Streams use **EBCDIC** (`CP037` US/Canada, `CP1047` z/OS UNIX/C, `CP500` International, `CP1140` Euro, `CP310` APL graphics, plus national codepages).
   * **RFC 1576** (*TN3270 Current Practices*, Informational, Jan 1994): Basic TN3270 over Telnet (`TERMINAL-TYPE`, `EOR`, `BINARY`) — https://www.rfc-editor.org/info/rfc1576/
   * **RFC 2355** (*TN3270 Enhancements / TN3270E*, Standards Track, June 1998; obsoletes RFC 1647): Adds a 5-byte TN3270E header, **LU (Logical Unit) device-pool affinity** (`DEVICE-TYPE CONNECT`/`ASSOCIATE`), 3287 printer support, `BIND-IMAGE`, `RESPONSES`, `SYSREQ`, and `ATTN` — https://www.rfc-editor.org/info/rfc2355/
   * **TLS:** Implicit TLS (commonly port **992**) or explicit Telnet **`START_TLS`** (Telnet Option 46) on port 23.
7. **Brief Contrast with TN5250 / TN5250E (IBM i / AS/400):**
   * **RFCs:** **RFC 1205** (https://www.rfc-editor.org/info/rfc1205/), **RFC 2877** (https://www.rfc-editor.org/info/rfc2877/), **RFC 4777** (https://www.rfc-editor.org/info/rfc4777/ — *TN5250E* with device-name negotiation, auto-signon via `NEW-ENVIRON`, TLS).
   * **Differences vs. 3270:** Primarily `24x80` and `27x132` screens driven by DDS display files (subfiles, popup windows, pull-down menus); uses `F1–F24`, **Roll Up / Roll Down** (Page Down / Page Up), `Field Exit`/`Field+`/`Field-` (right-adjust/zero-fill numeric entry), and strict field-level validation (`Error Reset` on error line 24).

---

## 2. What QA Conference Attendees Mean by "Mainframe Testing"

### 2.1 Four Real-World Testing Buckets
1. **(a) Green-Screen UI / Terminal Functional & E2E Automation:** Automating 3270 (CICS, TSO/ISPF, IMS) or 5250 (IBM i) screens over TN3270E/TN5250 **or** steering desktop emulators (IBM PCOMM, OpenText/Micro Focus Reflection & Rumba, Rocket BlueZone) via **HLLAPI / EHLLAPI** Windows DLLs (`pcshll32.dll`, `ehlapi32.dll`).
2. **(b) Hybrid Omnichannel E2E Journeys:** Customer initiates a flow on **Web or Mobile**, QA verifies/approves posting in **CICS 3270**, triggers EOD batch / checks Db2 or MQ, and confirms updated status in **Web/Mobile**.
3. **(c) Headless Backend / Batch / Data / API Testing:** Submitting JCL jobs, polling JES spool for `RC=0000` (catching `S0C7` etc.), comparing PS/GDG/VSAM datasets, querying Db2 / IBM MQ, and invoking z/OSMF REST, Zowe, or z/OS Connect APIs.
4. **(d) Modernization / Migration Parity Testing:** Dual-running legacy 3270 flows against new web/mobile frontends or z/OS Connect microservices during strangler-fig migrations.

### 2.2 How Incumbent Tools Do It
| Tool | Approach & Protocol | Primary Source |
|---|---|---|
| **Tricentis Tosca (HOST Engine 3.0)** | Built-in terminal engine or external emulator steering for 3270/5250/VT; screen capture via **XScan**; *Host Send Keys* / *Host Change Session*. | https://docs.tricentis.com/tosca-2026.1/en-us/content/engines_3.0/host/host_engine.htm |
| **OpenText UFT One (Terminal Emulator Add-in)** | Windows add-in binding vendor **HLLAPI/EHLLAPI** DLLs (PCOMM, Rumba, EXTRA!) into `TeWindow` / `TeScreen` / `TeField` with `TeScreen.Sync`. | https://admhelp.microfocus.com/uft/ |
| **UiPath Terminal Activities** | **UiPath Internal** (direct TN3270/TN5250/VT) and **IBM EHLLAPI** (`pcshll32.dll`, entry `hllapi`). | https://docs.uipath.com/activities/other/latest/ui-automation/terminal-session |
| **Robot Framework (`robotframework-mainframe3270`)** | Open-source (**MIT**, v4.4, Oct 2026) keyword library under MarketSquare; vendors modified `py3270` wrapping `s3270`/`x3270`/`wc3270` binaries + `html2image`. | https://github.com/MarketSquare/Robot-Framework-Mainframe-3270-Library |
| **IBM DevOps Test UI (formerly RFT)** | Terminal extension supporting TN3270/TN3270E, TN5250, VT with SSL/TLS keystore support. | https://www.ibm.com/docs/en/zos |
| **Open Mainframe Project Galasa** | Open-source (**EPL-2.0**) Java integration framework combining 3270, z/OS batch/datasets/CICS, Db2, MQ, HTTP, and Selenium. | https://galasa.dev/ \| https://github.com/galasa-dev/galasa |
| **Playwright / Selenium on Web Wrappers** | Automates browser-delivered wrappers (IBM HATS, HCL ZIE / Host On-Demand) via DOM/Canvas—fragile because 3270 field attributes and OIA locks are hidden behind HTML/JS. | https://help.hcl-software.com/zie/index.html |

---

## 3. Deep Dive: Galasa (`galasa-dev/galasa`) & Comparison with Optics

### 3.1 Origin, Governance, and Ecosystem Architecture
* **Origin:** Born inside IBM as **JAT (JUnit Automated Testing)** to automate complex integration testing of IBM CICS Transaction Server; automating E2E hybrid flows (REST, 3270, batch, provisioning) helped cut new CICS feature delivery from **18 months to 3 months** ([Galasa History](https://galasa.dev/about/history/)).
* **License & Governance:** **EPL-2.0** across `galasa-dev/galasa`, `galasa-dev/simplatform`, and `galasa-dev/webui` ([LICENSE](https://github.com/galasa-dev/galasa/blob/main/LICENSE)). Accepted into the Linux Foundation's **Open Mainframe Project (OMP)** in Sept 2023 (Charter: July 3, 2023, [galasa-charter.md](https://github.com/galasa-dev/TSC/blob/main/galasa-charter.md)), currently **Incubating** ([OMP Galasa](https://openmainframeproject.org/projects/galasa/)).
* **Runtime & Consolidation:** Java 17/21/25 inside **OSGi** bundles indexed via **OBRs** (Maven/Gradle) + a Go CLI (`galasactl`). Earlier separate repos (`framework`, `managers`, `cli`, etc.) were consolidated into the `galasa-dev/galasa` monorepo (v2.0.0 released Nov 13, 2026).
* **Core Stores & Ecosystem Services** ([Ecosystem Architecture](https://galasa.dev/docs/ecosystem/ecosystem-architecture/)):
  * **Managers (`IManager`):** Deterministic lifecycle (`initialise` → `youAreRequired` → `provisionGenerate` → `provisionBuild` → `provisionStart` → `startOfTestClass`/`Method` → `endOfTestMethod`/`Class` → `provisionStop` → `provisionDiscard` → `performFailureAnalysis` → `shutdown`; [`IManager.java`](https://github.com/galasa-dev/galasa/blob/main/modules/framework/galasa-parent/dev.galasa.framework/src/main/java/dev/galasa/framework/spi/IManager.java)).
  * **CPS (Configuration Property Store):** Key-value topology store (`etcd` in Ecosystem; `.galasa/cps.properties` locally).
  * **DSS (Dynamic Status Store):** Real-time state (`etcd`) with atomic compare-and-swap (`dss.putSwap`) for **shared LPAR slot locking** ([`ZosProvisionedImageImpl.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos.manager/src/main/java/dev/galasa/zos/internal/ZosProvisionedImageImpl.java)).
  * **RAS (Result Archive Store):** Run logs, artifacts, and 3270 terminal snapshots (CouchDB in Ecosystem; `.galasa/ras/` locally).
  * **Resource Management Service:** Sweeps stale/aborted runs via `IResourceManagementProvider.runOnce()` so crashed tests never leak LPAR slots, datasets, or K8s namespaces ([Resource Cleanup](https://galasa.dev/docs/writing-own-tests/running-resource-cleanup-locally/)).

### 3.2 Deep Dive: Galasa's `dev.galasa.zos3270` Manager
Verified from `galasa-dev/galasa` source (`modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager`):
* **Pure Java RFC 2355 TN3270E Client (Zero `s3270` Binary):** [`Network.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/comms/Network.java) + [`NetworkThread.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/comms/NetworkThread.java) handle TCP/SSL sockets, Telnet `START_TLS` (`0x2E`), `IBM-DYNAMIC`/`IBM-3278-2`, LU `CONNECT`, `BIND_IMAGE`/`SYSREQ`, `IAC EOR` (`0xFF 0xEF`) framing, and SSCP-LU unformatted screens.
* **Fluent Interface & Buffer Model:**
  * [`ITerminal.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/ITerminal.java) (`waitForKeyboard`/`wfk`, `waitForTextInField(ok[], error[], timeoutMs)`, `positionCursorToFieldContaining`, `type`, `eraseEof`, `enter`/`clear`/`pf1..pf24`/`pa1..pa3`, `retrieveFieldTextAfterFieldWithString`, `verifyTextInField`).
  * [`Screen.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Screen.java) + [`Field.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Field.java): Parses `Write`/`EraseWrite`/`EraseWriteAlternate`/`WSF`, WCC, `SF`/`SFE`/`SBA`/`IC`/`RA`/`EUA`, wrap-around fields, EBCDIC codepages (`Cp037`), and MDT tracking.
* **Keyboard Lock & Multi-Condition Wait:** Uses a fair binary `Semaphore keyboardLock = new Semaphore(1, true)` locked on `Screen.aid(...)` and unlocked **only** on `WriteControlCharacter.isKeyboardReset()`. `waitForTextInField(ok[], error[], timeoutMs)` uses [`ScreenUpdateTextListener.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/terminal/ScreenUpdateTextListener.java) to check the screen atomically and wake on `IScreenUpdateListener` events—returning immediately on `ok` or failing fast with `ErrorTextFoundException` on `error`.
* **Visual Snapshots & Secret Masking:** [`Zos3270TerminalImpl.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Zos3270TerminalImpl.java) scrubs secrets via `IConfidentialTextService`, writes batched gzipped `TerminalImage` JSON files (`terminalId-00001.gz`), and delegates PNG rendering to Go CLI [`imageRenderer.go`](https://github.com/galasa-dev/galasa/blob/main/modules/cli/pkg/images/imageRenderer.go) and live `<canvas>` rendering to WebUI [`screenshotRenderer.ts`](https://github.com/galasa-dev/webui/blob/main/galasa-ui/src/utils/3270/screenshotRenderer.ts) (no SVG).

### 3.3 Other Galasa Managers & SimBank (`galasa-dev/simplatform`)
* **Other Managers:** `dev.galasa.zos.manager`, `zosmf` & `zosrseapi` (batch JCL, PS/PDS/VSAM/USS files, console), `zostsocommand.ssh`, `zosunixcommand.ssh`, `zosprogram`, `cicsts` (`CECI`, `CEDA`, `CEMT`, Bundle/JVM deployment), `imstm`, `db2`, `mq`, `selenium`, `http`, `docker`, `kubernetes`.
* **SimBank (`galasa-dev/simplatform`, EPL-2.0):** Single-JVM simulated mainframe banking system ([`Simplatform.java`](https://github.com/galasa-dev/simplatform/blob/main/galasa-simplatform-application/galasa-simplatform-3270/src/main/java/dev/galasa/simplatform/main/Simplatform.java)) exposing **5 endpoints**:
  1. **TN3270E Server (Port `2023`)** — `SessionManagerLogon` (`IBMUSER`/`SYS1`) → `SessionManagerMenu` (`PF1` `BANKTEST`) → `CICSGoodMorning` → `CICSClearScreen` (`bank`) → `BankMainMenu` → `AccountScreen` (`PF1`) / `TransferScreen` (`PF4`). *(Note: strictly requires RFC 2355 `IAC DO/WILL TN3270E` negotiation!)*
  2. **SOAP Web Service (Port `2080`)** — `POST /updateAccount`.
  3. **Simulated z/OSMF REST API (Port `2040`)** — `SIMBANK.jcl` batch job simulation.
  4. **Apache Derby SQL (Port `2027`)** — seeded accounts `123456789` / `987654321`.
  5. **Web UI Container (Port `8080`)** — `http://localhost:8080/galasa-simplatform-webapp/index.html`.

### 3.4 Galasa vs. Optics Framework
* **Where Galasa is stronger:** Multi-tenant shared LPAR concurrency (`etcd` DSS atomic slot locking, `@DoNotRunInParallel`, stale-run cleanup); deep z/OSMF/CICS/CECI/CEDA/CEMT/Db2/MQ middleware coverage; native Java 3270 protocol control.
* **Where Optics is stronger:** Tiny Python `pip`/`poetry` footprint (no Java/OSGi/OBR/etcd/CouchDB/Go stack); broader client surface (**Android, iOS, Smart TV, Desktop, BLE HID, Camera/OCR, Web**); low-code CSV/YAML/Robot authoring; `optics live` REPL + NL mode; `optics mcp` FastMCP agent interface; 4-layer fallback (`${var}` → Strategy → Driver → LLM self-heal); `PopupGuard`; `error_definitions.csv`.
* **5 Galasa patterns Optics should adopt (rather than embedding OSGi/Java):**
  1. Pure-language TN3270E transport (`IBM/tnz`) instead of external `s3270` subprocesses.
  2. Structured `Screen`/`Field` model projected into XML `get_page_source()`.
  3. Synthetic green-screen PNG rendering (`capture()`) so OCR, template match, self-heal, MCP vision, and failure reports work out of the box.
  4. WCC keyboard-lock + multi-frame settle synchronization (and optional multi-condition ok/error wait).
  5. Hardware non-display (`0x0C`) field secret masking before any XML/PNG/log serialization.

---

## 4. Python Libraries, Licenses & Zero-Mainframe CI Targets

### 4.1 Python TN3270 / TN5250 & z/OSMF Libraries (Verified)
| Package | Repo / PyPI | License | Latest Version (Date) | Python 3.12 Status | Architecture & Verdict |
|---|---|---|---|---|---|
| **`tnz`** (`IBM/tnz`) | https://github.com/IBM/tnz \| https://pypi.org/project/tnz/ | **Apache-2.0** | `0.6.8` (2026-10-05) | **CI-verified 3.10–3.13** | Pure Python (`asyncio`), zero mandatory deps, TN3270/TN3270E, TLS/`START_TLS`, LU names, `plane_fa`/`plane_dc`/`plane_fg`/`plane_bg`/`plane_eh`, `fields()`, `pwait`/`wait()`, `Ati`, `py3270` shim. **Best Phase 1 choice.** |
| **`ebcdic`** | https://pypi.org/project/ebcdic/ | **BSD-2-Clause** | `2.0.1` | **3.9–3.14** | Optional `[full]` extra for `tnz` adding extended IBM codepages. |
| **`x3270` / `s3270` / `ws3270`** | https://github.com/pmattes/x3270 \| https://x3270.miraheze.org/ | **BSD-3-Clause** | `4.5ga6` (2026-07-27) | C binary (`brew`/`apt`/Win) | Mature C emulator; JSON `-scriptport` & `-httpd` REST/JSON API, `ReadBuffer(Unicode)`, `Snap`, `Wait(Unlock\|Output\|StringAt)`. Great optional fallback transport if exotic dialects ever need it. |
| **`robotframework-mainframe3270`** | https://github.com/MarketSquare/Robot-Framework-Mainframe-3270-Library | **MIT** | `4.4` (2026-10-16) | **CI-verified 3.12** | Robot library wrapping `s3270`/`x3270`/`wc3270` binaries + `html2image`. Good reference for keyword UX. |
| **`py3270`** | https://github.com/py3270/py3270 | **BSD-3-Clause** | `0.3.5` (2018-10-23) | Stale (≤3.7) | Unmaintained on PyPI; superseded by `tnz.py3270` shim or direct `s3270`. |
| **`tn3270lib`** | https://github.com/zedsec390/tn3270lib | **GPL-3.0-or-later** | `0.3.0` (2026-09-17) | `>=3.8` (3.8–3.13) | Pure-Python test client, **copyleft GPL-3.0** — incompatible with Optics' Apache-2.0. Avoid. |
| **`p3270` / `p5250`** | `mstiri/p3270` / `simonfaltum/p5250` | **GPL-3.0** | `0.1.6` / `0.1.0` | No 3.12 classifier | `s3270` wrappers (`p5250` uses IBM i 3270 bridge, not native 5250) + **GPL-3.0**. Avoid. |
| **`pytn3270`** | https://github.com/lowobservable/pytn3270 | **ISC** | `0.16.0` (2025-09-06) | Python 3 | Alpha data-stream parser (`telnetlib3`); lacks full TN3270E/automation maturity. |
| **Native Python TN5250** | — | — | — | **Ecosystem gap** | `py5250` & `tn5250` return 404 on PyPI; no mature permissive pure-Python TN5250 library exists yet. |
| **`zowe-python-sdk-bundle`** | https://github.com/zowe/zowe-client-python-sdk \| https://pypi.org/project/zowe-python-sdk-bundle/ | **EPL-2.0** | `1.0.0.dev27` (2026-11-10) | **CI-verified 3.11–3.15** | Official Python SDK for z/OSMF REST (`Jobs`, `Files`, `Tso`, `Console`, `Workflows`). Pre-release distribution + EPL-2.0 (keep as optional extra if ever added). |

> **Critical Verified `IBM/tnz` Pitfalls:**
> 1. Raw `tnz.tnz.Tnz()` defaults `use_tn3270e = False` (unlike `zti`/`ati`), whereas Galasa SimBank and modern z/OS TN3270E pools require RFC 2355 TN3270E. Our adapter explicitly sets `use_tn3270e = True` by default (configurable in `capabilities`).
> 2. `Tnz.__init__` defaults `client.encoding` to `cp1047` when `ebcdic` is installed, so `TnzTransport` explicitly sets `client.encoding = spec.codepage` (default `cp037`).
> 3. `Tnz.connect()`, `wait()`, and `shutdown()` are synchronous wrappers calling `asyncio.get_event_loop().run_until_complete(...)`, so `TnzTransport` hosts `tnz` on a dedicated single-worker `ThreadPoolExecutor` with a private `asyncio.new_event_loop()`.

### 4.2 Local CI Test Targets (Zero IBM Z Required)
1. **In-Process Python RFC 2355 TN3270E Wire Mock Server (~150–250 LOC `asyncio`):** Speaks real Telnet/TN3270E option negotiation, binary `Erase/Write` + `WCC` + `SF`/`SFE`/`SBA`/`IC`, split-frame async transitions, non-display fields, and self-signed TLS on `127.0.0.1:0`. Runs full `run_project` + `mcp_server` tests in **< 2 seconds** in PR CI.
2. **Galasa SimPlatform / SimBank** (`galasa-dev/simplatform`, EPL-2.0): Local JVM/Docker target exposing TN3270E (`:2023`), SOAP (`:2080`), mock z/OSMF (`:2040`), Derby (`:2027`), and Web UI (`:8080`) — ideal for nightly/Docker hybrid E2E verification.
3. **`racingmars/go3270`** (https://github.com/racingmars/go3270, **MIT**): Fast Go library for building stateful mock TN3270 server binaries.
4. **`x3270 playback`** (https://x3270.miraheze.org/wiki/playback, **BSD-3-Clause**): Deterministic bidirectional (`-b`) trace replay server.
5. **SDL-Hercules Hyperion + MVS 3.8j TK5** (https://github.com/SDL-Hercules-390/hyperion, QPL-1.0; TK5 public domain): Full emulated TSO/JES2/JCL/COBOL mainframe (~30–60s IPL boot; no modern CICS TS or z/OSMF).
6. **Enterprise Commercial Sandboxes:** IBM ZD&T, IBM Wazi Sandbox / Wazi as a Service, IBM Z Trial.

---

## 5. Optics Framework Codebase Fit & Architectural Constraints

Inspected directly in `optics_framework/` and `scripts/check_layers.py`:
1. **Strict Layer DAG (`scripts/check_layers.py:13-45`):** `drivers` (Layer 6: `engines.drivers.*`, `common.driver_interface`, `common.popup_screen`) sits **below** `locator pipeline` (Layer 7: `common.strategies`, `engines.elementsources.*`). Therefore `engines/elementsources/*` may import `engines/drivers/*`, **never the reverse**. All shared 3270 buffer/field/XML/PNG logic must live in `engines/drivers/`.
2. **Factory & MCP Auto-Discovery (`common/factories.py:38`, `helper/mcp_server.py:85-97`):** Driver config key = module filename (`tn3270` → `engines/drivers/tn3270.py`). `ElementSourceFactory.available_sources("tn3270")` scans `engines/elementsources/` for `tn3270_*.py` and injects `driver=` when `REQUIRED_DRIVER_TYPE == "tn3270"`. Helper modules must live in `engines/drivers/`, **not** `engines/elementsources/`, or `available_sources` would list them as element sources.
3. **`ScreenshotStrategy` Black-Screen Guard (`common/strategies.py:723`, `common/utils.py:730`):** `is_black_screen()` raises `E0303` if `np.mean(gray) < 1.0`. A pure `#000000` terminal background crashes on cleared (`CLEAR` / `CICS` blank) screens! Using a dark CRT charcoal `#101410` prevents false `E0303`s.
4. **`screen_snapshot._is_web()` Trap (`common/screen_snapshot.py:185`):** Lowercase `cls` without a leading `/` on `loc` is classified as `web=True`, causing `screen_snapshot` to emit invalid `css=#r06c22` selectors. Using PascalCase `cls` (`FieldInput`, `SecretField`, `PFKey`, `FieldText`) and raw `//...` `loc` keeps `web=False` so valid XML XPaths (`//*[@id="r06c22"]`) are generated.
5. **Financial Non-Retry Safety (`api/action_keyword.py:583`, `common/error.py:204`):** `E02xx`/`X0201` advance fallback levels 1–4, whereas `E0405` re-raises immediately without retry or self-heal. Protected-field writes or host error states must raise `E0405` (or `E0403` for invalid params), **never** `E0201`, to avoid double-submitting transfers!
6. **Non-HTML `error_detection.extract_visible_text()` (`common/error_detection.py:38-80`):** Parses XML via `ElementTree` and extracts `text`, `content-desc`, `label`, `value`, `hint`, `name`. Emitting `<field text="..." .../>` with hidden non-display fields blanked (`text=""`) makes `error_definitions.csv` work automatically with zero edits.
7. **Unauthenticated `optics serve` / HTTP MCP (`common/expose_api.py:311`, `common/caller_policy.py`):** A remote TN3270 driver opens raw TCP/TLS sockets; without an explicit `OPTICS_TN3270_ALLOWED_HOSTS` allowlist + cert-path refusal, remote callers gain SSRF/port-scan and server-file-read primitives.

---

## 6. `/codebase-design` ("Design It Twice") — Three Competing Designs & Recommendation

Using exact `/codebase-design` terms (**module**, **interface**, **implementation**, **depth**, **seam**, **adapter**, **leverage**, **locality**) and `DEEPENING.md` dependency categories:

### Design 1: Minimal-Interface Deep Adapter
* **Thesis:** **Zero** new Optics keywords and **zero** changes to `DriverInterface`, `ElementSourceInterface`, or `StrategyFactory`. Put the entire 3270 subsystem behind two existing seams: `Tn3270(DriverInterface)` (`engines/drivers/tn3270.py`) + **one** deep `Tn3270Screen(ElementSourceInterface)` (`engines/elementsources/tn3270_screen.py`), backed by `tn3270_model.py` and `tn3270_popup.py` in Layer 6.
* **Key ideas:**
  * Passes the **deletion test**: unlike Appium/Playwright (where `find_element`, `page_source`, and `screenshot` have separate RPCs), 3270 has one ~2 KB local buffer. One `Tn3270Screen` implements `locate`, `get_page_source`, `get_interactive_elements`, `capture`, `assert_elements`, `check_elements`, and `get_bbox_for_element`, automatically filling all 6 `StrategyFactory`/`PagesourceFactory`/`ScreenshotFactory` slots via `_is_method_implemented()`.
  * Generation-keyed caching (`_generation` counter) parses XML and renders BGR PNG (`#101410` CRT charcoal, embedded bitmap font, 1:1 `get_window_size()`) at most once per screen change (<5 ms).
  * Invisible 2-phase sync (`pwait` WCC unlock + `settle_quiet_ms` quiescence) runs inside AID dispatches (`ENTER`, `PF*`, `PA*`, `CLEAR`, `go_back`, `scroll`), while local edits are instant and `ATTN`/`SYSREQ`/`RESET` bypass pre-locks.
* **Trade-offs:** Maximum leverage and minimal churn, *but* (a) multi-driver Web+Mainframe CSV/YAML suites cannot switch drivers cleanly because `InstanceFallback` is a fallback chain, not a named router; (b) `region=r,c,len` is smuggled through the element string; (c) without gating `TextDetectionStrategy`, a missed `region=` or `pos=` locator falls through to OCR on the PNG.

### Design 2: Ports & Adapters with Mainframe-Domain Fidelity
* **Thesis:** Introduce explicit internal **ports** (`TerminalTransport` with `TnzAdapter` + `S3270Adapter` + `InMemoryFakeTransport`; `ZosmfPort` with `ZoweZosmfAdapter` + `InMemoryZosmfAdapter`), a deep `TerminalEngine` module, a `"Terminal"` locator type in `StrategyFactory`, and **4 deliberate domain keywords**: `use_driver`, `wait_for_screen(ok, error, timeout)`, `submit_jcl`, and `read_dataset`.
* **Key ideas:**
  * `TN3270PageSource.locate()` returns a `TerminalFieldHandle` so `enter_text_element` performs atomic cursor-to-start + `EraseEOF` + length/numeric/protection validation in one step.
  * Classifying `field=`/`label=`/`pos=`/`row=`/`region=` as `"Terminal"` in `determine_element_type()` prevents `TextDetectionStrategy` from OCR-scanning `"field=6,25"` on failure.
  * `use_driver(target)` pins `InstanceFallback` via `test_context.active_driver` and makes `StrategyManager` filter strategies dynamically for hybrid Web+Mainframe CSV/YAML suites.
  * Strict financial-safety error mapping: `E0405` on protected writes and `wait_for_screen` error hits; `E0106` on dead sockets; `E0204` on WCC timeout.
* **Trade-offs:** Highest domain fidelity, *but* (a) 4 new keywords hit all **8 Optics keyword entry points** (`api/*`, `optics.py`, `generate.py`, `expose_api.py`, `mcp_server.py`, `list_keyword.py`); (b) shipping both `TnzAdapter` and `S3270Adapter` up front adds maintenance before `s3270` is proven necessary; (c) `zowe-python-sdk-bundle` brings **EPL-2.0** licensing and pre-release (`1.0.0.dev27`) coupling.

### Design 3: Caller-Ergonomics, AI/MCP & Hybrid-First
* **Thesis:** Optimize for enterprise QA teams and AI agents (`optics mcp`, `optics live`, `AISelfHealHandler`). Keep `config.yaml` minimal (`optics setup --install mainframe`, `optics init --template mainframe`), pair labels spatially to input/value fields, extract `PF1=Account` legends as clickable `PFKey` rows in `observe`, generalize `PopupAction.type = "key"` across all drivers, harden `expose_api.py` SSRF with `OPTICS_TN3270_ALLOWED_HOSTS` + connect-time DNS IP pinning, and handle z/OSMF REST using Optics' existing `Invoke Api` (`text/plain` JCL body + `Authorization` redaction) plus `Use Driver`.
* **Trade-offs:** Best out-of-the-box ergonomics and MCP token efficiency (`vision="auto"` stays text-only on labeled screens), *but* (a) heuristic above-row label pairing can mis-pair dense multi-column BMS tables unless `strict_element_match: true` or `id:rRRcCC` fallbacks are used; (b) mandatory `settle_quiet_ms` adds ~200 ms per AID keystroke; (c) `strict_overflow: true` breaks rare CICS screens that rely on auto-skip across split date fields unless opted out.

### Prose Comparison: Depth, Locality, and Seam Placement
* **Depth & Leverage:** **Design 1** achieves the highest leverage per unit of interface by putting 100% of 3270 semantics behind `DriverInterface` and `ElementSourceInterface`—every existing Optics surface (CSV/YAML, SDK, Robot, `optics serve`, `optics live`, `optics mcp`, `AISelfHealHandler`, `PopupGuard`, `error_detection`) works immediately with zero new keywords. **Design 3** matches that depth for single-channel runs while adding targeted ergonomic depth (`PFKey` legend rows, `PopupAction.type="key"`, SSRF guard, `Invoke Api` `text/plain` support). **Design 2** trades interface minimalism for explicit domain control (`wait_for_screen`, `submit_jcl`, `read_dataset`), which multiplies surface area across 8 entry points.
* **Locality:** All three designs place the pure 3270 screen/field/XML/PNG engine in Layer 6 (`engines/drivers/`), ensuring bugs in EBCDIC decoding, password redaction, or caption pairing are fixed in one place rather than spread across `ElementSource`s or tests.
* **Seam Placement & Deletion Test:**
  * Splitting `tn3270_page_source` + `tn3270_screenshot` (Design 3) vs. **one** `tn3270_screen` (Design 1): Design 1 wins the deletion test—both read the exact same in-memory `Screen3270` buffer, so splitting them forces two config entries where one deep adapter suffices.
  * Internal `_Transport` seam: Justified under *"two adapters means a real one"* by `TnzTransport` (`IBM/tnz`) + `FakeTn3270Transport` (unit tests without network/tnz). Adding `S3270Adapter` (Design 2) or a separate `ZosmfPort` (Design 2) before a second production adapter is needed is premature.

---

### Opinionated Hybrid Recommendation (Phased Implementation Plan)

Combine **Design 1's minimal external seam**, **Design 2's financial-safety error semantics & OCR guard**, and **Design 3's AI/MCP ergonomics, remote security hardening, and `Invoke Api` z/OSMF reuse**:

#### Phase 1 — Core TN3270E Vertical Slice (Zero New Keywords, Ship First)
1. **External Seams (2 classes, 1 config driver + 1 config element source):**
   * `optics_framework/engines/drivers/tn3270.py` (`Tn3270(DriverInterface)`, `NAME = "tn3270"`).
   * `optics_framework/engines/elementsources/tn3270_screen.py` (`Tn3270Screen(EncodedScreenshotSource)`, `REQUIRED_DRIVER_TYPE = "tn3270"`). Auto-discovered by `ElementSourceFactory.available_sources("tn3270")` and `mcp_server._default_sources_for_driver("tn3270")`.
2. **Deep Internal Modules (Layer 6 `drivers`):**
   * `tn3270_model.py`: Immutable `Screen3270` + `Field3270` handle, wrap-around & unformatted screen support, non-display `(fa & 0x0C) == 0x0C` redaction at parse time, spatial caption→field pairing (`label=`, `field=`, `value=`, `pos=`, `region=`, `key=`), bottom/top PF-key legend parser (`PFKey` handles), canonical `<screen>` XML, PascalCase `cls` (`FieldInput`, `SecretField`, `PFKey`, `FieldText`) + raw `//...` `loc` for `screen_snapshot`, and `#101410` CRT charcoal NumPy/OpenCV bitmap PNG renderer (1:1 `get_window_size()`, avoids `is_black_screen()` `E0303`).
   * `tn3270_transport.py`: Private `_Transport` protocol with **`TnzTransport`** (`IBM/tnz >= 0.6.8`, Apache-2.0, explicitly setting `use_tn3270e=True` and `client.encoding = spec.codepage` by default, hosted on a dedicated single-worker `ThreadPoolExecutor` with a private `asyncio.new_event_loop()`, 2-phase WCC unlock + `settle_quiet_ms` debounce) and **`FakeTn3270Transport`** for deterministic unit tests.
   * `tn3270_popup.py`: `Tn3270PopupScreen(PopupScreen)` detecting bordered modals and `MORE...`/`HOLDING`/`***` status pauses.
3. **Domain Safety & Existing-Code Tweaks (Surgical, High-Value):**
   * **Prevent OCR misfires on terminal locators:** Ensure `StrategyManager` / `TextDetectionStrategy` skips OCR on structured 3270 prefixes (`field=`, `label=`, `pos=`, `region=`, `value=`, `key=`) for `tn3270_screen` sessions (while honoring explicit `TEXT_ONLY:...`).
   * **Financial non-retry & error semantics:** Raise `E0405` on protected-field writes and keyboard-unlock timeouts (stops `ActionKeyword` from retrying level-1/4 self-heal on financial transactions); `E0403` on field length overflow (configurable `strict_overflow: true|false`, where `false` delegates directly to `tnz.key_data` for real hardware auto-skip across split fields) or unencodable EBCDIC text (the host validates numeric attributes); `E0106` via `is_dead_session_error`; `E0102` on connection/DNS failure.
   * **Generalize `PopupAction.type = "key"` and chained 3270 prompts** (`common/models.py`, `common/popup_guard.py`, `common/popup_screen.py`, `tn3270_popup.py`, `api/action_keyword.py`) so `MORE...`/`***` and chained 3270 prompts advance via `chained_page_id()` without breaking open-dialog rules on Appium/Web.
   * **z/OSMF REST without Zowe EPL-2.0 bloat:** Patch `FlowControl.invoke_api` (`api/flow_control.py`) to send raw UTF-8 `data=` for non-JSON string payloads (`Content-Type: text/plain`), keep JSON encoding for `application/json`, and redact sensitive headers (`Authorization`, `Cookie`, `x-api-key`) in `api_details.log` and `api_details.har`.
   * **Security (`common/caller_policy.py`, `common/expose_api.py`, `common/config_handler.py`):** Add `OPTICS_TN3270_ALLOWED_HOSTS` (port-aware default-deny when `remote_caller=True`), connect-time DNS resolution & IP pinning with TLS SNI preservation (blocks `169.254.0.0/16` metadata / DNS rebinding), strict bool parsing, refuse `ca_cert`/`client_cert`/`client_key` paths on remote calls, optional `OPTICS_TN3270_REQUIRE_TLS=1`, and add `"tn3270"` to `_DRIVER_EXPANDED`.
   * **CLI/UX (`pyproject.toml`, `helper/setup.py`, `helper/doctor.py`, `helper/project_config.py`, `helper/mcp_server.py`, `samples/mainframe/`):** Register `tn3270` + `mainframe` extras (`tnz`, optional `ebcdic`), `optics setup --install mainframe`, `optics init --template mainframe` (SimBank sample), and non-invasive `optics doctor` TCP/TLS/Telnet-IAC reachability probe.

#### Phase 2 — Unified Hybrid CSV/YAML Suites (Add When Multi-Channel Batch Runs Are Needed)
* Add **`Use Driver <name>`** on `AppManagement` + `Optics` (`common/test_context.py` `active_driver` + `InstanceFallback` pinning + dynamic `StrategyManager` filtering + scanning all open drivers in `_capture_end_of_run_artifacts`). This lets a **single** CSV/YAML suite alternate between `playwright`/`appium`, `tn3270`, and `Invoke Api` (whereas Python SDK and `optics mcp` can already drive two separate sessions today).
* Optionally evaluate **`Wait For Screen(ok, error, timeout)`** on `Verifier` if real-world CICS suites outgrow `Assert Presence` + `PopupGuard` + `error_definitions.csv`.

#### Phase 3 — On-Demand Expansion Only
* Only add an optional `zosmf` extra (`zowe-python-sdk-bundle`, EPL-2.0) if `Invoke Api` proves insufficient for multi-DD JES spool / PDS management.
* Only add `S3270Transport` if a customer mainframe uses an unsupported 3270 dialect (`tnz` handles standard Models 2–5, TLS/`START_TLS`, LU names, and `CP037`/`CP1047`/etc.).
* Only extract a shared terminal screen module (`_terminal_screen.py`) when a second terminal protocol (`tn5250`) is actually implemented.

### Recommended `config.yaml` & Suite Shape (Phase 1)
```yaml
name: simbank-mainframe
driver_sources:
  - tn3270:
      enabled: true
      url: "tn3270://localhost:2023"   # or tn3270s://zos.bank.internal:992
      capabilities:
        model: "IBM-3279-2-E"
        codepage: "cp037"
        use_tn3270e: true
        settle_quiet_ms: 150
        aid_timeout_ms: 15000
elements_sources:
  - tn3270_screen:
      enabled: true
```

### Verification Plan (`DEEPENING.md`: Replace, Don't Layer)
| Dependency | Category | Test Strategy |
|---|---|---|
| `tn3270_model.py`, `tn3270_popup.py`, `caller_policy` SSRF checks | **In-process** | Unit tests through `Tn3270Screen` / `Tn3270PopupScreen` / `validate_tn3270_endpoint` covering wrap-around fields, unformatted `CLEAR` screens (`is_black_screen() == False`), non-display masking across XML/PNG/`screen_snapshot`, `label=`/`value=`/`PFKey` parsing, and SSRF IP blocking. |
| `Tn3270` + `Tn3270Screen` sync & error contracts | **Local-substitutable / Mock** | `FakeTn3270Transport` driving full `ActionKeyword` + `Verifier` + `PopupGuard` + `error_detection`: `E0405` protected-field non-retry, `E0204` WCC timeout, `E0106` dead session, `E0403` overflow. |
| Real `TnzTransport` wire behavior + Optics runner + MCP | **Local-substitutable** | **In-process Python RFC 2355 TN3270E wire mock server** (`127.0.0.1:0`) running `run_project()` and `mcp_server` SimBank journeys in <2s in PR CI. |
| Live SimBank E2E (`samples/mainframe/`) | **Remote but owned** | Opt-in `@pytest.mark.simbank` integration suite against Galasa SimBank (`localhost:2023` + `:2040` + `:8080`). |

---

## 7. Primary Source Reference Index

### IBM Z, z/OS, 3270 & 5250 Specifications
* IBM Z Platform, z16, z17, IBM i, Unisys ClearPath: https://www.ibm.com/products/z | https://www.ibm.com/products/z16 | https://www.ibm.com/products/z17 | https://www.ibm.com/products/ibm-i | https://www.unisys.com/solutions/clearpath-forward/
* z/OS, CICS TS, IMS, Db2, IBM MQ, z/OSMF, Zowe, z/OS Connect: https://www.ibm.com/docs/en/zos | https://www.ibm.com/docs/en/cics-ts | https://www.ibm.com/docs/en/ims | https://www.ibm.com/docs/en/db2-for-zos | https://www.ibm.com/docs/en/ibm-mq | https://www.ibm.com/products/zos/management-facility | https://www.zowe.org/ | https://docs.zowe.org/ | https://www.ibm.com/docs/en/zos-connect/3.0.0
* IBM 3270 Data Stream Programmer's Reference (GA23-0059): https://archive.org/details/bitsavers_ibm3270GA2mProgrammersReferenceDec88_15821002
* 3270 Data Stream Protocol Reference (x3270 Wiki): https://x3270.miraheze.org/wiki/3270_data_stream_protocol
* TN3270 & TN3270E RFCs: https://www.rfc-editor.org/info/rfc1576/ | https://www.rfc-editor.org/rfc/rfc2355
* TN5250 & TN5250E RFCs: https://www.rfc-editor.org/info/rfc1205/ | https://www.rfc-editor.org/info/rfc2877/ | https://www.rfc-editor.org/info/rfc4777/

### Galasa (`galasa-dev/galasa` & `galasa-dev/simplatform`)
* Website, History, Architecture, Local Runs: https://galasa.dev/ | https://galasa.dev/about/history/ | https://galasa.dev/docs/ecosystem/ecosystem-architecture/ | https://galasa.dev/docs/writing-own-tests/running-test-modes/ | https://galasa.dev/docs/writing-own-tests/running-resource-cleanup-locally/ | https://galasa.dev/docs/cli-command-reference/runs-submit-local/
* Governance & License: https://github.com/galasa-dev/galasa/blob/main/LICENSE | https://openmainframeproject.org/projects/galasa/ | https://openmainframeproject.org/announcements/omp-welcomes-galasa-into-its-ecosystem/ | https://github.com/galasa-dev/TSC/blob/main/galasa-charter.md
* `dev.galasa.zos3270` & Framework Source:
  * Docs: https://galasa.dev/docs/managers/zos-managers/zos3270terminal-manager/ | https://galasa.dev/docs/using-gherkin/gherkin-step-definitions/
  * Java/Go/TS Source: [`ITerminal.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/ITerminal.java) | [`Terminal.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Terminal.java) | [`Zos3270TerminalImpl.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Zos3270TerminalImpl.java) | [`Screen.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Screen.java) | [`Field.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/spi/Field.java) | [`Network.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/comms/Network.java) | [`NetworkThread.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/comms/NetworkThread.java) | [`ScreenUpdateTextListener.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.manager/src/main/java/dev/galasa/zos3270/internal/terminal/ScreenUpdateTextListener.java) | [`TerminalImage.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos3270.common/src/main/java/dev/galasa/zos3270/common/screens/TerminalImage.java) | [`imageRenderer.go`](https://github.com/galasa-dev/galasa/blob/main/modules/cli/pkg/images/imageRenderer.go) | [`screenshotRenderer.ts`](https://github.com/galasa-dev/webui/blob/main/galasa-ui/src/utils/3270/screenshotRenderer.ts) | [`IManager.java`](https://github.com/galasa-dev/galasa/blob/main/modules/framework/galasa-parent/dev.galasa.framework/src/main/java/dev/galasa/framework/spi/IManager.java) | [`ZosProvisionedImageImpl.java`](https://github.com/galasa-dev/galasa/blob/main/modules/managers/galasa-managers-parent/galasa-managers-zos-parent/dev.galasa.zos.manager/src/main/java/dev/galasa/zos/internal/ZosProvisionedImageImpl.java)
* SimBank: https://github.com/galasa-dev/simplatform | [`Simplatform.java`](https://github.com/galasa-dev/simplatform/blob/main/galasa-simplatform-application/galasa-simplatform-3270/src/main/java/dev/galasa/simplatform/main/Simplatform.java) | https://galasa.dev/docs/running-simbank-tests/ | https://galasa.dev/docs/running-simbank-tests/simbank-cli/

### Python Libraries, Emulators & Industry Tools
* `IBM/tnz`: https://github.com/IBM/tnz | https://ibm.github.io/tnz/ | https://pypi.org/project/tnz/ | https://pypi.org/project/ebcdic/
* `x3270` / `s3270` / `playback`: https://github.com/pmattes/x3270 | https://x3270.miraheze.org/wiki/s3270_protocol | https://x3270.miraheze.org/wiki/ReadBuffer()_action | https://x3270.miraheze.org/wiki/Snap()_action | https://x3270.miraheze.org/wiki/Wait()_action | https://x3270.miraheze.org/wiki/HTTP_server | https://x3270.miraheze.org/wiki/playback | https://formulae.brew.sh/formula/x3270
* Robot Framework & Other Python Packages: https://github.com/MarketSquare/Robot-Framework-Mainframe-3270-Library | https://pypi.org/project/py3270/ | https://pypi.org/project/p3270/ | https://pypi.org/project/tn3270lib/ | https://pypi.org/project/pytn3270/ | https://pypi.org/project/p5250/
* Zowe Python SDK: https://github.com/zowe/zowe-client-python-sdk | https://pypi.org/project/zowe-python-sdk-bundle/ | https://docs.zowe.org/stable/user-guide/sdks-using
* Mock Servers & Emulators: https://github.com/racingmars/go3270 | https://github.com/SDL-Hercules-390/hyperion | https://www.prince-webdesign.nl/tk5
* Industry Tools: https://docs.tricentis.com/tosca-2026.1/en-us/content/engines_3.0/host/host_engine.htm | https://admhelp.microfocus.com/uft/ | https://docs.uipath.com/activities/other/latest/ui-automation/terminal-session | https://help.hcl-software.com/zie/index.html
