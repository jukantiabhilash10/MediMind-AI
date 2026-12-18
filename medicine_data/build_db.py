"""
Builds medimind_medicines.db — a two-tier medicine database.

Tier 1 (clinical_profiles): A smaller set of medicines with verified,
hand-checked dosing/frequency/timing/interaction data — used for reminders,
the conflict checker, and anywhere precise safety info is shown.

Tier 2 (brand_medicines): ~254,000 real Indian market brand-name records
(name, composition, manufacturer, price, pack size) sourced from the open
junioralive/Indian-Medicine-Dataset (MIT-style open dataset on GitHub).
Used for name search & OCR photo-matching breadth. Each brand is linked to
a Tier 1 clinical profile (when one exists) via its active ingredient.

Nothing here fabricates dosage numbers for medicines we haven't verified —
unverified brand records surface composition/manufacturer info only, with
the app clearly flagging when detailed safety data isn't available.
"""
import sqlite3
import pandas as pd
import json
import re
import os

DB_PATH = os.path.join(os.path.dirname(__file__), 'medimind_medicines.db')
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)

conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# ---------------------------------------------------------------------------
# TIER 1: Clinically-verified profiles (rich schema: dosage, frequency,
# timing, conflicts, prescription_required). This is the original
# hand-curated 15-medicine set from earlier in the project, kept as the
# authoritative source for anything safety-critical.
# ---------------------------------------------------------------------------
cur.execute("""
CREATE TABLE clinical_profiles (
    generic_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    generic_name TEXT,
    description TEXT,
    uses TEXT,              -- JSON array
    side_effects TEXT,      -- JSON array or text
    dosage TEXT,
    frequency TEXT,
    timing TEXT,
    category TEXT,
    prescription_required INTEGER,
    conflicts_with TEXT,    -- JSON array
    image TEXT,
    verified INTEGER NOT NULL  -- 1 = hand-verified dosing/interactions, 0 = uses/side-effects only
)
""")

VERIFIED_PROFILES = [
    # (generic_key, name, generic_name, uses_list, dosage, side_effects, precautions,
    #  conditions_list, frequency, timing, category, prescription_required, conflicts_list)
    ("paracetamol", "Paracetamol", "Acetaminophen",
     "Used for reducing fever and relieving mild to moderate pain including headache, muscle aches, arthritis, backache, toothaches, and common cold symptoms",
     "Adults: 500-1000mg every 4-6 hours, Maximum 4000mg per day. Children: Based on weight (10-15mg/kg)",
     "Rare but may include nausea, skin rash, allergic reactions. Overdose can cause serious liver damage",
     "Avoid alcohol, consult doctor if you have liver disease, inform doctor about all medications",
     ["Fever", "Headache", "Body Pain", "Cold", "Flu"], "Every 6 hours", "After food",
     "Pain Relief & Fever", 0, ["Warfarin (mild)", "Alcohol"]),
    ("dolo 650", "Dolo 650", "Paracetamol 650mg",
     "Effective for fever reduction and relief from mild to moderate pain, body ache, and headache",
     "Adults: 1 tablet (650mg) every 4-6 hours as needed, Maximum 4 tablets per day",
     "Generally safe. Rare: nausea, allergic reactions. Overdose can damage liver",
     "Do not exceed recommended dose, avoid with other paracetamol products, limit alcohol intake",
     ["High Fever", "Body Pain", "Headache", "Post-vaccination fever"], "Every 6 hours", "After food",
     "Pain Relief & Fever", 0, ["Alcohol", "Other paracetamol products"]),
    ("cetirizine", "Cetirizine", "Cetirizine Hydrochloride",
     "Antihistamine used for allergic rhinitis, hay fever, urticaria (hives), allergic conjunctivitis, and other allergy symptoms",
     "Adults and children over 6 years: 10mg once daily. Children 2-6 years: 5mg once daily",
     "Drowsiness, dry mouth, fatigue, headache, dizziness. Less drowsy than older antihistamines",
     "May cause drowsiness - avoid driving/operating machinery. Consult doctor if pregnant/breastfeeding",
     ["Allergies", "Hay Fever", "Skin Rash", "Itching", "Cold Symptoms"], "Once daily", "At night before sleep",
     "Antihistamine", 0, ["Sedatives", "Alcohol"]),
    ("azithromycin", "Azithromycin", "Azithromycin",
     "Broad-spectrum antibiotic for bacterial infections including respiratory infections, skin infections, ear infections, and sexually transmitted diseases",
     "Usually 500mg on day 1, then 250mg daily for 4 days. Or 500mg once daily for 3 days depending on condition",
     "Nausea, diarrhea, stomach pain, vomiting, headache. Rare: irregular heartbeat, liver problems",
     "Complete full course even if feeling better. Inform doctor about heart/liver problems. Take on empty stomach or with food",
     ["Bacterial Infections", "Respiratory Infections", "Throat Infection", "Pneumonia"], "Once daily", "After food or as directed",
     "Antibiotic", 1, ["Antacids (take 2 hours apart)", "Warfarin", "Digoxin"]),
    ("ors", "ORS (Oral Rehydration Solution)", "Electrolyte Solution",
     "Prevents and treats dehydration caused by diarrhea, vomiting, excessive sweating, or heat exhaustion",
     "Adults: 200-400ml after each loose motion. Children: 50-100ml after each loose motion. Sip slowly",
     "Very safe. Rare: mild nausea if consumed too quickly. Excessive use may cause electrolyte imbalance",
     "Prepare fresh solution as per packet instructions. Use clean water. Consume within 24 hours",
     ["Diarrhea", "Dehydration", "Vomiting", "Heat Exhaustion"], "After each loose motion or as needed", "Any time - sip slowly",
     "Rehydration", 0, []),
    ("amoxicillin", "Amoxicillin", "Amoxicillin",
     "Antibiotic for bacterial infections including ear infections, throat infections, pneumonia, urinary tract infections, and skin infections",
     "Adults: 250-500mg three times daily. Children: Based on weight. Usually 7-10 day course",
     "Nausea, diarrhea, skin rash, yeast infections. Allergic reactions in penicillin-sensitive individuals",
     "Inform doctor if allergic to penicillin. Complete full course. Take with or without food",
     ["Bacterial Infections", "Ear Infection", "Throat Infection", "UTI"], "Three times daily", "Every 8 hours with or without food",
     "Antibiotic", 1, ["Oral contraceptives (reduced effectiveness)", "Methotrexate"]),
    ("ibuprofen", "Ibuprofen", "Ibuprofen",
     "NSAID for pain relief, fever reduction, and anti-inflammatory treatment for arthritis, menstrual cramps, headaches, and minor injuries",
     "Adults: 200-400mg every 4-6 hours as needed. Maximum 1200mg per day without prescription",
     "Stomach upset, heartburn, nausea, dizziness. Long-term use: stomach ulcers, kidney problems",
     "Take with food. Avoid if you have stomach ulcers or kidney disease. Not recommended in late pregnancy",
     ["Pain", "Inflammation", "Fever", "Arthritis", "Menstrual Cramps"], "Every 6-8 hours", "After food",
     "NSAID", 0, ["Aspirin", "Blood thinners", "ACE inhibitors"]),
    ("omeprazole", "Omeprazole", "Omeprazole",
     "Proton pump inhibitor for treating acid reflux, GERD, heartburn, stomach ulcers, and preventing NSAID-induced ulcers",
     "Adults: 20-40mg once daily before breakfast. Usually 4-8 week course depending on condition",
     "Headache, stomach pain, nausea, diarrhea, gas. Long-term use may affect calcium/magnesium absorption",
     "Take 30-60 minutes before first meal. Do not crush capsules. Consult doctor for long-term use",
     ["Acidity", "GERD", "Heartburn", "Stomach Ulcer"], "Once daily", "Before breakfast (empty stomach)",
     "Antacid/PPI", 0, ["Clopidogrel (reduced effectiveness)", "Some antifungals"]),
    ("metformin", "Metformin", "Metformin Hydrochloride",
     "First-line treatment for type 2 diabetes. Helps control blood sugar levels by improving insulin sensitivity",
     "Adults: Start 500mg once or twice daily with meals. Gradually increase to 1000-2000mg per day in divided doses",
     "Nausea, diarrhea, stomach upset (usually temporary). Rare: lactic acidosis, vitamin B12 deficiency",
     "Take with meals. Monitor kidney function. Stop before surgery. Avoid excessive alcohol",
     ["Type 2 Diabetes", "Prediabetes", "PCOS"], "Twice daily", "With breakfast and dinner",
     "Antidiabetic", 1, ["Contrast dye (stop 48hrs before scan)", "Alcohol"]),
    ("aspirin", "Aspirin", "Acetylsalicylic Acid",
     "Pain relief, fever reduction, anti-inflammatory, and blood thinner to prevent heart attacks and strokes in at-risk patients",
     "Pain/fever: 325-650mg every 4-6 hours. Heart protection: 75-100mg once daily as prescribed",
     "Stomach upset, heartburn, increased bleeding risk, allergic reactions. Can cause stomach ulcers",
     "Take with food. Not for children/teens with viral infections (Reye's syndrome risk). Avoid before surgery",
     ["Pain", "Fever", "Heart Disease Prevention", "Stroke Prevention"], "Varies by use", "With or after food",
     "NSAID/Blood Thinner", 0, ["Ibuprofen", "Blood thinners", "Methotrexate"]),
    ("pantoprazole", "Pantoprazole", "Pantoprazole Sodium",
     "Proton pump inhibitor for acid reflux, GERD, and stomach ulcers; often prescribed alongside other medicines to protect the stomach",
     "Adults: 40mg once daily before breakfast, typically for 2-8 weeks depending on condition",
     "Headache, diarrhea, nausea, stomach pain. Long-term use may reduce magnesium and B12 absorption",
     "Take on empty stomach 30 minutes before food. Do not crush tablets. Consult doctor for use beyond 8 weeks",
     ["Acidity", "GERD", "Stomach Ulcer", "Gastritis"], "Once daily", "Before breakfast (empty stomach)",
     "Antacid/PPI", 0, ["Clopidogrel (reduced effectiveness)", "Atazanavir"]),
    ("vitamin d3", "Vitamin D3", "Cholecalciferol",
     "Supports bone health, calcium absorption, and immune function; used to treat or prevent Vitamin D deficiency",
     "Adults: 60,000 IU once weekly for 8 weeks (deficiency) or 1000-2000 IU daily (maintenance), as advised by doctor",
     "Rare at normal doses. Excess intake may cause nausea, weakness, or high calcium levels",
     "Get periodic blood levels checked. Avoid self-medicating high doses for long periods",
     ["Vitamin D Deficiency", "Bone Weakness", "Fatigue"], "Once weekly or daily (as prescribed)", "After food",
     "Vitamin Supplement", 0, ["Thiazide diuretics (increased calcium risk)"]),
    ("losartan", "Losartan", "Losartan Potassium",
     "Angiotensin receptor blocker (ARB) used to treat high blood pressure and protect kidneys in diabetic patients",
     "Adults: 50mg once daily, may be increased to 100mg based on blood pressure response",
     "Dizziness, fatigue, high potassium levels. Rare: swelling of face/throat (seek help immediately)",
     "Monitor blood pressure and kidney function regularly. Avoid in pregnancy. Limit potassium-rich foods/salt substitutes",
     ["High Blood Pressure", "Hypertension", "Diabetic Kidney Protection"], "Once daily", "Same time each day, with or without food",
     "Antihypertensive", 1, ["Potassium supplements", "NSAIDs", "Lithium"]),
    ("atorvastatin", "Atorvastatin", "Atorvastatin Calcium",
     "Statin medicine used to lower LDL cholesterol and reduce risk of heart attack and stroke",
     "Adults: 10-20mg once daily, may be increased up to 80mg based on cholesterol levels",
     "Muscle pain, headache, digestive issues. Rare: liver enzyme changes, severe muscle breakdown",
     "Avoid grapefruit juice. Report unexplained muscle pain immediately. Periodic liver function tests recommended",
     ["High Cholesterol", "Heart Disease Prevention"], "Once daily", "At night",
     "Statin (Cholesterol)", 1, ["Grapefruit juice", "Certain antibiotics (clarithromycin)", "Alcohol"]),
    ("ambroxol", "Ambroxol", "Ambroxol Hydrochloride",
     "Mucolytic that thins and loosens mucus, used for cough with phlegm, bronchitis, and chest congestion",
     "Adults: 30mg (10ml syrup or 1 tablet) two to three times daily",
     "Mild nausea, stomach upset, rarely allergic skin reactions",
     "Drink plenty of water to help loosen mucus. Use caution in patients with stomach ulcers",
     ["Cough with Phlegm", "Bronchitis", "Chest Congestion"], "Two to three times daily", "After food",
     "Mucolytic/Cough", 0, ["Cough suppressants (avoid combining)"]),
]

for (gkey, name, generic_name, uses, dosage, side_effects, precautions, conditions,
     frequency, timing, category, rx, conflicts) in VERIFIED_PROFILES:
    cur.execute("""
        INSERT INTO clinical_profiles
        (generic_key, name, generic_name, description, uses, side_effects, dosage,
         frequency, timing, category, prescription_required, conflicts_with, image, verified)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
    """, (gkey, name, generic_name, uses,
          json.dumps(conditions), side_effects + " | Precautions: " + precautions, dosage,
          frequency, timing, category, rx, json.dumps(conflicts),
          "https://images.unsplash.com/photo-1584308666744-24d5c474f2ae?w=500"))

# ---------------------------------------------------------------------------
# TIER 1b: Additional clinical profiles from the open, MIT-licensed
# darkknight25/medical_medicine_dataset (WHO/FDA/BNF/MedlinePlus sourced).
# These have real uses/side-effects/description but NOT hand-verified
# dosing/frequency/conflicts, so they're marked verified=0. The app must
# not fabricate a dosage schedule for these — it shows what we have and
# tells the user to follow their prescription for exact timing.
# ---------------------------------------------------------------------------
KNOWN_OTC = {
    "paracetamol", "ibuprofen", "cetirizine", "loratadine", "fexofenadine",
    "omeprazole", "calcium carbonate", "vitamin d3", "folic acid",
    "multivitamin", "aspirin", "senna", "lactulose", "loperamide",
    "iron supplements", "diphenhydramine", "hydroxyzine",
}

added_generics = {row[0] for row in VERIFIED_PROFILES}
seen_names = set(n for n in added_generics)

with open(os.path.join(os.path.dirname(__file__), 'clinical_profiles_raw.jsonl')) as f:
    for line in f:
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        name = rec['medicine_name']
        gkey = name.lower().strip()
        if gkey in seen_names:
            continue
        seen_names.add(gkey)
        is_otc = gkey in KNOWN_OTC
        cur.execute("""
            INSERT INTO clinical_profiles
            (generic_key, name, generic_name, description, uses, side_effects, dosage,
             frequency, timing, category, prescription_required, conflicts_with, image, verified)
            VALUES (?, ?, NULL, ?, ?, ?, NULL, NULL, NULL, NULL, ?, '[]', NULL, 0)
        """, (gkey, name, rec.get('description', ''),
              json.dumps(rec.get('uses', [])), json.dumps(rec.get('side_effects', [])),
              0 if is_otc else 1))

conn.commit()
n_profiles = cur.execute("SELECT COUNT(*) FROM clinical_profiles").fetchone()[0]
n_verified = cur.execute("SELECT COUNT(*) FROM clinical_profiles WHERE verified=1").fetchone()[0]
print(f"clinical_profiles: {n_profiles} total ({n_verified} fully verified with dosing/conflicts)")

# ---------------------------------------------------------------------------
# TIER 2: Bulk multi-market brand-name catalog for search & OCR breadth.
# Currently covers India (~254k) and Egypt (~25k), two very different
# regulatory markets, both linked to clinical_profiles via a normalized
# generic_key extracted from the active ingredient(s). Designed so more
# countries can be added later with the same schema.
# ---------------------------------------------------------------------------
cur.execute("""
CREATE TABLE brand_medicines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market TEXT NOT NULL,          -- 'India', 'Egypt', etc.
    brand_name TEXT NOT NULL,
    brand_name_lower TEXT NOT NULL,
    brand_name_local TEXT,         -- e.g. Arabic transliteration alias
    price REAL,
    price_currency TEXT,
    is_discontinued INTEGER,
    manufacturer TEXT,
    category TEXT,                 -- Indian 'type' / Egyptian 'drug_class'
    pack_or_route TEXT,            -- Indian pack size / Egyptian route of administration
    composition1 TEXT,
    composition2 TEXT,
    generic_key TEXT
)
""")


def extract_generic_key(composition, separator=None):
    """Pull a normalized active-ingredient name out of a composition string
    for linking a brand record to a clinical_profiles entry. Handles both
    'Paracetamol  (500mg) ' (Indian style, dosage in parens) and
    'CETIRIZINE' / 'DAPAGLIFLOZIN+METFORMIN' (Egyptian style, '+' separated
    combinations, ALL CAPS, no parens) by taking the first ingredient."""
    if not isinstance(composition, str) or not composition.strip():
        return None
    name = composition
    if separator:
        name = name.split(separator)[0]
    name = re.sub(r'\([^)]*\)', '', name)  # strip dosage in parentheses, if any
    name = re.sub(r'\s+', ' ', name).strip().lower()
    return name or None


all_brand_rows = []

# --- India (~254k) ---
df_in = pd.read_csv('indian_medicine_data.csv')
df_in.columns = ['id', 'name', 'price', 'is_discontinued', 'manufacturer_name',
                  'type', 'pack_size_label', 'short_composition1', 'short_composition2']

for r in df_in.itertuples(index=False):
    gkey_raw = extract_generic_key(r.short_composition1)
    gkey = gkey_raw if gkey_raw in seen_names else None
    all_brand_rows.append((
        'India', str(r.name), str(r.name).lower(), None,
        float(r.price) if pd.notna(r.price) else None, 'INR',
        1 if r.is_discontinued else 0,
        str(r.manufacturer_name) if pd.notna(r.manufacturer_name) else None,
        str(r.type) if pd.notna(r.type) else None,
        str(r.pack_size_label) if pd.notna(r.pack_size_label) else None,
        str(r.short_composition1) if pd.notna(r.short_composition1) else None,
        str(r.short_composition2) if pd.notna(r.short_composition2) else None,
        gkey
    ))

print(f"Prepared {len(all_brand_rows)} India rows")

# --- Egypt (~25k), CC0-licensed, adds a second regulatory market + Arabic aliases ---
df_eg = pd.read_csv('egyptian_drugs.csv')
egypt_start = len(all_brand_rows)

for r in df_eg.itertuples(index=False):
    gkey_raw = extract_generic_key(r.scientific_name, separator='+')
    gkey = gkey_raw if gkey_raw in seen_names else None
    all_brand_rows.append((
        'Egypt', str(r.commercial_name_en), str(r.commercial_name_en).lower(),
        str(r.commercial_name_ar) if pd.notna(r.commercial_name_ar) else None,
        float(r.price_egp) if pd.notna(r.price_egp) else None, 'EGP',
        None,  # no discontinued flag in this dataset
        str(r.manufacturer) if pd.notna(r.manufacturer) else None,
        str(r.drug_class) if pd.notna(r.drug_class) else None,
        str(r.route) if pd.notna(r.route) else None,
        str(r.scientific_name) if pd.notna(r.scientific_name) else None,
        None,
        gkey
    ))

print(f"Prepared {len(all_brand_rows) - egypt_start} Egypt rows")

cur.executemany("""
    INSERT INTO brand_medicines
    (market, brand_name, brand_name_lower, brand_name_local, price, price_currency,
     is_discontinued, manufacturer, category, pack_or_route, composition1, composition2, generic_key)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
""", all_brand_rows)

conn.commit()

# Indexes for fast lookup (name search, generic linking, OCR matching)
cur.execute("CREATE INDEX idx_brand_name_lower ON brand_medicines(brand_name_lower)")
cur.execute("CREATE INDEX idx_brand_name_local ON brand_medicines(brand_name_local)")
cur.execute("CREATE INDEX idx_brand_generic_key ON brand_medicines(generic_key)")
cur.execute("CREATE INDEX idx_brand_market ON brand_medicines(market)")
conn.commit()

n_brands = cur.execute("SELECT COUNT(*) FROM brand_medicines").fetchone()[0]
n_linked = cur.execute("SELECT COUNT(*) FROM brand_medicines WHERE generic_key IS NOT NULL").fetchone()[0]
for market in ['India', 'Egypt']:
    n_market = cur.execute("SELECT COUNT(*) FROM brand_medicines WHERE market=?", (market,)).fetchone()[0]
    n_market_linked = cur.execute("SELECT COUNT(*) FROM brand_medicines WHERE market=? AND generic_key IS NOT NULL", (market,)).fetchone()[0]
    print(f"  {market}: {n_market} brands, {n_market_linked} linked")
print(f"brand_medicines TOTAL: {n_brands}, {n_linked} linked to a clinical profile")

conn.close()
print(f"\nDatabase built: {DB_PATH}")
print(f"Size: {os.path.getsize(DB_PATH) / 1024 / 1024:.1f} MB")
