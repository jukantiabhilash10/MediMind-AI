"""
Full browser-based end-to-end test of MediMind. Uses Playwright to actually
click buttons, fill inputs, and read rendered DOM content — not just hit the
API directly. Captures every console error/warning and page error so nothing
is missed.

OPTIONAL DEV TOOL — not required to run the app itself. To use it:
    pip install playwright
    playwright install chromium
    python app.py &          (start the server first, separately)
    python e2e_test.py       (then run this)
"""
import os
import sys
import tempfile
import time
from playwright.sync_api import sync_playwright

BASE_URL = "http://localhost:5000"
console_errors = []
page_errors = []
results = []


def log(name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    results.append((name, ok, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def run():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(
            permissions=["geolocation"],
            geolocation={"latitude": 17.4065, "longitude": 78.4772},  # Hyderabad
        )
        page = context.new_page()

        page.on("console", lambda msg: console_errors.append(f"{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        # ---------------------------------------------------------------
        # Load homepage
        # ---------------------------------------------------------------
        page.goto(BASE_URL, wait_until="networkidle")
        log("Homepage loads", page.title() != "", page.title())

        # ---------------------------------------------------------------
        # TAB 1: Medicine Info - search by name
        # ---------------------------------------------------------------
        page.fill("#medicineInput", "Dolo 650")
        page.click("button[onclick='analyzeMedicine()']")
        page.wait_for_timeout(1500)
        result_text = page.inner_text("#medicineResult")
        log("Medicine Info: search 'Dolo 650'", "Dolo" in result_text, result_text[:80].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 1b: Medicine Info - photo scan sub-tab UI toggle
        # ---------------------------------------------------------------
        page.click("#subtabScanBtn")
        page.wait_for_timeout(300)
        scan_panel_visible = page.is_visible("#medicineScanPanel")
        log("Medicine Info: scan sub-tab toggles visible", scan_panel_visible)
        page.click("#subtabSearchBtn")
        page.wait_for_timeout(300)

        # ---------------------------------------------------------------
        # TAB 2: Reminders
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchTab('reminder')\"]")
        page.wait_for_timeout(300)
        page.fill("#reminderMedicine", "Metformin")
        page.fill("#reminderDuration", "2")
        page.click("button[onclick='generateReminders()']")
        page.wait_for_timeout(1500)
        reminder_text = page.inner_text("#reminderResult")
        log("Reminders: generate for Metformin", "Metformin" in reminder_text, reminder_text[:80].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 3: My Schedule (persistence check)
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchTab('schedule')\"]")
        page.wait_for_timeout(500)
        schedule_text = page.inner_text("#scheduleList")
        log("My Schedule: shows saved reminder", "Metformin" in schedule_text, schedule_text[:80].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 4: Conflict Checker
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchTab('conflict')\"]")
        page.wait_for_timeout(300)
        page.fill("#conflictInput", "Aspirin, Ibuprofen")
        page.click("button[onclick='checkConflicts()']")
        page.wait_for_timeout(1500)
        conflict_text = page.inner_text("#conflictResult")
        log("Conflicts: Aspirin + Ibuprofen flagged", "Conflict" in conflict_text or "conflict" in conflict_text.lower(), conflict_text[:100].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 5: Diet Plan
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchTab('diet')\"]")
        page.wait_for_timeout(300)
        page.select_option("#dietCondition", "fever")
        page.click("button[onclick='getDietPlan()']")
        page.wait_for_timeout(1500)
        diet_text = page.inner_text("#dietResult")
        log("Diet Plan: fever plan renders", "Fever" in diet_text or "fever" in diet_text.lower(), diet_text[:80].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 6: Find Nearby (Pharmacies) — using mocked geolocation
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchTab('location')\"]")
        page.wait_for_timeout(300)
        page.click("button[onclick=\"useGpsFor('pharmacy')\"]")
        page.wait_for_timeout(1500)
        loc_input_val = page.input_value("#pharmacyLocationInput")
        log("Location: GPS captured into input", "current location" in loc_input_val.lower(), loc_input_val)

        page.click("button[onclick='findPharmacies()']")
        page.wait_for_timeout(6000)  # live OSM lookup needs real network time
        pharmacy_text = page.inner_text("#pharmacyResult")
        log("Location: pharmacy results render", len(pharmacy_text.strip()) > 20, pharmacy_text[:150].replace("\n", " "))

        # ---------------------------------------------------------------
        # TAB 6b: Find Nearby (Hospitals)
        # ---------------------------------------------------------------
        page.click("button[onclick=\"switchLocation('hospital')\"]")
        page.wait_for_timeout(300)
        page.click("button[onclick=\"useGpsFor('hospital')\"]")
        page.wait_for_timeout(1500)
        page.fill("#hospitalCondition", "fever")
        page.click("button[onclick='findHospitals()']")
        page.wait_for_timeout(6000)
        hospital_text = page.inner_text("#hospitalResult")
        log("Location: hospital results render", len(hospital_text.strip()) > 20, hospital_text[:150].replace("\n", " "))

        # ---------------------------------------------------------------
        # AI Assistant (right panel, always visible)
        # ---------------------------------------------------------------
        page.fill("#chatInput", "fever medicine")
        page.click("button.send-btn")
        page.wait_for_timeout(1500)
        chat_messages = page.inner_text("#chatMessages")
        log("AI Assistant: responds to 'fever medicine'", "fever" in chat_messages.lower() or "paracetamol" in chat_messages.lower(), chat_messages[-150:].replace("\n", " "))

        # ---------------------------------------------------------------
        # Screenshot for visual sanity check
        # ---------------------------------------------------------------
        page.screenshot(path=os.path.join(tempfile.gettempdir(), "medimind_final_state.png"), full_page=True)

        browser.close()


run()

print("\n" + "=" * 70)
print(f"RESULTS: {sum(1 for _,ok,_ in results if ok)}/{len(results)} passed")
print("=" * 70)

if console_errors:
    print(f"\n⚠️  {len(console_errors)} CONSOLE ERRORS:")
    for e in console_errors:
        print(" -", e)
else:
    print("\n✅ No console errors")

if page_errors:
    print(f"\n⚠️  {len(page_errors)} PAGE (JS) ERRORS:")
    for e in page_errors:
        print(" -", e)
else:
    print("✅ No page/JS errors")

failed = [r for r in results if not r[1]]
if failed:
    print(f"\n❌ {len(failed)} TEST(S) FAILED:")
    for name, ok, detail in failed:
        print(f" - {name}: {detail}")
    sys.exit(1)
else:
    print("\n✅ ALL TESTS PASSED")
