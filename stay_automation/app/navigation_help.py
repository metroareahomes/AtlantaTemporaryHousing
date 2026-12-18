"""Stay Automation's read-only help index."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    title: str
    path: str
    href: str
    answer: str
    keywords: str
    owner_scoped: bool = False


TOPICS = (
    Topic("Arrivals, departures and problems", "Today", ".",
          "Choose Arriving today, Departing today, or Needs attention. Use the owner filter to narrow the board.",
          "arrival|arriving|departure|departing|check in today|check out today|needs attention|occupied|vacant|low battery|battery level", True),
    Topic("Guest door codes", "Today → Arriving today or All homes", ".?show=arriving",
          "Find the home to review the guest code. Change guest code is available on the stay card when there is an upcoming reservation and a code. Open Needs attention for lock failures and missing codes.",
          "guest code|guest door code|guest lock code|check in code|change guest|missing code", True),
    Topic("Check a lock or retry code removal", "Today → Needs attention", ".",
          "Use Check lock on the problem card to refresh its state. Retry code removal appears on eligible failed removals.",
          "check lock|not readable|lock offline|retry removal|remove guest code|failed removal|lock status", True),
    Topic("Find a property", "Properties → Search homes", "properties",
          "Search by the home's displayed name or address. Review its assigned devices, automation switches, and backup code on the same page.",
          "find property|search property|find home|find house|search homes|listing name|backup code|property address", True),
    Topic("Pair or replace a lock or thermostat", "Properties → Unassigned devices", "properties#unassigned-devices",
          "Open Properties with All owners selected. Match the new device under Unassigned devices. Use Assigned locks and thermostats to correct a prior match, then save.",
          "pair lock|new lock|replace lock|replacement lock|unassigned|assign a lock|pair a lock|match lock|pair thermostat|replace thermostat|device pairing"),
    Topic("Cleaner and staff door codes", "Tools → Staff & visitor codes", "staff#staff-lock-codes",
          "Select the owner of the homes, edit the cleaner's four-digit code and choose Save staff. Pick an owner before adding a new code. The Access column shows which homes a code applies to.",
          "cleaner|cleaners|cleaning crew|cleaning code|housekeeper|housekeeping|staff code|vendor code|contractor code", True),
    Topic("Temporary visitor codes", "Tools → Staff & visitor codes", "staff#visitor-codes",
          "Use Visitor (preview) codes to select the home and an expiration time. End now removes access early.",
          "visitor|temporary code|preview code|showing code|tour code", True),
    Topic("Extension intent, notes and holds", "Bookings → Who’s extending?", "extension-preview",
          "Select Kurt or Mike. Review guest intent, recent messages and proposed calendar notes. Live extension settings shows which homes use automatic notes, check-ins and holds.",
          "who is extending|who s extending|guest extending|extension intent|extension status|calendar note|guest response|extension hold|live extension|inquiry follow up", True),
    Topic("Turnover blocks", "Bookings → Turnover rules", "turnover-rules",
          "Select an owner to review the turnover nights for different stay lengths. To release excess dates after changing rules, use Update calendar now on Who’s extending? New or reopened holds are applied during the 1 a.m. Eastern review.",
          "turnover|calendar block|blocked dates|checkout block|check out block|turnover nights|reblock|hold after checkout", True),
    Topic("Extension pricing", "Bookings → Extension pricing", "extension-pricing",
          "Pick the owner to review active prices and configure the pricing rules. The existing stay-length fields here control eligibility for price adjustments.",
          "extension pricing|extension rate|extension price|markup|mark up|recalculate|nightly rate|booked stay average|price after checkout", True),
    Topic("Minimum nights for a QR extension", "Settings → Owner & Stripe settings", "staff-signin/owner",
          "The QR checkout rules live in Extend My Stay. The documented baseline is 14 added nights on the first extension and 7 on a repeat extension. For an individual stay, look for Allow short extension. A portfolio-wide minimum editor has not been verified in Stay Automation.",
          "qr minimum|minimum qr|minimum nights|minimum days|minimum required|minimum stay|length of stay|short extension|qr stay|first extension minimum|repeat extension minimum"),
    Topic("Stripe connections and live payment setup", "Settings → Owner & Stripe settings", "staff-signin/owner",
          "Review the property's company assignment and that company's Stripe readiness. Check that Stripe charges are enabled and the applicable payment flow is set to live for the property.",
          "stripe|stripe connection|stripe live|payment setup|company assignment|charges enabled|payouts|stripe account|payments live|stripe readiness"),
    Topic("New bookings, extensions and payments", "Bookings → Booking & Payment Guide", "staff-signin/booking-guide",
          "Use the guide for new bookings, processing an extension, extra charges, or ACH and Zelle instructions.",
          "booking guide|payment guide|new booking|approve booking|collect payment|payment link|ach|zelle|extra charge|pet fee|extend reservation|process extension"),
    Topic("Monday Special", "Bookings → Monday Special", "monday-special",
          "Select an owner to review the Monday–Wednesday special, its eligible properties and timing.",
          "monday|monday special|monday discount", True),
    Topic("Thursday Special", "Bookings → Thursday Special", "thursday-special",
          "Select an owner to review the Thursday–Saturday special, its eligible properties and timing.",
          "thursday|thursday special|thursday discount", True),
    Topic("Guest Journey Log", "Bookings → Guest Journey Log", "staff-signin/journey-log",
          "Open the Guest Journey Log for QR visits, the path guests chose, and progress through the booking or extension flow.",
          "qr clicks|qr scans|qr tracking|journey log|guest journey|funnel|conversion"),
    Topic("Guest questions and AI rules", "Tools → Guest questions & AI rules", "ai-rework",
          "Find the guest-question report and AI rules work here. The Complaint Analyzer is also under Tools.",
          "ai rework|guest questions|ai rules|guest messaging|knowledge base|inbox"),
    Topic("Direct booking website", "Bookings → Direct booking website", "https://atlantatemporaryhousing.com/",
          "Open the public site guests use to find a home and send a booking request.",
          "public site|direct booking site|direct booking website|map search|new reservation website"),
    Topic("Open Extend My Stay (QR)", "Bookings → Extend My Stay (QR)", "https://extend.atlantatemporaryhousing.com/extend/kurt",
          "Open Kurt’s QR guest page here, or choose Mike’s QR guest page from Bookings.",
          "qr link|qr website|qr portal|guest extension portal|extend my stay"),
    Topic("Complaint Analyzer", "Tools → Complaint Analyzer", "https://hostaway-complaint-analyzer.onrender.com/",
          "Open the tool for reviewing recurring guest complaints.",
          "complaint|complaints|complaint analyzer|analyze complaints"),
    Topic("Thanksgiving, Christmas and New Year’s Day blocks", "Tools → Activity log", "events",
          "The Holiday Blocker checks Hostaway for arrivals and departures on Thanksgiving, Christmas Day and New Year’s Day. It restricts arrivals on a holiday checkout date and departures on a holiday arrival date to prevent same-day turnovers. Check the Hostaway calendar for the affected property.",
          "holiday blocker|thanksgiving|christmas|new year|january 1|holiday block|holiday turnover"),
    Topic("Initial-stay monthly discount", "Tools → Activity log", "events",
          "Stay Automation reconciles the Hostaway monthly discount against the initial booked stay. The listing disclosure describes the 10% discount for an initial reservation of 30 nights or more. Check the reservation in Hostaway for the discount applied there.",
          "monthly discount|30 night discount|30 day discount|listing disclosure|initial booking discount"),
    Topic("Activity log", "Tools → Activity log", "events",
          "Check recent events and errors when you need to see what Stay Automation did.",
          "activity log|audit|history|debug|troubleshoot|error log|what happened|automation ran"),
    Topic("Lock automation settings", "Settings → Lock automation", "setup?section=locks",
          "Review guest-code installation and removal timing and lock automation defaults.",
          "lock timing|code timing|install time|remove time|lock automation|guest access settings"),
    Topic("Temperature and thermostat settings", "Settings → Thermostat automation", "setup?section=thermostats",
          "Review occupied and vacant setpoints, daily temperature checks and optional Honeywell Lyric thermostats.",
          "thermostat|temperature|setpoint|daily reset|honeywell|lyric|resideo|ntc|climate"),
    Topic("Staff alert recipients", "Settings → Alert recipients", "staff#alert-recipients",
          "Choose who receives alerts and which alerts they receive. Use the recipient test to check delivery.",
          "alert recipient|who gets alerts|notification recipient|low battery email|alert phone", True),
    Topic("Alert email delivery", "Settings → Alert delivery", "setup?section=alerts",
          "Review the outgoing email settings and use Send test alert to check delivery.",
          "smtp|email setup|test alert|email delivery|alert delivery|mail server|email password"),
    Topic("Home Assistant and Hostaway connections", "Settings → Connections", "setup?section=connections",
          "Check the Home Assistant connection, last Hostaway sync, and webhook status. Use Sync now in the header for an immediate owner-specific or full sync.",
          "hostaway connection|home assistant connection|sync|webhook|not syncing|connections|connect hostaway"),
)


def find_topics(question: str) -> list[Topic]:
    words = " " + " ".join(re.findall(r"[a-z0-9]+", question.lower())) + " "
    ranked = []
    for topic in TOPICS:
        matches = [phrase for phrase in topic.keywords.split("|") if f" {phrase} " in words]
        if matches:
            ranked.append((max(phrase.count(" ") + 1 for phrase in matches) * 2 + len(matches), topic))
    ranked.sort(key=lambda item: item[0], reverse=True)
    if not ranked:
        return []
    return [topic for _, topic in ranked[:3]]
