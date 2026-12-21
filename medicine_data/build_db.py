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

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DB_PATH = os.path.abspath(os.path.join(SCRIPT_DIR, '..', 'medimind_medicines.db'))
DB_TMP_PATH = os.path.join(SCRIPT_DIR, 'medimind_medicines.db.tmp')
RAW_PROFILES_PATH = os.path.join(SCRIPT_DIR, 'clinical_profiles_raw.jsonl')
INDIA_CSV_PATH = os.path.join(SCRIPT_DIR, 'indian_medicine_data.csv')
EGYPT_CSV_PATH = os.path.join(SCRIPT_DIR, 'egyptian_drugs.csv')

if os.path.exists(DB_TMP_PATH):
    os.remove(DB_TMP_PATH)

# When the raw Indian CSV isn't checked into the repo, preserve the shipped
# brand_medicines rows from ROOT_DB_PATH before rebuilding, and re-link every
# brand's generic_key against the updated clinical_profiles set.
existing_brand_rows = []
if not os.path.exists(INDIA_CSV_PATH) and os.path.exists(ROOT_DB_PATH):
    src_conn = sqlite3.connect(ROOT_DB_PATH)
    existing_brand_rows = src_conn.execute("""
        SELECT market, brand_name, brand_name_lower, brand_name_local, price,
               price_currency, is_discontinued, manufacturer, category,
               pack_or_route, composition1, composition2
        FROM brand_medicines
    """).fetchall()
    src_conn.close()
    print(f"Loaded {len(existing_brand_rows)} existing brand_medicines rows for re-linking")

conn = sqlite3.connect(DB_TMP_PATH)
cur = conn.cursor()

# ---------------------------------------------------------------------------
# TIER 1: Clinically-verified profiles (rich schema: dosage, frequency,
# timing, conflicts, prescription_required). Authoritative dosing/safety data
# checked against FDA/MedlinePlus/NHS clinical references.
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
    ("cefixime", "Cefixime", "Cefixime",
     "Third-generation cephalosporin antibiotic used to treat bacterial infections including urinary tract, throat, ear, and respiratory infections",
     "Adults: Typically 400mg per day (200mg every 12 hours or 400mg once daily depending on infection)",
     "Diarrhea, nausea, abdominal pain, indigestion, gas. Rare: severe watery/bloody diarrhea or allergic rash",
     "Complete the full prescribed course. Inform doctor if allergic to penicillin or cephalosporins",
     ["Bacterial Infections", "UTI", "Respiratory Infections", "Throat Infection"], "Twice daily", "With or after food",
     "Antibiotic", 1, ["Warfarin (increased bleeding risk)"]),
    ("domperidone", "Domperidone", "Domperidone",
     "Prokinetic and antiemetic medicine that speeds stomach emptying and relieves nausea, vomiting, and upper gastric discomfort",
     "Adults: 10mg up to three times daily (max 30mg/day; lowest effective dose for shortest duration, usually max 7 days)",
     "Dry mouth, headache, drowsiness, breast tenderness. Serious rare risk: irregular heartbeat (QT prolongation)",
     "Avoid if you have heart rhythm problems or liver disease. Use extra caution if over 60 years old",
     ["Nausea", "Vomiting", "Indigestion", "Gastroparesis"], "Three times daily", "15-30 minutes before meals",
     "Prokinetic / Antiemetic", 1, ["Clarithromycin", "Erythromycin", "Ketoconazole (QT / CYP3A4 risk)"]),
    ("levocetirizine", "Levocetirizine", "Levocetirizine Dihydrochloride",
     "Second-generation antihistamine used to relieve allergic rhinitis symptoms (sneezing, runny nose, itchy eyes) and chronic hives",
     "Adults and children 12+ years: 5mg once daily. Lower doses may be needed in kidney impairment",
     "Drowsiness, fatigue, dry mouth, headache",
     "Avoid driving until you know how it affects you. Limit alcohol and consult doctor in kidney disease",
     ["Allergies", "Hay Fever", "Hives", "Itching"], "Once daily", "At night",
     "Antihistamine", 0, ["Alcohol", "Sedatives"]),
    ("glimepiride", "Glimepiride", "Glimepiride",
     "Sulfonylurea oral diabetes medicine used alongside diet and exercise to lower blood sugar in type 2 diabetes",
     "Adults: Usually started at 1-2mg once daily with breakfast; maintenance adjusted by doctor up to 8mg/day",
     "Low blood sugar (hypoglycemia: shaking, sweating, dizziness), nausea, headache, weight gain",
     "Never skip meals after taking it. Monitor blood glucose regularly and carry fast-acting sugar for lows",
     ["Type 2 Diabetes"], "Once daily", "With breakfast (first main meal)",
     "Antidiabetic", 1, ["Insulin", "Alcohol", "NSAIDs", "Propranolol (masks hypoglycemia)"]),
    ("ondansetron", "Ondansetron", "Ondansetron",
     "Antiemetic (5-HT3 antagonist) used to prevent and treat nausea and vomiting from surgery, chemotherapy, radiation, or acute gastroenteritis",
     "Adults: Typically 4-8mg every 8-12 hours as directed (or 16mg 1 hour before anesthesia as prescribed)",
     "Headache, constipation, fatigue, dizziness. Rare: serotonin syndrome or heart rhythm changes (QT prolongation)",
     "Inform doctor about heart rhythm conditions or antidepressants before use",
     ["Nausea", "Vomiting", "Post-operative Nausea"], "Every 8 hours", "With or without food",
     "Antiemetic", 1, ["Apomorphine (contraindicated)", "Sertraline / SSRIs (serotonin risk)", "QT-prolonging drugs"]),
    ("rabeprazole", "Rabeprazole", "Rabeprazole Sodium",
     "Proton pump inhibitor (PPI) that reduces stomach acid to treat GERD, acid reflux, heartburn, and stomach ulcers",
     "Adults: Typically 20mg once daily before breakfast for 4-8 weeks (swallow delayed-release tablets whole)",
     "Headache, nausea, diarrhea, constipation, gas. Long-term use: low magnesium or bone fracture risk",
     "Swallow whole; do not crush or chew tablets. Consult doctor before long-term daily use",
     ["Acidity", "GERD", "Heartburn", "Stomach Ulcer"], "Once daily", "Before breakfast (empty stomach)",
     "Antacid/PPI", 1, ["Atazanavir", "Methotrexate", "Ketoconazole", "Iron supplements"]),
    ("levofloxacin", "Levofloxacin", "Levofloxacin",
     "Fluoroquinolone antibiotic used to treat bacterial infections including pneumonia, sinusitis, skin infections, and UTIs",
     "Adults: Typically 250mg, 500mg, or 750mg once every 24 hours depending on infection",
     "Nausea, diarrhea, headache, dizziness, insomnia. Serious rare warnings: tendon rupture, nerve damage, QT prolongation",
     "Drink plenty of fluids. Stop and call a doctor immediately if you feel tendon pain or swelling",
     ["Bacterial Infections", "Pneumonia", "UTI", "Sinusitis"], "Once daily", "Same time each day, with or without food",
     "Antibiotic", 1, ["Calcium Carbonate / Antacids (separate 2 hours)", "Iron supplements", "Prednisolone (tendon risk)", "Warfarin"]),
    ("ciprofloxacin", "Ciprofloxacin", "Ciprofloxacin",
     "Fluoroquinolone antibiotic used to treat urinary tract infections, respiratory infections, abdominal infections, and bacterial diarrhea",
     "Adults: Immediate-release 250-750mg every 12 hours (or extended-release 500-1000mg once daily)",
     "Nausea, vomiting, diarrhea, rash. Serious rare risks: tendon inflammation/rupture and peripheral neuropathy",
     "Avoid taking alone with dairy or mineral antacids. Stay well hydrated and complete full course",
     ["Bacterial Infections", "UTI", "Gastrointestinal Infection"], "Twice daily", "With or after food (separate from dairy/antacids)",
     "Antibiotic", 1, ["Calcium Carbonate / Antacids (separate 2+ hours)", "Sucralfate", "Theophylline", "Tizanidine", "Warfarin"]),
    ("amlodipine", "Amlodipine", "Amlodipine Besylate",
     "Calcium channel blocker used to treat high blood pressure (hypertension), coronary artery disease, and chest pain (angina)",
     "Adults: Usually started at 5mg once daily, adjusted up to a maximum of 10mg once daily",
     "Ankle/foot swelling (peripheral edema), dizziness, flushing, fatigue, palpitations",
     "Stand up slowly if dizzy. Do not stop blood pressure medication abruptly without medical advice",
     ["High Blood Pressure", "Hypertension", "Angina"], "Once daily", "Same time each day, with or without food",
     "Antihypertensive", 1, ["Simvastatin (limit simvastatin to 20mg/day)", "Clarithromycin", "Grapefruit juice"]),
    ("montelukast", "Montelukast", "Montelukast Sodium",
     "Leukotriene receptor antagonist used for chronic asthma prevention, exercise-induced bronchospasm, and allergic rhinitis",
     "Adults (15+ years): One 10mg tablet once daily (taken in the evening for asthma)",
     "Headache, stomach pain, fatigue, sore throat. Rare warning: mood or behavioral changes",
     "Not a rescue inhaler for sudden asthma attacks. Seek medical help if mood/sleep changes occur",
     ["Asthma", "Allergic Rhinitis", "Allergies"], "Once daily", "At night (evening)",
     "Asthma / Allergy", 1, ["Phenobarbital", "Rifampin"]),
    ("albendazole", "Albendazole", "Albendazole",
     "Antiparasitic medicine used to treat intestinal worm infections (roundworm, hookworm, pinworm, tapeworm) and systemic parasites",
     "Adults: Common intestinal worms: single 400mg dose; systemic tissue infections require multi-week doctor-prescribed courses",
     "Headache, nausea, abdominal pain, dizziness, temporary hair thinning; elevated liver enzymes on long courses",
     "Take with a meal for better absorption. Avoid in pregnancy unless specifically directed by a specialist",
     ["Worm Infestation", "Parasitic Infection"], "Once daily", "With food",
     "Antiparasitic", 1, ["Dexamethasone", "Cimetidine", "Phenytoin", "Praziquantel"]),
    ("gliclazide", "Gliclazide", "Gliclazide",
     "Sulfonylurea oral medication used to lower blood sugar levels in adults with type 2 diabetes",
     "Adults: Once or twice daily with or immediately after breakfast/meals as prescribed (varies by immediate vs modified release)",
     "Low blood sugar (hypoglycemia: sweating, shaking, hunger), indigestion, nausea, mild stomach ache",
     "Take with food and never skip meals. Monitor blood sugar regularly",
     ["Type 2 Diabetes"], "Once daily", "With breakfast (first main meal)",
     "Antidiabetic", 1, ["Alcohol", "NSAIDs", "Ciprofloxacin", "Propranolol (masks hypoglycemia)"]),
    ("clindamycin", "Clindamycin", "Clindamycin Hydrochloride",
     "Lincosamide antibiotic used to treat dental, skin, soft-tissue, bone, and anaerobic bacterial infections",
     "Adults: Typically 150-450mg orally every 6 hours depending on infection severity",
     "Diarrhea, nausea, stomach pain, metallic taste. Serious risk: C. difficile severe watery/bloody diarrhea",
     "Swallow capsules with a full glass of water while upright and stay upright for 30 minutes",
     ["Bacterial Infections", "Dental Infection", "Skin Infection"], "Every 6 hours", "With full glass of water (stay upright 30 mins)",
     "Antibiotic", 1, ["Rifampin", "Neuromuscular blockers"]),
    ("fexofenadine", "Fexofenadine", "Fexofenadine Hydrochloride",
     "Non-drowsy second-generation antihistamine used for hay fever, seasonal allergies, and chronic hives (urticaria)",
     "Adults: 180mg once daily or 60mg twice daily depending on strength and indication",
     "Headache, mild drowsiness or fatigue in some people, nausea, dry mouth",
     "Take with plain water only — fruit juices (apple, orange, grapefruit) sharply reduce absorption",
     ["Allergies", "Hay Fever", "Hives"], "Once daily", "With plain water (avoid fruit juice)",
     "Antihistamine", 0, ["Calcium Carbonate / Antacids (separate 2 hours)", "Fruit juices", "Erythromycin"]),
    ("sucralfate", "Sucralfate", "Sucralfate",
     "Mucosal protectant that coats and shields stomach and duodenal ulcers from acid to promote healing",
     "Adults: Active ulcer: 1g four times daily on an empty stomach; maintenance: 2g twice daily",
     "Constipation, dry mouth, nausea, mild stomach upset, dizziness",
     "Separate sucralfate from all other oral medicines and antacids by at least 2 hours",
     ["Stomach Ulcer", "Duodenal Ulcer", "Gastritis"], "Four times daily", "1 hour before meals on empty stomach",
     "Gastroprotective", 1, ["Ciprofloxacin", "Levofloxacin", "Levothyroxine", "Digoxin", "Phenytoin (separate 2+ hours)"]),
    ("esomeprazole", "Esomeprazole", "Esomeprazole Magnesium",
     "Proton pump inhibitor (PPI) that lowers stomach acid to treat GERD, heartburn, and stomach ulcers",
     "Adults: Typically 20-40mg once daily in the morning 30-60 minutes before the first meal",
     "Headache, diarrhea, nausea, stomach pain, dry mouth, gas",
     "Take before breakfast. Consult a doctor if heartburn persists beyond 2 weeks",
     ["Acidity", "GERD", "Heartburn", "Stomach Ulcer"], "Once daily", "Before breakfast (empty stomach)",
     "Antacid/PPI", 0, ["Clopidogrel (reduced effectiveness)", "Warfarin", "Ketoconazole"]),
    ("dapagliflozin", "Dapagliflozin", "Dapagliflozin",
     "SGLT2 inhibitor used for type 2 diabetes, heart failure, and chronic kidney disease by helping kidneys excrete excess glucose",
     "Adults: Standard maintenance dose is usually 10mg once daily",
     "Increased urination, genital yeast infections (thrush), urinary tract infections, dizziness from fluid loss",
     "Stay well hydrated. Ask doctor about temporarily pausing during severe vomiting, diarrhea, or fever",
     ["Type 2 Diabetes", "Heart Failure", "Kidney Protection"], "Once daily", "In the morning, with or without food",
     "Antidiabetic", 1, ["Insulin", "Glimepiride", "Gliclazide", "Furosemide (dehydration risk)"]),
    ("ramipril", "Ramipril", "Ramipril",
     "ACE inhibitor that widens blood vessels to lower high blood pressure, treat heart failure, and protect heart/kidney health",
     "Adults: Dose individualized by doctor (usually once or twice daily; first dose often advised at bedtime)",
     "Persistent dry tickly cough, dizziness upon standing, headache, fatigue, high potassium",
     "Monitor kidney function and potassium periodically. Avoid in pregnancy and avoid potassium salt substitutes",
     ["High Blood Pressure", "Hypertension", "Heart Failure"], "Once daily", "Same time each day, with or without food",
     "Antihypertensive", 1, ["NSAIDs", "Potassium supplements", "Furosemide", "Spironolactone"]),
    ("tamsulosin", "Tamsulosin", "Tamsulosin Hydrochloride",
     "Alpha-blocker used in men to relax prostate and bladder-neck muscles and ease urination in benign prostatic hyperplasia (BPH)",
     "Adults: Start 0.4mg once daily; may be increased to 0.8mg once daily after 2-4 weeks if needed",
     "Dizziness, lightheadedness upon standing, runny nose, abnormal ejaculation, headache",
     "Swallow capsules whole — do not crush or chew. Inform eye surgeon before cataract surgery",
     ["Enlarged Prostate (BPH)", "Difficulty Urinating"], "Once daily", "30 minutes after the same meal daily",
     "Urology (BPH)", 1, ["Other alpha-blockers", "Antihypertensives", "Ketoconazole"]),
    ("propranolol", "Propranolol", "Propranolol Hydrochloride",
     "Non-selective beta-blocker used for high blood pressure, angina, heart rhythm control, migraine prevention, and tremors",
     "Adults: Immediate-release usually 2-4 times daily (e.g., 40mg twice daily); extended-release once daily as prescribed",
     "Fatigue, dizziness, cold fingers/toes, sleep changes or vivid dreams, slow heart rate",
     "Never stop abruptly (can trigger chest pain or blood pressure spikes). Use caution or avoid in asthma/COPD",
     ["High Blood Pressure", "Migraine Prevention", "Tremors", "Angina"], "Twice daily", "Same time each day (never stop abruptly)",
     "Beta-blocker", 1, ["Salbutamol (bronchospasm risk)", "NSAIDs", "Glimepiride / Insulin (masks low blood sugar)", "Amlodipine"]),
    ("doxycycline", "Doxycycline", "Doxycycline",
     "Tetracycline broad-spectrum antibiotic used for respiratory, skin, urinary, tick-borne infections, severe acne, and malaria prevention",
     "Adults: Typically 100mg every 12 hours or 100-200mg day 1 then 100mg daily (varies by condition)",
     "Nausea, stomach upset, diarrhea, strong sun sensitivity (photosensitivity), esophageal irritation",
     "Take with a full glass of water while upright and avoid lying down for 30 minutes. Use sunscreen outdoors",
     ["Bacterial Infections", "Acne", "Respiratory Infections", "Malaria Prevention"], "Twice daily", "With full glass of water (stay upright 30 mins)",
     "Antibiotic", 1, ["Calcium Carbonate / Antacids (separate 2 hours)", "Iron supplements", "Warfarin", "Oral contraceptives"]),
    ("metronidazole", "Metronidazole", "Metronidazole",
     "Antibiotic and antiprotozoal medicine used for anaerobic bacterial, dental, abdominal, and parasitic infections",
     "Adults: Commonly 250-750mg (often 500mg) every 6-8 hours for 7-14 days depending on infection",
     "Metallic taste, nausea, stomach cramps, diarrhea, headache, dizziness. Rare: nerve tingling on long courses",
     "Strictly avoid all alcohol during treatment and for 72 hours after the last dose",
     ["Bacterial Infections", "Dental Infection", "Parasitic Infection"], "Every 8 hours", "With or after food",
     "Antibiotic", 1, ["Alcohol (avoid during and 72 hours after)", "Warfarin", "Lithium", "Disulfiram"]),
    ("loratadine", "Loratadine", "Loratadine",
     "Non-drowsy second-generation antihistamine used for allergic rhinitis, hay fever, and chronic skin hives",
     "Adults: 10mg once daily (spaced or lowered in severe liver impairment)",
     "Generally well tolerated; occasional headache, fatigue, or dry mouth",
     "Consult a doctor if symptoms do not improve or if you have severe liver disease",
     ["Allergies", "Hay Fever", "Skin Rash"], "Once daily", "Any time, with or without food",
     "Antihistamine", 0, ["Erythromycin", "Ketoconazole", "Cimetidine"]),
    ("clopidogrel", "Clopidogrel", "Clopidogrel Bisulfate",
     "Antiplatelet blood thinner used to prevent dangerous blood clots, heart attacks, and strokes",
     "Adults: Standard maintenance dose is 75mg once daily (300mg loading dose in acute hospital settings)",
     "Easy bruising, longer bleeding from cuts, nosebleeds, indigestion, stomach pain",
     "Inform all doctors and dentists before surgery. Seek urgent care for black stools or unusual bleeding",
     ["Heart Attack Prevention", "Stroke Prevention", "Antiplatelet Therapy"], "Once daily", "Same time each day, with or without food",
     "Blood Thinner / Antiplatelet", 1, ["Aspirin", "NSAIDs", "Warfarin", "Omeprazole", "Esomeprazole"]),
    ("levothyroxine", "Levothyroxine", "Levothyroxine Sodium",
     "Synthetic thyroid hormone replacement used to treat hypothyroidism (underactive thyroid gland)",
     "Adults: Dose is individualized by weight, age, and TSH lab tests; taken once daily",
     "No side effects when properly balanced; excess dose causes palpitations, tremors, sweating, insomnia, weight loss",
     "Take consistently on an empty stomach before breakfast; get TSH blood levels checked regularly",
     ["Hypothyroidism", "Thyroid Hormone Replacement"], "Once daily", "Before breakfast (30-60 mins on empty stomach)",
     "Thyroid Hormone", 1, ["Calcium Carbonate (separate 4 hours)", "Iron supplements (separate 4 hours)", "Sucralfate", "Antacids"]),
    ("folic acid", "Folic Acid", "Folic Acid (Vitamin B9)",
     "Essential B-vitamin used to treat or prevent folate deficiency, megaloblastic anemia, and support early pregnancy",
     "Adults: Typically 400-800mcg daily for prevention/pregnancy support, or 1mg daily for deficiency",
     "Very safe at standard doses; rare mild stomach upset or allergic skin reaction",
     "Do not use to treat anemia without confirming vitamin B12 levels with your doctor",
     ["Folate Deficiency", "Anemia", "Pregnancy Support"], "Once daily", "Any time, with or without food",
     "Vitamin Supplement", 0, ["Phenytoin", "Methotrexate", "Nitrofurantoin"]),
    ("calcium carbonate", "Calcium Carbonate", "Calcium Carbonate",
     "Dietary calcium supplement for bone health and fast-acting antacid for occasional heartburn and indigestion",
     "Adults: Supplement doses taken with meals; antacid 2-4 tablets (500-1000mg) chewed as needed after meals",
     "Constipation, gas, bloating. Excessive long-term intake may raise kidney stone or blood calcium risk",
     "Separate calcium carbonate by at least 2 hours from antibiotics, iron, and thyroid medicines",
     ["Calcium Deficiency", "Heartburn", "Indigestion"], "Twice daily", "With or after meals (separate 2 hrs from other meds)",
     "Supplement / Antacid", 0, ["Ciprofloxacin", "Levofloxacin", "Doxycycline", "Levothyroxine", "Iron supplements"]),
    ("simvastatin", "Simvastatin", "Simvastatin",
     "Statin medication that lowers LDL cholesterol and triglycerides to reduce heart attack and stroke risk",
     "Adults: Usually started at 10-20mg once daily in the evening (standard max 40mg/day)",
     "Headache, muscle aches, constipation, nausea. Rare serious risk: severe muscle breakdown (myopathy)",
     "Avoid grapefruit juice and report unexplained muscle pain, tenderness, or weakness immediately",
     ["High Cholesterol", "Heart Disease Prevention"], "Once daily", "At night (evening)",
     "Statin (Cholesterol)", 1, ["Amlodipine (limit simvastatin to 20mg/day)", "Clarithromycin", "Grapefruit juice", "Cyclosporine"]),
    ("sitagliptin", "Sitagliptin", "Sitagliptin Phosphate",
     "DPP-4 inhibitor oral medicine used alongside diet and exercise to improve blood sugar control in type 2 diabetes",
     "Adults: Standard dose is 100mg once daily (reduced in moderate-to-severe kidney impairment)",
     "Stuffy/runny nose, sore throat, headache. Seek urgent care for severe upper stomach pain spreading to the back",
     "Lower dose may be needed with kidney disease; report persistent abdominal pain or leg swelling",
     ["Type 2 Diabetes"], "Once daily", "Same time each day, with or without food",
     "Antidiabetic", 1, ["Insulin", "Glimepiride", "Gliclazide (hypoglycemia risk)"]),
    ("salbutamol", "Salbutamol", "Salbutamol (Albuterol)",
     "Fast-acting reliever bronchodilator inhaler used for quick relief of asthma attacks, wheezing, and COPD breathlessness",
     "Adults: Rescue inhaler 1-2 puffs every 4-6 hours as needed for symptoms or before exercise",
     "Mild hand tremors, feeling jittery, temporary fast heartbeat (palpitations), mild headache",
     "If you need your reliever inhaler more than twice a week, see your doctor to review asthma control",
     ["Asthma", "COPD", "Breathing Difficulty"], "Every 6 hours", "As needed (shake inhaler well before use)",
     "Bronchodilator", 1, ["Propranolol (bronchospasm risk)", "Furosemide (low potassium)", "Theophylline"]),
    ("empagliflozin", "Empagliflozin", "Empagliflozin",
     "SGLT2 inhibitor used to treat type 2 diabetes, heart failure, and chronic kidney disease",
     "Adults: Usually 10mg once daily in the morning (may be increased to 25mg daily if needed)",
     "Increased urination, thirst, genital fungal infections, urinary tract infections",
     "Maintain good hydration and ask your doctor about sick-day rules during acute illness",
     ["Type 2 Diabetes", "Heart Failure", "Kidney Protection"], "Once daily", "In the morning, with or without food",
     "Antidiabetic", 1, ["Insulin", "Glimepiride", "Furosemide (dehydration risk)"]),
    ("ezetimibe", "Ezetimibe", "Ezetimibe",
     "Cholesterol absorption inhibitor that lowers LDL cholesterol in the gut, used alone or alongside a statin",
     "Adults: 10mg once daily",
     "Mild stomach upset, diarrhea, fatigue, joint or muscle aches (especially when paired with a statin)",
     "If taking cholestyramine/colesevelam, take ezetimibe at least 2 hours before or 4 hours after",
     ["High Cholesterol", "Hyperlipidemia"], "Once daily", "Any time, with or without food",
     "Cholesterol Lowering", 1, ["Colesevelam / Cholestyramine (separate 2-4 hours)", "Fenofibrate"]),
    ("enalapril", "Enalapril", "Enalapril Maleate",
     "ACE inhibitor used to treat high blood pressure (hypertension) and heart failure by relaxing blood vessels",
     "Adults: Dose individualized (commonly started at 2.5-5mg once or twice daily and adjusted by doctor)",
     "Persistent dry cough, dizziness or lightheadedness, headache, fatigue, elevated potassium",
     "Avoid in pregnancy. Report facial or throat swelling immediately; monitor kidney function and potassium",
     ["High Blood Pressure", "Hypertension", "Heart Failure"], "Once daily", "Same time each day, with or without food",
     "Antihypertensive", 1, ["NSAIDs", "Potassium supplements", "Furosemide", "Spironolactone"]),
    ("furosemide", "Furosemide", "Furosemide",
     "Loop diuretic ('water pill') used to treat fluid retention (edema) in heart, liver, or kidney disease and high blood pressure",
     "Adults: Individualized, commonly starting at 20-40mg once or twice daily",
     "Frequent urination, thirst, dehydration, low potassium/sodium, dizziness upon standing",
     "Take earlier in the day to avoid nighttime trips to the bathroom. Monitor electrolytes and kidney function",
     ["Edema", "Heart Failure", "High Blood Pressure"], "Once daily", "In the morning (avoid late evening)",
     "Diuretic", 1, ["Enalapril", "Ramipril", "Empagliflozin", "Dapagliflozin", "NSAIDs", "Lithium"]),
    ("hydrochlorothiazide", "Hydrochlorothiazide", "Hydrochlorothiazide",
     "Thiazide diuretic ('water pill') used for high blood pressure and mild fluid retention",
     "Adults: Hypertension: 12.5-25mg once daily (max 50mg); edema: 25-100mg once or twice daily",
     "Increased urination, dizziness, low potassium, increased sun sensitivity, mild blood sugar rise",
     "Take in the morning so urination does not disturb sleep. Protect skin from strong sunlight",
     ["High Blood Pressure", "Hypertension", "Edema"], "Once daily", "In the morning",
     "Diuretic", 1, ["NSAIDs", "Lithium", "Vitamin D3 (increased calcium risk)", "Enalapril", "Ramipril"]),
    ("loperamide", "Loperamide", "Loperamide Hydrochloride",
     "Antidiarrheal medicine that slows bowel movements to treat acute diarrhea and traveler's diarrhea",
     "Adults (OTC): 4mg after first loose stool, then 2mg after each loose stool (max 8mg/day OTC; 16mg/day Rx)",
     "Constipation, dizziness, drowsiness, abdominal cramps. Serious heart rhythm risk if overdosed",
     "Do NOT use if you have high fever or bloody/mucus stools. Stay hydrated with ORS and stop once stools firm",
     ["Diarrhea", "Acute Diarrhea"], "As needed after loose stools", "With water (avoid if fever or bloody stools)",
     "Antidiarrheal", 0, ["Clarithromycin", "Erythromycin", "Antipsychotics"]),
    ("lactulose", "Lactulose", "Lactulose",
     "Osmotic laxative that draws water into the bowel to relieve chronic constipation and manage hepatic encephalopathy",
     "Adults: Constipation: 15-30mL daily; liver encephalopathy requires higher doctor-titrated doses",
     "Bloating, gas, mild stomach cramps, diarrhea if dose is too high",
     "Measure with a dosing cup/syringe and drink plenty of water. Consult doctor if diarrhea develops",
     ["Constipation", "Chronic Constipation"], "Once daily", "Same time each day, with or without food",
     "Laxative", 0, ["Other laxatives (dehydration risk)", "Antacids"]),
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

with open(RAW_PROFILES_PATH) as f:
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

if os.path.exists(INDIA_CSV_PATH):
    # --- India (~254k) ---
    df_in = pd.read_csv(INDIA_CSV_PATH)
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
    df_eg = pd.read_csv(EGYPT_CSV_PATH)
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
elif existing_brand_rows:
    for (market, brand_name, brand_name_lower, brand_name_local, price,
         price_currency, is_discontinued, manufacturer, category,
         pack_or_route, composition1, composition2) in existing_brand_rows:
        sep = '+' if market == 'Egypt' else None
        gkey_raw = extract_generic_key(composition1, separator=sep)
        gkey = gkey_raw if gkey_raw in seen_names else None
        all_brand_rows.append((
            market, brand_name, brand_name_lower, brand_name_local, price,
            price_currency, is_discontinued, manufacturer, category,
            pack_or_route, composition1, composition2, gkey
        ))
    print(f"Re-linked {len(all_brand_rows)} preserved brand_medicines rows")
else:
    raise FileNotFoundError(
        f"Neither {INDIA_CSV_PATH} nor existing {ROOT_DB_PATH} found to populate brand_medicines."
    )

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
os.replace(DB_TMP_PATH, ROOT_DB_PATH)
print(f"\nDatabase built: {ROOT_DB_PATH}")
print(f"Size: {os.path.getsize(ROOT_DB_PATH) / 1024 / 1024:.1f} MB")
