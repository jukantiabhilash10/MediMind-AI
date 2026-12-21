from flask import Flask, render_template, request, jsonify
import base64
import io
from datetime import datetime, timedelta
import json
import re
import requests
import os
import math
import logging
import pathlib
import sqlite3
from difflib import get_close_matches

# Load a local .env file first (handy on a dev machine; on a host like
# Render/Railway you set real environment variables instead).
try:
    from dotenv import load_dotenv
    load_dotenv(pathlib.Path(__file__).resolve().parent / '.env')
except ImportError:
    pass

try:
    from PIL import Image, ImageOps
    import pytesseract
    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False

OCR_ENGINE_READY = False  # True only if the Tesseract *binary* is actually runnable
OCR_ENGINE_HELP = ("Photo scanning needs the Tesseract OCR engine installed on the server. "
                   "Install Tesseract and make sure it is on your PATH "
                   "(Windows: https://github.com/UB-Mannheim/tesseract/wiki ; "
                   "Ubuntu/Debian: sudo apt install tesseract-ocr ; macOS: brew install tesseract), "
                   "or set the TESSERACT_CMD environment variable to the full path of tesseract. "
                   "Searching by typing the medicine name works without OCR.")


def _configure_tesseract():
    """Configure pytesseract binary path (honoring TESSERACT_CMD first, then
    PATH, then common OS default install paths such as Windows Program Files)
    and check whether the Tesseract binary is actually runnable."""
    if not OCR_AVAILABLE:
        return False
    import shutil
    _cmd = os.environ.get('TESSERACT_CMD', '').strip()
    if not _cmd and not shutil.which('tesseract'):
        # Common default install locations (the Windows installer does not add itself to PATH)
        for _cand in (r'C:\Program Files\Tesseract-OCR\tesseract.exe',
                      r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
                      '/opt/homebrew/bin/tesseract', '/usr/local/bin/tesseract'):
            if os.path.exists(_cand):
                _cmd = _cand
                break
    if _cmd:
        pytesseract.pytesseract.tesseract_cmd = _cmd
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


OCR_ENGINE_READY = _configure_tesseract()

# ---------------------------------------------------------------------------
# Environment-based configuration. Every value has a safe default so the app
# still runs with zero setup for local development, but production deploys
# (Docker, Heroku, Railway, Render, etc.) can override anything via env vars.
# ---------------------------------------------------------------------------
ENV = os.environ.get('FLASK_ENV', 'production')  # 'development' or 'production'

DEBUG = os.environ.get('FLASK_DEBUG', 'false').strip().lower() in ('1', 'true', 'yes')
HOST = os.environ.get('HOST', '0.0.0.0')
PORT = int(os.environ.get('PORT', 5000))
SECRET_KEY = os.environ.get('SECRET_KEY')

logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger('medimind')

app = Flask(__name__)

if SECRET_KEY:
    app.secret_key = SECRET_KEY
else:
    # No sessions/flash messages are used today, but Flask expects a key to
    # exist for anything that touches signing (e.g. future CSRF/session use).
    # Generating a random one per-process is fine for a stateless API like
    # this; set SECRET_KEY explicitly if you ever add server-side sessions.
    app.secret_key = os.urandom(32)
    if not DEBUG:
        logger.info("SECRET_KEY not set via environment — using a random per-process key (fine unless you add sessions).")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'medimind_medicines.db')

TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates', 'index.html')
TEMPLATE_AVAILABLE = os.path.exists(TEMPLATE_PATH)
if not TEMPLATE_AVAILABLE:
    logger.error("templates/index.html was NOT found. Expected at: %s", TEMPLATE_PATH)
    logger.error("index.html must be inside a folder named 'templates' next to app.py.")

if OCR_AVAILABLE and not OCR_ENGINE_READY:
    logger.warning("Tesseract OCR engine not found - photo scanning disabled. %s", OCR_ENGINE_HELP)

DB_AVAILABLE = os.path.exists(DB_PATH)
if not DB_AVAILABLE:
    logger.warning("=" * 70)
    logger.warning("medimind_medicines.db was NOT found next to app.py")
    logger.warning(f"Expected at: {DB_PATH}")
    logger.warning("Medicine search, reminders, conflict checking, and the AI assistant's")
    logger.warning("medicine lookups will all report 'not found' until this file is present.")
    logger.warning("=" * 70)
else:
    _size_mb = os.path.getsize(DB_PATH) / 1024 / 1024
    logger.info(f"medimind_medicines.db found ({_size_mb:.1f} MB) at {DB_PATH}")


def get_db():
    """Open a read-only connection to the medicine database. Returns None
    (graceful degradation, never raises) if the file is missing or fails to
    open for any reason. Opened in SQLite's read-only URI mode so a bug can
    never accidentally corrupt the shipped reference data."""
    if not os.path.exists(DB_PATH):
        return None
    try:
        db_uri = pathlib.Path(DB_PATH).as_uri() + '?mode=ro'
        conn = sqlite3.connect(db_uri, uri=True, timeout=8)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.error(f"Failed to open medicine database: {e}")
        return None


def _profile_row_to_dict(row):
    """Convert a clinical_profiles row into the medicine dict shape the
    frontend expects. Unverified profiles (uses/side-effects only, no
    hand-checked dosing) get honest placeholder text instead of fabricated
    numbers."""
    verified = bool(row['verified'])
    uses_list = json.loads(row['uses']) if row['uses'] else []
    conflicts_list = json.loads(row['conflicts_with']) if row['conflicts_with'] else []

    return {
        "name": row['name'],
        "generic_name": row['generic_name'] or row['name'],
        "uses": row['description'] or (", ".join(uses_list) if uses_list else "Information not available"),
        "dosage": row['dosage'] or "Not verified in our database yet — follow your prescription label or ask your pharmacist",
        "side_effects": row['side_effects'] if verified else (
            ", ".join(json.loads(row['side_effects'])) if row['side_effects'] else "Not available"),
        "precautions": "Always follow your doctor's instructions and report unusual symptoms" if not verified else "See side effects and usage notes above; always follow your doctor's guidance",
        "conditions": uses_list if uses_list else ([row['category']] if row['category'] else []),
        "frequency": row['frequency'] or "As prescribed by your doctor",
        "timing": row['timing'] or "Follow your prescription label",
        "category": row['category'] or "General",
        "prescription_required": bool(row['prescription_required']),
        "conflicts_with": conflicts_list,
        "image": row['image'] or "https://images.unsplash.com/photo-1584308666744-24d5c474f2ae?w=500",
        "verified": verified,
        "generic_key": row['generic_key'],
    }


def find_medicine(query):
    """Look up a medicine by brand name (any market, including Arabic aliases)
    OR generic name. Returns a normalized dict (see _profile_row_to_dict) or
    None if nothing matches. Brand matches are enriched with the linked
    clinical profile when one exists."""
    if not query or not str(query).strip():
        return None
    conn = get_db()
    if conn is None:
        return None

    try:
        query_lower = query.lower().strip()
        query_stripped = query.strip()
        cur = conn.cursor()

        # 1) Try a direct generic-name match first (covers "paracetamol", "azithromycin", etc.)
        cur.execute("SELECT * FROM clinical_profiles WHERE generic_key = ? LIMIT 1", (query_lower,))
        row = cur.fetchone()
        if row:
            return _profile_row_to_dict(row)

        # 2) Try a brand-name substring match across ALL markets (English or local
        #    alias e.g. Arabic). Prefer names that START WITH the query (e.g.
        #    "Dolo 650 Tablet") over a coincidental mid-string match.
        cur.execute("""
            SELECT * FROM brand_medicines
            WHERE brand_name_lower LIKE ? OR brand_name_local LIKE ?
            ORDER BY (CASE WHEN brand_name_lower LIKE ? THEN 0 ELSE 1 END), LENGTH(brand_name) ASC
            LIMIT 1
        """, (f"%{query_lower}%", f"%{query_stripped}%", f"{query_lower}%"))
        brand = cur.fetchone()

        if not brand:
            # 3) Fall back to a partial/fuzzy generic-name match
            cur.execute("SELECT * FROM clinical_profiles WHERE generic_key LIKE ? LIMIT 1", (f"%{query_lower}%",))
            row = cur.fetchone()
            if row:
                return _profile_row_to_dict(row)
            return None

        # Brand found - see if it links to a verified/clinical profile
        if brand['generic_key']:
            cur.execute("SELECT * FROM clinical_profiles WHERE generic_key = ? LIMIT 1", (brand['generic_key'],))
            profile_row = cur.fetchone()
        else:
            profile_row = None

        if profile_row:
            result = _profile_row_to_dict(profile_row)
            result['name'] = brand['brand_name']  # show the specific brand the user searched
            result['manufacturer'] = brand['manufacturer']
            result['pack_or_route'] = brand['pack_or_route']
            result['market'] = brand['market']
            result['local_name'] = brand['brand_name_local']
            return result

        # Brand exists in our catalog but has no linked clinical profile yet -
        # surface what we genuinely know (composition/manufacturer) rather than
        # inventing dosage or safety data.
        composition = brand['composition1'] or ''
        if brand['composition2']:
            composition += f" + {brand['composition2']}"

        return {
            "name": brand['brand_name'],
            "generic_name": composition.strip() or "Not listed",
            "uses": f"Contains {composition.strip()}. Detailed clinical information for this specific brand isn't in our verified database yet.",
            "dosage": "Not verified in our database yet — follow your prescription label or ask your pharmacist",
            "side_effects": "Not available for this specific brand — consult your pharmacist or the package insert",
            "precautions": "Always follow your doctor's or pharmacist's instructions for this medicine",
            "conditions": [],
            "frequency": "As prescribed by your doctor",
            "timing": "Follow your prescription label",
            "category": brand['category'] or "General",
            "prescription_required": True,
            "conflicts_with": [],
            "image": "https://images.unsplash.com/photo-1584308666744-24d5c474f2ae?w=500",
            "verified": False,
            "generic_key": brand['generic_key'],
            "manufacturer": brand['manufacturer'],
            "pack_or_route": brand['pack_or_route'],
            "market": brand['market'],
            "local_name": brand['brand_name_local'],
        }
    except sqlite3.Error as e:
        logger.error(f"Database error in find_medicine('{query}'): {e}")
        return None
    finally:
        conn.close()


def search_brand_candidates(text, limit=5):
    """Search the ~279k multi-market brand-name catalog (India + Egypt) for
    names contained in the given OCR text. Used by the photo-scan endpoint.
    Tries progressively shorter candidate phrases so multi-word brand names
    (e.g. 'Augmentin 625 Duo') still match even with imperfect OCR."""
    conn = get_db()
    if conn is None:
        return []
    try:
        cur = conn.cursor()
        words = re.findall(r"[A-Za-z0-9]+", text)
        candidates = []
        # Try 3-word, then 2-word, then 1-word windows, longest first
        for window in (3, 2, 1):
            for i in range(len(words) - window + 1):
                phrase = " ".join(words[i:i + window])
                if len(phrase) >= 4:
                    candidates.append(phrase)

        seen_ids = set()
        matches = []
        for phrase in candidates:
            phrase_lower = phrase.lower()
            cur.execute("""
                SELECT * FROM brand_medicines
                WHERE brand_name_lower LIKE ?
                ORDER BY (CASE WHEN brand_name_lower LIKE ? THEN 0 ELSE 1 END), LENGTH(brand_name) ASC
                LIMIT 3
            """, (f"%{phrase_lower}%", f"{phrase_lower}%"))
            for row in cur.fetchall():
                if row['id'] not in seen_ids:
                    seen_ids.add(row['id'])
                    matches.append((phrase, row))
            if len(matches) >= limit:
                break
        return matches[:limit]
    except sqlite3.Error as e:
        logger.error(f"Database error in search_brand_candidates: {e}")
        return []
    finally:
        conn.close()


def get_all_generic_keys():
    """Return every generic_key in clinical_profiles, for fuzzy OCR matching."""
    conn = get_db()
    if conn is None:
        return []
    try:
        cur = conn.cursor()
        cur.execute("SELECT generic_key FROM clinical_profiles")
        return [row['generic_key'] for row in cur.fetchall()]
    except sqlite3.Error as e:
        logger.error(f"Database error in get_all_generic_keys: {e}")
        return []
    finally:
        conn.close()


CONDITION_MEDICINES = {
    "fever": ["Paracetamol", "Dolo 650", "Ibuprofen"],
    "cold": ["Cetirizine", "Paracetamol"],
    "headache": ["Paracetamol", "Ibuprofen", "Aspirin"],
    "acidity": ["Omeprazole", "Pantoprazole"],
    "allergy": ["Cetirizine"],
    "infection": ["Azithromycin", "Amoxicillin"],
    "diabetes": ["Metformin"],
    "pain": ["Ibuprofen", "Paracetamol", "Aspirin"],
    "diarrhea": ["ORS"],
    "hypertension": ["Losartan"],
    "cholesterol": ["Atorvastatin"],
    "cough": ["Ambroxol"],
    "vitamin deficiency": ["Vitamin D3"],
    "thyroid": ["Levothyroxine"],
    "anxiety": ["Sertraline", "Escitalopram"],
    "insomnia": ["Zolpidem", "Trazodone"],
    "asthma": ["Montelukast", "Salbutamol"],
    "eczema": ["Hydroxyzine"],
    "anemia": ["Iron Supplements", "Folic Acid"],
    "osteoporosis": ["Calcium Carbonate", "Vitamin D3"],
    "arthritis": ["Ibuprofen", "Tramadol"],
    "uti": ["Nitrofurantoin", "Ciprofloxacin"],
}

# Diet recommendations by condition
DIET_PLANS = {
    "fever": {
        "foods_to_eat": ["Warm water", "Fresh fruits (oranges, apples)", "Vegetable soup", "Ginger tea", "Light khichdi", "Coconut water", "Honey with warm water"],
        "foods_to_avoid": ["Oily/fried foods", "Spicy food", "Cold drinks", "Junk food", "Heavy meals"],
        "tips": "Stay hydrated, eat light meals, rest well, monitor temperature"
    },
    "cold": {
        "foods_to_eat": ["Warm soups", "Ginger tea", "Turmeric milk", "Garlic", "Citrus fruits", "Warm water with honey", "Steam inhalation"],
        "foods_to_avoid": ["Ice cream", "Cold beverages", "Dairy products (excessive)", "Fried foods"],
        "tips": "Drink warm fluids frequently, get adequate rest, gargle with warm salt water"
    },
    "acidity": {
        "foods_to_eat": ["Bananas", "Melons", "Oatmeal", "Green vegetables", "Ginger", "Aloe vera juice", "Coconut water"],
        "foods_to_avoid": ["Spicy foods", "Citrus fruits", "Tomatoes", "Chocolate", "Coffee", "Alcohol", "Carbonated drinks"],
        "tips": "Eat smaller frequent meals, avoid lying down after eating, elevate head while sleeping"
    },
    "diabetes": {
        "foods_to_eat": ["Whole grains", "Green leafy vegetables", "Lean protein", "Nuts", "Low-fat dairy", "Legumes", "Bitter gourd"],
        "foods_to_avoid": ["White rice", "Sugary foods", "Refined carbs", "Sweetened beverages", "Processed foods"],
        "tips": "Monitor blood sugar regularly, eat at fixed times, exercise daily, portion control"
    },
    "diarrhea": {
        "foods_to_eat": ["ORS", "Bananas", "Rice", "Toast", "Buttermilk", "Curd", "Boiled potatoes", "Clear soups"],
        "foods_to_avoid": ["Oily foods", "Spicy foods", "Milk", "Raw vegetables", "Caffeine", "Alcohol"],
        "tips": "Stay hydrated with ORS, eat bland foods, maintain hygiene, rest adequately"
    },
    "headache": {
        "foods_to_eat": ["Water (stay hydrated)", "Almonds", "Spinach", "Bananas", "Ginger tea", "Peppermint", "Fish (omega-3)"],
        "foods_to_avoid": ["Alcohol", "Caffeine (if sensitive)", "Processed meats", "Aged cheese", "Chocolate (if trigger)"],
        "tips": "Stay hydrated, maintain regular meal times, get adequate sleep, manage stress"
    },
    "allergy": {
        "foods_to_eat": ["Vitamin C rich foods", "Turmeric", "Ginger", "Green tea", "Probiotics (yogurt)", "Quercetin foods (apples, onions)"],
        "foods_to_avoid": ["Known allergens", "Processed foods", "Excess sugar", "Dairy (if sensitive)"],
        "tips": "Identify and avoid triggers, keep environment clean, stay hydrated"
    },
    "hypertension": {
        "foods_to_eat": ["Leafy greens", "Bananas", "Beetroot", "Oats", "Garlic", "Low-fat dairy", "Berries"],
        "foods_to_avoid": ["Excess salt/pickles", "Processed/packaged foods", "Red meat", "Alcohol", "Excess caffeine"],
        "tips": "Reduce salt intake, monitor BP regularly, exercise daily, manage stress, maintain a healthy weight"
    },
    "cholesterol": {
        "foods_to_eat": ["Oats and whole grains", "Nuts (almonds, walnuts)", "Fatty fish (salmon, mackerel)", "Olive oil", "Leafy greens", "Beans and legumes", "Apples and citrus fruits"],
        "foods_to_avoid": ["Fried and fast food", "Red/processed meat", "Full-fat dairy", "Baked goods with trans fats", "Excess butter/ghee"],
        "tips": "Choose grilled or steamed over fried, read labels for trans fats, stay active most days, follow up with lipid profile tests as advised"
    },
    "thyroid": {
        "foods_to_eat": ["Iodine-rich foods (iodized salt, seafood)", "Selenium-rich foods (brazil nuts, eggs)", "Fruits and vegetables", "Whole grains", "Lean protein"],
        "foods_to_avoid": ["Excess raw cruciferous vegetables (cabbage, broccoli) in very large amounts", "Highly processed foods", "Excess soy in some cases"],
        "tips": "Take thyroid medication on an empty stomach as prescribed, wait 30-60 minutes before eating, get levels checked regularly, avoid taking calcium/iron supplements at the same time as thyroid medicine"
    },
    "pcos": {
        "foods_to_eat": ["High-fiber vegetables", "Whole grains", "Lean protein", "Healthy fats (nuts, olive oil)", "Cinnamon", "Low-glycemic fruits (berries, apples)"],
        "foods_to_avoid": ["Refined sugar and sweets", "White bread and refined carbs", "Sugary drinks", "Fried foods", "Excess dairy (if sensitive)"],
        "tips": "Favor low-glycemic-index foods, maintain regular meal timing, combine diet with regular exercise, follow up with a gynecologist/endocrinologist"
    },
    "anemia": {
        "foods_to_eat": ["Iron-rich foods (spinach, lentils, red meat)", "Vitamin C foods (citrus, amla) to boost iron absorption", "Beetroot", "Dates", "Fortified cereals", "Eggs"],
        "foods_to_avoid": ["Tea/coffee immediately after meals (reduces iron absorption)", "Excess calcium supplements with iron-rich meals"],
        "tips": "Pair iron-rich foods with vitamin C, avoid tea/coffee right after meals, get hemoglobin levels checked periodically"
    },
    "kidney disease": {
        "foods_to_eat": ["Cauliflower", "Red bell peppers", "Cabbage", "Apples", "Egg whites (as advised)", "Olive oil"],
        "foods_to_avoid": ["High-sodium foods", "Processed/packaged foods", "Bananas and oranges (if potassium-restricted)", "Dairy in excess (if phosphorus-restricted)", "Excess protein without medical guidance"],
        "tips": "Follow a renal diet strictly as prescribed by a nephrologist/dietitian since restrictions vary widely by stage of kidney disease, monitor fluid intake as advised"
    },
    "gout": {
        "foods_to_eat": ["Low-fat dairy", "Cherries", "Whole grains", "Vegetables", "Water (plenty)", "Coffee (in moderation, if tolerated)"],
        "foods_to_avoid": ["Organ meats", "Red meat (excess)", "Shellfish", "Alcohol (especially beer)", "Sugary drinks with high-fructose corn syrup"],
        "tips": "Stay well hydrated, limit purine-rich foods during flares, maintain a healthy weight, follow up with a doctor for uric acid monitoring"
    },
    "arthritis": {
        "foods_to_eat": ["Fatty fish (omega-3)", "Turmeric", "Leafy greens", "Nuts", "Olive oil", "Berries"],
        "foods_to_avoid": ["Fried foods", "Excess sugar", "Processed/red meat", "Excess alcohol"],
        "tips": "Maintain a healthy weight to reduce joint stress, stay gently active, apply heat/cold as advised, consult a rheumatologist for persistent pain"
    },
    "pregnancy": {
        "foods_to_eat": ["Folate-rich foods (leafy greens, lentils)", "Iron-rich foods", "Dairy or calcium-fortified foods", "Lean protein", "Fruits and vegetables", "Whole grains"],
        "foods_to_avoid": ["Raw/undercooked meat and eggs", "Unpasteurized dairy", "High-mercury fish", "Excess caffeine", "Alcohol"],
        "tips": "Take prenatal vitamins as prescribed, stay hydrated, eat small frequent meals for nausea, attend all antenatal check-ups"
    },
    "constipation": {
        "foods_to_eat": ["High-fiber foods (whole grains, fruits, vegetables)", "Prunes and figs", "Flaxseeds", "Plenty of water", "Yogurt/probiotics"],
        "foods_to_avoid": ["Excess processed/refined foods", "Excess dairy (if it worsens symptoms)", "Low-fiber fast food"],
        "tips": "Increase fiber gradually to avoid bloating, stay well hydrated, keep physically active, maintain a regular bathroom routine"
    },
    "ibs": {
        "foods_to_eat": ["Soluble fiber (oats, bananas)", "Well-cooked vegetables", "Lean protein", "Peppermint tea"],
        "foods_to_avoid": ["High-FODMAP foods (onion, garlic, certain beans) if triggering", "Fried/fatty foods", "Excess caffeine", "Carbonated drinks"],
        "tips": "Keep a food diary to identify personal triggers, eat smaller frequent meals, manage stress, consult a doctor or dietitian for a structured elimination diet"
    },
    "gastritis": {
        "foods_to_eat": ["Bananas", "Oatmeal", "Non-citrus fruits", "Lean protein", "Rice", "Herbal teas (chamomile, ginger)"],
        "foods_to_avoid": ["Spicy foods", "Citrus and tomato-based foods", "Alcohol", "Coffee", "Fried and fatty foods"],
        "tips": "Eat smaller, more frequent meals, avoid lying down right after eating, avoid NSAIDs unless prescribed, consult a doctor if pain persists"
    },
    "migraine": {
        "foods_to_eat": ["Water (stay well hydrated)", "Magnesium-rich foods (nuts, seeds, leafy greens)", "Regular balanced meals", "Ginger tea"],
        "foods_to_avoid": ["Aged cheese", "Processed/cured meats", "Alcohol (especially red wine)", "Excess caffeine or caffeine withdrawal", "Artificial sweeteners (if a trigger)"],
        "tips": "Keep a headache diary to identify food triggers, maintain regular meal and sleep schedules, stay hydrated, manage stress"
    },
    "acne": {
        "foods_to_eat": ["Fruits and vegetables", "Whole grains", "Fatty fish (omega-3)", "Zinc-rich foods (nuts, seeds)", "Plenty of water"],
        "foods_to_avoid": ["High-glycemic foods (sugary snacks, white bread)", "Excess dairy (if it worsens symptoms)", "Fried/greasy foods"],
        "tips": "Maintain a consistent skincare routine alongside diet, stay hydrated, avoid picking at skin, consult a dermatologist for persistent acne"
    },
    "osteoporosis": {
        "foods_to_eat": ["Calcium-rich foods (dairy, sesame seeds, ragi)", "Vitamin D sources (sunlight, fortified foods)", "Leafy greens", "Nuts"],
        "foods_to_avoid": ["Excess caffeine", "Excess salt", "Excess alcohol", "Sugary sodas (linked to lower bone density)"],
        "tips": "Get regular weight-bearing exercise, ensure adequate sunlight exposure for vitamin D, get bone density checked as advised by your doctor"
    },
    "uti": {
        "foods_to_eat": ["Plenty of water", "Cranberries/cranberry juice (unsweetened)", "Vitamin C foods", "Probiotics (yogurt)"],
        "foods_to_avoid": ["Caffeine", "Alcohol", "Spicy foods", "Sugary drinks"],
        "tips": "Stay very well hydrated, urinate frequently and after intercourse, maintain good hygiene, complete the full antibiotic course if prescribed"
    },
    "fatty liver": {
        "foods_to_eat": ["Vegetables and fruits", "Whole grains", "Lean protein", "Healthy fats (olive oil, nuts)", "Green tea"],
        "foods_to_avoid": ["Alcohol", "Sugary foods and drinks", "Fried/fatty foods", "Refined carbohydrates"],
        "tips": "Aim for gradual weight loss if overweight, exercise regularly, avoid alcohol completely, follow up with liver function tests as advised"
    },
    "heart disease": {
        "foods_to_eat": ["Fatty fish (omega-3)", "Whole grains", "Vegetables and fruits", "Nuts and seeds", "Olive oil", "Legumes"],
        "foods_to_avoid": ["Trans fats and fried foods", "Excess salt", "Processed/red meat", "Sugary foods and drinks"],
        "tips": "Follow a heart-healthy (e.g. Mediterranean-style) eating pattern, stay physically active as cleared by your doctor, monitor blood pressure and cholesterol, take cardiac medicines exactly as prescribed"
    },
    "anxiety": {
        "foods_to_eat": ["Complex carbohydrates (whole grains)", "Omega-3 rich foods (fatty fish, walnuts)", "Leafy greens", "Herbal teas (chamomile)", "Probiotic foods (yogurt)"],
        "foods_to_avoid": ["Excess caffeine", "Alcohol", "High-sugar foods", "Excess processed food"],
        "tips": "Maintain regular meal times, limit caffeine especially later in the day, prioritize sleep, consider talking to a mental health professional if anxiety persists"
    },
    "insomnia": {
        "foods_to_eat": ["Warm milk", "Almonds", "Kiwi", "Chamomile tea", "Light dinner a few hours before bed"],
        "foods_to_avoid": ["Caffeine (afternoon/evening)", "Heavy or spicy meals close to bedtime", "Alcohol close to bedtime", "Excess sugar in the evening"],
        "tips": "Keep a consistent sleep schedule, avoid screens before bed, keep the bedroom cool and dark, consult a doctor if insomnia persists beyond a few weeks"
    },
    "asthma": {
        "foods_to_eat": ["Fruits and vegetables rich in antioxidants", "Fatty fish (omega-3)", "Vitamin D sources", "Foods rich in magnesium (nuts, leafy greens)"],
        "foods_to_avoid": ["Known food triggers/allergens", "Sulfite-containing foods (some dried fruits, wine) if sensitive", "Excess processed food"],
        "tips": "Identify and avoid personal triggers, keep rescue inhaler accessible as prescribed, maintain a healthy weight, get vaccinated against flu/pneumonia as advised"
    },
    "eczema": {
        "foods_to_eat": ["Omega-3 rich foods (fatty fish, flaxseed)", "Probiotic foods (yogurt)", "Fruits and vegetables", "Plenty of water"],
        "foods_to_avoid": ["Known food triggers/allergens", "Excess processed/sugary foods", "Alcohol (if a trigger)"],
        "tips": "Moisturize regularly, identify and avoid personal triggers, use gentle fragrance-free skin products, consult a dermatologist for flare-ups"
    },
    "menopause": {
        "foods_to_eat": ["Calcium-rich foods", "Soy foods (in moderation)", "Whole grains", "Fruits and vegetables", "Healthy fats"],
        "foods_to_avoid": ["Excess caffeine", "Spicy foods (if triggering hot flashes)", "Excess alcohol", "High-sugar foods"],
        "tips": "Stay physically active including weight-bearing exercise, ensure adequate calcium and vitamin D, dress in layers for hot flashes, discuss symptom management with your doctor"
    },
    "low immunity": {
        "foods_to_eat": ["Citrus fruits (vitamin C)", "Leafy greens", "Nuts and seeds (vitamin E, zinc)", "Yogurt/probiotics", "Garlic", "Turmeric"],
        "foods_to_avoid": ["Excess sugar", "Highly processed foods", "Excess alcohol"],
        "tips": "Prioritize sleep, stay physically active, manage stress, keep vaccinations up to date, wash hands regularly"
    },
    "weight management": {
        "foods_to_eat": ["Vegetables and fruits", "Lean protein", "Whole grains", "Healthy fats in moderation", "Plenty of water"],
        "foods_to_avoid": ["Sugary drinks", "Highly processed/fried foods", "Excess refined carbohydrates"],
        "tips": "Focus on sustainable, gradual changes rather than extreme restriction, combine balanced eating with regular physical activity, and work with a doctor or registered dietitian for a personalized plan rather than following generic targets"
    }
}

# Some sensitive topics (disordered eating, extreme weight loss) are intentionally
# NOT covered here with specific numeric targets - those require individualized
# professional guidance rather than generic app content.

# Nearby pharmacies (mock data - in production, use Google Places API)
MOCK_PHARMACIES = [
    {"name": "Apollo Pharmacy", "distance": "0.5 km", "phone": "+91-40-12345678", "hours": "24/7", "address": "Main Road, Uppal"},
    {"name": "MedPlus", "distance": "0.8 km", "phone": "+91-40-23456789", "hours": "8 AM - 11 PM", "address": "Market Street, Uppal"},
    {"name": "Wellness Forever", "distance": "1.2 km", "phone": "+91-40-34567890", "hours": "9 AM - 10 PM", "address": "Central Avenue, Uppal"},
    {"name": "Netmeds Pharmacy", "distance": "1.5 km", "phone": "+91-40-45678901", "hours": "24/7", "address": "Ring Road, Nacharam"}
]

# Nearby hospitals (mock data)
MOCK_HOSPITALS = [
    {"name": "Care Hospital", "distance": "2.1 km", "phone": "+91-40-66777777", "type": "Multi-specialty", "emergency": True},
    {"name": "Sunshine Hospital", "distance": "3.5 km", "phone": "+91-40-66888888", "type": "Multi-specialty", "emergency": True},
    {"name": "KIMS Hospital", "distance": "4.2 km", "phone": "+91-40-66999999", "type": "Super-specialty", "emergency": True},
    {"name": "Uppal Primary Health Center", "distance": "0.9 km", "phone": "+91-40-55666666", "type": "Primary Care", "emergency": False}
]

def db_missing_response():
    return jsonify({
        "success": False,
        "message": "Medicine database file (medimind_medicines.db) not found on the server. "
                   "Make sure it's placed in the same folder as app.py, then restart the server.",
        "db_missing": True
    })


@app.after_request
def set_security_headers(response):
    """Baseline security headers — cheap insurance for a real deployment,
    no extra dependency needed."""
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response


def _load_supabase_public_config():
    """Read the Supabase PUBLIC settings (project URL + publishable/anon key)
    from the environment. Returns (url, key) or (None, None) when not configured
    or when the key looks like a secret one.

    Safety guard: the key returned here is sent to every visitor's browser. If
    someone pastes the service_role / secret key by mistake it would hand out
    full database access, so we detect that and refuse to serve it."""
    url = (os.environ.get('SUPABASE_URL') or '').strip().rstrip('/')
    key = (os.environ.get('SUPABASE_ANON_KEY') or '').strip()
    if not url or not key:
        return None, None
    if not url.startswith('https://') and not url.startswith('http://localhost'):
        logger.error("SUPABASE_URL must start with https:// — cloud sync disabled.")
        return None, None
    if key.startswith('sb_secret_'):
        logger.error("SUPABASE_ANON_KEY holds a SECRET key (sb_secret_...). Refusing to expose it. "
                     "Use the publishable/anon key instead — cloud sync disabled.")
        return None, None
    if key.count('.') == 2:  # legacy JWT-style key: check its role claim
        try:
            payload = key.split('.')[1]
            payload += '=' * (-len(payload) % 4)
            role = json.loads(base64.urlsafe_b64decode(payload)).get('role')
            if role == 'service_role':
                logger.error("SUPABASE_ANON_KEY holds the service_role key. Refusing to expose it. "
                             "Use the anon/publishable key instead — cloud sync disabled.")
                return None, None
        except Exception:
            pass  # not decodable -> let Supabase itself reject it if it's wrong
    return url, key


SUPABASE_URL, SUPABASE_ANON_KEY = _load_supabase_public_config()
if SUPABASE_URL:
    logger.info("Supabase cloud sync ENABLED (%s)", SUPABASE_URL)
else:
    logger.info("Supabase not configured — accounts/cloud sync disabled; app runs in local-only mode.")


FIND_NEARBY_MAINTENANCE = os.environ.get('FIND_NEARBY_MAINTENANCE', 'true').strip().lower() in ('1', 'true', 'yes', 'on')


@app.route('/api/config')
def public_config():
    """Public, non-secret settings the browser needs. Never put secrets here."""
    return jsonify({
        "cloud_enabled": bool(SUPABASE_URL),
        "supabase_url": SUPABASE_URL,
        "supabase_anon_key": SUPABASE_ANON_KEY,
        "find_nearby_maintenance": FIND_NEARBY_MAINTENANCE,
    })


@app.route('/health')
@app.route('/api/health')
def health_check():
    """Health check endpoint for load balancers / uptime monitors / container
    orchestrators (Docker HEALTHCHECK, Kubernetes liveness & readiness probes,
    Railway/Render/Heroku health checks all expect something like this)."""
    openai_configured = bool((os.environ.get('OPENAI_API_KEY') or '').strip())
    gemini_configured = bool((os.environ.get('GEMINI_API_KEY') or '').strip())
    return jsonify({
        "status": "ok",
        "database_available": DB_AVAILABLE,
        "ocr_available": OCR_AVAILABLE and OCR_ENGINE_READY,
        "template_available": TEMPLATE_AVAILABLE,
        "find_nearby_maintenance": FIND_NEARBY_MAINTENANCE,
        "ai_llm_enabled": openai_configured or gemini_configured,
        "ai_provider": "openai" if openai_configured else ("gemini" if gemini_configured else "rule-based"),
    }), 200


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "message": "That endpoint doesn't exist."}), 404
    # Asset-like paths (favicon, images, .js, .map ...) get a plain 404 rather than the page
    last = request.path.rsplit('/', 1)[-1]
    if '.' in last or not TEMPLATE_AVAILABLE:
        return "Not found", 404
    return render_template('index.html'), 200  # let the SPA-style frontend handle unknown routes


@app.errorhandler(500)
def server_error(e):
    # Never leak a stack trace to the client in production — Flask's debug
    # mode already won't be on, but this is the belt-and-braces version of
    # that guarantee regardless of how DEBUG ends up configured.
    logger.exception("Unhandled server error")
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "message": "Something went wrong on our end. Please try again."}), 500
    return "Something went wrong. Please try again.", 500


@app.route('/')
def home():
    if not TEMPLATE_AVAILABLE:
        return ("MediMind setup problem: templates/index.html was not found. "
                f"Expected at: {TEMPLATE_PATH}. Make sure index.html sits inside a folder "
                "named 'templates' next to app.py."), 500
    return render_template('index.html')

@app.route('/api/analyze-medicine', methods=['POST'])
def analyze_medicine():
    """Analyze medicine and return comprehensive information. Searches both
    the ~254k Indian brand-name catalog and the verified clinical profiles."""
    data = request.get_json(silent=True) or {}
    medicine_name = data.get('medicine', '').strip()

    if not medicine_name:
        return jsonify({"success": False, "message": "Please enter a medicine name"})

    if not DB_AVAILABLE:
        return db_missing_response()

    medicine_info = find_medicine(medicine_name)

    if not medicine_info:
        return jsonify({
            "success": False,
            "message": f"Medicine '{medicine_name}' not found in database. Please check spelling or try the generic name."
        })

    return jsonify({
        "success": True,
        "medicine": medicine_info
    })

@app.route('/api/get-reminders', methods=['POST'])
def get_reminders():
    """Generate smart reminder schedule based on medicine and duration"""
    data = request.get_json(silent=True) or {}
    medicine_name = data.get('medicine', '').lower().strip()

    if not medicine_name:
        return jsonify({"success": False, "message": "Please enter a medicine name"})

    if not DB_AVAILABLE:
        return db_missing_response()

    try:
        duration_days = int(data.get('duration', 5))
    except (ValueError, TypeError):
        duration_days = 5
    duration_days = max(1, min(duration_days, 30))

    start_date = data.get('start_date') or datetime.now().strftime('%Y-%m-%d')

    medicine_info = find_medicine(medicine_name)

    if not medicine_info:
        return jsonify({"success": False, "message": f"Medicine '{medicine_name}' not found. Try searching it in Medicine Info first."})

    if not medicine_info.get('verified'):
        return jsonify({
            "success": False,
            "message": f"We don't have verified dosing frequency for {medicine_info['name']} yet, so we won't guess a schedule. "
                       f"Please set reminder times based on your prescription label, or try a verified medicine like "
                       f"Paracetamol, Azithromycin, Metformin, Cetirizine, or Losartan."
        })

    # Generate reminder schedule
    reminders = []
    frequency = medicine_info.get('frequency', 'Once daily')
    timing = medicine_info.get('timing', 'Any time')
    
    # Parse frequency to determine times per day
    if 'every 6 hours' in frequency.lower() or 'four times' in frequency.lower():
        times = ['08:00 AM', '02:00 PM', '08:00 PM', '02:00 AM']
    elif 'every 8 hours' in frequency.lower() or 'three times' in frequency.lower():
        times = ['08:00 AM', '04:00 PM', '12:00 AM']
    elif 'twice' in frequency.lower():
        times = ['08:00 AM', '08:00 PM']
    else:  # Once daily
        if 'night' in timing.lower() or 'sleep' in timing.lower():
            times = ['10:00 PM']
        elif 'breakfast' in timing.lower() or 'morning' in timing.lower():
            times = ['08:00 AM']
        else:
            times = ['08:00 AM']
    
    # Generate schedule for duration
    try:
        start = datetime.strptime(start_date, '%Y-%m-%d')
    except (ValueError, TypeError):
        start = datetime.now()
    for day in range(duration_days):
        current_date = start + timedelta(days=day)
        for time in times:
            reminders.append({
                "date": current_date.strftime('%Y-%m-%d'),
                "time": time,
                "day": f"Day {day + 1}",
                "medicine": medicine_info['name'],
                "instruction": timing,
                "datetime_display": f"{current_date.strftime('%b %d, %Y')} at {time}"
            })
    
    return jsonify({
        "success": True,
        "reminders": reminders,
        "total_doses": len(reminders),
        "duration_days": duration_days,
        "medicine": medicine_info['name'],
        "frequency": frequency,
        "timing": timing
    })

def _term_matches_medicine(term, medicine):
    """Check whether a conflict term (e.g. 'NSAIDs', 'Blood thinners', 'Aspirin')
    refers to a given medicine — either by direct name/generic match (word-boundary
    checked to avoid substring false positives like 'ors' inside 'inhibitors'),
    or by drug class for well-established generic classes. Parenthetical terms
    that already name a specific drug (e.g. 'Certain antibiotics (clarithromycin)')
    are intentionally excluded from class-matching to avoid false positives
    against unrelated members of that class."""
    term_lower = term.lower()
    name = (medicine.get('name') or '').lower()
    generic_name = (medicine.get('generic_name') or '').lower()
    generic_key = (medicine.get('generic_key') or '').lower()
    category = (medicine.get('category') or '').lower()

    for candidate in (name, generic_name, generic_key):
        if not candidate:
            continue
        if re.search(r'\b' + re.escape(candidate) + r'\b', term_lower) or (
            len(term_lower) >= 4 and re.search(r'\b' + re.escape(term_lower) + r'\b', candidate)
        ):
            return True

    if '(' not in term_lower:
        for class_keyword in ['nsaid', 'blood thinner']:
            if class_keyword in term_lower and class_keyword in category:
                return True

    return False


@app.route('/api/check-conflicts', methods=['POST'])
def check_conflicts():
    """Check for medicine interaction conflicts"""
    data = request.get_json(silent=True) or {}
    medicines = [m.lower().strip() for m in data.get('medicines', []) if isinstance(m, str) and m.strip()]
    
    if len(medicines) < 2:
        return jsonify({
            "success": False,
            "message": "Please enter at least 2 medicines to check conflicts"
        })

    if not DB_AVAILABLE:
        return db_missing_response()
    
    # Find all medicines in database
    found_medicines = []
    not_found = []
    for med_name in medicines:
        info = find_medicine(med_name)
        if info:
            found_medicines.append(info)
        else:
            not_found.append(med_name)
    
    if len(found_medicines) < 2:
        return jsonify({
            "success": False,
            "message": "Could not find enough medicines in database" + (f" (not found: {', '.join(not_found)})" if not_found else "")
        })
    
    # Check for conflicts (only possible between two VERIFIED profiles, since
    # that's the only tier with hand-checked interaction data)
    conflicts = []
    warnings = []
    safe_combinations = []
    limited_data = []

    for med in found_medicines:
        if not med.get('verified'):
            limited_data.append(med['name'])

    verified_medicines = [m for m in found_medicines if m.get('verified')]

    for i, med1 in enumerate(verified_medicines):
        for med2 in verified_medicines[i+1:]:
            conflicts_with_1 = med1.get('conflicts_with', [])
            conflicts_with_2 = med2.get('conflicts_with', [])

            conflict_found = False
            matched_term = None

            for term in conflicts_with_1:
                if _term_matches_medicine(term, med2):
                    matched_term = term
                    conflict_found = True
                    break

            if not conflict_found:
                for term in conflicts_with_2:
                    if _term_matches_medicine(term, med1):
                        matched_term = term
                        conflict_found = True
                        break

            if conflict_found:
                conflicts.append({
                    "medicine1": med1['name'],
                    "medicine2": med2['name'],
                    "severity": "Moderate" if "mild" in matched_term.lower() else "High",
                    "warning": f"{med1['name']} may interact with {med2['name']} ({matched_term}). Consult your doctor.",
                    "recommendation": "Take at different times (2-4 hours apart) or consult doctor"
                })
            else:
                safe_combinations.append(f"{med1['name']} + {med2['name']}")
    
    # Add general warnings
    if any('antibiotic' in (med.get('category') or '').lower() for med in found_medicines):
        warnings.append("Taking antibiotics? Complete the full course even if you feel better.")
    
    if any('nsaid' in (med.get('category') or '').lower() for med in found_medicines):
        warnings.append("NSAIDs detected: Take with food to protect stomach.")

    if limited_data:
        warnings.append(f"Interaction data not verified yet for: {', '.join(limited_data)}. Please double-check with a pharmacist before combining.")
    
    return jsonify({
        "success": True,
        "medicines_checked": [m['name'] for m in found_medicines],
        "not_found": not_found,
        "conflicts": conflicts,
        "warnings": warnings,
        "safe_combinations": safe_combinations,
        "has_conflicts": len(conflicts) > 0,
        "recommendation": "Consult your doctor before taking these medicines together" if conflicts else "No major conflicts detected among verified medicines, but always inform your doctor about all medicines you're taking"
    })

@app.route('/api/get-diet-plan', methods=['POST'])
def get_diet_plan():
    """Get AI-based diet recommendations for a condition"""
    data = request.get_json(silent=True) or {}
    condition = (data.get('condition') or '').lower().strip()
    if not condition:
        return jsonify({
            "success": False,
            "message": "Please select a health condition"
        })
    
    # Find matching condition
    diet_plan = None
    for key, value in DIET_PLANS.items():
        if key in condition or condition in key:
            diet_plan = value
            condition_name = key.title()
            break
    
    if not diet_plan:
        return jsonify({
            "success": False,
            "message": f"Diet plan for '{condition}' not available. Try: fever, cold, acidity, diabetes, diarrhea, headache, allergy"
        })
    
    return jsonify({
        "success": True,
        "condition": condition_name,
        "diet_plan": diet_plan
    })

@app.route('/api/condition-medicines', methods=['POST'])
def condition_medicines():
    """Get medicine suggestions for a health condition"""
    data = request.get_json(silent=True) or {}
    condition = (data.get('condition') or '').lower().strip()
    if not condition:
        return jsonify({
            "success": False,
            "message": "Please select a health condition"
        })

    if not DB_AVAILABLE:
        return db_missing_response()
    
    # Find matching condition
    medicines = []
    for key, med_list in CONDITION_MEDICINES.items():
        if key in condition or condition in key:
            for med_name in med_list:
                med_info = find_medicine(med_name)
                if med_info:
                    medicines.append({
                        "name": med_info['name'],
                        "uses": med_info['uses'],
                        "dosage": med_info['dosage'],
                        "image": med_info['image'],
                        "prescription_required": med_info['prescription_required']
                    })
            break
    
    if not medicines:
        return jsonify({
            "success": False,
            "message": f"No medicine suggestions found for '{condition}'"
        })
    
    return jsonify({
        "success": True,
        "condition": condition.title(),
        "medicines": medicines,
        "disclaimer": "These are common medicines for this condition. Always consult a doctor for proper diagnosis and treatment."
    })

_OCR_NOISE_WORDS = set("""rx tab tabs tablet tablets cap caps capsule capsules syp syrup inj injection drops
oint ointment cream gel lotion spray inhaler powder sachet solution suspension
patient name age sex male female doctor dr clinic hospital medical center centre pharmacy
date time signature sign address phone mobile email reg no diagnosis weight height years months
morning afternoon evening night bedtime daily once twice thrice weekly monthly
after before with without food meal meals water empty stomach
take taken use apply chew swallow dissolve
mg ml mcg gm gms iu units qty days day week weeks month months
od bd bid tds tid qid hs sos stat prn ac pc""".split())

_OCR_DOSE_SUFFIX_RE = re.compile(
    r"\b(\d+\s*(mg|ml|mcg|gm|g|iu)|1-0-1|1-1-1|0-0-1|1-0-0|0-1-0|od|bd|bid|tds|tid|qid|hs|sos|stat|prn)\b",
    re.I
)


def _confidence_label(score):
    if score >= 0.82:
        return "high"
    if score >= 0.62:
        return "medium"
    return "low"


def _strip_rx_boilerplate(line):
    """Strip common prescription prefixes (e.g. '1.', 'Tab.', 'Cap') and trailing
    schedule notations while preserving medicine name + core strength like 'Dolo 650'."""
    cleaned = re.sub(r"^\s*\d+[.)\-:\s]+", "", line)
    cleaned = re.sub(r"^\s*(rx|tab\.?|tablet|cap\.?|capsule|syp\.?|syrup|inj\.?|drops?)\b[\s.:-]*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(\d+-\d+-\d+|x\s*\d+\s*d(ays?)?|for\s+\d+\s*d(ays?)?)\b.*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(od|bd|bid|tds|tid|qid|hs|sos|stat|prn|after food|before food|once daily|twice daily)\b.*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"[^A-Za-z0-9\s\-]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _phrase_ocr_conf(phrase, word_confs):
    """Estimate Tesseract confidence (0..100) for tokens in `phrase` if available."""
    if not word_confs:
        return None
    tokens = [t for t in re.findall(r"[a-z0-9]+", phrase.lower()) if t in word_confs]
    if not tokens:
        return None
    return sum(word_confs[t] for t in tokens) / len(tokens)


def extract_prescription_candidates(raw_text, word_confs=None, max_candidates=10):
    """Extract a list of candidate medicines from single-strip or multi-line
    prescription OCR text, each with a confidence level ('high'/'medium'/'low')
    and score. Uses strict word-boundary/prefix matching + fuzzy generic fallback
    so prescription lines don't match unrelated words."""
    from difflib import SequenceMatcher
    conn = get_db()
    if conn is None:
        return []

    generic_keys = get_all_generic_keys()
    candidates = []
    seen_meds = set()

    try:
        cur = conn.cursor()
        raw_lines = [ln.strip() for ln in raw_text.split('\n') if ln.strip()]

        for orig_line in raw_lines:
            cleaned = _strip_rx_boilerplate(orig_line)
            if len(cleaned) < 3:
                continue

            words = re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)?", cleaned)
            # Drop pure unit/noise words for candidate generation, but keep numbers like '650' after a word
            line_matched = False
            used_indices = set()

            for window in (3, 2, 1):
                for i in range(0, len(words) - window + 1):
                    if any(j in used_indices for j in range(i, i + window)):
                        continue
                    win_words = words[i:i + window]
                    if win_words[0].lower() in _OCR_NOISE_WORDS or win_words[-1].lower() in _OCR_NOISE_WORDS:
                        continue
                    if all(w.isdigit() or w.lower() in _OCR_NOISE_WORDS for w in win_words):
                        continue
                    phrase = " ".join(win_words)
                    if window == 1 and (len(phrase) < 4 or not re.search(r"[A-Za-z]{3,}", phrase)):
                        continue
                    phrase_variants = [phrase]
                    phrase_no_unit = re.sub(r"(\d+)\s*(mg|mcg|ml|gm|g|iu)\b", r"\1", phrase, flags=re.I).strip()
                    if phrase_no_unit != phrase and len(phrase_no_unit) >= 4:
                        phrase_variants.append(phrase_no_unit)

                    med_dict = None
                    match_type = None
                    base_score = 0.0
                    matched_phrase = phrase

                    for cand_phrase in phrase_variants:
                        phrase_lower = cand_phrase.lower()

                        # 1) Exact clinical_profiles generic_key match
                        cur.execute("SELECT * FROM clinical_profiles WHERE generic_key = ? LIMIT 1", (phrase_lower,))
                        g_row = cur.fetchone()
                        if g_row:
                            med_dict = _profile_row_to_dict(g_row)
                            match_type = "exact_generic"
                            base_score = 0.94
                            matched_phrase = cand_phrase
                            break

                        # 2) Strict word-boundary brand match (starts with phrase)
                        cur.execute("""
                            SELECT * FROM brand_medicines
                            WHERE brand_name_lower = ?
                               OR brand_name_lower LIKE ?
                               OR brand_name_lower LIKE ?
                            ORDER BY (CASE WHEN brand_name_lower = ? THEN 0 ELSE 1 END), LENGTH(brand_name) ASC
                            LIMIT 1
                        """, (phrase_lower, f"{phrase_lower} %", f"{phrase_lower}-%", phrase_lower))
                        b_row = cur.fetchone()
                        if b_row:
                            med_dict = find_medicine(b_row['brand_name'])
                            match_type = "exact_brand" if b_row['brand_name_lower'] == phrase_lower else "brand_phrase"
                            base_score = 0.92 if (window >= 2 or len(cand_phrase) >= 6 or b_row['brand_name_lower'] == phrase_lower) else 0.78
                            matched_phrase = cand_phrase
                            break

                    if med_dict:
                        ocr_conf = _phrase_ocr_conf(matched_phrase, word_confs)
                        score = base_score
                        if ocr_conf is not None:
                            if ocr_conf < 45:
                                score = min(score, 0.55)
                            elif ocr_conf < 65:
                                score = min(score, 0.76)
                        med_key = (med_dict['name'].lower(), (med_dict.get('generic_key') or '').lower())
                        if med_key not in seen_meds:
                            seen_meds.add(med_key)
                            candidates.append({
                                "id": f"cand_{len(candidates)}",
                                "medicine": med_dict,
                                "matched_from_text": matched_phrase,
                                "line_text": orig_line[:140],
                                "confidence": _confidence_label(score),
                                "confidence_score": round(score, 2),
                                "ocr_word_confidence": round(ocr_conf, 1) if ocr_conf is not None else None,
                                "match_type": match_type,
                                "needs_confirmation": True,
                            })
                            used_indices.update(range(i, i + window))
                            line_matched = True
                            if len(candidates) >= max_candidates:
                                return candidates

            # 3) Fuzzy generic fallback per line when strict lookup found nothing on this line
            if not line_matched and generic_keys:
                best_match = None
                best_ratio = 0.0
                best_source = None
                # Check whole cleaned line first, then individual non-noise words
                probe_tokens = [cleaned] + [w for w in words if len(w) >= 5 and w.lower() not in _OCR_NOISE_WORDS and re.search(r"[A-Za-z]{4,}", w)]
                for probe in probe_tokens:
                    cutoff = 0.68 if probe == cleaned else 0.78
                    close = get_close_matches(probe.lower(), generic_keys, n=1, cutoff=cutoff)
                    if close:
                        ratio = SequenceMatcher(None, probe.lower(), close[0]).ratio()
                        if ratio > best_ratio:
                            best_ratio = ratio
                            best_match = close[0]
                            best_source = probe
                if best_match:
                    med_dict = find_medicine(best_match)
                    if med_dict:
                        ocr_conf = _phrase_ocr_conf(best_source, word_confs)
                        score = min(0.80, max(0.45, best_ratio * 0.85))
                        if ocr_conf is not None and ocr_conf < 50:
                            score = min(score, 0.55)
                        med_key = (med_dict['name'].lower(), (med_dict.get('generic_key') or '').lower())
                        if med_key not in seen_meds:
                            seen_meds.add(med_key)
                            candidates.append({
                                "id": f"cand_{len(candidates)}",
                                "medicine": med_dict,
                                "matched_from_text": best_source,
                                "line_text": orig_line[:140],
                                "confidence": _confidence_label(score),
                                "confidence_score": round(score, 2),
                                "ocr_word_confidence": round(ocr_conf, 1) if ocr_conf is not None else None,
                                "match_type": "generic_fuzzy",
                                "needs_confirmation": True,
                            })
                            if len(candidates) >= max_candidates:
                                return candidates

        return candidates
    except sqlite3.Error as e:
        logger.error("Database error in extract_prescription_candidates: %s", e)
        return candidates
    finally:
        conn.close()


@app.route('/api/scan-medicine', methods=['POST'])
def scan_medicine():
    """Extract one or more candidate medicines from an uploaded photo (strip,
    box, or prescription) using real OCR (Tesseract). Flags unreadable text,
    assigns confidence levels, and warns against trusting OCR on handwriting."""
    if not OCR_AVAILABLE:
        return jsonify({
            "success": False,
            "ocr_unavailable": True,
            "message": "OCR libraries not installed on this server. Install with: pip install pytesseract Pillow (plus the Tesseract engine). Searching by typing the medicine name still works."
        })
    if not OCR_ENGINE_READY:
        return jsonify({"success": False, "ocr_unavailable": True, "message": OCR_ENGINE_HELP})

    data = request.get_json(silent=True) or {}
    image_data = data.get('image', '')

    if not image_data:
        return jsonify({"success": False, "message": "No image received. Please upload or capture a photo."})

    if not DB_AVAILABLE:
        return db_missing_response()

    try:
        if ',' in image_data and image_data.strip().startswith('data:'):
            image_data = image_data.split(',', 1)[1]

        image_bytes = base64.b64decode(image_data)
        image = Image.open(io.BytesIO(image_bytes)).convert('RGB')

        # Upscale small photos for noticeably better OCR accuracy
        if max(image.size) < 1200:
            ratio = 1200 / max(image.size)
            resample = getattr(Image, 'Resampling', Image).LANCZOS
            image = image.resize((int(image.width * ratio), int(image.height * ratio)), resample)

        raw_text = pytesseract.image_to_string(image)

        word_confs = {}
        avg_ocr_conf = None
        try:
            ocr_data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
            confs = []
            for txt, conf in zip(ocr_data.get('text', []), ocr_data.get('conf', [])):
                try:
                    c_val = float(conf)
                except (TypeError, ValueError):
                    c_val = -1
                tok = re.sub(r"[^A-Za-z0-9]", "", (txt or "")).lower()
                if c_val >= 0 and tok:
                    confs.append(c_val)
                    if len(tok) >= 3:
                        word_confs[tok] = max(word_confs.get(tok, 0.0), c_val)
            if confs:
                avg_ocr_conf = sum(confs) / len(confs)
        except Exception:
            word_confs = {}
            avg_ocr_conf = None
    except pytesseract.TesseractNotFoundError:
        return jsonify({"success": False, "ocr_unavailable": True, "message": OCR_ENGINE_HELP})
    except Exception as e:
        logger.warning("OCR failed: %s", e)
        return jsonify({"success": False, "message": "Could not read that image. Please upload a clear, well-lit photo (JPG or PNG) of a printed medicine name or prescription."})

    cleaned_lines = [re.sub(r'[^A-Za-z0-9\s\-]', '', line).strip() for line in raw_text.split('\n')]
    cleaned_lines = [line for line in cleaned_lines if len(line) >= 3]
    alpha_words = re.findall(r"[A-Za-z]{3,}", raw_text)
    non_ws_chars = re.sub(r"\s+", "", raw_text)
    alnum_chars = re.sub(r"[^A-Za-z0-9]", "", raw_text)
    alnum_ratio = (len(alnum_chars) / len(non_ws_chars)) if non_ws_chars else 0.0

    candidates = extract_prescription_candidates(raw_text, word_confs=word_confs, max_candidates=10)

    # Detect unreadable / illegible handwriting / garbled text
    unreadable = (
        not raw_text.strip()
        or len(alpha_words) == 0
        or (len(non_ws_chars) > 0 and alnum_ratio < 0.35 and not candidates)
        or (avg_ocr_conf is not None and avg_ocr_conf < 30 and not candidates)
    )

    low_ocr_quality = (
        (avg_ocr_conf is not None and avg_ocr_conf < 60)
        or any(c['confidence'] == 'low' for c in candidates)
    )

    is_prescription = (
        len(cleaned_lines) >= 2
        or len(candidates) >= 2
        or bool(re.search(r'\b(rx|tab|cap|syp|inj|od|bd|tds)\b', raw_text, re.I))
    )

    if candidates:
        if low_ocr_quality:
            ocr_warning = (
                "Low OCR confidence detected (common with handwritten or blurry prescriptions). "
                "Do not auto-trust these results — carefully confirm or dismiss each medicine against the actual label or prescription."
            )
        else:
            ocr_warning = (
                "Please review and confirm each detected medicine below before adding reminders or checking interactions. "
                "OCR should not be auto-trusted on handwritten prescriptions."
            )
    else:
        ocr_warning = None

    result = {
        "success": True,
        "raw_text": raw_text.strip(),
        "detected_lines": cleaned_lines[:15],
        "candidates": candidates,
        "unreadable": unreadable,
        "is_prescription": is_prescription,
        "requires_confirmation": len(candidates) > 0,
        "avg_ocr_confidence": round(avg_ocr_conf, 1) if avg_ocr_conf is not None else None,
        "ocr_warning": ocr_warning,
    }

    if candidates:
        result["matched"] = True
        result["matched_from_text"] = candidates[0]["matched_from_text"]
        result["medicine"] = candidates[0]["medicine"]
    else:
        result["matched"] = False
        if unreadable:
            result["message"] = (
                "Text in this photo is unreadable (too blurry, dark, or handwritten for OCR to read reliably). "
                "Please upload a clearer photo of a printed medicine label/prescription, or search by medicine name manually."
            )
        else:
            result["message"] = (
                "Couldn't confidently match the scanned text to a medicine in our database. "
                "If this is a handwritten prescription, OCR cannot reliably read handwriting — please search by medicine name manually."
            )

    return jsonify(result)

@app.route('/api/nearby-pharmacies', methods=['POST'])
def nearby_pharmacies():
    """Find nearby pharmacies. Tries Google Places (if API key configured), then falls
    back to live free OpenStreetMap data, then to curated sample data."""
    if FIND_NEARBY_MAINTENANCE:
        return jsonify({
            "success": False,
            "maintenance": True,
            "source": "Under Maintenance",
            "pharmacies": [],
            "message": "Find Nearby Pharmacies is currently under scheduled maintenance while we upgrade location accuracy. Please search directly on Google Maps or visit your nearest pharmacy."
        })

    data = request.get_json(silent=True) or {}
    medicine = data.get('medicine', '')
    lat = data.get('lat')
    lng = data.get('lng')

    if lat is not None and lng is not None:
        try:
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError):
            lat, lng = None, None

    if lat is not None and lng is not None:
        # Tier 1: Google Places (only if a real API key is configured)
        places = get_google_places_nearby(lat, lng, 'pharmacy')
        if places:
            pharmacies = []
            for place in places[:6]:
                loc = place.get('geometry', {}).get('location', {})
                distance = haversine_distance(lat, lng, loc['lat'], loc['lng']) if loc else 0
                pharmacies.append({
                    'name': place.get('name', 'Unknown'),
                    'distance': f"{round(distance, 2)} km",
                    'phone': place.get('formatted_phone_number', 'Not listed'),
                    'hours': 'Open Now' if place.get('opening_hours', {}).get('open_now') else 'Hours vary',
                    'address': place.get('vicinity', 'Not listed'),
                    'lat': loc.get('lat'),
                    'lng': loc.get('lng'),
                })
            return jsonify({
                "success": True,
                "pharmacies": pharmacies,
                "medicine": medicine,
                "message": f"Found {len(pharmacies)} exact pharmacies near your location.",
                "source": "Google Places (Live)"
            })

        # Tier 2: Free live OpenStreetMap data (no API key required)
        osm_places = get_osm_places_nearby(lat, lng, ['pharmacy'], radius=3000)
        if osm_places:
            pharmacies = [{
                'name': p['name'],
                'distance': f"{p['distance_km']} km",
                'phone': p['phone'],
                'hours': p['hours'],
                'address': p['address'],
                'lat': p.get('lat'),
                'lng': p.get('lng'),
            } for p in osm_places]
            return jsonify({
                "success": True,
                "pharmacies": pharmacies,
                "medicine": medicine,
                "message": f"Found {len(pharmacies)} exact pharmacies near your location using live map data.",
                "source": "OpenStreetMap (Live)"
            })

        return jsonify({
            "success": False,
            "pharmacies": [],
            "medicine": medicine,
            "message": "No pharmacies found near those exact coordinates right now, or the live map service is temporarily busy. Try entering a nearby area or city name.",
            "source": "OpenStreetMap (Live)"
        })

    return jsonify({
        "success": False,
        "location_required": True,
        "pharmacies": [],
        "medicine": medicine,
        "message": "Exact location is required. Click 'Use My Location' (allow GPS) or type your city/area above.",
        "source": "Location Required"
    })

@app.route('/api/nearby-hospitals', methods=['POST'])
def nearby_hospitals():
    """Find nearby hospitals/clinics. Tries Google Places (if API key configured), then
    falls back to live free OpenStreetMap data, then to curated sample data."""
    data = request.get_json(silent=True) or {}
    condition = data.get('condition', '').lower()
    severity = data.get('severity', 'normal')
    lat = data.get('lat')
    lng = data.get('lng')

    emergency_keywords = ['emergency', 'severe', 'chest pain', 'breathing', 'unconscious', 'bleeding', 'accident']
    is_emergency = any(keyword in condition for keyword in emergency_keywords) or severity == 'emergency'

    if FIND_NEARBY_MAINTENANCE:
        msg = (
            "Emergency Notice: If this is a medical emergency, call your local emergency number immediately. "
            "Find Nearby Hospitals is currently under scheduled maintenance while we upgrade location accuracy."
            if is_emergency else
            "Find Nearby Hospitals is currently under scheduled maintenance while we upgrade location accuracy. Please search directly on Google Maps or contact your local clinic."
        )
        return jsonify({
            "success": False,
            "maintenance": True,
            "source": "Under Maintenance",
            "hospitals": [],
            "is_emergency": is_emergency,
            "message": msg,
        })

    if lat is not None and lng is not None:
        try:
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError):
            lat, lng = None, None

    if lat is not None and lng is not None:
        place_type = 'hospital' if is_emergency else 'doctor'

        # Tier 1: Google Places (only if a real API key is configured)
        places = get_google_places_nearby(lat, lng, place_type)
        if places:
            hospitals = []
            for place in places[:6]:
                loc = place.get('geometry', {}).get('location', {})
                distance = haversine_distance(lat, lng, loc['lat'], loc['lng']) if loc else 0
                hospitals.append({
                    'name': place.get('name', 'Unknown'),
                    'distance': f"{round(distance, 2)} km",
                    'phone': place.get('formatted_phone_number', 'Not listed'),
                    'type': place_type.title(),
                    'emergency': is_emergency,
                    'lat': loc.get('lat'),
                    'lng': loc.get('lng'),
                })
            message = "⚠️ EMERGENCY: Visit nearest hospital immediately or call ambulance" if is_emergency else "Nearby healthcare facilities for consultation"
            return jsonify({
                "success": True, "hospitals": hospitals, "is_emergency": is_emergency,
                "message": message, "source": "Google Places (Live)"
            })

        # Tier 2: Free live OpenStreetMap data (no API key required)
        amenity_types = ['hospital'] if is_emergency else ['hospital', 'clinic', 'doctors']
        osm_places = get_osm_places_nearby(lat, lng, amenity_types, radius=5000 if is_emergency else 3000)
        if osm_places:
            hospitals = [{
                'name': p['name'],
                'distance': f"{p['distance_km']} km",
                'phone': p['phone'],
                'type': p['type'] or 'Healthcare Facility',
                'emergency': is_emergency,
                'address': p.get('address'),
                'lat': p.get('lat'),
                'lng': p.get('lng'),
            } for p in osm_places]
            message = "⚠️ EMERGENCY: Visit nearest hospital immediately or call ambulance" if is_emergency else "Nearby healthcare facilities found using live map data"
            return jsonify({
                "success": True, "hospitals": hospitals, "is_emergency": is_emergency,
                "message": message, "source": "OpenStreetMap (Live)"
            })

        return jsonify({
            "success": False,
            "hospitals": [],
            "is_emergency": is_emergency,
            "message": ("⚠️ EMERGENCY: Call 112 / local emergency services immediately. No hospitals returned near those exact coordinates right now."
                        if is_emergency else "No hospitals or clinics found near those exact coordinates right now. Try entering a nearby area or city name."),
            "source": "OpenStreetMap (Live)"
        })

    return jsonify({
        "success": False,
        "location_required": True,
        "hospitals": [],
        "is_emergency": is_emergency,
        "message": ("⚠️ EMERGENCY: Call 112 / local emergency services immediately, or click 'Use My Location' / enter your city to locate nearby hospitals."
                    if is_emergency else "Exact location is required. Click 'Use My Location' (allow GPS) or type your city/area above."),
        "source": "Location Required"
    })

@app.route('/api/location-diagnostics', methods=['GET'])
def location_diagnostics():
    """Directly tests connectivity to every external live-data service this
    app depends on, from wherever the SERVER is actually running. Use this to
    verify 'live' pharmacy/hospital results will work on this machine/network
    before assuming something is broken in the app itself."""
    results = {}

    # 1) Nominatim (geocoding)
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": "Hyderabad", "format": "json", "limit": 1},
            headers={"User-Agent": "MediMind-HealSync-Healthcare-App/1.0"},
            timeout=8
        )
        resp.raise_for_status()
        ok = len(resp.json()) > 0
        results['nominatim_geocoding'] = {"reachable": ok, "detail": "OK" if ok else "Reached server but got an empty result"}
    except Exception as e:
        results['nominatim_geocoding'] = {"reachable": False, "detail": str(e)}

    # 2) Overpass (live pharmacy/hospital data) - test both main + mirror
    for name, url in [("overpass_main", "https://overpass-api.de/api/interpreter"),
                       ("overpass_mirror", "https://overpass.kumi.systems/api/interpreter")]:
        try:
            resp = requests.post(
                url,
                data={"data": '[out:json][timeout:5];node["amenity"="pharmacy"](around:1000,17.4065,78.4772);out 1;'},
                headers={"User-Agent": "MediMind-HealSync-Healthcare-App/1.0"},
                timeout=10
            )
            resp.raise_for_status()
            n = len(resp.json().get('elements', []))
            results[name] = {"reachable": True, "detail": f"OK ({n} result(s) for test query)"}
        except Exception as e:
            results[name] = {"reachable": False, "detail": str(e)}

    # 3) Google Places (only relevant if a key is configured)
    google_key = os.environ.get('GOOGLE_MAPS_API_KEY')
    if google_key:
        try:
            resp = requests.get(
                "https://maps.googleapis.com/maps/api/place/nearbysearch/json",
                params={"location": "17.4065,78.4772", "radius": 1000, "type": "pharmacy", "key": google_key},
                timeout=8
            )
            resp.raise_for_status()
            status = resp.json().get('status')
            results['google_places'] = {"reachable": status == 'OK', "detail": status}
        except Exception as e:
            results['google_places'] = {"reachable": False, "detail": str(e)}
    else:
        results['google_places'] = {"reachable": None, "detail": "No GOOGLE_MAPS_API_KEY configured - using free OpenStreetMap data instead (this is fine)"}

    any_live_source_working = (
        results['overpass_main']['reachable']
        or results['overpass_mirror']['reachable']
        or results['nominatim_geocoding']['reachable']
    )

    return jsonify({
        "success": True,
        "summary": "Live location data is working on this server (OpenStreetMap)" if any_live_source_working else
                    "This server cannot reach any live map data source right now - pharmacy/hospital search will show sample data until connectivity is restored",
        "checks": results
    })

@app.route('/api/geocode', methods=['POST'])
def geocode():
    """Convert a typed place name (city/area) into latitude/longitude using OpenStreetMap
    Nominatim — free, no API key required. Lets users search location by typing instead
    of relying only on browser GPS."""
    data = request.get_json(silent=True) or {}
    query = data.get('query', '').strip()

    if not query:
        return jsonify({"success": False, "message": "Please enter a location"})

    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1},
            headers={"User-Agent": "MediMind-HealSync-Healthcare-App/1.0"},
            timeout=8
        )
        resp.raise_for_status()
        results = resp.json()
    except Exception:
        return jsonify({"success": False, "message": "Location lookup failed. Please try 'Use My Location' instead, or check your internet connection."})

    if not results:
        return jsonify({"success": False, "message": f"Could not find '{query}'. Try a nearby city or town name."})

    place = results[0]
    try:
        return jsonify({
            "success": True,
            "lat": float(place['lat']),
            "lng": float(place['lon']),
            "display_name": place.get('display_name', query)
        })
    except (KeyError, ValueError):
        return jsonify({"success": False, "message": "Location lookup returned an unexpected result. Please try again."})


_AI_STOPWORDS = set("""a an the of for to in on at with and or is are was be can could should would will may might do does did i me my we you your
what whats which who how why when where tell about info information details detail show give explain describe please
side effect effects sideeffects dose dosage doses use uses used usage take taking taken together along mix mixing safe safely
medicine medicines medication tablet tablets capsule syrup drug drugs pill pills it this that there any some more
hello hi hey thanks thank help helps need want know like find get ok okay good best cant cannot dont feel feeling
have having suffer suffering trouble problem issue issues""".split())

# Common non-medicine English, symptom, anatomy, and general health words that
# must NEVER be matched alone to random brand names (e.g. "sleep" -> "Sleepwell Syrup").
_NON_MEDICINE_WORDS = set("""sleep sleeping sleepless sleepy insomnia tired fatigue exhausted weakness energy
pain ache aches aching sore hurt hurting throbbing cramp cramps stiff stiffness swelling swollen
fever temperature chills shivering sweat sweating cold cough coughing sneeze sneezing runny nose throat
head headache migraine dizzy dizziness vertigo faint fainting nauseous nausea vomit vomiting
stomach belly abdomen gut gas bloating acidity heartburn reflux indigestion ulcer diarrhea constipation
chest heart breath breathing breathless wheezing asthma blood pressure sugar diabetes cholesterol thyroid
skin rash itch itching itchy acne eczema hives dry hair fall weight gain loss diet food meal water milk tea coffee
anxiety stress anxious stressed panic worry worried mood depressed depression sad focus memory
infection wound burn cut bruise sprain fracture joint joints back neck shoulder knee leg foot arm hand ear eye tooth teeth
kidney liver urine urinary bladder period periods pregnant pregnancy menopause bone bones
morning afternoon evening night daily weekly monthly today tomorrow yesterday hours days week month year
normal high low mild severe chronic acute quick fast slow natural home remedy remedies relief cure treat treatment
avoid eat drink check test report symptom symptoms condition doctor hospital clinic pharmacy chemist store""".split())

_AI_INTENT_RE = re.compile(r"side[\s-]*effect|\bdos(e|age)\b|used for|\buses?\b|what is|what's|whats|tell me about|"
                           r"\babout\b|\binfo\b|information|how (to|do i|much)|precaution|explain|\bwith\b.*\b(safe|together)|"
                           r"take together|taken together|can i take|is it safe", re.I)

_SYMPTOM_PHRASE_RE = re.compile(
    r"\b(can'?t|cannot|trouble|difficulty|hard to|unable to|struggling to)\s+\w+|"
    r"\b(i have|i'?ve got|having|experiencing|feeling|suffering from)\b|"
    r"\b(remedy|relief|treatment|medicine|medicines|diet|foods?)\s+for\b|"
    r"\bwhat helps\b|\bhow to (treat|manage|stop|reduce|relieve|sleep|cure)\b",
    re.I
)

_EMERGENCY_SYMPTOMS_RE = re.compile(
    r"\b(chest pain|chest tightness|chest pressure|difficulty breathing|shortness of breath|"
    r"can'?t breathe|cannot breathe|trouble breathing|unconscious|passed out|fainting|"
    r"severe bleeding|heavy bleeding|coughing up blood|vomiting blood|blood in stool|"
    r"slurred speech|face drooping|arm weakness|seizure|convulsion|anaphylaxis|"
    r"throat swelling|overdose|suicidal|self[\s-]*harm)\b",
    re.I
)

_GREETING_RE = re.compile(r"^(hi|hello|hey|good morning|good afternoon|good evening|thanks|thank you|ok|okay)[!.\s]*$", re.I)

# Simple thread-safe sliding-window rate limiter for /api/ai-assistant
import threading
import time as _time
_AI_RATE_LOCK = threading.Lock()
_AI_RATE_BUCKETS = {}
_AI_RATE_LIMIT = int(os.environ.get('AI_RATE_LIMIT_PER_MIN', 30))


def _check_ai_rate_limit(client_key):
    """Return True if the request is within the per-minute rate limit."""
    if _AI_RATE_LIMIT <= 0:
        return True
    now = _time.monotonic()
    cutoff = now - 60.0
    with _AI_RATE_LOCK:
        timestamps = [t for t in _AI_RATE_BUCKETS.get(client_key, []) if t > cutoff]
        if len(timestamps) >= _AI_RATE_LIMIT:
            _AI_RATE_BUCKETS[client_key] = timestamps
            return False
        timestamps.append(now)
        _AI_RATE_BUCKETS[client_key] = timestamps
        return True


def _find_medicine_strict(phrase):
    """Strict medicine lookup for free-text chat queries. Matches exact
    clinical_profiles generic_key OR exact/word-boundary brand names, avoiding
    arbitrary mid-word substring matches like 'sleep' -> 'Sleepwell Syrup'."""
    conn = get_db()
    if conn is None:
        return None
    try:
        phrase_lower = phrase.lower().strip()
        if not phrase_lower:
            return None
        cur = conn.cursor()

        # 1) Exact generic_key match in clinical_profiles (e.g. paracetamol, dolo 650)
        cur.execute("SELECT * FROM clinical_profiles WHERE generic_key = ? LIMIT 1", (phrase_lower,))
        row = cur.fetchone()
        if row:
            return _profile_row_to_dict(row)

        # 2) Exact or word-prefix brand match (must start at beginning of brand name
        #    and end at a word boundary / space / hyphen / end of string)
        cur.execute("""
            SELECT * FROM brand_medicines
            WHERE brand_name_lower = ?
               OR brand_name_lower LIKE ?
               OR brand_name_lower LIKE ?
            ORDER BY (CASE WHEN brand_name_lower = ? THEN 0 ELSE 1 END), LENGTH(brand_name) ASC
            LIMIT 1
        """, (phrase_lower, f"{phrase_lower} %", f"{phrase_lower}-%", phrase_lower))
        brand = cur.fetchone()
        if not brand:
            return None

        if brand['generic_key']:
            cur.execute("SELECT * FROM clinical_profiles WHERE generic_key = ? LIMIT 1", (brand['generic_key'],))
            profile_row = cur.fetchone()
            if profile_row:
                result = _profile_row_to_dict(profile_row)
                result['name'] = brand['brand_name']
                result['manufacturer'] = brand['manufacturer']
                result['pack_or_route'] = brand['pack_or_route']
                result['market'] = brand['market']
                result['local_name'] = brand['brand_name_local']
                return result

        composition = brand['composition1'] or ''
        if brand['composition2']:
            composition += f" + {brand['composition2']}"
        return {
            "name": brand['brand_name'],
            "generic_name": composition.strip() or "Not listed",
            "uses": f"Contains {composition.strip()}. Detailed clinical information for this specific brand isn't in our verified database yet.",
            "dosage": "Not verified in our database yet — follow your prescription label or ask your pharmacist",
            "side_effects": "Not available for this specific brand — consult your pharmacist or the package insert",
            "precautions": "Always follow your doctor's or pharmacist's instructions for this medicine",
            "conditions": [],
            "frequency": "As prescribed by your doctor",
            "timing": "Follow your prescription label",
            "category": brand['category'] or "General",
            "prescription_required": True,
            "conflicts_with": [],
            "image": "https://images.unsplash.com/photo-1584308666744-24d5c474f2ae?w=500",
            "verified": False,
            "generic_key": brand['generic_key'],
            "manufacturer": brand['manufacturer'],
            "pack_or_route": brand['pack_or_route'],
            "market": brand['market'],
            "local_name": brand['brand_name_local'],
        }
    except sqlite3.Error as e:
        logger.error("Database error in _find_medicine_strict('%s'): %s", phrase, e)
        return None
    finally:
        conn.close()


def extract_medicines_from_query(query, max_found=2):
    """Find up to `max_found` real medicines mentioned in a free-text question
    using strict matching so common English/symptom words don't match random brands.
    Longest phrases are tried first so 'dolo 650' wins over just 'dolo'."""
    tokens = [t for t in re.findall(r"[a-z0-9][a-z0-9\-]*", query.lower())]
    blocked = _AI_STOPWORDS | _NON_MEDICINE_WORDS
    found, used = [], set()
    n = len(tokens)
    for size in (3, 2, 1):
        for i in range(0, n - size + 1):
            if any(j in used for j in range(i, i + size)):
                continue
            window = tokens[i:i + size]
            if all(w in blocked for w in window):
                continue
            if size == 1 and (window[0] in blocked or (len(window[0]) < 4 and not window[0].isdigit())):
                continue
            if window[0] in blocked or window[-1] in blocked:
                continue  # phrase must start and end on a non-symptom medicine candidate token
            med = _find_medicine_strict(' '.join(window))
            if med and med['name'].lower() not in [f['name'].lower() for f in found]:
                found.append(med)
                used.update(range(i, i + size))
                if len(found) >= max_found:
                    return found
    return found


def _med_card(m):
    return {'name': m['name'], 'dosage': m['dosage'], 'image': m['image'],
            'timing': m['timing'], 'uses': m['uses']}


def _compose_medicine_answer(m, query):
    """Honest, database-backed answer about one medicine. Dosage is only
    stated when it is hand-verified; otherwise we say so explicitly."""
    asks_se = bool(re.search(r"side[\s-]*effect", query))
    asks_dose = bool(re.search(r"\bdos(e|age)\b|how (much|to take|do i take)", query))
    parts = [f"{m['name']}" + (f" (contains {m['generic_name']})" if m.get('generic_name') and m['generic_name'].lower() != m['name'].lower() else "") + ":"]
    if asks_se and not asks_dose:
        parts.append(f"Side effects: {m['side_effects']}.")
    elif asks_dose and not asks_se:
        parts.append(f"Dosage: {m['dosage']}." + (f" Usually {m['frequency'].lower()}, {m['timing'].lower()}." if m.get('verified') else ""))
    else:
        parts.append(f"{m['uses'].rstrip('.')}.")
        if m.get('verified'):
            parts.append(f"Typical dosage: {m['dosage'].rstrip('.')}. Side effects: {m['side_effects'].rstrip('.')}.")
        else:
            parts.append("Verified dosing for this specific brand isn't in our database yet, so please follow your prescription label or ask your pharmacist.")
    if m.get('manufacturer'):
        parts.append(f"Manufacturer: {m['manufacturer']}.")
    parts.append("This is general information, not medical advice - confirm with your doctor or pharmacist.")
    return ' '.join(parts)


def _pair_interaction_answer(a, b):
    """Check two looked-up medicines against each other using the same
    class-aware matching as the Conflicts tab, and answer honestly."""
    hits = []
    for x, y in ((a, b), (b, a)):
        for term in x.get('conflicts_with') or []:
            if _term_matches_medicine(term, y):
                hits.append(f"{x['name']} lists \"{term}\" as a concern with {y['name']}")
    if hits:
        return ("Possible interaction: " + "; ".join(hits) + ". Please check with your doctor or pharmacist before taking them together.")
    if a.get('verified') and b.get('verified'):
        return (f"I don't have a recorded interaction between {a['name']} and {b['name']} in our verified data, "
                "but that is not proof it's safe. Use the Conflicts tab and confirm with your pharmacist.")
    return (f"I have limited data on {a['name']} and {b['name']} together, so I can't say it's safe. "
            "Please ask your pharmacist or doctor before combining them.")


def _call_optional_llm(query, context_note=None):
    """Optionally call OpenAI (preferred when OPENAI_API_KEY is set) or Gemini
    for symptom/general health questions. Uses a strict 10s timeout, never sends
    any user health-profile data, and returns None on any error so the caller
    always falls back cleanly to rule-based answers."""
    openai_key = (os.environ.get('OPENAI_API_KEY') or '').strip()
    gemini_key = (os.environ.get('GEMINI_API_KEY') or '').strip()
    system_prompt = (
        "You are MediMind's informational healthcare assistant (HealSync Technologies). "
        "Answer clearly and empathetically in 2-4 concise sentences. "
        "Never diagnose conditions, never invent drug dosages or interactions beyond any verified "
        "reference facts provided, advise consulting a doctor or pharmacist for medical decisions, "
        "and end with a brief non-medical-advice disclaimer."
    )
    user_content = query[:500]
    if context_note:
        user_content = f"User question: {query[:400]}\nVerified MediMind reference note: {context_note[:400]}"

    if openai_key:
        try:
            model = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini').strip() or 'gpt-4o-mini'
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                    "temperature": 0.3,
                    "max_tokens": 260,
                },
                timeout=10,
            )
            resp.raise_for_status()
            choices = resp.json().get("choices") or []
            text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
            if text:
                return text
        except Exception as e:
            logger.warning("Optional OpenAI LLM call failed, falling back to rules: %s", e)

    if gemini_key:
        try:
            model = os.environ.get('GEMINI_MODEL', 'gemini-2.0-flash').strip() or 'gemini-2.0-flash'
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": gemini_key},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_content}]}],
                    "generationConfig": {"temperature": 0.3, "maxOutputTokens": 260},
                },
                timeout=10,
            )
            resp.raise_for_status()
            candidates = resp.json().get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
            text = (parts[0].get("text") or "").strip() if parts else ""
            if text:
                return text
        except Exception as e:
            logger.warning("Optional Gemini LLM call failed, falling back to rules: %s", e)
    return None


@app.route('/api/ai-assistant', methods=['POST'])
def ai_assistant():
    """AI-powered health assistant for natural language queries."""
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
    if not _check_ai_rate_limit(client_ip):
        return jsonify({
            "success": False,
            "query": "",
            "response": "You're sending messages a bit quickly. Please wait a minute and try again.",
            "suggestions": [],
            "medicines": []
        }), 429

    data = request.get_json(silent=True) or {}
    # Privacy: never forward any user health-profile fields even if supplied
    raw_query = (data.get('query') or '').strip()
    query = raw_query.lower()

    response = {
        "success": True,
        "query": query,
        "response": "",
        "suggestions": [],
        "medicines": []
    }

    def get_medicine_info(medicine_name):
        return find_medicine(medicine_name)

    if not query:
        response['response'] = "Ask me about a medicine name (like Dolo 650 or Ibuprofen), a symptom, diet advice, reminders, or medicine interactions."
        response['suggestions'] = ['Side effects of Ibuprofen', 'Fever guidance', 'Diet for acidity']
        return jsonify(response)

    if _GREETING_RE.match(query):
        response['response'] = "Hello! I'm the HealSync AI Assistant. Ask me about a specific medicine, symptoms like fever or trouble sleeping, diet plans, interactions, or finding a pharmacy nearby."
        response['suggestions'] = ['What is Dolo 650?', 'Trouble sleeping', 'Diet for diabetes']
        return jsonify(response)

    # 1) Emergency / red-flag symptoms first — never match random brands or delay urgent advice
    if _EMERGENCY_SYMPTOMS_RE.search(query):
        response['response'] = (
            "⚠️ The symptoms you mentioned can be a sign of a medical emergency. "
            "Please seek immediate medical attention or call your local emergency number (112 in India / 911 in the US) right away. "
            "You can also use the Find Nearby tab (Hospitals -> Emergency) to locate emergency care near you."
        )
        response['suggestions'] = ['Find nearby emergency hospital', 'Open Find Nearby']
        return jsonify(response)

    # 2) Explicit medicine / pair-interaction lookup using strict word-boundary matching
    meds_in_query = []
    looks_like_symptom_q = bool(_SYMPTOM_PHRASE_RE.search(query))
    has_app_nav_word = bool(re.search(r"pharmac|hospital|clinic|remind|schedule|\bdiet\b|\bfood\b|\beat\b", query))
    if DB_AVAILABLE and not has_app_nav_word and (not looks_like_symptom_q or _AI_INTENT_RE.search(query)):
        if _AI_INTENT_RE.search(query) or len(query.split()) <= 4:
            meds_in_query = extract_medicines_from_query(query)
    wants_pair = bool(re.search(r"together|\bwith\b|\band\b|\bmix", query)) and len(meds_in_query) == 2

    if wants_pair:
        a, b = meds_in_query
        response['response'] = _pair_interaction_answer(a, b)
        response['medicines'] = [_med_card(a), _med_card(b)]
        response['suggestions'] = ['Open the Conflicts tab', f"Side effects of {a['name']}", f"Side effects of {b['name']}"]
    elif meds_in_query:
        m = meds_in_query[0]
        response['response'] = _compose_medicine_answer(m, query)
        response['medicines'] = [_med_card(m)]
        response['suggestions'] = [f"Side effects of {m['name']}", f"Dosage of {m['name']}", f"Set reminders for {m['name']}"]

    # 3) Explicit diet question
    elif re.search(r"\b(diet|foods?\s+to\s+eat|what\s+to\s+eat|nutrition)\b", query):
        matched_diet_key = next((k for k in DIET_PLANS if k in query), None)
        if matched_diet_key:
            plan = DIET_PLANS[matched_diet_key]
            eat_sample = ", ".join(plan['foods_to_eat'][:4])
            avoid_sample = ", ".join(plan['foods_to_avoid'][:3])
            response['response'] = (
                f"For {matched_diet_key}, helpful foods include {eat_sample}. "
                f"Try to limit or avoid {avoid_sample}. Tip: {plan['tips']}. "
                "Open the Diet Plan tab for the full list. This is general guidance, not personalized medical advice."
            )
            response['suggestions'] = ['Open Diet Plan tab', 'Nearby pharmacies']
        else:
            response['response'] = "Open the Diet Plan tab and choose a health condition to see recommended foods, foods to avoid, and recovery tips."
            response['suggestions'] = ['Diet for fever', 'Diet for diabetes', 'Diet for acidity']

    # 4) Sleep / Insomnia (handled safely before generic fallback — never matches Sleepwell!)
    elif re.search(r"\b(sleep|sleeping|sleepless|insomnia|stay awake|wake up at night)\b", query):
        plan = DIET_PLANS['insomnia']
        response['response'] = (
            "For trouble sleeping, start with sleep hygiene: keep a consistent bedtime, avoid caffeine and heavy/spicy meals later in the day, "
            "dim screens 30–60 minutes before bed, and keep your room cool and dark. "
            f"Calming options before bed include {', '.join(plan['foods_to_eat'][:4])}. "
            "Avoid taking sleep medicines or sedating syrups without consulting a doctor or pharmacist. "
            "If poor sleep lasts more than a few weeks or affects daily functioning, please consult a doctor."
        )
        response['suggestions'] = ['Diet for insomnia', 'Stress & anxiety tips', 'Find nearby clinic']

    # 5) Common symptom & condition handlers
    elif any(word in query for word in ['fever', 'temperature', 'bukhar']):
        paracetamol = get_medicine_info('paracetamol')
        if paracetamol:
            response['response'] = f"For fever, {paracetamol['name']} ({paracetamol['dosage']}) is commonly used. Take {paracetamol['timing']}. Stay hydrated with warm water, eat light meals, and rest. If fever persists beyond 3 days or goes above 103°F, consult a doctor immediately. This is general information, not medical advice."
            response['medicines'] = [_med_card(paracetamol)]
        else:
            response['response'] = "For fever, a common approach is paracetamol-based medicine along with plenty of fluids and rest. Search for 'Paracetamol' in Medicine Info for exact dosing, and if fever persists beyond 3 days or goes above 103°F, consult a doctor immediately."
        response['suggestions'] = ['Show me Paracetamol details', 'Diet for fever', 'Nearby pharmacies']

    elif any(word in query for word in ['cold', 'cough', 'running nose', 'runny nose', 'sneezing']):
        cetirizine = get_medicine_info('cetirizine')
        if cetirizine:
            response['response'] = f"For cold symptoms, {cetirizine['name']} ({cetirizine['dosage']}) can help with runny nose and sneezing. Take {cetirizine['timing']}. Drink warm ginger tea, honey with warm water, and try steam inhalation. Avoid cold beverages. Confirm with a pharmacist or doctor if symptoms worsen."
            response['medicines'] = [_med_card(cetirizine)]
        else:
            response['response'] = "For cold symptoms, an antihistamine like cetirizine can help with runny nose and sneezing. Search for 'Cetirizine' in Medicine Info for exact dosing. Drink warm fluids and get plenty of rest."
        response['suggestions'] = ['Show Cetirizine info', 'Diet for cold', 'Nearby pharmacy']

    elif any(word in query for word in ['headache', 'head pain', 'migraine']):
        paracetamol = get_medicine_info('paracetamol')
        ibuprofen = get_medicine_info('ibuprofen')
        medicines = []
        if paracetamol:
            medicines.append(_med_card(paracetamol))
        if ibuprofen:
            medicines.append(_med_card(ibuprofen))
        if paracetamol or ibuprofen:
            response['response'] = f"For headache, common options include {paracetamol['name'] if paracetamol else 'pain relief medicine'} ({paracetamol['dosage'].split(',')[0] if paracetamol else ''}) or {ibuprofen['name'] if ibuprofen else 'an NSAID'} ({ibuprofen['dosage'].split(',')[0] if ibuprofen else ''}) after food, if safe for you. Stay hydrated, get adequate sleep, and rest in a quiet, dark room. If headaches are sudden, severe, or frequent, consult a doctor."
        else:
            response['response'] = "For headache, a common approach is paracetamol or ibuprofen taken after food, along with hydration and rest in a quiet, dark room. Search Medicine Info for exact dosing. If headaches are frequent or severe, consult a doctor."
        response['medicines'] = medicines
        response['suggestions'] = ['Check Aspirin + Ibuprofen conflicts', 'Diet for migraine', 'Find nearby clinic']

    elif any(word in query for word in ['acidity', 'heartburn', 'acid reflux', 'indigestion']) or re.search(r'\bgas\b', query):
        omeprazole = get_medicine_info('omeprazole')
        if omeprazole:
            response['response'] = f"For acidity, {omeprazole['name']} ({omeprazole['dosage']}) before breakfast can help. Take {omeprazole['timing']}. Avoid spicy and oily foods, eat smaller frequent meals, and don't lie down immediately after eating. Confirm with your doctor or pharmacist for persistent symptoms."
            response['medicines'] = [_med_card(omeprazole)]
        else:
            response['response'] = "For acidity, a proton pump inhibitor like omeprazole taken before breakfast can help. Search 'Omeprazole' in Medicine Info for exact dosing. Avoid spicy/oily foods and don't lie down right after eating."
        response['suggestions'] = ['Acidity medicines', 'Diet for acidity', 'Prevention tips']

    elif any(word in query for word in ['diarrhea', 'loose motion', 'dehydration']):
        ors = get_medicine_info('ors')
        if ors:
            response['response'] = f"For diarrhea, sip {ors['name']} ({ors['dosage']}) frequently to prevent dehydration. Take {ors['timing']}. Eat bland foods like rice, bananas, and toast, and avoid oily or spicy foods. If diarrhea persists beyond 2 days, you have a high fever, or you see blood, consult a doctor immediately."
            response['medicines'] = [_med_card(ors)]
        else:
            response['response'] = "For diarrhea, ORS (Oral Rehydration Solution) frequently sipped is key to preventing dehydration. Eat bland foods like rice, bananas, and toast. If it persists beyond 2 days or you see blood, consult a doctor immediately."
        response['suggestions'] = ['ORS information', 'Diet for diarrhea', 'Nearby hospital']

    elif any(word in query for word in ['diabetes', 'blood sugar']) or re.search(r'\bsugar\b', query):
        metformin = get_medicine_info('metformin')
        if metformin:
            response['response'] = f"For type 2 diabetes management, {metformin['name']} ({metformin['dosage']}) is commonly prescribed by a doctor. Take {metformin['timing']}. Follow a balanced diabetic diet with whole grains, vegetables, and lean protein, monitor blood sugar regularly, and stay active."
            response['medicines'] = [_med_card(metformin)]
        else:
            response['response'] = "For type 2 diabetes, metformin is commonly prescribed (only under a doctor's supervision). Follow a balanced diet with whole grains, vegetables, and lean protein, monitor blood sugar regularly, and exercise daily."
        response['suggestions'] = ['Diabetic diet plan', 'Set reminders for Metformin', 'Find specialist']

    elif re.search(r"\b(back pain|neck pain|joint pain|knee pain|muscle pain|body ache|body pain|arthritis)\b", query):
        response['response'] = (
            "For mild muscle, back, or joint pain, gentle rest, a warm or cold compress, and light stretching can help. "
            "Over-the-counter options like Paracetamol or Ibuprofen (taken with food, and avoided if you have stomach ulcers or kidney issues) may provide short-term relief — "
            "check with a pharmacist first if you take other medicines. Seek medical care if pain is severe, follows an injury, or causes numbness/weakness."
        )
        response['suggestions'] = ['Side effects of Ibuprofen', 'Check medicine conflicts', 'Find nearby clinic']

    elif re.search(r"\b(sore throat|throat pain)\b", query):
        response['response'] = (
            "For a mild sore throat, try warm salt-water gargles, warm fluids like ginger or chamomile tea with honey, voice rest, and steam inhalation. "
            "Consult a doctor if you have a high fever, white patches in your throat, or trouble swallowing or breathing."
        )
        response['suggestions'] = ['Diet for cold', 'Find nearby clinic']

    elif re.search(r"\b(tired|fatigue|exhausted|low energy|weakness)\b", query):
        response['response'] = (
            "Ongoing tiredness or fatigue can have many causes — including poor sleep, dehydration, stress, anemia, vitamin D/B12 deficiency, or thyroid issues. "
            "Focus on steady hydration, balanced meals, and regular sleep, and speak with a doctor for basic blood checks if fatigue persists."
        )
        response['suggestions'] = ['Diet for anemia', 'Diet for thyroid', 'Find nearby clinic']

    elif re.search(r"\b(anxiety|anxious|stressed|stress|panic)\b", query):
        plan = DIET_PLANS['anxiety']
        response['response'] = (
            "For stress or anxiety, slow breathing exercises, regular physical activity, limiting caffeine/alcohol, and keeping consistent sleep and meal times can help. "
            f"Nutrition tips: {plan['tips']}. "
            "If anxiety feels overwhelming or ongoing, consider talking to a healthcare or mental health professional."
        )
        response['suggestions'] = ['Diet for anxiety', 'Trouble sleeping', 'Find nearby clinic']

    elif re.search(r"\b(nausea|vomiting|queasy|stomach)\b", query):
        response['response'] = (
            "For mild nausea or stomach upset, take small, frequent sips of water or ORS, eat bland foods (toast, rice, bananas), and avoid greasy or spicy meals. "
            "Seek medical care promptly if you cannot keep fluids down for 24 hours, have severe abdominal pain, or see blood."
        )
        response['suggestions'] = ['Diet for gastritis', 'ORS information', 'Nearby hospital']

    elif any(k in query for k in DIET_PLANS):
        matched_key = next(k for k in DIET_PLANS if k in query)
        plan = DIET_PLANS[matched_key]
        response['response'] = (
            f"For {matched_key}, supportive foods include {', '.join(plan['foods_to_eat'][:4])}, while limiting {', '.join(plan['foods_to_avoid'][:3])}. "
            f"General tip: {plan['tips']}. Always follow your doctor's treatment plan — this is general information, not medical advice."
        )
        response['suggestions'] = ['Open Diet Plan tab', 'Find nearby clinic']

    elif 'medicine conflict' in query or 'conflict' in query or 'interaction' in query or 'take together' in query:
        response['response'] = "I can check if multiple medicines can be taken together safely. Please name the medicines (e.g. 'can I take Aspirin with Ibuprofen') or use the Conflicts tab."
        response['suggestions'] = ['Can I take Aspirin with Ibuprofen?', 'Open Conflicts tab']

    elif 'reminder' in query or 'schedule' in query:
        response['response'] = "I can create a smart reminder schedule for your medicines based on dosage timing and duration. Open the Reminders tab, enter the medicine name and duration, and it saves to My Schedule."
        response['suggestions'] = ['Set reminders for Metformin', 'Open Reminders tab']

    elif 'pharmacy' in query or 'medical store' in query or 'chemist' in query:
        response['response'] = "Open the Find Nearby tab and allow location access (or type your city) — I'll list real pharmacies around you from live map data, with distance and details."
        response['suggestions'] = ['Open Find Nearby', 'Check medicine info']

    elif 'hospital' in query or 'doctor' in query or 'clinic' in query:
        response['response'] = "Open the Find Nearby tab and allow location access (or type your city) — I'll list real hospitals and clinics around you from live map data. In an emergency, call your local emergency number (112 in India) right away."
        response['suggestions'] = ['Open Find Nearby', 'Check medicine info']

    else:
        llm_answer = _call_optional_llm(raw_query)
        already_called_llm = True
        if llm_answer:
            response['response'] = llm_answer
        else:
            response['response'] = "I couldn't match that to a specific medicine or topic I know. Try a medicine name (e.g. \"Dolo 650\" or \"side effects of Ibuprofen\"), a symptom like fever, headache, or trouble sleeping, or ask about diet, reminders, or interactions."
        response['suggestions'] = ['What is Dolo 650?', 'Trouble sleeping', 'Fever guidance', 'Diet for acidity']

    # If OpenAI/Gemini is configured and this wasn't an emergency, verified DB medicine lookup,
    # or greeting, optionally enrich symptom/wellness responses with natural conversational guidance
    # grounded in the verified rule-based context (falls back to rule text on any error/timeout).
    if (
        not locals().get('already_called_llm')
        and not _GREETING_RE.match(query)
        and not _EMERGENCY_SYMPTOMS_RE.search(query)
        and not wants_pair
        and not meds_in_query
        and response['response']
        and (os.environ.get('OPENAI_API_KEY') or os.environ.get('GEMINI_API_KEY'))
    ):
        llm_refined = _call_optional_llm(raw_query, context_note=response['response'])
        if llm_refined:
            response['response'] = llm_refined

    return jsonify(response)

# Helper functions for location services
def get_google_places_nearby(lat, lng, place_type, radius=3000):
    """Query the real Google Places Nearby Search API. Only runs if a
    GOOGLE_MAPS_API_KEY environment variable is configured; otherwise returns
    None so the caller falls back to the free OpenStreetMap lookup below."""
    api_key = os.environ.get('GOOGLE_MAPS_API_KEY')
    if not api_key:
        return None
    try:
        resp = requests.get(
            "https://maps.googleapis.com/maps/api/place/nearbysearch/json",
            params={"location": f"{lat},{lng}", "radius": radius, "type": place_type, "key": api_key},
            timeout=8
        )
        resp.raise_for_status()
        result = resp.json()
        if result.get('status') == 'OK':
            return result.get('results', [])
        return None
    except Exception:
        return None


def _get_nominatim_places_nearby(lat, lng, amenity_types, radius=3000, limit=6):
    """Fallback live OpenStreetMap amenity lookup via Nominatim bounded search.
    Used when Overpass API servers are unreachable or rate-limited. Filters out
    street-only hits and widens search up to ~10km if needed."""
    query_terms = []
    for a in amenity_types:
        q_term = "doctor" if a == "doctors" else a
        if q_term not in query_terms:
            query_terms.append(q_term)

    places = []
    for search_radius in (radius, max(radius, 10000)):
        deg_delta = max(0.025, min(0.14, (search_radius / 111000.0) * 1.4))
        viewbox = f"{lng - deg_delta},{lat + deg_delta},{lng + deg_delta},{lat - deg_delta}"
        for term in query_terms[:2]:
            try:
                resp = requests.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={
                        "q": term,
                        "format": "jsonv2",
                        "bounded": 1,
                        "viewbox": viewbox,
                        "limit": limit * 3,
                        "addressdetails": 1,
                        "extratags": 1,
                    },
                    headers={"User-Agent": "MediMind-HealSync-Healthcare-App/1.0"},
                    timeout=7,
                )
                resp.raise_for_status()
                rows = resp.json()
            except Exception:
                continue

            for row in rows:
                if row.get("class") == "highway":
                    continue  # skip plain street names like 'Jamia Masjid Road'
                try:
                    plat, plng = float(row["lat"]), float(row["lon"])
                except (KeyError, TypeError, ValueError):
                    continue
                name = (row.get("name") or "").strip()
                if not name and row.get("display_name"):
                    name = row["display_name"].split(",")[0].strip()
                if not name:
                    continue

                dist = haversine_distance(lat, lng, plat, plng)
                addr = row.get("address") or {}
                address_parts = [
                    addr.get("house_number", ""),
                    addr.get("road", ""),
                    addr.get("suburb") or addr.get("neighbourhood") or addr.get("city", ""),
                ]
                address = ", ".join([p for p in address_parts if p]) or row.get("display_name") or "Address not listed"
                extratags = row.get("extratags") or {}
                places.append({
                    "name": name,
                    "distance_km": round(dist, 2),
                    "phone": extratags.get("phone") or extratags.get("contact:phone") or "Not listed",
                    "hours": extratags.get("opening_hours") or "Not listed",
                    "address": address,
                    "type": term.title(),
                    "lat": plat,
                    "lng": plng,
                })
        if places:
            break

    if not places:
        return None

    seen = set()
    unique = []
    for p in sorted(places, key=lambda item: item["distance_km"]):
        if p["name"] not in seen:
            seen.add(p["name"])
            unique.append(p)
    return unique[:limit] if unique else None


def get_osm_places_nearby(lat, lng, amenity_types, radius=3000, limit=6):
    """Query free OpenStreetMap data for nearby amenities (pharmacies, hospitals,
    clinics). Tries Overpass first, then falls back to Nominatim bounded search
    before ever returning None for sample-data fallback."""
    amenity_filter = ''.join([
        f'node["amenity"="{a}"](around:{radius},{lat},{lng});'
        f'way["amenity"="{a}"](around:{radius},{lat},{lng});'
        for a in amenity_types
    ])
    query = f"""
    [out:json][timeout:6];
    (
        {amenity_filter}
    );
    out center {limit * 4};
    """

    endpoints = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]

    elements = None
    for endpoint in endpoints:
        try:
            resp = requests.post(
                endpoint,
                data={"data": query},
                headers={"User-Agent": "MediMind-HealSync-Healthcare-App/1.0"},
                timeout=6
            )
            resp.raise_for_status()
            elements = resp.json().get('elements', [])
            break  # success, no need to try the mirror
        except Exception:
            continue  # try the next endpoint

    if elements is None:
        return _get_nominatim_places_nearby(lat, lng, amenity_types, radius=radius, limit=limit)

    places = []
    for el in elements:
        tags = el.get('tags', {})
        name = tags.get('name')
        if not name:
            continue

        if el.get('type') == 'node':
            plat, plng = el.get('lat'), el.get('lon')
        else:
            center = el.get('center', {})
            plat, plng = center.get('lat'), center.get('lon')
        if plat is None or plng is None:
            continue

        dist = haversine_distance(lat, lng, plat, plng)
        address_parts = [
            tags.get('addr:housenumber', ''),
            tags.get('addr:street', ''),
            tags.get('addr:suburb', '') or tags.get('addr:city', '')
        ]
        address = ', '.join([p for p in address_parts if p]) or "Address not listed"

        places.append({
            "name": name,
            "distance_km": round(dist, 2),
            "phone": tags.get('phone') or tags.get('contact:phone') or "Not listed",
            "hours": tags.get('opening_hours', 'Not listed'),
            "address": address,
            "type": (tags.get('healthcare') or tags.get('amenity') or '').replace('_', ' ').title(),
            "lat": plat,
            "lng": plng,
        })

    if not places:
        return None

    # De-duplicate by name and sort by distance
    seen = set()
    unique = []
    for p in sorted(places, key=lambda p: p['distance_km']):
        if p['name'] not in seen:
            seen.add(p['name'])
            unique.append(p)

    return unique[:limit] if unique else None

def haversine_distance(lat1, lng1, lat2, lng2):
    """Calculate distance between two points using Haversine formula"""
    # Convert to radians
    lat1, lng1, lat2, lng2 = map(math.radians, [lat1, lng1, lat2, lng2])
    
    # Haversine formula
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng/2)**2
    c = 2 * math.asin(math.sqrt(a))
    
    # Radius of earth in kilometers
    r = 6371
    return c * r

if __name__ == '__main__':
    if DEBUG:
        logger.warning("Starting in DEBUG mode — the interactive debugger is enabled. "
                        "NEVER run with FLASK_DEBUG=true on a publicly reachable deployment: "
                        "Flask's debugger allows arbitrary code execution from any error page.")
    else:
        logger.info(f"Starting MediMind on {HOST}:{PORT} (debug={DEBUG})")
        logger.info("Note: this is Werkzeug's development server. For a real deployment, "
                    "run with a production WSGI server instead, e.g.:")
        logger.info("  gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120")

    app.run(debug=DEBUG, host=HOST, port=PORT)
