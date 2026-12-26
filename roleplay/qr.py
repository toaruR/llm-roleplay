"""スマホで開くアドレスの QR コード。短いアドレス専用で、型番 3(29×29)、誤り訂正 M だけを作る。"""

SIZE, DATA, CHECK = 29, 44, 26  # 一辺のマスの数、データと誤り訂正の語数
LIMIT = DATA - 2  # 種類と長さの分を除いた、入れられる文字数


def _multiply(a: int, b: int) -> int:
    """GF(256) の掛け算。"""
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = a << 1 ^ (0x11D if a & 0x80 else 0)
        b >>= 1
    return result


def _check(data: list[int]) -> list[int]:
    """リード・ソロモン符号の誤り訂正語。"""
    generator, root = [1], 1
    for _ in range(CHECK):
        longer = generator + [0]
        for i, g in enumerate(generator):
            longer[i + 1] ^= _multiply(g, root)
        generator, root = longer, _multiply(root, 2)
    rest = data + [0] * CHECK
    for i in range(len(data)):
        head = rest[i]
        for j, g in enumerate(generator):
            rest[i + j] ^= _multiply(g, head)
    return rest[-CHECK:]


def matrix(text: str) -> list[str]:
    """行ごとに、黒を 1、白を 0 で並べた文字を返す。"""
    raw = text.encode("ascii")
    if len(raw) > LIMIT:
        raise ValueError("QR コードに入れる文字が長すぎます。")
    bits = f"0100{len(raw):08b}" + "".join(f"{b:08b}" for b in raw) + "0000"
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [0xEC, 0x11] * DATA
    data = data[:DATA]
    stream = "".join(f"{b:08b}" for b in data + _check(data)) + "0" * 7

    cells: dict[tuple[int, int], int] = {}
    for top, left in ((0, 0), (0, SIZE - 7), (SIZE - 7, 0)):  # 角の目印と、その周りの余白
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= top + r < SIZE and 0 <= left + c < SIZE:
                    ring = max(abs(r - 3), abs(c - 3))
                    cells[top + r, left + c] = int(ring in (0, 1, 3))
    for r in range(-2, 3):
        for c in range(-2, 3):
            cells[22 + r, 22 + c] = int(max(abs(r), abs(c)) != 1)
    for i in range(8, SIZE - 8):
        cells[6, i] = cells[i, 6] = int(i % 2 == 0)
    form = 0  # 誤り訂正 M、模様 0
    code = form << 10
    for shift in range(4, -1, -1):
        if code >> (shift + 10) & 1:
            code ^= 0b10100110111 << shift
    marks = f"{(form << 10 | code) ^ 0b101010000010010:015b}"
    first = [(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)]
    second = [(SIZE - 1 - i, 8) for i in range(7)] + [(8, SIZE - 8 + i) for i in range(8)]
    for places in (first, second):
        for place, mark in zip(places, marks):
            cells[place] = int(mark)
    cells[SIZE - 8, 8] = 1

    left, up, at = iter(stream), True, SIZE - 1
    while at > 0:
        if at == 6:  # 目盛りの列は飛ばす
            at -= 1
        for r in (range(SIZE - 1, -1, -1) if up else range(SIZE)):
            for c in (at, at - 1):
                if (r, c) not in cells:
                    cells[r, c] = int(next(left)) ^ int((r + c) % 2 == 0)
        up, at = not up, at - 2
    return ["".join(str(cells[r, c]) for c in range(SIZE)) for r in range(SIZE)]
