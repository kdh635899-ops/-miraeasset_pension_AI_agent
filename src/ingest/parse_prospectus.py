"""투자설명서(data/투자설명서/) 5축 구조화 파서 — 샘플 검증 단계 (프로젝트 지침 결정 #6 참조).

⚠️ 위치 기반 파싱 금지. 표는 "1페이지 N번째 항목" 식으로 뽑지 않고,
표준 공시 서식이 남기는 텍스트 앵커("클래스 종류", "등급으로 분류하였습니다" 등)를
전체 텍스트에서 패턴 매칭해 찾는다. PyMuPDF의 find_tables()/pdfplumber 둘 다
이 코퍼스의 병합 헤더(다층 헤더, 빈 셀)에서 행 경계를 잘못 잡는 것을 실측으로
확인했으므로(표0이 주석 3줄까지 표에 포함시킴), 표 그리드 대신 줄 단위 텍스트를
클래스 라벨 앵커("수수료선취-"/"수수료미징구-" 접두어, 표준 공시 서식 고정 문구)로
직접 순회한다.

🔴 표 열 밀림 대응: 클래스별 값 개수를 먼저 세고(기간 헤더에서 동적으로 기대값 계산),
값 개수가 기대값과 다르면 위치를 추정하지 않고 raw_values로 남긴 채 플래그만 남긴다.
(실측: KR510902511M의 "수수료선취-온라인(A-e)" 행이 최초설정일 열이 빠져 5개 값만
있음 — 이게 바로 이 검증이 잡아야 하는 실제 사례다.)

시장잔고(AUM)는 추출 대상에서 제외한다 (프로젝트 지침 결정 #4: 데이터셋에 존재하지 않음).

실행: 프로젝트 루트에서 `python src/ingest/parse_prospectus.py`
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import utils.encoding  # noqa: E402  (Windows 콘솔 UTF-8 강제)

import fitz  # PyMuPDF

ROOT = Path(__file__).resolve().parent.parent.parent
PROSPECTUS_DIR = ROOT / "data" / "투자설명서"
OUT_DIR = ROOT / "data" / "parsed_product"

# 이번 단계는 다양성 확보를 위해 선정한 10건만 처리한다 (프로젝트 지침 Phase 2-B 1단계).
SAMPLE_ISINS = [
    "KR510902511M",  # oz / 미래에셋 — 실사보고서 5축 스니펫 기준 문서
    "KR5147430065",  # MS Word 2016 / KCGI — 위험등급 이중값(4→5등급) 예외 케이스
    "KR5114420016",  # iText 4.2.0 / 삼성 — 최대 페이지(100p)
    "KR5123365001",  # ezPDF Builder Supreme / 키움 — 최소 페이지(44p)
    "KR5113420012",  # Gaaiho PDF / 한국투자신탁운용
    "KR5120420039",  # MS Word 365용 / 교보악사
    "KR5131420007",  # Adobe PDF Library 17.11 / DB
    "KR5194450018",  # Microsoft Print To PDF / 스팍스 — 희귀 producer
    "KR5125450023",  # MS Word 2019 / 신영
    "KR5116501001",  # Adobe PDF Library 15.0 / 브이아이 — 희귀 producer
]

CLASS_LABEL_START_RE = re.compile(r"^수수료(선취|후취|미징구)")
# 클래스 코드 뒤에 "(%)" 단위 표시가 덧붙는 문서가 있다 (실측: KR5116501001 "...(C-P)(%)")
CLASS_CODE_RE = re.compile(r"\(([A-Za-z0-9\-]+)\)(?:\(%\))?\s*$")
DATE_TOKEN_RE = re.compile(r"^\d{2,4}[./\-]\d{2}[./\-]\d{2}$")
DATA_TOKEN_RE = re.compile(r"^-?\d+(\.\d+)?$|^-$|^\d{2,4}[./\-]\d{2}[./\-]\d{2}$")
DATE_RANGE_HEADER_RE = re.compile(r"^\d{2,4}[./\-]\d{2}[./\-]\d{2}~?$")
BARE_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")
# 총보수 표기가 문서마다 "1.47"(맨숫자) 또는 "0.2350%"(퍼센트 기호 포함)로 다르다 (실측: KR5114420016).
FEE_VALUE_RE = re.compile(r"^-?\d+(\.\d+)?%?$")

# "등급" ~ "분류하였습니다" 사이에 [..]/(..) 부가 설명이 낄 수 있다
# (실측: "4 등급(운용전환일 이후 : 5 등급)으로 분류하였습니다" — KR5147430065)
RISK_GRADE_RE = re.compile(r"(\d)등급(?:[\[(][^\])]*[\])])*(?:으로|로)?분류하였습니다")
RISK_GRADE_TRANSFER_RE = re.compile(r"운용전환일이후[:：]?(\d)등급")
# "N등급으로 분류하였습니다" 대신 "6등급 체계 중 M등급에 해당하는(해당되는) ... 위험을
# 지니고 있습니다"로 쓰는 문서가 있다(실측: KR5118420006/62, KR5144420020/81/91).
# 앞의 숫자는 항상 전체 등급 수(6단계 고정)이고, 뒤의 숫자가 실제 등급이다.
RISK_GRADE_ALT_RE = re.compile(r"\d등급(?:체계)?중(\d)등급(?:[\[(][^\])]*[\])])*에(?:해당되는|해당하는)")


# ---------------------------------------------------------- 유틸 ----

def _strip_ws_with_map(text: str) -> tuple[str, list[int]]:
    """공백 제거 문자열과, 그 문자열의 각 위치 → 원문 인덱스 매핑을 함께 반환.

    프로젝트 지침 결정 #6: 정규식은 공백 전면 제거된 텍스트에 대해 돌리되,
    사람이 눈으로 검증할 "raw 원문 스니펫"은 원문 그대로 보여줘야 하므로 매핑이 필요하다.
    """
    chars: list[str] = []
    idx_map: list[int] = []
    for i, c in enumerate(text):
        if not c.isspace():
            chars.append(c)
            idx_map.append(i)
    return "".join(chars), idx_map


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _find_page_text(doc: fitz.Document, must: list[str], must_not: list[str] = ()) -> str | None:
    """앵커 문자열을 공백 무시하고 찾는다 (프로젝트 지침 결정 #6).

    "클래스 종류"가 원문에서 "클래스\n종류"로 줄바꿈되는 문서가 실재해(KR5114420016),
    고정 문자열 매칭은 위치(줄바꿈 지점)에 좌우되는 셈이라 원칙 위반이다.
    """
    must_n = [_norm(m) for m in must]
    must_not_n = [_norm(m) for m in must_not]
    for page in doc:
        text = page.get_text()
        norm = _norm(text)
        if all(m in norm for m in must_n) and not any(m in norm for m in must_not_n):
            return text
    return None


def _find_all_pages_text(doc: fitz.Document, must: list[str], must_not: list[str] = ()) -> list[str]:
    """_find_page_text와 동일한 매칭 기준으로, 조건을 만족하는 모든 페이지 원문을
    문서 순서대로 반환한다.

    "최근 1년" 같은 짧은 앵커는 운용역(책임운용전문인력) 실적표에도 등장해 여러 페이지가
    걸릴 수 있다(실측: KR5118420062는 4·9·10·11·12페이지가 전부 운용역표, 진짜 수익률
    표는 43페이지). 첫 번째 매칭 페이지만 쓰면 운용역표를 그대로 채택해버리므로, 호출
    측에서 각 후보에 실제로 extract_returns()를 돌려 성공하는 첫 페이지를 채택해야 한다.
    """
    must_n = [_norm(m) for m in must]
    must_not_n = [_norm(m) for m in must_not]
    pages = []
    for page in doc:
        text = page.get_text()
        norm = _norm(text)
        if all(m in norm for m in must_n) and not any(m in norm for m in must_not_n):
            pages.append(text)
    return pages


def _find_header_end(lines: list[str], target: str, max_merge: int = 3) -> int | None:
    """lines에서 (줄바꿈으로 쪼개졌을 수 있는) target 문자열을 공백 무시하고 찾아,
    매칭이 끝나는 다음 인덱스를 반환한다. 못 찾으면 None."""
    target_n = _norm(target)
    for i in range(len(lines)):
        acc = ""
        for k in range(max_merge):
            if i + k >= len(lines):
                break
            acc += _norm(lines[i + k])
            if acc == target_n:
                return i + k + 1
            if not target_n.startswith(acc):
                break
    return None


def _find_all_after_substring(lines: list[str], needle: str) -> list[int]:
    """lines를 이어붙인 정규화 텍스트에서 needle(부분 문자열, 줄바꿈으로 쪼개졌을 수 있음)의
    모든 출현 위치를 찾아, 각 매칭이 끝나는 다음 줄 인덱스 목록을 문서 순서대로 반환한다.

    "클래스 종류"/"투자실적추이"는 한 페이지에 여러 번 나올 수 있다(수수료 표 헤더 + 수익률
    표 헤더, 또는 수익률 표 안의 "투자실적 추이(펀드 전체)" 행 라벨 등) — 첫 번째 것만 보면
    엉뚱한 위치를 앵커로 잡으므로(실측: KR518101002M), 모든 후보를 순서대로 시도해야 한다.
    """
    needle_n = _norm(needle)
    if not needle_n:
        return []
    cum = ""
    line_end_pos = []
    for l in lines:
        cum += _norm(l)
        line_end_pos.append(len(cum))
    results = []
    search_from = 0
    while True:
        pos = cum.find(needle_n, search_from)
        if pos == -1:
            break
        target_end = pos + len(needle_n)
        for i, end_pos in enumerate(line_end_pos):
            if end_pos >= target_end:
                results.append(i + 1)
                break
        search_from = target_end
    return results


def _find_all_start_positions(lines: list[str], needle: str) -> list[int]:
    """lines를 이어붙인 정규화 텍스트에서 needle(부분 문자열, 줄바꿈으로 쪼개졌을 수 있음)의
    모든 출현 위치 "시작" 줄 인덱스를 문서 순서대로 반환한다.

    _find_all_after_substring()은 매칭이 "끝나는" 지점을 반환하지만, 기간 헤더("최근 1년")
    앵커는 그 지점부터 헤더 파싱을 시작해야 하므로 시작 지점이 필요하다.
    """
    needle_n = _norm(needle)
    if not needle_n:
        return []
    cum = ""
    line_start_pos = []
    for l in lines:
        line_start_pos.append(len(cum))
        cum += _norm(l)
    results = []
    search_from = 0
    while True:
        pos = cum.find(needle_n, search_from)
        if pos == -1:
            break
        for i in range(len(line_start_pos) - 1, -1, -1):
            if line_start_pos[i] <= pos:
                results.append(i)
                break
        search_from = pos + len(needle_n)
    return results


def _valid_period_keys(pk: list[str]) -> bool:
    """기간 헤더 후보가 진짜 수익률 표인지 판정한다 (운용역 실적표 배제).

    운용역(책임운용전문인력) 실적표는 "최근1년"/"최근2년" 딱 2개 기간만 쓰고
    "설정일 이후"/"최근 3년"/"최근 5년"을 쓰지 않는다(실측: KR5111420047,
    KR5118420062 — 원문에 "구분/성명/생년/직위/운용현황/운용경력년수" 열이 있고
    기간은 최근1년·최근2년 2개뿐). 표준 공시상 수익률 표는 규정상 "설정일 이후"를
    항상 포함하거나 최소 3개 이상 기간을 포함하므로, 이 차이로 운용역 표를 배제한다.
    """
    if not pk or len(set(pk)) != len(pk):
        return False
    return "1y" in pk and ("3y" in pk or "5y" in pk or "since_inception" in pk)


def _ends_with_class_code(s: str) -> bool:
    return bool(CLASS_CODE_RE.search(s))


def _is_data_token(s: str) -> bool:
    return bool(DATA_TOKEN_RE.fullmatch(s))


# ------------------------------------------------------ 위험등급 ----

def extract_risk_grade(full_text: str) -> dict:
    norm, idx_map = _strip_ws_with_map(full_text)

    transfer_m = RISK_GRADE_TRANSFER_RE.search(norm)
    primary_m = RISK_GRADE_RE.search(norm)

    def snippet(m: re.Match) -> str:
        start = idx_map[m.start()]
        end = idx_map[m.end() - 1] + 1
        pad_start = max(0, start - 40)
        pad_end = min(len(full_text), end + 20)
        return full_text[pad_start:pad_end].strip()

    if not primary_m:
        # "N등급으로 분류하였습니다" 표준 문형이 없으면 "6등급 체계 중 M등급에 해당하는
        # ... 위험을 지니고 있습니다" 대체 문형을 시도한다(실측 5건 중 5건 이 패턴).
        alt_m = RISK_GRADE_ALT_RE.search(norm)
        if not alt_m:
            return {"value": None, "raw": None, "note": "표준 문형 미검출"}
        return {"value": int(alt_m.group(1)), "raw": snippet(alt_m), "note": None}

    if transfer_m:
        return {
            "value": {"before": int(primary_m.group(1)), "after_transfer": int(transfer_m.group(1))},
            "raw": snippet(transfer_m),
            "note": "운용전환일 기준 이중 등급 (단일 값 스키마 불가, 프로젝트 지침 스키마 예외)",
        }

    return {"value": int(primary_m.group(1)), "raw": snippet(primary_m), "note": None}


# ------------------------------------------------------ 상품분류 ----

def extract_category(doc: fitz.Document) -> dict:
    for page in doc:
        lines = [l.strip() for l in page.get_text().split("\n")]
        for i, line in enumerate(lines):
            if line == "분류" and i + 1 < len(lines) and "," in lines[i + 1]:
                raw = lines[i + 1]
                labels = [x.strip() for x in raw.split(",") if x.strip()]
                return {"value": labels, "raw": raw, "note": None}
    return {"value": None, "raw": None, "note": "미검출 (실사 기준 17/100건 미검출 가능)"}


# ------------------------------------------------- 총보수 (fees) ----

def extract_fees(page_text: str) -> tuple[dict, list[str]]:
    """클래스별 '총보수'(header 2번째 개념, 판매수수료 다음) 1개 값만 추출한다.

    참고: 이 표의 헤더는 '판매수수료/총보수/동종유형총보수/총보수·비용' 4개 개념인데
    실측 결과 클래스당 숫자 토큰이 4개 나온다(예: 1.47/0.7/1.37/1.47). 뒤 3개 중
    어느 것이 정확히 어떤 개념인지 텍스트만으로는 100% 확정할 수 없어(줄바꿈 기반
    선형 텍스트의 근본적 한계), 이번 단계는 헤더상 위치가 명확한 '총보수'(판매수수료
    필드 다음 첫 숫자 토큰)만 추출한다. 나머지 3개 열은 스코프 밖으로 명시적으로 뺀다.
    """
    if not page_text:
        return {}, []

    lines = [l.strip() for l in page_text.split("\n") if l.strip()]
    flags: list[str] = []
    fees: dict[str, float] = {}

    header_end = _find_header_end(lines, "클래스 종류")
    if header_end is None:
        return {}, ["fees: 클래스 종류 헤더 없음"]
    i = header_end

    while i < len(lines):
        line = lines[i]
        if not CLASS_LABEL_START_RE.match(line):
            i += 1
            continue

        label_parts = [line]
        j = i + 1
        while not _ends_with_class_code("".join(label_parts)) and j < len(lines) and j < i + 5:
            label_parts.append(lines[j])
            j += 1
        label = "".join(label_parts)
        code_m = CLASS_CODE_RE.search(label)
        i = j

        # 판매수수료 필드("납입금액의 0.5% 이내"류)는 그 자체로 %가 섞여 있어
        # 무작정 첫 숫자/퍼센트 토큰을 총보수로 오인할 수 있다(실측: KR510902511M A-e).
        # "없음"/"-" 단독이거나 "...이내/이상/미만"으로 끝나는 문구까지는 판매수수료로 보고 건너뛴다.
        scan_start = i
        sales_fee_done = False
        while i < len(lines) and i < scan_start + 8:
            cur = lines[i]
            i += 1
            if cur in ("없음", "-") or cur.endswith(("이내", "이상", "미만")):
                sales_fee_done = True
                break
        if not sales_fee_done:
            i = scan_start  # 예상 밖 형태 — 폴백: 첫 숫자/퍼센트 토큰을 총보수로 채택

        total_fee = None
        scan_limit = i + 30
        while i < len(lines) and i < scan_limit:
            cur = lines[i]
            if CLASS_LABEL_START_RE.match(cur):
                break
            if FEE_VALUE_RE.fullmatch(cur):
                total_fee = float(cur.rstrip("%"))
                i += 1
                break
            i += 1
        # 총보수 이후 나머지 열(동종유형총보수/총보수·비용/비용예시)은 스킵하고 다음 라벨까지 이동
        while i < len(lines) and not CLASS_LABEL_START_RE.match(lines[i]) and not lines[i].startswith("(주"):
            i += 1

        if code_m and total_fee is not None:
            fees[code_m.group(1)] = total_fee
        elif code_m:
            flags.append(f"fees: {code_m.group(1)} 클래스의 총보수 숫자를 못 찾음 - raw_label={label}")
        else:
            flags.append(f"fees: 클래스 코드 파싱 실패 - {label}")

        if i < len(lines) and lines[i].startswith("(주"):
            break

    return fees, flags


# ----------------------------------------------------- 수익률 ----

def _parse_period_header(lines: list[str], start: int) -> tuple[list[str], int]:
    """start 인덱스부터 클래스 라벨/날짜범위 직전까지를 헤더로 모아 기간 키 목록과,
    헤더+날짜범위 줄을 건너뛴 다음 인덱스를 반환한다. 기간을 못 찾으면 빈 리스트."""
    i = start
    header_tokens: list[str] = []
    while i < len(lines):
        line = lines[i]
        if CLASS_LABEL_START_RE.match(line) or DATE_RANGE_HEADER_RE.match(line):
            break
        header_tokens.append(line)
        i += 1
    header_text = " ".join(header_tokens)

    periods_present = [int(n) for n in re.findall(r"최근\s*(\d+)\s*년", header_text)]
    since_inception = bool(re.search(r"설정일\s*이후", header_text))
    period_keys = [f"{p}y" for p in periods_present] + (["since_inception"] if since_inception else [])

    while i < len(lines) and (DATE_RANGE_HEADER_RE.match(lines[i]) or lines[i] == "~"):
        i += 1
    return period_keys, i


def extract_returns(page_text: str) -> tuple[list[str], dict, list[str]]:
    """클래스 × 기간 수익률 매트릭스. 기간 헤더에서 기대 값 개수를 동적으로 계산해
    🔴 표 열 밀림(최초설정일 열 소실)을 값 개수 불일치로 잡아낸다.

    앵커 우선순위: "투자실적추이"/"클래스 종류" 출현 위치를 전부 모아 문서 순서대로 시도한다.
    둘 다 한 페이지에 여러 번 나올 수 있어(수수료 표 헤더, 수익률 표 헤더, 표 안의 "투자실적
    추이(펀드 전체)" 행 라벨 등) 첫 번째 매칭만 보면 엉뚱한 위치를 고를 수 있다(실측 48/100건
    + KR518101002M). 각 후보에서 기간 헤더("최근 N년"/"설정일 이후")를 실제로 파싱해보고,
    유효한 결과(중복 없는 기간 키)를 내는 첫 후보를 채택한다 — 못 찾으면 페이지 처음부터 폴백.
    """
    if not page_text:
        return [], {}, []

    lines = [l.strip() for l in page_text.split("\n") if l.strip()]

    # "연평균수익률" 단독 문구는 "(연평균 수익률, 비교지수 단위: %)" 같은 캡션과도 매칭되므로
    # "투자실적추이"까지 붙은 형태만 앵커 후보로 신뢰한다.
    # 1순위: "최근 1년"이 시작되는 위치 자체 — 운용역 실적표와 진짜 수익률 표 모두에
    # 나타날 수 있으므로 등장 순서대로 전부 후보로 넣고, _valid_period_keys()로 운용역
    # 표(기간이 최근1년/최근2년 2개뿐)를 배제한다.
    period_anchor_idxs = sorted(set(_find_all_start_positions(lines, "최근 1년")))
    # 2순위(구 로직, 하위호환 유지): "투자실적추이"/"클래스 종류" 매칭 뒤쪽부터 시작.
    legacy_idxs = sorted(set(
        _find_all_after_substring(lines, "투자실적추이") + _find_all_after_substring(lines, "클래스 종류")
    ))
    candidate_idxs = period_anchor_idxs + [i for i in legacy_idxs if i not in period_anchor_idxs]
    candidates: list[tuple[int, str | None]] = [(idx, None) for idx in candidate_idxs]
    no_anchor_note = "returns: 앵커('최근 1년'/'투자실적추이'/'클래스 종류') 없음 — 페이지 처음부터 폴백 스캔"
    candidates.append((0, no_anchor_note if not candidate_idxs else None))

    period_keys: list[str] = []
    i = 0
    header_missing_flag: list[str] = []
    for start_idx, note in candidates:
        pk, next_i = _parse_period_header(lines, start_idx)
        if _valid_period_keys(pk):  # 중복/운용역표(기간 2개뿐) = 헤더 오매칭 신호로 배제
            period_keys, i = pk, next_i
            header_missing_flag = [note] if note else []
            break

    expected_count = len(period_keys)
    if expected_count == 0:
        return [], {}, ["returns: 기간 헤더(최근 N년/설정일 이후) 파싱 실패"]

    flags: list[str] = []

    classes: list[str] = []
    returns: dict[str, dict[str, float | None]] = {p: {} for p in period_keys}
    STOP_LINES = {"투자실적", "수익률 변동성"}

    while i < len(lines):
        line = lines[i]
        if line.startswith("(주") or line in STOP_LINES:
            break
        if not CLASS_LABEL_START_RE.match(line):
            i += 1
            continue

        label_parts = [line]
        j = i + 1
        while not _ends_with_class_code("".join(label_parts)) and j < len(lines) and j < i + 5:
            label_parts.append(lines[j])
            j += 1
        label = "".join(label_parts)
        code_m = CLASS_CODE_RE.search(label)
        i = j

        value_tokens: list[str] = []
        while i < len(lines) and _is_data_token(lines[i]):
            value_tokens.append(lines[i])
            i += 1

        if not code_m:
            flags.append(f"returns: 클래스 코드 파싱 실패 - {label}")
            continue

        code = code_m.group(1)
        classes.append(code)

        # 첫 토큰이 실제로 날짜처럼 생겼는지로 최초설정일 열 존재 여부를 판단한다.
        # 개수만 보면(구 로직) 뒤쪽 기간 값이 빠져 우연히 개수가 맞아떨어지는 경우
        # 날짜 문자열을 수익률 값으로 오인해 float() 변환이 터진다(실측: KR5185450009 C1).
        if value_tokens and DATE_TOKEN_RE.match(value_tokens[0]):
            date_tok, rest = value_tokens[0], value_tokens[1:]
        else:
            date_tok, rest = None, value_tokens

        if len(rest) == expected_count:
            values = rest
            if date_tok is None:
                # 🔴 최초설정일 열 소실 케이스 — 밀지 않고 그대로 기간에 매핑
                flags.append(f"returns: {code} 클래스 — 최초설정일 열 없음(값 {len(rest)}개, 정상 처리)")
        else:
            flags.append(
                f"returns: {code} 클래스 값 개수 불일치 (기대 {expected_count} 또는 {expected_count + 1}, "
                f"실제 {len(value_tokens)}) — raw_values={value_tokens}"
            )
            for pk in period_keys:
                returns[pk][code] = None
            continue

        for pk, tok in zip(period_keys, values):
            returns[pk][code] = None if tok == "-" else float(tok)

    if not classes:
        # 기간 헤더는 찾았지만 클래스 라벨을 하나도 못 찾은 경우 — 표는 있는데
        # "수수료선취/후취/미징구" 접두 표준 서식이 아닌 비표준 라벨(예: 펀드명 단독,
        # 줄바꿈으로 접두어 자체가 쪼개진 경우)로 추정된다. 조용히 빈 결과를 내지 않도록 플래그를 남긴다.
        flags.append("returns: 기간 헤더는 찾았으나 클래스 라벨 매칭 실패 — 비표준 라벨 서식으로 추정")

    return classes, returns, header_missing_flag + flags


# ----------------------------------------------------- fund_name (참고용, 5축 아님) ----

# 1순위(summary_anchor): 미래에셋 전용 <요약정보> 서식. 실측 24/100 전부 미래에셋.
FUND_NAME_RE = re.compile(r"\n([^\n]{4,60}\([^\n)]{1,10}\))\s*\([A-Za-z0-9]+\)\s*\n<요약정보>")

# 2순위(fallback_1): "(이) 투자설명서는 X에 (자세한) 내용을 담고 있습니다" — 발행사·서식에
# 무관하게 전수(100/100) 표준 공시 문구. "이"/"자세한"은 문서마다 생략되기도 한다
# (실측: 신한자산운용 계열은 "자세한" 없이 "내용을 담고 있습니다"만 씀,
# KR5113420013은 "이"가 누락된 채 "투자설명서는"으로 시작).
FUND_NAME_FALLBACK1_RE = re.compile(r"투자설명서는(.+?)에대한(?:자세한)?내용을담고있습니다")

# 3순위(fallback_2): "집합투자기구명칭 X 집합투자업자명칭" — fallback_1 문구 자체가 표지
# 레이아웃 손상으로 텍스트 추출 순서가 뒤섞여 사라진 소수 문서(실측: 우리자산운용 2건,
# KR5118420006/KR5118420062 — PDF 표지가 표 셀 단위로 조각나 추출됨)를 위한 최후 수단.
FUND_NAME_FALLBACK2_RE = re.compile(r"집합투자기구명칭(.+?)집합투자업자명칭")


def extract_fund_name(full_text: str) -> tuple[str | None, str | None]:
    """펀드명(참고용, 5축 아님) 추출. 반환: (fund_name, fund_name_source).

    ⚠️ fund_name_source는 data/parsed_product/*.json 내부 산출물 전용 디버깅 메타데이터다.
    API 응답(5개 필드)에는 절대 노출하지 않는다.
    """
    m = FUND_NAME_RE.search(full_text)
    if m:
        return m.group(1).strip(), "summary_anchor"

    norm, idx_map = _strip_ws_with_map(full_text)

    def _snippet(mm: re.Match) -> str:
        start = idx_map[mm.start(1)]
        end = idx_map[mm.end(1) - 1] + 1
        raw = full_text[start:end]
        return re.sub(r"\s+", " ", raw).strip()

    m1 = FUND_NAME_FALLBACK1_RE.search(norm)
    if m1:
        return _snippet(m1), "fallback_1"

    m2 = FUND_NAME_FALLBACK2_RE.search(norm)
    if m2:
        return _snippet(m2), "fallback_2"

    return None, None


# --------------------------------------------------------- main ----

def parse_prospectus(path: Path) -> dict:
    isin = path.parent.name
    doc = fitz.open(path)
    full_text = "".join(page.get_text() for page in doc)

    risk_grade = extract_risk_grade(full_text)
    category = extract_category(doc)
    fund_name, fund_name_source = extract_fund_name(full_text)

    fee_page = _find_page_text(doc, must=["클래스 종류", "1,000만원 투자시"])
    fees, fee_flags = extract_fees(fee_page) if fee_page else ({}, ["fees: 총보수 표 페이지 미발견"])

    # must_not 없음: 수수료 표와 수익률 표가 한 페이지에 같이 있는 문서가 실재한다(실측: KR5123365001).
    # "최근 1년"은 운용역 실적표에도 등장하므로 후보 페이지가 여러 개일 수 있다 — 전부 시도해
    # 실제로 클래스를 뽑아내는 첫 페이지를 채택한다(신호 세기 추정 대신 실제 추출 성공으로 판정).
    returns_pages = _find_all_pages_text(doc, must=["최근 1년"])
    if not returns_pages:
        classes, returns, returns_flags = [], {}, ["returns: 수익률 표 페이지 미발견"]
    else:
        classes, returns, returns_flags = extract_returns(returns_pages[0])
        for rp in returns_pages[1:]:
            if classes:
                break
            c, r, f = extract_returns(rp)
            if c:  # 실제 성공 — 무조건 채택 (아래 진단 보존 로직보다 우선)
                classes, returns, returns_flags = c, r, f
                break
            # 전부 실패해도 "헤더는 찾았지만 라벨 불일치"가 "헤더 자체 실패"보다 진단 가치가
            # 높다 — 뒤 페이지의 덜 유용한 실패 사유로 앞 페이지의 진단이 덮이지 않게 한다
            # (실측: KR5113420012는 page[0]에서 라벨이 줄바꿈으로 쪼개져 실패했는데, 이후
            # 페이지들의 "헤더 파싱 실패"로 덮여 원인이 안 보였다).
            header_found_before = any("헤더" in x and "찾았으나" in x for x in returns_flags)
            header_found_now = any("헤더" in x and "찾았으나" in x for x in f)
            if header_found_before and not header_found_now:
                continue
            classes, returns, returns_flags = c, r, f
    doc.close()

    flags = list(fee_flags) + list(returns_flags)
    fee_classes, ret_classes = set(fees), set(classes)
    if fee_classes and ret_classes and fee_classes != ret_classes:
        flags.append(f"class_mismatch: fees={sorted(fee_classes)} vs returns={sorted(ret_classes)}")

    confidence = {
        "risk_grade": "high" if risk_grade["value"] is not None else "low",
        "category": "high" if category["value"] else "low",
        "classes": "high" if classes else "low",
        "fees": "high" if fees and not any(f.startswith("fees") for f in flags) else ("medium" if fees else "low"),
        # returns 딕셔너리는 기간 키(1y/2y/...)가 항상 채워져 있어 bool(returns)만으로는
        # "클래스 데이터가 실제로 들어있는지"를 못 가린다 — classes 유무로 판단해야 한다.
        "returns": "high" if classes and not any(f.startswith("returns") for f in flags) else ("medium" if classes else "low"),
    }

    return {
        "isin": isin,
        "source_file": path.name,
        "fund_name": fund_name,
        "fund_name_source": fund_name_source,  # 내부 산출물 전용 — API 응답(5개 필드)에 노출 금지
        "risk_grade": risk_grade,
        "classes": sorted(set(classes)),
        "fees": fees,
        "returns": returns,
        "category": category["value"],
        "flags": flags,
        "extraction_confidence": confidence,
    }


def _parse_isins(isins: list[str]) -> list[dict]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    for isin in isins:
        path = PROSPECTUS_DIR / isin / f"R2_{isin}.pdf"
        try:
            result = parse_prospectus(path)
        except Exception as exc:  # noqa: BLE001 — 파싱 실패도 리포트에 남겨야 함
            result = {
                "isin": isin,
                "source_file": path.name,
                "fund_name": None,
                "fund_name_source": None,
                "risk_grade": {"value": None, "raw": None, "note": None},
                "classes": [],
                "fees": {},
                "returns": {},
                "category": None,
                "flags": ["parse_error"],
                "error": str(exc),
                "extraction_confidence": {},
            }
        out_path = OUT_DIR / f"{isin}.json"
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        results.append(result)
    return results


def parse_samples() -> list[dict]:
    return _parse_isins(SAMPLE_ISINS)


def parse_all() -> list[dict]:
    """data/투자설명서/ 전체 ISIN 대상 실행 (decisions.md #18 100건 실측과 동일한 대상 집합)."""
    isins = sorted(p.name for p in PROSPECTUS_DIR.iterdir() if p.is_dir())
    return _parse_isins(isins)


def _demo() -> None:
    """extract_fund_name() 폴백 체인 자체 검증 (합성 텍스트, 실데이터 회귀는 scripts/test_pipeline.py)."""
    # 1순위: summary_anchor
    assert extract_fund_name("머리말\n테스트펀드(주식) (123456)\n<요약정보>\n본문") == ("테스트펀드(주식)", "summary_anchor")
    # 2순위 fallback_1: 표준 문구, "이"/"자세한" 정상 포함
    assert extract_fund_name("이 투자설명서는 가나다펀드[채권]에 대한 자세한 내용을 담고 있습니다.") == ("가나다펀드[채권]", "fallback_1")
    # fallback_1: "이" 생략(실측 KR5113420013)
    assert extract_fund_name("투자설명서는 라마바펀드(주식)에 대한 자세한 내용을 담고 있습니다.") == ("라마바펀드(주식)", "fallback_1")
    # fallback_1: "자세한" 생략(실측 신한자산운용 계열)
    assert extract_fund_name("이 투자설명서는 사아자펀드[채권]에 대한 내용을 담고 있습니다.") == ("사아자펀드[채권]", "fallback_1")
    # 3순위 fallback_2: fallback_1 문구 자체가 없는 경우(실측 우리자산운용 표지 손상 2건)
    assert extract_fund_name("집합투자기구명칭 차카타펀드(채권) 집합투자업자명칭 어느자산운용") == ("차카타펀드(채권)", "fallback_2")
    # 전부 실패
    assert extract_fund_name("아무 관련 없는 본문") == (None, None)
    print("ok (fund_name 폴백 체인 자체 검증 — 실데이터 100건 검증은 scripts/test_pipeline.py에서)")


def main():
    results = parse_samples()
    print(f"파싱 완료: {len(results)}건 -> {OUT_DIR}")
    for r in results:
        print(f"\n=== {r['isin']} ===")
        print(f"  risk_grade: {r['risk_grade']['value']} (conf={r['extraction_confidence'].get('risk_grade')})")
        print(f"  classes: {r['classes']}")
        print(f"  fees: {r['fees']}")
        print(f"  category: {r['category']}")
        print(f"  flags: {r['flags']}")


if __name__ == "__main__":
    _demo()
    main()
