# Installation Guide

This guide covers installing and updating the **MyHOME** integration in Home Assistant.

---

## Prerequisites

- **Home Assistant**: Home Assistant Core 2026.8 or newer.
- **Python Runtime**: Python 3.14+ (or official Home Assistant OS / Container).
- **Physical Gateway**: An OpenWebNet IP gateway (F454, F455, F459, F461, MyHomeServer1, 3488, MH200, MH200N, MH201, MH202, H4890/AM4890, H/L4684, F452/F453/F453AV) connected via local Ethernet, or a USB/serial OpenZigBee coordinator dongle (`BTicino 3578` / `Legrand 088328`) connected locally or via a serial-to-IP bridge.

> [!WARNING]
> **BTicino F460 is NOT supported over LAN**: The **F460** is exclusively for the Legrand/BTicino **Home + Control** app and blocks remote LAN OpenWebNet subsystems (`BlockWho`, confirmed live on firmware `2.0.18`, [#1080](https://github.com/OpenWebNet-HA/MyHOME/issues/1080)). Use a **BTicino F461** (third-party OpenWebNet server — note that F460 and F461 cannot coexist on the same installation per BTicino `ST-00002702`) or another supported gateway listed in [Hardware Compatibility](hardware-compatibility.md).

> [!TIP]
> **Keeping the F460 with Home Assistant**: If your installation already includes a coexisting SCS OpenWebNet gateway — such as a **HOMETOUCH `3488`** (Legrand `067259`), `F454`, `F455`, `F459`, or `MH202` — you can use that gateway for Home Assistant on port `20000` while leaving the **F460** in place for the official **Home + Control** app. Configure MyHOME with that gateway's IP address and its own OpenWebNet password — see [Keeping the F460 with Home Assistant](hardware-compatibility.md#keeping-the-f460-with-home-assistant).

---

## Option 1: Home Assistant Marketplace / HACS (Recommended for Stable Releases)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=OpenWebNet-HA&repository=MyHOME&category=integration)

From **Home Assistant 2026.11** on, HACS is integrated directly into Home Assistant Core as the **Home Assistant Marketplace** (**Settings → Marketplace**); existing HACS installations and custom repositories migrate automatically on upgrade. On earlier versions (**Home Assistant 2026.8 – 2026.10**), the same steps apply in **[HACS](https://hacs.xyz)** — and the one-click badge above also works with HACS via My Home Assistant's `hacs_repository` legacy redirect fallback. **MyHOME** is listed in the official default catalog (`hacs/default`, accepted in [`hacs/default#15020`](https://github.com/hacs/default/pull/15020)), so no custom repository URL is required.

- **Home Assistant 2026.11+ (Marketplace):**
    1. Click the **Open Marketplace repository on My Home Assistant** badge above to jump directly to the **MyHOME** repository page in your instance *(accept the community content warning if opening Marketplace for the first time)*, **or** open **Settings → Marketplace** manually.
    2. *(Manual path only)* Search for **MyHOME** in the catalog and select it to open its page.
    3. On the **MyHOME** repository page, select **Install** *(to pick a specific release, open `⋮` → **Install another version**)*.
    4. Restart Home Assistant when prompted.
- **Home Assistant 2026.8 – 2026.10 (HACS):**
    1. Click the **Open Marketplace repository on My Home Assistant** badge above to jump directly to `OpenWebNet-HA/MyHOME` in HACS *(via My Home Assistant's `hacs_repository` legacy redirect fallback)*, **or** open **HACS** manually.
    2. *(Manual path only)* Search for **MyHOME** and open it.
    3. On the **MyHOME** repository page, select the desired release version and click **Download**.
    4. Restart Home Assistant when prompted.

---

## Migrating Safely to Marketplace (Without Losing Configuration)

> [!CAUTION]
> **Never delete your MyHOME integration entry under *Settings → Devices & services*, and never click *Delete and uninstall* in Marketplace!**
> Deleting the integration entry — or choosing **Delete and uninstall** in Marketplace's *"still set up"* dialog — wipes all configured gateways, devices, entities, cover calibrations, and entity history.

### From a Manual ZIP Install (e.g. `2.0.0`, `2.1.x`) to Marketplace (`2026.11+`)

You do **not** need to update manually first, delete `/config/custom_components/myhome/`, or restart Home Assistant with the integration folder missing:

1. Create a full Home Assistant backup (**Settings → System → Backups**).
2. Keep your existing **MyHOME** integration entry untouched under **Settings → Devices & services**.
3. Open **Settings → Marketplace**, search for **MyHOME** (`OpenWebNet-HA/MyHOME`) — or click the one-click badge in **Option 1** above — and select **Install**.
    - Because an untracked manual ZIP folder is not owned by another Marketplace repository, Marketplace automatically backs up `/config/custom_components/myhome/`, extracts the latest release cleanly in place, registers `OpenWebNet-HA/MyHOME`, and creates its `update` entity.
4. Restart Home Assistant (**Settings → System → Restart**). All configured gateways, devices, entities, cover calibrations, and history stay intact.

#### Verifying Automatic Future Marketplace Updates

After restarting, confirm future updates will flow automatically:

- **Marketplace status:** Open **Settings → Marketplace → MyHOME** (`OpenWebNet-HA/MyHOME`) and verify it shows as **Installed**.
- **Update entity:** Open **Settings → Devices & services → Marketplace** and verify the **MyHOME** service has an active `update` entity (new releases appear automatically under **Settings → System → Updates**; to also receive beta releases, select **Settings → Marketplace → MyHOME → `⋮` → Include pre-releases**, or enable and turn on the **Pre-release** switch entity on that Marketplace device, which starts disabled by default on stable installs).
- **No leftover custom repository URLs:** Open **Settings → Marketplace → `⋮` → Custom repositories** and remove any old custom `MyHOME` or fork link if present.

> [!TIP]
> Once Marketplace manages **MyHOME**, install future updates through **Settings → System → Updates** or **Settings → Marketplace** (and switch versions via **MyHOME → `⋮` → Install another version**). Avoid manually overwriting `/config/custom_components/myhome/` on top of a Marketplace-managed install unless temporarily testing a specific build, because Marketplace only updates its tracked `installed_version` when installs run through Marketplace.

### From a Personal Fork (e.g. `GreenGrassBlueOcean/MyHOME` or `anotherjulien/MyHOME`)

- **Home Assistant `2026.11+` (Marketplace):**
    - If the fork was only added as a custom link *(not installed)*, open **Settings → Marketplace → `⋮` → Custom repositories**, remove the fork link, and install **`OpenWebNet-HA/MyHOME`** from the default catalog.
    - If the fork is already marked **Installed** in Marketplace, Marketplace locks `/config/custom_components/myhome/` to that fork and blocks uninstalling while gateway entries exist. **Do not** click **Delete and uninstall** — update `/config/custom_components/myhome/` in place using **Option 2** below instead.
- **Home Assistant `2026.8 – 2026.10` (HACS):**
    1. Open the fork in **HACS** → `⋮` → **Remove**, and select **Ignore** on the *"configured"* warning (removes files on disk only, leaving your integration entry untouched).
    2. Open **HACS → `⋮` → Custom repositories** and delete the old fork URL.
    3. Immediately download **`OpenWebNet-HA/MyHOME`** in HACS **before** restarting Home Assistant.
    4. Restart Home Assistant (**Settings → System → Restart**).

---

## Option 2: Terminal & SSH or Manual ZIP Archive

For any published release tag `<VERSION>` listed on [GitHub Releases](https://github.com/OpenWebNet-HA/MyHOME/releases) (**without** a leading `v` — for example `2.1.1`, `2.0.4`, or `2.1.0b1`), the direct archive URL follows the general formula:

```text
https://github.com/OpenWebNet-HA/MyHOME/releases/download/<VERSION>/myhome.zip
```

### ⚡ 1-Click Terminal Command (Home Assistant Terminal & SSH)

If you have the **Terminal & SSH** add-on installed (or connect via SSH), paste this command directly into your terminal:

```bash
# Replace with any release tag from https://github.com/OpenWebNet-HA/MyHOME/releases
# (no leading "v", e.g. 2.1.1, 2.0.4, or 2.1.0b1)
TAG="2.1.3"

# Download, verify archive, extract cleanly, verify version, and restart Home Assistant
mkdir -p /config/custom_components && cd /config/custom_components && \
wget -O myhome.zip "https://github.com/OpenWebNet-HA/MyHOME/releases/download/${TAG}/myhome.zip" && \
unzip -tq myhome.zip && \
rm -rf myhome && \
unzip -q myhome.zip -d myhome && \
rm -f myhome.zip && \
grep '"version"' myhome/manifest.json && \
ha core restart
```

> [!NOTE]
> - Replace `TAG="2.1.3"` with any other published release tag from [GitHub Releases](https://github.com/OpenWebNet-HA/MyHOME/releases) **without** a leading `v` (for example `2.1.1`, `2.0.4`, or `2.1.0b1`) to install, pin, or roll back to a specific version.
> - On **Home Assistant Container / Core** installations without the `ha` CLI, omit the final `&& ha core restart` and restart via **Settings → System → Restart**.
> - If you want automatic updates via Marketplace after installing manually, follow [Migrating Safely to Marketplace (Without Losing Configuration)](#migrating-safely-to-marketplace-without-losing-configuration) above.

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
