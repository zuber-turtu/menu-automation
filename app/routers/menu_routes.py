import os
import re
import json
import time
import shutil
import uuid
import asyncio
from pathlib import Path
from typing import List, Optional, Dict, Any, Union
from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
import openpyxl

from app.config import settings
from app.services.category_service import category_service
from app.services.key_manager import key_manager

router = APIRouter(prefix="/api/menu", tags=["Menu Processing & Automation"])

# Universal portion patterns covering pieces, counts, portions, weights, volumes, and sizing
PORTION_PATTERN = (
    r"(?:\d+\s*(?:pieces?|pcs?|nos?|no\.|slices?|pc|shots?|cups?|glasses?|plates?|pack|buckets?|scoops?|inch))|"
    r"(?:\(\s*\d+\s*(?:pieces?|pcs?|nos?|no\.)?\s*\))|"
    r"(?:\d+\s*(?:g|gm|gms|kg|kgs|ml|l|ltr|litres?))|"
    r"(?:half|full|quarter|regular|small|medium|large|single|double|triple|jumbo|mini|family(?:\s+pack)?|standard|big|mega|xl|xxl)"
)

SEP = r"[\s\(\[\{,\-]+"
END = r"[\)\]\}]*$"

PORTION_SUFFIX_REGEX = re.compile(r"^(?P<base>.+?)" + SEP + r"(?P<portion>" + PORTION_PATTERN + r")" + END, re.IGNORECASE)
PORTION_PREFIX_REGEX = re.compile(r"^(?P<portion>" + PORTION_PATTERN + r")" + SEP + r"(?P<base>.+)$", re.IGNORECASE)

# Universal inline variety regex covering options separated by slash (/), backslash (\), comma (,), or 'or'
INLINE_VARIETY_REGEX = re.compile(
    r"^(?P<base>[^-\(\[\{/:]+?)\s*[-\(\[\{:]\s*(?P<options>[^-\)\]\}]+?(?:[/\\,]|\s+or\s+)[^-\)\]\}]+)[\)\]\}]*$",
    re.IGNORECASE
)

# Prefixed inline options (e.g. 'Onion/Mirchi/Potato Bhajji')
SLASH_PREFIX_REGEX = re.compile(
    r"^(?P<options>[A-Za-z0-9\s]+(?:/[A-Za-z0-9\s]+)+)\s+(?P<base>[A-Za-z0-9\s]+)$",
    re.IGNORECASE
)

COMMON_FLAVOR_PREFIXES = {
    'onion', 'potato', 'mirchi', 'aloo', 'gobi', 'cheese', 'steamed', 'fried', 
    'tandoori', 'kurkure', 'plain', 'butter', 'garlic', 
    'vanilla', 'chocolate', 'strawberry', 'mango', 'oreo'
}

ADDON_HEADER_REGEX = re.compile(
    r"(?:[\.\,\;\-\(\[\{]?\s*(?:(?:with\s+)?add\s*[-]?\s*ons?|extras?|add\s*[-]?\s*in|options?)\s*[:\-]?\s*)(.+)$",
    re.IGNORECASE
)
ADDON_DELIMITER_REGEX = re.compile(r"[,;/|]|\s*&\s*|\s+and\s+", re.IGNORECASE)

def extract_addons_from_description(desc: str) -> tuple[str, List[Dict[str, str]]]:
    """
    Detects add-on patterns in description text, e.g.:
    'Cheesy fries loaded with golden, cheesy melty goodness. ADD ON PIRI PIRI +20'
    'Loaded Nachos. Add-ons: Jalapeno +15, Sour Cream +25'
    
    Returns:
    (clean_description, list_of_addons)
    """
    if not desc or not isinstance(desc, str):
        return desc or "", []

    text = desc.strip()
    match = ADDON_HEADER_REGEX.search(text)
    if not match:
        return text, []

    addon_raw = match.group(1).strip().rstrip(".)]}")
    clean_desc = text[:match.start()].strip().rstrip(".,;:-")
    raw_tokens = [t.strip() for t in ADDON_DELIMITER_REGEX.split(addon_raw) if t.strip()]
    if not raw_tokens:
        raw_tokens = [addon_raw]

    addons = []
    for token in raw_tokens:
        # Pattern 1: Label followed by Price (e.g. 'PIRI PIRI +20', 'Cheese @ 30', 'Dip 15/-')
        m1 = re.search(r"^(.*?)(?:[\+@₹:\(]+|\s+)(\d+(?:\.\d+)?)\s*(?:/-)?\s*[\)\]]*$", token)
        if m1 and m1.group(1).strip():
            lbl = m1.group(1).strip().strip(":+-@₹ ()").title()
            try:
                price = str(int(float(m1.group(2))))
                if len(lbl) >= 2:
                    addons.append({"label": lbl, "optionPrice": price})
                    continue
            except (ValueError, TypeError):
                pass

        # Pattern 2: Price followed by Label (e.g. '+20 Piri Piri', '@30 Cheese')
        m2 = re.search(r"^(?:[\+@₹:\(]*\s*)(\d+(?:\.\d+)?)\s*(?:/-)?\s*[\)\]]*\s+(.+)$", token)
        if m2 and m2.group(2).strip():
            lbl = m2.group(2).strip().strip(":+-@₹ ()").title()
            try:
                price = str(int(float(m2.group(1))))
                if len(lbl) >= 2:
                    addons.append({"label": lbl, "optionPrice": price})
                    continue
            except (ValueError, TypeError):
                pass

    if not addons:
        return text, []

    return clean_desc, addons

def process_item_addons(item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extracts any add-ons embedded in item description and converts them into
    a multi-select 'Add-on' variation group with clean description.
    """
    desc = item.get("description", "")
    clean_desc, addons = extract_addons_from_description(desc)
    if addons:
        item["description"] = clean_desc
        variations = item.get("variations")
        if not isinstance(variations, list):
            variations = []
            item["variations"] = variations

        existing_addon_group = None
        for g in variations:
            if isinstance(g, dict) and ("add" in str(g.get("name", "")).lower() or g.get("type") in ["multi", "multiple"]):
                existing_addon_group = g
                break

        if existing_addon_group:
            existing_labels = {str(v.get("label", "")).lower() for v in existing_addon_group.get("values", [])}
            for a in addons:
                if a["label"].lower() not in existing_labels:
                    existing_addon_group.setdefault("values", []).append(a)
            existing_addon_group["max"] = str(len(existing_addon_group.get("values", [])))
            existing_addon_group["type"] = "multi"
            existing_addon_group["required"] = "off"
            existing_addon_group["min"] = "0"
        else:
            variations.append({
                "name": "Add-ons",
                "type": "multi",
                "min": "0",
                "max": str(len(addons)),
                "required": "off",
                "values": addons
            })

    return item

def infer_canonical_group_name(raw_name: str, options: List[Dict[str, Any]], dish_name: str = "") -> str:
    """
    Semantically analyzes variation options, dish context, and raw group names
    to assign an accurate, human-understandable, and portal-ready canonical title.
    Priority 1: If raw_name was determined by Gemini AI or the user (and is not a generic placeholder),
    respect and preserve it in Title Case.
    Priority 2: Otherwise, analyze option labels and dish context using culinary heuristics.
    """
    clean_raw = (raw_name or "").strip()
    generic_placeholders = [
        "variation", "variations", "group", "group 1", "option", "options",
        "default", "none", "portion", "add-on", "add-ons", "addon", "addons", "add on", "add ons", ""
    ]
    if clean_raw and clean_raw.lower() not in generic_placeholders:
        return clean_raw.title()[:30]

    labels = [str(opt.get("label", "")).strip() for opt in (options or []) if opt]
    labels_text = " ".join(labels).lower()
    dish_lower = (dish_name or "").lower()
    raw_lower = clean_raw.lower()

    # 1. Piece / Quantity check (e.g. '1 Piece', '2 Piece', '6 Pcs', '12 Pcs', '4 Strips')
    if re.search(r"\b(\d+\s*(?:pcs?|pieces?|strips?|wings?|tikkas?|nuggets?)|(?:piece|pcs|pieces))\b", labels_text):
        return "Quantity"

    # 2. Cooking / Preparation Style (e.g. 'Steamed', 'Fried', 'Tandoori', 'Grilled', 'Kurkure')
    cooking_keywords = [
        "steamed", "steam", "fried", "fry", "deep fried", "tandoori", "tandoor",
        "grilled", "grill", "roasted", "roast", "kurkure", "crispy", "baked",
        "boiled", "tawa", "pan fried", "crispy fried"
    ]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in cooking_keywords):
        return "Cooking Style"

    # 3. Pizza Crust Choice (e.g. 'Thin Crust', 'Cheese Burst', 'Fresh Pan', 'Hand Tossed')
    crust_keywords = ["crust", "cheese burst", "hand tossed", "fresh pan", "pan crust", "stuffed crust"]
    if any(k in labels_text for k in crust_keywords) or ("crust" in raw_lower):
        return "Crust Choice"

    # 4. Spice Level (e.g. 'Mild', 'Medium', 'Spicy', 'Extra Hot', 'Peri Peri')
    spice_keywords = ["mild", "medium spicy", "spicy", "extra hot", "extra spicy", "hot", "peri peri", "schezwan", "fire"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in spice_keywords) or ("spice" in raw_lower):
        return "Spice Level"

    # 5. Flavor (Desserts, Shakes, Ice Creams, Sodas)
    flavor_keywords = [
        "chocolate", "vanilla", "strawberry", "mango", "butterscotch", "oreo", "pista",
        "pistachio", "black currant", "butter scotch", "kesar", "badam", "caramel",
        "mint", "berry", "blueberry", "dry fruit", "chocochip", "choco chip", "green apple",
        "litchi", "lychee", "pineapple", "kulfi", "paan"
    ]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in flavor_keywords) or ("flavor" in raw_lower or "flavour" in raw_lower):
        return "Flavor"

    # 6. Bread Choice (Combos, Thalis, Curries)
    bread_keywords = ["roti", "naan", "paratha", "kulcha", "wheat", "maida", "butter naan", "garlic naan", "tandoori roti"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in bread_keywords) or ("bread" in raw_lower or "roti" in raw_lower):
        return "Bread Choice"

    # 7. Base Choice (Rice, Noodles)
    base_keywords = ["fried rice", "hakka noodles", "noodles", "jeera rice", "steamed rice"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in base_keywords) or ("base" in raw_lower):
        return "Base Choice"

    # 8. Preparation (Dry vs Gravy)
    prep_keywords = ["dry", "gravy", "semi gravy", "semi-gravy", "sukka", "curry"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in prep_keywords) or ("prep" in raw_lower):
        return "Preparation"

    # 9. Size / Volume (Metric measurements or S/M/L)
    has_size_metric = re.search(r"\b(\d+\s*(?:ml|l|ltr|litres?|gm|g|grams?|kg|kgs?)|small|medium|large)\b", labels_text)
    if has_size_metric or "size" in raw_lower:
        return "Size"

    # 10. Portion Size (ONLY when options explicitly mention Half / Full / Plate / Quarter / Single / Double)
    portion_keywords = ["half", "full", "quarter", "single", "double", "plate", "mini", "jumbo"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in portion_keywords) or ("portion" in raw_lower and "size" in raw_lower):
        return "Portion Size"

    # 11. Add-ons / Extras (Only when options or group name explicitly indicate add-ons/extras/toppings/dips)
    addon_keywords = ["extra", "topping", "toppings", "add on", "add-on", "dip", "dips", "dressing"]
    if any(re.search(rf"\b{re.escape(k)}\b", labels_text) for k in addon_keywords) or any(k in raw_lower for k in ["add", "extra", "topping", "side"]):
        return "Add-ons"

    # 12. Dynamic Variety / Choice based on dish name (e.g. 'Choice of Bhajji', 'Choice of Paratha', 'Choice of Dosa')
    if dish_name:
        clean_dish = re.sub(r"[^a-zA-Z\s]", " ", dish_name).strip()
        dish_words = [w.capitalize() for w in clean_dish.split() if w]
        if dish_words and len(dish_words) <= 3:
            return f"Choice of {' '.join(dish_words)}"

    return "Variety"

NON_VEG_TERMS = {
    "chicken", "murgh", "murg", "mutton", "gosht", "ghosht", "meat", "lamb",
    "fish", "machli", "prawn", "prawns", "shrimp", "seafood", "crab", "squid",
    "egg", "eggs", "anda", "omlet", "omelette", "omelet",
    "keema", "kheema", "beef", "pork", "bacon", "ham", "duck",
    "non-veg", "nonveg", "non veg", "wings", "pepperoni", "salami"
}

VEG_TERMS = {
    "veg", "vegetarian", "pure veg", "paneer", "cottage cheese", "mushroom", 
    "corn", "babycorn", "baby corn", "aloo", "potato", "gobi", "cauliflower",
    "soya", "soy", "tofu", "cheese", "onion", "mirchi", "capsicum", "palak",
    "spinach", "dal", "daal", "plain", "mix veg", "mixed veg", "vegetable", "vegetables"
}

def is_non_veg_text(text: str) -> bool:
    """Returns True if text contains clear non-vegetarian keywords."""
    if not text:
        return False
    clean = re.sub(r"[^a-zA-Z\s\-]", " ", text.lower())
    words = set(clean.split())
    if any(term in words for term in NON_VEG_TERMS):
        return True
    if any(re.search(rf"\b{re.escape(term)}\b", clean) for term in NON_VEG_TERMS):
        return True
    return False

def is_veg_text(text: str) -> bool:
    """Returns True if text contains clear vegetarian keywords and no non-veg keywords."""
    if not text or is_non_veg_text(text):
        return False
    clean = re.sub(r"[^a-zA-Z\s\-]", " ", text.lower())
    words = set(clean.split())
    if any(term in words for term in VEG_TERMS):
        return True
    if any(re.search(rf"\b{re.escape(term)}\b", clean) for term in VEG_TERMS):
        return True
    return False

PROTEIN_CLASSES = {
    "chicken": {"chicken", "murgh", "murg", "duck", "turkey"},
    "egg": {"egg", "eggs", "anda", "omlet", "omelette", "omelet"},
    "mutton": {"mutton", "gosht", "ghosht", "meat", "lamb", "beef", "pork", "bacon", "ham", "keema", "kheema"},
    "fish": {"fish", "machli", "salmon", "pomfret"},
    "prawn": {"prawn", "prawns", "shrimp", "shrimps", "crab", "squid", "lobster", "seafood"},
    "paneer": {"paneer", "cottage cheese", "tofu", "soya", "soy"},
    "mushroom": {"mushroom", "mushrooms"},
    "veg": {"veg", "vegetarian", "pure veg", "mix veg", "mixed veg", "vegetable", "vegetables"}
}

PREFIX_FOOD_NOUNS = [
    "hakka noodles", "schezwan noodles", "noodles", "fried rice", "rice",
    "biryani", "pulao", "roll", "rolls", "curry", "masala", "soup",
    "burger", "burgers", "pizza", "pizzas", "pasta", "momos", "sandwich",
    "sandwiches", "maggi", "puff", "puffs", "manchurian", "wrap", "wraps",
    "kebab", "kebabs", "tikka", "crunchies", "platter", "thali"
]

def get_protein_class(text: str) -> Optional[str]:
    """Returns the protein/ingredient category if text contains a distinct protein keyword."""
    if not text:
        return None
    clean = re.sub(r"[^a-zA-Z\s\-]", " ", text.lower())
    words = set(clean.split())
    for p_class, terms in PROTEIN_CLASSES.items():
        if any(term in words for term in terms):
            return p_class
        if any(re.search(rf"\b{re.escape(term)}\b", clean) for term in terms):
            return p_class
    return None

def should_split_protein_or_dietary(labels: List[str]) -> bool:
    """
    Returns True if options represent distinct proteins/meats/eggs
    (e.g. Chicken vs Egg, Chicken vs Mutton, Fish vs Prawn, Paneer vs Chicken)
    OR mixed dietary types (Veg vs Non-Veg).
    Such options MUST NEVER be variations and MUST be split into individual dishes.
    """
    if not labels or len(labels) < 2:
        return False
    
    # 1. Check if mixed veg and non-veg
    has_nv = any(is_non_veg_text(l) for l in labels)
    has_v = any(is_veg_text(l) for l in labels)
    if has_nv and has_v:
        return True
        
    # 2. Check if multiple distinct protein classes are present
    classes = set()
    for l in labels:
        p = get_protein_class(l)
        if p:
            classes.add(p)
            
    if len(classes) >= 2:
        return True
        
    return False

def format_split_dish_title(base_name: str, opt_label: str) -> str:
    """
    Formats the dish name cleanly when splitting protein/ingredient variations:
    e.g. ('Hakka Noodles', 'Egg') -> 'Egg Hakka Noodles'
    e.g. ('Schezwan Noodles', 'Chicken') -> 'Chicken Schezwan Noodles'
    e.g. ('Fried Rice', 'Egg') -> 'Egg Fried Rice'
    e.g. ('Piri Piri Crunchies', 'Paneer') -> 'Paneer Piri Piri Crunchies'
    """
    clean_base = re.sub(r"\s*-\s*(Paneer|Chicken|Veg|Non-Veg|Egg|Mutton|Prawn|Fish)$", "", base_name, flags=re.IGNORECASE).strip()
    opt_clean = opt_label.strip()
    
    if opt_clean.lower() in clean_base.lower():
        return clean_base
        
    lower_base = clean_base.lower()
    for noun in PREFIX_FOOD_NOUNS:
        if lower_base == noun or lower_base.endswith(" " + noun):
            return f"{opt_clean} {clean_base}"
            
    return f"{clean_base} - {opt_clean}"

def get_dish_veg_status(dish_name: str, opt_label: str) -> str:
    """
    Determines if the split dish is vegetarian ('yes') or non-vegetarian ('no').
    Strict rule: Chicken, Mutton, Fish, Prawn, Egg, etc. are non-veg ('no').
    """
    combined = f"{dish_name} {opt_label}".lower()
    if is_non_veg_text(combined):
        return "no"
    if is_veg_text(combined):
        return "yes"
def enforce_word_count(text: str, min_words: int = 10, max_words: int = 15) -> str:
    """
    Enforces that the description text is strictly between min_words and max_words (10 to 15 words).
    """
    if not text:
        return "Freshly prepared wholesome delicacy cooked with authentic traditional spices, herbs, and savory seasonings."
    
    words = text.strip().split()
    if len(words) > max_words:
        truncated = words[:max_words]
        clean_text = ' '.join(truncated)
        clean_text = re.sub(r"[,;:\-–—\s]+$", "", clean_text)
        if not clean_text.endswith((".", "!", "?")):
            clean_text += "."
        return clean_text

    if len(words) < min_words:
        pad_needed = min_words - len(words)
        if pad_needed <= 2:
            pad = "Freshly prepared."
        elif pad_needed <= 4:
            pad = "Crafted fresh with aromatic spices."
        else:
            pad = "Prepared fresh with traditional aromatic herbs and seasonings."
        clean_text = text.rstrip(". ") + " " + pad
        words = clean_text.split()
        if len(words) > max_words:
            clean_text = ' '.join(words[:max_words])
            clean_text = re.sub(r"[,;:\-–—\s]+$", "", clean_text) + "."
        return clean_text

    clean_text = text.strip()
    if not clean_text.endswith((".", "!", "?")):
        clean_text += "."
    return clean_text



def split_protein_and_dietary_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Enforces strict online portal catalog rules across the entire menu:
    If an item has a variation group containing:
    1. Distinct protein/meat/egg choices (e.g. Chicken vs Egg, Chicken vs Mutton, Fish vs Prawn), OR
    2. Mixed dietary choices (e.g. Paneer vs Chicken, Veg vs Non-Veg):
    It CANNOT remain as one item.
    Splits the item into separate distinct food items with correct names, prices, and dietary flags!
    """
    result = []
    for item in items:
        variations = item.get("variations")
        if not variations or not isinstance(variations, list):
            result.append(item)
            continue

        split_occurred = False
        base_price = float(item.get("price", 0.0) or 0.0)
        base_name = str(item.get("name", "")).strip()

        for g_idx, group in enumerate(variations):
            if not isinstance(group, dict):
                continue
            values = group.get("values", [])
            if not values or len(values) < 2:
                continue

            labels = [str(v.get("label", "")).strip() for v in values if str(v.get("label", "")).strip()]
            if should_split_protein_or_dietary(labels):
                split_occurred = True
                other_groups = [g for i, g in enumerate(variations) if i != g_idx]

                for opt in values:
                    opt_lbl = str(opt.get("label", "")).strip()
                    try:
                        extra_p = float(opt.get("optionPrice", 0.0) or 0.0)
                    except (ValueError, TypeError):
                        extra_p = 0.0
                    dish_price = base_price + extra_p
                    dish_title = format_split_dish_title(base_name, opt_lbl)
                    dish_veg = get_dish_veg_status(dish_title, opt_lbl)

                    new_sub_item = dict(item)
                    new_sub_item["name"] = dish_title
                    new_sub_item["price"] = int(dish_price) if dish_price.is_integer() else round(dish_price, 2)
                    new_sub_item["veg"] = dish_veg
                    new_sub_item["variations"] = other_groups
                    new_sub_item["description"] = item.get("description", "")
                    result.append(new_sub_item)

                break  # Group handled

        if not split_occurred:
            result.append(item)

    return result

# Backward-compatibility alias
split_mixed_dietary_items = split_protein_and_dietary_items

def normalize_variation_deltas(item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Enforces portal catalog standards for both Single-Select and Multi-Select/Add-On variations:
    1. Single-Select Variations (Portion, Size, Pieces, etc.):
       - Mandatory to select any one: required = "on", min = "1", max = "1".
       - Sets base item price to lowest variation price.
       - Base variation has optionPrice = "0".
       - Other variations have optionPrice strictly as the extra delta difference.
    2. Multi-Select Variations / Add-Ons (Add-on, Extras, Toppings, etc.):
       - Optional selection: required = "off", min = "0", max = str(len(values)).
       - Preserves base item price (add-ons do not override base item price).
       - Each option has optionPrice as its extra addon amount.
    """
    variations = item.get("variations")
    if not variations or not isinstance(variations, list):
        return item

    item_base_price = float(item.get("price", 0.0) or 0.0)

    for group in variations:
        if not isinstance(group, dict):
            continue
        values = group.get("values", [])
        if not values or len(values) < 1:
            continue

        # Preserve Gemini's context-analyzed group title; fallback to inference only if missing or generic placeholder
        raw_grp_name = str(group.get("name") or "").strip()
        generic_placeholders = [
            "variation", "variations", "group", "group 1", "default", "options", "option",
            "none", "portion", "add-on", "add-ons", "addon", "addons", "add on", "add ons", ""
        ]
        if raw_grp_name and raw_grp_name.lower() not in generic_placeholders:
            group["name"] = raw_grp_name.title()[:30]
        else:
            group["name"] = infer_canonical_group_name(raw_grp_name, values, item.get("name", ""))

        g_type = str(group.get("type", "single")).lower()
        g_name = str(group.get("name", "")).lower()
        is_addon = (g_type in ["multi", "multiple"]) or ("add" in g_name) or ("extra" in g_name) or ("topping" in g_name) or ("dip" in g_name)

        if is_addon:
            # Multi-type add-ons: optional, multiple choices allowed, do NOT alter item base price
            group["type"] = "multi"
            group["required"] = "off"
            group["min"] = "0"
            group["max"] = str(len(values))
            for v in values:
                try:
                    p = float(v.get("optionPrice", 0.0) or 0.0)
                    v["optionPrice"] = str(int(p) if p.is_integer() else round(p, 2))
                except (ValueError, TypeError):
                    v["optionPrice"] = "0"
        else:
            # Single-type variations: mandatory to select any one!
            group["type"] = "single"
            group["required"] = "on"
            group["min"] = "1"
            group["max"] = "1"

            numeric_prices = []
            for v in values:
                try:
                    numeric_prices.append(float(v.get("optionPrice", 0.0) or 0.0))
                except (ValueError, TypeError):
                    numeric_prices.append(0.0)

            min_val = min(numeric_prices)
            max_val = max(numeric_prices)

            # Case A: All options share the same price (e.g. all 72 or all 0 like Onion/Mirchi/Potato)
            if min_val == max_val:
                if min_val > 0 and (item_base_price == 0.0 or item_base_price == min_val):
                    item_base_price = min_val
                for v in values:
                    v["optionPrice"] = "0"

            # Case B: Absolute prices provided (min_val > 0, e.g. 50 and 70, or 48 and 78)
            elif min_val > 0:
                item_base_price = min_val
                for v, p in zip(values, numeric_prices):
                    delta = p - min_val
                    v["optionPrice"] = str(int(delta) if delta.is_integer() else round(delta, 2))

            # Case C: Already delta priced (min_val == 0, e.g. 0 and 20)
            else:
                for v, p in zip(values, numeric_prices):
                    v["optionPrice"] = str(int(p) if p.is_integer() else round(p, 2))

    item["price"] = int(item_base_price) if item_base_price.is_integer() else round(item_base_price, 2)
    return item

def consolidate_duplicate_dishes(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Universal consolidator for ANY restaurant dish:
    1. Extracts any embedded add-ons from dish descriptions.
    2. Detects inline varieties (slash, comma, 'or' separated).
    3. Groups multi-portion dishes (suffix or prefix piece counts, sizes, weights, or volumes).
    4. Groups common flavor varieties.
    5. Applies delta pricing and single mandatory vs multi optional rules.
    """
    # Pre-extract add-ons embedded in item descriptions
    items = [process_item_addons(dict(it)) for it in items]

    grouped = {}
    order = []

    for item in items:
        name = item.get("name", "").strip()
        has_existing_vars = bool(item.get("variations") and len(item.get("variations")) > 0 and len(item["variations"][0].get("values", [])) > 1)

        # 1. Inline varieties check
        if not has_existing_vars:
            inline_match = INLINE_VARIETY_REGEX.match(name)
            if not inline_match:
                inline_match = SLASH_PREFIX_REGEX.match(name)

            if inline_match:
                base_name = inline_match.group("base").strip()
                opts_str = inline_match.group("options")
                raw_options = [o.strip().title() for o in re.split(r"[/\\,]|\s+or\s+", opts_str) if o.strip()]
                if len(raw_options) >= 2:
                    if should_split_protein_or_dietary(raw_options):
                        # STRICT PROTEIN & DIETARY RESTRICTION: Split distinct proteins into separate individual items
                        for opt_lbl in raw_options:
                            dish_title = format_split_dish_title(base_name, opt_lbl)
                            dish_veg = get_dish_veg_status(dish_title, opt_lbl)
                            sub_item = dict(item)
                            sub_item["name"] = dish_title
                            sub_item["veg"] = dish_veg
                            sub_item["variations"] = []
                            sub_item["description"] = item.get("description", "")
                            group_key = f"standalone_{len(order)}"
                            grouped[group_key] = {
                                "is_multi": False,
                                "primary_item": sub_item,
                                "options": []
                            }
                            order.append(group_key)
                        continue
                    else:
                        item["name"] = base_name
                        opt_dicts = [{"label": opt_lbl, "optionPrice": "0"} for opt_lbl in raw_options]
                        group_name = infer_canonical_group_name("Variation", opt_dicts, base_name)
                        item["variations"] = [
                            {
                                "name": group_name,
                                "type": "single",
                                "min": "0",
                                "max": "0",
                                "required": "off",
                                "values": opt_dicts
                            }
                        ]
                        has_existing_vars = True

        # 2. Portion Suffix & Prefix checks
        portion_match = PORTION_SUFFIX_REGEX.match(item.get("name", "").strip()) if not has_existing_vars else None
        if not portion_match and not has_existing_vars:
            portion_match = PORTION_PREFIX_REGEX.match(item.get("name", "").strip())

        # 3. Flavor prefix check (e.g. 'Onion Bhajji', 'Potato Bhajji')
        flavor_match = None
        if not portion_match and not has_existing_vars:
            parts = item.get("name", "").strip().split()
            if len(parts) >= 2 and parts[0].lower() in COMMON_FLAVOR_PREFIXES:
                flavor_match = (parts[0].title(), " ".join(parts[1:]))

        if portion_match and not has_existing_vars:
            base_name = portion_match.group("base").strip()
            portion_label = portion_match.group("portion").strip().title()
            cat_id = str(item.get("category_id") or "")
            group_key = f"{cat_id.lower()}::portion::{base_name.lower()}"

            if group_key not in grouped:
                grouped[group_key] = {
                    "is_multi": True,
                    "group_type": "portion",
                    "base_name": base_name,
                    "primary_item": dict(item),
                    "options": []
                }
                order.append(group_key)

            price_val = float(item.get("price", 0.0) or 0.0)
            grouped[group_key]["options"].append({
                "label": portion_label,
                "price": price_val
            })
        elif flavor_match and not has_existing_vars:
            flavor_label, base_dish = flavor_match
            cat_id = str(item.get("category_id") or "")
            item_diet = "veg" if str(item.get("veg", "yes")).lower() in ["yes", "true", "1", "veg"] else "nonveg"
            if is_non_veg_text(flavor_label):
                item_diet = "nonveg"
            elif is_veg_text(flavor_label):
                item_diet = "veg"

            # Partition group key by dietary status so veg & non-veg dishes never combine
            group_key = f"{cat_id.lower()}::{item_diet}::flavor::{base_dish.lower()}"

            if group_key not in grouped:
                grouped[group_key] = {
                    "is_multi": True,
                    "group_type": "flavor",
                    "base_name": base_dish,
                    "primary_item": dict(item),
                    "options": []
                }
                order.append(group_key)

            price_val = float(item.get("price", 0.0) or 0.0)
            grouped[group_key]["options"].append({
                "label": flavor_label,
                "price": price_val
            })
        else:
            group_key = f"standalone_{len(order)}"
            grouped[group_key] = {
                "is_multi": False,
                "primary_item": dict(item),
                "options": []
            }
            order.append(group_key)

    consolidated = []
    for key in order:
        entry = grouped[key]
        item = entry["primary_item"]

        if entry["is_multi"] and len(entry["options"]) > 1:
            sorted_opts = sorted(entry["options"], key=lambda x: x["price"])
            base_price = sorted_opts[0]["price"]
            item["name"] = entry["base_name"]
            item["price"] = base_price
            group_name = infer_canonical_group_name(entry.get("group_type", ""), sorted_opts, entry["base_name"])
            item["variations"] = [
                {
                    "name": group_name,
                    "type": "single",
                    "min": "0",
                    "max": "0",
                    "required": "off",
                    "values": [
                        {
                            "label": opt["label"],
                            "optionPrice": str(int(opt["price"] - base_price) if (opt["price"] - base_price).is_integer() else round(opt["price"] - base_price, 2))
                        }
                        for opt in sorted_opts
                    ]
                }
            ]

        # Apply universal delta pricing normalization
        normalized_item = normalize_variation_deltas(item)
        consolidated.append(normalized_item)

    return split_mixed_dietary_items(consolidated)

# =====================================================================
# PYDANTIC SCHEMAS FOR STRUCTURED GEMINI EXTRACTION & PAYLOADS
# =====================================================================

class VariationOption(BaseModel):
    label: str = Field(description="Size or portion label, e.g. Half, Full, Small, Medium, Large, 4 pcs")
    optionPrice: Union[str, int, float] = Field(description="Numeric price for this option, e.g. '50', '150', or 50")

class VariationGroup(BaseModel):
    name: str = Field(
        default="Portion Size",
        description=(
            "Context-aware variation title analyzed directly from the menu options and dish context "
            "(e.g. 'Choice of Patty', 'Noodle Type', 'Cooking Style', 'Crust Choice', 'Sweetness Level', "
            "'Portion Size', 'Piece Count', 'Flavor', 'Add-ons', etc.). Concise 1 to 3 words in Title Case."
        )
    )
    type: str = Field(default="single", description="'single' for mandatory choices (Portion/Size) or 'multi' for optional add-ons")
    min: Union[str, int] = Field(default="1", description="Min choices: '1' for single mandatory, '0' for multi optional")
    max: Union[str, int] = Field(default="1", description="Max choices: '1' for single mandatory, or count for multi optional")
    required: str = Field(default="on", description="'on' for single mandatory, 'off' for multi optional")
    values: List[VariationOption] = Field(default_factory=list, description="List of price variations")

class ExtractedMenuItem(BaseModel):
    name: str = Field(description="Item name as per menu, e.g. Chicken Shawarma, Paneer Butter Masala")
    description: Optional[str] = Field(default="", description="Dish description or ingredients as per menu")
    price: Union[float, int, str] = Field(default=0.0, description="Base price as per menu")
    category_name: Optional[str] = Field(default="General", description="Category name matched from taxonomy")
    category_id: Optional[Union[str, int]] = Field(default="", description="Category numeric ID matched from taxonomy")
    veg: Optional[str] = Field(default="yes", description="Dietary flag: strictly 'yes' for vegetarian, 'no' for non-veg/meat/chicken/fish/egg")
    variations: Optional[List[VariationGroup]] = Field(default_factory=list, description="Portion size variations if present, else empty list []")

class MenuExtractionContainer(BaseModel):
    items: List[ExtractedMenuItem]

# =====================================================================
# FRONTEND INTERCHANGE PAYLOADS
# =====================================================================

class MenuItemPayload(BaseModel):
    id: Optional[Union[int, str]] = None
    name: str
    description: Optional[str] = ""
    price: Optional[float] = 0.0
    category_name: Optional[str] = "General"
    category_id: Optional[str] = ""
    veg: Optional[str] = "yes"
    variations: Optional[Union[List[Any], str]] = "[]"
    stock: Optional[int] = 0
    store_id: Optional[int] = None
    module_id: Optional[int] = None
    discount: Optional[float] = None
    discount_type: Optional[str] = None
    available_time_starts: Optional[str] = None
    available_time_ends: Optional[str] = None
    recommended: Optional[str] = "no"

class AddCategoryPayload(BaseModel):
    id: str
    name: str

class GenerateSheetPayload(BaseModel):
    items: List[MenuItemPayload]
    export_format: Optional[str] = "staging_13col"
    template_filename: Optional[str] = None
    global_store_id: Optional[int] = 95
    global_module_id: Optional[int] = 3
    global_discount: Optional[float] = 0.0
    global_discount_type: Optional[str] = "percent"
    global_available_time_starts: Optional[str] = "08:00:00"
    global_available_time_ends: Optional[str] = "23:55:00"

class ItemToDescribe(BaseModel):
    index: int
    name: str
    category_name: Optional[str] = "General"
    veg: Optional[Union[str, bool, int]] = "yes"
    description: Optional[str] = ""

class GenerateDescriptionsPayload(BaseModel):
    items: List[ItemToDescribe]
    api_key: Optional[str] = None

class SingleDescriptionOutput(BaseModel):
    index: int = Field(description="The matching item index from the request")
    description: str = Field(description="Mouth-watering, accurate culinary description tailored to the specific dish, strictly 10 to 15 words.")

class DescriptionsContainer(BaseModel):
    descriptions: List[SingleDescriptionOutput]

# =====================================================================
# CATEGORY MANAGEMENT ENDPOINTS
# =====================================================================

@router.get("/categories")
async def get_categories():
    """
    Returns active category taxonomy for frontend search and dropdowns.
    """
    cats = category_service.get_all()
    return {
        "status": "success",
        "count": len(cats),
        "categories": cats
    }

@router.post("/categories")
async def add_category(payload: AddCategoryPayload):
    """
    Adds or updates a single category in the active taxonomy registry.
    """
    cid = str(payload.id).strip()
    name = str(payload.name).strip()
    if not cid or not name:
        raise HTTPException(status_code=400, detail="Category ID and Name are required.")

    success, message, record = category_service.add_category(cid, name)
    if not success:
        raise HTTPException(status_code=400, detail=message)

    return {
        "status": "success",
        "message": message,
        "category": record,
        "count": len(category_service.get_all())
    }

@router.delete("/categories/{category_id}")
async def delete_category(category_id: str):
    """
    Deletes a category from the active taxonomy registry.
    """
    success, message = category_service.delete_category(category_id)
    if not success:
        raise HTTPException(status_code=404, detail=message)

    return {
        "status": "success",
        "message": message,
        "count": len(category_service.get_all())
    }

@router.post("/upload-categories")
async def upload_categories(file: UploadFile = File(...)):
    """
    Upload a CSV or Excel category list (.csv, .xlsx, .xls) containing ID and Name.
    Persists categories for current and future AI extractions.
    """
    fname = file.filename.lower()
    if not (fname.endswith(".csv") or fname.endswith(".xlsx") or fname.endswith(".xls")):
        raise HTTPException(status_code=400, detail="Only CSV (.csv) and Excel (.xlsx, .xls) files are supported for category lists.")

    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Category file exceeds maximum allowed size of 25 MB.")
    if fname.endswith((".xlsx", ".xls")):
        count = category_service.load_from_excel_content(content)
    else:
        try:
            decoded = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = content.decode("latin-1")
        count = category_service.load_from_csv_content(decoded)

    if count == 0:
        raise HTTPException(status_code=400, detail="Could not detect valid category columns ('id' and 'name') in the uploaded file.")

    return {
        "status": "success",
        "message": f"Successfully replaced active taxonomy with {count} new categories.",
        "count": count
    }

# =====================================================================
# REFERENCE SHEET ENDPOINTS
# =====================================================================

EXPORT_FORMATS = {
    "staging_13col": {
        "id": "staging_13col",
        "label": "Store Import Format (13-Col)",
        "filename": "actual_menu_upload_staging.xlsx",
        "sheet_name": "sample-store-items-sample",
        "output_filename": "staging_menu_upload.xlsx",
        "default": True,
        "headers": [
            "Item Name", "Description", "Category Name", "Price", "Food Type",
            "Available Variations", "Available Addons", "Discount", "Discount Type",
            "Available From", "Available Till", "Tags", "Status"
        ]
    },
    "production_21col": {
        "id": "production_21col",
        "label": "Bulk Import Format (21-Col)",
        "filename": "actual_menu_format.xlsx",
        "sheet_name": "Sheet1",
        "output_filename": "formatted_menu_upload.xlsx",
        "default": False,
        "headers": [
            "Id", "Name", "Description", "Image", "CategoryId", "SubCategoryId", "UnitId",
            "Stock", "Price", "Discount", "DiscountType", "AvailableTimeStarts", "AvailableTimeEnds",
            "Variations", "AddOns", "Attributes", "StoreId", "ModuleId",
            "Status", "Veg", "Recommended"
        ]
    }
}

def _resolve_export_format(export_format: Optional[str], template_filename: Optional[str]) -> Dict[str, Any]:
    """Resolves export format configuration from explicit format ID or template filename."""
    if export_format and export_format in EXPORT_FORMATS:
        return EXPORT_FORMATS[export_format]
    if template_filename:
        for fmt in EXPORT_FORMATS.values():
            if fmt["filename"] == template_filename:
                return fmt
    return EXPORT_FORMATS["staging_13col"]

@router.get("/reference-sheets")
async def list_reference_sheets():
    """
    Lists uploaded reference spreadsheet templates and supported export formats.
    """
    files = []
    for f in settings.REFERENCE_DIR.glob("*.xlsx"):
        files.append({
            "filename": f.name,
            "size_bytes": f.stat().st_size
        })
    formats = [
        {
            "id": fmt["id"],
            "label": fmt["label"],
            "filename": fmt["filename"],
            "default": fmt["default"]
        }
        for fmt in EXPORT_FORMATS.values()
    ]
    return {"sheets": files, "formats": formats}

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB limit to prevent memory/disk exhaustion

def _sanitize_upload_filename(filename: Optional[str], fallback: str = "upload.bin") -> str:
    """Strips directory traversal components and unsafe characters from uploaded filenames."""
    base = Path(filename or fallback).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    return cleaned or fallback

def _safe_resolve_under(base_dir: Path, filename: str) -> Path:
    """Resolves a target path and guarantees it stays inside base_dir."""
    resolved_base = base_dir.resolve()
    target = (resolved_base / filename).resolve()
    if not target.is_relative_to(resolved_base):
        raise HTTPException(status_code=400, detail="Invalid filename.")
    return target

def _save_upload_with_limit(upload_file: UploadFile, destination: Path, max_bytes: int = MAX_UPLOAD_BYTES) -> None:
    """Streams an UploadFile to disk while enforcing a strict maximum byte limit."""
    total = 0
    try:
        upload_file.file.seek(0)
    except Exception:
        pass
    try:
        with open(destination, "wb") as buffer:
            while True:
                chunk = upload_file.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Uploaded file exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB."
                    )
                buffer.write(chunk)
    except Exception:
        if destination.exists():
            try:
                destination.unlink()
            except Exception:
                pass
        raise

def _safe_excel_cell(val: Any) -> Any:
    """Neutralizes spreadsheet formula injection for untrusted text cells."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "@", "\t", "\r"):
        return "'" + val
    return val

@router.post("/upload-reference")
async def upload_reference_sheet(file: UploadFile = File(...)):
    """
    Upload your master reference spreadsheet (.xlsx).
    """
    safe_name = _sanitize_upload_filename(file.filename, "reference.xlsx")
    if not safe_name.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Only Excel (.xlsx) files are supported as reference templates.")
    
    destination = _safe_resolve_under(settings.REFERENCE_DIR, safe_name)
    _save_upload_with_limit(file, destination)
        
    return {
        "status": "success",
        "filename": safe_name,
        "message": f"Reference template '{safe_name}' uploaded successfully."
    }

# =====================================================================
# GEMINI MULTIMODAL MENU EXTRACTION (PDF, IMAGES & SPREADSHEETS)
# =====================================================================

def extract_spreadsheet_chunks(file_path: Path, max_rows_per_chunk: int = 70) -> List[tuple[str, str]]:
    """
    Reads an Excel (.xlsx, .xls) or CSV file, detects headers, groups consecutive
    rows of the same dish together, and creates clean tabular text chunks for Gemini AI.
    Returns: List of (sheet_name, chunk_text)
    """
    file_path = Path(file_path)
    ext = file_path.suffix.lower()
    chunks = []

    if ext == ".csv":
        import csv
        with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.reader(f)
            raw_rows = [r for r in reader if any(c.strip() for c in r)]
            if raw_rows:
                header = [c.strip() for c in raw_rows[0]]
                header_str = " | ".join(header)
                data_rows = raw_rows[1:]
                for i in range(0, len(data_rows), max_rows_per_chunk):
                    sub = data_rows[i:i + max_rows_per_chunk]
                    chunk_text = f"### SPREADSHEET (Rows {i+1} to {i+len(sub)}):\n" + header_str + "\n"
                    chunk_text += "\n".join(" | ".join(c.strip() for c in r) for r in sub)
                    chunks.append(("Sheet1", chunk_text))
        return chunks

    elif ext in [".xlsx", ".xls"]:
        import openpyxl
        wb = openpyxl.load_workbook(file_path, data_only=True)
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            raw_rows = list(ws.iter_rows(values_only=True))
            if not raw_rows:
                continue

            header = None
            data_rows = []
            for r in raw_rows:
                cleaned = [str(c).strip() if c is not None else "" for c in r]
                while cleaned and cleaned[-1] == "":
                    cleaned.pop()
                if not cleaned:
                    continue
                if header is None:
                    header = cleaned
                else:
                    data_rows.append(cleaned)

            if not header or not data_rows:
                continue

            header_str = " | ".join(header)

            # Find name column index if possible to prevent splitting multi-row variants
            name_col_idx = None
            for idx, col in enumerate(header):
                col_lower = col.lower()
                if any(k in col_lower for k in ["name", "item", "dish", "catalogue"]):
                    name_col_idx = idx
                    break

            # Smart chunking: don't break consecutive rows with identical dish name
            current_chunk = []
            last_dish_name = None

            for row in data_rows:
                dish_name = row[name_col_idx] if (name_col_idx is not None and name_col_idx < len(row)) else None

                # If chunk is full AND dish_name is not continuing the last dish
                if len(current_chunk) >= max_rows_per_chunk and (dish_name != last_dish_name or not dish_name):
                    chunk_text = f"### SPREADSHEET SHEET: {sheet_name}\n" + header_str + "\n"
                    chunk_text += "\n".join(" | ".join(r) for r in current_chunk)
                    chunks.append((sheet_name, chunk_text))
                    current_chunk = []

                current_chunk.append(row)
                last_dish_name = dish_name

            if current_chunk:
                chunk_text = f"### SPREADSHEET SHEET: {sheet_name}\n" + header_str + "\n"
                chunk_text += "\n".join(" | ".join(r) for r in current_chunk)
                chunks.append((sheet_name, chunk_text))

        return chunks

    return []

class IncrementalJsonArrayParser:
    """
    Incrementally extracts complete JSON objects from a streaming JSON array
    such as {"items": [ {...}, {...} ]} or {"descriptions": [ {...}, {...} ]}.
    Handles nested objects, escaped quotes, strings with braces, and arbitrary chunking.
    """
    def __init__(self, array_key: str = "items"):
        self.array_key = array_key
        self.in_array = False
        self.in_string = False
        self.escape_next = False
        self.depth = 0
        self.current_obj_chars = []
        self.key_search_buffer = ""

    def feed(self, chunk: str) -> List[Dict[str, Any]]:
        results = []
        for ch in chunk:
            if not self.in_array:
                self.key_search_buffer += ch
                if len(self.key_search_buffer) > 200:
                    self.key_search_buffer = self.key_search_buffer[-200:]
                target_key = f'"{self.array_key}"'
                if target_key in self.key_search_buffer:
                    idx = self.key_search_buffer.find(target_key)
                    after_key = self.key_search_buffer[idx + len(target_key):]
                    if "[" in after_key:
                        self.in_array = True
                        self.key_search_buffer = ""
                continue

            # Inside the array
            if self.in_string:
                self.current_obj_chars.append(ch)
                if self.escape_next:
                    self.escape_next = False
                elif ch == '\\':
                    self.escape_next = True
                elif ch == '"':
                    self.in_string = False
                continue

            if ch == '"':
                self.in_string = True
                if self.depth > 0:
                    self.current_obj_chars.append(ch)
                continue

            if ch == '{':
                self.depth += 1
                self.current_obj_chars.append(ch)
                continue

            if ch == '}':
                self.depth -= 1
                self.current_obj_chars.append(ch)
                if self.depth == 0:
                    obj_str = "".join(self.current_obj_chars).strip()
                    self.current_obj_chars = []
                    if obj_str:
                        try:
                            parsed = json.loads(obj_str)
                            if isinstance(parsed, dict):
                                results.append(parsed)
                        except Exception:
                            pass
                continue

            if self.depth > 0:
                self.current_obj_chars.append(ch)
            elif ch == ']':
                self.in_array = False
                break

        return results

def process_single_extracted_item(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Standardizes a single raw item extracted from Gemini:
    - Resolves category ID & name against category taxonomy
    - Normalizes veg/non-veg dietary flag
    - Formats variation options and delta pricing
    - Extracts embedded add-ons from descriptions
    - Splits distinct protein or mixed dietary choices into individual items
    """
    c_id = str(item.get("category_id") or "").strip()
    c_name = str(item.get("category_name") or "").strip()
    dish_name = str(item.get("name") or "").strip()

    # Verify or find Category ID if missing or unrecognized
    if not c_id or c_id not in category_service.categories.values():
        matched_id, matched_name = category_service.find_match(dish_name)
        if not matched_id and c_name:
            matched_id, matched_name = category_service.find_match(c_name)
        if matched_id:
            c_id = matched_id
            c_name = matched_name

    veg_raw = str(item.get("veg", "yes")).lower()
    is_veg = "yes" if veg_raw in ["yes", "true", "1", "veg"] else "no"

    # Format variations
    vars_list = item.get("variations", [])
    formatted_vars = []
    generic_placeholders = [
        "variation", "variations", "group", "group 1", "default", "options", "option",
        "none", "portion", "add-on", "add-ons", "addon", "addons", "add on", "add ons", ""
    ]
    for v in vars_list:
        if isinstance(v, dict) and "values" in v and len(v["values"]) > 0:
            raw_grp_name = str(v.get("name", "")).strip()
            clean_grp_name = raw_grp_name.title() if (raw_grp_name and raw_grp_name.lower() not in generic_placeholders) else "Portion Size"
            formatted_vars.append({
                "name": clean_grp_name,
                "type": v.get("type", "single"),
                "min": str(v.get("min", "0")),
                "max": str(v.get("max", "0")),
                "required": str(v.get("required", "off")),
                "values": [
                    {"label": str(opt.get("label", "")), "optionPrice": str(opt.get("optionPrice", "0"))}
                    for opt in v.get("values", [])
                ]
            })

    single_item = {
        "name": dish_name,
        "description": item.get("description", ""),
        "price": float(item.get("price", 0.0) or 0.0),
        "category_name": c_name or "General",
        "category_id": c_id,
        "veg": is_veg,
        "variations": formatted_vars
    }

    # Extract any add-ons embedded in description & apply delta pricing
    single_item = process_item_addons(single_item)
    single_item = normalize_variation_deltas(single_item)

    # Split distinct protein/dietary variations into individual items
    return split_protein_and_dietary_items([single_item])

def call_gemini_extraction(contents: list, candidate_models: list, override_key: Optional[str] = None) -> Optional[list]:
    """
    Executes Gemini extraction using:
    1. Sequential Round-Robin key selection from KeyManager (Key 1 -> Key 2 -> Key 3)
    2. Automatic 429 rate-limit failover across keys in pool
    3. Resilient candidate model cascade with exponential backoff for 503 spikes
    """
    from google import genai
    from google.genai import types

    max_key_attempts = 3
    for _ in range(max_key_attempts):
        if override_key and override_key.strip():
            raw_key = override_key.strip()
            key_id = "custom"
            key_label = "Custom Request Key"
        else:
            raw_key, key_id, key_label = key_manager.get_next_key()

        if not raw_key:
            print("No Gemini API keys available in pool or .env")
            return None

        client = genai.Client(api_key=raw_key)
        hit_429 = False

        for model_name in candidate_models:
            for attempt in range(2):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=MenuExtractionContainer
                        )
                    )
                    if response and response.text:
                        parsed_json = json.loads(response.text)
                        items = parsed_json.get("items", [])
                        masked = key_manager.mask_key(raw_key)
                        print(f"Extraction successful: model={model_name}, key='{key_label}' ({masked}), items={len(items)}")
                        return items
                except Exception as model_err:
                    err_str = str(model_err)
                    print(f"Key '{key_label}' / Model {model_name} attempt {attempt + 1}: {err_str[:90]}")
                    if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                        if key_id != "custom":
                            key_manager.mark_rate_limited(key_id, cooldown_seconds=60)
                        hit_429 = True
                        break
                    if "503" in err_str or "UNAVAILABLE" in err_str or "high demand" in err_str:
                        if attempt == 0:
                            time.sleep(1.5)
                            continue
                        else:
                            time.sleep(1.0)
                    break
            if hit_429:
                break

        if hit_429:
            print(f"Key '{key_label}' rate-limited (429). Rotating to next available key in pool...")
            if override_key:
                break
            continue
        else:
            break

    return None

@router.post("/extract-preview")
async def extract_menu_items(
    menu_file: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    api_key: Optional[str] = Form(None)
):
    """
    Accepts a menu PDF, image, Excel or CSV file and extracts dishes, prices, veg/non-veg,
    variations, and matches Category IDs using Google Gemini AI with Round-Robin key rotation.
    One-time batch mode.
    """
    upload_file = menu_file or file
    if not upload_file:
        raise HTTPException(
            status_code=400,
            detail="No file provided. Please upload a menu file."
        )

    filename = _sanitize_upload_filename(upload_file.filename, "uploaded_menu")
    ext = Path(filename).suffix.lower()

    if ext not in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xls", ".csv"]:
        raise HTTPException(
            status_code=400,
            detail="Unsupported format. Please upload PDF, PNG, JPG, WEBP, Excel (.xlsx, .xls), or CSV."
        )

    session_id = uuid.uuid4().hex[:8]
    saved_path = _safe_resolve_under(settings.UPLOAD_DIR, f"{session_id}_{filename}")
    _save_upload_with_limit(upload_file, saved_path)

    pool_summary = key_manager.get_pool_summary()
    has_valid_key = pool_summary.get("has_any_key") or (api_key and len(api_key.strip()) > 8)

    if not has_valid_key:
        return {
            "status": "no_key",
            "message": "No active Gemini API Key detected. Please configure a key in the Key Pool Manager.",
            "items": []
        }

    try:
        from google import genai
        from google.genai import types

        taxonomy_prompt = category_service.get_taxonomy_prompt(max_items=120)

        # Resilient multi-tier candidate cascade with exponential backoff for transient 503 spikes
        candidate_models = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash",
            "gemini-3.6-flash",
            "gemini-flash-latest",
            "gemini-3.7-flash",
            "gemini-3.8-flash"
        ]

        extracted_data = []
        is_spreadsheet = ext in [".xlsx", ".xls", ".csv"]

        if is_spreadsheet:
            spreadsheet_chunks = extract_spreadsheet_chunks(saved_path, max_rows_per_chunk=70)
            if not spreadsheet_chunks:
                return {
                    "status": "warning",
                    "message": "Uploaded spreadsheet was empty or contained no readable rows.",
                    "items": []
                }

            print(f"Processing spreadsheet '{filename}' with {len(spreadsheet_chunks)} chunk(s) via Gemini AI...")
            for idx, (s_name, chunk_text) in enumerate(spreadsheet_chunks):
                sheet_prompt = f"""You are a world-class restaurant menu digitization expert.
Examine this restaurant menu spreadsheet text carefully and extract EVERY dish, drink, beverage, or food item into structured data.

### TARGET CATEGORY TAXONOMY:
{taxonomy_prompt}

### CRITICAL RULES FOR SPREADSHEET EXTRACTION (APPLIES TO ALL SPREADSHEETS):
1. MULTI-ROW VARIANT CONSOLIDATION:
   - In menu spreadsheets, the same dish often appears on multiple consecutive rows with different variant names (e.g. 'Chicken Dum Biryani' listed on one row as 'Quarter' for 209, and on the next row as 'Half' for 249).
   - You MUST consolidate rows sharing the same dish name into ONE single food item!
   - Set the main item 'price' to the LOWEST price among all its variants (e.g. 209).
   - In variations, set the lowest option delta to '0' (optionPrice: "0"), and all other options to the price difference (e.g. Half: 249 - 209 = optionPrice: "40").
   - If variant_name is the same as the dish name (e.g. 'Veg Biryani' with variant 'Veg Biryani'), it has NO variations -> set variations to empty list [].

2. DELTA PRICING RULE FOR ALL VARIATIONS (MANDATORY & UNIVERSAL):
   - For ANY item with variations/sizes/flavors, set the main item 'price' to the LOWEST price among all its variations.
   - Formula: optionPrice = (variation_actual_price - base_price).
   - NEVER enter full price in variation options.

3. DIETARY CLASSIFICATION:
   - If the spreadsheet has a 'Dietary Type' or 'Type' column (e.g. 'Veg', 'Non-Veg'), use it directly!
   - If the spreadsheet does NOT have a dietary column, classify based on ingredients:
     * 'veg' to 'yes' if vegetarian (vegetables, paneer, mushroom, dal, rice, noodles, cheese, fruits).
     * 'veg' to 'no' if it contains chicken, meat, mutton, egg, fish, prawns, or seafood.
   - An item MUST NEVER mix Veg and Non-Veg variations. If a dish lists both, extract them as separate food items!

4. CATEGORY MATCHING:
   - Match each dish to the closest category from the TARGET CATEGORY TAXONOMY above.
   - Return the exact matching 'category_id' (e.g. '76') and 'category_name'.

5. DESCRIPTIONS:
   - If the spreadsheet row contains a description, preserve it. If blank, set description to "".

6. VARIATION GROUP TITLE DETERMINATION (CRITICAL):
   - You MUST analyze the dish context and variant options to determine an accurate, human-understandable variation title in Title Case (1 to 3 words).
   - Examples based on culinary context:
     * Cooking methods (Steamed, Fried, Tandoori) -> name="Cooking Style"
     * Piece counts (6 Pcs, 12 Pcs, 1 Pc, 2 Pc) -> name="Piece Count" or "Quantity"
     * Sizes/Portions (Half, Full, Regular, Large, 250ml) -> name="Portion Size" or "Size"
     * Flavors/Varieties (Vanilla, Chocolate, Mango) -> name="Flavor"
     * Crusts (Thin Crust, Cheese Burst) -> name="Crust Choice"
     * Burger patties (Aloo Tikki, Crispy Veg) -> name="Choice of Patty"
     * Noodles/Rice (Hakka, Schezwan) -> name="Noodle Type"
     * Vegetables / Fillings / Dish varieties (e.g. Onion/Mirchi/Potato for Bhajji, Aloo/Gobi/Paneer for Paratha) -> dynamically name as "Choice of <Dish Name>" (e.g. name="Choice of Bhajji", name="Choice of Paratha", name="Choice of Dosa")!
     * Extras/Toppings (Extra Cheese, Mayo) -> name="Add-ons" (type="multi")
   - STRICT RULE ON "Portion Size": ONLY use "Portion Size" or "Size" when options are physical portions/sizes (Half, Full, Quarter, Plate, Small, Medium, Large, 250ml). NEVER use "Portion Size" for vegetables, fillings, types, or flavors!
   - NEVER use generic placeholders like "Variation" or "Group 1". Let your culinary analysis determine the exact title!

### SPREADSHEET CONTENT TO EXTRACT ({s_name} - Chunk {idx + 1}/{len(spreadsheet_chunks)}):
{chunk_text}

Format strictly according to the requested JSON schema.
"""
                chunk_items = await asyncio.to_thread(
                    call_gemini_extraction,
                    [sheet_prompt],
                    candidate_models,
                    override_key=api_key
                )
                if chunk_items:
                    extracted_data.extend(chunk_items)

        else:
            with open(saved_path, "rb") as f:
                file_bytes = f.read()

            mime_type = "application/pdf" if ext == ".pdf" else f"image/{ext.replace('.', '')}"
            if mime_type == "image/jpg":
                mime_type = "image/jpeg"

            prompt = f"""You are a world-class restaurant menu digitization expert.
Examine this menu image/PDF carefully and extract EVERY dish, drink, or food item into structured data.

### TARGET CATEGORY TAXONOMY:
{taxonomy_prompt}

### CRITICAL DISH CONSOLIDATION & VARIATION RULES (APPLIES UNIVERSALLY TO ALL DISHES & CUISINES):
Analyze the ENTIRE menu before extracting items.
These rules apply to EVERY dish category (Beverages, Breakfast, Fast Food, Chinese, Indian Breads & Curries, Biryanis, Tandoori, Snacks, Desserts, Ice Creams, Pasta, Burgers, Momos, Shakes, etc.).

1. DELTA PRICING RULE FOR ALL VARIATIONS (MANDATORY & UNIVERSAL):
   - For ANY item with variations/sizes/flavors, set the main item 'price' to the LOWEST price among all its variations.
   - In the variation format, use this lowest price as the base price with an additional amount of '0' (optionPrice: "0").
   - For every other variation, enter ONLY the extra amount that needs to be added to the base price to reach that variation's actual price.
   - Formula: optionPrice = (variation_actual_price - base_price).
   - NEVER enter the full variation price in other options, and do NOT add the extra amount to an already-defined item price again!
   - Example 1: Lowest variation costs ₹50 and another variation costs ₹70:
     Set item price = 50.
     Variation 1 (Base): optionPrice = "0"
     Variation 2: optionPrice = "20" (70 - 50 = 20)
   - Example 2: Small ₹120, Medium ₹160, Large ₹200:
     Set item price = 120.
     Small: optionPrice = "0", Medium: optionPrice = "40", Large: optionPrice = "80"
   - Example 3: All varieties share the same price (e.g. ₹72):
     Set item price = 72.
     All varieties: optionPrice = "0"

2. INLINE FLAVORS, TYPES, & VARIETIES (SAME DIETARY CLASSIFICATION ONLY):
   If ANY item lists multiple choices, flavors, preparations, or types in a single title OF THE SAME DIETARY TYPE (all Veg OR all Non-Veg):
   (e.g., 'Bhajji - Onion/Mirchi/Potato', 'Maggi (Plain / Masala / Cheese)', 'Momos - Steamed / Fried / Tandoori', 'Sandwich - Veg / Cheese / Corn', 'Pasta: Red Sauce / White Sauce', 'Paratha - Aloo / Gobi / Paneer', 'Milkshake - Mango / Oreo / Strawberry', 'Ice Cream - Vanilla / Chocolate / Butterscotch', 'Dosa - Plain / Masala / Ghee Roast', 'Chicken Tikka - Malai / Hariyali / Achari'):
   - Clean Base Name: Strip the flavors/types to get the common dish name (e.g. 'Bhajji', 'Maggi', 'Momos', 'Paratha', 'Milkshake').
   - Base Price: Lowest listed price (e.g. 72 for Bhajji).
   - Variations Group: Dynamically name the group based on the dish and customization context, e.g. "Choice of <Dish Name>" or specific culinary attribute ("Flavor", "Cooking Style", "Crust Choice", "Bread Choice").
     * For Bhajji (Onion / Mirchi / Potato): name="Choice of Bhajji"
     * For Maggi (Plain / Masala / Cheese): name="Choice of Maggi" or "Flavor"
     * For Paratha (Aloo / Gobi / Paneer): name="Choice of Paratha"
     * For Dosa (Plain / Masala / Ghee Roast): name="Choice of Dosa"
     * For Momos (Steamed / Fried / Tandoori): name="Cooking Style"
     NEVER name vegetable, filling, or flavor varieties as "Portion Size"!
   - Apply delta pricing (if all share the same price ₹72, every option has optionPrice = "0").
   Example for 'Bhajji - Onion/Mirchi/Potato' @ 72:
   "name": "Bhajji", "price": 72, "veg": "yes", "variations": [{{"name": "Choice of Bhajji", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Onion", "optionPrice": "0"}}, {{"label": "Mirchi", "optionPrice": "0"}}, {{"label": "Potato", "optionPrice": "0"}}]}}]
   Example for 'Maggi - Plain (60) / Masala (80) / Cheese (100)':
   "name": "Maggi", "price": 60, "veg": "yes", "variations": [{{"name": "Choice of Maggi", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Plain", "optionPrice": "0"}}, {{"label": "Masala", "optionPrice": "20"}}, {{"label": "Cheese", "optionPrice": "40"}}]}}]

3. STRICT PROTEIN & DIETARY SEPARATION (INDIVIDUAL DISHES ONLY, NEVER VARIATIONS):
   - In restaurant catalogs (Turtu/Swiggy/Zomato), distinct proteins, meats, and primary food bases:
     (Chicken, Egg, Mutton, Fish, Prawn, Seafood, Beef, Pork, Veg, Paneer, Mushroom)
     MUST ALWAYS BE EXTRACTED AS SEPARATE INDIVIDUAL FOOD ITEMS!
   - They MUST NEVER BE GROUPED AS VARIATIONS of each other!
     Even between non-veg proteins (e.g. Chicken vs Egg, Chicken vs Mutton, Fish vs Prawn), they MUST be separate dishes!
     Examples:
     - 'Hakka Noodles (Egg / Chicken)' or 'Hakka Noodles - Egg 209, Chicken 209':
       Extract as 2 SEPARATE items:
       - Item 1: 'Egg Hakka Noodles', price: 209, veg: "no", variations: []
       - Item 2: 'Chicken Hakka Noodles', price: 209, veg: "no", variations: []
     - 'Schezwan Noodles - Egg (219) / Chicken (239)':
       Extract as 2 SEPARATE items:
       - Item 1: 'Egg Schezwan Noodles', price: 219, veg: "no", variations: []
       - Item 2: 'Chicken Schezwan Noodles', price: 239, veg: "no", variations: []
     - 'Fried Rice (Veg / Egg / Chicken / Prawn)':
       Extract as 4 SEPARATE items:
       - 'Veg Fried Rice' (veg: "yes")
       - 'Egg Fried Rice' (veg: "no")
       - 'Chicken Fried Rice' (veg: "no")
       - 'Prawn Fried Rice' (veg: "no")
     - 'Biryani (Chicken / Mutton)':
       Extract as 2 SEPARATE items: 'Chicken Biryani' and 'Mutton Biryani'.
     - 'Piri Piri Crunchies (Paneer / Chicken)':
       Extract as 2 SEPARATE items: 'Paneer Piri Piri Crunchies' (veg: "yes") and 'Chicken Piri Piri Crunchies' (veg: "no").
   - Variations are strictly restricted to:
     1. Portion sizes of the same dish (e.g. 1 Piece / 2 Piece, Half / Full, Small / Medium / Large, 6 Pcs / 12 Pcs).
     2. Cooking / flavor styles of the same base (e.g. 'Bhajji - Onion/Mirchi/Potato', 'Momos - Steamed / Fried / Tandoori').
     3. Add-ons and toppings (type="multi", e.g. Extra Cheese, Dips).

4. CONTEXT-AWARE VARIATION GROUP TITLE DETERMINATION (CRITICAL):
   You MUST analyze the dish, ingredients, and variation options to assign an accurate, human-understandable, and context-aware variation title (1 to 3 words in Title Case).
   - Carefully examine what the customer is choosing and let Gemini AI determine the most natural, specific customization title:
     * Cooking methods (e.g. 'Steamed', 'Fried', 'Tandoori', 'Kurkure', 'Grilled') -> name="Cooking Style"
     * Piece counts (e.g. '1 Piece', '2 Piece', '6 Pcs', '12 Pcs') -> name="Piece Count" or "Quantity"
     * Portions (e.g. 'Half', 'Full', 'Quarter', 'Plate') -> name="Portion Size"
     * Volumes / Measurements (e.g. 'Regular', 'Large', '250ml', '500ml', '1 Litre') -> name="Size"
     * Burger / Sandwich patties (e.g. 'Aloo Tikki', 'Crispy Veg', 'Paneer Patty') -> name="Choice of Patty"
     * Pizza Crusts (e.g. 'Thin Crust', 'Cheese Burst', 'Fresh Pan') -> name="Crust Choice"
     * Flavors / Varieties (e.g. 'Vanilla', 'Chocolate', 'Mango', 'Strawberry') -> name="Flavor"
     * Noodle / Pasta types (e.g. 'Hakka', 'Schezwan', 'Flat', 'Penne') -> name="Noodle Type" or "Pasta Type"
     * Sweetness / Ice levels (e.g. 'Less Sweet', 'Normal Sweet', 'No Sugar') -> name="Sweetness Level"
     * Spice levels (e.g. 'Mild', 'Medium', 'Spicy', 'Extra Hot') -> name="Spice Level"
     * Breads / Accompaniments (e.g. 'Roti', 'Naan', 'Paratha', 'Rice') -> name="Bread Choice"
     * Gravy vs Dry (e.g. 'Dry', 'Gravy', 'Semi-Gravy') -> name="Preparation"
     * Vegetables / Fillings / Dish varieties (e.g. Onion/Mirchi/Potato for Bhajji, Aloo/Gobi/Paneer for Paratha, Plain/Masala/Ghee Roast for Dosa) -> dynamically name as "Choice of <Dish Name>" (e.g. name="Choice of Bhajji", name="Choice of Paratha", name="Choice of Dosa", name="Choice of Sandwich")!
     * Add-ons / Extras (e.g. 'Extra Cheese', 'Mayo Dip') -> name="Add-ons" (type="multi")
   - STRICT RULE ON "Portion Size": ONLY use "Portion Size" or "Size" when options are physical portions/sizes (Half, Full, Quarter, Plate, Small, Medium, Large, 250ml). NEVER use "Portion Size" for vegetables, fillings, types, or flavors!
   - NEVER use generic placeholders like "Variation", "Group 1", or "Option".
   - CONSOLIDATE multiple lines/pieces of the same dish into a single menu item with delta pricing.
   Example for Idali (1 Piece = ₹48, 2 Piece = ₹78):
   "name": "Idali", "price": 48, "veg": "yes", "variations": [{{"name": "Piece Count", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "1 Piece", "optionPrice": "0"}}, {{"label": "2 Piece", "optionPrice": "30"}}]}}]
   Example for Chicken Tikka (6 Pcs = ₹180, 12 Pcs = ₹320):
   "name": "Chicken Tikka", "price": 180, "veg": "no", "variations": [{{"name": "Piece Count", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "6 Pcs", "optionPrice": "0"}}, {{"label": "12 Pcs", "optionPrice": "140"}}]}}]
   Example for Steamed / Fried Momos:
   "name": "Veg Momos", "price": 100, "veg": "yes", "variations": [{{"name": "Cooking Style", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Steamed", "optionPrice": "0"}}, {{"label": "Fried", "optionPrice": "20"}}]}}]
   Example for Veg Burger with Aloo Tikki / Crispy Paneer:
   "name": "Veg Burger", "price": 120, "veg": "yes", "variations": [{{"name": "Choice of Patty", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Aloo Tikki", "optionPrice": "0"}}, {{"label": "Crispy Paneer", "optionPrice": "40"}}]}}]

5. SEPARATE ROWS OF THE SAME DISH FAMILY (SAME BASE / COOKING STYLE ONLY):
   - If a menu lists separate rows for vegetable varieties or cooking styles of the same dish:
     (e.g., 'Onion Bhajji', 'Potato Bhajji', 'Mirchi Bhajji' or 'Steamed Momos', 'Fried Momos', 'Tandoori Momos'):
     Consolidate them into a single menu item with variation choices using delta pricing.
   - CRITICAL RESTRICTION: NEVER consolidate different proteins/meats/eggs (e.g. 'Egg Hakka Noodles' and 'Chicken Hakka Noodles', or 'Egg Rice' and 'Chicken Rice', or 'Chicken Biryani' and 'Mutton Biryani')! These MUST ALWAYS remain separate individual items!

6. ADD-ONS & EXTRAS EMBEDDED IN DESCRIPTIONS (CRITICAL):
   If ANY item mentions add-ons, extras, dips, toppings, or options in its description or title:
   (e.g., 'Cheesy Fries loaded with golden, cheesy melty goodness. ADD ON PIRI PIRI +20', 'Loaded Nachos. Add-ons: Jalapeno +15, Sour Cream +25', 'Chicken Burger. Extras: Extra Cheese @ 30 / Bacon +50'):
   - Clean Description: Strip out the raw add-on text from the dish description so only the clean culinary description remains (e.g. 'Cheesy fries loaded with golden, cheesy melty goodness.').
   - Base Item Price: Keep the dish price as listed (e.g. 179 for Cheesy Fries). Do NOT alter the main item base price for add-ons!
   - Variations Group: Create an 'Add-ons' group with:
     name="Add-ons", type="multi", required="off", min="0", max=str(count_of_addons)
   - Each add-on option has its additional price as optionPrice (e.g. optionPrice: "20").

7. MANDATORY SINGLE-TYPE VS OPTIONAL MULTI-TYPE VARIATIONS:
   - Single-type Variations (Portion sizes, piece counts, flavors where customer MUST choose exactly one):
     type="single", required="on", min="1", max="1". Main item price is the lowest option price (base option is optionPrice: "0", other options are extra delta differences).
   - Multi-type Variations (Add-ons, extras, toppings where customer can choose none, one, or multiple):
     type="multi", required="off", min="0", max=str(len(values)). Main item price remains the base dish price, and each option is priced as its extra add-on amount.

### GENERAL EXTRACTION RULES:
1. Item Name: Extract the clean common title of the food item. Do NOT include price inside the name.
2. Description: Extract the description or ingredients listed under the dish. If none, leave empty "". Strip any add-on text into the Add-on variation group!
3. Category Assignment:
   - Identify which category from the taxonomy above best fits each dish.
   - Provide the EXACT matching 'category_id' (e.g., '76', '3225') and 'category_name'.
   - If a dish doesn't have an exact match, choose the closest logical category (e.g. Chicken Shawarma -> Shawarma ID 3225, Butter Naan -> Roti, Paneer Tikka -> Paneer or Starters).
4. Veg / Non-Veg Classification:
   - Strictly set 'veg' to 'yes' if the item is vegetarian (vegetables, paneer, lentils, dairy, cheese, wheat, rice, fruits).
   - Strictly set 'veg' to 'no' if the item contains meat, chicken, mutton, egg, fish, seafood, or non-veg stock.
   - An item MUST NEVER mix Veg and Non-Veg variations. If a dish lists both, extract them as separate food items!
5. If an item has NO variations or only 1 fixed portion (e.g. 'Mangalore Bun', 'Masala Dosa'), set variations to empty list [].

Format strictly according to the requested JSON schema.
"""

            vision_items = await asyncio.to_thread(
                call_gemini_extraction,
                [types.Part.from_bytes(data=file_bytes, mime_type=mime_type), prompt],
                candidate_models,
                override_key=api_key
            )
            if vision_items:
                extracted_data.extend(vision_items)

        # Clean up temporary uploaded file from disk to prevent storage accumulation
        if saved_path.exists():
            try:
                saved_path.unlink()
            except Exception:
                pass

        if not extracted_data:
            return {
                "status": "warning",
                "message": "AI extraction was temporarily unavailable due to high demand spikes (503 UNAVAILABLE). Please click 'Extract & Preview' again in a few moments.",
                "items": []
            }

        # Post-process: Verify and normalize Category IDs and variations using standardized pipeline
        processed_items = []
        for item in extracted_data:
            normalized_items = process_single_extracted_item(item)
            processed_items.extend(normalized_items)

        # Consolidate any duplicate dishes with different piece/portion sizes
        consolidated_items = consolidate_duplicate_dishes(processed_items)

        return {
            "status": "success",
            "items_count": len(consolidated_items),
            "items": consolidated_items
        }

    except Exception as e:
        return {
            "status": "warning",
            "message": f"Extraction notice: {str(e)}",
            "items": []
        }

@router.post("/extract-stream")
async def extract_menu_stream(
    menu_file: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    api_key: Optional[str] = Form(None)
):
    """
    Live streaming menu extraction endpoint using Server-Sent Events (SSE).
    Streams extracted dishes row-by-row in real-time as Gemini reads the menu document.
    Accepts 'menu_file' or 'file' for maximum compatibility.
    """
    upload_file = menu_file or file
    if not upload_file:
        raise HTTPException(
            status_code=400,
            detail="No menu file uploaded. Form field 'menu_file' or 'file' is required."
        )

    filename = _sanitize_upload_filename(upload_file.filename, "uploaded_menu")
    ext = Path(filename).suffix.lower()

    if ext not in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xls", ".csv"]:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format: {ext}. Please upload a PDF, Image (PNG/JPG/WEBP), or Spreadsheet (XLSX/CSV)."
        )

    unique_id = uuid.uuid4().hex[:8]
    saved_filename = f"{unique_id}_{filename}"
    saved_path = _safe_resolve_under(settings.UPLOAD_DIR, saved_filename)
    _save_upload_with_limit(upload_file, saved_path)

    async def sse_event_generator():
        try:
            if api_key and api_key.strip():
                raw_key = api_key.strip()
                key_id = "custom"
                key_label = "Custom Request Key"
            else:
                raw_key, key_id, key_label = key_manager.get_next_key()

            if not raw_key:
                yield f"data: {json.dumps({'type': 'no_key', 'message': 'No Gemini API key available. Please configure a key in Key Pool Manager.'})}\n\n"
                return

            from google import genai
            from google.genai import types

            client = genai.Client(api_key=raw_key)

            candidate_models = [
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash",
                "gemini-3.6-flash",
                "gemini-flash-latest",
                "gemini-3.7-flash",
                "gemini-3.8-flash"
            ]

            taxonomy_prompt = category_service.get_taxonomy_prompt(max_items=120)
            is_spreadsheet = ext in [".xlsx", ".xls", ".csv"]
            all_streamed_items = []

            if is_spreadsheet:
                spreadsheet_chunks = extract_spreadsheet_chunks(saved_path, max_rows_per_chunk=70)
                if not spreadsheet_chunks:
                    yield f"data: {json.dumps({'type': 'done', 'total': 0, 'message': 'Spreadsheet contained no readable rows.'})}\n\n"
                    return

                yield f"data: {json.dumps({'type': 'start', 'mode': 'spreadsheet', 'total_chunks': len(spreadsheet_chunks)})}\n\n"

                for idx, (s_name, chunk_text) in enumerate(spreadsheet_chunks):
                    pct = int((idx / len(spreadsheet_chunks)) * 80) + 10
                    yield f"data: {json.dumps({'type': 'progress', 'percent': pct, 'message': f'Analyzing {s_name} (Chunk {idx + 1}/{len(spreadsheet_chunks)})...'})}\n\n"

                    sheet_prompt = f"""You are a world-class restaurant menu digitization expert.
Examine this restaurant menu spreadsheet text carefully and extract EVERY dish, drink, beverage, or food item into structured data.

### TARGET CATEGORY TAXONOMY:
{taxonomy_prompt}

### CRITICAL RULES FOR SPREADSHEET EXTRACTION (APPLIES TO ALL SPREADSHEETS):
1. MULTI-ROW VARIANT CONSOLIDATION:
   - In menu spreadsheets, the same dish often appears on multiple consecutive rows with different variant names (e.g. 'Chicken Dum Biryani' listed on one row as 'Quarter' for 209, and on the next row as 'Half' for 249).
   - You MUST consolidate rows sharing the same dish name into ONE single food item!
   - Set the main item 'price' to the LOWEST price among all its variants (e.g. 209).
   - In variations, set the lowest option delta to '0' (optionPrice: "0"), and all other options to the price difference (e.g. Half: 249 - 209 = optionPrice: "40").
   - If variant_name is the same as the dish name (e.g. 'Veg Biryani' with variant 'Veg Biryani'), it has NO variations -> set variations to empty list [].

2. DELTA PRICING RULE FOR ALL VARIATIONS (MANDATORY & UNIVERSAL):
   - For ANY item with variations/sizes/flavors, set the main item 'price' to the LOWEST price among all its variations.
   - Formula: optionPrice = (variation_actual_price - base_price).
   - NEVER enter full price in variation options.

3. DIETARY CLASSIFICATION:
   - If the spreadsheet has a 'Dietary Type' or 'Type' column (e.g. 'Veg', 'Non-Veg'), use it directly!
   - If the spreadsheet does NOT have a dietary column, classify based on ingredients:
     * 'veg' to 'yes' if vegetarian (vegetables, paneer, mushroom, dal, rice, noodles, cheese, fruits).
     * 'veg' to 'no' if it contains chicken, meat, mutton, egg, fish, prawns, or seafood.
   - An item MUST NEVER mix Veg and Non-Veg variations. If a dish lists both, extract them as separate food items!

4. CATEGORY MATCHING:
   - Match each dish to the closest category from the TARGET CATEGORY TAXONOMY above.
   - Return the exact matching 'category_id' (e.g. '76') and 'category_name'.

5. DESCRIPTIONS:
   - If the spreadsheet row contains a description, preserve it. If blank, set description to "".

6. VARIATION GROUP TITLE DETERMINATION (CRITICAL):
   - You MUST analyze the dish context and variant options to determine an accurate, human-understandable variation title in Title Case (1 to 3 words).
   - Examples based on culinary context:
     * Cooking methods (Steamed, Fried, Tandoori) -> name="Cooking Style"
     * Piece counts (6 Pcs, 12 Pcs, 1 Pc, 2 Pc) -> name="Piece Count" or "Quantity"
     * Sizes/Portions (Half, Full, Regular, Large, 250ml) -> name="Portion Size" or "Size"
     * Flavors/Varieties (Vanilla, Chocolate, Mango) -> name="Flavor"
     * Crusts (Thin Crust, Cheese Burst) -> name="Crust Choice"
     * Burger patties (Aloo Tikki, Crispy Veg) -> name="Choice of Patty"
     * Noodles/Rice (Hakka, Schezwan) -> name="Noodle Type"
     * Vegetables / Fillings / Dish varieties (e.g. Onion/Mirchi/Potato for Bhajji, Aloo/Gobi/Paneer for Paratha) -> dynamically name as "Choice of <Dish Name>" (e.g. name="Choice of Bhajji", name="Choice of Paratha", name="Choice of Dosa")!
     * Extras/Toppings (Extra Cheese, Mayo) -> name="Add-ons" (type="multi")
   - STRICT RULE ON "Portion Size": ONLY use "Portion Size" or "Size" when options are physical portions/sizes (Half, Full, Quarter, Plate, Small, Medium, Large, 250ml). NEVER use "Portion Size" for vegetables, fillings, types, or flavors!
   - NEVER use generic placeholders like "Variation" or "Group 1". Let your culinary analysis determine the exact title!

### SPREADSHEET CONTENT TO EXTRACT ({s_name} - Chunk {idx + 1}/{len(spreadsheet_chunks)}):
{chunk_text}

Format strictly according to the requested JSON schema.
"""
                    parser = IncrementalJsonArrayParser(array_key="items")
                    for model_name in candidate_models:
                        try:
                            stream = await client.aio.models.generate_content_stream(
                                model=model_name,
                                contents=[sheet_prompt],
                                config=types.GenerateContentConfig(
                                    response_mime_type="application/json",
                                    response_schema=MenuExtractionContainer
                                )
                            )
                            async for chunk in stream:
                                if chunk.text:
                                    parsed_items = parser.feed(chunk.text)
                                    for raw_it in parsed_items:
                                        sub_items = process_single_extracted_item(raw_it)
                                        for it in sub_items:
                                            all_streamed_items.append(it)
                                            yield f"data: {json.dumps({'type': 'item', 'item': it, 'count': len(all_streamed_items)})}\n\n"
                            break
                        except Exception as chunk_err:
                            print(f"Spreadsheet stream error on {model_name}: {chunk_err}")
                            continue

            else:
                with open(saved_path, "rb") as f:
                    file_bytes = f.read()

                mime_type = "application/pdf" if ext == ".pdf" else f"image/{ext.replace('.', '')}"
                if mime_type == "image/jpg":
                    mime_type = "image/jpeg"

                yield f"data: {json.dumps({'type': 'start', 'mode': 'multimodal', 'filename': filename})}\n\n"
                yield f"data: {json.dumps({'type': 'progress', 'percent': 25, 'message': 'Gemini Vision AI analyzing menu pages...'})}\n\n"

                prompt = f"""You are a world-class restaurant menu digitization expert.
Examine this menu image/PDF carefully and extract EVERY dish, drink, or food item into structured data.

### TARGET CATEGORY TAXONOMY:
{taxonomy_prompt}

### CRITICAL DISH CONSOLIDATION & VARIATION RULES (APPLIES UNIVERSALLY TO ALL DISHES & CUISINES):
Analyze the ENTIRE menu before extracting items.
These rules apply to EVERY dish category (Beverages, Breakfast, Fast Food, Chinese, Indian Breads & Curries, Biryanis, Tandoori, Snacks, Desserts, Ice Creams, Pasta, Burgers, Momos, Shakes, etc.).

1. DELTA PRICING RULE FOR ALL VARIATIONS (MANDATORY & UNIVERSAL):
   - For ANY item with variations/sizes/flavors, set the main item 'price' to the LOWEST price among all its variations.
   - In the variation format, use this lowest price as the base price with an additional amount of '0' (optionPrice: "0").
   - For every other variation, enter ONLY the extra amount that needs to be added to the base price to reach that variation's actual price.
   - Formula: optionPrice = (variation_actual_price - base_price).
   - NEVER enter the full variation price in other options, and do NOT add the extra amount to an already-defined item price again!
   - Example 1: Lowest variation costs ₹50 and another variation costs ₹70:
     Set item price = 50.
     Variation 1 (Base): optionPrice = "0"
     Variation 2: optionPrice = "20" (70 - 50 = 20)
   - Example 2: Small ₹120, Medium ₹160, Large ₹200:
     Set item price = 120.
     Small: optionPrice = "0", Medium: optionPrice = "40", Large: optionPrice = "80"
   - Example 3: All varieties share the same price (e.g. ₹72):
     Set item price = 72.
     All varieties: optionPrice = "0"

2. INLINE FLAVORS, TYPES, & VARIETIES (SAME DIETARY CLASSIFICATION ONLY):
   If ANY item lists multiple choices, flavors, preparations, or types in a single title OF THE SAME DIETARY TYPE (all Veg OR all Non-Veg):
   (e.g., 'Bhajji - Onion/Mirchi/Potato', 'Maggi (Plain / Masala / Cheese)', 'Momos - Steamed / Fried / Tandoori', 'Sandwich - Veg / Cheese / Corn', 'Pasta: Red Sauce / White Sauce', 'Paratha - Aloo / Gobi / Paneer', 'Milkshake - Mango / Oreo / Strawberry', 'Ice Cream - Vanilla / Chocolate / Butterscotch', 'Dosa - Plain / Masala / Ghee Roast', 'Chicken Tikka - Malai / Hariyali / Achari'):
   - Clean Base Name: Strip the flavors/types to get the common dish name (e.g. 'Bhajji', 'Maggi', 'Momos', 'Paratha', 'Milkshake').
   - Base Price: Lowest listed price (e.g. 72 for Bhajji).
   - Variations Group: Dynamically name the group based on the dish and customization context, e.g. "Choice of <Dish Name>" or specific culinary attribute ("Flavor", "Cooking Style", "Crust Choice", "Bread Choice").
     * For Bhajji (Onion / Mirchi / Potato): name="Choice of Bhajji"
     * For Maggi (Plain / Masala / Cheese): name="Choice of Maggi" or "Flavor"
     * For Paratha (Aloo / Gobi / Paneer): name="Choice of Paratha"
     * For Dosa (Plain / Masala / Ghee Roast): name="Choice of Dosa"
     * For Momos (Steamed / Fried / Tandoori): name="Cooking Style"
     NEVER name vegetable, filling, or flavor varieties as "Portion Size"!
   - Apply delta pricing (if all share the same price ₹72, every option has optionPrice = "0").
   Example for 'Bhajji - Onion/Mirchi/Potato' @ 72:
   "name": "Bhajji", "price": 72, "veg": "yes", "variations": [{{"name": "Choice of Bhajji", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Onion", "optionPrice": "0"}}, {{"label": "Mirchi", "optionPrice": "0"}}, {{"label": "Potato", "optionPrice": "0"}}]}}]
   Example for 'Maggi - Plain (60) / Masala (80) / Cheese (100)':
   "name": "Maggi", "price": 60, "veg": "yes", "variations": [{{"name": "Choice of Maggi", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Plain", "optionPrice": "0"}}, {{"label": "Masala", "optionPrice": "20"}}, {{"label": "Cheese", "optionPrice": "40"}}]}}]

3. STRICT PROTEIN & DIETARY SEPARATION (INDIVIDUAL DISHES ONLY, NEVER VARIATIONS):
   - In restaurant catalogs (Turtu/Swiggy/Zomato), distinct proteins, meats, and primary food bases:
     (Chicken, Egg, Mutton, Fish, Prawn, Seafood, Beef, Pork, Veg, Paneer, Mushroom)
     MUST ALWAYS BE EXTRACTED AS SEPARATE INDIVIDUAL FOOD ITEMS!
   - They MUST NEVER BE GROUPED AS VARIATIONS of each other!
     Even between non-veg proteins (e.g. Chicken vs Egg, Chicken vs Mutton, Fish vs Prawn), they MUST be separate dishes!
     Examples:
     - 'Hakka Noodles (Egg / Chicken)' or 'Hakka Noodles - Egg 209, Chicken 209':
       Extract as 2 SEPARATE items:
       - Item 1: 'Egg Hakka Noodles', price: 209, veg: "no", variations: []
       - Item 2: 'Chicken Hakka Noodles', price: 209, veg: "no", variations: []
     - 'Schezwan Noodles - Egg (219) / Chicken (239)':
       Extract as 2 SEPARATE items:
       - Item 1: 'Egg Schezwan Noodles', price: 219, veg: "no", variations: []
       - Item 2: 'Chicken Schezwan Noodles', price: 239, veg: "no", variations: []
     - 'Fried Rice (Veg / Egg / Chicken / Prawn)':
       Extract as 4 SEPARATE items:
       - 'Veg Fried Rice' (veg: "yes")
       - 'Egg Fried Rice' (veg: "no")
       - 'Chicken Fried Rice' (veg: "no")
       - 'Prawn Fried Rice' (veg: "no")
     - 'Biryani (Chicken / Mutton)':
       Extract as 2 SEPARATE items: 'Chicken Biryani' and 'Mutton Biryani'.
     - 'Piri Piri Crunchies (Paneer / Chicken)':
       Extract as 2 SEPARATE items: 'Paneer Piri Piri Crunchies' (veg: "yes") and 'Chicken Piri Piri Crunchies' (veg: "no").
   - Variations are strictly restricted to:
     1. Portion sizes of the same dish (e.g. 1 Piece / 2 Piece, Half / Full, Small / Medium / Large, 6 Pcs / 12 Pcs).
     2. Cooking / flavor styles of the same base (e.g. 'Bhajji - Onion/Mirchi/Potato', 'Momos - Steamed / Fried / Tandoori').
     3. Add-ons and toppings (type="multi", e.g. Extra Cheese, Dips).

4. CONTEXT-AWARE VARIATION GROUP TITLE DETERMINATION (CRITICAL):
   You MUST analyze the dish, ingredients, and variation options to assign an accurate, human-understandable, and context-aware variation title (1 to 3 words in Title Case).
   - Carefully examine what the customer is choosing and let Gemini AI determine the most natural, specific customization title:
     * Cooking methods (e.g. 'Steamed', 'Fried', 'Tandoori', 'Kurkure', 'Grilled') -> name="Cooking Style"
     * Piece counts (e.g. '1 Piece', '2 Piece', '6 Pcs', '12 Pcs') -> name="Piece Count" or "Quantity"
     * Portions (e.g. 'Half', 'Full', 'Quarter', 'Plate') -> name="Portion Size"
     * Volumes / Measurements (e.g. 'Regular', 'Large', '250ml', '500ml', '1 Litre') -> name="Size"
     * Burger / Sandwich patties (e.g. 'Aloo Tikki', 'Crispy Veg', 'Paneer Patty') -> name="Choice of Patty"
     * Pizza Crusts (e.g. 'Thin Crust', 'Cheese Burst', 'Fresh Pan') -> name="Crust Choice"
     * Flavors / Varieties (e.g. 'Vanilla', 'Chocolate', 'Mango', 'Strawberry') -> name="Flavor"
     * Noodle / Pasta types (e.g. 'Hakka', 'Schezwan', 'Flat', 'Penne') -> name="Noodle Type" or "Pasta Type"
     * Sweetness / Ice levels (e.g. 'Less Sweet', 'Normal Sweet', 'No Sugar') -> name="Sweetness Level"
     * Spice levels (e.g. 'Mild', 'Medium', 'Spicy', 'Extra Hot') -> name="Spice Level"
     * Breads / Accompaniments (e.g. 'Roti', 'Naan', 'Paratha', 'Rice') -> name="Bread Choice"
     * Gravy vs Dry (e.g. 'Dry', 'Gravy', 'Semi-Gravy') -> name="Preparation"
     * Vegetables / Fillings / Dish varieties (e.g. Onion/Mirchi/Potato for Bhajji, Aloo/Gobi/Paneer for Paratha, Plain/Masala/Ghee Roast for Dosa) -> dynamically name as "Choice of <Dish Name>" (e.g. name="Choice of Bhajji", name="Choice of Paratha", name="Choice of Dosa", name="Choice of Sandwich")!
     * Add-ons / Extras (e.g. 'Extra Cheese', 'Mayo Dip') -> name="Add-ons" (type="multi")
   - STRICT RULE ON "Portion Size": ONLY use "Portion Size" or "Size" when options are physical portions/sizes (Half, Full, Quarter, Plate, Small, Medium, Large, 250ml). NEVER use "Portion Size" for vegetables, fillings, types, or flavors!
   - NEVER use generic placeholders like "Variation", "Group 1", or "Option".
   - CONSOLIDATE multiple lines/pieces of the same dish into a single menu item with delta pricing.
   Example for Idali (1 Piece = ₹48, 2 Piece = ₹78):
   "name": "Idali", "price": 48, "veg": "yes", "variations": [{{"name": "Piece Count", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "1 Piece", "optionPrice": "0"}}, {{"label": "2 Piece", "optionPrice": "30"}}]}}]
   Example for Chicken Tikka (6 Pcs = ₹180, 12 Pcs = ₹320):
   "name": "Chicken Tikka", "price": 180, "veg": "no", "variations": [{{"name": "Piece Count", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "6 Pcs", "optionPrice": "0"}}, {{"label": "12 Pcs", "optionPrice": "140"}}]}}]
   Example for Steamed / Fried Momos:
   "name": "Veg Momos", "price": 100, "veg": "yes", "variations": [{{"name": "Cooking Style", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Steamed", "optionPrice": "0"}}, {{"label": "Fried", "optionPrice": "20"}}]}}]
   Example for Veg Burger with Aloo Tikki / Crispy Paneer:
   "name": "Veg Burger", "price": 120, "veg": "yes", "variations": [{{"name": "Choice of Patty", "type": "single", "min": 1, "max": 1, "required": "on", "values": [{{"label": "Aloo Tikki", "optionPrice": "0"}}, {{"label": "Crispy Paneer", "optionPrice": "40"}}]}}]

5. SEPARATE ROWS OF THE SAME DISH FAMILY (SAME BASE / COOKING STYLE ONLY):
   - If a menu lists separate rows for vegetable varieties or cooking styles of the same dish:
     (e.g., 'Onion Bhajji', 'Potato Bhajji', 'Mirchi Bhajji' or 'Steamed Momos', 'Fried Momos', 'Tandoori Momos'):
     Consolidate them into a single menu item with variation choices using delta pricing.
   - CRITICAL RESTRICTION: NEVER consolidate different proteins/meats/eggs (e.g. 'Egg Hakka Noodles' and 'Chicken Hakka Noodles', or 'Egg Rice' and 'Chicken Rice', or 'Chicken Biryani' and 'Mutton Biryani')! These MUST ALWAYS remain separate individual items!

6. ADD-ONS & EXTRAS EMBEDDED IN DESCRIPTIONS (CRITICAL):
   If ANY item mentions add-ons, extras, dips, toppings, or options in its description or title:
   (e.g., 'Cheesy Fries loaded with golden, cheesy melty goodness. ADD ON PIRI PIRI +20', 'Loaded Nachos. Add-ons: Jalapeno +15, Sour Cream +25', 'Chicken Burger. Extras: Extra Cheese @ 30 / Bacon +50'):
   - Clean Description: Strip out the raw add-on text from the dish description so only the clean culinary description remains (e.g. 'Cheesy fries loaded with golden, cheesy melty goodness.').
   - Base Item Price: Keep the dish price as listed (e.g. 179 for Cheesy Fries). Do NOT alter the main item base price for add-ons!
   - Variations Group: Create an 'Add-ons' group with:
     name="Add-ons", type="multi", required="off", min="0", max=str(count_of_addons)
   - Each add-on option has its additional price as optionPrice (e.g. optionPrice: "20").

7. MANDATORY SINGLE-TYPE VS OPTIONAL MULTI-TYPE VARIATIONS:
   - Single-type Variations (Portion sizes, piece counts, flavors where customer MUST choose exactly one):
     type="single", required="on", min="1", max="1". Main item price is the lowest option price (base option is optionPrice: "0", other options are extra delta differences).
   - Multi-type Variations (Add-ons, extras, toppings where customer can choose none, one, or multiple):
     type="multi", required="off", min="0", max=str(len(values)). Main item price remains the base dish price, and each option is priced as its extra add-on amount.

### GENERAL EXTRACTION RULES:
1. Item Name: Extract the clean common title of the food item. Do NOT include price inside the name.
2. Description: Extract the description or ingredients listed under the dish. If none, leave empty "". Strip any add-on text into the Add-on variation group!
3. Category Assignment:
   - Identify which category from the taxonomy above best fits each dish.
   - Provide the EXACT matching 'category_id' (e.g., '76', '3225') and 'category_name'.
   - If a dish doesn't have an exact match, choose the closest logical category (e.g. Chicken Shawarma -> Shawarma ID 3225, Butter Naan -> Roti, Paneer Tikka -> Paneer or Starters).
4. Veg / Non-Veg Classification:
   - Strictly set 'veg' to 'yes' if the item is vegetarian (vegetables, paneer, lentils, dairy, cheese, wheat, rice, fruits).
   - Strictly set 'veg' to 'no' if the item contains meat, chicken, mutton, egg, fish, seafood, or non-veg stock.
   - An item MUST NEVER mix Veg and Non-Veg variations. If a dish lists both, extract them as separate food items!
5. If an item has NO variations or only 1 fixed portion (e.g. 'Mangalore Bun', 'Masala Dosa'), set variations to empty list [].

Format strictly according to the requested JSON schema.
"""
                parser = IncrementalJsonArrayParser(array_key="items")
                for model_name in candidate_models:
                    try:
                        stream = await client.aio.models.generate_content_stream(
                            model=model_name,
                            contents=[types.Part.from_bytes(data=file_bytes, mime_type=mime_type), prompt],
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                response_schema=MenuExtractionContainer
                            )
                        )
                        async for chunk in stream:
                            if chunk.text:
                                parsed_items = parser.feed(chunk.text)
                                for raw_it in parsed_items:
                                    sub_items = process_single_extracted_item(raw_it)
                                    for it in sub_items:
                                        all_streamed_items.append(it)
                                        yield f"data: {json.dumps({'type': 'item', 'item': it, 'count': len(all_streamed_items)})}\n\n"
                        break
                    except Exception as stream_err:
                        print(f"Multimodal stream error on {model_name}: {stream_err}")
                        continue

            yield f"data: {json.dumps({'type': 'done', 'total': len(all_streamed_items)})}\n\n"

        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            if saved_path.exists():
                try:
                    saved_path.unlink()
                except Exception:
                    pass

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

# =====================================================================
# EXCEL GENERATOR (FULL 22 COLUMNS MATCHING menu_format.xlsx)
# =====================================================================

def _resolve_category_name(item: Dict[str, Any], cat_id: str) -> str:
    """Resolves category name from item payload or taxonomy ID."""
    cat_name = str(item.get("category_name") or "").strip()
    if cat_name and cat_name.lower() != "general":
        return cat_name
    if cat_id:
        for name, cid in category_service.categories.items():
            if str(cid) == str(cat_id):
                return name
    return cat_name or "General"

def _build_staging_13col_row(
    item: Dict[str, Any],
    payload: GenerateSheetPayload,
    cat_id: str,
    price_val: float,
    norm_vars: list
) -> list:
    """Builds a 13-column row matching actual_menu_upload_staging.xlsx."""
    item_name = str(item.get("name") or "").strip()
    cat_name = _resolve_category_name(item, cat_id)
    is_veg = str(item.get("veg", "yes")).lower() in ["yes", "true", "1", "veg"]
    food_type = "Veg" if is_veg else "Non Veg"

    variations_val = json.dumps(norm_vars, ensure_ascii=False) if norm_vars else None

    raw_discount = item.get("discount") if item.get("discount") is not None else (payload.global_discount or 0.0)
    discount_val = raw_discount if (raw_discount is not None and float(raw_discount) > 0) else None
    discount_type = item.get("discount_type") or payload.global_discount_type or "percent"

    time_starts = item.get("available_time_starts") or payload.global_available_time_starts or "08:00:00"
    time_ends = item.get("available_time_ends") or payload.global_available_time_ends or "23:55:00"

    return [
        _safe_excel_cell(item_name),       # 1. Item Name
        _safe_excel_cell(item.get("description")) or None,   # 2. Description
        _safe_excel_cell(cat_name),        # 3. Category Name
        price_val,                         # 4. Price
        food_type,                         # 5. Food Type ("Veg" or "Non Veg")
        variations_val,                    # 6. Available Variations (JSON or empty)
        None,                              # 7. Available Addons
        discount_val,                      # 8. Discount (None when 0)
        discount_type,                     # 9. Discount Type
        time_starts,                       # 10. Available From
        time_ends,                         # 11. Available Till
        None,                              # 12. Tags
        "Active"                           # 13. Status
    ]

def _build_production_21col_row(
    idx: int,
    item: Dict[str, Any],
    payload: GenerateSheetPayload,
    cat_id: str,
    price_val: float,
    norm_vars: list
) -> list:
    """Builds a 21-column row matching actual_menu_format.xlsx strictly."""
    base_id = 10001
    item_id = item.get("id") or (base_id + idx)
    item_name = str(item.get("name") or "").strip()
    variations_json = json.dumps(norm_vars, ensure_ascii=False) if norm_vars else "[]"
    veg_str = "yes" if str(item.get("veg", "yes")).lower() in ["yes", "true", "1", "veg"] else "no"

    store_id = item.get("store_id") or payload.global_store_id or 95
    module_id = item.get("module_id") or payload.global_module_id or 3
    discount = item.get("discount") if item.get("discount") is not None else (payload.global_discount or 0.0)
    discount_type = item.get("discount_type") or payload.global_discount_type or "percent"
    time_starts = item.get("available_time_starts") or payload.global_available_time_starts or "08:00:00"
    time_ends = item.get("available_time_ends") or payload.global_available_time_ends or "23:55:00"

    return [
        item_id,                           # 1. Id
        _safe_excel_cell(item_name),       # 2. Name
        _safe_excel_cell(item.get("description") or ""),     # 3. Description
        None,                              # 4. Image (empty cell)
        cat_id or "0",                     # 5. CategoryId (mapped to Turtu ID)
        0,                                 # 6. SubCategoryId (strictly 0)
        None,                              # 7. UnitId (strictly empty cell)
        0,                                 # 8. Stock (strictly 0)
        price_val,                         # 9. Price (as per menu)
        discount,                          # 10. Discount
        discount_type,                     # 11. DiscountType
        time_starts,                       # 12. AvailableTimeStarts
        time_ends,                         # 13. AvailableTimeEnds
        variations_json,                   # 14. Variations (exact JSON format)
        "[]",                              # 15. AddOns (strictly "[]")
        "[]",                              # 16. Attributes (strictly "[]")
        store_id,                          # 17. StoreId
        module_id,                         # 18. ModuleId
        "active",                          # 19. Status
        veg_str,                           # 20. Veg ("yes" or "no")
        item.get("recommended") or "no"    # 21. Recommended ("no")
    ]

@router.post("/generate-sheet")
async def generate_sheet_from_items(payload: GenerateSheetPayload):
    """
    Populates extracted items into the selected export spreadsheet schema:
    - 'staging_13col' (default): 13-column actual_menu_upload_staging.xlsx
    - 'production_21col': 21-column actual_menu_format.xlsx
    """
    fmt = _resolve_export_format(payload.export_format, payload.template_filename)
    format_id = fmt["id"]

    target_template = settings.REFERENCE_DIR / fmt["filename"]
    if not target_template.exists():
        root_fallback = settings.BASE_DIR / fmt["filename"]
        if root_fallback.exists():
            target_template = root_fallback

    session_id = uuid.uuid4().hex[:8]
    output_filename = fmt["output_filename"]
    disk_filename = f"{session_id}_{output_filename}"
    output_path = settings.UPLOAD_DIR / disk_filename

    if target_template and target_template.exists():
        wb = openpyxl.load_workbook(target_template)
        ws = wb.active

        # Clear existing sample rows and trailing blank rows below row 1
        if ws.max_row > 1:
            ws.delete_rows(2, ws.max_row - 1)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = fmt["sheet_name"]
        ws.append(fmt["headers"])

    # Pre-process: Split any items with mixed veg and non-veg variations into distinct items
    raw_item_dicts = []
    for item in payload.items:
        it_dict = item.model_dump() if hasattr(item, "model_dump") else dict(item)
        if isinstance(it_dict.get("variations"), str) and it_dict["variations"].strip().startswith("["):
            try:
                it_dict["variations"] = json.loads(it_dict["variations"])
            except Exception:
                pass
        it_dict = process_item_addons(it_dict)
        raw_item_dicts.append(it_dict)

    expanded_items = split_mixed_dietary_items(raw_item_dicts)

    for idx, item in enumerate(expanded_items):
        cat_id = str(item.get("category_id") or "").strip()
        item_name = str(item.get("name") or "").strip()
        if not cat_id and item_name:
            matched_id, _ = category_service.find_match(item_name)
            if matched_id:
                cat_id = matched_id

        raw_vars = item.get("variations") or []
        if isinstance(raw_vars, str) and raw_vars.strip().startswith("["):
            try:
                raw_vars = json.loads(raw_vars)
            except Exception:
                raw_vars = []

        normalized_item_data = normalize_variation_deltas({
            "name": item_name,
            "price": float(item.get("price", 0.0) or 0.0),
            "variations": raw_vars
        })

        price_val = float(normalized_item_data.get("price", item.get("price", 0.0) or 0.0))
        norm_vars = normalized_item_data.get("variations", [])

        if format_id == "production_21col":
            row_data = _build_production_21col_row(idx, item, payload, cat_id, price_val, norm_vars)
        else:
            row_data = _build_staging_13col_row(item, payload, cat_id, price_val, norm_vars)

        ws.append(row_data)

    wb.save(output_path)

    def cleanup_exported_file(path_to_delete: Path):
        try:
            if path_to_delete.exists():
                path_to_delete.unlink()
        except Exception:
            pass

    return FileResponse(
        path=output_path,
        filename=output_filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        background=BackgroundTask(cleanup_exported_file, output_path)
    )

# =====================================================================
# DEDICATED AI DESCRIPTION GENERATION ENDPOINT (PHASE 2)
# =====================================================================

@router.post("/generate-descriptions")
async def generate_descriptions(payload: GenerateDescriptionsPayload):
    """
    Step 2 in two-phase description workflow:
    Accepts extracted items missing descriptions and calls Gemini text-generation model
    to create 10-15 word mouth-watering, culinarily accurate descriptions tailored to each dish.
    Guaranteed strictly between 10 and 15 words via enforce_word_count.
    """
    raw_key = None
    key_id = None
    key_label = None
    if payload.api_key and payload.api_key.strip():
        raw_key = payload.api_key.strip()
        key_id = "user_override"
        key_label = "User Provided API Key"
    else:
        raw_key, key_id, key_label = key_manager.get_next_key()

    if not raw_key:
        raise HTTPException(
            status_code=400,
            detail="No active Gemini API Key detected. Please configure a key in the Key Pool Manager or enter your API key."
        )

    items_to_process = [it for it in payload.items if not (it.description or "").strip()]
    if not items_to_process:
        return {
            "status": "success",
            "message": "All items already have descriptions.",
            "descriptions": []
        }

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=raw_key)

        candidate_models = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash",
            "gemini-3.6-flash",
            "gemini-flash-latest",
            "gemini-3.7-flash",
            "gemini-3.8-flash"
        ]

        batch_size = 20
        batches = [items_to_process[i:i + batch_size] for i in range(0, len(items_to_process), batch_size)]
        sanitized_results = []

        for batch in batches:
            dishes_input = [
                {
                    "index": it.index,
                    "name": it.name,
                    "category": it.category_name or "General",
                    "dietary": "Vegetarian" if str(it.veg).lower() in ["yes", "true", "1", "veg"] else "Non-Vegetarian"
                }
                for it in batch
            ]

            prompt = f"""You are a world-class restaurant culinary menu copywriter.
For each of the following dishes, write an appetizing, accurate culinary description tailored specifically to that dish's cuisine, taste, ingredients, and preparation style.

ITEMS TO DESCRIBE:
{json.dumps(dishes_input, indent=2)}

CRITICAL RULES:
1. Every description MUST be strictly between 10 and 15 words in length.
2. Accurately describe the ingredients, texture, flavor profile, and preparation style appropriate for that exact dish:
   - Desserts/Ice Creams/Shakes: cool, sweet, rich, creamy, decadent.
   - Salads/Fresh Items: crisp, garden-fresh, tossed, vibrant.
   - Wok/Chinese/Noodles/Fried Rice: wok-tossed, aromatic, crisp veggies, savory Asian sauces.
   - Biryani/Pulao: fragrant basmati rice, layered, caramelized onions, slow-cooked royal spices.
   - Tandoori/Breads/Pizza: clay-oven baked, warm, flaky, melted cheese, traditional seasonings.
   - Curries/Gravies: rich, velvety simmered sauce, authentic spices, tender meats or cottage cheese.
3. NEVER mention prices, currency symbols, or dietary tags in the description text.
4. Format output strictly according to the requested JSON schema.
"""

            def _call_gemini_batch():
                for model_name in candidate_models:
                    for attempt in range(2):
                        try:
                            response = client.models.generate_content(
                                model=model_name,
                                contents=prompt,
                                config=types.GenerateContentConfig(
                                    response_mime_type="application/json",
                                    response_schema=DescriptionsContainer
                                )
                            )
                            if response.text:
                                parsed = json.loads(response.text)
                                return parsed.get("descriptions", [])
                        except Exception as model_err:
                            err_str = str(model_err)
                            if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                                if key_id != "user_override":
                                    key_manager.mark_rate_limited(key_id, cooldown_seconds=60)
                                break
                            if "503" in err_str or "UNAVAILABLE" in err_str or "high demand" in err_str:
                                time.sleep(0.5)
                                continue
                            break
                return None

            raw_batch_results = await asyncio.to_thread(_call_gemini_batch)
            if raw_batch_results:
                for res in raw_batch_results:
                    idx = res.get("index")
                    raw_desc = res.get("description", "")
                    final_desc = enforce_word_count(raw_desc, min_words=10, max_words=15)
                    sanitized_results.append({
                        "index": idx,
                        "description": final_desc
                    })

        if not sanitized_results:
            raise HTTPException(status_code=503, detail="Gemini AI is temporarily busy. Please try again.")

        return {
            "status": "success",
            "count": len(sanitized_results),
            "descriptions": sanitized_results
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Description generation failed: {str(e)}")

@router.post("/generate-descriptions-stream")
async def generate_descriptions_stream(payload: GenerateDescriptionsPayload):
    """
    Live streaming culinary description generator using Server-Sent Events (SSE).
    Generates 10-15 word descriptions and streams them dish-by-dish in real-time.
    Supports user custom API key and batched streaming for maximum speed and responsiveness.
    """
    raw_key = None
    key_id = None
    key_label = None
    if payload.api_key and payload.api_key.strip():
        raw_key = payload.api_key.strip()
        key_id = "user_override"
        key_label = "User Provided API Key"
    else:
        raw_key, key_id, key_label = key_manager.get_next_key()

    if not raw_key:
        raise HTTPException(
            status_code=400,
            detail="No active Gemini API Key detected. Please configure a key in the Key Pool Manager or enter your API key."
        )

    items_to_process = [it for it in payload.items if not (it.description or "").strip()]

    async def sse_desc_generator():
        try:
            if not items_to_process:
                yield f"data: {json.dumps({'type': 'done', 'total': 0, 'message': 'All items already have descriptions.'})}\n\n"
                return

            yield f"data: {json.dumps({'type': 'start', 'total': len(items_to_process)})}\n\n"

            from google import genai
            from google.genai import types

            client = genai.Client(api_key=raw_key)

            candidate_models = [
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash",
                "gemini-3.6-flash",
                "gemini-flash-latest",
                "gemini-3.7-flash",
                "gemini-3.8-flash"
            ]

            completed_count = 0
            batch_size = 15
            batches = [items_to_process[i:i + batch_size] for i in range(0, len(items_to_process), batch_size)]

            for batch in batches:
                dishes_input = [
                    {
                        "index": it.index,
                        "name": it.name,
                        "category": it.category_name or "General",
                        "dietary": "Vegetarian" if str(it.veg).lower() in ["yes", "true", "1", "veg"] else "Non-Vegetarian"
                    }
                    for it in batch
                ]

                prompt = f"""You are a world-class restaurant culinary menu copywriter.
For each of the following dishes, write an appetizing, accurate culinary description tailored specifically to that dish's cuisine, taste, ingredients, and preparation style.

ITEMS TO DESCRIBE:
{json.dumps(dishes_input, indent=2)}

CRITICAL RULES:
1. Every description MUST be strictly between 10 and 15 words in length.
2. Accurately describe the ingredients, texture, flavor profile, and preparation style appropriate for that exact dish:
   - Desserts/Ice Creams/Shakes: cool, sweet, rich, creamy, decadent.
   - Salads/Fresh Items: crisp, garden-fresh, tossed, vibrant.
   - Wok/Chinese/Noodles/Fried Rice: wok-tossed, aromatic, crisp veggies, savory Asian sauces.
   - Biryani/Pulao: fragrant basmati rice, layered, caramelized onions, slow-cooked royal spices.
   - Tandoori/Breads/Pizza: clay-oven baked, warm, flaky, melted cheese, traditional seasonings.
   - Curries/Gravies: rich, velvety simmered sauce, authentic spices, tender meats or cottage cheese.
3. NEVER mention prices, currency symbols, or dietary tags in the description text.
4. Format output strictly according to the requested JSON schema.
"""

                batch_success = False
                last_err = None

                for model_name in candidate_models:
                    parser = IncrementalJsonArrayParser(array_key="descriptions")
                    try:
                        stream = await client.aio.models.generate_content_stream(
                            model=model_name,
                            contents=prompt,
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                response_schema=DescriptionsContainer
                            )
                        )
                        async for chunk in stream:
                            if chunk.text:
                                parsed_objs = parser.feed(chunk.text)
                                for obj in parsed_objs:
                                    idx = obj.get("index")
                                    raw_desc = obj.get("description", "")
                                    if idx is not None and raw_desc:
                                        clean_desc = enforce_word_count(raw_desc, min_words=10, max_words=15)
                                        completed_count += 1
                                        yield f"data: {json.dumps({'type': 'description', 'index': idx, 'description': clean_desc, 'completed': completed_count, 'total': len(items_to_process)})}\n\n"
                        batch_success = True
                        break
                    except Exception as e:
                        last_err = e
                        print(f"Description stream error on {model_name}: {e}")
                        continue

                if not batch_success:
                    print(f"Batch failed across all models: {last_err}")
                    yield f"data: {json.dumps({'type': 'error', 'message': f'AI generation error: {str(last_err)}'})}\n\n"

            yield f"data: {json.dumps({'type': 'done', 'total': completed_count})}\n\n"

        except Exception as e:
            print(f"SSE desc generator fatal error: {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': f'Error generating descriptions: {str(e)}'})}\n\n"

    return StreamingResponse(
        sse_desc_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )
