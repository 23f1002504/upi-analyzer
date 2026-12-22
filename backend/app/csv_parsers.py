import io, re, codecs, csv as _csv
from typing import List, Optional, Tuple
from fastapi import HTTPException
from datetime import datetime
import numpy as np
import pandas as pd
from .pdf_parser import UPIPDFParser

_parser = UPIPDFParser()

def _s(x):
    return str(x).strip() if (x is not None and str(x).strip() not in ('nan', 'None', '')) else ''

def _parse_supermoney_df(df):
    results = []
    for _, row in df.iterrows():
        v = list(row)
        while len(v) < 8: v.append(None)
        merchant = (_s(v[0]) + (' ' + _s(v[1]) if _s(v[1]) else '')).strip()
        if not merchant: continue
        try: amount = float(str(v[4]).replace(',','').replace('+',''))
        except: continue
        d5,d6,d7 = _s(v[5]),_s(v[6]),_s(v[7])
        date_raw = f"{d5} {d6}" if re.match(r'^\d{4}$', d6) else d5
        status   = d7 if re.match(r'^\d{4}$', d6) else (d6 if d6 else d7)
        date_obj = _parser._parse_date(date_raw)
        if not date_obj: continue
        results.append({
            'date': date_obj.isoformat(), 'time': '00:00', 'amount': abs(amount),
            'transaction_type': 'sent' if amount < 0 else 'received',
            'merchant': merchant[:100], 'note': status, 'cashback': 0.0,
            'category': _parser._categorize_merchant(merchant),
        })
    return results


def _parse_gpay_csv(content: bytes) -> list[dict]:
    """
    GPay CSV format:
      col0: date ("02 Dec, 2025") or time or blank
      col1: description ("Paid to X" / "Received from X" / UPI ID / bank)
      col3 or col4: amount (₹2)
    Header rows at top are skipped automatically.
    """
    import csv as _csv, io as _io
    results = []

    def _pd(s):
        s = re.sub(r'[",]', '', s).strip()
        mm = {'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,
              'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}
        m = re.match(r'(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})$', s)
        if not m: return None
        month = mm.get(m.group(2).lower()[:3])
        if not month: return None
        try: return datetime(int(m.group(3)), month, int(m.group(1)))
        except: return None

    def _amt(s):
        s = re.sub(r'[₹,\'\s]', '', str(s))
        try: return float(s)
        except: return None

    lines = content.decode('utf-8', errors='ignore').splitlines()
    i = 0
    while i < len(lines):
        try:
            row = next(_csv.reader([lines[i]]))
        except:
            row = lines[i].split(',')
        row = [c.strip() for c in row]
        while len(row) < 5: row.append('')

        date_obj = _pd(row[0])
        if date_obj:
            desc = row[1].strip()
            if any(x in desc.lower() for x in ['date', 'transaction detail', 'upi transaction']):
                i += 1; continue

            amount_raw = row[3] if row[3] else row[4]
            amount = _amt(amount_raw)

            txn_type = 'sent'
            merchant = desc
            if re.match(r'paid to', desc, re.I):
                txn_type = 'sent'
                merchant = re.sub(r'^paid to\s+', '', desc, flags=re.I).strip()
            elif re.match(r'received from', desc, re.I):
                txn_type = 'received'
                merchant = re.sub(r'^received from\s+', '', desc, flags=re.I).strip()

            # peek next line for time
            time_str = '00:00'
            if i + 1 < len(lines):
                next_row = lines[i+1].split(',')
                t = next_row[0].strip()
                if re.match(r'\d{1,2}:\d{2}\s*(AM|PM)', t, re.I):
                    time_str = t

            if amount and merchant:
                results.append({
                    'date': date_obj.isoformat(), 'time': time_str,
                    'amount': abs(amount),
                    'transaction_type': txn_type,
                    'merchant': merchant[:100], 'note': 'SUCCESS',
                    'cashback': 0.0,
                    'category': _parser._categorize_merchant(merchant),
                })
        i += 1
    return results


def _parse_phonepay_csv(content: bytes) -> list[dict]:
    """
    PhonePe CSV/TSV:
      Tab or comma separated
      Headers: Date, Time, Transaction Details, Transaction ID, UTR, Transaction Type, Credit/debit instrument, Amount
      Date format: "Jun 15, 2026"
      Transaction Type: CREDIT / DEBIT
    """
    import csv as _csv
    lines = content.decode('utf-8', errors='ignore').splitlines()
    results = []
    header_found = False
    month_map = {'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,
                 'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}

    def _pd(s):
        s = re.sub(r'[",]', '', str(s)).strip()
        m = re.match(r'([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})', s)
        if not m: return None
        month = month_map.get(m.group(1).lower()[:3])
        if not month: return None
        try: return datetime(int(m.group(3)), month, int(m.group(2)))
        except: return None

    for raw_line in lines:
        # Try tab first, then csv
        if '\t' in raw_line:
            cols = [c.strip() for c in raw_line.split('\t')]
        else:
            try: cols = [c.strip().strip('"') for c in next(_csv.reader([raw_line]))]
            except: cols = [c.strip() for c in raw_line.split(',')]

        if not cols or not cols[0]: continue

        # Detect header row
        if cols[0].strip().lower() == 'date':
            header_found = True
            continue
        if not header_found: continue
        if len(cols) < 6: continue

        date_obj = _pd(cols[0])
        if not date_obj: continue

        time_str     = cols[1].strip() if len(cols) > 1 else '00:00'
        desc         = cols[2].strip() if len(cols) > 2 else ''
        txn_type_raw = cols[5].strip() if len(cols) > 5 else ''
        # Amount is last non-empty column (col 7, sometimes col 3)
        amount_raw = ''
        for i in [7, 6, 3]:
            if len(cols) > i and cols[i].strip():
                amount_raw = cols[i].strip()
                break

        # Skip header-like rows
        if desc.lower() in ['transaction details', 'date', '']: continue
        if 'upi transaction' in desc.lower(): continue

        try: amount = float(re.sub(r'[₹,\s]', '', amount_raw))
        except: continue
        if amount <= 0: continue

        txn_type = 'received' if 'credit' in txn_type_raw.lower() else 'sent'
        merchant = desc
        for prefix in ['received from ', 'paid to ', 'sent to ', 'payment to ', 'transferred to ', 'refund from ']:
            if desc.lower().startswith(prefix):
                merchant = desc[len(prefix):].strip()
                break

        if not merchant or merchant.lower() == 'nan': continue

        results.append({
            'date': date_obj.isoformat(), 'time': time_str,
            'amount': amount, 'transaction_type': txn_type,
            'merchant': merchant[:100], 'note': 'SUCCESS',
            'cashback': 0.0, 'category': _parser._categorize_merchant(merchant),
        })
    return results




def _parse_generic(content: bytes) -> list:
    rows = []
    for skip in (0, 1, 2):
        try:
            df = pd.read_csv(io.BytesIO(content), skiprows=skip)
            df.columns = [str(c).strip().lower() for c in df.columns]
            df = df.replace({np.nan: None})
            nc = next((c for c in df.columns if any(x in c for x in ('name', 'merchant', 'description'))), None)
            ac = next((c for c in df.columns if 'amount' in c or 'amt' in c), None)
            dc = next((c for c in df.columns if 'date' in c), None)
            sc = next((c for c in df.columns if 'status' in c), None)
            if not all([nc, ac, dc]):
                continue
            for _, row in df.iterrows():
                try:
                    m = str(row[nc]).strip()
                    a = float(str(row[ac]).replace(',', '').replace('+', ''))
                    d = _parser._parse_date(str(row[dc]))
                    if not m or not d or m == 'nan':
                        continue
                    rows.append({'date': d.isoformat(), 'time': '00:00', 'amount': abs(a),
                                 'transaction_type': 'sent' if a < 0 else 'received',
                                 'merchant': m[:100], 'note': str(row[sc]) if sc else '',
                                 'cashback': 0.0, 'category': _parser._categorize_merchant(m)})
                except Exception:
                    continue
            if rows:
                break
        except Exception:
            continue
    return rows


# ═══════════════════════════════════════════════════════════════════════════════
#  Robust loader: any encoding, any delimiter, header-driven columns
# ═══════════════════════════════════════════════════════════════════════════════
_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_PRE_SENT = r"(?:paid to|sent to|payment to|transferred to|transfer to|money sent to|paid for|purchase at|upi to)"
_PRE_RECV = r"(?:received from|refund from|money received from|credited by|transfer from|cashback from|upi from)"
_DELIMS = {",": "comma", "\t": "tab", ";": "semicolon", "|": "pipe"}


def _decode(b: bytes) -> Tuple[str, str]:
    """bytes -> (text, encoding). Handles UTF-8 / BOM, UTF-16 (Excel 'Unicode Text') and Windows-1252."""
    enc = None
    if b[:3] == codecs.BOM_UTF8:
        enc = "utf-8-sig"
    elif b[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        enc = "utf-16"
    elif b[:400].count(b"\x00") > 20:
        enc = "utf-16-le" if b[1:2] == b"\x00" else "utf-16-be"
    text, used = None, "latin-1"
    for e in ([enc] if enc else []) + ["utf-8", "cp1252", "latin-1"]:
        try:
            text, used = b.decode(e), e
            break
        except Exception:
            continue
    if text is None:
        text = b.decode("latin-1", errors="ignore")
    text = text.replace("\ufeff", "").replace("\x00", "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    return text, used


def _delimiter(text: str) -> str:
    """Pick the delimiter that gives the most consistent number of columns."""
    lines = [l for l in text.split("\n") if l.strip()][:80]
    best, best_score = ",", 0.0
    for d in _DELIMS:
        counts = [len(r) for r in _csv.reader(lines, delimiter=d)]
        if not counts:
            continue
        m = max(set(counts), key=counts.count)
        if m < 3:
            continue
        score = (counts.count(m) / len(counts)) * min(m, 12)
        if score > best_score:
            best, best_score = d, score
    return best


def _grid(text: str, delim: str) -> List[List[str]]:
    out = []
    for r in _csv.reader(io.StringIO(text), delimiter=delim):
        r = [c.strip() for c in r]
        if any(r):
            out.append(r)
    return out


def _load_rows(content: bytes):
    """-> (rows, encoding, delimiter_name, text). Also accepts real .xlsx files."""
    if content[:4] == b"PK\x03\x04":
        try:
            df = pd.read_excel(io.BytesIO(content), header=None, dtype=str)
            rows = [[("" if pd.isna(x) else str(x).strip()) for x in r] for r in df.values.tolist()]
            rows = [r for r in rows if any(r)]
        except Exception as e:
            raise HTTPException(400, f"This looks like an Excel file but could not be read ({type(e).__name__}). Save it as CSV and try again.")
        return rows, "xlsx", "sheet", "\n".join("\t".join(r) for r in rows)
    text, enc = _decode(content)
    d = _delimiter(text)
    return _grid(text, d), enc, _DELIMS[d], text


def _date(s: str):
    """-> (datetime|None, time_string|None). Numeric dates are read day-first (Indian apps)."""
    s = re.sub(r"\s+", " ", (s or "").strip().strip('"'))
    if not s:
        return None, None
    s = re.sub(r"^(\d{4}-\d{2}-\d{2})T", r"\1 ", s)
    t = None
    tm = re.search(r"\b(\d{1,2}:\d{2})(?::\d{2})?\s*([AaPp][Mm])?", s)
    if tm:
        t = tm.group(1) + (" " + tm.group(2).upper() if tm.group(2) else "")
        s = (s[:tm.start()] + " " + s[tm.end():])
    s = re.sub(r"\s+", " ", s).strip(" ,")
    try:
        m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
        if m:
            return datetime(int(m[1]), int(m[2]), int(m[3])), t
        m = re.match(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})$", s)
        if m:
            y = int(m[3]); y += 2000 if y < 100 else 0
            return datetime(y, int(m[2]), int(m[1])), t
        m = re.match(r"^(\d{1,2})[ \-]+([A-Za-z]{3,9})\.?,?[ \-]*(\d{2,4})$", s)
        if m and m[2][:3].lower() in _MON:
            y = int(m[3]); y += 2000 if y < 100 else 0
            return datetime(y, _MON[m[2][:3].lower()], int(m[1])), t
        m = re.match(r"^([A-Za-z]{3,9})\.? (\d{1,2}),? (\d{4})$", s)
        if m and m[1][:3].lower() in _MON:
            return datetime(int(m[3]), _MON[m[1][:3].lower()], int(m[2])), t
    except ValueError:
        pass
    return None, None


_AMT = re.compile(r"^\(?\s*([+\-−–]?)\s*(?:₹|rs\.?|inr)?\s*([+\-−–]?)\s*(\d[\d,]*(?:\.\d+)?)\s*\)?\s*(dr|cr)?\.?$", re.I)


def _amount(s: str):
    """-> (value, sign) with sign -1 outgoing / +1 incoming / 0 unknown, or None if the text is not an amount."""
    s = (s or "").strip()
    m = _AMT.match(s)
    if not m:
        return None
    num = m.group(3)
    if "." not in num and "," not in num and len(num) >= 9:      # a reference number, not money
        return None
    ch = m.group(1) or m.group(2)
    sign = -1 if (ch in ("-", "−", "–") or s.startswith("(")) else (1 if ch == "+" else 0)
    tag = (m.group(4) or "").lower()
    if tag == "dr": sign = -1
    elif tag == "cr": sign = 1
    return float(num.replace(",", "")), sign


def _fix_split_date(r: List[str]) -> List[str]:
    """'Jun 15, 2026' saved without quotes becomes two cells ('Jun 15', '2026'): glue them back."""
    for j in range(min(len(r) - 1, 5)):
        if re.fullmatch(r"[A-Za-z]{3,9} \d{1,2}", r[j]) and re.fullmatch(r"\d{4}", r[j + 1]):
            return r[:j] + [r[j] + ", " + r[j + 1]] + r[j + 2:]
        if re.fullmatch(r"\d{1,2} [A-Za-z]{3,9}", r[j]) and re.fullmatch(r"\d{4}", r[j + 1]):
            return r[:j] + [r[j] + " " + r[j + 1]] + r[j + 2:]
    return r


def _find_header(rows: List[List[str]]) -> Optional[int]:
    for i, r in enumerate(rows[:80]):
        low = [c.lower() for c in r]
        if (sum(1 for c in r if c) >= 3
                and any(re.search(r"\bdate\b|\bdated\b|timestamp", c) for c in low)
                and any(re.search(r"amount|\bamt\b|debit|credit|withdraw|deposit|paid (in|out)", c) for c in low)):
            return i
    return None


def _map_cols(header: List[str]) -> dict:
    cols = {}
    for j, h in enumerate(header):
        l = h.lower().strip()
        if not l or "instrument" in l or "balance" in l:
            continue
        if "date" in l and "date" not in cols:                       cols["date"] = j
        elif l in ("time", "txn time", "transaction time"):          cols["time"] = j
        elif re.search(r"^(transaction |txn )?type$|dr\s*/\s*cr|cr\s*/\s*dr", l): cols["type"] = j
        elif re.search(r"detail|descri|narrat|merchant|payee|particular|remark|beneficiar|\bname\b", l) and "desc" not in cols: cols["desc"] = j
        elif re.search(r"debit|withdraw|paid out|money out", l):     cols["debit"] = j
        elif re.search(r"credit|deposit|paid in|money in", l):       cols["credit"] = j
        elif re.search(r"amount|\bamt\b", l):                        cols["amount"] = j
        elif "status" in l:                                          cols["status"] = j
    return cols


def _direction(type_cell: str, sign: int, desc: str) -> str:
    t = (type_cell or "").lower()
    if re.search(r"credit|\bcr\b|received|deposit|incoming", t): return "received"
    if re.search(r"debit|\bdr\b|paid|withdraw|sent|outgoing", t): return "sent"
    if sign == 1: return "received"
    if sign == -1: return "sent"
    d = (desc or "").lower()
    if re.match(_PRE_RECV, d) or re.match(r"^(credited|refund|cashback|salary|received)", d): return "received"
    return "sent"


def _by_header(rows: List[List[str]]):
    """Header-driven parser. Works from the column NAMES, so column order and extra columns do not matter."""
    h = _find_header(rows)
    if h is None:
        return [], None
    cols = _map_cols(rows[h])
    if "date" not in cols or not ({"amount", "debit", "credit"} & set(cols)):
        return [], h
    out = []
    for r in rows[h + 1:]:
        r = _fix_split_date(r)
        if cols["date"] >= len(r):
            continue
        d, tm = _date(r[cols["date"]])
        if not d:
            continue
        cell = lambda k: (r[cols[k]] if k in cols and cols[k] < len(r) else "")
        desc = cell("desc")
        val = sign = None
        if "debit" in cols or "credit" in cols:
            dv, cv = _amount(cell("debit")), _amount(cell("credit"))
            if dv and dv[0] > 0: val, sign = dv[0], -1
            elif cv and cv[0] > 0: val, sign = cv[0], 1
        if val is None:
            a = _amount(cell("amount")) if "amount" in cols else None
            if a is None:                      # column shifted (e.g. Google Pay): use the right-most money-looking cell
                for c in reversed(r):
                    if re.search(r"[₹.,+\-−–]|rs|inr", c, re.I):
                        a = _amount(c)
                        if a: break
            if a: val, sign = a
        if not val:
            continue
        merchant = re.sub(rf"^(?:{_PRE_SENT}|{_PRE_RECV})\s*[:\-]?\s*", "", desc, flags=re.I).strip() or desc or "Unknown"
        st = cell("status").strip().upper()
        if st:
            note = "FAILED" if re.search(r"FAIL|REJECT|DECLIN|CANCEL|REVERS", st) else (
                "SUCCESS" if re.search(r"SUCC|COMPLET|PAID|DONE|CREDITED|DEBITED", st) else st[:20])
        else:
            note = "FAILED" if re.search(r"\bfail", desc.lower()) else "SUCCESS"
        out.append({"date": d.isoformat(), "time": cell("time") or tm or "00:00", "amount": abs(val),
                    "transaction_type": _direction(cell("type"), sign or 0, desc), "merchant": merchant[:100],
                    "note": note, "cashback": 0.0, "category": _parser._categorize_merchant(merchant)})
    return out, h


def parse_any_csv(content: bytes):
    """Returns (rows, format_name). Raises HTTPException(400) with a diagnostic if nothing can be read.
    Known layouts are tried first (so files that already import keep importing identically),
    then the header-driven parser handles everything else."""
    rows, enc, dname, text = _load_rows(content)
    norm = text.encode("utf-8")
    for name, fn in (("PhonePe", _parse_phonepay_csv), ("GPay", _parse_gpay_csv),
                     ("SuperMoney", lambda c: _parse_supermoney_df(pd.read_csv(io.BytesIO(c), skiprows=1, header=None))),
                     ("Generic", _parse_generic)):
        try:
            out = fn(norm)
            if out:
                return out, name
        except Exception as e:
            print(f"{name} parser failed: {type(e).__name__}: {e}")
    h = None
    try:
        out, h = _by_header(rows)
        if out:
            return out, "Statement"
    except Exception as e:
        print(f"header parser failed: {type(e).__name__}: {e}")
    peek = " | ".join(" ".join(r)[:70] for r in rows[:2])
    raise HTTPException(400, (
        f"Could not find transactions in this file. Detected: {enc} encoding, {dname}-separated, {len(rows)} rows, "
        f"{'header row found but no readable dates/amounts below it' if h is not None else 'no header row with Date and Amount columns'}. "
        f"File starts with: {peek!r}. Please send this message to the app owner."))