# Changelog

## Unreleased

### Storm mode
- A Storm mode switch next to Mode, for when you expect a storm. While it's on, the batteries charge from the grid to the panel's max level off-peak and stay full until the expensive hours, and no DPU is paused. Your other settings aren't changed and apply again when you turn it off.

### Fixes
- Turning a paused DPU back on is now repeated every 5 minutes until the panel reports it on. Before, one missed command left it off, and the app took it for a DPU disabled in the EcoFlow app.
- Switching Mode from Auto to Off or Dry-run stops the app's own force charge and sets back the reserves it raised, so the panel doesn't keep charging into peak.
- At 3 PM the raised solar reserve is lowered right away, not up to 15 minutes later.
- The wind reserve no longer makes the panel charge from the grid at part-peak or peak price. At those hours the app doesn't raise the reserves while the battery is below them, and it keeps the solar reserve at the backup reserve. A raise made before 3 PM is set back to the outage reserve if the battery is still below it when the price goes up, and the dashboard then shows the outage reserve as the floor. On 2026-12-23, gusts forecast at 6 and 7 PM raised the reserves above the battery (35-39%): the panel bought 4.8 kWh at peak and the house ran on grid until 9 PM, with 49% left in the battery.

## 0.5.7 — 2026-12-12

### Fixes
- The dashboard no longer shows "Dashboard server unreachable" after a TOU grid charge. The day the hold was released (0.5.6) was stored as a date, which `/api/state` couldn't send, so every request failed until the server restarted.
- `/healthz` now fails when `/api/state` can't be sent, so Docker and Coolify report the app as unhealthy instead of ok. It returns only the error type, since it needs no login.

## 0.5.6 — 2026-12-12

### Charts
- Click or tap any of the four Today charts to open it larger, with Day, Week and Month views and ‹ › to step back through earlier periods. Week and month show one bar per day: kWh for solar, home and grid, and the day's low-to-high range for the battery (hover a bar for its average). New endpoint: `/api/range?start=YYYY-MM-DD&days=N` (N 1–31).
- The Today card has a battery level chart through the day: the day's low and high, and each hour's low and high on hover.
- The Batteries card no longer shows the Grid charge power tile, which was a fixed value.

### Docker
- Base image is now python:3.15-slim. It clears 11 high-severity CVEs found in the Debian packages of python:3.13-slim.

### Battery hold
- A grid charge started by the panel during a hold releases the hold for the rest of the day. In TOU mode the panel follows the schedule set in the EcoFlow app, which grid-charged both DPUs at 4 kW each during a hold (2026-12-08, 2 PM). The hold comes back the next day.

### Grid charge warning
- Only grid power beyond the house counts as charging the battery, in Self-powered mode too: the panel runs the house from the grid first and sends solar to the battery. The house on grid with the battery at its reserve read as a grid charge and reset the solar reserve every 15 minutes (2026-12-09).

### Wind
- Warns when the panel's backup reserve is still up 15 minutes after the wind passed. It stayed at 50%, which put the house on grid at 50% (2026-12-09). The panel can ignore the write that sets it back, so the warning says to set it in the EcoFlow app.

## 0.5.5 — 2026-12-07

### Battery hold
- The battery is released off-peak when holding it would waste solar at any time today, not only before 3 PM. A battery held full by 3 PM lost the afternoon's sun (2026-12-05 to 12-07: about 2 kWh a sunny day from a 53–59% start). Now the house runs from the battery overnight until the sun can refill it, then the hold resumes. After 3 PM the estimate puts the house load on the DPUs that are switched on.
- Any forecast overflow releases the hold. Before, up to 0.2 kWh was let go to waste. Once released, the hold comes back only when there is 3% to spare, so it doesn't flip back and forth.
- A DPU that is full in daylight releases the hold even when the forecast saw no sun.

### Day report
- The house is counted as drawing from the grid first, then solar, as the panel does. Before, solar was counted first, so grid power that charged the battery looked like it ran the house. Real grid charging is about 2.4 kWh/day, not ~7.5.
- The report shows the battery level at midnight, when the cheap hours start.

## 0.5.4 — 2026-12-07

### Battery hold
- The solar each DPU would waste while held is worked out per DPU: each one charges only from its own panels. Counted as one battery, a nearly full DPU 1 looked like it had room in DPU 2, so the battery stayed held and solar was wasted (2026-12-07: ~1 kWh predicted as none).
- While held, the dashboard's wasted solar and projected level come from the same per-DPU estimate; the level counts only the DPUs the panel counts (not a paused one).

### Grid charge warning
- Solar charging a held battery is no longer reported as an unplanned grid charge. In TOU mode the house runs on grid, so only grid power beyond the house counts. This stops the solar reserve being reset every 15 minutes during a hold.

## 0.5.3 — 2026-12-07

### DPU balancing
- Pausing a DPU now works: the panel takes 2 as off and ignored the 0 sent before, so no pause had taken effect (resuming did). Tested on the panel 2026-12-04.
- Resends a pause the panel hasn't taken, at most every 5 minutes.

## 0.5.2 — 2026-12-04

### Battery hold
- Holds the battery by switching the panel to TOU mode and releases it with Self-powered mode, instead of raising the backup reserve. Releasing now works: in TOU mode the panel's own floor followed the battery up, so a full battery wasted solar before 3 PM.
- The backup reserve is no longer used for holding, so holding can't start a 4 kW grid charge. A hold left by an older version is set back once.
- Resends a mode the panel hasn't taken, at most every 5 minutes.

## 0.5.1 — 2026-11-25

### Rate plan
- Weekend hours: optional `"weekend_hours"` (same shape as `"hours"`) for Saturday and Sunday, e.g. SDG&E's cheap 0-14 on weekends.
- Holidays: optional `"holidays"` list (`"YYYY-MM-DD"` for one year, `"MM-DD"` for every year), using the weekend hours.
- Each day's own hours decide its cheap window; a window that crosses midnight follows the real calendar (Friday evening at Friday's prices, Saturday morning at Saturday's).
- The evening target counts until the real start of the next cheap window.
- In off-peak hours outside the cheap window (SDG&E weekdays 10 AM-2 PM), battery hold looks ahead to the end of those hours, and the Smart charge card says power is cheap now.
- Not supported yet: hours that change by season; grid charging in a second cheap block on the same day.

## 0.5 — 2026-11-25

First tagged release. Everything below is new.

### Smart charging
- Plans each day from the Open-Meteo solar forecast and the solar your panels have actually produced.
- Grid-charges only in the cheap off-peak window, and only as much as the evening needs (no fixed 60/80% target).
- Smart charge card: the expected 3 PM level as a gauge beside the headline, hidden once the deadline passes.
- Forecast chart covers every daylight hour until sunset, with measured solar overlaid as a translucent bar; past hours use what was learned before today.
- Per-DPU solar profile, only for the DPUs actually connected; unlearned hours are not treated as "no sun".
- Shows when grid charging finishes; stats refresh faster after a command.

### Balancing two battery stacks
- Keeps DPU 1 and DPU 2 within 10% of each other by pausing the emptier one.
- Does not pause DPU 2 to make room when DPU 1 is only slightly below it.
- Discharge control through the panel's backup reserve; force buttons no longer block it.
- Battery hold has its own Off / Dry-run / Auto mode, starting in Dry-run.

### Catching the panel
- Stops unplanned grid charging by setting the panel's solar reserve back.
- Warns in Activity when the panel grid-charges without our force charge, and names Storm Guard when it charges past the max.
- Force charge: resends an OFF the panel ignored (only after a panel report made after our OFF), and keeps each switch for 15 minutes.
- Pauses automation and shows a plain banner when the panel stops reporting for 20 minutes.
- Logs each stretch of failed polls in Activity: when it started and how many failed.
- Logs when the panel switches the house between grid and battery.

### Storm protection
- Raises the outage reserve to 60% while gusts over 20 mph are forecast.

### Rate plan
- Any time-of-use plan as a JSON file (`RATE_PLAN`), or edited in Settings → Rate plan; the plan is checked before saving.
- Supports summer/winter prices and a cheap window that crosses midnight.
- Default plan: PG&E EV2-A.

### Dashboard
- Batteries card: outage reserve, max charge level and grid charge power.
- Day card with a date picker, daily energy flow diagram and meter-based savings.
- Energy flow diagram shows battery charge/discharge power, with direction from net power.
- Energy balance accounts for every kWh, including losses and battery efficiency.
- Savings: today, month and all time in one tile; the battery's change over the day is credited at the off-peak price.
- Settings: button in the top bar opens a modal dialog; Save and Close side by side, Esc closes.
- HUD-style restyle; stat tiles in 2/3/6 columns; header fits in two rows on phones.

### Running it
- Demo mode with no account needed; Docker image with a `/healthz` health check.
- Dashboard password (`DASHBOARD_PASSWORD`); requests through a proxy are refused without one.
- Every automation starts in Dry-run.

### Fixes
- `/api/state` no longer returns 502 while the panel grid-charges on its own.
- Sign-in through a proxy, non-ASCII passwords, and safe config writes.
- Panel downtime is no longer counted as losses.

### Project
- Open-sourced under the GNU AGPL v3, with a simpler README and screenshots.
