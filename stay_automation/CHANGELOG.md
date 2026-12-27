## 0.6.175
- Add an explicit staff-confirmed replacement PIN for an occupied reservation. It supersedes the old instructions, verifies Hostaway, survives later phone-derived changes, and queues every mapped lock. Show current stay code status separately from the next arrival. Treat explicit new-code messages as conflicting evidence rather than restoring an earlier PIN automatically.

## 0.6.174
- Protect unambiguous four-digit door codes from verified sent reservation messages; restore a drifted Hostaway code with readback verification, retain staff overrides, and reconcile every mapped automated lock during the stay. Alert for ambiguity, missing codes or unsuccessful restoration; never copy a cancelled or moved booking's PIN.

## 0.6.173
- Recognize numbered extension replies and requested checkout dates prefixed with the verified guest’s first or full name. Preserve prompt scoping and one-time SMS/email follow-up delivery.

## 0.6.172
- End active Monday and Thursday specials when an owner disables and saves their schedule. Start owner-scoped restoration immediately, retry through the existing scheduler, and preserve newer calendar updates. Stop additional discount writes when a schedule is disabled during a run.

## 0.6.171
- Include New Year’s Day (January 1) in the holiday turnover blocker for both owners, preserving Thanksgiving and Christmas Day protections.

## 0.6.170
- Reconcile stale/overlapping Thursday calendar records for eligible Friday homes; restore only values matching Thursday writes, preserve newer values, and leave already-verified Friday homes unchanged.

## 0.6.169

- Manual-only Friday weekend offer for eligible Kurt homes. Two-night minimum on Friday through Sunday; two-bedroom rates capped at $85 Friday/Saturday, three/four-bedroom stays receive 25% off the two-night total with Saturday-first allocation.
- Verify calendar changes and journal restoration of original rates and minimums at Friday 8 PM Eastern. Preserve later external updates and do not reapply a previously attempted listing.

## 0.6.168

- Prioritize scheduled Thursday specials over pending cleanup and allow a delayed start while Thursday arrivals are still eligible and the scheduled end has not passed.
- Record owner-level run starts, results, and missed starts in the Activity log.
- Retire expired special records without writing historical calendar dates; restore any still-current dates with read-back verification.

## 0.6.167

- Display reservation-scoped daily temperature pauses on Today as well as Properties.
- Associate new pause events with the property and make existing pause events discoverable in property-filtered activity logs.

## 0.6.166

- Pace all repeated vacant thermostat adjustments by the thermostat retry interval, including in-range setpoints and HVAC mode drift.
- Log unavailable temperature readback as unconfirmed, defer retries, and only record success when the setting is observed.

## 0.6.145

- Verify previously applied extension rates during the next regular pricing check without rewriting the calendar.

## 0.6.144

- Show tracked extension nights, the last Hostaway-verified rate and time, and the last successful write time on each owner's pricing page.
- Load the recalculation preview inside the authenticated Stay Automation page in the Home Assistant mobile app.

## 0.6.143

- Put Ask Stay Automation in the persistent Stays header for one-tap access on every page.

## 0.6.142

- Reorganize the Stays menu around Today, Properties, Bookings, Tools, and Settings. Keep existing page URLs.
- Add Ask Stay Automation, a searchable guide with direct links from Today.

## 0.6.141

- Create or restore turnover blocks only during the 1 a.m. Eastern calendar run. Daytime reviews can update existing notes and clear obsolete holds.
- Keep extension pricing from creating a competing checkout hold on turnover-managed listings or reblocking a pricing hold reopened by staff.

## 0.6.140

- When an owner disables extension pricing, retire tracked rates and roll back matching future automation prices to their saved base rates. Preserve newer calendar prices.

## 0.6.139

- Queue extension pricing when a verified calendar note records an extension. Use the booked checkout and preserve staff calendar overrides.

## 0.6.138

- Recognize Mike’s Home Assistant username in Owner settings.

## 0.6.137

- Supply the confirmed checkout date when reviewing checkout changes.
- Identify the Hostaway operation and HTTP status in monthly-discount errors when available.

## 0.6.136

- Use the thermostat’s allowed target when checking vacant setpoints and pace repeat writes to a limited target using the existing thermostat retry interval.

## 0.6.135

- Release future calendar blocks owned by the automation when a confirmed shorter stay makes those holds obsolete.

## 0.6.134

- Keep one calendar note per reservation and clear older automation notes when the note moves to another date. Preserve prior notes and continue managing the other hold nights.

## 0.6.133

- Clear obsolete automation-owned calendar notes from nights booked by a confirmed extension while preserving the booking and any prior note.

## 0.6.132

- Refresh existing turnover and extension calendar notes every 30 minutes without reblocking dates that staff opened. Restore missing holds at 1 a.m. Atlanta time if they are still needed.

## 0.6.131

- Hold an available checkout night for a dated extension request even when the night has a calendar note. Restore the prior note when releasing the hold.

## 0.6.130

- Release obsolete projected turnover holds when the guest may still extend and the checkout date is unknown.

## 0.6.129

- Reconcile dated extension holds with projected turnover, clear obsolete automation-owned notes and blocks, and start Friday turnover on checkout day.

## 0.6.127

- Open the Guest Journey Log inside Home Assistant, including CSV downloads, using the existing staff pairing.

## 0.6.126

- Open the Guest Journey Log from Direct booking using Home Assistant staff sign-in.

## 0.6.125

- Use 15% channel markup for Airbnb and Vrbo extension pricing by default. Existing reservation and listing overrides take precedence.

## 0.6.124

- Refresh booked rent and recorded discounts before the overnight seven-night extension reprice.
- In the Stay Automation Configuration tab, set `extension_booking_markups` to a JSON object of confirmed original channel percentages. A reservation key such as `"71018245"` overrides a listing and channel key such as `"listing:118493:vrbo"`. Use a listing value only where it also applies to the booking being priced. Use an explicit zero for a channel booking with no markup.
- Booked-average pricing waits for a confirmed markup for Vrbo and Airbnb reservations.

## 0.6.117

- Add Mike’s Extend My Stay link under Direct booking.

## 0.6.116

- Complete the approved 30-night discount disclosure on active Kurt and Mike Airbnb and Vrbo listings.

## 0.6.115

- Repair copied 0% rates on Kurt and Mike listings and register qualifying active pauses for checkout restoration.

## 0.6.114

- Pause the configured 10% monthly discount during qualifying active stays for Kurt and Mike properties, including existing reservations.

## 0.6.113

- Recover original booked dates from Hostaway reservation logs for existing modified stays in the 111 Bentley pilot.

## 0.6.112

- Enable the 111 Bentley monthly discount pilot by default on Home Assistant so a normal app update activates it.

## 0.6.111

- Add the 111 Bentley pilot for pausing the monthly discount during stays originally booked for fewer than 30 nights.

## 0.6.110

- Open the booking and extension guide from the Direct booking menu.

## 0.6.109

- Add a Stripe company setup shortcut under Setup.

## 0.6.108

- Use the same $10 floor and second-night-only remainder for Monday and Thursday, and update both specials’ descriptions.

## 0.6.107

- Use Hostaway’s $10 nightly minimum in the initial Monday Special calculation and put remaining savings on Tuesday.

## 0.6.106

- Remove the Monday Special rate fallback. Verify the calculated Monday rate and three-night minimum before discounting Tuesday.

## 0.6.105

- Apply any remaining Monday Special savings to Tuesday only and unwind active Monday specials that discounted Wednesday.

## 0.6.104

- Use a proportional arrival rate when Hostaway ignores a lower special rate, while preserving the total three-night savings.

## 0.6.103

- Recognize weekday availability questions as extension intent and retry silently ignored low special rates at $5 while preserving the total discount.

## 0.6.102

- Retry an unchanged special arrival rate through Hostaway’s single-day calendar endpoint and log mismatched readback values.

## 0.6.101

- Allow an explicit owner-scoped Monday Special retry after verified cleanup, with a fresh check of rates, minimum stays and availability.

## 0.6.100

- Verify the arrival minimum before discounting any night and promptly unwind partial special updates.

## 0.6.99

- Hold the departure night for extension markups, backfill eligible holds from the existing queue, and release holds and markups at checkout.

## 0.6.98

- Apply the Monday and Thursday Special discounts to the first night down to $1, then split any remaining savings across nights two and three.

## 0.6.97

- Add owner-specific start and end controls for the Monday and Thursday Specials and restore Thursday calendar values at the scheduled cutoff.

## 0.6.93

- Accept Hostaway inquiry listing IDs returned as text, use saved turnover rules in live inquiry review, and log the outcome under the inquiry ID.

## 0.6.92

- Review new Atlanta Temporary Housing website inquiries even when the Hostaway inbox thread has no incoming message. Acknowledge qualifying inquiries in Hostaway so the concierge can see when checkout confirmation is pending.

## 0.6.91

- Explain inquiry triggers, checkout check-ins, calendar holds, and activity logs on both Who’s extending? pages.

## 0.6.90

- Point Web direct to AtlantaTemporaryHousing.com.

## 0.6.89

- Add a Retry code removal button to lock warnings about codes that still need to be removed.

## 0.6.88

- Clear a stale initial code-read warning after a successful manual read. Queue code changes that still need verification for the next lock check.

## 0.6.87

- Retry a Schlage code read when Home Assistant temporarily fails to match the lock. Keep verification active if the retry also fails.
- Reject a missing Schlage response so it cannot be mistaken for an empty code list.

## 0.6.86

- Point Extending direct to the branded guest extension address.

## 0.6.85

- Remove the Pilot Settings shortcut for the old booking preview.

## 0.6.84

- Start staff sign-in inside Home Assistant ingress before handing off to Render, including from the mobile app.

## 0.6.83

- Default extension pricing to save at 1:30 a.m. Eastern and rewrite at 2:30 a.m. Eastern. Show each owner’s configured times in the guide.

## 0.6.82

- Allow extension markups on consecutive open or eligible blocked nights, starting at checkout and capped at seven nights.
- Stop at reserved, pending, or otherwise ineligible nights.

## 0.6.81

- Explain Guest Extension Pricing triggers, rate calculations, overnight updates, and booking report figures on the pricing page.

## 0.6.80

- Add one-click access to Owner Settings and Pilot Settings for authorized Home Assistant accounts.

## 0.6.79

- Rename the extension review links and move turnover rules to owner-specific pages.
- Group direct booking links and remove the Thursday booking times report from navigation.

## 0.6.78

- Group pricing, bookings and extensions, and guest messaging in the Stays menu.
- Add links to Booking and Extension Owner Settings and Hostaway Complaint Analyzer.

## 0.6.77

- Remove the Apply once button from the Monday and Thursday Special pages.

## 0.6.76

- Add the Monday Special, with an automatic refresh after PriceLabs updates.
- Calculate both specials on the three-night total and apply the savings to the arrival night with a three-night minimum.

# Changelog

## 0.6.63 — Descriptive calendar hold notes

- Show the guest’s extension outlook in Hostaway hold notes within the 255-character limit.

## 0.6.62 — Calendar hold verification

- Continue verifying a property’s calendar holds after an individual night fails, and report failed nights.

## 0.6.61 — Contextual extension dates

- Interpret guest timing from conversation context and show the cited messages and checkout windows.

## 0.6.60 — Reservation review property filter

- Let Kurt and Mike review one property at a time and filter existing reservation cards.

## 0.6.59 — Mike’s extension automation

- Add Mike’s extension preview, calendar and messaging controls, and inquiry workflow.

## 0.6.58 — Calendar write verification

- Accept empty successful Hostaway calendar responses and report proposed, verified, and skipped nights.

## 0.6.57 — Manual calendar review

- Add an Update calendar now button and report verification results.

## 0.6.56 — Turnover holds

- Apply turnover holds from verified reservation dates when AI is unavailable or guest-message review fails.

## 0.6.55 — Inquiry messages

- Ask the current guest about checkout and acknowledge an inquiry when plans need confirmation at an opted-in Kurt property.

## 0.6.54 — Kurt extension controls

- Add opt-in calendar holds for Kurt’s homes and per-property checkout check-ins and descriptive hold notes.

## 0.6.53 — Short-stay inquiry rules

- Skip routine extension check-ins for stays of one to three nights and limit inquiry follow-ups to potential overlaps the guest raised.

## 0.6.52 — Inquiry decisions and relative dates

- Keep inquiries pending when only tentative extension nights overlap, and interpret Thanksgiving and relative weekdays from the message date.

## 0.6.51 — Inquiry dry run

- Simulate inquiry dates, guest replies, follow-up timing, and proposed messages without changing Hostaway.

## 0.6.50 — Minimum extension dates

- Preview a guest’s minimum stay when their final checkout is unknown.

## 0.6.49 — Extension and inquiry previews

- Show proposed Hostaway notes, turnover after a proposed extension, and drafts for eligible alteration reminders and overlapping inquiries.

## 0.6.48 — Turnover holds and checkout wording

- Preview turnover holds separately from extension holds and use a neutral checkout check-in.

## 0.6.47 — Checkout check-in preview

- Preview a check-in ten days before the latest booked checkout when the guest’s plans are unknown.

## 0.6.46 — Extension preview next actions

- Show proposed blocked nights, next actions, and follow-up wording and timing for each reservation.

## 0.6.45 — Kurt’s Extension Preview

- Add a read-only dashboard for proposed calendar notes and guest follow-ups across Kurt’s homes.

## 0.6.44 — Extension follow-up previews

- Preview guest extension follow-ups through staff alerts when an OpenAI API key is configured.

## 0.6.43 — Manual lock check results

- Log successful manual lock checks and report failed code reads on the Status page.

## 0.6.42 — Pricing Setup cleanup

- Remove the old weekend pricing simulation and its Save button from Pricing Setup.

## 0.6.41 — Built-in Guest Extension Pricing

- Open Guest Extension Pricing inside Stay Automation with separate Mike and Kurt rules and ledgers.
- Use the existing Hostaway connection and webhook for extension pricing.

## 0.6.40 — Shared Hostaway webhook

- Preserve Guest Extension Pricing delivery when rebuilding the Stay Automation webhook configuration.

## 0.6.39 — Setup navigation

- Split Setup into Connections, Locks and guest access, Thermostats, Pricing rules, and Staff email alerts.
- Keep daily temperature checks and extra thermostat selection on the Thermostats page.
- Add Guest Extension Pricing to the Pricing menu.

## 0.6.38 — Thermostat verification grace for both integrations

- Give Honeywell Lyric and HACS Resideo up to two minutes to confirm mode and setpoint changes.
- Show verification as pending on the dashboard before flagging a mismatch. Offline warnings still appear.

Source rollback: stable-0.6.37-before-thermostat-grace.

## 0.6.37 — Slower Lyric temperature verification

- Give configured Honeywell Lyric thermostats up to two minutes to report a requested setpoint.
- Use the active Heat or Cool setpoint if the single target is absent.

Source rollback: stable-0.6.36-before-lyric-verification.

## 0.6.36 — Activity log property filters

- Search the Activity log as you type and filter by an exact property.
- Open a property’s activity by tapping its name in a log entry.

Source rollback: stable-0.6.35-before-activity-filters.

## 0.6.35 — Thursday booking reports run in the background

- Keep fetching reservations when the browser closes or the page times out.
- Show report progress and save completed results for later viewing.

Source rollback: stable-0.6.34-before-background-report.

## 0.6.34 — Thursday report running status

- Show when the Thursday report is running and disable repeated submissions.

Source rollback: stable-0.6.33-before-report-status.

## 0.6.33 — Thursday booking times report

- Use the existing Hostaway connection to report 12 months of Thursday booking times in Eastern Time.
- Compare same-day arrivals with all Thursday bookings and show the split at 2 PM.

Source rollback: stable-0.6.32-before-booking-report.

## 0.6.32 — Hostaway calendar availability

- Accept an explicit available status when Hostaway omits its optional availability flag.
- Distinguish unavailable nights from unclear calendar data. All three nights must still qualify.

Source rollback: stable-0.6.31-before-availability-fix.

## 0.6.31 — Apply immediately after preview

- Allow Thursday Special Apply immediately after a preview while retaining live eligibility and duplicate-discount checks.
- Remove Google Sheets controls from Setup.

Source rollback: stable-0.6.30-before-apply-fix.

## 0.6.30 — Owner schedules for the Thursday Special

- Give Mike and Kurt separate property selections, discounts and Eastern activation times.
- Allow one-time updates for qualifying homes and keep weekly schedules off by default.

Source rollback: stable-0.6.29-before-owner-schedules.

## 0.6.29 — One-time Wright trial

- Apply the Thursday Special to Kurt’s Wright listing on demand, with three vacant nights required and Hostaway readback.
- Retain a local record of the attempt to prevent duplicate discounts.

## 0.6.28 — Thursday Special preview rates

- Show proposed rates on available nights and report arrival restrictions separately.
- Preserve the existing booked and blocked inventory checks.

## 0.6.27 — The Thursday Special

- Preview Thursday through Saturday rate discounts and a three-night Thursday arrival minimum.
- Select homes by checkbox, Thursday calendar rate, or both.
- The preview does not write calendar updates or schedule repeat runs.

## 0.6.26 — Hostaway pricing previews

- Preview weekend pricing on one property with configurable rates and timing.
- Filter properties by owner and preview one-time discounts and arrival minimums.
- This release reads calendar data only. Live pricing and recurring runs are unavailable.

Source rollback: stable-0.6.25-before-pricing-preview.

## 0.6.25 — refresh lock availability on Check lock

- Read the selected lock's current Home Assistant availability as well as its access codes when Check lock is pressed.
- Clear stale offline labels only when Home Assistant confirms an available state; preserve warnings when state is missing, unknown, unavailable or unreadable.
- Show a helpful notice when availability cannot be confirmed; retain genuine code-verification errors.
- Do not operate locks, change codes, force cloud refreshes or alter other property assignments.

Source rollback: stable-0.6.24-before-lock-state-refresh. Live availability still depends on Home Assistant's integration state.


## 0.6.24 — quietly restore vacant temperatures

- Correct vacant-home mode/target drift on the normal five-minute thermostat pass, including after a successful reset earlier the same day.
- Remove routine vacant mismatch warnings from Needs Attention; retain offline and failed-correction warnings.
- Preserve occupied guest settings, thermostat automation switches, per-pass command limits and failed-command retry delays.

Source rollback: stable-0.6.23-before-vacant-drift. Separate pending PRs are not included.


## 0.6.23 — confirm seasonal mode and clear corrected thermostat warnings

- Confirm Heat in winter or Cool in summer before an occupied temperature adjustment.
- Pace mode and temperature commands in separate persisted slots; recheck NTC, eligibility and mode before the target command.
- Withhold temperature commands if seasonal mode is unconfirmed, including normal arrival/vacant changes.
- Clear stale failures without a new device command when an online reading confirms the current occupancy-policy mode and target.
- Keep already reasonable settings alone and preserve arrival/checkout-day exclusions, complaint pauses and lock operations.

Source rollback: stable-0.6.22-before-season-mode. Live Home Assistant state requires verification after installation.


## 0.6.22 — shared Google property status sheet

- Add an optional view-only Google Sheet mirror, updated every five minutes from cached app readings without extra device polling.
- Include owner, address, occupancy/dates, lock status/battery, thermostat readings, issues and source/update timestamps; flag stale data and sort problems first.
- Provide a Google receiver script with All homes, Mike, Kurt and Needs attention filter views, frozen headers and property columns.
- Add plain-language Setup controls for the receiver URL and hidden connection key, with last confirmed update and readable failures.
- Authenticate snapshots, escape formula-like text, reject old requests and retry failed updates without appending duplicate rows.
- Exclude guest names, door codes, messages, raw errors and credentials from sheet data.
- Sheet updates start OFF; one-time Google authorization/deployment is required. Live Google execution and sharing still need verification.

Source rollback: stable-0.6.21-before-property-sheet. The separate reauthorization-monitor size-limit issue remains unresolved.


## 0.6.21 — email test validation and delayed thermostat verification

- Show a helpful message when no saved active recipient is selected instead of a raw validation error.
- Require a saved recipient selection before sending a test.
- Recheck a mismatched thermostat target after another 40 seconds (about one minute total) before recording failure; send no additional temperature command or forced cloud refresh.
- Preserve existing retry timing, lock scheduling and guest access behavior.

Known issue: the reauthorization monitor can exceed the WebSocket response-size limit on large inventories. This release does not change that monitor.


## 0.6.20 — owner-scoped staff email alerts

- Add recipient names, email addresses, Mike/Kurt/both selections, interruption categories and individual tests.
- Add SMTP host, port, SSL/STARTTLS, username, hidden password and permanent Properties link in Setup.
- Include owner, address, event details, battery percentage/device, occupancy, check-in/out and elapsed/remaining stay in emails.
- Import exact named Hostaway owner tags and show owner counts/unconfirmed properties for review.
- Identify actual integration reauthorization flows by account and affected homes/owners; add Hostaway reservation-sync failure alerts.
- Track delivery per destination with persisted retries, isolating failures from successful recipients.
- Hold ambiguous SMTP acceptance for inbox review instead of blindly resending; keep secrets out of logs and HTML.
- Keep existing app notifications and saved automation settings; email stays OFF until configured and enabled.

The 0.6.19 source is preserved at stable-0.6.19-before-owner-email-alerts. Live SMTP acceptance,
Hostaway tag shape, integration-monitor permissions and the phone link require verification on the Green.
This overlaps draft PR #2's notification work but does not merge its separate webhook/backup retry changes.
PR #4 remains excluded. Lock scheduling, backup messaging and thermostat control rules are retained.

## 0.6.19 — menu stays visible while scrolling

- Keep the main menu and sync controls at the top while scrolling.
- Position floating column headers directly beneath the menu, including wrapped phone layouts.
- Reposition column headers automatically when the menu height changes.
- Keep the System dropdown above table headers and preserve the fixed bottom Save actions.
- Keep printed pages in their normal layout.

Interface-only update: automation, settings, guest access, database and thermostat rules are unchanged.
The confirmed working 0.6.18 source is preserved at stable-0.6.18-before-sticky-menu.

## 0.6.18 — occupied temperature limits and NTC pauses

- Add optional daily occupied temperature limits: winter 70°F, summer 73°F, with an editable 10 AM start.
- Apply only on full days between arrival and departure; preserve arrival preparation and vacant control.
- Stagger thermostat adjustments at least 90 seconds apart by default, editable in Setup, with persistent pacing and failure backoff.
- Leave reasonable settings and HVAC mode alone; record attempts before sending to avoid repeat adjustments that day.
- Detect complaints only in incoming guest messages, excluding staff replies, internal messages, automated messages and quoted history.
- Respect NTC anywhere as a standalone marker in reservation Guest Notes as a concierge override.
- Append NTC after an automatic pause using a durable retry queue, preserving existing notes and avoiding duplicate markers.
- Keep the pause for that reservation through extensions and clear its property indicator at checkout.
- Add Setup help and pending-note visibility on Properties.

The new feature is OFF until enabled in Setup. Only homes already marked for thermostat automation
are eligible. Version 0.6.17 is preserved at stable-0.6.17-before-occupied-reset. Existing guest access,
lock scheduling, backup messaging and normal arrival/vacant thermostat controls are retained.
PR #2's reliability work and PR #4's final check-in changes are not included.

## 0.6.17 — selected Lyric thermostat support

- Add individual Honeywell Lyric thermostats through Setup, while excluding unselected Lyric devices.
- Verify Lyric entity membership before saving; require manual property assignment before control.
- Keep native Resideo thermostats as the default and preserve their normal automation rules.
- Read Home Assistant's cached thermostat state without forcing a cloud refresh during discovery.
- Prevent empty discovery from importing unrelated climate entities.

Lyric's own account-wide polling and command-triggered refresh behavior remain unchanged. Shared
cloud rate limits cannot be ruled out. All extras remain excluded until explicitly selected.
PR #2's reliability work and PR #4's final check-in changes are not included.

## 0.6.16 — interface improvements

- Put Properties and Staff & access directly in the main menu.
- Group Setup & rules and Activity log under System.
- Explain all 29 Setup fields with simpler labels, short descriptions and question-mark help with examples.
- Show AM/PM equivalents for saved hour settings.
- Keep list column headings visible and aligned during vertical and horizontal scrolling.
- Keep clearly named Save buttons at the bottom of Properties, Staff and Setup.
- Mark forms with unsaved changes and keep native validation and separate form ownership.

This release does not include PR #2's alert and Hostaway retry changes. Lock-code timing, Schlage
verification, backup-message rules, thermostat rules and the database schema remain unchanged.
