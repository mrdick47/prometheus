"""Tiny hand-built PDFs for extractor tests (no third-party writer needed)."""


def build_pdf(objs: dict[int, bytes]) -> bytes:
    """objs: object number -> body. Object 1 is the catalog."""
    out = bytearray(b"%PDF-1.4\n")
    offs = {}
    for n in sorted(objs):
        offs[n] = len(out)
        out += b"%d 0 obj\n" % n + objs[n] + b"\nendobj\n"
    x = len(out)
    size = max(objs) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for n in range(1, size):
        out += (b"%010d 00000 n \n" % offs[n]) if n in offs else b"0000000000 65535 f \n"
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, x)
    return bytes(out)


def stream(data: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"


def deep_chain_pdf(levels: int = 160, cycle: bool = False) -> bytes:
    """A valid linear page tree like "files/Knots (11).pdf": each /Pages node holds one page
    and the next /Pages node, so the tree is `levels` deep. cycle=True points the last node
    back at the root (a corrupt tree that must still fail)."""
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
            3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    nxt = 4
    nodes = [2]
    for _ in range(1, levels):
        nodes.append(nxt)
        nxt += 1
    for i in range(levels):
        pnum, cnum = nxt, nxt + 1
        nxt += 2
        objs[cnum] = stream(b"BT /F1 12 Tf 72 720 Td (knot page %d of the chain) Tj ET" % (i + 1))
        objs[pnum] = (b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                      b"/Resources << /Font << /F1 3 0 R >> >> >>" % (nodes[i], cnum))
        kids = b"%d 0 R" % pnum
        if i + 1 < levels:
            kids += b" %d 0 R" % nodes[i + 1]
        elif cycle:
            kids += b" 2 0 R"
        parent = b"" if i == 0 else b"/Parent %d 0 R " % nodes[i - 1]
        objs[nodes[i]] = b"<< /Type /Pages %s/Kids [%s] /Count %d >>" % (parent, kids, levels - i)
    return build_pdf(objs)


def surrogate_cmap_pdf(lines: int = 12) -> bytes:
    """Helvetica with a broken ToUnicode CMap mapping code <41> ('A') to <D835>, a lone high
    surrogate: the defect in FOL3.A.Semantics.20170916.pdf (FreeSerif <02> -> <D835>)."""
    cmap = (b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            b"/CMapName /Broken def /CMapType 2 def\n1 begincodespacerange <00> <FF> endcodespacerange\n"
            b"1 beginbfchar\n<41> <D835>\nendbfchar\n"
            b"2 beginbfrange\n<20> <20> <0020>\n<42> <5A> <0042>\nendbfrange\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end")
    body = b"BT /F1 12 Tf 72 740 Td 14 TL " + b"".join(
        b"(MODEL THEORY LINE %d GIVEN STRUCTURE A FOR TAU) '\n" % i for i in range(lines)) + b"ET"
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
            4: stream(body),
            5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
            6: stream(cmap)}
    return build_pdf(objs)
