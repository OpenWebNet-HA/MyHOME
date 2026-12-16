# Installation Guide

This guide covers installing and updating the **MyHOME** integration in Home Assistant.

---

## Prerequisites

- **Home Assistant**: Home Assistant Core 2026.8 or newer.
- **Python Runtime**: Python 3.14+ (or official Home Assistant OS / Container).
- **Physical Gateway**: An OpenWebNet IP gateway (F454, F455, F459, F461, MyHomeServer1, 3488, MH200, MH200N, MH201, MH202, H4890/AM4890, H/L4684, F452/F453/F453AV) connected via local Ethernet, or a USB/serial OpenZigBee coordinator dongle (`BTicino 3578` / `Legrand 088328`) connected locally or via a serial-to-IP bridge.

> [!WARNING]
> **BTicino F460 is NOT supported over LAN**: The **F460** is exclusively for the Legrand/BTicino **Home + Control** app and blocks remote LAN OpenWebNet subsystems (`BlockWho`, confirmed live on firmware `2.0.18`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). Use a **BTicino F461** (third-party OpenWebNet server — note that F460 and F461 cannot coexist on the same installation per BTicino `ST-00002702`) or another supported gateway listed in [Hardware Compatibility](hardware-compatibility.md).

---

## Option 1: Home Assistant Marketplace / HACS (Recommended for Stable Releases)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=OpenWebNet-HA&repository=MyHOME&category=integration)

From **Home Assistant 2026.11** on, HACS is integrated directly into Home Assistant Core as the **Home Assistant Marketplace** (**Settings → Marketplace**); existing HACS installations and custom repositories migrate automatically on upgrade. On earlier versions (**Home Assistant 2026.8 – 2026.10**), the same steps apply in **[HACS](https://hacs.xyz)** — and the one-click badge above also works with HACS via My Home Assistant's `hacs_repository` legacy redirect fallback.

- **Home Assistant 2026.11+ (Marketplace):**
    1. Click the **Open Marketplace repository on My Home Assistant** badge above to jump directly to the **MyHOME** repository page in your instance *(accept the community content warning if opening Marketplace for the first time, and confirm adding the custom repository if prompted)*, **or** open **Settings → Marketplace** manually.
    2. *(Manual path only)* Search for **MyHOME** in the catalog and select it to open its page — or, if adding before catalog publication, select **Add from link** in the upper-right corner, enter `https://github.com/OpenWebNet-HA/MyHOME`, select **Add** *(if prompted for **Type**, select **Integration** and select **Add** again)*, and open **MyHOME**.
    3. On the **MyHOME** repository page, select **Install** *(to pick a specific release, open `⋮` → **Install another version**)*.
    4. Restart Home Assistant when prompted.
- **Home Assistant 2026.8 – 2026.10 (HACS):**
    1. Click the **Open Marketplace repository on My Home Assistant** badge above to jump directly to `OpenWebNet-HA/MyHOME` in HACS *(via My Home Assistant's `hacs_repository` legacy redirect fallback)*, **or** open **HACS** manually.
    2. *(Manual path only)* Search for **MyHOME** and open it, or click the three dots (`⋮`) in the top right → **Custom repositories**, add `https://github.com/OpenWebNet-HA/MyHOME` with category **Integration**, and open **MyHOME**.
    3. On the **MyHOME** repository page, select the desired release version and click **Download**.
    4. Restart Home Assistant when prompted.

> [!NOTE]
> **Installing `2.1.0bX` Pre-Releases Prior to Stable `v2.1.0`:**
> Pre-release `2.1.0bX` builds published ahead of stable `v2.1.0` on `master` can be installed by selecting the pre-release tag in Marketplace (`⋮ → Install another version`) / HACS (with **Show beta versions** enabled), or directly via **Option 2 (Terminal & SSH or Manual Archive)** below.

---

## Option 2: Terminal & SSH or Manual ZIP Archive

### ⚡ 1-Click Terminal Command (Home Assistant Terminal & SSH)

If you have the **Terminal & SSH** add-on installed (or connect via SSH), paste this command directly into your terminal:

```bash
# Set target release version (check https://github.com/OpenWebNet-HA/MyHOME/releases)
TAG="2.1.0b1"

# Download, extract cleanly, verify, and restart Home Assistant
mkdir -p /config/custom_components && cd /config/custom_components && \
wget -O myhome.zip "https://github.com/OpenWebNet-HA/MyHOME/releases/download/${TAG}/myhome.zip" && \
rm -rf myhome && \
unzip -q myhome.zip -d myhome && \
rm myhome.zip && \
grep '"version"' myhome/manifest.json && \
ha core restart
```

> [!NOTE]
> `TAG="2.1.0b1"` applies once the `2.1.0b1` pre-release tag is published on [GitHub Releases](https://github.com/OpenWebNet-HA/MyHOME/releases) (at which point it can also be installed via Marketplace or HACS with pre-releases enabled). Until `2.1.0b1` is published, set `TAG` to the latest published release tag (for example `TAG="2.0.4"`).

---

### 📁 Manual Download via Samba / Studio Code Server

1. Download the `myhome.zip` archive from [GitHub Releases](https://github.com/OpenWebNet-HA/MyHOME/releases).
2. Connect to your Home Assistant host using **SSH**, **Samba share**, or the **Studio Code Server** add-on.
3. Open the Home Assistant configuration folder (the directory containing `configuration.yaml`).
4. Ensure the `custom_components/` folder exists, and extract the archive so that files are placed at:
   ```text
   /config/custom_components/myhome/__init__.py
   /config/custom_components/myhome/manifest.json
   /config/custom_components/myhome/config_flow.py
   ...
   ```

> [!CAUTION]
> **Folder Structure Warning**:
> Always ensure integration files reside in `/config/custom_components/myhome/`. Never extract files directly into `/config/custom_components/` root, and never retain backup directories inside `custom_components/` (e.g. `custom_components/myhome.backup` or `custom_components/myhome_old/`). Home Assistant scans every subdirectory under `custom_components/`, so stray backup folders inside `custom_components/` can prevent custom integrations from loading. Keep any safety backups outside (e.g. `/config/myhome_backup/`).

5. Restart Home Assistant (**Settings → System → Restart**).

---

## Next Steps

Once Home Assistant has restarted:

1. Proceed to [Gateways & Connection Setup](../configuration/gateways.md) to add your gateway via Config Flow.
2. If you are upgrading from an existing v0.9.4 installation, review the [Upgrade from 0.9.4 Guide](../migration/upgrade-from-094.md).
3. For uninstallation or clean removal, see the [Removal Guide](removal.md).
