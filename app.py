"""
AZ Autos — EV Battery Health Certificate Generator
Streamlit app for generating professional EV battery health certificates.
"""

import os
import re
import json
import string
import random
import requests
import streamlit as st
from datetime import datetime
from typing import Optional
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

REGCHECK_USERNAME = os.getenv("REGCHECK_USERNAME")
REGCHECK_PASSWORD = os.getenv("REGCHECK_PASSWORD")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

# Paths
APP_DIR = os.path.dirname(os.path.abspath(__file__))
SPEC_PATH = os.path.join(APP_DIR, "ev_specs.json")
LOGO_WHITE = os.path.join(APP_DIR, "Az-02.png")        # white on green — for header bar
LOGO_GREEN = os.path.join(APP_DIR, "Az-01.png")        # green on white — for white backgrounds
BOSCH_LOGO = os.path.join(APP_DIR, "Bosch-Logo-2018-present.jpg")
OUTPUT_DIR = os.path.join(APP_DIR, "certificates")
os.makedirs(OUTPUT_DIR, exist_ok=True)


# ── Load EV specs ──────────────────────────────────────────────────
@st.cache_data
def load_ev_specs():
    with open(SPEC_PATH, "r") as f:
        return json.load(f)


# ── RegCheck API ───────────────────────────────────────────────────
def _extract_field(value) -> str:
    """Extract string from RegCheck field — handles both plain strings and
    {'CurrentTextValue': '...'} dicts."""
    if isinstance(value, dict):
        return str(value.get("CurrentTextValue", "")).strip()
    if value is None:
        return ""
    return str(value).strip()


def _date_from_uk_plate(reg: str) -> str:
    """Derive approximate first-registered date from UK new-format plate.
    Format: 2 letters + 2-digit age code + 3 letters.
    March–Aug plates use the year (e.g. 21 = Mar 2021).
    Sep–Feb plates add 50 (e.g. 71 = Sep 2021)."""
    m = re.match(r'^[A-Z]{2}(\d{2})[A-Z]{3}$', reg.replace(" ", "").upper())
    if not m:
        return ""
    code = int(m.group(1))
    if code <= 50:
        return f"01/03/{2000 + code}"
    else:
        return f"01/09/{2000 + code - 50}"


def lookup_vehicle(reg: str) -> Optional[dict]:
    """Call RegCheck API to retrieve vehicle details."""
    reg_clean = reg.strip().upper().replace(" ", "")
    url = f"https://www.regcheck.org.uk/api/json.aspx/Check/{reg_clean}"
    try:
        resp = requests.get(
            url,
            auth=(REGCHECK_USERNAME, REGCHECK_PASSWORD),
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json()

            # Make — try CarMake first (returns dict), then Make, then MakeDescription
            make = (_extract_field(data.get("CarMake"))
                    or _extract_field(data.get("Make"))
                    or _extract_field(data.get("MakeDescription")))

            # Model — CarModel is the most detailed (e.g. "Model 3 Long Range AWD")
            model = (_extract_field(data.get("CarModel"))
                     or _extract_field(data.get("Model"))
                     or _extract_field(data.get("ModelDescription")))

            # Description as fallback
            desc = _extract_field(data.get("Description"))
            if desc and (not make or not model):
                parts = desc.split(None, 1)
                if not make and parts:
                    make = parts[0]
                if not model and len(parts) > 1:
                    model = parts[1]

            # Year
            year = (_extract_field(data.get("YearOfManufacture"))
                    or _extract_field(data.get("RegistrationYear")))

            colour = _extract_field(data.get("Colour"))
            fuel_type = _extract_field(data.get("FuelType"))

            # VIN — field is VehicleIdentificationNumber (full VIN)
            vin = (_extract_field(data.get("VehicleIdentificationNumber"))
                   or _extract_field(data.get("Vin")))
            vin_last6 = vin[-6:] if vin and len(vin) >= 6 else vin

            # Vehicle image
            image_url = _extract_field(data.get("ImageUrl"))

            # Mileage — not provided by RegCheck
            mileage = 0

            # First registered — derive from UK plate format for accuracy
            first_registered = _date_from_uk_plate(reg_clean)
            if not first_registered:
                reg_year = _extract_field(data.get("RegistrationYear"))
                first_registered = f"01/03/{reg_year}" if reg_year else ""

            return {
                "make": make,
                "model": model,
                "description": desc,
                "year": year,
                "colour": colour,
                "fuel_type": fuel_type,
                "vin_last6": vin_last6,
                "vehicle_image_url": image_url,
                "mileage": mileage,
                "first_registered": first_registered,
                "first_registered_display": first_registered if first_registered else "Not available",
                "raw": data,
            }
    except Exception as e:
        st.error(f"RegCheck API error: {e}")
    return None


# ── Match vehicle to EV spec ──────────────────────────────────────
def match_ev_spec(make: str, model: str, specs: dict) -> list:
    """Return list of matching spec keys using fuzzy matching against JSON keys.
    Tries exact match first, then partial/contains matching."""
    combined = f"{make} {model}".lower().strip()
    print(f"[match_ev_spec] RegCheck string: '{combined}'")
    if not make.strip() or not model.strip():
        return []

    # The i3s is often listed as "i3 S" or "i3 135kW S 42kWh"
    if re.search(r"\bi3\b.*\bs\b", combined):
        combined = re.sub(r"\bs\b", "", combined.replace("i3", "i3s", 1))
        combined = " ".join(combined.split())

    scored = []
    for key in specs:
        key_lower = key.lower()

        # Exact match (case-insensitive)
        if key_lower == combined:
            print(f"[match_ev_spec] EXACT match: '{key}'")
            return [key]

        # Check if either string contains the other
        if key_lower in combined or combined in key_lower:
            # Score by length of overlap — longer key = more specific match
            score = len(key_lower) + 100
            # A match that ends mid-word ("i3" in "i3s") is still offered, but listed last
            if key_lower not in combined and f" {combined} " not in f" {key_lower} ":
                score = 1
            scored.append((key, score))
            continue

        # Partial: whole-word matching only. Substring matching let single letters
        # (e.g. the "S" and "E" in "Countryman Cooper S E") match "Tesla Model S".
        key_words = key_lower.split()
        combined_words = combined.split()
        key_word_set = set(key_words)
        combined_word_set = set(combined_words)

        # The make must match, otherwise generic words ("long", "range") create false hits
        if key_words and key_words[0] not in combined_word_set:
            continue

        # How many key words appear in the RegCheck string?
        key_hits = sum(1 for w in key_words if w in combined_word_set)
        # How many RegCheck words appear in the key?
        combined_hits = sum(1 for w in combined_words if w in key_word_set)

        # Need at least 2 word matches (make + model base) to be a candidate
        total_hits = key_hits + combined_hits
        if key_hits >= 2 or combined_hits >= 2:
            scored.append((key, total_hits * 10 + key_hits))

    # Sort by score descending — most specific match first
    scored.sort(key=lambda x: x[1], reverse=True)
    result = [k for k, s in scored]
    if result:
        print(f"[match_ev_spec] Matches: {result[:5]}")
    else:
        print(f"[match_ev_spec] No matches found for '{combined}'")
        # Log available keys that share at least the make
        make_lower = make.lower().strip()
        similar = [k for k in specs if make_lower in k.lower()]
        if similar:
            print(f"[match_ev_spec] Keys with same make: {similar[:10]}")
    return result


# ── SoH Grade ─────────────────────────────────────────────────────
def get_soh_grade(soh: float) -> str:
    if soh >= 90:
        return "Excellent"
    elif soh >= 80:
        return "Good"
    elif soh >= 70:
        return "Fair"
    elif soh >= 60:
        return "Poor"
    else:
        return "Critical"


# ── Range Calculations ────────────────────────────────────────────
def calculate_ranges(wltp_range: float, soh: float) -> dict:
    """Calculate range estimates using fixed formula."""
    return {
        "best_new": round(wltp_range * 0.95),
        "typical_new": round(wltp_range * 0.85),
        "worst_new": round(wltp_range * 0.65),
        "best_current": round(wltp_range * (soh / 100) * 0.95),
        "typical_current": round(wltp_range * (soh / 100) * 0.85),
        "worst_current": round(wltp_range * (soh / 100) * 0.65),
    }


# ── Claude API Narrative ──────────────────────────────────────────
def generate_narrative(
    make: str, model: str, year: str, mileage: int,
    soh: float, grade: str, typical_range: int, warranty_status: str,
    battery_gross_kwh: float, wltp_range_new: int,
    best_range: int, worst_range: int,
    warranty_years: int, warranty_miles: int,
    is_phev: bool = False,
) -> str:
    """Generate a factual narrative using Claude API."""
    vehicle_kind = "plug-in hybrid's high-voltage battery" if is_phev else "electric vehicle's battery"
    range_kind = "electric-only range" if is_phev else "range"
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

        prompt = f"""Write exactly 4 sentences describing this {vehicle_kind} condition for a used car buyer.

Use ONLY the following verified data — do not generate, estimate, or invent any numerical values:

- Make: {make}
- Model: {model}
- Year: {year}
- Mileage: {mileage:,} miles
- Battery State of Health (SoH): {soh}%
- SoH Grade: {grade}
- Battery gross capacity: {battery_gross_kwh} kWh
- Vehicle type: {"Plug-in hybrid (PHEV) - petrol engine plus a small traction battery" if is_phev else "Battery electric vehicle (BEV)"}
- WLTP {range_kind} when new: {wltp_range_new} miles
- Estimated best-case {range_kind} at current SoH: {best_range} miles
- Estimated typical {range_kind} at current SoH: {typical_range} miles
- Estimated worst-case {range_kind} at current SoH: {worst_range} miles
- Manufacturer battery warranty: {warranty_years} years / {warranty_miles:,} miles
- Warranty status: {warranty_status}

Instructions:
- Sentence 1: State the SoH reading and comment on whether this is good or poor relative to the vehicle's age and mileage
- Sentence 2: State the practical {range_kind} implication for a buyer in plain terms (use typical and worst-case figures){" - make clear this is electric-only running and the petrol engine covers longer trips" if is_phev else ""}
- Sentence 3: Note the battery warranty status and what that means
- Sentence 4: A brief factual closing observation about the battery's overall condition

When describing the SoH reading, calibrate your language to the vehicle's age, mileage, and SoH together. Use this scale as a guide:

SoH scale:
- 95-100%: exceptional, minimal degradation, outstanding for any age
- 90-94%: very good to excellent, well above average, impressive especially with higher mileage
- 85-89%: good, normal wear consistent with age and use
- 80-84%: fair, slightly above average degradation, still serviceable
- 75-79%: below average, worth monitoring, approaching manufacturer warranty thresholds
- Below 75%: concerning, significant degradation, may affect usability

Mileage context:
- Under 20,000 miles: low mileage — battery has had light use
- 20,000-40,000 miles: moderate mileage — typical for age
- 40,000-70,000 miles: higher mileage — if SoH is still above 90%, describe this positively as the battery holding up well under heavier use
- 70,000-100,000 miles: high mileage — good SoH at this level is genuinely impressive and should be highlighted
- Over 100,000 miles: very high mileage — any SoH above 80% is remarkable and worth emphasising

Always consider age and mileage together, not separately. A high-mileage young car and a low-mileage old car tell very different stories about battery health even at the same SoH percentage. The narrative should reflect this.

Examples of appropriate tone:
- 94% SoH, 3 years old, 63,000 miles: "very good — the battery has retained excellent capacity despite above-average mileage, indicating healthy charging habits and robust battery performance"
- 94% SoH, 1 year old, 8,000 miles: "excellent — as expected for a low-mileage vehicle with minimal battery cycling"
- 82% SoH, 6 years old, 90,000 miles: "fair but reasonable given the high mileage and age — the battery has seen heavy use but remains serviceable"
- 82% SoH, 2 years old, 15,000 miles: "below expectations for a low-mileage vehicle — degradation is higher than typical for this level of use"
- 90% SoH, 5 years old, 80,000 miles: "genuinely excellent — retaining 90% capacity after five years and heavy use demonstrates strong battery durability"

Never use the words "acceptable" or "normal parameters" for any SoH above 90%. Those words undersell the result and reduce buyer confidence. Make clear whether the SoH is impressive given the context, or simply expected.

Tone: analytical and factual — like a mechanic's written assessment, not a sales pitch.
NEVER use these words or phrases: "peace of mind", "rest assured", "great condition", "excellent choice".
Use only the data fields provided above — never invent or estimate any figures."""

        message = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip()
    except Exception as e:
        st.warning(f"Claude API unavailable, using standard narrative: {e}")
        return _fallback_narrative(
            make, model, year, mileage, soh, grade,
            typical_range, worst_range, warranty_status,
            warranty_years, warranty_miles, is_phev,
        )


def _fallback_narrative(make, model, year, mileage, soh, grade,
                        typical_range, worst_range, warranty_status,
                        warranty_years, warranty_miles, is_phev=False):
    """Static fallback narrative if Claude API fails."""
    range_kind = "electric-only range" if is_phev else "range"
    return (
        f"This {year} {make} {model} was tested at {mileage:,} miles and returned a battery "
        f"State of Health reading of {soh}%, graded as {grade}. "
        f"At this SoH level, the estimated typical mixed-driving {range_kind} is {typical_range} miles, "
        f"dropping to {worst_range} miles under winter motorway conditions. "
        f"The manufacturer battery warranty is {warranty_years} years / {warranty_miles:,} miles; "
        f"current status: {warranty_status}. "
        f"The battery is performing within expected parameters for a vehicle of this age and mileage."
    )


# ── Certificate Reference ─────────────────────────────────────────
def generate_cert_ref() -> str:
    chars = string.ascii_uppercase + string.digits
    return "AZ-" + "".join(random.choices(chars, k=10))


# ── Warranty Status ────────────────────────────────────────────────
def determine_warranty_status(first_registered: str, mileage: int, warranty_years: int, warranty_miles: int) -> str:
    if not first_registered or not mileage:
        return "Unable to determine"
    try:
        reg_date = None
        for fmt in ["%d/%m/%Y", "%Y-%m-%d", "%d %B %Y", "%d-%m-%Y", "%Y%m%d"]:
            try:
                reg_date = datetime.strptime(first_registered.strip(), fmt)
                break
            except ValueError:
                continue
        if not reg_date:
            return "Unable to determine"

        years_elapsed = (datetime.now() - reg_date).days / 365.25
        if years_elapsed <= warranty_years and mileage <= warranty_miles:
            return "In Warranty"
        else:
            return "Expired"
    except Exception:
        return "Unable to determine"


# ── PHEV detection ────────────────────────────────────────────────
PHEV_PATTERNS = [
    r"hybrid", r"phev", r"plug[\s-]?in", r"petrol\s*/\s*electric", r"diesel\s*/\s*electric",
    r"petrol\s+electric", r"diesel\s+electric", r"e-?hybrid", r"\bs\s?e\b", r"\bxe\b",
    r"\d{2,3}e\b", r"recharge\s+t\d", r"\btfsi\s?e\b",
]


def looks_like_phev(vehicle: dict) -> bool:
    """Best guess from RegCheck fuel type / model name. Staff can change the toggle."""
    fuel = (vehicle.get("fuel_type") or "").lower()
    if fuel in ("electric", "electricity", "battery electric"):
        return False
    text = f"{fuel} {vehicle.get('model', '')} {vehicle.get('description', '')}".lower()
    return any(re.search(p, text) for p in PHEV_PATTERNS)


PHEV_DEFAULT_SPEC = {
    "battery_gross_kwh": 10.0,
    "battery_usable_kwh": 8.5,
    "wltp_range_miles": 30,
    "warranty_years": 8,
    "warranty_miles": 100000,
    "warranty_soh_threshold": 70,
    "ac_charge_kw": 3.7,
    "dc_charge_kw": 0,
    "ac_connector": "Type 2",
    "dc_connector": "None",
    "charge_port_location": "Not available",
}

BEV_DEFAULT_SPEC = {
    "battery_gross_kwh": 50.0,
    "battery_usable_kwh": 46.5,
    "wltp_range_miles": 200,
    "warranty_years": 8,
    "warranty_miles": 100000,
    "warranty_soh_threshold": 70,
    "ac_charge_kw": 11,
    "dc_charge_kw": 50,
    "ac_connector": "Type 2",
    "dc_connector": "CCS",
    "charge_port_location": "Not available",
}


def battery_size_problems(gross: float, usable: float, wltp_range: float, is_phev: bool = False) -> list:
    """Reasons the battery figures look wrong. Catches motor power (kW) entered or
    looked up as battery size (kWh), e.g. a BMW i3s shown as 135 kWh instead of 42.2."""
    problems = []
    low, high = (4, 60) if is_phev else (14, 120)
    kind = "a plug-in hybrid" if is_phev else "an electric car"
    if not low <= gross <= high:
        problems.append(f"Gross capacity of {gross} kWh is outside the normal {low} to {high} kWh for {kind}.")
    if usable > gross:
        problems.append(f"Usable capacity ({usable} kWh) is higher than gross capacity ({gross} kWh).")
    miles_per_kwh = wltp_range / usable if usable > 0 else 0
    if not 1.8 <= miles_per_kwh <= 6.5:
        problems.append(f"A {wltp_range} mile range from {usable} kWh is {miles_per_kwh:.1f} miles per kWh, "
                        "outside the normal 1.8 to 6.5.")
    return problems


def format_dc(dc_kw) -> str:
    try:
        return "Not supported" if float(dc_kw) <= 0 else f"{dc_kw} kW"
    except (TypeError, ValueError):
        return f"{dc_kw} kW"


# ── AI Lookup for Full EV Specs ───────────────────────────────────
def lookup_full_spec_ai(year: str, make: str, model: str, is_phev: bool = False) -> Optional[dict]:
    """Use Claude API to look up full EV specification for vehicles
    not in the local spec database. Returns all fields needed for certificate."""
    cache_key = f"{year}_{make}_{model}_{'phev' if is_phev else 'bev'}".lower().replace(" ", "_")
    if "ai_spec_cache" not in st.session_state:
        st.session_state.ai_spec_cache = {}
    if cache_key in st.session_state.ai_spec_cache:
        return st.session_state.ai_spec_cache[cache_key]

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=500,
            system="You are a vehicle specification database. Respond only with a valid JSON object. No preamble, no explanation, no markdown. All numeric values must be numbers, not strings.",
            messages=[{"role": "user", "content": (
                (f'Return the high-voltage traction battery and charging specification for a {year} {make} {model} '
                 'plug-in hybrid (PHEV). wltp_range_miles is the WLTP electric-only range. '
                 'warranty_years / warranty_miles are the manufacturer HIGH-VOLTAGE BATTERY warranty for this PHEV '
                 '(often shorter than for pure EVs). If the car cannot DC rapid charge, set dc_charge_kw to 0 and dc_connector to "None". '
                 if is_phev else
                 f'Return the full EV battery and charging specification for a {year} {make} {model}. ') +
                'Use this exact JSON format with these exact keys:\n'
                '{\n'
                '  "battery_gross_kwh": 75.0,\n'
                '  "battery_usable_kwh": 72.0,\n'
                '  "wltp_range_miles": 280,\n'
                '  "warranty_years": 8,\n'
                '  "warranty_miles": 100000,\n'
                '  "warranty_soh_threshold": 70,\n'
                '  "ac_charge_kw": 11,\n'
                '  "dc_charge_kw": 150,\n'
                '  "ac_connector": "Type 2",\n'
                '  "dc_connector": "CCS",\n'
                '  "charge_port_location": "Rear Left"\n'
                '}\n'
                'charge_port_location must be one of: Front Left, Front Centre, Front Right, '
                'Rear Left, Rear Centre, Rear Right, Front Left and Rear Left, Rear Left and Rear Right.\n'
                'Use accurate real-world specs. All numeric fields must be numbers, not strings.'
            )}],
        )
        result = json.loads(message.content[0].text.strip())
        # Validate required keys exist
        required = ["battery_gross_kwh", "battery_usable_kwh", "wltp_range_miles",
                     "warranty_years", "warranty_miles", "ac_charge_kw", "dc_charge_kw",
                     "ac_connector", "dc_connector", "charge_port_location"]
        if all(k in result for k in required):
            # Ensure warranty_soh_threshold has a default
            result.setdefault("warranty_soh_threshold", 70)
            st.session_state.ai_spec_cache[cache_key] = result
            print(f"[AI Spec Lookup] Success for {year} {make} {model}: {result}")
            return result
        else:
            missing = [k for k in required if k not in result]
            print(f"[AI Spec Lookup] Missing keys: {missing}")
    except Exception as e:
        print(f"[AI Spec Lookup] Error for {year} {make} {model}: {e}")
    return None


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# STREAMLIT APP
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

st.set_page_config(
    page_title="AZ Autos — EV Battery Health Certificate",
    page_icon="\u26A1",
    layout="wide",
)

# Custom CSS
st.markdown("""
<style>
    .stApp { background-color: #FAFAFA; }
    .main-header {
        background: linear-gradient(135deg, #2CAE66, #1E8C4E);
        padding: 1.5rem 2rem;
        border-radius: 12px;
        margin-bottom: 1.5rem;
        color: white;
    }
    .main-header h1 { color: white; margin: 0; font-size: 1.8rem; }
    .main-header p { color: rgba(255,255,255,0.85); margin: 0.3rem 0 0 0; font-size: 0.95rem; }
    .grade-badge {
        display: inline-block;
        padding: 4px 16px;
        border-radius: 20px;
        font-weight: bold;
        color: white;
        font-size: 1.1rem;
    }
    .metric-card {
        background: white;
        border-radius: 10px;
        padding: 1rem;
        border: 1px solid #E0E0E0;
        text-align: center;
    }
    .metric-card h3 { margin: 0; color: #1A1A2E; font-size: 1.5rem; }
    .metric-card p { margin: 0.2rem 0 0; color: #666; font-size: 0.85rem; }
</style>
""", unsafe_allow_html=True)

# Header
st.markdown("""
<div class="main-header">
    <h1>AZ Autos — EV Battery Health Certificate</h1>
    <p>Professional battery health assessments using Bosch KTS 590 / ESItronic 2.0</p>
</div>
""", unsafe_allow_html=True)

# Load specs
ev_specs = load_ev_specs()

# ── Step 1: Vehicle Lookup ─────────────────────────────────────────
st.subheader("1. Vehicle Lookup")

col1, col2 = st.columns([3, 1], vertical_alignment="bottom")
with col1:
    reg_input = st.text_input(
        "Enter UK Registration Number",
        placeholder="e.g. AB12 CDE",
        max_chars=10,
    ).strip().upper()

with col2:
    lookup_btn = st.button("Look Up Vehicle", type="primary", use_container_width=True)

# Session state
if "vehicle_data" not in st.session_state:
    st.session_state.vehicle_data = None
if "manual_mode" not in st.session_state:
    st.session_state.manual_mode = False

if lookup_btn and reg_input:
    with st.spinner("Looking up vehicle..."):
        result = lookup_vehicle(reg_input)
        if result:
            st.session_state.vehicle_data = result
            st.session_state.manual_mode = False
            st.success(f"Found: {result['make']} {result['model']} ({result['year']})")
        else:
            st.error("Vehicle not found. Please enter details manually below.")
            st.session_state.manual_mode = True
            st.session_state.vehicle_data = None

# Manual entry toggle
if st.checkbox("Enter vehicle details manually", value=st.session_state.manual_mode):
    st.session_state.manual_mode = True

# ── Vehicle Details Display / Manual Entry ─────────────────────────
vehicle = st.session_state.vehicle_data

if st.session_state.manual_mode:
    st.subheader("Manual Vehicle Entry")
    mc1, mc2 = st.columns(2)
    with mc1:
        m_make = st.text_input("Make", placeholder="e.g. Tesla")
        m_model = st.text_input("Model", placeholder="e.g. Model 3")
        m_year = st.text_input("Year", placeholder="e.g. 2021")
        m_colour = st.text_input("Colour", placeholder="e.g. White")
    with mc2:
        m_fuel = st.text_input("Fuel Type", value="Electric")
        m_vin6 = st.text_input("VIN (last 6 digits)", placeholder="e.g. 123456")
        m_mileage = st.number_input("Mileage", min_value=0, value=0, step=100)
        m_first_reg = st.text_input("First Registered (DD/MM/YYYY)", placeholder="01/01/2021")

    vehicle = {
        "make": m_make,
        "model": m_model,
        "year": m_year,
        "colour": m_colour,
        "fuel_type": m_fuel,
        "vin_last6": m_vin6,
        "mileage": m_mileage,
        "first_registered": m_first_reg,
        "first_registered_display": m_first_reg if m_first_reg else "Not available",
        "vehicle_image_url": "",
    }

elif vehicle:
    st.subheader("Vehicle Details")
    vc1, vc2 = st.columns(2)
    with vc1:
        if vehicle.get("vehicle_image_url"):
            st.image(vehicle["vehicle_image_url"], width=300)
        st.markdown(f"**Registration:** {reg_input}")
        st.markdown(f"**Make / Model:** {vehicle['make']} {vehicle['model']}")
        st.markdown(f"**Year:** {vehicle['year']}")
        st.markdown(f"**First Registered:** {vehicle.get('first_registered_display', 'Not available')}")
    with vc2:
        st.markdown(f"**Colour:** {vehicle['colour']}")
        st.markdown(f"**Fuel Type:** {vehicle['fuel_type']}")
        st.markdown(f"**VIN (last 6):** {vehicle['vin_last6']}")

    # Mileage — editable since RegCheck doesn't provide it
    vehicle["mileage"] = st.number_input(
        "Mileage at Test",
        min_value=0,
        value=int(vehicle.get("mileage", 0) or 0),
        step=100,
    )


# ── Step 2: SoH Entry ─────────────────────────────────────────────
if vehicle:
    st.divider()
    st.subheader("2. Battery State of Health")
    st.caption("Enter the SoH percentage from the Bosch KTS 590 / ESItronic 2.0 diagnostic reading.")

    soh = st.slider("State of Health (%)", min_value=0, max_value=100, value=85, step=1)
    grade = get_soh_grade(soh)

    grade_colors = {
        "Excellent": "#2CAE66",
        "Good": "#7BC67E",
        "Fair": "#F5A623",
        "Poor": "#E8602C",
        "Critical": "#D0021B",
    }
    st.markdown(
        f'<span class="grade-badge" style="background-color: {grade_colors[grade]}">{grade} — {soh}%</span>',
        unsafe_allow_html=True,
    )

    # ── Step 3: EV Spec Matching ──────────────────────────────────
    st.divider()
    st.subheader("3. EV Specification")

    make = vehicle.get("make", "")
    model = vehicle.get("model", "")

    # PHEV toggle — keyed on the vehicle so it re-detects for each new car
    phev_key = f"is_phev_{make}_{model}_{vehicle.get('fuel_type', '')}_{vehicle.get('vin_last6', '')}"
    is_phev = st.toggle(
        "Plug-in hybrid (PHEV)",
        value=looks_like_phev(vehicle),
        key=phev_key,
        help="Auto-detected from the fuel type. PHEVs skip the pure-EV spec database, "
             "use electric-only range, and often have no DC rapid charging.",
    )

    base_spec = None          # spec from database or AI, before any override
    base_label = "default"    # identifies the base spec so override fields reset when it changes
    ai_spec_used = False

    # The local database only holds pure EVs, so never match a PHEV against it
    matches = [] if is_phev else match_ev_spec(make, model, ev_specs)

    if matches:
        if len(matches) == 1:
            selected_key = matches[0]
            st.success(f"Matched: {selected_key}")
        else:
            selected_key = st.selectbox("Select the correct variant:", matches)
        base_spec = ev_specs[selected_key]
        base_label = selected_key
    else:
        lookup_msg = ("Plug-in hybrid — looking up battery specs via AI..." if is_phev
                      else "Vehicle not in local database — looking up specs via AI...")
        with st.spinner(lookup_msg):
            ai_result = lookup_full_spec_ai(
                vehicle.get("year", ""),
                vehicle.get("make", ""),
                vehicle.get("model", ""),
                is_phev=is_phev,
            )
        if ai_result:
            base_spec = ai_result
            base_label = f"ai_{'phev' if is_phev else 'bev'}"
            ai_spec_used = True
            st.warning("⚠️ Specification sourced via AI — please verify values (tick override to correct them) before generating the certificate")
        else:
            st.warning("Specification not found in the database and AI lookup failed. Please enter battery details below.")

    spec_cards = st.container()

    force_manual = base_spec is None
    override = st.checkbox(
        "Override with manual battery specs",
        value=force_manual,
        disabled=force_manual,
        key=f"override_{phev_key}",
    )

    # Start from the base spec (or sensible defaults), then apply overrides.
    # final_spec is the ONLY spec used downstream: cards, ranges, certificate, Auto Trader image.
    final_spec = dict(PHEV_DEFAULT_SPEC if is_phev else BEV_DEFAULT_SPEC)
    if base_spec:
        final_spec.update(base_spec)
        final_spec.setdefault("warranty_soh_threshold", 70)
        # Legacy key names
        if "ac_charge_kw" not in base_spec and "charge_rate_ac_kw" in base_spec:
            final_spec["ac_charge_kw"] = base_spec["charge_rate_ac_kw"]
        if "dc_charge_kw" not in base_spec and "charge_rate_dc_kw" in base_spec:
            final_spec["dc_charge_kw"] = base_spec["charge_rate_dc_kw"]

    if override:
        k = f"{phev_key}_{base_label}"
        range_label = "WLTP Electric-Only Range (miles)" if is_phev else "WLTP Range (miles)"
        ms1, ms2, ms3 = st.columns(3)
        with ms1:
            gross = st.number_input("Battery Gross Capacity (kWh)", min_value=1.0,
                                    value=float(final_spec["battery_gross_kwh"]), step=0.1,
                                    format="%.1f", key=f"ovr_gross_{k}")
            usable = st.number_input("Battery Usable Capacity (kWh)", min_value=0.5,
                                     value=float(min(final_spec["battery_usable_kwh"], final_spec["battery_gross_kwh"])),
                                     step=0.1, format="%.1f", key=f"ovr_usable_{k}")
            wltp = st.number_input(range_label, min_value=5,
                                   value=int(final_spec["wltp_range_miles"]), step=1,
                                   key=f"ovr_wltp_{k}")
        with ms2:
            w_years_in = st.number_input("Battery Warranty (years)", min_value=0,
                                         value=int(final_spec["warranty_years"]), step=1,
                                         key=f"ovr_wy_{k}")
            w_miles_in = st.number_input("Battery Warranty (miles)", min_value=0,
                                         value=int(final_spec["warranty_miles"]), step=5000,
                                         key=f"ovr_wm_{k}")
        with ms3:
            ac_in = st.number_input("AC Charge Rate (kW)", min_value=0.0,
                                    value=float(final_spec["ac_charge_kw"]), step=0.1,
                                    format="%.1f", key=f"ovr_ac_{k}")
            dc_in = st.number_input("DC Charge Rate (kW, 0 = not supported)", min_value=0,
                                    value=int(final_spec["dc_charge_kw"] or 0), step=5,
                                    key=f"ovr_dc_{k}")
        final_spec.update({
            "battery_gross_kwh": round(gross, 1),
            "battery_usable_kwh": round(usable, 1),
            "wltp_range_miles": int(wltp),
            "warranty_years": int(w_years_in),
            "warranty_miles": int(w_miles_in),
            "ac_charge_kw": round(ac_in, 1),
            "dc_charge_kw": int(dc_in),
        })

    # A car with no DC charging has no DC connector
    if not final_spec.get("dc_charge_kw"):
        final_spec["dc_charge_kw"] = 0
        final_spec["dc_connector"] = "None"

    # Spec cards — rendered above the override fields, but from the final (overridden) values
    with spec_cards:
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.metric("Battery (Gross)", f"{final_spec['battery_gross_kwh']} kWh")
            st.metric("Battery (Usable)", f"{final_spec['battery_usable_kwh']} kWh")
        with sc2:
            st.metric("WLTP Electric Range" if is_phev else "WLTP Range", f"{final_spec['wltp_range_miles']} miles")
            st.metric("Battery Warranty", f"{final_spec['warranty_years']} yrs / {final_spec['warranty_miles']:,} mi")
        with sc3:
            st.metric("AC Charge Rate", f"{final_spec['ac_charge_kw']} kW")
            st.metric("DC Charge Rate", format_dc(final_spec["dc_charge_kw"]))
        if override and base_spec:
            st.caption("Showing your manual override values.")

    # ── Step 4: Range Preview & Generate ──────────────────────────
    st.divider()
    st.subheader("4. Electric-Only Range Estimates & Certificate Generation" if is_phev
                 else "4. Range Estimates & Certificate Generation")

    wltp_range = final_spec["wltp_range_miles"]
    ranges = calculate_ranges(wltp_range, soh)

    rc1, rc2, rc3 = st.columns(3)
    with rc1:
        st.markdown(f"""
        <div class="metric-card">
            <p>Best Case (Urban)</p>
            <h3>{ranges['best_current']} mi</h3>
            <p>When new: {ranges['best_new']} mi</p>
        </div>
        """, unsafe_allow_html=True)
    with rc2:
        st.markdown(f"""
        <div class="metric-card" style="border-color: #2CAE66; border-width: 2px;">
            <p>Typical (Mixed)</p>
            <h3>{ranges['typical_current']} mi</h3>
            <p>When new: {ranges['typical_new']} mi</p>
        </div>
        """, unsafe_allow_html=True)
    with rc3:
        st.markdown(f"""
        <div class="metric-card">
            <p>Worst Case (Winter Mway)</p>
            <h3>{ranges['worst_current']} mi</h3>
            <p>When new: {ranges['worst_new']} mi</p>
        </div>
        """, unsafe_allow_html=True)

    st.write("")

    # Battery size check: applies to database, AI and typed figures alike
    check_values = (final_spec["battery_gross_kwh"], final_spec["battery_usable_kwh"], wltp_range)
    problems = battery_size_problems(*check_values, is_phev=is_phev)
    figures_confirmed = True
    if problems:
        st.error("**Check the battery figures before issuing this certificate.**\n\n"
                 + "\n".join(f"- {p}" for p in problems)
                 + "\n\nBattery size is in kWh. Motor power is in kW and is a different figure. "
                   "Tick the override box above to correct it.")
        figures_confirmed = st.checkbox(
            "I have checked these figures against the manufacturer's specification and they are correct",
            key=f"confirm_{phev_key}_{check_values}",
        )

    # Generate button
    if st.button("Generate Certificate", type="primary", use_container_width=True,
                 disabled=not figures_confirmed):
        with st.spinner("Generating certificate..."):
            mileage_val = int(vehicle.get("mileage", 0) or 0)
            w_years = final_spec["warranty_years"]
            w_miles = final_spec["warranty_miles"]
            battery_gross = final_spec["battery_gross_kwh"]

            warranty_status = determine_warranty_status(
                vehicle.get("first_registered", ""),
                mileage_val,
                w_years,
                w_miles,
            )

            ac_connector = final_spec.get("ac_connector")
            dc_connector = final_spec.get("dc_connector")
            charge_port_location = final_spec.get("charge_port_location")
            ai_lookup_used = ai_spec_used

            narrative = generate_narrative(
                make=vehicle.get("make", "Unknown"),
                model=vehicle.get("model", "Unknown"),
                year=vehicle.get("year", "Unknown"),
                mileage=mileage_val,
                soh=soh,
                grade=grade,
                typical_range=ranges["typical_current"],
                warranty_status=warranty_status,
                battery_gross_kwh=battery_gross,
                wltp_range_new=wltp_range,
                best_range=ranges["best_current"],
                worst_range=ranges["worst_current"],
                warranty_years=w_years,
                warranty_miles=w_miles,
                is_phev=is_phev,
            )

            st.info(f"**Assessment narrative:** {narrative}")

            cert_ref = generate_cert_ref()
            issue_date = datetime.now().strftime("%d %B %Y")
            filename = f"{cert_ref}_{reg_input.replace(' ', '')}.pdf"
            output_path = os.path.join(OUTPUT_DIR, filename)

            from pdf_generator import generate_certificate

            # Car outline image for charging port diagram
            car_outline_path = os.path.join(APP_DIR, "electric-car-outline-diagram-hybrid-260nw-2594309387.webp")
            if not os.path.exists(car_outline_path):
                car_outline_path = None

            pdf_data = {
                "reg_number": reg_input if reg_input else "UNKNOWN",
                "make": vehicle.get("make", ""),
                "model": vehicle.get("model", ""),
                "year": vehicle.get("year", ""),
                "colour": vehicle.get("colour", ""),
                "fuel_type": vehicle.get("fuel_type", "Electric"),
                "vin_last6": vehicle.get("vin_last6", ""),
                "mileage": mileage_val,
                "first_registered": vehicle.get("first_registered", ""),
                "first_registered_display": vehicle.get("first_registered_display", "Not available"),
                "soh": soh,
                "vehicle_image_url": vehicle.get("vehicle_image_url", ""),
                "ev_spec": final_spec,
                "is_phev": is_phev,
                "narrative": narrative,
                "cert_ref": cert_ref,
                "issue_date": issue_date,
                "logo_white": LOGO_WHITE,
                "logo_green": LOGO_GREEN,
                "bosch_logo": BOSCH_LOGO,
                "ac_connector": ac_connector or "Not available",
                "dc_connector": dc_connector or "Not available",
                "charge_port_location": charge_port_location or "Not available",
                "car_outline_path": car_outline_path,
                "ai_lookup_used": ai_lookup_used,
            }

            generate_certificate(pdf_data, output_path)

            # Store generated data in session state for Auto Trader image
            st.session_state.last_cert_ref = cert_ref
            st.session_state.last_cert_reg = reg_input
            st.session_state.last_cert_data = {
                "soh": soh,
                "grade": grade,
                "ranges": ranges,
                "warranty_status": warranty_status,
                "warranty_years": w_years,
                "warranty_miles": w_miles,
                "warranty_soh_threshold": final_spec.get("warranty_soh_threshold", 70),
                "battery_usable_kwh": final_spec["battery_usable_kwh"],
                "battery_gross_kwh": battery_gross,
                "ac_charge_kw": final_spec["ac_charge_kw"],
                "dc_charge_kw": final_spec["dc_charge_kw"] if final_spec["dc_charge_kw"] else "N/A",
                "is_phev": is_phev,
                "cert_ref": cert_ref,
                "logo_white": LOGO_WHITE,
                "bosch_logo": BOSCH_LOGO,
                "mileage": mileage_val,
                "first_registered": vehicle.get("first_registered", ""),
                "wltp_range": wltp_range,
                "narrative": narrative,
                "ac_connector": ac_connector or "Not available",
                "dc_connector": dc_connector or "Not available",
            }

            st.success(f"Certificate generated: **{cert_ref}**")

            with open(output_path, "rb") as pdf_file:
                st.download_button(
                    label="Download Certificate PDF",
                    data=pdf_file.read(),
                    file_name=filename,
                    mime="application/pdf",
                    type="primary",
                    use_container_width=True,
                )

    # ── Generate Auto Trader Image (only after certificate) ──────
    if st.session_state.get("last_cert_data"):
        st.write("")
        if st.button("Generate Auto Trader Image", use_container_width=True):
            at_data = st.session_state.last_cert_data
            at_reg = st.session_state.get("last_cert_reg", "UNKNOWN").replace(" ", "")

            with st.spinner("Generating Auto Trader image..."):
                from autotrader_image import generate_autotrader_image

                at_filename = f"{at_data['cert_ref']}_{at_reg}_autotrader.png"
                at_output_path = os.path.join(OUTPUT_DIR, at_filename)
                generate_autotrader_image(at_data, at_output_path)

            st.success("Auto Trader image generated!")
            st.image(at_output_path, caption="Auto Trader advert image preview", use_container_width=True)

            with open(at_output_path, "rb") as img_file:
                st.download_button(
                    label="Download Auto Trader Image",
                    data=img_file.read(),
                    file_name=at_filename,
                    mime="image/png",
                    use_container_width=True,
                )

# Footer
st.divider()
st.caption("AZ Autos — Letchworth Garden City, Hertfordshire | azautos.co.uk | info@azautos.co.uk | 01462 438 999")
