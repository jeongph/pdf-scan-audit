#!/usr/bin/env python3
"""헤더/푸터에서 페이지번호 추출 후 연속성 분석.

상하단 10% 영역에서 숫자만으로 구성된 짧은 줄을 페이지번호 후보로 본다.
이전 페이지와의 일관성을 기준으로 가장 그럴듯한 시퀀스를 선택하고,
PDF↔책 페이지 오프셋의 mode를 추정한다.
"""

import json
import os
import re
import sys
from collections import Counter

import fitz

NUM_ONLY = re.compile(r"^[\s\-–—_•·\.]*(\d{1,4})[\s\-–—_•·\.]*$")


def header_footer_candidates(page, margin_ratio=0.10):
    # page.rect는 /Rotate를 반영한 크기이고 get_text의 좌표는 회전 전 기준이라, 영역을 회전 전 좌표로 바꾼다
    rect = page.rect
    h = rect.height
    top_band = fitz.Rect(0, 0, rect.width, h * margin_ratio)
    bot_band = fitz.Rect(0, h * (1 - margin_ratio), rect.width, h)
    cands = set()
    for band in (top_band, bot_band):
        words = page.get_text("blocks", clip=band * page.derotation_matrix)
        for w in words:
            text = (w[4] or "").strip()
            if not text:
                continue
            for line in text.splitlines():
                line = line.strip()
                m = NUM_ONLY.match(line)
                if m:
                    n = int(m.group(1))
                    if 1 <= n <= 2000:
                        cands.add(n)
    return sorted(cands)


def number_step(cands):
    """다음 PDF 페이지로 갈 때 번호가 몇씩 커지는지 구한다. 1 아니면 2."""
    def score(step):
        return sum(
            any(c + step in b and c + 2 * step in d for c in a)
            for a, b, d in zip(cands, cands[1:], cands[2:])
        )
    return 2 if score(2) > score(1) else 1


def is_spread(cands, landscape_pages):
    """펼친 면 스캔인지 본다. 한 페이지에서 이어진 두 번호가 자주 읽히거나, 페이지가 대부분 가로로 넓다."""
    paired = sum(any(c + 1 in page for c in page) for page in cands)
    numbered = sum(bool(page) for page in cands)
    return paired >= max(2, numbered * 0.2) or landscape_pages * 2 > len(cands)


def to_left_page(cands):
    """펼친 면의 번호를 왼쪽 쪽번호로 맞춘다. 한쪽 번호만 읽힌 페이지도 이어서 볼 수 있다."""
    lefts = Counter(c % 2 for page in cands for c in page if c + 1 in page)
    parity = lefts.most_common(1)[0][0] if lefts else 0
    return [sorted({c if c % 2 == parity else c - 1 for c in page} - {0}) for page in cands]


def inspect(path):
    doc = fitz.open(path)
    n = len(doc)
    cands = [header_footer_candidates(page) for page in doc]
    landscape_pages = sum(page.rect.width > page.rect.height for page in doc)
    doc.close()
    pages_with_cands = [i for i in range(n) if cands[i]]

    step = number_step(cands)
    book_pages = 1  # PDF 한 페이지에 든 책의 쪽수. step만 2이면 한 쪽씩 걸러 빠진 스캔이다
    if step == 2 and is_spread(cands, landscape_pages):
        book_pages = 2
        cands = to_left_page(cands)

    def support(i, c, direction, length):
        """i번째 페이지의 번호가 c일 때, 한 방향으로 length 페이지 안에서 번호가 이어지는 페이지 수."""
        return sum(
            0 <= i + k * direction < n and c + k * direction * step in cands[i + k * direction]
            for k in range(1, length + 1)
        )

    picked = [None] * n
    last = None
    for i in range(n):
        expected = picked[last] + (i - last) * step if last is not None else None
        if expected in cands[i]:
            picked[i] = expected
        else:
            # 앞 번호와 이어지지 않아도 뒤와 이어지면 새 시퀀스로 본다. 그래야 누락과 중복이 갭으로 드러난다
            picked[i] = next((c for c in cands[i] if support(i, c, 1, 3)), None)
            # 번호가 있는 마지막 페이지는 뒤와 비교할 수 없으므로 앞 번호와 가까우면 고른다
            if picked[i] is None and expected is not None and i == pages_with_cands[-1]:
                picked[i] = next((c for c in cands[i] if abs(c - expected) <= 5), None)
        if picked[i] is not None:
            last = i

    # 번호가 있는 첫 페이지도 뒤 번호와 가까우면 고른다. 그래야 바로 뒤의 누락과 중복이 드러난다
    first = next((i for i in range(n) if picked[i] is not None), None)
    if first is not None and pages_with_cands[0] < first:
        i = pages_with_cands[0]
        expected = picked[first] - (first - i) * step
        picked[i] = next((c for c in cands[i] if abs(c - expected) <= 5), None)

    for i in range(n - 2, -1, -1):
        if picked[i] is None and picked[i + 1] is not None and picked[i + 1] - step in cands[i]:
            picked[i] = picked[i + 1] - step

    offsets = [(i + 1) - picked[i] for i in range(n) if picked[i] is not None]
    offset_mode = Counter(offsets).most_common(1)[0] if offsets and book_pages == 1 else None

    chains = []
    cur = [(1, picked[0])]
    for i in range(1, n):
        prev = picked[i - 1]
        now = picked[i]
        if prev is not None and now is not None and now == prev + book_pages:
            cur.append((i + 1, now))
        else:
            chains.append(cur)
            cur = [(i + 1, now)]
    chains.append(cur)

    chain_summary = []
    for ch in chains:
        if all(x[1] is None for x in ch):
            chain_summary.append({
                "pdf_range": [ch[0][0], ch[-1][0]],
                "len": len(ch),
                "page_range": None,
                "gap_type": "no-pagenum-detected",
            })
            continue
        chain_summary.append({
            "pdf_range": [ch[0][0], ch[-1][0]],
            "len": len(ch),
            "page_range": [ch[0][1], ch[-1][1]] if ch[0][1] is not None else None,
            "gap_type": "ok",
        })

    suspicious_gaps = []
    pairs = [(i + 1, picked[i]) for i in range(n) if picked[i] is not None]
    for a, b in zip(pairs, pairs[1:]):
        pdf_gap = (b[0] - a[0]) * book_pages
        num_gap = b[1] - a[1]
        if pdf_gap == num_gap:
            continue
        diff = num_gap - pdf_gap
        if num_gap == 0 and b[0] - a[0] == 1:
            kind = "real-missing"  # 같은 번호가 바로 이어진다
        elif num_gap <= 0 and b[1] - pdf_gap + book_pages <= book_pages:
            kind = "numbering-restart"  # 1쪽부터 다시 시작한다. 앞부분과 본문의 번호가 따로인 책
        elif num_gap == book_pages and diff < 0 and not any(cands[a[0]:b[0] - 1]):
            kind = "unnumbered-pages"  # 번호가 이어지고 사이 페이지에 번호가 없다. 화보나 간지가 끼어 있는 책
        elif -5 <= diff <= 50:
            kind = "real-missing"
        elif support(a[0] - 1, a[1], -1, 6) >= 4 and support(b[0] - 1, b[1], 1, 6) >= 4:
            kind = "real-missing"  # 갭이 커도 양쪽에서 번호가 길게 이어지면 오인식이 아니다
        else:
            kind = "ocr-misread"
        suspicious_gaps.append({
            "between_pdf_pages": [a[0], b[0]],
            "picked_numbers": [a[1], b[1]],
            "expected_gap": pdf_gap,
            "actual_gap": num_gap,
            "kind": kind,
        })

    real_missing = [g for g in suspicious_gaps if g["kind"] == "real-missing"]
    restarts = [g for g in suspicious_gaps if g["kind"] == "numbering-restart"]
    unnumbered = [g for g in suspicious_gaps if g["kind"] == "unnumbered-pages"]
    ocr_misread = [g for g in suspicious_gaps if g["kind"] == "ocr-misread"]

    return {
        "file": os.path.basename(path),
        "total_pages": n,
        "book_pages_per_pdf_page": book_pages,
        "pages_with_num_candidates": len(pages_with_cands),
        "picked_coverage": sum(1 for p in picked if p is not None),
        "first_picked": next((p for p in picked if p is not None), None),
        "last_picked": next((p for p in reversed(picked) if p is not None), None),
        "offset_mode": {
            "value": offset_mode[0],
            "count": offset_mode[1],
        } if offset_mode else None,
        "chains_total": len(chain_summary),
        "chains_sample": chain_summary[:50],
        "real_missing_gaps": real_missing,
        "numbering_restarts": restarts,
        "unnumbered_pages": unnumbered,
        "ocr_misread_gaps_count": len(ocr_misread),
        "ocr_misread_gaps_sample": ocr_misread[:20],
    }


def main():
    if len(sys.argv) < 2:
        print("usage: pagenum_check.py <pdf> [<pdf>...]", file=sys.stderr)
        sys.exit(2)
    out = [inspect(p) for p in sys.argv[1:]]
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
