import json
import re
from typing import Any, Dict, List, Optional


OPTION_LABELS = ["A", "B", "C", "D"]


def _normalize_option_index(ans: Any, num_options: int) -> Optional[int]:
    if isinstance(ans, int):
        if 0 <= ans < num_options:
            return ans
        if 1 <= ans <= num_options:
            return ans - 1
    if isinstance(ans, str):
        cleaned = ans.strip().upper()
        cleaned = re.sub(r"[^A-Z0-9]", "", cleaned)
        if cleaned in {"A", "1"} and num_options >= 1:
            return 0
        if cleaned in {"B", "2"} and num_options >= 2:
            return 1
        if cleaned in {"C", "3"} and num_options >= 3:
            return 2
        if cleaned in {"D", "4"} and num_options >= 4:
            return 3
    return None


def parse_json_content(raw_text: str) -> List[Dict[str, Any]]:
    data = json.loads(raw_text)
    if isinstance(data, dict):
        items = data.get("questions") or data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []

    parsed: List[Dict[str, Any]] = []
    for idx, entry in enumerate(items, start=1):
        if not isinstance(entry, dict):
            continue
        q_text = str(
            entry.get("question")
            or entry.get("q")
            or entry.get("prompt")
            or ""
        ).strip()
        opts = entry.get("options") or entry.get("choices") or []
        if not isinstance(opts, list) or len(opts) < 2:
            continue
        clean_opts = [str(o).strip() for o in opts[:4] if str(o).strip()]
        if len(clean_opts) < 2:
            continue

        raw_ans = (
            entry.get("correctOption")
            if entry.get("correctOption") is not None
            else entry.get("answer")
            if entry.get("answer") is not None
            else entry.get("answerIndex")
        )
        ans_idx = _normalize_option_index(raw_ans, len(clean_opts))
        if ans_idx is None:
            ans_idx = 0

        explanation = str(
            entry.get("explanation")
            or entry.get("rationale")
            or "सही उत्तर चुनने के लिए धन्यवाद।"
        ).strip()

        parsed.append(
            {
                "number": idx,
                "question": q_text[:280],
                "options": clean_opts,
                "correct_index": ans_idx,
                "explanation": explanation[:200],
            }
        )
    return parsed


def parse_txt_content(raw_text: str) -> List[Dict[str, Any]]:
    lines = [line.rstrip() for line in raw_text.splitlines()]
    questions: List[Dict[str, Any]] = []

    cur_q: Optional[str] = None
    cur_opts: List[str] = []
    cur_ans: Optional[int] = None
    cur_exp: str = ""

    def flush() -> None:
        nonlocal cur_q, cur_opts, cur_ans, cur_exp
        if cur_q and len(cur_opts) >= 2:
            ans_idx = cur_ans if cur_ans is not None else 0
            questions.append(
                {
                    "number": len(questions) + 1,
                    "question": cur_q.strip()[:280],
                    "options": [o.strip() for o in cur_opts[:4]],
                    "correct_index": ans_idx,
                    "explanation": (cur_exp.strip() or "सही उत्तर दर्ज किया गया।")[:200],
                }
            )
        cur_q = None
        cur_opts = []
        cur_ans = None
        cur_exp = ""

    q_re = re.compile(r"^(?:Q\s*\d+[\).\s:-]*|\d+[\).\s:-]+)(.+)$", re.IGNORECASE)
    opt_re = re.compile(r"^([A-Da-d1-4])[\).\s:-]+(.+)$")
    ans_re = re.compile(r"^(?:Answer|Ans|Correct)[\s:=-]+(.+)$", re.IGNORECASE)
    exp_re = re.compile(r"^(?:Explanation|Exp|Note)[\s:=-]+(.+)$", re.IGNORECASE)

    for line in lines:
        s = line.strip()
        if not s:
            if cur_q and len(cur_opts) >= 2 and cur_ans is not None:
                flush()
            continue

        m_ans = ans_re.match(s)
        if m_ans and cur_q:
            cur_ans = _normalize_option_index(m_ans.group(1), max(len(cur_opts), 4))
            continue

        m_exp = exp_re.match(s)
        if m_exp and cur_q:
            cur_exp = m_exp.group(1)
            continue

        m_opt = opt_re.match(s)
        if m_opt and cur_q and not q_re.match(s):
            val = m_opt.group(2).strip()
            if len(cur_opts) < 4:
                cur_opts.append(val)
            continue

        m_q = q_re.match(s)
        if m_q:
            if cur_q:
                flush()
            cur_q = m_q.group(1).strip()
            continue

        if cur_q is None:
            cur_q = s
        elif not cur_opts:
            cur_q = f"{cur_q} {s}"
        elif cur_ans is None and not cur_exp:
            cur_opts[-1] = f"{cur_opts[-1]} {s}"
        else:
            cur_exp = f"{cur_exp} {s}".strip()

    if cur_q:
        flush()

    return questions


def parse_quiz_bytes(filename: str, content_bytes: bytes) -> List[Dict[str, Any]]:
    text = content_bytes.decode("utf-8", errors="ignore").strip()
    if not text:
        return []
    lower_name = (filename or "").lower()
    if lower_name.endswith(".json") or text.startswith("[") or text.startswith("{"):
        try:
            items = parse_json_content(text)
            if items:
                return items
        except Exception:
            pass
    return parse_txt_content(text)
