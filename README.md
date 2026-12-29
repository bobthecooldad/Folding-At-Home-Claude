<p align="center"><img src="images/icon.png" alt="Icon" width="128"></p>

# Folding@home for Home Assistant

A custom integration that controls your **Folding@home v8 machines through your Folding@home account**, the same way <https://app.foldingathome.org> does. Home Assistant never talks to a machine's IP address, so changing IPs, other networks and firewalls don't matter. Every machine linked to your account shows up as its own device, and new machines appear by themselves.

* **Control:** Fold / Pause / Finish per machine or for all machines, turn individual GPUs on/off, CPUs per resource group, and the idle/battery/keep-awake/beta switches.
* **Account settings:** user name, team, cause and passkey for the whole account (the same as the web app's Account settings).
* **Negative price control per machine:** folds while electricity is negative (e.g. Octopus), then pauses or finishes the work unit according to its ETA, timeout and the price.
* **Sensors:** status, points per day (PPD), running work units (WUs) and CPUs in use per machine. Each CPU and GPU slot gets progress, PPD, ETA, project and status. The account gets total PPD, machines online, donor score, WUs, rank and team score.
* **Project tracking:** every finished WU is recorded per machine and project (count, credited, failed, base credit), with the project's cause, institution and manager. This survives the client's own 500-WU history limit. A `foldingathome_wu_completed` event fires for each WU.
* **Impact statistics:** work units per research topic (Cancer research, Alzheimer's research, Plants & crops, …) over any time window, as sensors with long-term statistics and on the dashboard.
* **Solar control per machine:** folds on spare power and finishes or pauses when it runs out. It uses hysteresis and delays, has optional battery and grid-import guards, and a priority per machine so your powerful machines start first and machines switch one at a time.

## Setup

### 1. Check you have what you need

* Folding@home client **v8.3+** on each machine (tested against the 8.5 protocol).
* Each machine **linked to your F@h account**, i.e. it shows up when you log in at app.foldingathome.org. To link a new machine, open its local web control (or app.foldingathome.org on that machine) while logged in. It links automatically. You can also start the client with your account token (*Account settings → Token*).
* An account **passphrase**. If you only ever signed in with Google or GitHub, set a passphrase in the web app first.
* Home Assistant **2025.2** or newer, with internet access (2026.3+ to show the integration's icon).

Nothing has to be changed on the machines: no `config.xml` edits, open ports or fixed IPs.

### 2. Install the integration

**HACS (recommended):**

1. In Home Assistant open **HACS**, then the **⋮** menu (top right), then **Custom repositories**.
2. Repository: `https://github.com/bobthecooldad/Folding-At-Home-Claude`, Type: **Integration**, then **Add**.
3. Search HACS for **Folding@home**, open it, click **Download**, then **Download** again.
4. **Settings → System → Restart Home Assistant.**

**Manual:** copy `custom_components/foldingathome` into `/config/custom_components/` (e.g. with the Samba share or Studio Code Server add-on) and restart HA.

### 3. Sign in

*Settings → Devices & services → Add integration → Folding@home*, then enter your account email and passphrase. You get one *Folding@home account* device plus one device per machine.

### 4. Add the dashboard card

Edit a dashboard, choose **Add card** and search for **Folding@home**. If it isn't listed, refresh the browser (on the phone app: close and reopen it).

### 5. Negative price control (optional)

1. Install an integration that gives the current electricity price. For Octopus that is [HomeAssistant-OctopusEnergy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) (also in HACS).
2. Open *Settings → Devices & services → Folding@home → Configure → Electricity price control*.
3. Turn on **Enable price control**.
4. **Current price sensor:** pick your own. With Octopus it looks like `sensor.octopus_energy_electricity_<serial>_<mpan>_current_rate`. Use the import meter, not the export one.
5. **Upcoming rates** (recommended): pick `event.octopus_energy_electricity_<serial>_<mpan>_current_day_rates` and `…_next_day_rates`. If you use [Predbat](https://github.com/springfall2008/batpred), also pick `predbat.rates`: it estimates tomorrow before the prices are published.
6. Leave **Same settings on all computers** on, or turn it off and tick only the computers you want. Then submit.

The **Negative price** box on the card then shows the live price and what each computer is doing, and lets you turn it on or off. [Details and settings](#negative-price-control).

### 6. Solar control (optional)

*Configure → Solar control*. See [Solar control](#solar-control-no-export-systems).

### Updating

Update in HACS, then restart Home Assistant. Your sign-in and settings are kept. Price control is off until you turn it on.

### If something goes wrong

If the session expires or you change the passphrase, HA shows a **Re-authenticate** prompt. Machines keep working in the meantime, because control goes through the node using the stored key.

Optional check from any PC: `tools/fah_account_check.py --email you@example.com` logs in, lists your machines with their status, and can send one test command (`--command pause --machine rig-1`). It's read-only unless you pass `--command`, and it never prints secrets. See also [Troubleshooting](#troubleshooting).

## How it connects

```
Home Assistant ──HTTPS──▶ api.foldingathome.org   (login, account, stats)
      │
      └──WSS──▶ your F@h node ◀──WSS── each linked machine
               (end-to-end encrypted per machine)
```

This is the web app's own protocol, re-implemented from the open-source web client and client code:

1. You log in once with the account **email + passphrase**. A key derived from the passphrase (PBKDF2-SHA256, 100,000 rounds) unlocks the account's RSA key, which is stored encrypted on the F@h server. The passphrase itself is **not stored**.
2. HA connects to your account's node and signs in with the account key.
3. Each machine sends its own AES-256 session key, encrypted to your account key. All traffic with that machine is encrypted with it, and the node can't read it.

The config entry keeps the unlocked account key, the API session and a copy of your account settings (including the passkey), much as the browser keeps them in local storage. Treat your HA backups accordingly.

## User, team and passkey

These are account settings, so they apply to every linked machine, and new machines get them automatically from the account.

* **User name**, **Team** and **Cause** are entities on the account device. They can also be changed with the `foldingathome.set_identity` action.
* The **passkey** is set only under *Configure → User, team and passkey*. It is deliberately not an entity or an action field, because entity states and action calls are written to HA's history database. It must be 32 hex characters (get one at <https://apps.foldingathome.org/getpasskey>).

Changes are saved to the account (`PUT /account`, like the web app), then pushed straight to each online machine over its encrypted session.

## Solar control (no-export systems)

*Configure → Solar control* → pick a machine:

| Setting | Meaning |
|---|---|
| Surplus power sensor | Any sensor in W or kW where positive = spare power |
| Priority | 1 = first to start and last to stop (see [Solar priority](#solar-priority)) |
| Start when surplus ≥ | e.g. 300 W |
| Stop when surplus < | e.g. −100 W (must be below start) |
| Start / stop delay | how long the condition must hold (minutes) |
| When solar runs out | **Pause** now, **Finish** the current WU, or **Smart**: finish if a WU is ≥ X % done, else pause |
| Battery SoC sensor (optional) | only start at or above *min*, stop below *stop* (*stop* can't be above *min*) |
| Grid import sensor (optional) | stop if importing more than *max* W |

Each machine's thresholds, stop action and *Solar control* switch are also entities, so you can tune them from a dashboard. The **Solar status** sensor shows `waiting_for_surplus`, `queued` (waiting for a higher-priority machine), `starting`, `running_on_solar` or `stopping`, plus `disabled` / `no_sensor` when solar control is off or has no surplus sensor. Its attributes have the live readings and the countdown to the next change.

Solar control only sends a command when its own decision changes. If you press Fold or Pause yourself, that holds until the next solar transition.

**What is "surplus" with zero export?** The inverter throttles the panels, so spare power isn't visible directly. With a battery, use what's going into the battery:

```yaml
template:
  - sensor:
      - name: "Solar surplus"
        unique_id: solar_surplus
        unit_of_measurement: W
        device_class: power
        state_class: measurement
        state: >
          {{ states('sensor.battery_charge_power') | float(0)
             - states('sensor.battery_discharge_power') | float(0) }}
```

Also set the battery guard: start above ~95 %, stop below ~85 %. Folding then soaks up the power that would otherwise be clipped once the battery is full.

Without a battery, use PV power minus house load, or a forecast sensor minus load.

**Several machines:** give each machine a [priority](#solar-priority) rather than juggling thresholds. Each machine's own draw lowers the surplus once it starts, so keep the gap between start and stop larger than the biggest machine's draw.

## Negative price control

*Configure → Electricity price control*. By default one set of settings covers every computer, including ones you add later. The **Same price settings on all** toggle at the top of the card switches to separate settings per computer, set from each **Negative price** box.

| Setting | Meaning |
|---|---|
| Current price sensor | Octopus Energy: `sensor.octopus_energy_electricity_…_current_rate` (the [HomeAssistant-OctopusEnergy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) integration). Any sensor in GBP/kWh or p/kWh works |
| Upcoming rates (optional) | the `event.…_current_day_rates` and `event.…_next_day_rates` entities, and/or `predbat.rates` (a published rate wins over a Predbat estimate) |
| Fold while below | p/kWh, default 0 = only negative prices |
| When the price rises | **Smart** (default), **Cheapest** (always pause) or **Finish** the current work unit |
| Price limit for finishing | default 30 p/kWh, 0 = no limit. Only the deadline overrides it |
| Safety margin | default 30 min before the timeout or deadline |

While the price is below your level the machine folds. Once it is not, **Smart** pauses the work unit, which keeps its progress, and takes no new work. It finishes the unit only when that is needed to make its **timeout** (after which F@h gives it to someone else and the bonus is lost), and picks the cheapest single block of time in the upcoming prices to do it, so the unit isn't stopped and started. If no uninterrupted block within the price limit can meet the timeout, Smart can use separate affordable periods to preserve the bonus. Any negative half hours before that block are used too. The card shows when the block is planned to start, and the plan is recalculated as the ETA and prices change. If the timeout can't be met it aims for the deadline, and a unit is run at any price rather than let it pass the deadline and be wasted (except in **Cheapest** mode). The ETA is re-checked continuously, but while the price is unchanged it won't swap between pause and finish more than once in 15 minutes. When a price limit is set it keeps spare time in case of an unseen peak: about 2 hours if only Predbat estimates reach the timeout, about 4 hours if no upcoming prices do. Adding the upcoming rates gives noticeably cheaper results. A unit with under 10 minutes left is just finished.

Notes: a pause takes the machine back to the unit's last checkpoint when it resumes. The ETA is tracked separately for each CPU and GPU work unit. If the client doesn't report an ETA, the integration estimates it from that unit's own running progress; paused or offline time is not counted. The ETA sensor's `eta_source` distinguishes client, estimated and cached values. Until a usable ETA is learned, price control assumes 6 hours for a whole unit (the ETA sensor stays unknown). If the price sensor becomes unavailable the machine pauses. A manual Fold or Pause holds until the next price decision. Price control applies to the whole machine, so it also resumes a resource group you had paused. Pausing costs some of the quick-return bonus even when the timeout is met. A pause is held back for up to 15 minutes while finished work is uploading. A price whose `end` time is over an hour old counts as unavailable. Turning price control off leaves the machine as it is. With solar control also on, solar keeps the machine folding while there is surplus, and a negative price keeps it folding when the sun fades.

Each decision fires a `foldingathome_price_action` event (`device`, `command`, `price_p`, `reason`).

## Dashboard card

The integration ships its own dashboard cards. There's nothing to install: after a restart (and a browser refresh), edit a dashboard, choose **Add card**, and search for **Folding@home**. Both cards have a visual editor, so every option below can be set without YAML.

```yaml
type: custom:foldingathome-card
title: Folding@home      # optional
show_projects: true      # optional, the Impact / Projects box at the bottom
projects_view: impact    # optional, open the box on "impact" or "details"
research_hours: 24       # optional, Impact time window (1, 6, 12, 24, 48, 168, 720; 0 = all time)
projects_height: 400     # optional, height of the scrolling box (px)
```

<p align="center"><img src="images/card.png" alt="Dashboard card" width="900"></p>

* **Top bar:** node connection, machines online, total PPD, donor score, and **Fold all / Finish all / Pause all**.
* **One column per computer** (new computers and GPUs appear by themselves):
  * **Computer:** status light (🟢 folding, 🟠 finishing, 🔴 stopped, ⚪ offline), PPD, running WUs, client version.
  * **Master controls:** Fold / Finish / Pause. The current mode is outlined.
  * **CPU:** status light, progress bar, project, ETA, the CPUs setting, and the idle/battery/keep-awake/beta switches.
  * **GPUs:** every detected GPU with status light, progress, project, PPD, and its on/off switch.
  * **Negative price:** on/off, live price and what it is doing, what to do when the price rises, and the price levels.
  * **Solar:** on/off, live status and surplus, **priority**, what to do when the sun fades, start/stop thresholds and delays.
* **Impact / Projects box,** with a toggle at the top right. The card remembers your choice on each device.
  * **Impact:** how your work is helping. Each research topic shows the work units finished in the time window, one block per WU; outlined green blocks are running right now. Click a topic to see its projects.
  * **Projects:** every project your machines have worked on, current ones first and marked with the machine(s) running them. Each shows its topic, lab, number of WUs, and a summary of the research (click a summary to expand it). Project numbers link to the F@h stats page.

Click any name or status to open its history.

### Research card

A small card with just the Impact statistics, e.g. for a phone home screen:

```yaml
type: custom:foldingathome-research-card
hours: 12            # optional, 0 = all time
title: My folding    # optional, defaults to your donor name
show_running: true   # optional, outlined blocks for WUs running now
max_topics: 0        # optional, 0 = all
```

<p align="center"><img src="images/research-card.png" alt="Research card" width="520"></p>

### How topics are worked out

Most projects have the F@h cause "unspecified", so the integration reads each project's description:

1. If the description names a specific subject, that wins: protein misfolding, simulation methods/force fields, PFAS, Alzheimer's, Parkinson's, Huntington's, cancer, autoimmune disease, COVID-19, influenza, Ebola, other viruses, bacteria, diabetes.
2. Otherwise the project's F@h cause is used (e.g. cancer).
3. Otherwise a broader area: brain & nervous system, plants & crops, antibodies & immune system, disordered proteins, gene regulation, drug design, enzyme dynamics, protein folding & design.
4. Anything else, or a project whose description isn't published yet, is **Other / not yet identified**. Unpublished projects are checked again once a day.

Finish times are kept for 31 days, so windows up to 30 days are exact. **All time** uses the full project history. After updating from 1.2, the log is filled from each client's own WU history (up to its last 500 WUs) the next time the machine connects.

### Solar priority

Give your powerful machines priority **1** and the "extra" machines **2, 3, …**. A machine only starts on solar once every higher-priority machine is already folding, and when the surplus drops, the lowest priority stops first. Machines with the same number work independently. After each start or stop, the other machines re-time their delay, so they switch one at a time and each sees the new surplus.

## Entities

**Account device**

| Type | Entities |
|---|---|
| Sensor | Node (connected / disconnected / login expired), Machines online (list in attributes), Total points per day, Donor name, Donor score / work units / rank, Team score, **Work units (last 24 h)** (topic breakdown in attributes), and **one "… work units" sensor per research topic** your machines have worked on (e.g. *Cancer research work units*). These are all-time counts with long-term statistics, so they work in statistics and history graphs. |
| Binary sensor | Node connected |
| Button | Fold all machines, Pause all machines, Finish all machines, Refresh |
| Text / Number / Select | User name, Team, Cause |

**Each machine**

| Type | Entities |
|---|---|
| Sensor | Price status, Status (incl. *offline*), Points per day, Running work units, CPUs in use, Current project, Projects worked, Work units completed, Base credit earned, Last work unit finished, Solar status, Client version |
| Sensor (CPU + **every detected GPU**) | progress, PPD, ETA, project, status (*Running*, *Idle*, *Disabled*, …), shown even when no work unit is assigned. Identical cards are numbered (GPU 1, GPU 2 …). The progress sensor carries the full WU details as attributes. |
| Binary sensor | Online, Computing |
| Button | Fold, Pause, Finish |
| Select | Mode (fold/pause/finish), Solar stop action |
| Switch | Folding (on = fold, off = pause), Solar control, Price control, **one switch per GPU** (fold on that GPU, like the web app's *Enabled* box), and per group: Only when idle, While on battery, Keep awake, Beta projects |
| Number | CPUs (per group), solar priority, solar thresholds/delays |

A machine you unlink from the account is removed from HA at the next account refresh (every 15 min, or press *Refresh*).

## Actions

| Action | Fields |
|---|---|
| `foldingathome.fold` / `pause` / `finish` | `device_id`: machines, or the account device for all of its machines. Empty = all online machines. Optional `group`. |
| `foldingathome.set_identity` | `user`, `team`, `cause` (account-wide) |
| `foldingathome.set_group_config` | `device_id`, `group`, `cpus`, `on_idle`, `on_battery`, `keep_awake`, `beta`, `cuda`, `hip` |
| `foldingathome.refresh_account` | re-read machines, names and settings, plus stats |

## Events

* `foldingathome_wu_completed`: `device`, `machine_id`, `config_entry_id`, `unit_id`, `project`, `run`, `clone`, `gen`, `result`, `base_credit`, `run_time`, `end_time`, `core`
* `foldingathome_solar_action`: `device`, `machine_id`, `config_entry_id`, `action` (start/stop), `command`, `reason`

## Examples

Phone notification for each finished work unit:

```yaml
automation:
  - alias: "F@h WU finished"
    triggers:
      - trigger: event
        event_type: foldingathome_wu_completed
    actions:
      - action: notify.mobile_app_phone
        data:
          message: >
            {{ trigger.event.data.device }} finished project {{ trigger.event.data.project }}
            ({{ trigger.event.data.result }})
```

Finish everything before the peak tariff:

```yaml
automation:
  - alias: "F@h finish at peak"
    triggers:
      - trigger: time
        at: "16:00:00"
    actions:
      - action: foldingathome.finish
```

For a dashboard, use the **Folding@home card** above. See [SECURITY.md](SECURITY.md) for the security review.

## Troubleshooting

* **invalid_auth**: use the account *passphrase* (not the donor passkey). The email is not case-sensitive.
* **no_secret**: log in once at app.foldingathome.org with the passphrase, then try again.
* **Machine stays offline**: check that it appears in the web app under your account and that its client is running and online.
* **Commands ignored**: the client drops a command whose timestamp isn't newer than the last one it accepted. The integration handles this, but a machine or browser with a clock far in the future can block changes. Keep clocks in sync (NTP).
* **Impact shows "Other / not yet identified":** that project's description isn't published on the F@h website yet. The integration asks again once a day.
* **Debug logging** (secrets are redacted), in `configuration.yaml`:

  ```yaml
  logger:
    logs:
      custom_components.foldingathome: debug
  ```
